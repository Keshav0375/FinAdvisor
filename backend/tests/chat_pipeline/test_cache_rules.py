"""What is never cached, and the lookup beside the retrieval (E2-T11)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from src.llm_gateway.types import DegradedEvent, GatewayMessage, RefusalEvent
from tests.chat_pipeline.fakes import FakeValkey
from tests.chat_pipeline.support import (
    DONE,
    FakeGateway,
    FakeReranker,
    FakeRetriever,
    FakeStore,
    answer_events,
    build_deps,
    cache_names,
    cited,
    finish,
    of,
    run,
    uncited,
)


def _history() -> list[GatewayMessage]:
    return [
        GatewayMessage(role="user", content="Before?"),
        GatewayMessage(role="assistant", content="Before."),
    ]


CASES: dict[str, Any] = {
    "degraded retrieval": lambda: {"make_retriever": FakeRetriever(degraded=True)},
    "degraded rerank": lambda: {"reranker": FakeReranker(top=None)},
    "refusal": lambda: {
        "gateway": FakeGateway([RefusalEvent(reason="INSUFFICIENT_CONTEXT"), DONE])
    },
    "partial": lambda: {"gateway": FakeGateway([*cited(0, "Alpha."), *uncited(1, "Beta."), DONE])},
    "history": lambda: {"store": FakeStore(history=_history())},
    "other embed_gen": lambda: {"make_retriever": FakeRetriever(embed_gen=3)},
    "answer_model_unavailable": lambda: {
        "gateway": FakeGateway([DegradedEvent(reason="answer_model_unavailable"), *answer_events()])
    },
}


async def test_no_cache_write(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    deps = build_deps(calls=calls)
    events = await run(deps)
    assert of(events, "done") == [{"finish_reason": "stop"}]
    assert len(cache_names(deps)) == 1
    assert calls.count("context") == 1
    assert calls.index("context") < calls.index("retrieve")

    monkeypatch.setenv("SIMILARITY_FLOOR", "0.5")  # so that a degraded rerank still answers
    for name, overrides in CASES.items():
        calls = []
        built = overrides()
        if "store" in built:
            built["store"].calls = calls
        deps = build_deps(calls=calls, **built)
        events = await run(deps)
        assert of(events, "error") == [], name
        assert of(events, "done"), name
        assert cache_names(deps) == [], name
        assert "set" not in calls, name
        assert calls.count("context") == 1, name
        if name == "history":
            assert "get" not in calls
        if name in ("degraded rerank", "answer_model_unavailable"):
            assert len(of(events, "delta")) == 2, name
        if name == "answer_model_unavailable":
            assert deps.store.saved[0].model == "gpt-6-luna"  # type: ignore[attr-defined]


async def test_lookup_parallel_with_embed() -> None:
    calls: list[str] = []
    deps = build_deps(calls=calls)
    gate = asyncio.Event()
    deps.valkey.get_gate = gate  # type: ignore[attr-defined]
    task = asyncio.create_task(run(deps))

    # The limit is reached only when the embed waits for the blocked lookup.
    await asyncio.wait_for(deps.embedder.started.wait(), 5)  # type: ignore[attr-defined]
    assert "get" in calls
    assert "rerank" not in calls
    gate.set()
    events = await task
    await finish(deps)

    assert of(events, "done") == [{"finish_reason": "stop"}]
    assert deps.db.opened >= 1  # type: ignore[attr-defined]
    assert deps.db.open == 0  # type: ignore[attr-defined]


async def test_hit_cancels_the_retrieval() -> None:
    stored = build_deps()
    await run(stored)
    valkey = FakeValkey()
    valkey.data = dict(stored.valkey.data)  # type: ignore[attr-defined]
    valkey.get_gate = asyncio.Event()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def retrieve(*args: Any) -> None:
        started.set()
        try:
            await asyncio.Event().wait()  # never returns
        finally:
            cancelled.set()

    bound = SimpleNamespace(retrieve=retrieve)
    deps = build_deps(valkey=valkey, make_retriever=lambda session, embedder: bound)
    async with asyncio.timeout(5):
        task = asyncio.create_task(run(deps))
        await started.wait()  # before the hit, else there is nothing to cancel
        valkey.get_gate.set()
        events = await task

    assert of(events, "done") == [{"finish_reason": "stop"}]
    assert cancelled.is_set()
