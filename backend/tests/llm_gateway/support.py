"""Fake and real stand-ins for Kong. Everything expected is written here as literals."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx

from src.config import Settings
from src.llm_gateway.budget import Reservation
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport
from src.llm_gateway.types import GatewayPassage, GatewayRequest

if TYPE_CHECKING:
    from src.llm_gateway.budget import Budget

CHUNK_1 = "11111111-1111-1111-1111-111111111111"
CHUNK_2 = "22222222-2222-2222-2222-222222222222"
DOC_1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
DOC_2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

# The compact answer, cut at its natural joints: ANSWER == HEAD + S0 + "," + S1 + TAIL.
HEAD = '{"sufficient":true,"sentences":['
S0 = '{"text":"Alpha é 😀.","citations":[{"source":"S1","quote":"q one"}]}'
S1 = '{"text":"Beta.","citations":[{"source":"S2","quote":"q two"}]}'
TAIL = "]}"
ANSWER = HEAD + S0 + "," + S1 + TAIL

# The ticket's response_format schema, typed out again so the code cannot grade itself.
SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["sufficient", "sentences"],
    "properties": {
        "sufficient": {"type": "boolean"},
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "citations"],
                "properties": {
                    "text": {"type": "string"},
                    "citations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["source", "quote"],
                            "properties": {
                                "source": {
                                    "type": "string",
                                    "enum": ["S1", "S2", "S3", "S4", "S5", "S6"],
                                },
                                "quote": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
    },
}

# Events as `model_dump(mode="json")` shows them.
Event = dict[str, Any]


def delta(sentence: int, text: str, citation_count: int) -> Event:
    return {
        "type": "delta",
        "text": text,
        "sentence": sentence,
        "citation_count": citation_count,
    }


def citation(sentence: int, source: str, quote: str) -> Event:
    chunk_id, doc_version = {"S1": (CHUNK_1, DOC_1), "S2": (CHUNK_2, DOC_2)}[source]
    return {
        "type": "citation",
        "source": source,
        "chunk_id": chunk_id,
        "doc_version": doc_version,
        "quote": quote,
        "sentence": sentence,
    }


def done(stop_reason: str) -> Event:
    return {"type": "done", "stop_reason": stop_reason}


def error(code: str) -> Event:
    return {"type": "error", "code": code}


def refusal(reason: str) -> Event:
    return {"type": "refusal", "reason": reason}


A = [delta(0, "Alpha é 😀.", 1), citation(0, "S1", "q one")]
B = [delta(1, "Beta.", 1), citation(1, "S2", "q two")]
USAGE_EVENT: Event = {
    "type": "usage",
    "tokens_in": 100,
    "tokens_cached_in": 64,
    "cache_write_tokens": 32,
    "tokens_out": 20,
    "ratelimit_limit_tokens": 500000,
    "ratelimit_remaining_tokens": 499000,
    "ratelimit_reset_tokens": "6m0s",
}

RAW_USAGE: dict[str, Any] = {
    "prompt_tokens": 100,
    "completion_tokens": 20,
    "prompt_tokens_details": {"cached_tokens": 64, "cache_write_tokens": 32},
}
HEADERS = {
    "content-type": "text/event-stream",
    "x-ratelimit-limit-tokens": "500000",
    "x-ratelimit-remaining-tokens": "499000",
    "x-ratelimit-reset-tokens": "6m0s",
}
DONE_LINE = b"data: [DONE]\r\n\r\n"


def line(payload: Any) -> bytes:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        raw = text.encode()
    except UnicodeEncodeError:  # a lone surrogate travels as an ASCII \udxxx escape
        raw = json.dumps(payload, separators=(",", ":")).encode()
    return b"data: " + raw + b"\r\n\r\n"


def chunk(delta_: Any, finish: str | None = None) -> bytes:
    return line({"choices": [{"index": 0, "delta": delta_, "finish_reason": finish}]})


def sse_lines(
    content_pieces: list[str],
    finish: str | None = "stop",
    usage: dict[str, Any] | None = RAW_USAGE,
) -> list[bytes]:
    """One network chunk per SSE event: content, finish, usage (`choices: []`), [DONE]."""
    lines = [chunk({"content": piece}) for piece in content_pieces]
    if finish is not None:
        lines.append(chunk({}, finish))
    if usage is not None:
        lines.append(line({"choices": [], "usage": usage}))
    lines.append(DONE_LINE)
    return lines


def reply(
    chunks: list[bytes],
    headers: dict[str, str] = HEADERS,
    raises: Exception | None = None,
    pulled: list[bytes] | None = None,
) -> httpx.Response:
    async def body() -> AsyncIterator[bytes]:
        for item in chunks:
            if pulled is not None:
                pulled.append(item)
            yield item
        if raises is not None:
            raise raises

    return httpx.Response(200, headers=headers, content=body())


def sse_reply(
    content_pieces: list[str],
    finish: str | None = "stop",
    usage: dict[str, Any] | None = RAW_USAGE,
    headers: dict[str, str] = HEADERS,
) -> httpx.Response:
    return reply(sse_lines(content_pieces, finish, usage), headers)


def build_settings() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def passage(label: str, text: str = "Text.", **overrides: Any) -> GatewayPassage:
    second = label == "S2"
    fields: dict[str, Any] = {
        "label": label,
        "chunk_id": UUID(CHUNK_2 if second else CHUNK_1),
        "doc_version": UUID(DOC_2 if second else DOC_1),
        "title": "Title",
        "section_path": "1",
        "text": text,
    }
    return GatewayPassage(**{**fields, **overrides})


def request_fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "request_id": "req-1",
        "tenant_id": UUID("cccccccc-cccc-cccc-cccc-cccccccccccc"),
        "turn_id": UUID("dddddddd-dddd-dddd-dddd-dddddddddddd"),
        "role": "answer",
        "model": "model-under-test",
        "system": "Static policy.",
        "messages": [],
        "passages": [passage("S1"), passage("S2")],
        "question": "What is alpha?",
        "as_of": date(2026, 1, 31),
        "prompt_version": "static_policy_v1",
        "jurisdiction": "CA",
    }
    return {**fields, **overrides}


def make_request(settings: Settings, role: str = "answer", **overrides: Any) -> GatewayRequest:
    if "model" not in overrides:
        overrides["model"] = getattr(settings, f"{role}_model")
    return GatewayRequest(**request_fields(role=role, **overrides))


class FakeLedger:
    """Stands in for `meter.Ledger`: keeps each row, can raise, or wait on `gate`."""

    def __init__(self, error: Exception | None = None, gate: asyncio.Event | None = None) -> None:
        self.error = error
        self.gate = gate
        self.rows: list[dict[str, Any]] = []
        self.started = asyncio.Event()

    async def append(self, **row: Any) -> None:
        await asyncio.sleep(0)  # real I/O yields
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        self.rows.append(row)


class AlwaysAllowBudget:
    """A budget that never refuses, for tests of code that only needs some budget."""

    async def reserve(
        self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal
    ) -> Reservation | None:
        return Reservation(datetime.now(UTC).date().replace(day=1))

    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool:
        return True

    async def settle(self, tenant_id: UUID, turn_id: UUID) -> None:
        return None


async def drain(transport: KongTransport) -> None:
    """Wait for the ledger writes still running."""
    await asyncio.gather(*transport._writes)


class ManualClock:
    """The injected clock of the breaker and the shed ladder; only the test moves `now`."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def gateway_over(
    settings: Settings,
    handler: Callable[[httpx.Request], Any],
    ledger: FakeLedger | None = None,
    budget: Budget | None = None,
    clock: Callable[[], float] | None = None,
) -> LLMGateway:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = KongTransport(settings, http, ledger or FakeLedger())
    extra: dict[str, Any] = {} if clock is None else {"clock": clock}
    return LLMGateway(transport, settings, budget or AlwaysAllowBudget(), **extra)


async def collect(gateway: LLMGateway, request: GatewayRequest) -> list[Event]:
    return [event.model_dump(mode="json") async for event in gateway.stream(request)]


Handle = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@contextlib.asynccontextmanager
async def stub_server(handle: Handle) -> AsyncIterator[str]:
    """A real HTTP server; yields its base URL. `handle` answers one connection, then it closes."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await handle(reader, writer)
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        # `localhost`, not 127.0.0.1: the URL rule of KONG_LLM_BASE_URL refuses the address.
        yield f"http://localhost:{server.sockets[0].getsockname()[1]}/llm"
    finally:
        server.close()
        await server.wait_closed()


async def read_head(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    """The request line and the headers (names lower-cased); the body stays unread."""
    head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
    pairs = (item.split(":", 1) for item in head[1:] if item)
    return head[0], {name.lower(): value.strip() for name, value in pairs}


async def send_stream(
    writer: asyncio.StreamWriter, chunks: list[bytes], headers: dict[str, str] | None = None
) -> None:
    """A chunked 200 event stream, one write per item."""
    extra = "".join(f"{name}: {value}\r\n" for name, value in (headers or {}).items())
    writer.write(
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        b"Transfer-Encoding: chunked\r\nConnection: close\r\n" + extra.encode() + b"\r\n"
    )
    for item in chunks:
        writer.write(f"{len(item):x}\r\n".encode() + item + b"\r\n")
        await writer.drain()
    writer.write(b"0\r\n\r\n")
    await writer.drain()
