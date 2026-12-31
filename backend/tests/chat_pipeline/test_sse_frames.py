"""The SSE framing: our own ping, only on silence (E2-T11)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import pytest

from src.chat_pipeline.sse import SseEvent, encode, sse_frames
from tests.helpers.fake_clock import FakeClock

PING = b": ping\n\n"


async def test_ping_only_on_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(monkeypatch)
    queue: asyncio.Queue[SseEvent | None] = asyncio.Queue()
    frames: list[bytes] = []

    async def source() -> AsyncIterator[SseEvent]:
        while (event := await queue.get()) is not None:
            yield event

    async def consume() -> None:
        async for frame in sse_frames(source(), 15):
            frames.append(frame)

    task = asyncio.create_task(consume())
    event = SseEvent(3, "delta", {"sentence": 0, "text": "two\nlines"})

    await clock.advance(10)
    queue.put_nowait(event)
    await clock.advance(10.5)  # 20 s in: without the reset a ping would have gone out at 15 s
    assert frames == [encode(event)]

    await clock.advance(20.5)  # 31 s of silence since the event
    assert frames == [encode(event), PING, PING]

    queue.put_nowait(None)
    await clock.advance(0.5)
    assert task.done()
    await task
    assert frames == [encode(event), PING, PING]

    lines = encode(event).split(b"\n")
    assert b"event: delta" in lines
    assert b"id: 3" in lines
    [data] = [line for line in lines if line.startswith(b"data:")]
    assert json.loads(data.removeprefix(b"data:")) == event.data
