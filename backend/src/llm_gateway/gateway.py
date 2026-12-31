"""`LLMGateway.stream`: one model call as events, with the only retry of a model stream."""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import structlog

from src.config import Settings
from src.llm_gateway.budget import Budget
from src.llm_gateway.meter import cost_usd
from src.llm_gateway.openai_adapter import build_body, read_chunk, usage_event
from src.llm_gateway.parser import AnswerParser, iter_sse_data
from src.llm_gateway.transport import KongTransport
from src.llm_gateway.types import (
    DoneEvent,
    ErrorEvent,
    GatewayEvent,
    GatewayPassage,
    GatewayRequest,
    Role,
)

PROMPT_VERSION = "static_policy_v1"
# Arch 12.4; SDK and Kong retries are 0.
RETRY_BACKOFF_S = 0.3
MAX_RETRY_AFTER_S = 1.5
_MODEL_SETTING: dict[Role, str] = {
    "answer": "answer_model",
    "degrade": "degrade_model",
    "aux": "aux_model",
    "offline": "offline_model",
}

log = structlog.get_logger()


@functools.cache
def load_static_policy() -> str:
    path = Path(__file__).with_name("prompts") / f"{PROMPT_VERSION}.md"
    return path.read_text(encoding="utf-8")


class LLMGateway:
    def __init__(self, transport: KongTransport, settings: Settings, budget: Budget) -> None:
        self._transport = transport
        self._settings = settings
        self._budget = budget

    async def stream(self, request: GatewayRequest) -> AsyncGenerator[GatewayEvent, None]:
        """The events of one call.

        Raises ValueError before any HTTP when `model` is not the configured model of `role`.
        """
        setting = _MODEL_SETTING.get(request.role)
        if setting is None or request.model != getattr(self._settings, setting):
            raise ValueError("request.model is not the configured model of request.role")
        body = build_body(request, self._settings)
        retries = 1 if request.role in ("answer", "degrade") else 0
        emitted = False
        while True:
            reason: int | str | None = None  # a status, once one has been read
            try:
                async with self._transport.stream(
                    request.role,
                    body,
                    request_id=request.request_id,
                    tenant_id=request.tenant_id,
                    turn_id=request.turn_id,
                    prompt_version=request.prompt_version,
                ) as response:
                    if response.status_code == 200:
                        async for event in _events(response, request.passages):
                            emitted = True
                            yield event
                        return
                    delay = _retry_delay(response)
                    reason = response.status_code
            except httpx.RequestError as exc:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError from None  # a failing close replaced the cancel
                if emitted:  # an error while closing must never replay an answer
                    return
                if reason is None:  # a failing close must not undo what the status decided
                    # The class name only: the text of a transport error can hold the key.
                    delay, reason = RETRY_BACKOFF_S, type(exc).__name__
            if delay is not None and retries and await self._top_up(request, body):
                retries -= 1
                await asyncio.sleep(delay)
                continue
            log.warning("llm_call_failed", role=request.role, reason=reason)
            yield ErrorEvent(code="UNAVAILABLE")
            return

    async def _top_up(self, request: GatewayRequest, body: dict[str, Any]) -> bool:
        """Reserve the worst case of one more call; no reservation, no retry."""
        try:
            # The bytes httpx sends.
            encoded = json.dumps(
                body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
            # shortcut: bytes / 3 as in transport.py, not a true bound; check in E9-T1.
            tokens = (len(encoded) + 2) // 3
            amount = cost_usd(
                "openai", request.model, tokens, 0, tokens, request.max_completion_tokens
            )
            return await self._budget.top_up(request.tenant_id, request.turn_id, amount)
        except Exception as exc:
            log.warning("budget_top_up_failed", error=type(exc).__name__)
            return False


def _retry_delay(response: httpx.Response) -> float | None:
    """Seconds to wait before the one retry, or None for no retry."""
    if response.status_code >= 500:
        return RETRY_BACKOFF_S
    if response.status_code != 429:
        return None
    try:
        delay = float(response.headers["retry-after"])
    except (KeyError, ValueError):
        return None
    return delay if 0 <= delay <= MAX_RETRY_AFTER_S else None


async def _events(
    response: httpx.Response, passages: list[GatewayPassage]
) -> AsyncIterator[GatewayEvent]:
    """The events of a 200 stream.

    A transport error before the first content or refusal delta is raised, so it can be retried.
    """
    parser = AnswerParser(passages)
    finish: str | None = None
    usage: dict[str, Any] | None = None
    seen_token = done = broken = False
    try:
        async for payload in iter_sse_data(response.aiter_bytes()):
            if done or payload == "[DONE]":
                done = True  # read on to the end, so the connection is reused
                continue
            chunk = read_chunk(payload)
            if chunk.usage is not None:
                usage = chunk.usage
            if finish is not None:
                continue
            if chunk.refusal:
                seen_token = True
                for event in parser.refuse():
                    yield event
            if chunk.content:
                seen_token = True
                for event in parser.feed(chunk.content):
                    yield event
            finish = chunk.finish_reason
    except httpx.RequestError:
        if not seen_token and not done:
            raise
        broken = not done
    except ValueError:
        broken = not done

    if usage is not None:
        yield usage_event(usage, response.headers)
    if broken or finish is None:
        yield ErrorEvent(code="UPSTREAM_INTERRUPTED")
    elif parser.failed or finish not in ("stop", "length"):
        yield ErrorEvent(code="MALFORMED_OUTPUT")
    elif parser.refused:
        yield DoneEvent(stop_reason="refusal")
    elif finish == "length":
        yield DoneEvent(stop_reason="length")
    elif parser.complete:
        yield DoneEvent(stop_reason="stop")
    else:
        yield ErrorEvent(code="MALFORMED_OUTPUT")
