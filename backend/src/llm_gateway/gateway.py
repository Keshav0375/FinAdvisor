"""`LLMGateway.stream`: a model call as events, with the retry, breaker, degrade and slot."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import time
from collections.abc import AsyncGenerator, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import structlog

from src.config import Settings
from src.errors import Busy
from src.llm_gateway.breaker import Breaker
from src.llm_gateway.budget import Budget
from src.llm_gateway.meter import worst_case_usd
from src.llm_gateway.openai_adapter import build_body, read_chunk, usage_event
from src.llm_gateway.parser import AnswerParser, iter_sse_data
from src.llm_gateway.shed import ShedLadder
from src.llm_gateway.transport import KongTransport
from src.llm_gateway.types import (
    DegradedEvent,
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


class _TierError(Exception):
    """No token came from this model; the next one may answer."""

    def __init__(self, sent: bool) -> None:
        super().__init__(sent)
        self.sent = sent


class LLMGateway:
    def __init__(
        self,
        transport: KongTransport,
        settings: Settings,
        budget: Budget,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._settings = settings
        self._budget = budget
        self._shed = ShedLadder(clock)
        transport.on_response = self._shed.observe
        self._breakers = {
            model: Breaker(settings.breaker_fails, settings.breaker_window_s, clock)
            for model in (settings.answer_model, settings.degrade_model)
        }
        self._slots = asyncio.Semaphore(settings.llm_max_inflight)

    def optional_aux_allowed(self) -> bool:
        """False while the aux model is short of tokens: skip summaries and the online judge."""
        return self._shed.level(self._settings.aux_model) is None

    async def stream(self, request: GatewayRequest) -> AsyncGenerator[GatewayEvent, None]:
        """The events of one call; an `answer` call may degrade to luna or to passages only.

        Raises ValueError before any HTTP when `model` is not the configured model of `role`,
        and Busy when an `answer` call gets no slot in time.
        """
        setting = _MODEL_SETTING.get(request.role)
        if setting is None or request.model != getattr(self._settings, setting):
            raise ValueError("request.model is not the configured model of request.role")
        if request.role != "answer":
            body = build_body(request, self._settings)
            try:
                async with contextlib.aclosing(self._tier(request, body, None)) as events:
                    async for event in events:
                        yield event
            except _TierError:
                yield ErrorEvent(code="UNAVAILABLE")
            return
        try:
            async with asyncio.timeout(self._settings.llm_queue_wait_ms / 1000):
                await self._slots.acquire()
        except TimeoutError:
            raise Busy from None
        try:
            async with contextlib.aclosing(self._answer(request)) as events:
                async for event in events:
                    yield event
        finally:
            self._slots.release()

    async def _answer(self, request: GatewayRequest) -> AsyncGenerator[GatewayEvent, None]:
        """Terra, then luna, then passages only; a next model only before the first token."""
        body = build_body(request, self._settings)
        sent = False
        if self._shed.allows("answer", request.model):
            try:
                breaker = self._breakers[request.model]
                async with contextlib.aclosing(self._tier(request, body, breaker)) as events:
                    async for event in events:
                        yield event
                return
            except _TierError as exc:
                sent = exc.sent
        luna = request.model_copy(update={"role": "degrade", "model": self._settings.degrade_model})
        luna_body = build_body(luna, self._settings)
        if self._shed.allows("degrade", luna.model):
            # The caller reserved the terra call (D20): unsent, that money pays for this one.
            amount = worst_case_usd(luna_body) - (0 if sent else worst_case_usd(body))
            allowed = True
            if amount > 0:
                _raise_if_cancelled()
                allowed = await self._top_up(luna, amount)
            if allowed:
                log.warning("llm_degraded", reason="answer_model_unavailable")
                yield DegradedEvent(reason="answer_model_unavailable")
                try:
                    breaker = self._breakers[luna.model]
                    async with contextlib.aclosing(self._tier(luna, luna_body, breaker)) as events:
                        async for event in events:
                            yield event
                    return
                except _TierError:
                    pass
        log.warning("llm_degraded", reason="retrieval_only")
        yield DegradedEvent(reason="retrieval_only")
        yield DoneEvent(stop_reason="retrieval_only")

    async def _tier(
        self, request: GatewayRequest, body: dict[str, Any], breaker: Breaker | None
    ) -> AsyncGenerator[GatewayEvent, None]:
        """One model, with its one retry. Raises _TierError when another model may answer."""
        retries = 1 if request.role in ("answer", "degrade") else 0
        emitted = sent = False
        while True:
            _raise_if_cancelled()
            kind = None
            if breaker is not None:
                kind = breaker.start()
                if kind is None:
                    raise _TierError(sent)
            # No await from `start` to the `try`: a cancel there would lose the probe.
            sent = True
            ok: bool | None = None  # what this attempt tells the breaker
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
                        async with contextlib.aclosing(
                            _events(response, request.passages)
                        ) as events:
                            async for event in events:
                                emitted = True
                                # Before the yield: the caller may stop at this event.
                                if isinstance(event, DoneEvent):
                                    ok = True
                                elif isinstance(event, ErrorEvent):
                                    ok = event.code == "MALFORMED_OUTPUT"
                                yield event
                        return
                    if response.status_code >= 500:
                        ok = False
                    delay = _retry_delay(response)
                    reason = response.status_code
            except httpx.RequestError as exc:
                _raise_if_cancelled()  # a failing close replaced the cancel
                if emitted:  # an error while closing must never replay an answer
                    return
                if reason is None:  # a failing close must not undo what the status decided
                    ok = False
                    # The class name only: the text of a transport error can hold the key.
                    delay, reason = RETRY_BACKOFF_S, type(exc).__name__
            finally:
                if breaker is not None and kind is not None:
                    breaker.finish(kind, ok)
            if delay is not None and retries and not (breaker is not None and breaker.blocked):
                _raise_if_cancelled()
                if await self._top_up(request, worst_case_usd(body)):
                    retries -= 1
                    await asyncio.sleep(delay)
                    continue
            log.warning("llm_call_failed", role=request.role, reason=reason)
            if isinstance(reason, int) and reason < 500 and reason != 429:
                yield ErrorEvent(code="UNAVAILABLE")
                return
            raise _TierError(sent)

    async def _top_up(self, request: GatewayRequest, amount_usd: Decimal) -> bool:
        """Reserve the worst case of one more call; no reservation, no call."""
        try:
            return await self._budget.top_up(request.tenant_id, request.turn_id, amount_usd)
        except Exception as exc:
            log.warning("budget_top_up_failed", error=type(exc).__name__)
            return False


def _raise_if_cancelled() -> None:
    """A cancelled turn starts no new call, also when the cancel was swallowed or replaced."""
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError from None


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
) -> AsyncGenerator[GatewayEvent, None]:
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
