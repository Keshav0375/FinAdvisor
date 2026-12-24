"""Exact answer cache in Postgres (arch 12.6, ADR-048).

Every call runs in the caller's transaction, where the principal settings (`app.tenant_id` and the
rest) are set: row-level security is what keeps tenants apart. Nothing here logs.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, NamedTuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Part of the hashed value: raise it when the meaning of a key field changes.
_KEY_VERSION = 1

_GET = text(
    """SELECT answer, citations, source_document_ids FROM answer_cache
    WHERE cache_key = :key AND expires_at > now()"""
)
_PUT = text(
    """INSERT INTO answer_cache
        (tenant_id, cache_key, answer, citations, source_document_ids, expires_at)
    VALUES (current_setting('app.tenant_id')::uuid, :key, :answer, CAST(:citations AS jsonb),
        :source_document_ids, now() + make_interval(secs => :ttl_s))
    ON CONFLICT (tenant_id, cache_key) DO UPDATE SET
        answer = EXCLUDED.answer,
        citations = EXCLUDED.citations,
        source_document_ids = EXCLUDED.source_document_ids,
        expires_at = EXCLUDED.expires_at"""
)
_CHUNKS = text(
    """SELECT id, content, parent_id FROM chunks
    WHERE id = ANY(:chunk_ids)
        AND valid_range @> CAST(:as_of AS date) AND upper_inf(system_range)"""
)


@dataclass(frozen=True)
class CachedAnswer:
    answer: str
    citations: list[dict[str, Any]]
    source_document_ids: list[uuid.UUID]
    chunk_ids: list[uuid.UUID]


class CitedChunk(NamedTuple):
    content: str
    parent_id: uuid.UUID | None


def cache_key(
    *,
    question: str,
    tenant: uuid.UUID,
    tier: int,
    jurisdictions: Iterable[str],
    acl_version: int,
    user_corpus_epoch: int,
    public_corpus_epoch: int,
    as_of: date,
    embed_gen: int,
    prompt_version: str,
    model: str,
) -> str:
    """sha256 hex of everything that can change an answer. `question` is already redacted."""
    # A datetime is a date to Python, but one instant has a different text in each time zone.
    if isinstance(as_of, datetime):
        raise TypeError("as_of must be a date, not a datetime")
    fields = {
        "v": _KEY_VERSION,
        "question": " ".join(question.split()).casefold(),
        "tenant": str(tenant),
        "tier": tier,
        "jurisdictions": sorted(set(jurisdictions)),
        "acl_version": acl_version,
        "user_corpus_epoch": user_corpus_epoch,
        "public_corpus_epoch": public_corpus_epoch,
        "as_of": as_of.isoformat(),
        "embed_gen": embed_gen,
        "prompt_version": prompt_version,
        "model": model,
    }
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _chunk_ids(citations: list[dict[str, Any]]) -> list[uuid.UUID]:
    """The cited chunk ids, once each. Each citation is an object with a `chunk_id`."""
    return list(dict.fromkeys(uuid.UUID(citation["chunk_id"]) for citation in citations))


async def get(session: AsyncSession, key: str) -> CachedAnswer | None:
    """The unexpired entry of the session's tenant, or None.

    A hit is not yet releasable: the caller passes `chunk_ids` to `refetch_cited_chunks` and runs
    the verifiers again.
    """
    row = (await session.execute(_GET, {"key": key})).one_or_none()
    if row is None:
        return None
    return CachedAnswer(
        answer=row.answer,
        citations=row.citations,
        source_document_ids=list(row.source_document_ids),
        chunk_ids=_chunk_ids(row.citations),
    )


async def put(
    session: AsyncSession,
    key: str,
    answer: str,
    citations: list[dict[str, Any]],
    source_document_ids: Sequence[uuid.UUID],
    status: str,
    *,
    ttl_s: int,
) -> None:
    """Store or replace the answer of a `complete` turn; any other status writes nothing.

    `answer` is already redacted; `ttl_s` is `Settings.answer_cache_ttl_s`. The caller commits.
    """
    if status != "complete":
        return
    _chunk_ids(citations)  # fails here, not on a later hit, when a citation has no chunk id
    await session.execute(
        _PUT,
        {
            "key": key,
            "answer": answer,
            "citations": json.dumps(citations),
            "source_document_ids": list(source_document_ids),
            "ttl_s": ttl_s,
        },
    )


async def refetch_cited_chunks(
    session: AsyncSession, chunk_ids: Sequence[uuid.UUID], *, as_of: date
) -> dict[uuid.UUID, CitedChunk] | None:
    """The cited chunks as the session sees them now, or None: treat the cache entry as a miss.

    None when any id is hidden by row-level security, not valid at `as_of` or superseded, and when
    there is no id at all (an answer that cites nothing cannot be verified again).
    """
    wanted = set(chunk_ids)
    rows = await session.execute(_CHUNKS, {"chunk_ids": list(wanted), "as_of": as_of})
    found = {row.id: CitedChunk(row.content, row.parent_id) for row in rows}
    if not wanted or found.keys() != wanted:
        return None
    return found
