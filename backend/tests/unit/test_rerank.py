"""Rerank and its RRF fallback against a stubbed Voyage: no key, no network."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog
from pydantic import ValidationError

from src.config import Settings
from src.retrieval import rerank
from src.retrieval.embeddings import InMemoryEmbeddingCache, RerankUnavailable, VoyageClient
from src.retrieval.gate import gate, load_config
from src.retrieval.interfaces import Passage
from src.retrieval.rerank import RerankResult, rerank_passages
from tests.helpers.http_replay import ReplayHandle, replay  # noqa: F401

KEY = "unit-voyage-key"


@pytest.fixture(autouse=True)
def voyage_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOYAGE_API_KEY", KEY)
    for name in ("VOYAGE_BASE_URL", "RERANK_MODEL", "RERANK_TIMEOUT_MS", "RERANK_TOP_N"):
        monkeypatch.delenv(name, raising=False)


def settings() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def candidates(count: int = 30) -> list[Passage]:
    """In RRF order, best first."""
    return [
        Passage(
            chunk_id=UUID(int=i + 1),
            doc_version=UUID(int=100),
            section_path=f"s/{i}",
            text=f"passage text {i}",
            rrf=1 / (60 + i),
            parent_id=None,
        )
        for i in range(count)
    ]


def reply(scores: list[Any]) -> httpx.Response:
    data = [{"index": i, "relevance_score": score} for i, score in enumerate(scores)]
    # json.dumps, not json=: a NaN score must reach the client.
    body = json.dumps({"data": data[::-1], "usage": {"total_tokens": 9}})
    return httpx.Response(200, content=body.encode())


class Stub:
    """Voyage /rerank: `scores(n)` per call, or `status` when it is not 200."""

    def __init__(
        self,
        status: int = 200,
        scores: Callable[[int], list[Any]] = lambda n: [i / n for i in range(n)],
    ) -> None:
        self.status = status
        self.scores = scores
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, text=f"echo {KEY}")
        return reply(self.scores(len(json.loads(request.content)["documents"])))


def client(handler: Any, **kwargs: Any) -> VoyageClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VoyageClient(settings(), http, InMemoryEmbeddingCache(), **kwargs)


async def run(handler: Any, passages: list[Passage], query: str = "q") -> RerankResult:
    return await rerank_passages(query, passages, client(handler), settings())


def assert_fallback(result: RerankResult, passages: list[Passage]) -> None:
    assert result.degraded is True
    assert [p.chunk_id for p in result.passages] == [p.chunk_id for p in passages[:6]]
    assert all(p.rerank_score is None and p.retrieval_degraded for p in result.passages)


async def test_top6_by_score() -> None:
    passages = candidates()
    stub = Stub()

    result = await run(stub, passages)

    assert result.degraded is False
    assert [p.chunk_id for p in result.passages] == [p.chunk_id for p in passages[::-1][:6]]
    assert [p.rerank_score for p in result.passages] == [i / 30 for i in range(29, 23, -1)]
    assert not any(p.retrieval_degraded for p in result.passages)
    assert all(p.rerank_score is None for p in passages)  # the input is not changed
    assert str(stub.requests[0].url) == "https://api.voyageai.com/v1/rerank"
    assert json.loads(stub.requests[0].content) == {
        "query": "q",
        "documents": [p.text for p in passages],
        "model": "rerank-3-lite",
    }


async def test_timeout_falls_back_to_rrf() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return reply([0.5] * 30)

    passages = candidates()
    assert settings().rerank_timeout_ms == 700
    started = time.monotonic()

    result = await run(slow, passages)

    assert time.monotonic() - started < 0.8
    assert_fallback(result, passages)


async def test_http_errors_fall_back_no_retry() -> None:
    passages = candidates()
    for status in (429, 503):
        stub = Stub(status)
        assert_fallback(await run(stub, passages), passages)
        assert len(stub.requests) == 1


async def test_fewer_than_six() -> None:
    passages = candidates(3)

    result = await run(Stub(), passages)

    assert result.degraded is False
    assert [p.chunk_id for p in result.passages] == [p.chunk_id for p in passages[::-1]]
    assert_fallback(await run(Stub(500), passages), passages)


async def test_replay_makes_no_live_calls(replay: Callable[[str], ReplayHandle]) -> None:  # noqa: F811
    handle = replay("voyage_rerank")
    passages = candidates(3)
    async with httpx.AsyncClient() as http:  # a real transport: only the cassette answers
        voyage = VoyageClient(settings(), http, InMemoryEmbeddingCache())
        result = await rerank_passages("q", passages, voyage, settings())

    assert handle.served == ["POST https://api.voyageai.com/v1/rerank"]
    assert result.degraded is False
    assert [p.rerank_score for p in result.passages] == [0.91, 0.55, 0.12]


async def test_empty_list_makes_no_call() -> None:
    stub = Stub()
    assert await run(stub, []) == RerankResult(passages=[], degraded=False)
    assert stub.requests == []


async def test_equal_scores_keep_rrf_order_and_top_n_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_TOP_N", "7")
    passages = candidates(8)

    result = await run(Stub(scores=lambda n: [0.5] * (n - 1) + [0.9]), passages)

    assert [p.chunk_id for p in result.passages] == [
        passages[i].chunk_id for i in (7, 0, 1, 2, 3, 4, 5)
    ]


def test_top_n_below_six_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_TOP_N", "5")

    with pytest.raises(ValidationError, match="RERANK_TOP_N"):
        settings()


async def test_degraded_input_stays_degraded() -> None:
    passages = [p.model_copy(update={"retrieval_degraded": True}) for p in candidates(3)]

    result = await run(Stub(), passages)

    assert result.degraded is False
    assert all(p.retrieval_degraded for p in result.passages)


def raw(body: Any) -> httpx.Response:
    return httpx.Response(200, content=body if isinstance(body, bytes) else json.dumps(body))


def items(*pairs: tuple[Any, Any]) -> dict[str, Any]:
    data = [{"index": i, "relevance_score": s} for i, s in pairs]
    return {"data": data, "usage": {"total_tokens": 1}}


@pytest.mark.parametrize(
    "body",
    [
        b"<html>",
        [],
        {},
        {"data": None, "usage": {"total_tokens": 1}},
        {"data": [{"index": 0}, {"index": 1}], "usage": {"total_tokens": 1}},
        {"data": items((0, 0.1), (1, 0.2))["data"]},
        {**items((0, 0.1), (1, 0.2)), "usage": {"total_tokens": float("inf")}},
        items((0, 0.1)),
        items((0, 0.1), (0, 0.2)),
        items((0, 0.1), (2, 0.2)),
        items((0, 0.1), (1, 0.2), (1, 0.3)),
        items((False, 0.1), (True, 0.2)),
        items((0, 0.1), (1.0, 0.2)),
        items((0, 0.1), (1, True)),
        items((0, 0.1), (1, "0.2")),
        items((0, 0.1), (1, None)),
        items((0, 0.1), (1, float("nan"))),
        items((0, 0.1), (1, float("inf"))),
        items((0, 0.1), (1, 10**400)),
    ],
)
async def test_invalid_reply_falls_back(body: Any) -> None:
    passages = candidates(2)
    handler = lambda request: raw(body)  # noqa: E731

    with pytest.raises(RerankUnavailable):
        await client(handler).rerank("q", ["a", "b"])
    assert_fallback(await run(handler, passages), passages)


async def test_no_key_falls_back_without_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VOYAGE_API_KEY")
    passages = candidates()
    stub = Stub()

    assert_fallback(await run(stub, passages), passages)
    assert stub.requests == []


@pytest.mark.parametrize("status", [400, 401])
async def test_other_status_falls_back(status: int) -> None:
    passages = candidates()
    assert_fallback(await run(Stub(status), passages), passages)


async def test_transport_error_falls_back_no_retry() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ConnectError(f"boom {KEY}")

    passages = candidates()
    assert_fallback(await run(handler, passages), passages)
    assert len(calls) == 1


async def test_programming_error_and_cancel_are_not_caught() -> None:
    for error in (RuntimeError, asyncio.CancelledError):

        def handler(request: httpx.Request, error: type[BaseException] = error) -> httpx.Response:
            raise error

        with pytest.raises(error):
            await run(handler, candidates(2))

    def broken_spend(*record: object) -> None:
        raise KeyError("ledger")

    with pytest.raises(KeyError, match="ledger"):
        await client(Stub(), on_spend=broken_spend).rerank("q", ["a"])


async def test_spend_callback_runs_before_validation() -> None:
    spent: list[tuple[str, str, int]] = []
    voyage = client(Stub(scores=lambda n: []), on_spend=lambda *r: spent.append(r))

    with pytest.raises(RerankUnavailable):
        await voyage.rerank("q", ["a"])

    assert spent == [("voyage", "rerank-3-lite", 9)]


async def test_no_query_document_or_key_in_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = structlog.testing.CapturingLogger()
    monkeypatch.setattr(rerank, "log", logger)

    await run(Stub(429), candidates(2), query="secret question")

    (call,) = logger.calls
    assert call.method_name == "warning"
    assert call.kwargs["error"] == "Voyage rerank failed: HTTP 429"
    for text in ("secret question", "passage text", KEY):
        assert text not in repr(call)


async def test_gate_accepts_both_result_kinds() -> None:
    config = load_config()
    scored = await run(Stub(scores=lambda n: [0.99] + [0.1] * (n - 1)), candidates())
    weak = await run(Stub(scores=lambda n: [0.1] * n), candidates())
    fallback = await run(Stub(503), candidates())

    assert gate(scored.passages, config).reason == "OK"
    assert gate(weak.passages, config).reason == "LOW_CONFIDENCE"
    decision = gate(fallback.passages, config)
    assert (decision.answer, decision.reason) == (True, "DEGRADED")
