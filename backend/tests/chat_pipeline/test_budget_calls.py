"""Reserve before the first paid call, settle once, and the ids of every call (E2-T11)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
import structlog

from src.llm_gateway.budget import turn_amount_usd
from src.llm_gateway.transport import KongTransport
from src.llm_gateway.types import ErrorEvent
from src.observability.tracing import user_hash
from src.retrieval.rerank import LunaRerankClient
from tests.chat_pipeline.fakes import FakeValkey
from tests.chat_pipeline.support import (
    MONTH,
    TENANT,
    FakeBudget,
    FakeGateway,
    build_deps,
    finish,
    hanging_gateway,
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
