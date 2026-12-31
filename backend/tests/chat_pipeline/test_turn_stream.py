"""The Valkey resume stream: ids, heartbeats, gaps, silence and replay (E2-T11)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID

import pytest

from src.auth.principal import Principal
from src.chat_pipeline.sse import SseEvent
from src.chat_pipeline.store import pack, rebuild
from src.chat_pipeline.turn_stream import (
    parse_last_event_id,
    read_turn,
    stream_key,
    write_stream,
)
from tests.chat_pipeline.fakes import FakeValkey
from tests.helpers.fake_clock import FakeClock

TENANT = UUID(int=1)
TURN = UUID(int=2)
PRINCIPAL = Principal(TENANT, UUID(int=3), "sub", "advisor", 2, ("US",))
KEY = f"fa:turn:{TENANT}:{TURN}"

FIRST = SseEvent(1, "delta", {"sentence": 0, "text": "Alpha."})
SECOND = SseEvent(2, "delta", {"sentence": 1, "text": "Beta."})
THIRD = SseEvent(3, "done", {"finish_reason": "stop"})
DONE = SseEvent(2, "done", {"finish_reason": "stop"})


def error(seq: int, code: str = "UPSTREAM_INTERRUPTED") -> SseEvent:
    return SseEvent(seq, "error", {"code": code, "retryable": True})


class Store:
    """The one `TurnStore` method a reader needs."""

    def __init__(self, saved: list[SseEvent] | None = None, raises: bool = False) -> None:
        self.saved = saved
        self.raises = raises
        self.after: list[int] = []

    async def replay(
        self, principal: Principal, turn_id: UUID, after: int
    ) -> list[SseEvent] | None:
        assert (principal, turn_id) == (PRINCIPAL, TURN)
        self.after.append(after)
        if self.raises:
            raise OSError("database down")
        return None if self.saved is None else [e for e in self.saved if e.seq > after]


def stream(*entries: tuple[str, SseEvent | None]) -> FakeValkey:
    """A stream with these ids; None is a heartbeat entry."""
    client = FakeValkey()
    for entry_id, event in entries:
        fields = (
            {"event": "heartbeat", "data": "{}"}
            if event is None
            else {"event": event.event, "data": json.dumps(event.data)}
        )
        client.add(KEY, fields, entry_id)
    return client


async def read(
    client: FakeValkey,
    store: Store,
    *,
    running: bool = True,
    after: int = 0,
    blocking: FakeValkey | None = None,
) -> list[SseEvent]:
    stream_client = blocking or client
    events = read_turn(
        client=client,  # type: ignore[arg-type]
        stream_client=stream_client,  # type: ignore[arg-type]
        store=store,  # type: ignore[arg-type]
        principal=PRINCIPAL,
        turn_id=TURN,
        after=after,
        running=running,
    )
    return [event async for event in events]


def ids(client: FakeValkey) -> list[bytes]:
    return [entry_id for entry_id, _ in client.streams[KEY]]


async def test_entries_gap_and_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(monkeypatch)
    assert stream_key(TENANT, TURN) == KEY

    # The writer: `{seq}-0` per event, a heartbeat every 10 s of silence, TTL 600.
    written = FakeValkey()
    queue: asyncio.Queue[SseEvent | None] = asyncio.Queue()
    writer = asyncio.create_task(write_stream(written, KEY, queue))  # type: ignore[arg-type]
    queue.put_nowait(FIRST)
    queue.put_nowait(DONE)
    await clock.advance(25)
    queue.put_nowait(None)
    await clock.advance(0.5)
    assert writer.done()
    await writer
    assert ids(written) == [b"1-0", b"2-0", b"2-1", b"2-2"]
    assert written.ttls[KEY] == 600
    assert written.streams[KEY][2][1] == {b"event": b"heartbeat", b"data": b"{}"}

    # The reader stops at `done` and never sends a heartbeat on.
    store = Store()
    assert await read(written, store) == [FIRST, DONE]
    beating = stream(("1-0", FIRST), ("1-1", None), ("2-0", DONE))
    assert await read(beating, store) == [FIRST, DONE]
    assert await read(beating, store, after=1) == [DONE]
    assert store.after == []

    # A missing seq: replay the saved message after the last id sent.
    gapped = stream(("1-0", FIRST), ("3-0", THIRD))
    store = Store(saved=[FIRST, SECOND, THIRD])
    assert await read(gapped, store) == [FIRST, SECOND, THIRD]
    assert store.after == [1]

    # Without a saved message: the retryable error, and no `done` after the gap.
    assert await read(gapped, Store()) == [FIRST, error(2)]
    assert await read(gapped, Store(raises=True)) == [FIRST, error(2, "UNAVAILABLE")]

    # A heartbeat of a later seq is a gap too.
    assert await read(stream(("1-0", FIRST), ("2-1", None)), Store()) == [FIRST, error(2)]

    # 30 s without an entry: the producer died.
    silent = stream(("1-0", FIRST))
    task = asyncio.create_task(read(silent, Store()))
    await clock.advance(29)
    assert not task.done()
    await clock.advance(3)
    assert task.done()
    assert await task == [FIRST, error(2)]
    assert silent.blocks
    assert all(block is not None and 0 < block <= 12_000 for block in silent.blocks)

    # Valkey down.
    broken = FakeValkey()
    broken.broken = True
    assert await read(broken, Store(saved=[FIRST, DONE])) == [FIRST, DONE]
    assert await read(broken, Store()) == [error(1)]

    # A finished turn is read without blocking, on the ordinary client.
    finished = stream(("1-0", FIRST))
    unused = FakeValkey()
    assert await read(finished, Store(), running=False, blocking=unused) == [FIRST, error(2)]
    assert finished.blocks
    assert set(finished.blocks) == {None}
    assert unused.blocks == []

    # A writer with Valkey down goes on to the end of its queue.
    down: asyncio.Queue[SseEvent | None] = asyncio.Queue()
    down.put_nowait(FIRST)
    down.put_nowait(None)
    writer = asyncio.create_task(write_stream(broken, KEY, down))  # type: ignore[arg-type]
    await clock.advance(0.5)
    assert writer.done()
    await writer
    assert down.empty()


def test_pack_rebuild_roundtrip() -> None:
    sentences = ["Alpha é 😀.", "Beta."]
    citations: list[dict[str, Any]] = [
        {
            "sentence": i,
            "chunk_id": str(UUID(int=10 + i)),
            "doc_version": str(UUID(int=20 + i)),
            "title": "Custody rules",
            "section_path": "1",
            "quote": f"model quote {i}",
            "cited_text": f"stored text {i}",
            "start": 0,
            "end": 13,
            "licence_class": "public",
        }
        for i in (0, 1)
    ]
    facts = {"answer": True, "sources": [{"title": "Custody rules", "section_path": "1"}]}
    status = {"stage": "deciding", "state": "done", "duration_ms": 4, "facts": facts}
    events = [
        SseEvent(1, "status", status),
        SseEvent(2, "meta", {"retrieval_degraded": False}),
        SseEvent(3, "delta", {"sentence": 0, "text": sentences[0]}),
        SseEvent(4, "citation", citations[0]),
        SseEvent(5, "delta", {"sentence": 1, "text": sentences[1]}),
        SseEvent(6, "citation", citations[1]),
        SseEvent(7, "done", {"finish_reason": "stop"}),
        SseEvent(8, "error", {"code": "UNAVAILABLE", "retryable": True}),
    ]

    packed = pack(events)

    assert packed.content == " ".join(sentences)
    assert packed.citations == citations
    assert [(e["seq"], e["event"]) for e in packed.entries] == [
        (e.seq, e.event) for e in events[:-1]
    ]
    deltas = [e["payload"] for e in packed.entries if e["event"] == "delta"]
    assert [packed.content[d["start"] : d["end"]] for d in deltas] == sentences
    assert [e["payload"] for e in packed.entries if e["event"] == "citation"] == [
        {"index": 0},
        {"index": 1},
    ]
    stored = json.dumps(packed.entries, ensure_ascii=False)
    for text in ("Alpha", "Beta", "model quote", "stored text", "Custody rules"):
        assert text not in stored
    # The event itself keeps its sources: only the stored copy drops them.
    assert events[0].data["facts"] == facts

    without_sources = SseEvent(1, "status", {**status, "facts": {"answer": True}})
    assert rebuild(*packed) == [without_sources, *events[1:-1]]


def test_pack_drops_nul() -> None:
    """PostgreSQL holds no NUL, so model text with one must not fail the save."""
    events = [
        SseEvent(1, "delta", {"sentence": 0, "text": "A\0lpha."}),
        SseEvent(2, "citation", {"quote": "q\0", "start": None}),
        SseEvent(3, "delta", {"sentence": 1, "text": "Beta."}),
    ]

    packed = pack(events)

    assert packed.content == "Alpha. Beta."
    assert packed.citations == [{"quote": "q", "start": None}]
    assert rebuild(*packed)[2].data == events[2].data


def test_packed_steps() -> None:
    """`messages.steps`: the finished status payloads, without sources."""
    sources = [{"title": "Custody rules", "section_path": "1"}]
    payloads = [
        {"stage": "searching", "state": "start"},
        {"stage": "searching", "state": "done", "facts": {"passages": 2}},
        {"stage": "reranking", "state": "failed", "duration_ms": 3},
        {"stage": "deciding", "state": "done", "facts": {"answer": True, "sources": sources}},
        {"stage": "writing", "state": "skipped"},
    ]
    events = [SseEvent(n, "status", payload) for n, payload in enumerate(payloads, 1)]
    events += [
        SseEvent(6, "delta", {"sentence": 0, "text": "Alpha."}),
        SseEvent(7, "done", {"finish_reason": "stop"}),
    ]

    assert pack(events).steps == [
        payloads[1],
        payloads[2],
        {"stage": "deciding", "state": "done", "facts": {"answer": True}},
        payloads[4],
    ]


def test_last_event_id() -> None:
    for value in (None, "", "$", "-1", "1234567890"):
        assert parse_last_event_id(value) == 0, value
    assert parse_last_event_id("3") == 3
