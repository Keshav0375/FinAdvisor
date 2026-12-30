"""The only code that sends HTTP to Kong (arch 12.1, ADR-054)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import structlog

from src.config import Settings
from src.llm_gateway.meter import Ledger, cost_usd
from src.llm_gateway.openai_adapter import usage_event
from src.llm_gateway.parser import MAX_SSE_LINE_BYTES
from src.llm_gateway.types import Role
from src.observability.tracing import user_hash

# Mirrors KONG_NGINX_HTTP_CLIENT_MAX_BODY_SIZE=1m in kong/Dockerfile.
KONG_MAX_BODY_BYTES = 1_048_576
# Safety limits, not tunables (ASSUMPTION): the caller's wait, and the write's own limit.
LEDGER_WAIT_S = 0.1
LEDGER_WRITE_LIMIT_S = 5.0
# The same set as kong/plugins/langfuse-tracer accepts. 128 is an ASSUMPTION.
_HEADER_VALUE = re.compile(r"[A-Za-z0-9._:-]{1,128}")

log = structlog.get_logger()


def build_http_client() -> httpx.AsyncClient:
    # A proxy taken from the environment would read the key and the prompts.
    return httpx.AsyncClient(trust_env=False)


def _ids(
    request_id: str | None, tenant_id: UUID | None, turn_id: UUID | None, month: date | None
) -> dict[str, Any]:
    """Each argument, else its contextvar. Raw values: a bad one must not fail the call."""
    bound = structlog.contextvars.get_contextvars()
    return {
        "request_id": request_id or bound.get("request_id"),
        "tenant_id": tenant_id or bound.get("tenant_id"),
        "turn_id": turn_id or bound.get("turn_id"),
        "month": month or bound.get("budget_month"),
    }


def _trace_headers(role: Role, ids: dict[str, Any], prompt_version: str | None) -> dict[str, str]:
    """The `X-FA-*` headers and `traceparent`. Never raises; an unsafe value is left out."""
    headers = {"X-FA-Trace-Sample": "1"}
    try:
        bound = structlog.contextvars.get_contextvars()
        if bound.get("trace_sample") is False:
            headers["X-FA-Trace-Sample"] = "0"
        tenant_id = ids["tenant_id"]
        values = {
            "X-FA-Request-Id": ids["request_id"],
            "X-FA-Tenant-Hash": None if tenant_id is None else user_hash(str(tenant_id)),
            "X-FA-Prompt-Version": prompt_version if role in ("answer", "degrade") else None,
            "traceparent": bound.get("traceparent"),
        }
        headers.update(
            (name, value)
            for name, value in values.items()
            if isinstance(value, str) and _HEADER_VALUE.fullmatch(value)
        )
    except Exception as exc:
        log.warning("trace_headers_failed", error=type(exc).__name__)
    return headers


class _UsageTap:
    """Keeps the `usage` of a stream while its bytes pass to the reader unchanged."""

    def __init__(self) -> None:
        self._tail = b""
        self._usage: object = None

    def attach(self, response: httpx.Response) -> None:
        # The decoded bytes, as the adapter sees them; `response.stream` may still be gzip.
        read = response.aiter_bytes

        async def tapped(chunk_size: int | None = None) -> AsyncIterator[bytes]:
            async for chunk in read(chunk_size):
                self._feed(chunk)
                yield chunk

        response.aiter_bytes = tapped  # type: ignore[method-assign]

    def finish(self) -> object:
        self._read(self._tail)
        return self._usage

    def _feed(self, chunk: bytes) -> None:
        lines = (self._tail + chunk).splitlines(keepends=True)
        self._tail = lines.pop() if lines and not lines[-1].endswith((b"\r", b"\n")) else b""
        for line in lines:
            self._read(line)
        if len(self._tail) > MAX_SSE_LINE_BYTES:
            self._tail = b""

    def _read(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        try:
            data = json.loads(line[5:])
        except (ValueError, RecursionError):
            return
        if (
            isinstance(data, dict)
            and data.get("choices") == []
            and isinstance(data.get("usage"), dict)
        ):
            self._usage = data["usage"]


def _counts(usage: object, role: Role) -> tuple[int, int, int, int] | None:
    """(in, cached, cache write, out), or None when `usage` cannot price the call."""
    if not isinstance(usage, dict):
        return None
    tokens_in = usage.get("prompt_tokens")
    if type(tokens_in) is not int or tokens_in <= 0:
        return None
    tokens_out = 0 if role == "embeddings" else usage.get("completion_tokens")
    if type(tokens_out) is not int or tokens_out < 0:
        return None
    details = usage_event(usage, httpx.Headers())
    return tokens_in, details.tokens_cached_in, details.cache_write_tokens, tokens_out


class KongTransport:
    def __init__(self, settings: Settings, http: httpx.AsyncClient, ledger: Ledger) -> None:
        self._settings = settings
        self._http = http
        self._ledger = ledger
        # Strong references: a write goes on after its caller, and the loop holds only weak ones.
        self._writes: set[asyncio.Task[None]] = set()

    @contextlib.asynccontextmanager
    async def stream(
        self,
        role: Role,
        body: dict[str, Any],
        *,
        request_id: str | None = None,
        tenant_id: UUID | None = None,
        turn_id: UUID | None = None,
        month: date | None = None,
        prompt_version: str | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """The open response, so the caller reads status, headers and the body as it arrives."""
        # Read now: an abandoned stream is closed later, in another task.
        ids = _ids(request_id, tenant_id, turn_id, month)
        headers = _trace_headers(role, ids, prompt_version)
        response = await self._send(role, body, headers, stream=True)
        tap = _UsageTap()
        if response.is_success:
            tap.attach(response)
        try:
            yield response
        finally:
            write = None
            if response.is_success:  # no await before this: a cancel must not skip the write
                write = self._record(response.request, role, body, tap.finish(), ids)
            try:
                await response.aclose()
            finally:
                if write is not None:
                    await asyncio.wait({write}, timeout=LEDGER_WAIT_S)

    async def post_json(
        self,
        role: Role,
        body: dict[str, Any],
        timeout_s: float,
        *,
        request_id: str | None = None,
        tenant_id: UUID | None = None,
        turn_id: UUID | None = None,
        month: date | None = None,
        prompt_version: str | None = None,
    ) -> dict[str, Any]:
        """One call, no retry. Raises `httpx.HTTPStatusError` on a non-2xx reply."""
        ids = _ids(request_id, tenant_id, turn_id, month)
        headers = _trace_headers(role, ids, prompt_version)
        response = await self._send(role, body, headers, stream=False, timeout_s=timeout_s)
        response.raise_for_status()
        usage = None
        try:
            result: dict[str, Any] = response.json()
            if isinstance(result, dict):
                usage = result.get("usage")
            return result
        finally:  # a 2xx was paid for, also when its body cannot be read
            write = self._record(response.request, role, body, usage, ids)
            await asyncio.wait({write}, timeout=LEDGER_WAIT_S)

    def _record(
        self,
        request: httpx.Request,
        role: Role,
        body: dict[str, Any],
        usage: object,
        ids: dict[str, Any],
    ) -> asyncio.Task[None]:
        """Start the ledger write in its own task, which a cancel of the caller does not reach."""
        write = asyncio.create_task(self._append(request, role, body, usage, ids))
        self._writes.add(write)
        write.add_done_callback(self._writes.discard)
        return write

    async def _append(
        self,
        request: httpx.Request,
        role: Role,
        body: dict[str, Any],
        usage: object,
        ids: dict[str, Any],
    ) -> None:
        """Never raises: a ledger error is logged, without any text, and the call stands."""
        model = str(body.get("model"))
        tokens_in = tokens_out = None
        try:
            counts = _counts(usage, role)
            estimated = counts is None
            if counts is None:
                # shortcut: bytes / 3 is the ticket's assumption, not a true bound (a token can be
                # one byte); check against real usage in E9-T1.
                tokens_in = (len(request.content) + 2) // 3
                default_out = (
                    0 if role == "embeddings" else self._settings.answer_max_completion_tokens
                )
                tokens_out = int(body.get("max_completion_tokens") or default_out)
                counts = (tokens_in, 0, tokens_in, tokens_out)  # all input as cache writes
                log.warning(
                    "ledger_usage_missing",
                    request_id=ids["request_id"],
                    model=model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                )
            tokens_in, cached, written, tokens_out = counts
            tenant_id, turn_id, month = ids["tenant_id"], ids["turn_id"], ids["month"]
            async with asyncio.timeout(LEDGER_WRITE_LIMIT_S):
                await self._ledger.append(
                    provider="openai",
                    model=model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost_usd("openai", model, tokens_in, cached, written, tokens_out),
                    request_id=ids["request_id"],
                    tenant_id=None if tenant_id is None else UUID(str(tenant_id)),
                    turn_id=None if turn_id is None else UUID(str(turn_id)),
                    month=None if month is None else date.fromisoformat(str(month)),
                    estimated=estimated,
                )
        except Exception as exc:
            # The class name only: the text of an error can hold what was bound to it.
            log.error(
                "ledger_append_failed",
                request_id=ids["request_id"],
                model=model,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                error=type(exc).__name__,
            )

    async def _send(
        self,
        role: Role,
        body: dict[str, Any],
        headers: dict[str, str],
        *,
        stream: bool,
        timeout_s: float | None = None,
    ) -> httpx.Response:
        request = self._http.build_request(
            "POST",
            f"{self._settings.kong_llm_base_url.rstrip('/')}/{role}",
            json=body,
            headers={
                **headers,
                "apikey": self._settings.kong_llm_api_key.get_secret_value().strip(),
            },
            timeout=httpx.USE_CLIENT_DEFAULT if timeout_s is None else timeout_s,
        )
        # Answered here, not by Kong: its early 413 can be lost as a ReadError and then retried.
        if len(request.content) > KONG_MAX_BODY_BYTES:
            return httpx.Response(413, request=request)
        return await self._http.send(request, stream=stream)
