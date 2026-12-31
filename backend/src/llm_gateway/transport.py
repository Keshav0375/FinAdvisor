"""The only code that sends HTTP to Kong (arch 12.1, ADR-054)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Callable
from datetime import date
from decimal import Decimal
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
# A 429 body is read only for its error code, while the turn holds its slot (ASSUMPTION).
ERROR_BODY_LIMIT_S = 1.0
ERROR_BODY_MAX_BYTES = 65_536
# The same set as kong/plugins/langfuse-tracer accepts. 128 is an ASSUMPTION.
_HEADER_VALUE = re.compile(r"[A-Za-z0-9._:-]{1,128}")

log = structlog.get_logger()


def build_http_client() -> httpx.AsyncClient:
    # A proxy taken from the environment would read the key and the prompts.
    return httpx.AsyncClient(
        trust_env=False,
        # The gateway's answer slot is the guard; 100 streams must not starve the rerank.
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=20),
    )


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


def _turn_key(turn_id: object) -> str | None:
    """None: no turn, or a bad one; the ledger write reports it."""
    if turn_id is None:
        return None
    try:
        return str(UUID(str(turn_id)))
    except ValueError:
        return None


def _parsed[T](field: str, value: object, parse: Callable[[str], T]) -> T | None:
    """One id of a ledger row. A bad one is left out, so the row is still written."""
    if value is None:
        return None
    try:
        return parse(str(value))
    except ValueError:
        log.error("ledger_bad_id", field=field)  # never the value
        return None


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
    cached, written = details.tokens_cached_in, details.cache_write_tokens
    # A part of the input: more would write a row no tenant total can hold.
    if not (0 <= cached <= tokens_in and 0 <= written <= tokens_in):
        return None
    return tokens_in, cached, written, tokens_out


class KongTransport:
    def __init__(self, settings: Settings, http: httpx.AsyncClient, ledger: Ledger) -> None:
        self._settings = settings
        self._http = http
        self._ledger = ledger
        # Strong references: a write goes on after its caller, and the loop holds only weak ones.
        # Each with the turn it writes for.
        self._writes: dict[asyncio.Task[None], str | None] = {}
        # turn -> the calls the provider may bill that have no committed row yet, each with its
        # upper bound, or None when its append failed.
        self._open: dict[str, dict[object, Decimal | None]] = {}
        # A frozen database holds these writes, never the whole pool.
        self._slots = asyncio.Semaphore(settings.db_pool_size)
        # Sees each reply that Kong did not make itself; the gateway's shed ladder sets it.
        self.on_response: Callable[[Role, str, httpx.Response], None] | None = None

    async def drain(self, turn_id: UUID | None = None, *, limit_s: float) -> None:
        """Wait for the pending writes of one turn, or for all. It cancels none of them."""
        writes = [
            task for task, key in self._writes.items() if turn_id is None or key == str(turn_id)
        ]
        if writes:
            await asyncio.wait(writes, timeout=limit_s)

    def missing_usd(self, turn_id: UUID) -> Decimal | None:
        """What may have been billed with no ledger row. None: an append failed, amount unknown."""
        total = Decimal(0)
        for bound in self._open.get(str(turn_id), {}).values():
            if bound is None:
                return None
            total += bound
        return total

    def forget(self, turn_id: UUID) -> None:
        self._open.pop(str(turn_id), None)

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
        turn = _turn_key(ids["turn_id"])
        response = await self._send(role, body, headers, turn, stream=True)
        tap = _UsageTap()
        if response.is_success:
            tap.attach(response)
        try:
            if response.status_code == 429:
                await _read_error_body(response)
            self._observe(role, body, response)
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
        turn = _turn_key(ids["turn_id"])
        response = await self._send(role, body, headers, turn, stream=False, timeout_s=timeout_s)
        self._observe(role, body, response)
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

    def _observe(self, role: Role, body: dict[str, Any], response: httpx.Response) -> None:
        if self.on_response is not None and not _kong_made(response):
            self.on_response(role, str(body.get("model")), response)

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
        self._writes[write] = _turn_key(ids["turn_id"])
        write.add_done_callback(lambda done: self._writes.pop(done, None))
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
                tokens_in, tokens_out = self._bound_tokens(request, role, body)
                counts = (tokens_in, 0, tokens_in, tokens_out)  # all input as cache writes
                log.warning(
                    "ledger_usage_missing",
                    request_id=ids["request_id"],
                    model=model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                )
            tokens_in, cached, written, tokens_out = counts
            tenant_id = _parsed("tenant_id", ids["tenant_id"], UUID)
            turn_id = _parsed("turn_id", ids["turn_id"], UUID)
            month = _parsed("month", ids["month"], date.fromisoformat)
            async with asyncio.timeout(LEDGER_WRITE_LIMIT_S), self._slots:
                await self._ledger.append(
                    provider="openai",
                    model=model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost_usd("openai", model, tokens_in, cached, written, tokens_out),
                    request_id=ids["request_id"],
                    tenant_id=tenant_id,
                    turn_id=turn_id,
                    month=month,
                    estimated=estimated,
                )
            self._close_call(request)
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
            self._fail_call(request)

    def _close_call(self, request: httpx.Request) -> None:
        """The call owes nothing more: its row is committed, or nothing was billed."""
        turn, call = request.extensions.get("fa_call", (None, None))
        if turn in self._open:
            self._open[turn].pop(call, None)

    def _fail_call(self, request: httpx.Request) -> None:
        turn, call = request.extensions.get("fa_call", (None, None))
        if call in self._open.get(turn, {}):  # not after `forget`
            self._open[turn][call] = None

    def _bound_tokens(
        self, request: httpx.Request, role: Role, body: dict[str, Any]
    ) -> tuple[int, int]:
        """The most one call can be billed for: a token is at least one byte; E9-T1 checks."""
        default_out = 0 if role == "embeddings" else self._settings.answer_max_completion_tokens
        return len(request.content), int(body.get("max_completion_tokens") or default_out)

    async def _send(
        self,
        role: Role,
        body: dict[str, Any],
        headers: dict[str, str],
        turn: str | None,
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
        if turn is not None:
            n, out = self._bound_tokens(request, role, body)
            call = object()
            bound = cost_usd("openai", str(body.get("model")), n, 0, n, out)
            # Filed before the send, with no await between: a cancel at any point leaves it.
            self._open.setdefault(turn, {})[call] = bound
            request.extensions["fa_call"] = (turn, call)
        try:
            response = await self._http.send(request, stream=stream)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            self._close_call(request)  # never reached the server
            raise
        if _unbilled(response):
            self._close_call(request)
        return response


async def _read_error_body(response: httpx.Response) -> None:
    """Keep the body for its error code. Cut, slow or too big leaves it unread: code unknown."""
    body = bytearray()
    with contextlib.suppress(httpx.RequestError, TimeoutError):
        async with asyncio.timeout(ERROR_BODY_LIMIT_S):  # in total; httpx limits only each read
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > ERROR_BODY_MAX_BYTES:
                    return
        response._content = bytes(body)  # what `aread` sets; it has no size limit


def _kong_made(response: httpx.Response) -> bool:
    """Kong answered without proxying."""
    return "x-kong-response-latency" in response.headers


def _unbilled(response: httpx.Response) -> bool:
    """A reply that proves the provider billed nothing. Every other outcome may be billed."""
    status = response.status_code
    if status < 500:
        return not response.is_success
    if _kong_made(response):
        return True
    return status in (502, 503, 504) and response.headers.get("server", "").startswith("awselb/")
