"""`POST /v1/chat` and the resume of its stream (arch 06 6.1, 6.2)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.sse import EventSourceResponse
from starlette.exceptions import HTTPException

from src.api.envelope import error_response
from src.api.rate_limit import limit_chat
from src.auth.principal import Principal, get_principal
from src.chat_pipeline.pipeline import ChatDeps, ChatRequest, answer, resume
from src.chat_pipeline.sse import SseEvent, sse_frames
from src.chat_pipeline.turn_stream import parse_last_event_id
from src.errors import ApiError, AuthenticationError, AuthUnavailableError, WrongCellError

log = structlog.get_logger()


class ChatRoute(APIRoute):
    """Every failure before the stream ends here, in the envelope with a fixed message.

    FastAPI's own 422 returns the input, which is the question, and the handlers of `main` log
    exception text.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                return await handler(request)
            except (AuthenticationError, AuthUnavailableError, WrongCellError):
                raise
            except ApiError as exc:
                return error_response(exc.status, exc.code, exc.message, exc.retryable, exc.headers)
            except (RequestValidationError, HTTPException):
                return error_response(422, "INVALID_REQUEST", "The request is not valid.", False)
            except Exception as exc:
                log.warning("request_failed", error_type=type(exc).__name__)
                return error_response(
                    503, "UNAVAILABLE", "The service is temporarily unavailable.", True
                )

        return guarded


router = APIRouter(prefix="/v1", route_class=ChatRoute)


def _stream(deps: ChatDeps, events: AsyncIterator[SseEvent]) -> EventSourceResponse:
    return EventSourceResponse(
        sse_frames(events, deps.settings.sse_ping_s),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# No `response_class` on these: FastAPI would add its own fixed ping, and refuses a coroutine.
@router.post("/chat", operation_id="chat", dependencies=[Depends(limit_chat)])
async def chat(
    body: ChatRequest,
    request: Request,
    idempotency_key: str = Header(min_length=1, max_length=255, pattern=r"^[\x21-\x7e]+$"),
    principal: Principal = Depends(get_principal),
) -> EventSourceResponse:
    deps: ChatDeps = request.app.state.chat
    return _stream(deps, await answer(deps, principal, body, idempotency_key))


@router.get("/chat/{turn_id}/events", operation_id="chat_events")
async def chat_events(
    turn_id: uuid.UUID,
    request: Request,
    last_event_id: str | None = Header(default=None),
    principal: Principal = Depends(get_principal),
) -> EventSourceResponse:
    deps: ChatDeps = request.app.state.chat
    after = parse_last_event_id(last_event_id)
    return _stream(deps, await resume(deps, principal, turn_id, after))
