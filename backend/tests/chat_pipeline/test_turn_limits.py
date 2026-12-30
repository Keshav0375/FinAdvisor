"""The deadline, a shutdown cancel and calls that hang (E2-T11)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from src.cache import answer_cache
from src.chat_pipeline import pipeline
from src.chat_pipeline.sse import SseEvent
from tests.chat_pipeline.support import (
    CITED_HEAD,
    build_deps,
    collect,
    finish,
    hanging_gateway,
    of,
    pairs,
    shape,
    spin,
    start,
    status,
)
from tests.helpers.fake_clock import FakeClock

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


@pytest.mark.parametrize("hangs", ["save", "put"])
async def test_hanging_save_and_put_end(monkeypatch: pytest.MonkeyPatch, hangs: str) -> None:
    clock = FakeClock(monkeypatch)
    calls: list[str] = []
    deps = build_deps(calls=calls)
    hung = _HangingSave()
    if hangs == "save":
        deps.store.save = hung  # type: ignore[method-assign]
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
    assert calls.count("settle") == 1
    assert shape(events)[-1] == ("done",)
    assert of(events, "error") == []
    assert deps.turns == set()
