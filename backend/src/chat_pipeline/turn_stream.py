"""The Valkey resume stream of a turn (arch 04 4.13, 06 6.2).

Entry `{seq}-0` is the event with that SSE id; `{seq}-{n}` is the n-th heartbeat after it. The
live response never reads this stream.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncGenerator

import structlog
from valkey.asyncio import Valkey

from src.auth.principal import Principal
from src.chat_pipeline.sse import SseEvent
from src.chat_pipeline.store import TurnStore

log = structlog.get_logger()

HEARTBEAT_S = 10.0
SILENCE_S = 30.0  # without an entry the producer is dead
# Above the heartbeat, so a live producer answers inside one block; below the socket timeout,
# because a block as long as the socket timeout raises.
BLOCK_MS = 12_000
STREAM_SOCKET_TIMEOUT_S = 15.0
TTL_S = 600


def stream_key(tenant_id: uuid.UUID, turn_id: uuid.UUID) -> str:
    return f"fa:turn:{tenant_id}:{turn_id}"


def parse_last_event_id(value: str | None) -> int:
    """Anything but a short decimal number is 0: the header never reaches Valkey as it came."""
    return int(value) if value and re.fullmatch(r"[0-9]{1,9}", value) else 0


async def write_stream(client: Valkey, key: str, queue: asyncio.Queue[SseEvent | None]) -> None:
    """The only writer of the stream: events from `queue` until None, heartbeats on silence."""
    seq = beats = 0
    while True:
        try:
            async with asyncio.timeout(HEARTBEAT_S):
                item = await queue.get()
        except TimeoutError:
            beats += 1
            entry_id, event, data = f"{seq}-{beats}", "heartbeat", "{}"
        else:
            if item is None:
                return
            seq, beats = item.seq, 0
            entry_id, event, data = f"{seq}-0", item.event, json.dumps(item.data)
        try:
            async with client.pipeline() as pipe:
                pipe.xadd(key, {"event": event, "data": data}, id=entry_id)
                pipe.expire(key, TTL_S)
                await pipe.execute()
        except Exception as exc:  # resume is lost, the turn is not
            log.warning("valkey_error", operation="xadd", error_type=type(exc).__name__)


def _error(seq: int, code: str) -> SseEvent:
    return SseEvent(seq, "error", {"code": code, "retryable": True})


async def read_turn(
    *,
    client: Valkey,
    stream_client: Valkey,
    store: TurnStore,
    principal: Principal,
    turn_id: uuid.UUID,
    after: int,
    running: bool,
) -> AsyncGenerator[SseEvent, None]:
    """The events after `after`, ending with `done` or `error`.

    The caller has checked that the principal owns the turn. `stream_client` does the blocking
    reads of a running turn. On a gap, silence or a lost stream the saved message is replayed
    after the last id sent; without one the client gets a retryable error.
    """
    key = stream_key(principal.tenant_id, turn_id)
    loop = asyncio.get_running_loop()
    last = after
    cursor = f"{after}-0"
    deadline = loop.time() + SILENCE_S
    gap = False
    try:
        while not gap:
            if running:
                left_ms = int((deadline - loop.time()) * 1000)
                block = max(1, min(BLOCK_MS, left_ms))  # 0 would block for ever
                reply = await stream_client.xread({key: cursor}, block=block)
            else:
                reply = await client.xread({key: cursor})
            if not reply:
                if not running or loop.time() >= deadline:
                    break
                continue
            deadline = loop.time() + SILENCE_S
            for entry_id, fields in reply[0][1]:
                cursor = entry_id.decode()
                seq = int(cursor.partition("-")[0])
                name = fields[b"event"].decode()
                heartbeat = name == "heartbeat"
                gap = seq > last if heartbeat else seq != last + 1
                if gap:
                    break
                if heartbeat:
                    continue
                yield SseEvent(seq, name, json.loads(fields[b"data"]))
                last = seq
                if name in ("done", "error"):
                    return
    except Exception as exc:
        log.warning("valkey_error", operation="xread", error_type=type(exc).__name__)

    try:
        events = await store.replay(principal, turn_id, last)
    except Exception as exc:
        log.warning("turn_replay_failed", error_type=type(exc).__name__)
        yield _error(last + 1, "UNAVAILABLE")
        return
    if events is None:
        yield _error(last + 1, "UPSTREAM_INTERRUPTED")
        return
    for event in events:
        yield event
