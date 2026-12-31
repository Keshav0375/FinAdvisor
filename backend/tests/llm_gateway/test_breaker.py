"""One circuit breaker per model, on an injected clock (E2-T12)."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from src.config import Settings
from src.llm_gateway.breaker import Breaker
from src.llm_gateway.gateway import LLMGateway
from tests.llm_gateway.support import (
    HEAD,
    A,
    Event,
    ManualClock,
    collect,
    error,
    make_request,
    sse_reply,
)
from tests.llm_gateway.test_degrade import (
    Held,
    Kong,
    build,
    entered,
    no_backoff,  # noqa: F401  (fixture)
    trip,
)
from tests.llm_gateway.test_retry import drop_after_delta, ok, status
from tests.llm_gateway.test_retry_top_up import TopUps

pytestmark = pytest.mark.usefixtures("no_backoff")


def malformed() -> object:
    return sse_reply([HEAD])


async def until_error(gateway: LLMGateway, settings: Settings) -> list[Event]:
    """Read as the pipeline does: close the stream at its `error` event."""
    events: list[Event] = []
    async with contextlib.aclosing(gateway.stream(make_request(settings))) as stream:
        async for event in stream:
            events.append(event.model_dump(mode="json"))
            if event.type == "error":
                break
    return events


async def turn(gateway: LLMGateway, settings: Settings, kong: Kong) -> list[str]:
    """The routes of one whole turn."""
    await collect(gateway, make_request(settings))
    return kong.take()


async def open_at_zero() -> tuple[Settings, LLMGateway, ManualClock, Kong]:
    kong = Kong()
    settings, gateway, clock = build(kong)
    await trip(settings, gateway, kong)
    return settings, gateway, clock, kong


async def test_opens_after_5_in_30s() -> None:
    budget = TopUps()
    kong = Kong(answer=status(500))
    settings, gateway, _ = build(kong, budget)

    routes, top_ups = [], []
    for _ in range(4):
        budget.calls.clear()
        routes.append(await turn(gateway, settings, kong))
        top_ups.append(len(budget.calls))

    assert [r.count("answer") for r in routes] == [2, 2, 1, 0]
    assert top_ups[2] == 1  # the fallback's only, none for a retry


async def test_half_open_probe() -> None:
    settings, gateway, clock, kong = await open_at_zero()
    kong.answer = ok
    clock.now = 29.9
    assert await turn(gateway, settings, kong) == ["degrade"]
    clock.now = 30.0
    assert await turn(gateway, settings, kong) == ["answer"]

    kong.answer = status(500)  # closed again: one failed turn does not reopen
    assert (await turn(gateway, settings, kong)).count("answer") == 2
    assert "answer" in await turn(gateway, settings, kong)


async def test_window() -> None:
    kong = Kong(answer=status(500))
    settings, gateway, clock = build(kong)
    for at in (0.0, 20.0, 31.0):
        clock.now = at
        assert (await turn(gateway, settings, kong)).count("answer") == 2

    assert "answer" in await turn(gateway, settings, kong)


async def test_429_does_not_open() -> None:
    kong = Kong(answer=status(429))
    settings, gateway, _ = build(kong)
    for _ in range(10):
        await turn(gateway, settings, kong)

    assert await turn(gateway, settings, kong) == ["answer", "degrade"]


async def test_drop_counts_when_caller_stops_at_error() -> None:
    kong = Kong(answer=drop_after_delta)
    settings, gateway, _ = build(kong)
    for _ in range(5):
        assert await until_error(gateway, settings) == [*A, error("UPSTREAM_INTERRUPTED")]
    kong.take()

    assert await turn(gateway, settings, kong) == ["degrade"]


async def test_dropped_probe_reopens() -> None:
    settings, gateway, clock, kong = await open_at_zero()
    kong.answer = drop_after_delta
    clock.now = 30.0
    await until_error(gateway, settings)
    assert kong.take() == ["answer"]

    kong.answer = ok
    for at in (30.0, 59.9):
        clock.now = at
        assert await turn(gateway, settings, kong) == ["degrade"]
    clock.now = 60.0
    assert await turn(gateway, settings, kong) == ["answer"]


async def test_malformed_probe_closes() -> None:
    settings, gateway, clock, kong = await open_at_zero()
    kong.answer = malformed
    clock.now = 30.0
    events = await until_error(gateway, settings)
    assert events[-1] == error("MALFORMED_OUTPUT")
    assert kong.take() == ["answer"]

    kong.answer = status(500)
    assert (await turn(gateway, settings, kong)).count("answer") == 2
    assert "answer" in await turn(gateway, settings, kong)


async def test_cancelled_probe_does_not_block() -> None:
    settings, gateway, clock, kong = await open_at_zero()
    held = Held()
    kong.answer = held
    clock.now = 30.0
    task = asyncio.create_task(collect(gateway, make_request(settings)))
    await entered(held)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    kong.take()

    kong.answer = ok
    assert await turn(gateway, settings, kong) == ["answer"]


async def test_one_probe_at_a_time() -> None:
    settings, gateway, clock, kong = await open_at_zero()
    held = Held()
    kong.answer = held
    clock.now = 30.0
    probe = asyncio.create_task(collect(gateway, make_request(settings)))
    await entered(held)

    async with asyncio.timeout(5):
        await collect(gateway, make_request(settings))
    held.release.set()
    await probe

    assert kong.take() == ["answer", "degrade"]


def test_late_failure_does_not_extend_open_time() -> None:
    clock = ManualClock()
    breaker = Breaker(1, 30, clock)
    first, late = breaker.start(), breaker.start()
    assert first == late == "call"
    breaker.finish("call", False)  # opens at 0
    clock.now = 20.0
    breaker.finish("call", False)  # sent before it opened

    clock.now = 30.0
    assert breaker.start() == "probe"
