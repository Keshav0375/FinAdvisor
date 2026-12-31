"""The token shed ladder: one level per model, on an injected clock (E2-T12)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from src.config import Settings
from src.llm_gateway.gateway import LLMGateway
from tests.llm_gateway.support import ANSWER, collect, make_request, sse_reply
from tests.llm_gateway.test_degrade import (
    D1,
    D2,
    DR,
    Held,
    Kong,
    build,
    entered,
    no_backoff,  # noqa: F401  (fixture)
)
from tests.llm_gateway.test_retry import ok, status

pytestmark = pytest.mark.usefixtures("no_backoff")

AUX_BODY: dict[str, Any] = {"model": "gpt-6-luna", "messages": [{"role": "user", "content": "R."}]}
SLOW_DOWN = {"error": {"code": "slow_down"}}


def tokens(remaining: int, **extra: str) -> dict[str, str]:
    return {
        "x-ratelimit-limit-tokens": "500000",
        "x-ratelimit-remaining-tokens": str(remaining),
        **extra,
    }


LOW = tokens(99999)


def answered(headers: dict[str, str]) -> Callable[[], httpx.Response]:
    return lambda: sse_reply([ANSWER], headers={"content-type": "text/event-stream", **headers})


def aux_reply(code: int = 200, **headers: str) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(code, headers=headers, json={"usage": {"prompt_tokens": 1}})


async def ask(gateway: LLMGateway, settings: Settings) -> list[dict[str, Any]]:
    return await collect(gateway, make_request(settings))


async def rerank(gateway: LLMGateway, reply: Kong, aux: Callable[[], httpx.Response]) -> None:
    reply.aux = aux
    with contextlib.suppress(httpx.HTTPStatusError):
        await gateway._transport.post_json("aux", AUX_BODY, 5)
    reply.take()


# id -> (terra's first reply, the route of the next turn)
FIRST: dict[str, tuple[Callable[[], httpx.Response], list[str]]] = {
    "low_tokens": (answered(LOW), ["degrade"]),
    "slow_down": (lambda: httpx.Response(429, json=SLOW_DOWN), ["degrade"]),
    "at_20_percent": (answered(tokens(100000)), ["answer"]),
}


@pytest.mark.parametrize("case", list(FIRST))
async def test_terra_short_uses_luna(case: str) -> None:
    first, routes = FIRST[case]
    kong = Kong(answer=first)
    settings, gateway, _ = build(kong)
    await ask(gateway, settings)
    kong.take()
    kong.answer = ok

    await ask(gateway, settings)

    assert kong.take() == routes


async def test_luna_short_stops_optional() -> None:
    kong = Kong()
    settings, gateway, _ = build(kong)
    assert gateway.optional_aux_allowed() is True

    await rerank(gateway, kong, aux_reply(**LOW))

    assert gateway.optional_aux_allowed() is False
    kong.answer = status(500)
    events = await ask(gateway, settings)
    assert events[-1] == {"type": "done", "stop_reason": "stop"}
    assert kong.take() == ["answer", "answer", "degrade"]


async def test_both_refuse() -> None:
    kong = Kong(answer=answered(LOW))
    settings, gateway, _ = build(kong)
    await ask(gateway, settings)
    kong.degrade = lambda: httpx.Response(429, headers=LOW)
    assert await ask(gateway, settings) == [D1, D2, DR]
    kong.take()

    assert await ask(gateway, settings) == [D2, DR]
    assert kong.take() == []


async def test_kong_429_starts_no_level() -> None:
    kong_made = {**LOW, "x-kong-response-latency": "0"}
    kong = Kong(answer=lambda: httpx.Response(429, headers=kong_made))
    settings, gateway, _ = build(kong)
    await ask(gateway, settings)
    await rerank(gateway, kong, aux_reply(429, **kong_made))

    assert gateway.optional_aux_allowed() is True
    await ask(gateway, settings)
    assert kong.take() == ["answer", "degrade"]


# id -> (terra's first reply, the time the level ends)
ENDS: dict[str, tuple[Callable[[], httpx.Response], float]] = {
    "reset_tokens": (answered(tokens(99999, **{"x-ratelimit-reset-tokens": "6m0s"})), 360.0),
    "retry_after": (
        lambda: httpx.Response(429, headers={"retry-after": "5"}, json=SLOW_DOWN),
        5.0,
    ),
}


@pytest.mark.parametrize("case", list(ENDS))
async def test_recovery_from_header(case: str) -> None:
    first, end = ENDS[case]
    kong = Kong(answer=first)
    settings, gateway, clock = build(kong)
    await ask(gateway, settings)
    kong.take()
    kong.answer = ok

    clock.now = end - 0.1
    await ask(gateway, settings)
    assert kong.take() == ["degrade"]
    clock.now = end
    await ask(gateway, settings)
    assert kong.take() == ["answer"]


async def shed_with_no_end_time() -> tuple[Settings, LLMGateway, Any, Kong]:
    kong = Kong(answer=answered(LOW))
    settings, gateway, clock = build(kong)
    await ask(gateway, settings)
    kong.take()
    return settings, gateway, clock, kong


async def test_recovery_after_10s() -> None:
    settings, gateway, clock, kong = await shed_with_no_end_time()
    held = Held()
    kong.answer = held
    clock.now = 9.9
    async with asyncio.timeout(5):
        await ask(gateway, settings)
    assert kong.take() == ["degrade"]

    clock.now = 10.0
    test_call = asyncio.create_task(ask(gateway, settings))
    await entered(held)
    async with asyncio.timeout(5):
        await ask(gateway, settings)
    held.release.set()
    await test_call
    assert kong.take() == ["answer", "degrade"]

    kong.answer = ok
    await ask(gateway, settings)
    assert kong.take() == ["answer"]


async def test_cancelled_test_call_does_not_block() -> None:
    settings, gateway, clock, kong = await shed_with_no_end_time()
    held = Held()
    kong.answer = held
    clock.now = 10.0
    test_call = asyncio.create_task(ask(gateway, settings))
    await entered(held)
    test_call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await test_call
    kong.take()
    kong.answer = ok

    clock.now = 15.0
    await ask(gateway, settings)
    assert kong.take() == ["degrade"]
    clock.now = 20.0
    await ask(gateway, settings)
    assert kong.take() == ["answer"]


@pytest.mark.parametrize("case", ["no_end_time", "end_time"])
async def test_late_low_reply_keeps_refused(case: str) -> None:
    kong = Kong()
    settings, gateway, clock = build(kong)
    headers = {"retry-after": "60"} if case == "end_time" else {}
    await rerank(gateway, kong, aux_reply(429, **headers))
    clock.now = 5.0
    await rerank(gateway, kong, aux_reply(**LOW))  # sent before the 429, landed after it
    kong.answer = status(500)

    assert await ask(gateway, settings) == [D2, DR]
    assert kong.take() == ["answer", "answer"]
