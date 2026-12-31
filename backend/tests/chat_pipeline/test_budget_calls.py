"""Reserve before the first paid call, settle once, and the ids of every call (E2-T11)."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog

from src.chat_pipeline import pipeline
from src.llm_gateway.budget import turn_amount_usd
from src.llm_gateway.meter import cost_usd
from src.llm_gateway.transport import KongTransport
from src.llm_gateway.types import ErrorEvent, GatewayMessage
from src.observability.tracing import user_hash
from src.retrieval.embeddings import EmbedClient, InMemoryEmbeddingCache
from src.retrieval.interfaces import Passage
from src.retrieval.rerank import LunaRerankClient
from tests.chat_pipeline.fakes import FakeValkey
from tests.chat_pipeline.support import (
    MONTH,
    TENANT,
    FakeBudget,
    FakeGateway,
    FakeRetriever,
    FakeStore,
    build_deps,
    finish,
    hanging_gateway,
    make_passage,
    of,
    run,
    spin,
    start,
)
from tests.helpers.fake_clock import FakeClock
from tests.llm_gateway.support import ANSWER, FakeLedger, build_settings, gateway_over, sse_reply


def _settled_after_the_stream(calls: list[str]) -> None:
    assert calls.count("settle") == 1
    assert calls.index("gateway_closed") < calls.index("settle")


async def test_reserve_and_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    # Before the first paid call: the real gateway, so the request to Kong is in the same list.
    calls: list[str] = []
    settings = build_settings()

    def kong(request: httpx.Request) -> httpx.Response:
        calls.append("kong")
        return sse_reply([ANSWER])

    budget = FakeBudget(calls)
    deps = build_deps(calls=calls, budget=budget, gateway=gateway_over(settings, kong))
    await run(deps)
    assert calls.index("reserve") < calls.index("get")
    assert calls.index("reserve") < calls.index("embed")
    assert calls.index("reserve") < calls.index("kong")
    assert calls.count("settle") == 1
    assert budget.amounts == [turn_amount_usd(settings)]

    # A full turn and a gateway error.
    for gateway_events in (None, [ErrorEvent(code="UNAVAILABLE")]):
        calls = []
        await run(build_deps(calls=calls, gateway=FakeGateway(gateway_events, calls=calls)))
        _settled_after_the_stream(calls)

    # A disconnect: the client goes away, the turn goes on.
    calls = []
    gateway = FakeGateway(calls=calls, pause_at=2)
    deps = build_deps(calls=calls, gateway=gateway)
    events = await start(deps)
    await anext(events)
    await events.aclose()  # type: ignore[attr-defined]
    await gateway.paused.wait()
    assert "settle" not in calls
    gateway.resume.set()
    await finish(deps)
    _settled_after_the_stream(calls)
    assert deps.store.saved[0].status == "complete"  # type: ignore[attr-defined]

    # A refused reserve: the cached answer if there is one, else passages only; nothing paid.
    stored = build_deps()
    first = await run(stored)
    for hit in (True, False):
        calls = []
        valkey = FakeValkey(calls)
        if hit:
            valkey.data = dict(stored.valkey.data)  # type: ignore[attr-defined]
        deps = build_deps(calls=calls, budget=FakeBudget(calls, refused=True), valkey=valkey)
        events_ = await run(deps)
        assert not {"gateway", "embed", "rerank"} & set(calls)
        assert calls.count("settle") == 1
        if hit:
            assert of(events_, "delta") == of(first, "delta")
            assert of(events_, "done") == [{"finish_reason": "stop"}]
        else:
            assert of(events_, "degraded") == [{"reason": "retrieval_only"}]
            assert of(events_, "done") == [{"finish_reason": "retrieval_only"}]

    # The deadline.
    clock = FakeClock(monkeypatch)
    calls = []
    gateway = hanging_gateway(calls)
    deps = build_deps(calls=calls, gateway=gateway)
    events = await start(deps)
    task = asyncio.create_task(run_to_end(events))
    await gateway.paused.wait()
    assert "settle" not in calls
    await clock.advance(61)
    await spin()
    assert task.done()
    await finish(deps)
    _settled_after_the_stream(calls)


async def run_to_end(events: Any) -> None:
    async for _ in events:
        pass


async def test_gateway_request_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANSWER_MAX_COMPLETION_TOKENS", "777")
    gateway = FakeGateway()
    deps = build_deps(gateway=gateway)
    events = await run(deps)

    [request] = gateway.requests
    [meta] = of(events, "meta")
    assert str(request.turn_id) == meta["turn_id"]
    assert request.tenant_id == TENANT
    assert request.model == deps.settings.answer_model
    assert request.max_completion_tokens == 777


async def test_ids_on_rerank_request() -> None:
    sent: list[httpx.Request] = []
    scores = {"scores": [{"id": 0, "score": 99}, {"id": 1, "score": 10}]}

    def kong(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        message = {"content": json.dumps(scores)}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    settings = build_settings()
    ledger = FakeLedger()
    async with httpx.AsyncClient(transport=httpx.MockTransport(kong)) as http:
        reranker = LunaRerankClient(KongTransport(settings, http, ledger), settings)
        deps = build_deps(reranker=reranker)
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id="req-ids")
        try:
            events = await run(deps)
        finally:
            structlog.contextvars.clear_contextvars()

    [request] = sent
    assert request.headers["X-FA-Request-Id"] == "req-ids"
    assert request.headers["X-FA-Tenant-Hash"] == user_hash(str(TENANT))
    [row] = ledger.rows
    assert str(row["turn_id"]) == of(events, "meta")[0]["turn_id"]
    assert (row["tenant_id"], row["month"]) == (TENANT, MONTH)


def _passages(count: int, size: int) -> list[Passage]:
    return [
        make_passage(UUID(int=100 + n), UUID(int=200 + n), f"{n}.1", "p" * size)
        for n in range(count)
    ]


async def test_no_answer_call_above_reservation() -> None:
    from src.llm_gateway.budget import RESERVE_MIN_USD  # here, so the other tests still collect
    from src.llm_gateway.meter import worst_case_usd

    settings = build_settings()
    # Plain text: a control character would make the rerank top up too.
    question = ("word " * 4000)[:16384]
    history = [
        GatewayMessage(role=role, content=content)
        for _ in range(4)
        for role, content in (("user", "u" * 16384), ("assistant", "a" * 4800))
    ]

    for refuse in (False, True):
        budget = FakeBudget(refuse_top_up=refuse)
        sent: list[tuple[bytes, Decimal]] = []

        def kong(
            request: httpx.Request,
            budget: FakeBudget = budget,
            sent: list[tuple[bytes, Decimal]] = sent,
        ) -> httpx.Response:
            held = max(budget.amounts[0], RESERVE_MIN_USD) + sum(budget.top_ups, Decimal(0))
            sent.append((request.content, held))
            return sse_reply([ANSWER])

        deps = build_deps(
            budget=budget,
            store=FakeStore(history=history),
            gateway=gateway_over(settings, kong),
        )
        events = await run(deps, pipeline.ChatRequest(message=question))

        if refuse:
            assert sent == []
            assert of(events, "degraded") == [{"reason": "retrieval_only"}]
            assert [d["text"] for d in of(events, "delta")] != []
            assert of(events, "done") == [{"finish_reason": "retrieval_only"}]
            assert deps.budget.calls.count("settle") == 1  # type: ignore[attr-defined]
            continue
        [(content, held)] = sent
        n = len(content)
        worst = cost_usd("openai", settings.answer_model, n, 0, n, 1200)
        assert worst > Decimal("0.1")
        assert worst <= held - RESERVE_MIN_USD
        assert budget.top_ups == [worst_case_usd(json.loads(content))]


async def test_rerank_excess_is_topped_up_or_skipped() -> None:
    from src.llm_gateway.budget import RESERVE_MIN_USD

    settings = build_settings()
    question = "\x01" * 16384  # six body bytes per character, in the rerank call twice over

    for refuse in (False, True):
        budget = FakeBudget(refuse_top_up=refuse)
        calls: list[str] = []
        sent: dict[str, list[bytes]] = {"embeddings": [], "aux": []}
        held: list[Decimal] = []

        def kong(
            request: httpx.Request,
            budget: FakeBudget = budget,
            sent: dict[str, list[bytes]] = sent,
            held: list[Decimal] = held,
        ) -> httpx.Response:
            route = request.url.path.rsplit("/", 1)[-1]
            sent[route].append(request.content)
            if route == "embeddings":
                data = [{"index": 0, "embedding": [0.0] * settings.embed_dim}]
                return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 10}})
            held.append(max(budget.amounts[0], RESERVE_MIN_USD) + sum(budget.top_ups, Decimal(0)))
            scores = {"scores": [{"id": i, "score": 99 if i == 0 else 10} for i in range(15)]}
            message = {"content": json.dumps(scores)}
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": message, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )

        passages = _passages(15, 2048)
        async with httpx.AsyncClient(transport=httpx.MockTransport(kong)) as http:
            transport = KongTransport(settings, http, FakeLedger())
            deps = build_deps(
                calls=calls,
                budget=budget,
                store=FakeStore(passages=passages),
                reranker=LunaRerankClient(transport, settings),
                embedder=EmbedClient(settings, transport, InMemoryEmbeddingCache()),
                make_retriever=FakeRetriever(passages, calls=calls),
            )
            events = await run(deps, pipeline.ChatRequest(message=question))

        assert len(sent["embeddings"]) == 1
        if refuse:
            assert sent["aux"] == []
            states = [d["state"] for d in of(events, "status") if d["stage"] == "reranking"]
            assert states == ["skipped"]
            continue
        [rerank] = sent["aux"]
        [embed] = sent["embeddings"]
        r, e = len(rerank), len(embed)
        out = json.loads(rerank)["max_completion_tokens"]
        need = cost_usd("openai", settings.rerank_model, r, 0, r, out)
        need += settings.embed_max_attempts * cost_usd("openai", settings.embed_model, e, 0, e, 0)
        assert need > RESERVE_MIN_USD  # else the case is empty
        assert held == [need]
