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
        "monthly_budget_usd": "numeric(12,6)",
    },
    "users": {
        "tenant_id": "uuid",
        "id": "uuid",
        "idp_sub": "text",
        "role": "text",
        "tier": "smallint",
        "jurisdictions": "text[]",
        "display_name": "text",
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
        "deleted_at": TS,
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
        "created_at": TS,
        "steps": "jsonb",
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
        "tenant_id": "uuid",
        "turn_id": "uuid",
        "month": "date",
        "estimated": "boolean",
    },
    "tenant_budget": {"tenant_id": "uuid", "month": "date", "used_usd": "numeric(12,6)"},
    "budget_reservation": {
        "turn_id": "uuid",
        "tenant_id": "uuid",
        "month": "date",
        "amount_usd": "numeric(12,6)",
        "created_at": TS,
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

# Every primary key and unique index, as pg_get_indexdef writes it after "USING btree ".
UNIQUE_KEYS = {
    "tenants": {"PK (id)", "(slug)"},
    "users": {"PK (tenant_id, id)", "(tenant_id, idp_sub)"},
    "documents": {"PK (tenant_id, id)", "(tenant_id, doc_key)"},
    "document_versions": {
        "PK (tenant_id, version_id)",
        "(tenant_id, doc_id, version_key, bronze_sha256) WHERE upper_inf(system_range)",
    },
    "chunks": {
        "PK (tenant_id, id)",
        "(tenant_id, document_id, section_path, chunk_index, kind, chunk_hash, "
        "lower(valid_range), embed_gen) NULLS NOT DISTINCT WHERE upper_inf(system_range)",
    },
    "embedding_generations": {"PK (gen)"},
    "conversations": {"PK (tenant_id, id)"},
    "messages": {"PK (tenant_id, id)"},
    "turn_events": {"PK (tenant_id, turn_id, seq)"},
    "ingest_jobs": {"PK (tenant_id, id)"},
    "outbox": {"PK (tenant_id, id)"},
    "quarantine_items": {"PK (tenant_id, id)"},
    "erasure_ledger": {"PK (tenant_id, doc_key_hash, sha256)"},
    "erasure_proof": {"PK (tenant_id, request_id)"},
    "llm_ledger": {"PK (id)"},
    "langfuse_usage": {"PK (month)"},
    "tenant_budget": {"PK (tenant_id, month)"},
    "budget_reservation": {"PK (turn_id)"},
    "eval_scores": {"PK (tenant_id, id)"},
    "feedback": {"PK (tenant_id, id)", "(tenant_id, user_id, message_id)"},
}


def _one_of(column: str, *values: str) -> str:
    listed = ", ".join(f"'{value}'::text" for value in values)
    return f"CHECK (({column} = ANY (ARRAY[{listed}])))"


TIER = "CHECK (((tier_required >= 1) AND (tier_required <= 3)))"
CHECKS = [
    ("tenants", _one_of("kind", "firm", "public", "eval")),
    ("users", _one_of("role", "advisor", "compliance", "admin")),
    ("users", "CHECK (((tier >= 1) AND (tier <= 3)))"),
    ("users", "CHECK ((jurisdictions <@ ARRAY['US'::text, 'EU'::text, 'UK'::text]))"),
    ("documents", TIER),
    (
        "document_versions",
        _one_of("status", "ingesting", "active", "superseded", "quarantined", "erased"),
    ),
    ("chunks", _one_of("kind", "child", "parent")),
    ("chunks", TIER),
    ("chunks", "CHECK (((embedding IS NULL) OR (kind = 'child'::text)))"),
    ("embedding_generations", _one_of("status", "building", "validating", "active", "retired")),
    ("messages", _one_of("status", "complete", "refused", "interrupted", "failed")),
    ("ingest_jobs", _one_of("state", "queued", "running", "done", "failed")),
    ("quarantine_items", _one_of("stage", "scan", "contract")),
    ("langfuse_usage", "CHECK ((EXTRACT(day FROM month) = (1)::numeric))"),
    ("feedback", "CHECK ((score = ANY (ARRAY['-1'::integer, 1])))"),
]

# Every other column is NOT NULL.
NULLABLE = {
    "document_versions.attribution_text",
    "chunks.parent_id",
    "chunks.context_prefix",
    "chunks.embedding",
    "chunks.tsv",
    "conversations.title",
    "messages.model",
    "messages.prompt_version",
    "messages.citations",
    "messages.retrieval_chunk_ids",
    "messages.usage",
    "messages.refusal_code",
    "turn_events.request_hash",
    "ingest_jobs.claimed_at",
    "outbox.published_at",
    "quarantine_items.document_id",
    "quarantine_items.detail",
    "llm_ledger.request_id",
    "llm_ledger.tenant_id",
    "llm_ledger.turn_id",
    "feedback.comment",
    "conversations.deleted_at",
    "messages.steps",
    "users.display_name",
}
# Every other column has no default.
DEFAULTS = {
    "tenants.home_cell": "'use1-a'::text",
    "tenants.corpus_epoch": "0",
    "tenants.acl_version": "0",
    "tenants.active_embed_gen": "2",
    "tenants.llm_egress_ack": "false",
    "tenants.monthly_budget_usd": "0",
    "tenant_budget.used_usd": "0",
    "budget_reservation.created_at": "now()",
    "document_versions.scan_passed": "false",
    "conversations.created_at": "now()",
    "conversations.updated_at": "now()",
    "messages.retrieval_degraded": "false",
    "messages.created_at": "now()",
    "ingest_jobs.attempts": "0",
    "outbox.created_at": "now()",
    "erasure_ledger.requested_at": "now()",
    "erasure_proof.proved_at": "now()",
    "llm_ledger.ts": "now()",
    "llm_ledger.estimated": "false",
    "langfuse_usage.units": "0",
    "eval_scores.created_at": "now()",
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
            "embed_gen": 2,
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


async def _seed_tenant(
    conn: asyncpg.Connection,
    slug: str,
    same_ids: dict[str, uuid.UUID] | None = None,
    tenant_id: uuid.UUID | None = None,
    kind: str = "firm",
) -> dict[str, uuid.UUID]:
    """One tenant with one parent row of each kind, under the ids of `same_ids` when given."""
    ids = {"tenant": tenant_id or uuid.uuid4()}
    await _insert(conn, "tenants", {"id": ids["tenant"], "slug": slug, "kind": kind})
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
        if same_ids:
            row[key] = same_ids[name]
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
    assert len(COLUMNS) == 20
    assert set(columns) == set(COLUMNS) | V2_TABLES
    for table, expected in COLUMNS.items():
        assert columns[table] == expected, table

    assert (
        _scalars_sync(
            database, "SELECT relname FROM pg_class WHERE relpersistence = 'u' AND relkind = 'r'"
        )
        == []
    )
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


def test_keys_checks_and_defaults(database: str) -> None:
    keys: dict[str, set[str]] = {}
    for line in _scalars_sync(
        database,
        "SELECT t.relname || '|' || CASE WHEN i.indisprimary THEN 'PK ' ELSE '' END "
        "|| split_part(pg_get_indexdef(i.indexrelid), ' USING btree ', 2) "
        "FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid "
        "WHERE i.indisunique AND t.relnamespace = 'public'::regnamespace",
    ):
        table, definition = line.split("|", 1)
        if table in COLUMNS:
            keys.setdefault(table, set()).add(definition)
    assert keys == UNIQUE_KEYS

    checks = [
        tuple(line.split("|", 1))
        for line in _scalars_sync(
            database,
            "SELECT conrelid::regclass::text || '|' || pg_get_constraintdef(oid) "
            "FROM pg_constraint WHERE contype = 'c' AND connamespace = 'public'::regnamespace",
        )
    ]
    assert sorted(check for check in checks if check[0] in COLUMNS) == sorted(CHECKS)

    nullable, defaults = set(), {}
    for line in _scalars_sync(
        database,
        "SELECT concat_ws('|', table_name, column_name, is_nullable, column_default) "
        "FROM information_schema.columns WHERE table_schema = 'public'",
    ):
        table, column, is_nullable, *default = line.split("|", 3)
        if table not in COLUMNS:
            continue
        if is_nullable == "YES":
            nullable.add(f"{table}.{column}")
        if default:
            defaults[f"{table}.{column}"] = default[0]
    assert nullable == NULLABLE
    assert defaults == DEFAULTS

    assert _scalars_sync(
        database,
        "SELECT concat_ws('|', gen, model_id, dim, status) FROM embedding_generations ORDER BY gen",
    ) == ["1|voyage-4|1024|retired", "2|text-embedding-3-small|1024|active"]
    assert _scalars_sync(
        database,
        "SELECT indexname FROM pg_indexes WHERE indexname = 'chunks_embedding_gen2_hnsw'",
    ) == ["chunks_embedding_gen2_hnsw"]
    _execute(
        database, "INSERT INTO tenants (id, slug, kind) VALUES (gen_random_uuid(), 'new', 'firm')"
    )
    new_tenant = "SELECT active_embed_gen FROM tenants WHERE slug = 'new'"
    assert _scalars_sync(database, new_tenant) == [2]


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
    hnsw = indexes["chunks_embedding_gen2_hnsw"]
    assert "USING hnsw (embedding halfvec_cosine_ops)" in hnsw
    assert "m='16', ef_construction='64'" in hnsw
    assert hnsw.endswith("WHERE ((kind = 'child'::text) AND (embed_gen = 2))")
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
    # A second tenant with the same ids and a second document: every key is scoped by both.
    twin = await _seed_tenant(conn, "twin", same_ids=ids)
    other_document = _row("documents", ids)
    await _insert(conn, "documents", other_document)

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

    # Another document or tenant may hold the same range and the same idem key.
    for scope in ({"doc_id": other_document["id"]}, {"tenant_id": twin["tenant"]}):
        row = first | {"version_id": uuid.uuid4()} | scope
        await _insert(conn, "document_versions", row)

    # Same (doc_id, version_key, bronze_sha256) again, on a range that does not overlap.
    again = first | {"version_id": uuid.uuid4(), "valid_range": _years(2030, 2031)}
    await _rejects(
        conn,
        asyncpg.UniqueViolationError,
        "document_versions_idem",
        "document_versions",
        again,
    )
    # The same version_key with other bytes is another key, and so is the old key once its row
    # is no longer current.
    other_bytes = {"version_id": uuid.uuid4(), "bronze_sha256": "c" * 64}
    await _insert(
        conn, "document_versions", again | other_bytes | {"valid_range": _years(2032, 2033)}
    )
    await conn.execute(
        "UPDATE document_versions SET system_range = $1 WHERE version_id = $2",
        CLOSED,
        first["version_id"],
    )
    await _insert(conn, "document_versions", again)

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
    # The same text over the same range at another position, document or tenant.
    for scope in (
        {"chunk_index": 1},
        {"section_path": "275.9"},
        {"document_id": other_document["id"]},
        {"tenant_id": twin["tenant"]},
    ):
        await _insert(conn, "chunks", a_first | {"id": uuid.uuid4()} | scope)
    overlapping = a_first | {"id": uuid.uuid4(), "chunk_hash": "c" * 64}
    await _rejects(conn, exclusion, "chunks_no_overlap", "chunks", overlapping)

    # An identical current row is rejected. The exclusion covers it too, so either may report it;
    # test_keys_checks_and_defaults pins the identity index itself.
    with pytest.raises((asyncpg.UniqueViolationError, exclusion)) as duplicate:
        await _insert(conn, "chunks", a_first | {"id": uuid.uuid4()})
    assert duplicate.value.constraint_name in {"chunks_identity", "chunks_no_overlap"}

    # A parent and its only child may hold the same text at the same position.
    parent = {"id": uuid.uuid4(), "kind": "parent", "parent_id": None}
    await _insert(conn, "chunks", a_first | parent)

    # Closed rows are history: the same hash and valid_from come back, closed or current.
    for _ in range(2):
        await _insert(conn, "chunks", a_first | {"id": uuid.uuid4(), "system_range": CLOSED})
    await conn.execute("UPDATE chunks SET system_range = $1 WHERE section_path = '275.1'", CLOSED)
    await _insert(conn, "chunks", a_first | {"id": uuid.uuid4()})

    # A new embedding generation is another identity.
    await _insert(
        conn,
        "embedding_generations",
        {"gen": 3, "model_id": "next", "dim": 1024, "status": "building"},
    )
    await _insert(conn, "chunks", a_first | {"id": uuid.uuid4(), "embed_gen": 3})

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
    assert _scalars_sync(
        database, "SELECT extname FROM pg_extension WHERE extname = 'btree_gist'"
    ) == ["btree_gist"]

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
