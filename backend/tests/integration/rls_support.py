"""Shared by the RLS tests: a seeded world, real role logins and the two kinds of refusal."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import asyncpg

from src.db.rls import EVAL_TENANT_ID, PUBLIC_TENANT_ID
from tests.conftest import TEST_ENV
from tests.integration.test_v3_schema import CURRENT, _insert, _row, _seed_tenant
from tests.test_migrations import _admin_url

APP_ROLES = ("fa_app", "fa_worker", "fa_eval")


def password(role: str) -> str:
    return TEST_ENV[f"{role.upper()}_PASSWORD"]


async def login(database: str, role: str) -> asyncpg.Connection:
    """A real connection as `role` (never SET ROLE)."""
    url = _admin_url()
    return await asyncpg.connect(
        host=url.host, port=url.port, user=role, password=password(role), database=database
    )


@asynccontextmanager
async def session(database: str, role: str) -> AsyncIterator[asyncpg.Connection]:
    conn = await login(database, role)
    try:
        yield conn
    finally:
        await conn.close()


@asynccontextmanager
async def principal(
    conn: asyncpg.Connection,
    tenant: uuid.UUID,
    user: uuid.UUID | None = None,
    role: str = "advisor",
    tier: int = 2,
    jurisdictions: str = "US,UK",
    omit: str = "",
) -> AsyncIterator[asyncpg.Connection]:
    """One transaction with the transaction-local settings the principal middleware sets."""
    settings = {
        "app.tenant_id": str(tenant),
        "app.user_id": str(user or uuid.uuid4()),
        "app.role": role,
        "app.tier": str(tier),
        "app.jurisdictions": jurisdictions,
    }
    settings.pop(omit, None)
    async with conn.transaction():
        for name, value in settings.items():
            await conn.execute("SELECT set_config($1, $2, true)", name, value)
        yield conn


async def _refused(conn: asyncpg.Connection, message: str, sql: str, *args: Any) -> None:
    # A savepoint, so the transaction (and its settings) stays usable afterwards.
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.InsufficientPrivilegeError as exc:
        assert message in str(exc), f"{sql}: {exc}"
        return
    raise AssertionError(f"not refused: {sql}")


async def denied(conn: asyncpg.Connection, sql: str, *args: Any) -> None:
    """Refused by a missing grant."""
    await _refused(conn, "permission denied", sql, *args)


async def violates_rls(conn: asyncpg.Connection, sql: str, *args: Any) -> None:
    """Refused by a policy (same SQLSTATE as a missing grant, so the message decides)."""
    await _refused(conn, "row-level security", sql, *args)


def insert_sql(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    columns = ", ".join(row)
    values = ", ".join(f"${n}" for n in range(1, len(row) + 1))
    return (f"INSERT INTO {table} ({columns}) VALUES ({values})", *row.values())


def row_for(table: str, ids: dict[str, uuid.UUID]) -> dict[str, Any]:
    """`_row` plus the tables it does not cover."""
    tenant = ids["tenant"]
    others: dict[str, dict[str, Any]] = {
        "tenant_budget": {"tenant_id": tenant, "month": date(2026, 1, 1)},
        "budget_reservation": {
            "turn_id": uuid.uuid4(),
            "tenant_id": tenant,
            "month": date(2026, 1, 1),
            "amount_usd": Decimal("0.015"),
        },
        "tenants": {"id": uuid.uuid4(), "slug": uuid.uuid4().hex, "kind": "firm"},
        "ingest_jobs": {
            "tenant_id": tenant,
            "id": uuid.uuid4(),
            "source_id": "s2",
            "connector": "c",
            "state": "queued",
        },
        "outbox": {
            "tenant_id": tenant,
            "id": uuid.uuid4(),
            "aggregate_id": uuid.uuid4(),
            "aggregate_seq": 1,
            "event_type": "IngestPublished",
            "schema_version": 1,
            "payload": "{}",
        },
        "erasure_ledger": {
            "tenant_id": tenant,
            "doc_key_hash": uuid.uuid4().hex,
            "sha256": "b" * 64,
            "request_id": uuid.uuid4(),
        },
        "erasure_proof": {
            "tenant_id": tenant,
            "request_id": uuid.uuid4(),
            "stores_checked": [],
            "rows_removed": "{}",
            "s3_probe_result": "{}",
        },
    }
    row = others[table] if table in others else _row(table, ids)
    if table == "document_versions":
        row.update(doc_id=ids["document"], version_id=uuid.uuid4(), version_key=uuid.uuid4().hex)
        row.update(valid_range=_row("chunks", ids)["valid_range"], system_range=CURRENT)
    return row


TENANT_TABLES = (
    "users",
    "documents",
    "document_versions",
    "chunks",
    "conversations",
    "messages",
    "turn_events",
    "ingest_jobs",
    "outbox",
    "quarantine_items",
    "erasure_ledger",
    "erasure_proof",
    "eval_scores",
    "feedback",
    "tenant_budget",
    "budget_reservation",
)
_EXTRA_ROWS = (
    "turn_events",
    "ingest_jobs",
    "outbox",
    "quarantine_items",
    "erasure_ledger",
    "erasure_proof",
    "eval_scores",
    "feedback",
    "tenant_budget",
    "budget_reservation",
)


@dataclass
class World:
    """Tenants A, B, public and eval. All four use the same row ids, so only the tenant differs."""

    database: str
    a: dict[str, uuid.UUID]
    b: dict[str, uuid.UUID]
    public: dict[str, uuid.UUID]
    eval: dict[str, uuid.UUID]


async def seed_world(admin: asyncpg.Connection, database: str) -> World:
    a = await _seed_tenant(admin, "a")
    b = await _seed_tenant(admin, "b", a)
    public = await _seed_tenant(admin, "public", a, PUBLIC_TENANT_ID, "public")
    evaluation = await _seed_tenant(admin, "eval", a, EVAL_TENANT_ID, "eval")
    for ids in (a, b, public, evaluation):
        for table in _EXTRA_ROWS:
            await _insert(admin, table, row_for(table, ids))
    return World(database, a, b, public, evaluation)
