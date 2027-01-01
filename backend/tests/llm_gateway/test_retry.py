from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

from src.config import Settings
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KONG_MAX_BODY_BYTES, KongTransport, build_http_client
from tests.llm_gateway.support import (
    ANSWER,
    HEAD,
    HEADERS,
    S0,
    S1,
    TAIL,
    USAGE_EVENT,
    A,
    AlwaysAllowBudget,
    B,
    Event,
    FakeLedger,
    build_settings,
    chunk,
    collect,
    done,
    error,
    gateway_over,
    make_request,
    passage,
    read_head,
    refusal,
    reply,
    send_stream,
    sse_lines,
    sse_reply,
    stub_server,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
OK = [*A, *B, USAGE_EVENT, done("stop")]
UNAVAILABLE = [error("UNAVAILABLE")]
INTERRUPTED = [*A, error("UPSTREAM_INTERRUPTED")]
# Terra gave no token, so luna answers (E2-T12).
TO_LUNA = [{"type": "degraded", "reason": "answer_model_unavailable"}, *OK]

Reply = Callable[[], httpx.Response]


def status(code: int, **headers: str) -> Reply:
    return lambda: httpx.Response(code, headers=headers)


def ok() -> httpx.Response:
    return sse_reply([ANSWER])


def read_error() -> httpx.Response:
    raise httpx.ReadError("dropped")


def drop_before_first_token() -> httpx.Response:
    return reply([chunk({"role": "assistant"})], raises=httpx.RemoteProtocolError("closed"))


def drop_after_delta() -> httpx.Response:
    return reply([chunk({"content": HEAD + S0})], raises=httpx.RemoteProtocolError("closed"))


def no_finish_reason() -> httpx.Response:
    return reply(sse_lines([HEAD + S0], finish=None, usage=None))


def drop_after_refusal() -> httpx.Response:
    return reply([chunk({"refusal": "no"})], raises=httpx.RemoteProtocolError("closed"))


class CloseFails(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for item in self._chunks:
            yield item

    async def aclose(self) -> None:
        raise httpx.ReadError("close failed")


def bad_request_close_fails() -> httpx.Response:
    return httpx.Response(400, stream=CloseFails())


def full_answer_close_fails() -> httpx.Response:
    # The bad bytes after [DONE] leave the body unread, so the close is still ours to make.
    stream = CloseFails(*sse_lines([ANSWER]), b"\xff\n")
    return httpx.Response(200, headers=HEADERS, stream=stream)


# id -> (role, replies in order, calls, events, minimum gap in seconds)
CASES: dict[str, tuple[str, list[Reply], int, list[Event], float]] = {
    "500_then_200": ("answer", [status(500), ok], 2, OK, 0.299),
    "503_then_200": ("degrade", [status(503), ok], 2, OK, 0.299),
    "500_500": ("answer", [status(500), status(500)], 3, TO_LUNA, 0.299),
    "429_after_1": ("answer", [status(429, **{"retry-after": "1"}), ok], 2, OK, 0.999),
    "429_after_1.5": ("answer", [status(429, **{"retry-after": "1.5"}), ok], 2, OK, 1.499),
    "429_negative": ("answer", [status(429, **{"retry-after": "-1"})], 2, TO_LUNA, 0),
    "429_after_5": ("answer", [status(429, **{"retry-after": "5"})], 2, TO_LUNA, 0),
    "429_no_header": ("answer", [status(429)], 2, TO_LUNA, 0),
    "429_not_a_number": ("answer", [status(429, **{"retry-after": "soon"})], 2, TO_LUNA, 0),
    "400": ("answer", [status(400)], 1, UNAVAILABLE, 0),
    "400_close_fails": ("answer", [bad_request_close_fails], 1, UNAVAILABLE, 0),
    "404": ("answer", [status(404)], 1, UNAVAILABLE, 0),
    "kong_413": ("answer", [status(413)], 1, UNAVAILABLE, 0),
    "307": ("answer", [status(307, location="http://elsewhere/")], 1, UNAVAILABLE, 0),
    "aux_500": ("aux", [status(500)], 1, UNAVAILABLE, 0),
    "offline_500": ("offline", [status(500)], 1, UNAVAILABLE, 0),
    "aux_read_error": ("aux", [read_error], 1, UNAVAILABLE, 0),
    "read_error_then_200": ("answer", [read_error, ok], 2, OK, 0.299),
    "read_error_twice": ("answer", [read_error, read_error], 3, TO_LUNA, 0),
    "500_then_read_error": ("answer", [status(500), read_error], 3, TO_LUNA, 0),
    "drop_before_first_token": ("answer", [drop_before_first_token, ok], 2, OK, 0.299),
    "drop_after_delta": ("answer", [drop_after_delta], 1, INTERRUPTED, 0),
    "no_finish_reason": ("answer", [no_finish_reason], 1, INTERRUPTED, 0),
    "drop_after_refusal": (
        "answer",
        [drop_after_refusal],
        1,
        [refusal("POLICY"), error("UPSTREAM_INTERRUPTED")],
        0,
    ),
    "close_fails_after_answer": ("answer", [full_answer_close_fails], 1, OK, 0),
}


@pytest.mark.parametrize("case", list(CASES))
async def test_retry_rules(case: str) -> None:
    role, replies, calls, expected, gap = CASES[case]
    settings = build_settings()
    times: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        times.append(time.monotonic())
        # A call too many gets a good answer, so it shows in the count and the events.
        return (replies[len(times) - 1] if len(times) <= len(replies) else ok)()

    events = await collect(gateway_over(settings, handler), make_request(settings, role))

    assert len(times) == calls
    assert events == expected
    if gap:
        assert times[1] - times[0] >= gap


async def test_response_closed_when_consumer_stops_early() -> None:
    settings = build_settings()
    response = sse_reply([HEAD + S0, "," + S1 + TAIL])
    events = gateway_over(settings, lambda _: response).stream(make_request(settings))

    await anext(events)
    assert not response.is_closed
    await events.aclose()  # type: ignore[attr-defined]

    assert response.is_closed


class Hangs(httpx.AsyncByteStream):
    """Yields a token (no event yet), then waits; closing it fails."""

    def __init__(self, reading: asyncio.Event) -> None:
        self.reading = reading

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield chunk({"content": HEAD})
        self.reading.set()
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        raise httpx.ReadError("close failed")


@pytest.mark.parametrize("how", ["cancel", "deadline"])
async def test_cancel_survives_a_failing_close(how: str) -> None:
    settings = build_settings()
    reading = asyncio.Event()
    calls = 0
    deadline = asyncio.timeout(None)

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, headers=HEADERS, stream=Hangs(reading)) if calls == 1 else ok()

    async def consume() -> object:
        if how == "deadline":
            async with deadline:
                return await collect(gateway_over(settings, handler), make_request(settings))
        return await collect(gateway_over(settings, handler), make_request(settings))

    task = asyncio.create_task(consume())
    async with asyncio.timeout(5):
        await reading.wait()
    if how == "cancel":
        task.cancel()
    else:
        deadline.reschedule(asyncio.get_running_loop().time())
    finished, _ = await asyncio.wait({task}, timeout=5)

    assert finished
    assert calls == 1
    with pytest.raises(asyncio.CancelledError if how == "cancel" else TimeoutError):
        await task


async def test_client_has_no_transport_retries() -> None:
    async with build_http_client() as http:
        assert http._transport._pool._retries == 0  # type: ignore[attr-defined]
        assert http.trust_env is False
    assert KONG_MAX_BODY_BYTES == 1_048_576
    dockerfile = (REPO_ROOT / "kong" / "Dockerfile").read_text(encoding="utf-8")
    assert "KONG_NGINX_HTTP_CLIENT_MAX_BODY_SIZE=1m" in dockerfile


async def test_client_has_no_connection_limit() -> None:
    async with build_http_client() as http:
        assert http._transport._pool._max_connections == sys.maxsize  # type: ignore[attr-defined]


# ---- real servers --------------------------------------------------------------------------


def _settings_for(monkeypatch: pytest.MonkeyPatch, base_url: str) -> Settings:
    monkeypatch.setenv("KONG_LLM_BASE_URL", base_url)
    return build_settings()


async def _events_over_real_client(settings: Settings, text: str = "Text.") -> list[Event]:
    request = make_request(settings, passages=[passage("S1", text), passage("S2")])
    async with build_http_client() as http:
        return await collect(
            LLMGateway(KongTransport(settings, http, FakeLedger()), settings, AlwaysAllowBudget()),
            request,
        )


async def test_early_413_from_real_server_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line, headers = await read_head(reader)
        requests.append(request_line)
        writer.write(
            b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
        # As nginx does: without the drain httpx may see a ReadError and rightly retry.
        await reader.readexactly(int(headers["content-length"]))

    async with stub_server(handle) as base_url:
        settings = _settings_for(monkeypatch, base_url)
        events = await _events_over_real_client(settings, "x" * 900_000)

    assert events == UNAVAILABLE
    assert requests == ["POST /llm/answer HTTP/1.1"]


async def test_over_cap_body_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    connections: list[int] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.append(1)

    async with stub_server(handle) as base_url:
        settings = _settings_for(monkeypatch, base_url)
        events = await _events_over_real_client(settings, "x" * 1_100_000)

    assert events == UNAVAILABLE
    assert connections == []


async def test_real_dropped_connection_retries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line, headers = await read_head(reader)
        await reader.readexactly(int(headers["content-length"]))
        requests.append(request_line)
        if len(requests) > 1:  # the first connection closes with no answer
            await send_stream(writer, sse_lines([ANSWER]))

    async with stub_server(handle) as base_url:
        settings = _settings_for(monkeypatch, base_url)
        events = await _events_over_real_client(settings)

    # The stub sends no rate-limit headers.
    usage = {
        **USAGE_EVENT,
        "ratelimit_limit_tokens": None,
        "ratelimit_remaining_tokens": None,
        "ratelimit_reset_tokens": None,
    }
    assert events == [*A, *B, usage, done("stop")]
    assert len(requests) == 2
