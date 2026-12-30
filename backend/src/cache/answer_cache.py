"""Exact answer cache in Valkey (arch 04 4.13 and 12.6, ADR-048, ADR-058).

No row-level security stands behind `get` and `put`: the tenant border is the key name,
`fa:ac:{tenant_id}:{sha256}` (also the tenant inside the hash), so `tenant_id` is always
`Principal.tenant_id`, never a value from the request body. Every cited chunk is still re-read
under RLS. A Valkey error is a miss; only the operation and the error class are logged, because
an error message can hold a key or an answer.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, NamedTuple

import structlog
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from valkey.asyncio import Valkey

log = structlog.get_logger()

# Part of the hashed value: raise it when the meaning of a key field changes.
_KEY_VERSION = 1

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


class _Entry(BaseModel):
    """The stored JSON value of one key."""

    answer: str
    citations: list[dict[str, Any]]
    source_document_ids: list[uuid.UUID]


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


def _name(tenant_id: uuid.UUID, key: str) -> str:
    return f"fa:ac:{tenant_id}:{key}"


async def get(client: Valkey, tenant_id: uuid.UUID, key: str) -> CachedAnswer | None:
    """The unexpired entry of the tenant, or None.

    `tenant_id` is `Principal.tenant_id`, never from the request body. A hit is not yet
    releasable: the caller passes `chunk_ids` to `refetch_cited_chunks` and runs the verifiers
    again.
    """
    try:
        raw: bytes | None = await client.get(_name(tenant_id, key))
        if raw is None:
            return None
        entry = _Entry.model_validate_json(raw)
        return CachedAnswer(
            answer=entry.answer,
            citations=entry.citations,
            source_document_ids=entry.source_document_ids,
            chunk_ids=_chunk_ids(entry.citations),
        )
    except Exception as exc:  # not only ValkeyError: a value that does not parse is a miss too
        log.warning("valkey_error", operation="get", error_type=type(exc).__name__)
        return None


async def put(
    client: Valkey,
    tenant_id: uuid.UUID,
    key: str,
    answer: str,
    citations: list[dict[str, Any]],
    source_document_ids: Sequence[uuid.UUID],
    status: str,
    *,
    ttl_s: int,
) -> None:
    """Store or replace the answer of a `complete` turn; any other status writes nothing.

    `tenant_id` is `Principal.tenant_id`, never from the request body. `answer` is already
    redacted; `ttl_s` is `Settings.answer_cache_ttl_s`.
    """
    if status != "complete":
        return
    _chunk_ids(citations)  # fails here, not on a later hit, when a citation has no chunk id
    value = json.dumps(
        {
            "answer": answer,
            "citations": citations,
            "source_document_ids": [str(i) for i in source_document_ids],
        }
    )
    try:
        await client.set(_name(tenant_id, key), value, ex=ttl_s)
    except Exception as exc:  # a broken cache never fails a turn
        log.warning("valkey_error", operation="put", error_type=type(exc).__name__)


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
