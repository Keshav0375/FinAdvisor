"""The user's own conversations, messages and feedback (arch 06 6.1, E2-T17).

Row-level security limits every statement to the caller. A write commits here, before the answer is
sent: the exit of the session dependency runs after it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import structlog
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator
from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.principal import Principal
from src.chat_pipeline.sse_schema import Citation, Status
from src.errors import ApiError
from src.ids import new_id, to_uuid
from src.pii.fallback import RegexRedactor

log = structlog.get_logger()

PAGE_CONVERSATIONS = 20
PAGE_MESSAGES = 50
COMMENT_MAX = 2000
CURSOR_MAX = 200

_SELECT = """SELECT c.id,
    COALESCE(c.title, (SELECT left(m.content, 80) FROM messages m
        WHERE m.tenant_id = c.tenant_id AND m.conversation_id = c.id AND m.role = 'user'
        ORDER BY m.id LIMIT 1)) AS title,
    c.created_at, c.updated_at
FROM conversations c
WHERE c.tenant_id = :t AND c.deleted_at IS NULL"""
_LIST = text(
    _SELECT
    + """ AND (c.updated_at, c.id) < (CAST(:at AS timestamptz), CAST(:id AS uuid))
ORDER BY c.updated_at DESC, c.id DESC LIMIT :n"""
)
_ONE = text(_SELECT + " AND c.id = :c")
_EXISTS = text(
    "SELECT 1 FROM conversations WHERE tenant_id = :t AND id = :c AND deleted_at IS NULL"
)
# By id alone: both rows of a turn share `created_at`, and the question's id is the smaller one.
_MESSAGES = text(
    """SELECT m.id, m.turn_id, m.role, m.content, m.status, m.citations, m.refusal_code,
    m.retrieval_degraded, m.steps, m.created_at, f.score AS feedback_score
FROM messages m
LEFT JOIN feedback f ON f.tenant_id = m.tenant_id AND f.message_id = m.id
WHERE m.tenant_id = :t AND m.conversation_id = :c AND m.id > CAST(:after AS uuid)
ORDER BY m.id LIMIT :n"""
)
_DELETE = text(
    """UPDATE conversations SET deleted_at = now()
WHERE tenant_id = :t AND id = :c AND deleted_at IS NULL RETURNING id"""
)
_FEEDBACK_TARGET = text(
    """SELECT 1 FROM messages m
JOIN conversations c ON c.tenant_id = m.tenant_id AND c.id = m.conversation_id
WHERE m.tenant_id = :t AND m.id = :m AND m.role = 'assistant' AND c.deleted_at IS NULL"""
)
_UPSERT = text(
    """INSERT INTO feedback (tenant_id, id, message_id, user_id, score, comment)
VALUES (:t, :id, :m, :u, :score, :comment)
ON CONFLICT (tenant_id, user_id, message_id)
DO UPDATE SET score = EXCLUDED.score, comment = EXCLUDED.comment"""
)


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str | None
    created_at: datetime
    updated_at: datetime


class ConversationPage(BaseModel):
    items: list[ConversationOut]
    next_cursor: str | None


class MessageOut(BaseModel):
    id: uuid.UUID
    turn_id: uuid.UUID
    role: str
    content: str
    status: str
    citations: list[Citation]
    refusal_code: str | None
    retrieval_degraded: bool
    steps: list[Status] | None
    created_at: datetime
    feedback_score: int | None


class MessagePage(BaseModel):
    items: list[MessageOut]
    next_cursor: str | None


def _whole(value: object) -> object:
    """`Literal[-1, 1]` alone also takes `1.0` and `true`."""
    if type(value) is not int:
        raise ValueError("not an integer")
    return value


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    score: Annotated[Literal[-1, 1], BeforeValidator(_whole)]
    comment: str | None = Field(default=None, max_length=COMMENT_MAX)

    @field_validator("comment")
    @classmethod
    def _storable(cls, value: str | None) -> str | None:
        if value is not None:
            value.encode()  # a lone surrogate raises UnicodeEncodeError, a ValueError
            if "\0" in value:
                raise ValueError("NUL character")
        return value


def _not_found() -> ApiError:
    return ApiError(404, "NOT_FOUND", "Not found.")


def encode_cursor(at: datetime, row_id: uuid.UUID) -> str:
    raw = json.dumps([at.isoformat(), str(row_id)])
    return base64.urlsafe_b64encode(raw.encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        at_text, id_text = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        at = datetime.fromisoformat(at_text)
        if at.tzinfo is None:
            raise ValueError("naive time")
        return at.astimezone(UTC), uuid.UUID(id_text)
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
        raise ApiError(422, "INVALID_REQUEST", "The request is not valid.") from exc


async def _rows(
    session: AsyncSession, statement: TextClause, params: dict[str, Any]
) -> list[dict[str, Any]]:
    return [row._asdict() for row in await session.execute(statement, params)]


async def list_conversations(
    session: AsyncSession, principal: Principal, cursor: str | None
) -> ConversationPage:
    # The first page starts above every row.
    at, row_id = datetime(9999, 12, 31, tzinfo=UTC), uuid.UUID(int=2**128 - 1)
    if cursor is not None:
        at, row_id = decode_cursor(cursor)
    params = {"t": principal.tenant_id, "at": at, "id": row_id, "n": PAGE_CONVERSATIONS + 1}
    rows = await _rows(session, _LIST, params)
    items = [ConversationOut(**row) for row in rows[:PAGE_CONVERSATIONS]]
    more = len(rows) > PAGE_CONVERSATIONS
    next_cursor = encode_cursor(items[-1].updated_at, items[-1].id) if more else None
    return ConversationPage(items=items, next_cursor=next_cursor)


async def get_conversation(
    session: AsyncSession, principal: Principal, conversation_id: uuid.UUID
) -> ConversationOut:
    rows = await _rows(session, _ONE, {"t": principal.tenant_id, "c": conversation_id})
    if not rows:
        raise _not_found()
    return ConversationOut(**rows[0])


async def list_messages(
    session: AsyncSession, principal: Principal, conversation_id: uuid.UUID, cursor: str | None
) -> MessagePage:
    # Decoded first: a bad cursor is a 422 that asks the database nothing.
    after = uuid.UUID(int=0) if cursor is None else decode_cursor(cursor)[1]
    params: dict[str, Any] = {"t": principal.tenant_id, "c": conversation_id}
    if (await session.execute(_EXISTS, params)).first() is None:
        raise _not_found()
    rows = await _rows(session, _MESSAGES, {**params, "after": after, "n": PAGE_MESSAGES + 1})
    items = [
        MessageOut(**{**row, "citations": row["citations"] or []}) for row in rows[:PAGE_MESSAGES]
    ]
    more = len(rows) > PAGE_MESSAGES
    next_cursor = encode_cursor(items[-1].created_at, items[-1].id) if more else None
    return MessagePage(items=items, next_cursor=next_cursor)


async def delete_conversation(
    session: AsyncSession, principal: Principal, conversation_id: uuid.UUID
) -> None:
    """A soft delete: every row stays."""
    params = {"t": principal.tenant_id, "c": conversation_id}
    if (await session.execute(_DELETE, params)).first() is None:
        raise _not_found()
    await session.commit()


async def send_feedback(
    session: AsyncSession,
    principal: Principal,
    redactor: RegexRedactor,
    cell_id: str,
    message_id: uuid.UUID,
    body: FeedbackIn,
) -> None:
    """The last feedback of a user on a message wins. A comment is stored redacted or not at all."""
    comment = None
    if body.comment:
        try:  # before the first query: no transaction is open meanwhile
            comment = (await asyncio.to_thread(redactor.redact, body.comment)).redacted_text
        except Exception as exc:
            log.warning("redaction_failed", error_type=type(exc).__name__)
            raise ApiError(503, "GUARD_ERROR", "The text could not be checked.") from exc
    params: dict[str, Any] = {"t": principal.tenant_id, "m": message_id}
    if (await session.execute(_FEEDBACK_TARGET, params)).first() is None:
        raise _not_found()
    await session.execute(
        _UPSERT,
        {
            **params,
            "id": to_uuid(new_id(cell_id)),
            "u": principal.user_id,
            "score": body.score,
            "comment": comment,
        },
    )
    await session.commit()
