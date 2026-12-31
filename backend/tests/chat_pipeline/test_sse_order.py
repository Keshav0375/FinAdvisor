"""The order of the events of a cited turn, and the ping (E2-T11)."""

from __future__ import annotations

import asyncio

import pytest

from src.chat_pipeline.sse import sse_frames
from src.llm_gateway.budget import AlwaysAllowBudget
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport, build_http_client
from tests.chat_pipeline.support import (
    CITED_ROW,
    FakeGateway,
    build_deps,
    finish,
    run,
    shape,
    spin,
    start,
)
from tests.helpers.fake_clock import FakeClock
from tests.helpers.http_replay import replay  # noqa: F401  (fixture)
from tests.llm_gateway.support import FakeLedger, build_settings

PING = b": ping\n\n"


async def test_order_and_ping(replay, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    replay("openai_answer_cited")
    settings = build_settings()
    async with build_http_client() as http:
        transport = KongTransport(settings, http, FakeLedger())
        deps = build_deps(gateway=LLMGateway(transport, settings, AlwaysAllowBudget()))
        events = await run(deps)

    assert shape(events) == CITED_ROW
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    released: set[int] = set()
    for event in events:
        if event.event == "delta":
            released.add(event.data["sentence"])
        if event.event == "citation":
            assert event.data["sentence"] in released

    clock = FakeClock(monkeypatch)
    gateway = FakeGateway(pause_at=0)
    deps = build_deps(gateway=gateway)
    frames: list[bytes] = []

    async def consume() -> None:
        async for frame in sse_frames(await start(deps), 15):
            frames.append(frame)

    task = asyncio.create_task(consume())
    await gateway.paused.wait()
    await spin()
    before = len(frames)
    await clock.advance(31)
    assert frames[before:] == [PING, PING]

    gateway.resume.set()
    await spin()
    assert task.done()
    await task
    await finish(deps)
    assert frames.count(PING) == 2
    assert b"event: done" in frames[-1].split(b"\n")
