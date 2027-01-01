"""The token shed ladder: one level per model, on an injected clock (E2-T12)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from src.config import Settings
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.shed import ShedLadder
from src.llm_gateway.transport import KongTransport, build_http_client
from src.llm_gateway.types import Role
from tests.llm_gateway.support import (
    ANSWER,
    AlwaysAllowBudget,
    FakeLedger,
    ManualClock,
    build_settings,
    collect,
    drain,
    make_request,
    read_head,
    send_stream,
    sse_lines,
    sse_reply,
    stub_server,
)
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


@pytest.mark.parametrize("end", [60.0, None], ids=["end_time", "no_end_time"])
@pytest.mark.parametrize(("role", "model"), [("answer", "gpt-6.1-terra"), ("aux", "gpt-6-luna")])
def test_late_reply_keeps_a_429_level(role: Role, model: str, end: float | None) -> None:
    clock = ManualClock()
    shed = ShedLadder(clock)
    headers = {} if end is None else {"retry-after": str(end)}
    shed.observe(role, model, httpx.Response(429, headers=headers, json=SLOW_DOWN))
    clock.now = 5.0
    late = tokens(1000, **{"x-ratelimit-reset-tokens": "120ms"})
    shed.observe(role, model, httpx.Response(200, headers=late))

    clock.now = (end or 10.0) - 0.1
    level = shed.level(model)
    assert level is not None
    assert level.until == end
    assert level.started == 0.0


async def test_slow_down_keeps_refused() -> None:
    kong = Kong()
    settings, gateway, _ = build(kong)
    await rerank(gateway, kong, aux_reply(429))
    await rerank(gateway, kong, lambda: httpx.Response(429, json=SLOW_DOWN))
    kong.answer = status(500)

    assert await ask(gateway, settings) == [D2, DR]


async def test_luna_slow_down_keeps_degrade() -> None:
    kong = Kong(answer=status(500), degrade=lambda: httpx.Response(429, json=SLOW_DOWN))
    settings, gateway, _ = build(kong)
    await ask(gateway, settings)
    assert gateway.optional_aux_allowed() is False
    kong.take()

    await ask(gateway, settings)

    assert kong.take() == ["answer", "answer", "degrade"]


def test_huge_retry_after_is_capped() -> None:
    clock = ManualClock()
    shed = ShedLadder(clock)
    huge = httpx.Response(429, headers={"retry-after": "1e308"}, json=SLOW_DOWN)
    shed.observe("answer", "gpt-6.1-terra", huge)

    clock.now = 3599.9
    assert shed.allows("answer", "gpt-6.1-terra") is False
    clock.now = 3600.0
    assert shed.allows("answer", "gpt-6.1-terra") is True


def slow_down(retry_after: str) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": retry_after}, json=SLOW_DOWN)


def test_late_reply_after_10s_keeps_a_429_end_time() -> None:
    clock = ManualClock()
    shed = ShedLadder(clock)
    shed.observe("answer", "gpt-6.1-terra", slow_down("60"))
    clock.now = 30.0
    late = tokens(1000, **{"x-ratelimit-reset-tokens": "120ms"})
    shed.observe("answer", "gpt-6.1-terra", httpx.Response(200, headers=late))

    clock.now = 59.9
    assert shed.allows("answer", "gpt-6.1-terra") is False
    clock.now = 60.0
    assert shed.allows("answer", "gpt-6.1-terra") is True


def test_newer_429_moves_the_end_later() -> None:
    clock = ManualClock()
    shed = ShedLadder(clock)
    shed.observe("answer", "gpt-6.1-terra", slow_down("5"))
    clock.now = 4.0
    shed.observe("answer", "gpt-6.1-terra", slow_down("60"))

    clock.now = 63.9
    assert shed.allows("answer", "gpt-6.1-terra") is False
    clock.now = 64.0
    assert shed.allows("answer", "gpt-6.1-terra") is True


# Real sockets: a `MockTransport` body is already read, so it proves nothing about the read.
Answer429 = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@contextlib.asynccontextmanager
async def real_kong(
    monkeypatch: pytest.MonkeyPatch, answer: Answer429
) -> AsyncIterator[tuple[Settings, LLMGateway, list[str]]]:
    routes: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line, headers = await read_head(reader)
        await reader.readexactly(int(headers["content-length"]))
        routes.append(request_line.split()[1].rsplit("/", 1)[-1])
        if routes[-1] == "answer":
            await answer(reader, writer)
        else:
            await send_stream(writer, sse_lines([ANSWER]))

    async with stub_server(handle) as base_url:
        monkeypatch.setenv("KONG_LLM_BASE_URL", base_url)
        settings = build_settings()
        async with build_http_client() as http:
            transport = KongTransport(settings, http, FakeLedger())
            yield settings, LLMGateway(transport, settings, AlwaysAllowBudget()), routes
            await drain(transport)


HEAD_429 = b"HTTP/1.1 429 Too Many Requests\r\nConnection: close\r\n"


def whole_429(body: dict[str, Any]) -> Answer429:
    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = json.dumps(body).encode()
        writer.write(HEAD_429 + f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw)
        with contextlib.suppress(ConnectionError):  # the client may stop reading at its cap
            await writer.drain()

    return answer


def drip_429(started: asyncio.Event) -> Answer429:
    """A `slow_down` body, one byte each 0.1 s: no single read is slow, the whole takes over 3 s."""

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raw = json.dumps(SLOW_DOWN).encode()
        writer.write(HEAD_429 + f"Content-Length: {len(raw)}\r\n\r\n".encode())
        for byte in raw:
            if reader.at_eof():
                return
            writer.write(bytes([byte]))
            started.set()
            await asyncio.sleep(0.1)

    return answer


async def test_slow_down_over_http(monkeypatch: pytest.MonkeyPatch) -> None:
    async with real_kong(monkeypatch, whole_429(SLOW_DOWN)) as (settings, gateway, routes):
        await ask(gateway, settings)
        assert routes == ["answer", "degrade"]
        routes.clear()

        await ask(gateway, settings)

        assert routes == ["degrade"]


async def test_too_big_429_body_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    big = {**SLOW_DOWN, "pad": "x" * 100_000}
    async with real_kong(monkeypatch, whole_429(big)) as (settings, gateway, routes):
        await ask(gateway, settings)
        routes.clear()

        await ask(gateway, settings)

        assert routes == ["answer", "degrade"]


async def test_dripped_429_body_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    async with real_kong(monkeypatch, drip_429(asyncio.Event())) as (settings, gateway, routes):
        async with asyncio.timeout(2.5):
            events = await ask(gateway, settings)

        assert events[0] == D1
        assert events[-1] == {"type": "done", "stop_reason": "stop"}
        assert routes == ["answer", "degrade"]
        assert gateway._shed.level(settings.answer_model) is None


async def test_cancel_during_429_body(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    async with real_kong(monkeypatch, drip_429(started)) as (settings, gateway, routes):
        turn = asyncio.create_task(ask(gateway, settings))
        async with asyncio.timeout(2):
            await started.wait()
        await asyncio.sleep(0.1)  # the client is in the read
        turn.cancel()

        with pytest.raises(asyncio.CancelledError):
            await turn

        assert routes == ["answer"]
