"""Every SQL statement of a chat turn, and the stored form of its events.

Each method runs one short transaction scoped to the principal; row-level security binds it.
Seq 0 of `turn_events` is the only row of a turn: its status, and the released events without any
answer or source text (that text is in `messages`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Coroutine, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal, NamedTuple

from sqlalchemy import Row, TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.auth.principal import Principal, scope_session
from src.cache import answer_cache
from src.chat_pipeline.sse import SseEvent
from src.config import Settings
from src.db.rls import PUBLIC_TENANT_ID
from src.errors import ApiError
from src.ids import new_id, to_uuid
from src.llm_gateway.gateway import PROMPT_VERSION
from src.llm_gateway.types import GatewayMessage
from src.retrieval import retriever
from src.retrieval.interfaces import Passage

# A conversation the client did not name gets its id from the turn, so a replay makes no second one.
_CONVERSATION_NS = uuid.UUID("6f0d3c52-9a1b-4d7e-8c35-2b9a4e1f7d60")

_SEQ0 = text(
    """INSERT INTO turn_events
        (tenant_id, turn_id, seq, user_id, event, data, request_hash, expires_at)
    VALUES (:t, :turn, 0, :u, 'turn', CAST(:data AS jsonb), :h,
        now() + make_interval(secs => :ttl))
    ON CONFLICT (tenant_id, turn_id, seq) DO NOTHING RETURNING turn_id"""
)
_EXISTING = text(
    """SELECT request_hash, data FROM turn_events
    WHERE tenant_id = :t AND turn_id = :turn AND seq = 0"""
)
_HAS_CONVERSATION = text(
    "SELECT 1 FROM conversations WHERE tenant_id = :t AND id = :c AND deleted_at IS NULL"
)
_NEW_CONVERSATION = text("INSERT INTO conversations (tenant_id, id, user_id) VALUES (:t, :c, :u)")
_TENANTS = text(
    """SELECT id, acl_version, corpus_epoch, active_embed_gen, llm_egress_ack,
        current_date AS today
    FROM tenants WHERE id = ANY(:ids)"""
)
# The last 4 answered turns. Ids sort by time; both rows of a turn share `created_at`.
_HISTORY = text(
    """WITH t AS (
        SELECT turn_id FROM messages WHERE tenant_id = :t AND conversation_id = :c
            AND role = 'assistant' AND status = 'complete' AND model IS NOT NULL
        ORDER BY id DESC LIMIT 4)
    SELECT m.role, m.content FROM messages m JOIN t USING (turn_id)
    WHERE m.tenant_id = :t AND m.conversation_id = :c ORDER BY m.id"""
)
_MESSAGE = text(
    """INSERT INTO messages (tenant_id, id, conversation_id, turn_id, role, content, status,
        model, prompt_version, citations, retrieval_chunk_ids, retrieval_degraded, refusal_code,
        steps)
    VALUES (:t, :id, :c, :turn, :role, :content, :status, :model, :prompt_version,
        CAST(:citations AS jsonb), CAST(:chunks AS uuid[]), :degraded, :refusal_code,
        CAST(:steps AS jsonb))"""
)
_PATCH_SEQ0 = text(
    """UPDATE turn_events SET data = data || CAST(:patch AS jsonb)
    WHERE tenant_id = :t AND turn_id = :turn AND seq = 0"""
)
_OUTBOX = text(
    """INSERT INTO outbox
        (tenant_id, id, aggregate_id, aggregate_seq, event_type, schema_version, payload)
    VALUES (:t, :id, :turn, 1, 'turn.completed', 1, CAST(:payload AS jsonb))"""
)
# A turn of a deleted conversation is not seen: neither a repeated key nor a resume replays it.
_STATUS = text(
    """SELECT e.data ->> 'status' FROM turn_events e
    JOIN conversations c
        ON c.tenant_id = e.tenant_id AND c.id = CAST(e.data ->> 'conversation_id' AS uuid)
    WHERE e.tenant_id = :t AND e.turn_id = :turn AND e.seq = 0 AND c.deleted_at IS NULL"""
)
_TOUCH = text("UPDATE conversations SET updated_at = now() WHERE tenant_id = :t AND id = :c")
_SAVED = text(
    """SELECT m.content, m.citations, e.data -> 'events' AS entries
    FROM turn_events e
    JOIN messages m ON m.tenant_id = e.tenant_id AND m.turn_id = e.turn_id AND m.role = 'assistant'
    WHERE e.tenant_id = :t AND e.turn_id = :turn AND e.seq = 0
        AND e.data ->> 'status' = 'done' AND m.status IN ('complete', 'refused')"""
)


@dataclass(frozen=True)
class Opened:
    new: bool  # False: the same key and body came before
    conversation_id: uuid.UUID


@dataclass(frozen=True)
class TurnContext:
    egress_ack: bool
    acl_version: int
    user_corpus_epoch: int
    public_corpus_epoch: int
    embed_gen: int
    today: date
    history: list[GatewayMessage]


@dataclass(frozen=True)
class SavedTurn:
    turn_id: uuid.UUID
    conversation_id: uuid.UUID
    user_message_id: uuid.UUID
    message_id: uuid.UUID
    status: Literal["complete", "refused", "interrupted", "failed"]
    question: str | None  # redacted; None: there is none, so no message row is written
    events: Sequence[SseEvent]
    model: str | None = None
    chunk_ids: Sequence[uuid.UUID] = ()
    degraded: bool = False
    refusal_code: str | None = None


class Packed(NamedTuple):
    content: str
    citations: list[dict[str, Any]]
    entries: list[dict[str, Any]]

    @property
    def steps(self) -> list[dict[str, Any]]:
        """`messages.steps` (ADR-081): the finished `status` payloads, already without sources."""
        return [
            entry["payload"]
            for entry in self.entries
            if entry["event"] == "status" and entry["payload"]["state"] != "start"
        ]


def _storable(value: Any) -> Any:
    """PostgreSQL text and jsonb cannot hold NUL, and model text can."""
    return value.replace("\0", "") if isinstance(value, str) else value


def pack(events: Sequence[SseEvent]) -> Packed:
    """The released events as `messages.content`, `messages.citations` and the seq 0 entries.

    `error` is not kept. An entry holds no answer or source text: a delta is its offsets in
    `content`, a citation its index, and a status has no `facts.sources`.
    """
    content = ""
    sentences = 0
    citations: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    for event in events:
        payload = event.data
        if event.event == "error":
            continue
        if event.event == "delta":
            if sentences:
                content += " "
            sentences += 1
            start = len(content)
            content += _storable(payload["text"])
            payload = {"sentence": payload["sentence"], "start": start, "end": len(content)}
        elif event.event == "citation":
            payload = {"index": len(citations)}
            citations.append({key: _storable(value) for key, value in event.data.items()})
        elif event.event == "status" and "sources" in (payload.get("facts") or {}):
            facts = {key: value for key, value in payload["facts"].items() if key != "sources"}
            payload = {**payload, "facts": facts}
        entries.append({"seq": event.seq, "event": event.event, "payload": payload})
    return Packed(content, citations, entries)


def rebuild(
    content: str, citations: list[dict[str, Any]], entries: list[dict[str, Any]]
) -> list[SseEvent]:
    """The inverse of `pack`, with the same seq."""
    events = []
    for entry in entries:
        payload = entry["payload"]
        if entry["event"] == "delta":
            sentence = content[payload["start"] : payload["end"]]
            payload = {"sentence": payload["sentence"], "text": sentence}
        elif entry["event"] == "citation":
            payload = citations[payload["index"]]
        events.append(SseEvent(entry["seq"], entry["event"], payload))
    return events


async def bounded[T](
    call: Coroutine[Any, Any, T], tasks: set[asyncio.Task[Any]], limit_s: float
) -> T:
    """Await `call` for at most `limit_s`, then raise TimeoutError and leave it cancelled.

    Not `asyncio.timeout`: that waits for the cancel to finish, which a frozen database can hang.
    """
    task = asyncio.create_task(call)
    tasks.add(task)  # a strong reference while an abandoned call unwinds
    task.add_done_callback(tasks.discard)
    task.add_done_callback(read_exception)
    try:
        done, _ = await asyncio.wait({task}, timeout=limit_s)
    finally:
        task.cancel()  # no-op when done; never awaited
    if not done:
        raise TimeoutError
    return task.result()


def read_exception(task: asyncio.Task[Any]) -> None:
    """Mark a task's exception as read: else asyncio logs its text."""
    if not task.cancelled():
        task.exception()


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class TurnStore:
    def __init__(self, db: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        self._db = db
        self._settings = settings
        self._calls: set[asyncio.Task[Any]] = set()

    @asynccontextmanager
    async def _tx(self, principal: Principal) -> AsyncIterator[AsyncSession]:
        async with self._db() as session:
            scope_session(session, principal)
            async with session.begin():
                yield session

    async def _limited[T](self, call: Coroutine[Any, Any, T]) -> T:
        """For the calls that no turn deadline covers: before the stream, and on resume."""
        return await bounded(call, self._calls, self._settings.db_connect_timeout_s)

    async def _row(
        self, principal: Principal, statement: TextClause, params: dict[str, Any]
    ) -> Row[Any] | None:
        async with self._tx(principal) as session:
            return (await session.execute(statement, params)).one_or_none()

    async def open_turn(
        self,
        principal: Principal,
        *,
        turn_id: uuid.UUID,
        message_id: uuid.UUID,
        conversation_id: uuid.UUID | None,
        request_hash: str,
    ) -> Opened:
        """Insert seq 0, or find the turn that this key already made.

        One transaction with nothing else in it: a concurrent equal insert waits for this commit
        and then reads the row. An unknown conversation rolls seq 0 back.
        """
        cid = conversation_id or uuid.uuid5(_CONVERSATION_NS, str(turn_id))
        turn = {"t": principal.tenant_id, "turn": turn_id}
        data = {"status": "running", "conversation_id": str(cid), "message_id": str(message_id)}

        async def insert() -> Opened:
            async with self._tx(principal) as session:
                inserted = await session.execute(
                    _SEQ0,
                    {
                        **turn,
                        "u": principal.user_id,
                        "data": json.dumps(data),
                        "h": request_hash,
                        "ttl": self._settings.answer_cache_ttl_s,
                    },
                )
                if inserted.first() is None:
                    row = (await session.execute(_EXISTING, turn)).one()
                    if row.request_hash != request_hash:
                        raise ApiError(
                            409,
                            "IDEMPOTENCY_KEY_REUSED",
                            "This Idempotency-Key was used with another request.",
                        )
                    return Opened(False, uuid.UUID(row.data["conversation_id"]))
                conversation = {"t": principal.tenant_id, "c": cid}
                if conversation_id is None:
                    user = {**conversation, "u": principal.user_id}
                    await session.execute(_NEW_CONVERSATION, user)
                elif (await session.execute(_HAS_CONVERSATION, conversation)).first() is None:
                    raise ApiError(404, "NOT_FOUND", "Not found.")
            return Opened(True, cid)

        return await self._limited(insert())

    async def context(self, principal: Principal, conversation_id: uuid.UUID) -> TurnContext:
        async with self._tx(principal) as session:
            tenants = await session.execute(
                _TENANTS, {"ids": [principal.tenant_id, PUBLIC_TENANT_ID]}
            )
            rows = {row.id: row for row in tenants}
            history = [
                GatewayMessage(role=row.role, content=row.content)
                for row in await session.execute(
                    _HISTORY, {"t": principal.tenant_id, "c": conversation_id}
                )
            ]
        own = rows[principal.tenant_id]
        public = rows.get(PUBLIC_TENANT_ID)
        return TurnContext(
            egress_ack=own.llm_egress_ack,
            acl_version=own.acl_version,
            user_corpus_epoch=own.corpus_epoch,
            public_corpus_epoch=public.corpus_epoch if public is not None else 0,
            embed_gen=own.active_embed_gen,
            today=own.today,
            history=history,
        )

    async def save(self, principal: Principal, turn: SavedTurn) -> None:
        """Both messages, the end state on seq 0 and the outbox row, in one transaction."""
        packed = pack(turn.events)
        done = turn.status in ("complete", "refused")
        patch = {"status": "done" if done else "failed", "events": packed.entries}
        ids = {"t": principal.tenant_id, "turn": turn.turn_id}
        async with self._tx(principal) as session:
            if turn.question is not None:
                question = _storable(turn.question)
                message = {**ids, "c": turn.conversation_id}
                await session.execute(
                    _MESSAGE,
                    {
                        **message,
                        "id": turn.user_message_id,
                        "role": "user",
                        "content": question,
                        "status": "complete",
                        "model": None,
                        "prompt_version": None,
                        "citations": None,
                        "chunks": None,
                        "degraded": False,
                        "refusal_code": None,
                        "steps": None,
                    },
                )
                await session.execute(
                    _MESSAGE,
                    {
                        **message,
                        "id": turn.message_id,
                        "role": "assistant",
                        "content": packed.content,
                        "status": turn.status,
                        "model": turn.model,
                        "prompt_version": PROMPT_VERSION if turn.model else None,
                        "citations": json.dumps(packed.citations),
                        "chunks": list(turn.chunk_ids),
                        "degraded": turn.degraded,
                        "refusal_code": turn.refusal_code,
                        "steps": json.dumps(packed.steps),
                    },
                )
                await session.execute(_TOUCH, {"t": principal.tenant_id, "c": turn.conversation_id})
                if done:
                    payload = {
                        "turn_id": str(turn.turn_id),
                        "conversation_id": str(turn.conversation_id),
                        "message_id": str(turn.message_id),
                        "question_message_id": str(turn.user_message_id),
                        "question_sha256": _sha256(question),
                        "answer_sha256": _sha256(packed.content),
                    }
                    await session.execute(
                        _OUTBOX,
                        {
                            **ids,
                            "id": to_uuid(new_id(self._settings.home_cell)),
                            "payload": json.dumps(payload),
                        },
                    )
            await session.execute(_PATCH_SEQ0, {**ids, "patch": json.dumps(patch)})

    async def seq0_status(self, principal: Principal, turn_id: uuid.UUID) -> str | None:
        """None: the principal sees no such turn, or its conversation is deleted."""
        ids = {"t": principal.tenant_id, "turn": turn_id}
        row = await self._limited(self._row(principal, _STATUS, ids))
        return None if row is None else row[0]

    async def replay(
        self, principal: Principal, turn_id: uuid.UUID, after: int
    ) -> list[SseEvent] | None:
        """The events after `after` of a saved complete or refused turn, or None."""
        ids = {"t": principal.tenant_id, "turn": turn_id}
        row = await self._limited(self._row(principal, _SAVED, ids))
        if row is None:
            return None
        events = rebuild(row.content, row.citations, row.entries)
        return [event for event in events if event.seq > after]

    async def source_meta(
        self, principal: Principal, passages: Sequence[Passage], as_of: date
    ) -> dict[tuple[uuid.UUID, uuid.UUID], retriever.SourceMeta]:
        async with self._tx(principal) as session:
            return await retriever.source_meta(session, passages, as_of)

    async def cited_chunks(
        self, principal: Principal, chunk_ids: Sequence[uuid.UUID], as_of: date
    ) -> dict[uuid.UUID, answer_cache.CitedChunk] | None:
        async with self._tx(principal) as session:
            return await answer_cache.refetch_cited_chunks(session, chunk_ids, as_of=as_of)
