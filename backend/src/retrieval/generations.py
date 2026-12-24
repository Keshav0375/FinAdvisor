"""Embedding generations: a new one is built beside the old one and flipped per tenant (arch 05-1
5.14). Runs as fa_worker, except `owner_sql`.

Every function works in the caller's session, which must be scoped to the tenant (`scope_session`),
and never commits: the caller's commit makes the step visible. A refused step leaves nothing behind.
Each step first locks the generation rows, so two flips or a flip and a retire run one after the
other. This relies on READ COMMITTED, the default.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.rls import PUBLIC_TENANT_ID

# Arch 05-1 5.14 and 13.6: recall@10 of a new generation may be at most this much worse.
MAX_RECALL_DROP_POINTS = 2.0

_MODEL_ID = re.compile(r"[A-Za-z0-9._-]+")

_LOCK = text(
    "SELECT gen, model_id, dim, status FROM embedding_generations ORDER BY gen FOR NO KEY UPDATE"
)
_SET_STATUS = text("UPDATE embedding_generations SET status = :status WHERE gen = :gen")
_POINTER = text("SELECT active_embed_gen FROM tenants WHERE id = :tenant_id")
_FLIP = text("UPDATE tenants SET active_embed_gen = :gen WHERE id = :tenant_id")
_IN_USE = text("SELECT EXISTS (SELECT 1 FROM tenants WHERE active_embed_gen = :gen)")
_VALID_INDEX = text(
    "SELECT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    "WHERE c.relname = :name AND i.indrelid = 'public.chunks'::regclass AND i.indisvalid)"
)


class GenerationError(Exception):
    """The step is refused; nothing changed."""


@dataclass(frozen=True)
class Validation:
    """The ladder rerun of one generation."""

    gen: int
    recall_drop_points: float  # recall@10 old minus new, in points; negative is better


def _index_name(gen: int) -> str:
    return f"chunks_embedding_gen{gen}_hnsw"


def owner_sql(gen: int, model_id: str, dim: int) -> tuple[str, str]:
    """The two owner steps of a new generation: (register the row, build its partial HNSW index).

    fa_worker may do neither. Run each as its own command as fa_owner, outside a transaction.
    The first lifts FORCE RLS inside its own transaction, because no policy lets the owner insert.
    The second is CONCURRENTLY, so ingest goes on; if it fails, drop the invalid index and rerun.
    """
    # The values are inlined, so each is checked here.
    if type(gen) is not int or not 0 < gen <= 32767:
        raise GenerationError("gen must be a positive smallint")
    if type(dim) is not int or dim <= 0:
        raise GenerationError("dim must be a positive integer")
    if not _MODEL_ID.fullmatch(model_id):
        raise GenerationError("malformed model id")
    register = (
        "BEGIN; "
        "ALTER TABLE embedding_generations NO FORCE ROW LEVEL SECURITY; "
        "INSERT INTO embedding_generations (gen, model_id, dim, status) "
        f"VALUES ({gen}, '{model_id}', {dim}, 'building'); "
        "ALTER TABLE embedding_generations FORCE ROW LEVEL SECURITY; "
        "COMMIT"
    )
    index = (
        f"CREATE INDEX CONCURRENTLY {_index_name(gen)} ON chunks "
        "USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64) "
        f"WHERE kind = 'child' AND embed_gen = {gen}"
    )
    return register, index


@asynccontextmanager
async def _locked(session: AsyncSession) -> AsyncIterator[dict[int, Any]]:
    """A savepoint holding the lock on all generation rows, by gen."""
    async with session.begin_nested():
        yield {row.gen: row for row in await session.execute(_LOCK)}


def _require(rows: dict[int, Any], gen: int, *statuses: str) -> Any:
    row = rows.get(gen)
    if row is None:
        raise GenerationError(f"generation {gen} is not registered")
    if row.status not in statuses:
        raise GenerationError(f"generation {gen} is {row.status}, not {' or '.join(statuses)}")
    return row


async def _update(session: AsyncSession, statement: Any, **params: Any) -> None:
    # A policy hides a row from an UPDATE without an error.
    result: Any = await session.execute(statement, params)
    if result.rowcount != 1:
        raise GenerationError(f"not updated, {result.rowcount} rows for {params}")


async def start_generation(session: AsyncSession, gen: int, model_id: str, dim: int) -> None:
    """Check that the owner steps are done, before any chunk is built into `gen`."""
    async with _locked(session) as rows:
        row = _require(rows, gen, "building")
        if (row.model_id, row.dim) != (model_id, dim):
            raise GenerationError(
                f"generation {gen} has model {row.model_id} with dim {row.dim}, "
                f"not {model_id} with {dim}"
            )
        if not await session.scalar(_VALID_INDEX, {"name": _index_name(int(gen))}):
            raise GenerationError(f"no valid index {_index_name(int(gen))}: see owner_sql")


async def mark_validating(session: AsyncSession, gen: int) -> None:
    async with _locked(session) as rows:
        _require(rows, gen, "building")
        await _update(session, _SET_STATUS, status="validating", gen=gen)


async def activate(
    session: AsyncSession, tenant_id: uuid.UUID, gen: int, validation: Validation
) -> None:
    """Point the tenant at `gen`; the first activation also sets the generation to `active`.

    The public tenant goes first: the retriever reads public chunks with the caller's generation.
    Build the tenant's chunks in `gen` before this call; it does not count them.
    """
    if validation.gen != gen:
        raise GenerationError(f"the validation record is for generation {validation.gen}")
    drop = validation.recall_drop_points
    if not (math.isfinite(drop) and drop <= MAX_RECALL_DROP_POINTS):
        raise GenerationError(f"recall@10 dropped {drop} points, limit {MAX_RECALL_DROP_POINTS}")
    async with _locked(session) as rows:
        status = _require(rows, gen, "validating", "active").status
        public = {"tenant_id": PUBLIC_TENANT_ID}
        if tenant_id != PUBLIC_TENANT_ID and await session.scalar(_POINTER, public) != gen:
            raise GenerationError(f"the public tenant is not on generation {gen} yet")
        await _update(session, _FLIP, gen=gen, tenant_id=tenant_id)
        if status == "validating":
            await _update(session, _SET_STATUS, status="active", gen=gen)


async def rollback(session: AsyncSession, tenant_id: uuid.UUID, prev_gen: int) -> None:
    """Point the tenant back at a generation that was active and is not retired."""
    async with _locked(session) as rows:
        _require(rows, prev_gen, "active")
        await _update(session, _FLIP, gen=prev_gen, tenant_id=tenant_id)


async def retire(session: AsyncSession, gen: int) -> None:
    """Close `gen` for good; its chunk rows stay.

    open: RLS shows fa_worker only its own and the public tenant, so the "no tenant points here"
    check does not cover the others. The operator must check every tenant before retiring.
    """
    async with _locked(session) as rows:
        _require(rows, gen, "building", "validating", "active")
        if await session.scalar(_IN_USE, {"gen": gen}):
            raise GenerationError(f"a tenant points to generation {gen}")
        await _update(session, _SET_STATUS, status="retired", gen=gen)
