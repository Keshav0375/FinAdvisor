"""SSE framing with our own ping (arch 06 6.2).

`fastapi.sse` pings only at a fixed 15 s from a private constant, so `SSE_PING_S` needs this loop.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi.sse import KEEPALIVE_COMMENT, format_sse_event

log = structlog.get_logger()


@dataclass(frozen=True)
class SseEvent:
    seq: int
    event: str
    data: dict[str, Any]


def encode(e: SseEvent) -> bytes:
    # json.dumps escapes newlines, so the data is always one line.
    return format_sse_event(data_str=json.dumps(e.data), event=e.event, id=str(e.seq))


async def sse_frames(events: AsyncIterator[SseEvent], ping_s: float) -> AsyncGenerator[bytes, None]:
    """The events as frames, with a ping after every `ping_s` of silence.

    Each event is awaited in its own task, so `events` must hold no timeout, cancel scope or
    database session across a `yield`.
    """
    pending = asyncio.ensure_future(anext(events, None))
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=ping_s)
            if not done:
                yield KEEPALIVE_COMMENT  # the pending read goes on: a ping loses no event
                continue
            event = pending.result()
            if event is None:
                return
            yield encode(event)
            pending = asyncio.ensure_future(anext(events, None))
    except Exception as exc:
        log.warning("sse_failed", error_type=type(exc).__name__)
    finally:
        pending.cancel()
