"""The v3 schema (E1-T2, arch 05 5.3, 5.12, 5.13) against a real PostgreSQL 17 with pgvector.

Each test migrates its own throwaway database with the `jobs migrate` job and drops it afterwards.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from typing import Any

import asyncpg
import pytest

from tests.test_migrations import (
    HEAD,
    _admin_url,
    _alembic,
    _dump,
    _migrate,
    _scalars_sync,
    new_database,  # noqa: F401  (fixture)
    pg_tools,  # noqa: F401  (fixture)
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

TS = "timestamp with time zone"

# 05 5.3, column by column. turn_events.user_id is the one addition: the 5.11 policy needs it.
COLUMNS: dict[str, dict[str, str]] = {
    "tenants": {
        "id": "uuid",
        "slug": "text",
        "kind": "text",
        "home_cell": "text",
        "corpus_epoch": "bigint",
        "acl_version": "bigint",
        "active_embed_gen": "smallint",
        "llm_egress_ack": "boolean",
    },
    "users": {
        "tenant_id": "uuid",
        "id": "uuid",
        "idp_sub": "text",
        "role": "text",
        "tier": "smallint",
        "jurisdictions": "text[]",
    },
    "documents": {
        "tenant_id": "uuid",
        "id": "uuid",
        "doc_key": "text",
        "source_id": "text",
        "title": "text",
        "doc_type": "text",
        "jurisdiction": "text",
        "tier_required": "smallint",
        "licence_class": "text",
        "source_class": "text",
        "status": "text",
    },
    "document_versions": {
        "tenant_id": "uuid",
        "version_id": "uuid",
        "doc_id": "uuid",
        "version_key": "text",
        "valid_range": "daterange",
        "system_range": "tstzrange",
        "bronze_sha256": "text",
        "parser_version": "text",
        "attribution_text": "text",
        "scan_passed": "boolean",
        "status": "text",
    },
    "chunks": {
        "tenant_id": "uuid",
        "id": "uuid",
        "document_id": "uuid",
        "version_first_id": "uuid",
        "version_last_id": "uuid",
        "parent_id": "uuid",
        "kind": "text",
        "chunk_index": "integer",
        "section_path": "text",
        "content": "text",
        "context_prefix": "text",
        "chunk_hash": "text",
        "valid_range": "daterange",
        "system_range": "tstzrange",
        "embed_gen": "smallint",
        "embedding": "halfvec(1024)",
        "tsv": "tsvector",
        "tier_required": "smallint",
        "jurisdiction": "text",
    },
    "embedding_generations": {
        "gen": "smallint",
        "model_id": "text",
        "dim": "integer",
        "status": "text",
    },
    "conversations": {
        "tenant_id": "uuid",
        "id": "uuid",
        "user_id": "uuid",
        "title": "text",
        "created_at": TS,
        "updated_at": TS,
    },
    "messages": {
        "tenant_id": "uuid",
        "id": "uuid",
        "conversation_id": "uuid",
        "turn_id": "uuid",
        "role": "text",
        "content": "text",
        "status": "text",
        "model": "text",
        "prompt_version": "text",
        "citations": "jsonb",
        "retrieval_chunk_ids": "uuid[]",
        "retrieval_degraded": "boolean",
        "usage": "jsonb",
        "refusal_code": "text",
    },
    "turn_events": {
        "tenant_id": "uuid",
        "turn_id": "uuid",
        "seq": "integer",
        "user_id": "uuid",
        "event": "text",
        "data": "jsonb",
        "request_hash": "text",
        "expires_at": TS,
    },
    "answer_cache": {
        "tenant_id": "uuid",
        "cache_key": "text",
        "answer": "text",
        "citations": "jsonb",
        "source_document_ids": "uuid[]",
        "expires_at": TS,
    },
    "ingest_jobs": {
        "tenant_id": "uuid",
        "id": "uuid",
        "source_id": "text",
        "connector": "text",
        "state": "text",
        "attempts": "integer",
        "claimed_at": TS,
    },
    "outbox": {
        "tenant_id": "uuid",
        "id": "uuid",
        "aggregate_id": "uuid",
        "aggregate_seq": "bigint",
        "event_type": "text",
        "schema_version": "integer",
        "payload": "jsonb",
        "created_at": TS,
        "published_at": TS,
    },
    "quarantine_items": {
        "tenant_id": "uuid",
        "id": "uuid",
        "document_id": "uuid",
        "bronze_sha256": "text",
        "stage": "text",
        "rule": "text",
        "detail": "text",
    },
    "erasure_ledger": {
        "tenant_id": "uuid",
        "doc_key_hash": "text",
        "sha256": "text",
        "request_id": "uuid",
        "requested_at": TS,
    },
    "erasure_proof": {
        "tenant_id": "uuid",
        "request_id": "uuid",
        "stores_checked": "text[]",
        "rows_removed": "jsonb",
        "s3_probe_result": "jsonb",
        "proved_at": TS,
    },
    "llm_ledger": {
        "id": "uuid",
        "ts": TS,
        "provider": "text",
        "model": "text",
        "tokens_in": "integer",
        "tokens_out": "integer",
        "cost_usd": "numeric",
        "request_id": "text",
    },
    "langfuse_usage": {"month": "date", "units": "bigint"},
    "eval_scores": {
        "tenant_id": "uuid",
        "id": "uuid",
        "message_id": "uuid",
        "judge_model": "text",
        "metric": "text",
        "score": "double precision",
        "created_at": TS,
    },
    "feedback": {
        "tenant_id": "uuid",
        "id": "uuid",
        "message_id": "uuid",
        "user_id": "uuid",
        "score": "smallint",
        "comment": "text",
    },
}
V2_TABLES = {"v2_documents", "v2_chunks", "suitability_rules", "alembic_version"}
GLOBAL_TABLES = {"tenants", "embedding_generations", "llm_ledger", "langfuse_usage"}

# (table, columns, referenced table, referenced columns)
TENANT_FK = {(table, "tenant_id", "tenants", "id") for table in set(COLUMNS) - GLOBAL_TABLES}
COMPOSITE_FK = {
    (table, f"tenant_id,{column}", parent, f"tenant_id,{key}")
    for table, column, parent, key in (
        ("document_versions", "doc_id", "documents", "id"),
        ("chunks", "document_id", "documents", "id"),
        ("chunks", "version_first_id", "document_versions", "version_id"),
        ("chunks", "version_last_id", "document_versions", "version_id"),
        ("chunks", "parent_id", "chunks", "id"),
        ("conversations", "user_id", "users", "id"),
        ("messages", "conversation_id", "conversations", "id"),
        ("turn_events", "user_id", "users", "id"),
        ("quarantine_items", "document_id", "documents", "id"),
        ("eval_scores", "message_id", "messages", "id"),
        ("feedback", "message_id", "messages", "id"),
        ("feedback", "user_id", "users", "id"),
    )
}
GENERATION_FK = {
    ("tenants", "active_embed_gen", "embedding_generations", "gen"),
    ("chunks", "embed_gen", "embedding_generations", "gen"),
}

T0 = datetime(2026, 1, 1, tzinfo=UTC)
T1 = datetime(2026, 2, 1, tzinfo=UTC)
CURRENT = asyncpg.Range(T0, None)
CLOSED = asyncpg.Range(T0, T1)


def _years(first: int, last: int | None) -> asyncpg.Range:
    return asyncpg.Range(date(first, 1, 1), None if last is None else date(last, 1, 1))


@pytest.fixture
def database(new_database: Callable[[], str]) -> str:  # noqa: F811
    name = new_database()
    migrated = _migrate(name)
    assert migrated.returncode == 0, migrated.stdout + migrated.stderr
    return name


@pytest.fixture
async def conn(database: str) -> AsyncIterator[asyncpg.Connection]:
    url = _admin_url()
    connection = await asyncpg.connect(
        host=url.host, port=url.port, user=url.username, password=url.password, database=database
    )
    yield connection
    await connection.close()


async def _insert(conn: asyncpg.Connection, table: str, row: dict[str, Any]) -> None:
    columns = ", ".join(row)
    values = ", ".join(f"${n}" for n in range(1, len(row) + 1))
    await conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({values})", *row.values())


async def _rejects(
    conn: asyncpg.Connection,
    error: type[asyncpg.PostgresError],
    constraint: str,
    table: str,
    row: dict[str, Any],
) -> None:
    with pytest.raises(error) as raised:
        await _insert(conn, table, row)
    assert raised.value.constraint_name == constraint


def _row(table: str, ids: dict[str, uuid.UUID]) -> dict[str, Any]:
    """A valid row of `table` for the tenant whose parent ids are in `ids`."""
    rows: dict[str, dict[str, Any]] = {
        "users": {
            "id": uuid.uuid4(),
            "idp_sub": uuid.uuid4().hex,
            "role": "advisor",
            "tier": 2,
            "jurisdictions": ["US", "UK"],
        },
        "documents": {
            "id": uuid.uuid4(),
            "doc_key": uuid.uuid4().hex,
            "source_id": "s2",
            "title": "t",
            "doc_type": "regulation",
            "jurisdiction": "US",
            "tier_required": 1,
            "licence_class": "public",
            "source_class": "regulator",
            "status": "active",
        },
        "document_versions": {
            "version_id": uuid.uuid4(),
            "doc_id": ids.get("document"),
            "version_key": uuid.uuid4().hex,
            "valid_range": _years(2000, 2001),
            "system_range": CURRENT,
            "bronze_sha256": "b" * 64,
            "parser_version": "1",
            "scan_passed": True,
            "status": "active",
        },
        "chunks": {
            "id": uuid.uuid4(),
            "document_id": ids.get("document"),
            "version_first_id": ids.get("version"),
            "version_last_id": ids.get("version"),
            "parent_id": ids.get("chunk"),
            "kind": "child",
            "chunk_index": 0,
            "section_path": uuid.uuid4().hex,
            "content": "custody of client assets",
            "chunk_hash": "a" * 64,
            "valid_range": _years(2020, 2021),
            "system_range": CURRENT,
            "embed_gen": 1,
            "tier_required": 1,
            "jurisdiction": "US",
        },
        "conversations": {"id": uuid.uuid4(), "user_id": ids.get("user")},
        "messages": {
            "id": uuid.uuid4(),
            "conversation_id": ids.get("conversation"),
            "turn_id": uuid.uuid4(),
            "role": "user",
            "content": "q",
            "status": "complete",
        },
        "turn_events": {
            "turn_id": uuid.uuid4(),
            "seq": 0,
            "user_id": ids.get("user"),
            "event": "turn",
            "data": "{}",
            "expires_at": T1,
        },
        "quarantine_items": {
            "id": uuid.uuid4(),
            "document_id": ids.get("document"),
            "bronze_sha256": "b" * 64,
            "stage": "scan",
            "rule": "r",
        },
        "eval_scores": {
            "id": uuid.uuid4(),
            "message_id": ids.get("message"),
            "judge_model": "j",
            "metric": "m",
            "score": 0.5,
        },
        "feedback": {
            "id": uuid.uuid4(),
            "message_id": ids.get("message"),
            "user_id": ids.get("user"),
            "score": 1,
        },
    }
    return {"tenant_id": ids["tenant"], **rows[table]}


async def _seed_tenant(conn: asyncpg.Connection, slug: str) -> dict[str, uuid.UUID]:
    """One tenant with one parent row of each kind."""
    ids = {"tenant": uuid.uuid4()}
    await _insert(conn, "tenants", {"id": ids["tenant"], "slug": slug, "kind": "firm"})
    for name, table, key in (
        ("user", "users", "id"),
        ("document", "documents", "id"),
        ("version", "document_versions", "version_id"),
        ("chunk", "chunks", "id"),
        ("conversation", "conversations", "id"),
        ("message", "messages", "id"),
    ):
        row = _row(table, ids)
        if table == "chunks":
            row.update(kind="parent", parent_id=None)
        if table == "document_versions":
            row.update(valid_range=_years(1990, 1991))
        await _insert(conn, table, row)
        ids[name] = row[key]
    return ids


def _execute(database: str, statement: str) -> None:
    """Run and commit one statement."""

    async def run() -> None:
        url = _admin_url()
        connection = await asyncpg.connect(
            host=url.host,
            port=url.port,
            user=url.username,
            password=url.password,
            database=database,
        )
        try:
            await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(run())


def test_all_tables_exist(new_database: Callable[[], str]) -> None:  # noqa: F811
    database = new_database()
    migrated = _migrate(database)
    assert migrated.returncode == 0, migrated.stdout + migrated.stderr
    assert _scalars_sync(database, "SELECT version_num FROM alembic_version") == [HEAD]

    found = _scalars_sync(
        database,
        "SELECT c.relname || '|' || a.attname || '|' || format_type(a.atttypid, a.atttypmod) "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' "
        "AND a.attnum > 0 AND NOT a.attisdropped",
    )
    columns: dict[str, dict[str, str]] = {}
    for line in found:
        table, column, column_type = line.split("|")
        columns.setdefault(table, {})[column] = column_type
    assert len(COLUMNS) == 19
    assert set(columns) == set(COLUMNS) | V2_TABLES
    for table, expected in COLUMNS.items():
        assert columns[table] == expected, table

    assert _scalars_sync(
        database, "SELECT concat_ws('|', gen, model_id, dim, status) FROM embedding_generations"
    ) == ["1|voyage-4|1024|active"]
    assert _scalars_sync(
        database, "SELECT relname FROM pg_class WHERE relpersistence = 'u' AND relkind = 'r'"
    ) == ["answer_cache"]
    # Ids are app-generated UUIDv7: no v3 column defaults to a random v4.
    assert (
        _scalars_sync(
            database,
            "SELECT table_name || '.' || column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_default LIKE '%uuid%' "
            "AND table_name NOT IN ('v2_documents', 'v2_chunks', 'suitability_rules')",
        )
        == []
    )


def test_hnsw_and_gin_indexes(database: str) -> None:
    assert _scalars_sync(
        database,
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = 'chunks'::regclass AND attname = 'embedding'",
    ) == ["halfvec(1024)"]

    indexes = dict(
        line.split("|", 1)
        for line in _scalars_sync(
            database,
            "SELECT indexname || '|' || indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename = 'chunks'",
        )
    )
    hnsw = indexes["chunks_embedding_gen1_hnsw"]
    assert "USING hnsw (embedding halfvec_cosine_ops)" in hnsw
    assert "m='16', ef_construction='64'" in hnsw
    assert hnsw.endswith("WHERE ((kind = 'child'::text) AND (embed_gen = 1))")
    assert "USING gin (tsv)" in indexes["chunks_tsv_gin"]
    for name, columns in {
        "chunks_document_idx": "(tenant_id, document_id)",
        "chunks_parent_idx": "(tenant_id, parent_id)",
        "chunks_access_idx": "(tenant_id, tier_required, jurisdiction)",
        "chunks_hash_idx": "(tenant_id, chunk_hash, embed_gen)",
    }.items():
        assert indexes[name].endswith(f"USING btree {columns}"), name

    assert _scalars_sync(
        database,
        "SELECT generation_expression FROM information_schema.columns "
        "WHERE table_name = 'chunks' AND column_name = 'tsv' AND is_generated = 'ALWAYS'",
    ) == ["to_tsvector('simple'::regconfig, ((section_path || ' '::text) || content))"]


async def test_bitemporal_constraints(conn: asyncpg.Connection) -> None:
    ids = await _seed_tenant(conn, "a")

    # document_versions: no two current, published versions of a document overlap.
    exclusion = asyncpg.ExclusionViolationError
    first = _row("document_versions", ids) | {"valid_range": _years(2020, 2022)}
    await _insert(conn, "document_versions", first)
    overlap = _row("document_versions", ids) | {"valid_range": _years(2021, 2023)}
    for status in ("active", "superseded"):
        await _rejects(
            conn,
            exclusion,
            "document_versions_no_overlap",
            "document_versions",
            overlap | {"status": status},
        )
    for status in ("ingesting", "quarantined", "erased"):
        row = overlap | {"version_id": uuid.uuid4(), "version_key": status, "status": status}
        await _insert(conn, "document_versions", row)
    closed = overlap | {"version_id": uuid.uuid4(), "version_key": "old", "system_range": CLOSED}
    await _insert(conn, "document_versions", closed)

    # Same (doc_id, version_key, bronze_sha256) again, on a range that does not overlap.
    again = first | {"version_id": uuid.uuid4(), "valid_range": _years(2030, 2031)}
    await _rejects(
        conn,
        asyncpg.UniqueViolationError,
        "document_versions_idem",
        "document_versions",
        again,
    )

    # chunks: text A, then B, then A again is three rows, two of them with the hash of A.
    a_first = _row("chunks", ids) | {"section_path": "275.1"}
    for chunk_hash, valid_range in (
        ("a" * 64, _years(2020, 2021)),
        ("b" * 64, _years(2021, 2022)),
        ("a" * 64, _years(2022, None)),
    ):
        row = a_first | {"id": uuid.uuid4(), "chunk_hash": chunk_hash, "valid_range": valid_range}
        await _insert(conn, "chunks", row)
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM chunks WHERE section_path = '275.1' AND chunk_hash = $1", "a" * 64
        )
        == 2
    )
    overlapping = a_first | {"id": uuid.uuid4(), "chunk_hash": "c" * 64}
    await _rejects(conn, exclusion, "chunks_no_overlap", "chunks", overlapping)

    # Identity holds for closed rows too, where the exclusion does not apply.
    same_identity = a_first | {"id": uuid.uuid4(), "system_range": CLOSED}
    await _rejects(conn, asyncpg.UniqueViolationError, "chunks_identity", "chunks", same_identity)
    unbounded = same_identity | {
        "section_path": "275.2",
        "valid_range": asyncpg.Range(None, date(2020, 1, 1)),
    }
    await _insert(conn, "chunks", unbounded)
    await _rejects(
        conn,
        asyncpg.UniqueViolationError,
        "chunks_identity",
        "chunks",
        unbounded | {"id": uuid.uuid4()},
    )

    # A parent at the same position (its own text, so its own hash) and a new embedding
    # generation are other identities.
    parent = {"id": uuid.uuid4(), "kind": "parent", "parent_id": None, "chunk_hash": "d" * 64}
    await _insert(conn, "chunks", a_first | parent)
    await _insert(
        conn,
        "embedding_generations",
        {"gen": 2, "model_id": "next", "dim": 1024, "status": "building"},
    )
    await _insert(conn, "chunks", a_first | {"id": uuid.uuid4(), "embed_gen": 2})

    # Only a child may hold an embedding.
    embed = (
        "UPDATE chunks SET embedding = array_fill(0.1::real, ARRAY[1024])::halfvec WHERE id = $1"
    )
    child = _row("chunks", ids)
    await _insert(conn, "chunks", child)
    assert await conn.execute(embed, child["id"]) == "UPDATE 1"
    with pytest.raises(asyncpg.CheckViolationError) as raised:
        await conn.execute(embed, ids["chunk"])
    assert raised.value.constraint_name == "chunks_embedding_child_only"


async def test_fk_starts_with_tenant_id(conn: asyncpg.Connection) -> None:
    found = await conn.fetch(
        """
        SELECT c.conrelid::regclass::text AS child, c.confrelid::regclass::text AS parent,
               (SELECT string_agg(a.attname, ',' ORDER BY k.n)
                  FROM unnest(c.conkey) WITH ORDINALITY k(attnum, n)
                  JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum) AS cols,
               (SELECT string_agg(a.attname, ',' ORDER BY k.n)
                  FROM unnest(c.confkey) WITH ORDINALITY k(attnum, n)
                  JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.attnum) AS refs
          FROM pg_constraint c
         WHERE c.contype = 'f' AND c.connamespace = 'public'::regnamespace
           AND c.conrelid::regclass::text = ANY($1)
        """,
        list(COLUMNS),
    )
    keys = {(r["child"], r["cols"], r["parent"], r["refs"]) for r in found}
    assert keys == TENANT_FK | COMPOSITE_FK | GENERATION_FK

    ids_a = await _seed_tenant(conn, "a")
    ids_b = await _seed_tenant(conn, "b")
    referenced = {
        ("documents", "id"): "document",
        ("document_versions", "version_id"): "version",
        ("chunks", "id"): "chunk",
        ("users", "id"): "user",
        ("conversations", "id"): "conversation",
        ("messages", "id"): "message",
    }
    for table, columns, parent, refs in sorted(COMPOSITE_FK):
        column, key = columns.split(",")[1], refs.split(",")[1]
        # The same row is valid with the tenant's own parent, so only the tenant can fail it.
        transaction = conn.transaction()
        await transaction.start()
        await _insert(conn, table, _row(table, ids_b))
        await transaction.rollback()

        await _rejects(
            conn,
            asyncpg.ForeignKeyViolationError,
            f"{table}_tenant_id_{column}_fkey",
            table,
            _row(table, ids_b) | {column: ids_a[referenced[parent, key]]},
        )

    # A quarantined item may name no document.
    await _insert(conn, "quarantine_items", _row("quarantine_items", ids_a) | {"document_id": None})


def test_migration_roundtrip(
    database: str,
    new_database: Callable[[], str],  # noqa: F811
    pg_tools: None,  # noqa: F811
) -> None:
    head_dump = _dump(database)
    baseline = new_database()
    _alembic(baseline, "upgrade", "0001")

    _alembic(database, "downgrade", "0001")
    assert _scalars_sync(database, "SELECT version_num FROM alembic_version") == ["0001"]
    assert _dump(database) == _dump(baseline)

    # A v2 row written at the baseline is still there, under the new name, after the upgrade.
    _execute(
        database,
        "INSERT INTO documents (title, doc_type, jurisdiction, last_reviewed_at, raw_content) "
        "VALUES ('kept', 'compliance_memo', 'US', DATE '2026-01-01', 'x')",
    )
    _alembic(database, "upgrade", "head")
    assert _scalars_sync(database, "SELECT version_num FROM alembic_version") == [HEAD]
    assert _scalars_sync(database, "SELECT title FROM v2_documents") == ["kept"]
    assert _dump(database) == head_dump
