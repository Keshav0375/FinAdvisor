"""The deadline, a shutdown cancel and calls that hang (E2-T11)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest

from src import main
from src.cache import answer_cache
from src.chat_pipeline import pipeline
from src.chat_pipeline.sse import SseEvent
from src.llm_gateway.types import GatewayEvent, GatewayRequest
from tests.chat_pipeline.support import (
    CITED_HEAD,
    FakeGateway,
    FakeRetriever,
    Stuck,
    build_deps,
    cited,
    collect,
    finish,
    hanging_gateway,
    of,
    pairs,
    ran,
    shape,
    spin,
    start,
    status,
)
from tests.helpers.fake_clock import FakeClock
from tests.llm_gateway.support import build_settings

INTERRUPTED_ROW = [
    *CITED_HEAD,
    status("verifying", "start"),
    *pairs(1),
    status("answering", "failed"),
    status("verifying", "failed"),
    ("error",),
]
INTERRUPTED = [{"code": "UPSTREAM_INTERRUPTED", "retryable": True}]


def _assert_interrupted(events: list[SseEvent], deps: pipeline.ChatDeps, calls: list[str]) -> None:
    assert shape(events) == INTERRUPTED_ROW
    assert of(events, "error") == INTERRUPTED
    [saved] = deps.store.saved  # type: ignore[attr-defined]
    assert saved.status == "interrupted"
    assert calls.count("settle") == 1
    assert "gateway_closed" in calls


async def test_deadline_and_no_held_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(monkeypatch)
    calls: list[str] = []
    gateway = hanging_gateway(calls)
    deps = build_deps(calls=calls, gateway=gateway)
    events: list[SseEvent] = []
    consumer = asyncio.create_task(collect(await start(deps), events))

    await gateway.paused.wait()
    await spin()
    assert deps.db.opened >= 1  # type: ignore[attr-defined]
    assert deps.db.open == 0  # type: ignore[attr-defined]
    await clock.advance(59)
    assert not consumer.done()
    await clock.advance(2)
    await spin()

    assert consumer.done()
    await finish(deps)
    _assert_interrupted(events, deps, calls)


# What the client got before the stage that never came back.
STUCK_AT = {
    "context": [status("checking", "start"), status("checking", "failed")],
    "retrieve": [*ran("checking"), status("searching", "start"), status("searching", "failed")],
    "source_meta": [
        *ran("checking", "searching", "reranking"),
        ("meta",),
        status("deciding", "start"),
        status("deciding", "failed"),
    ],
    "gateway": [*CITED_HEAD, status("answering", "failed")],
}


class _StuckGateway(FakeGateway):
    """Its events come only after the stuck call returns."""

    def __init__(self, calls: list[str]) -> None:
        super().__init__(calls=calls)
        self.stuck = Stuck()

    async def stream(self, request: GatewayRequest) -> AsyncGenerator[GatewayEvent, None]:
        await self.stuck()
        async for event in super().stream(request):
            yield event


def _stuck_deps(where: str, calls: list[str]) -> tuple[pipeline.ChatDeps, Stuck]:
    gateway = _StuckGateway(calls)
    if where == "gateway":
        return build_deps(calls=calls, gateway=gateway), gateway.stuck
    deps = build_deps(calls=calls)
    if where == "retrieve":
        stuck = Stuck(FakeRetriever(calls=calls)(None, deps.embedder).retrieve)
        bound = SimpleNamespace(retrieve=stuck)
        return dataclasses.replace(deps, make_retriever=lambda session, embedder: bound), stuck
    stuck = Stuck(getattr(deps.store, where))
    setattr(deps.store, where, stuck)
    return deps, stuck


@pytest.mark.parametrize("end", ["deadline", "cancel"])
@pytest.mark.parametrize("where", list(STUCK_AT))
async def test_stage_that_never_unwinds(
    monkeypatch: pytest.MonkeyPatch, where: str, end: str
) -> None:
    clock = FakeClock(monkeypatch)
    calls: list[str] = []
    deps, stuck = _stuck_deps(where, calls)
    stream = await start(deps)
    task = next(iter(deps.turns))  # before any other await: only the turn is there
    events: list[SseEvent] = []
    consumer = asyncio.create_task(collect(stream, events))
    try:
        await asyncio.wait_for(stuck.hanging.wait(), 5)
        if end == "deadline":
            await clock.advance(59)
            assert not consumer.done()
            await clock.advance(3)
        else:
            task.cancel()
            await clock.advance(2)
        await spin()

        assert consumer.done()
        assert task.done() and task.cancelled() == (end == "cancel")
        assert stuck.cancels >= 1
        assert shape(events) == [*STUCK_AT[where], ("error",)]
        assert of(events, "error") == INTERRUPTED
        [saved] = deps.store.saved  # type: ignore[attr-defined]
        assert saved.status == "failed"
        assert calls.count("settle") == 1
        sent = list(events)
    finally:
        stuck.release.set()

    # The abandoned stage comes back: no event and no paid call after the turn has ended.
    paid = [name for name in calls if name in ("rerank", "gateway")]
    await finish(deps)
    assert events == sent
    assert list(saved.events) == sent
    if where != "gateway":
        assert [name for name in calls if name in ("rerank", "gateway")] == paid
    assert calls.count("settle") == 1


class _SlowClose(FakeGateway):
    """A close that awaits, as the close of an HTTP response does."""

    async def stream(self, request: GatewayRequest) -> AsyncGenerator[GatewayEvent, None]:
        try:
            async for event in super().stream(request):
                yield event
        finally:
            await asyncio.sleep(0.5)
            self.calls.append("closed_late")


async def test_slow_stream_close_is_before_settle(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(monkeypatch)
    calls: list[str] = []
    events = cited(0, "Alpha.")
    gateway = _SlowClose(events, calls=calls, pause_at=len(events))
    deps = build_deps(calls=calls, gateway=gateway)
    consumer = asyncio.create_task(collect(await start(deps)))

    await gateway.paused.wait()
    await clock.advance(63)
    await spin()

    assert consumer.done()
    assert calls.index("closed_late") < calls.index("settle")


def test_shutdown_bound_fits_the_grace_period() -> None:
    # What a cancelled turn may still need: the stage unwind, two saves, settle, the writer.
    tail = pipeline.STAGE_CANCEL_S + 3 * pipeline.STORE_LIMIT_S + pipeline.WRITER_DRAIN_S
    assert tail <= main.SHUTDOWN_CANCEL_S
    bound = build_settings().turn_deadline_s + main.SHUTDOWN_GRACE_S + main.SHUTDOWN_CANCEL_S
    bound += main.SHUTDOWN_DRAIN_S
    assert bound < 75  # `stop_grace_period` of the api in docker-compose.yml


class _HangingSave:
    """`save` that waits for ever; with `fail_first` the first call raises instead."""

    def __init__(self, fail_first: bool = False) -> None:
        self.fail_first = fail_first
        self.calls = 0
        self.hanging = asyncio.Event()

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise RuntimeError("database down")
        self.hanging.set()
        await asyncio.Event().wait()


def _spy_on_writer(monkeypatch: pytest.MonkeyPatch) -> list[SseEvent | None]:
    """What the stream writer takes from its queue."""
    taken: list[SseEvent | None] = []
    real = pipeline.write_stream

    class Tap:
        def __init__(self, queue: asyncio.Queue[SseEvent | None]) -> None:
            self.queue = queue

        async def get(self) -> SseEvent | None:
            taken.append(await self.queue.get())
            return taken[-1]

    async def spy(client: Any, key: str, queue: asyncio.Queue[SseEvent | None]) -> None:
        await real(client, key, Tap(queue))  # type: ignore[arg-type]

    monkeypatch.setattr(pipeline, "write_stream", spy)
    return taken


@pytest.mark.parametrize("attempt", ["first", "retry"])
async def test_cancel_while_save_hangs(monkeypatch: pytest.MonkeyPatch, attempt: str) -> None:
    taken = _spy_on_writer(monkeypatch)
    calls: list[str] = []
    deps = build_deps(calls=calls)
    save = _HangingSave(fail_first=attempt == "retry")
    deps.store.save = save  # type: ignore[method-assign]
    stream = await start(deps)
    task = next(iter(deps.turns))  # before any other await: only the turn is there
    events: list[SseEvent] = []
    consumer = asyncio.create_task(collect(stream, events))

    await asyncio.wait_for(save.hanging.wait(), 5)
    task.cancel()
    await asyncio.wait({task}, timeout=5)
    await spin()

    assert task.cancelled()
    assert consumer.done()
    assert shape(events)[-1] == ("done",)
    assert of(events, "error") == []
    assert calls.count("settle") == 1
    assert taken[-1] is None
    assert deps.turns == set()


async def test_cancel_during_stream() -> None:
    calls: list[str] = []
    gateway = hanging_gateway(calls)
    deps = build_deps(calls=calls, gateway=gateway)
    stream = await start(deps)
    task = next(iter(deps.turns))
    events: list[SseEvent] = []
    async with asyncio.timeout(5):
        while not events or events[-1].event != "delta":
            events.append(await anext(stream))
        await gateway.paused.wait()
        task.cancel()
        await collect(stream, events)
        await asyncio.wait({task})
    await finish(deps)

    assert task.cancelled()
    _assert_interrupted(events, deps, calls)


@pytest.mark.parametrize("hangs", ["save", "put", "settle"])
async def test_hanging_save_and_put_end(monkeypatch: pytest.MonkeyPatch, hangs: str) -> None:
    clock = FakeClock(monkeypatch)
    calls: list[str] = []
    deps = build_deps(calls=calls)
    hung = _HangingSave()
    if hangs == "save":
        deps.store.save = hung  # type: ignore[method-assign]
    elif hangs == "settle":
        deps.budget.settle = hung  # type: ignore[method-assign]
    else:
        monkeypatch.setattr(answer_cache, "put", hung)
    events: list[SseEvent] = []
    consumer = asyncio.create_task(collect(await start(deps), events))

    await hung.hanging.wait()
    await spin()
    assert not consumer.done()
    await clock.advance(5 if hangs == "save" else 3)
    await spin()

    assert consumer.done()
    assert hung.calls == (2 if hangs == "save" else 1)
    assert calls.count("settle") == (0 if hangs == "settle" else 1)  # the hung one records none
    assert shape(events)[-1] == ("done",)
    assert of(events, "error") == []
    assert deps.turns == set()
