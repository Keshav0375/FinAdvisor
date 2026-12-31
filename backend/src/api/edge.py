"""The api edge (ADR-070, arch 08 8.3 rows 2 to 7): one plain ASGI middleware."""

from __future__ import annotations

import re
import uuid
from time import monotonic, perf_counter

import structlog
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.api.envelope import error_response
from src.config import Settings
from src.observability.logging import bind_request_context

log = structlog.get_logger()

_FORGEABLE = frozenset({b"x-user-id", b"x-tenant-id", b"x-forwarded-user", b"traceparent"})
_RESUME_PATH = re.compile(r"/v1/chat/[^/]+/events")


def _forgeable(name: bytes) -> bool:
    name = name.lower().replace(b"_", b"-")
    return name in _FORGEABLE or name.startswith(b"x-fa-")


def _request_id(sent: str) -> str:
    """The client's id only if it is a canonical UUID: it goes into every log line."""
    try:
        if str(uuid.UUID(sent)) == sent.lower():
            return sent
    except ValueError:
        pass
    return str(uuid.uuid4())


def _replay(body: bytes, receive: Receive) -> Receive:
    """The body that was already read, then the server again, so a disconnect still arrives."""
    pending: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

    async def replay() -> Message:
        return pending.pop() if pending else await receive()

    return replay


def _no_store(send: Send) -> Send:
    """`/v1/` answers hold personal data (arch 17.10); a route's own `Cache-Control` wins."""

    async def no_store(message: Message) -> None:
        if message["type"] == "http.response.start":
            MutableHeaders(scope=message).setdefault("Cache-Control", "no-store")
        await send(message)

    return no_store


class EdgeMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # Fuse counters of this process, for the current minute only.
        self._minute = -1
        self._counts: dict[str, int] = {}

    def _retry_after(self, method: str, path: str, settings: Settings) -> int | None:
        """Count one /v1/ request; the seconds to wait when its group is over the limit."""
        if method == "POST" and path == "/v1/chat":
            group, per_task = "chat", settings.rate_limit_fuse_chat_per_min
        elif method == "GET" and _RESUME_PATH.fullmatch(path):
            group, per_task = "resume", settings.rate_limit_fuse_resume_per_min
        else:
            group, per_task = "other", settings.rate_limit_fuse_other_per_min
        now = int(monotonic())
        if now // 60 != self._minute:
            self._minute, self._counts = now // 60, {}
        self._counts[group] = self._counts.get(group, 0) + 1
        if self._counts[group] <= max(1, per_task // settings.api_workers):
            return None
        return 60 - now % 60

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = perf_counter()
        if scope["path"].startswith("/v1/"):
            send = _no_store(send)  # before `tracked`, so the 500 below gets it too
        # In place: a copy of the scope would lose the `state` that carries `log_ids`.
        scope["headers"] = [(k, v) for k, v in scope["headers"] if not _forgeable(k)]
        request_id = _request_id(Headers(scope=scope).get("x-request-id", ""))
        bind_request_context(request_id=request_id)
        started = finished = False

        def fields() -> dict[str, object]:
            return {
                "method": scope["method"],
                "path": scope["path"],
                "duration_ms": round((perf_counter() - start) * 1000, 1),
                **scope.get("state", {}).get("log_ids", {}),
            }

        async def tracked(message: Message) -> None:
            nonlocal started, finished
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)["X-Request-Id"] = request_id
                log.info("http_request", status=message["status"], **fields())
            elif message["type"] == "http.response.body":
                finished = not message.get("more_body", False)
            await send(message)

        try:
            if scope["path"].startswith("/v1/"):
                settings: Settings = scope["app"].state.settings
                retry_after = self._retry_after(scope["method"], scope["path"], settings)
                if retry_after is not None:
                    refusal = error_response(
                        429,
                        "RATE_LIMITED",
                        "Too many requests. Try again later.",
                        True,
                        {"Retry-After": str(retry_after)},
                    )
                    await refusal(scope, receive, tracked)
                    return
                # Counted before the app is called: inside the app, ChatRoute would turn a
                # refusal from `receive` into 422 or 503.
                limit = settings.request_max_bytes
                try:
                    declared = int(Headers(scope=scope).get("content-length", "0"))
                except ValueError:
                    declared = 0  # the count below decides
                body = bytearray()
                more = declared <= limit
                while more:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    body += message.get("body", b"")
                    more = message.get("more_body", False) and len(body) <= limit
                if max(declared, len(body)) > limit:
                    refusal = error_response(
                        413, "INPUT_TOO_LONG", "The request is too large.", False
                    )
                    await refusal(scope, receive, tracked)
                    return
                receive = _replay(bytes(body), receive)
            await self.app(scope, receive, tracked)
        except Exception:
            # Never re-raised: this is the one reply and the one error line of a failure.
            log.error("unhandled_error", exc_info=True, **fields())
            if not started:
                failed = JSONResponse(
                    {"error": "InternalServerError", "detail": "An unexpected error occurred."},
                    500,
                    {"X-Request-Id": request_id},
                )
                await failed(scope, receive, send)
            elif not finished:
                # End the body: else the server drops the connection and logs a second line.
                await send({"type": "http.response.body", "body": b"", "more_body": False})
