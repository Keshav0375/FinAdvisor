"""Hybrid dense + FTS retrieval with reciprocal rank fusion (arch 05-1 5.12).

One statement, in the caller's session, under its RLS settings. Ids are unique per tenant only and
a caller sees its own and the public tenant, so every step keys on (tenant_id, id).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

import structlog
from sqlalchemy import Row, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.principal import Principal
from src.config import Settings
from src.retrieval.interfaces import Embedder, EmbedUnavailable, Passage, RetrievalResult

log = structlog.get_logger(__name__)

_QUERY_CANCELED = "57014"  # what statement_timeout raises
# Unknown setting, reserved prefix (pgvector loaded) or a value this version does not know.
_GUC_REJECTED = frozenset({"42704", "42602", "22023"})
# pgvector 0.8; keeps scanning when RLS filters out neighbours.
_ITERATIVE_SCAN_GUC = "hnsw.iterative_scan"

_SET = text("SELECT set_config(:name, :value, true)")
_ACTIVE_GEN = text(
    "SELECT g.gen, g.model_id FROM tenants t JOIN embedding_generations g "
    "ON g.gen = t.active_embed_gen WHERE t.id = :tenant_id"
)

# The inner ORDER BY is the distance alone so the HNSW index serves it; ties break outside.
_DENSE = """dense AS (
  SELECT tenant_id, id, parent_id, version_last_id, section_path, content,
         row_number() OVER (ORDER BY distance, tenant_id, id) AS r
  FROM (
    SELECT tenant_id, id, parent_id, version_last_id, section_path, content,
           embedding <=> CAST(CAST(:embedding AS text) AS halfvec) AS distance
    FROM chunks
    WHERE kind = 'child' AND embed_gen = {gen} AND embedding IS NOT NULL
      AND valid_range @> CAST(:as_of AS date) AND upper_inf(system_range)
    ORDER BY embedding <=> CAST(CAST(:embedding AS text) AS halfvec)
    LIMIT :leg_limit
  ) nearest
)"""

_ALL_WORDS = "websearch_to_tsquery('simple', :query)"
# Without a query vector any word matches (arch 12.2 stage 5).
# ' & ' with its spaces keeps a URL lexeme that holds '&' whole.
# shortcut: OR over common words ranks many rows; revisit if the leg hits RETRIEVAL_TIMEOUT_MS.
# Some 14k words overflow the SQL stack; the 16 KB body limit (E2-T16) keeps that out of reach.
_ANY_WORD = (
    "CAST(replace(CAST(plainto_tsquery('simple', :query) AS text), ' & ', ' | ') AS tsquery)"
)

_FTS = """fts AS (
  SELECT tenant_id, id, parent_id, version_last_id, section_path, content,
         row_number() OVER (ORDER BY ts_rank(tsv, q) DESC, tenant_id, id) AS r
  FROM chunks, {words} q
  WHERE kind = 'child' AND tsv @@ q AND embed_gen = {gen}
    AND valid_range @> CAST(:as_of AS date) AND upper_inf(system_range)
  ORDER BY ts_rank(tsv, q) DESC, tenant_id, id
  LIMIT :leg_limit
)"""

_MERGE = """, ranked AS (
  SELECT tenant_id, id, parent_id, version_last_id, section_path, content,
         sum(1.0 / (CAST(:rrf_k AS int) + r)) AS rrf
  FROM ({union}) u
  GROUP BY tenant_id, id, parent_id, version_last_id, section_path, content
  ORDER BY rrf DESC, tenant_id, id
  LIMIT :candidates
)
SELECT ranked.id AS chunk_id, ranked.version_last_id AS doc_version, ranked.section_path,
       coalesce(parent.content, ranked.content) AS text, ranked.parent_id,
       CAST(ranked.rrf AS float8) AS rrf
FROM ranked
LEFT JOIN (
  SELECT tenant_id, id, content FROM chunks
  WHERE valid_range @> CAST(:as_of AS date) AND upper_inf(system_range)
) parent ON parent.tenant_id = ranked.tenant_id AND parent.id = ranked.parent_id
ORDER BY ranked.rrf DESC, ranked.tenant_id, ranked.id"""


def statement(gen: int, *, dense: bool, any_word: bool = False) -> str:
    """The retrieval SQL for one embedding generation; `dense=False` is the FTS leg alone.

    `gen` is inlined (through int()): a bind parameter would not match the partial HNSW index.
    """
    legs = {"dense": _DENSE, "fts": _FTS} if dense else {"fts": _FTS}
    union = " UNION ALL ".join(f"SELECT * FROM {name}" for name in legs)
    words = _ANY_WORD if any_word else _ALL_WORDS
    ctes = ", ".join(leg.format(gen=int(gen), words=words) for leg in legs.values())
    return "WITH " + ctes + _MERGE.format(union=union)


def _sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


class Retriever:
    """`session` must already carry the principal's settings (see `get_principal_session`)."""

    def __init__(self, session: AsyncSession, embedder: Embedder, settings: Settings) -> None:
        self._session = session
        self._embedder = embedder
        self._settings = settings

    async def retrieve(self, principal: Principal, query: str, as_of: date) -> RetrievalResult:
        """Passages valid on `as_of`, best first; `degraded` means the FTS leg alone ran."""
        query = query.replace("\0", "")  # PostgreSQL text cannot hold NUL
        embedding: str | None = None
        try:
            [vector] = await self._embedder.embed([query])
            embedding = str(vector)
        except EmbedUnavailable:
            log.warning("retrieval_degraded", reason="embed_unavailable")
        result = await self._session.execute(_ACTIVE_GEN, {"tenant_id": principal.tenant_id})
        gen, model_id = result.one()
        if embedding is not None and model_id != self._settings.embed_model:
            # Vectors of two models never mix (arch 05-1 5.14): full text only.
            log.warning("retrieval_degraded", reason="embed_model_mismatch")
            embedding = None
        params: dict[str, Any] = {
            "query": query,
            "as_of": as_of,
            "leg_limit": self._settings.retrieval_leg_limit,
            "candidates": self._settings.retrieval_candidate_limit,
            "rrf_k": self._settings.rrf_k,
        }
        rows: Sequence[Row[Any]] | None = None
        if embedding is not None:
            try:
                rows = await self._read(int(gen), {**params, "embedding": embedding}, dense=True)
            except DBAPIError as exc:
                if _sqlstate(exc) != _QUERY_CANCELED:
                    raise
                log.warning("retrieval_degraded", reason="statement_timeout")
        degraded = rows is None
        if rows is None:
            any_word = embedding is None  # after a dense timeout all words stay
            rows = await self._read(int(gen), params, dense=False, any_word=any_word)
        passages = [Passage(**row._mapping, retrieval_degraded=degraded) for row in rows]
        return RetrievalResult(passages=passages, degraded=degraded)

    async def _read(
        self, gen: int, params: dict[str, Any], *, dense: bool, any_word: bool = False
    ) -> Sequence[Row[Any]]:
        # Rolling the savepoint back, also on success, undoes the SET LOCALs and clears a timeout,
        # so nothing leaks into the caller's transaction. The statement only reads.
        savepoint = await self._session.begin_nested()
        try:
            if dense:
                await self._set_guc("hnsw.ef_search", str(self._settings.hnsw_ef_search))
                await self._set_guc(_ITERATIVE_SCAN_GUC, "relaxed_order")
            timeout = str(self._settings.retrieval_timeout_ms)
            await self._session.execute(_SET, {"name": "statement_timeout", "value": timeout})
            sql = statement(gen, dense=dense, any_word=any_word)
            result = await self._session.execute(text(sql), params)
            return result.all()
        finally:
            await savepoint.rollback()

    async def _set_guc(self, name: str, value: str) -> None:
        try:
            async with self._session.begin_nested():
                await self._session.execute(_SET, {"name": name, "value": value})
        except DBAPIError as exc:
            if _sqlstate(exc) not in _GUC_REJECTED:
                raise
            log.warning("retrieval_guc_rejected", guc=name)
