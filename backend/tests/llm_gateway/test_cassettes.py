"""The seven hand-made OpenAI cassettes replay offline, each through the gateway and the ledger."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport, build_http_client
from tests.helpers.http_replay import (
    CASSETTE_DIR,
    FORBIDDEN_TEXT,
    ReplayConfig,
    ReplaySession,
)
from tests.llm_gateway.support import (
    AlwaysAllowBudget,
    Event,
    FakeLedger,
    build_settings,
    citation,
    collect,
    delta,
    done,
    drain,
    error,
    make_request,
    refusal,
)

A = [delta(0, "Alpha.", 1), citation(0, "S1", "q one")]
B = [delta(1, "Beta.", 1), citation(1, "S2", "q two")]


def usage(tokens_in: int, cached: int, write: int, out: int) -> Event:
    return {
        "type": "usage",
        "tokens_in": tokens_in,
        "tokens_cached_in": cached,
        "cache_write_tokens": write,
        "tokens_out": out,
        "ratelimit_limit_tokens": None,
        "ratelimit_remaining_tokens": None,
        "ratelimit_reset_tokens": None,
    }


CITED = [*A, *B, usage(6100, 1800, 0, 800), done("stop")]
SMALL = usage(100, 64, 32, 20)
# (model, tokens_in, tokens_out, cost_usd, estimated); None where the row is checked elsewhere.
Row = tuple[str, int, int, str, bool]
CITED_ROW: Row = ("gpt-6.1-terra", 6100, 800, "0.00839", False)
SMALL_ROW: Row = ("gpt-6.1-terra", 100, 20, "0.0001472", False)

# name -> (role, events, requests served, ledger row)
CASES: dict[str, tuple[str, list[Event], int, Row | None]] = {
    "openai_answer_cited": ("answer", CITED, 1, CITED_ROW),
    "openai_answer_insufficient": (
        "answer",
        [refusal("INSUFFICIENT_CONTEXT"), SMALL, done("refusal")],
        1,
        SMALL_ROW,
    ),
    "openai_answer_truncated": ("answer", [*A, SMALL, done("length")], 1, SMALL_ROW),
    "openai_answer_429_then_200": ("answer", CITED, 2, CITED_ROW),
    "openai_answer_500_twice": (
        "answer",
        [
            {"type": "degraded", "reason": "answer_model_unavailable"},
            {"type": "degraded", "reason": "retrieval_only"},
            done("retrieval_only"),
        ],
        4,
        None,
    ),
    # Its upper-bound numbers are checked in test_transport_ledger.py.
    "openai_answer_interrupted": ("answer", [*A, error("UPSTREAM_INTERRUPTED")], 1, None),
    "openai_degrade_cited": (
        "degrade",
        CITED,
        1,
        ("gpt-6-luna", 6100, 800, "0.000848", False),
    ),
}


@pytest.mark.parametrize("name", list(CASES))
async def test_all_replay_offline(name: str) -> None:
    role, expected, served, row = CASES[name]
    # openai_embeddings is replayed by tests/unit/test_embed.py, openai_rerank by test_rerank.py.
    names = {path.stem for path in CASSETTE_DIR.glob("openai_*.json")}
    assert names == set(CASES) | {"openai_embeddings", "openai_rerank"}
    text = (CASSETTE_DIR / f"{name}.json").read_text(encoding="utf-8")
    assert not FORBIDDEN_TEXT.search(text)
    settings = build_settings()
    ledger = FakeLedger()
    session = ReplaySession(ReplayConfig(strict=True, record=False, cassette_dir=CASSETTE_DIR))
    try:
        handle = session.use(name)
        async with build_http_client() as http:
            transport = KongTransport(settings, http, ledger)
            gateway = LLMGateway(transport, settings, AlwaysAllowBudget())
            events = await collect(gateway, make_request(settings, role))
            await drain(transport)
    finally:
        session.close()

    assert events == expected
    assert len(handle.served) == served
    if name == "openai_answer_interrupted":
        assert [(r["estimated"], r["tokens_out"]) for r in ledger.rows] == [(True, 1200)]
        return
    rows: list[Any] = [
        (r["model"], r["tokens_in"], r["tokens_out"], r["cost_usd"], r["estimated"])
        for r in ledger.rows
    ]
    assert rows == ([] if row is None else [(*row[:3], Decimal(row[3]), row[4])])
