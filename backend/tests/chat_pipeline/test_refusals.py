"""Every refusal reason, and a guard that fails closed (E2-T11)."""

from __future__ import annotations

from datetime import date
from typing import Any

from src.chat_pipeline import pipeline
from src.llm_gateway.budget import AlwaysAllowBudget
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport, build_http_client
from tests.chat_pipeline.support import (
    CITED_HEAD,
    QUESTION,
    TODAY,
    FakeReranker,
    FakeRetriever,
    FakeStore,
    build_deps,
    of,
    ran,
    run,
    shape,
    status,
)
from tests.helpers.http_replay import replay  # noqa: F401  (fixture)
from tests.llm_gateway.support import FakeLedger, build_settings, gateway_over, sse_reply

POLICY_ROW = [*ran("checking"), ("meta",), ("refusal",), ("done",)]


def assert_refused(events: list[Any], deps: pipeline.ChatDeps, reason: str) -> None:
    assert of(events, "refusal") == [{"reason": reason}]
    assert of(events, "done") == [{"finish_reason": "refusal"}]
    assert of(events, "delta") == []
    [saved] = deps.store.saved  # type: ignore[attr-defined]
    assert (saved.status, saved.refusal_code) == ("refused", reason)


async def test_refusal_reasons(replay) -> None:  # noqa: F811
    replay("openai_answer_insufficient")
    settings = build_settings()
    async with build_http_client() as http:
        transport = KongTransport(settings, http, FakeLedger())
        deps = build_deps(gateway=LLMGateway(transport, settings, AlwaysAllowBudget()))
        events = await run(deps)
    assert_refused(events, deps, "INSUFFICIENT_CONTEXT")
    assert shape(events) == [*CITED_HEAD, status("answering", "done"), ("refusal",), ("done",)]

    for overrides in (
        {"make_retriever": FakeRetriever([])},
        {"reranker": FakeReranker(top=0.1)},
    ):
        calls: list[str] = []
        deps = build_deps(calls=calls, **overrides)
        events = await run(deps)
        assert_refused(events, deps, "NO_FIRM_DOCUMENTATION")
        assert "gateway" not in calls

    calls = []
    deps = build_deps(calls=calls, store=FakeStore(calls, egress_ack=False))
    events = await run(deps)
    assert shape(events) == POLICY_ROW
    assert_refused(events, deps, "POLICY")
    assert not {"reserve", "embed", "retrieve", "rerank", "gateway"} & set(calls)
    [meta] = of(events, "meta")
    assert (meta["as_of"], meta["retrieval_degraded"]) == (TODAY.isoformat(), False)

    for guard_date, expected in ((None, TODAY), (date(2020, 5, 5), date(2020, 5, 5))):

        async def guard(
            text: str, request_as_of: date | None, resolved: date | None = guard_date
        ) -> pipeline.GuardResult:
            return pipeline.GuardResult(refusal="POLICY", as_of=resolved)

        calls = []
        deps = build_deps(calls=calls, check_input=guard)
        events = await run(deps)
        assert_refused(events, deps, "POLICY")
        assert of(events, "meta")[0]["as_of"] == expected.isoformat()
        assert not {"reserve", "embed", "retrieve", "rerank", "gateway"} & set(calls)


async def test_no_sentence_is_unverified() -> None:
    settings = build_settings()
    gateway = gateway_over(settings, lambda r: sse_reply(['{"sufficient":true,"sentences":[]}']))
    deps = build_deps(gateway=gateway)
    events = await run(deps)

    assert_refused(events, deps, "UNVERIFIED")
    assert shape(events) == [*CITED_HEAD, status("answering", "done"), ("refusal",), ("done",)]


class _BrokenRedactor:
    def redact(self, text: str) -> Any:
        raise RuntimeError(text)


async def test_guard_fails_closed() -> None:
    calls: list[str] = []
    deps = build_deps(calls=calls, redactor=_BrokenRedactor())
    events = await run(deps, pipeline.ChatRequest(message=QUESTION))

    assert shape(events) == [
        status("checking", "start"),
        status("checking", "failed"),
        ("error",),
    ]
    assert of(events, "error") == [{"code": "GUARD_ERROR", "retryable": False}]
    [saved] = deps.store.saved  # type: ignore[attr-defined]
    assert (saved.status, saved.question) == ("failed", None)
    assert not {"reserve", "embed", "retrieve", "rerank", "gateway"} & set(calls)
