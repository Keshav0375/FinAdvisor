"""The in-flight slot of an answer stream (E2-T12)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.chat_pipeline.support import build_deps, finish, spin, start
from tests.helpers.fake_clock import FakeClock
from tests.llm_gateway.support import build_settings, collect, gateway_over, make_request
from tests.llm_gateway.test_degrade import (
    Held,
    Kong,
    entered,
    no_backoff,  # noqa: F401  (fixture)
)
from tests.llm_gateway.test_retry import ok, status

pytestmark = pytest.mark.usefixtures("no_backoff")


def one_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MAX_INFLIGHT", "1")


def first_then_ok(first: Held) -> Callable[[], Any]:
    """The first request waits on `first`; every later one is answered."""
    calls: list[int] = []

    def reply() -> Any:
        calls.append(1)
        return first() if len(calls) == 1 else ok()

    return reply


async def test_queue_full_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.errors import Busy  # here, so the other tests still collect

    clock = FakeClock(monkeypatch)
    held = Held()
    settings = build_settings()
    gateway = gateway_over(settings, Kong(answer=held))
    streams = [asyncio.create_task(collect(gateway, make_request(settings))) for _ in range(100)]
    await spin()
    assert held.calls == 100

    extra = asyncio.create_task(collect(gateway, make_request(settings)))
    await spin()
    await clock.advance(1.9, step=0.1)
    assert not extra.done()
    await clock.advance(0.2, step=0.1)
    await spin()

    assert extra.done()
    with pytest.raises(Busy):
        extra.result()
    assert held.calls == 100
    held.release.set()
    await asyncio.gather(*streams)


def boom() -> httpx.Response:
    raise RuntimeError("boom")


# How the holder of the only slot ends; `early_close` is closed by its caller.
ENDS: dict[str, Callable[[], httpx.Response]] = {
    "success": ok,
    "error": status(400),
    "exception": boom,
    "early_close": ok,
    "finishes_while_waiting": ok,
}


@pytest.mark.parametrize("how", list(ENDS))
async def test_slot_freed(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    one_slot(monkeypatch)
    clock = FakeClock(monkeypatch)
    held = Held(ENDS[how])
    settings = build_settings()
    gateway = gateway_over(settings, Kong(answer=first_then_ok(held)))
    stream = gateway.stream(make_request(settings))
    if how == "early_close":
        held.release.set()
        await anext(stream)
        holder = None
    else:
        holder = asyncio.create_task(collect(gateway, make_request(settings)))
        await spin()
    queued = asyncio.create_task(collect(gateway, make_request(settings)))
    await spin()
    if how == "finishes_while_waiting":
        await clock.advance(1.0)
    assert not queued.done()  # the only slot is taken

    if holder is None:
        await stream.aclose()
    else:
        held.release.set()
        await asyncio.wait({holder})
        assert (holder.exception() is not None) == (how == "exception")
    await spin()

    assert queued.done()
    assert queued.result()[-1] == {"type": "done", "stop_reason": "stop"}


async def test_cancel_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    one_slot(monkeypatch)
    FakeClock(monkeypatch)
    held = Held()
    settings = build_settings()
    gateway = gateway_over(settings, Kong(answer=first_then_ok(held)))
    holder = asyncio.create_task(collect(gateway, make_request(settings)))
    await spin()
    queued = asyncio.create_task(collect(gateway, make_request(settings)))
    await spin()
    assert not queued.done()

    holder.cancel()
    await spin()

    assert holder.cancelled()
    assert queued.done()
    assert queued.result()[-1] == {"type": "done", "stop_reason": "stop"}


async def test_disconnect_frees_the_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    one_slot(monkeypatch)
    held = Held()
    settings = build_settings()
    gateway = gateway_over(settings, Kong(answer=first_then_ok(held)))
    deps = build_deps(gateway=gateway)
    events = await start(deps)
    await anext(events)
    await events.aclose()  # type: ignore[attr-defined]
    await entered(held)
    queued = asyncio.create_task(collect(gateway, make_request(settings)))
    await spin()
    assert not queued.done()  # the turn goes on and keeps its slot

    held.release.set()
    await finish(deps)
    async with asyncio.timeout(5):
        assert (await queued)[-1] == {"type": "done", "stop_reason": "stop"}


async def test_slot_held_through_degrade(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.errors import Busy

    one_slot(monkeypatch)
    monkeypatch.setenv("LLM_QUEUE_WAIT_MS", "10")
    held = Held()
    settings = build_settings()
    gateway = gateway_over(settings, Kong(answer=status(500), degrade=held))
    holder = asyncio.create_task(collect(gateway, make_request(settings)))
    await entered(held)

    async with asyncio.timeout(5):
        with pytest.raises(Busy):
            await collect(gateway, make_request(settings))

    held.release.set()
    await holder
