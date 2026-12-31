"""Integration tests for the Alembic baseline and `jobs migrate` against a real Postgres.

Run against pgvector/pgvector:0.8.5-pg17 (the RDS major, and what CI pins):
`make test-integration`, or point DB_HOST, DB_PORT, DB_NAME, DB_USER and DB_PASSWORD at a running
server and run `pytest -m integration tests/test_migrations.py`.
Each test builds its own throwaway databases on that server and drops them afterwards.
Skipped when the database is unreachable or psql/pg_dump are missing; with REQUIRE_SERVICES=1
either one fails the test.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine

from src.config import Settings
from tests.conftest import TEST_DATABASE_URL, TEST_ENV, require_service

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCHEMA_SQL = BACKEND_DIR / "db" / "schema.sql"
CLI_TIMEOUT_S = 120
HEAD = "0009"

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available", "pg_tools")]


@pytest.fixture
def pg_tools() -> None:
    missing = [tool for tool in ("psql", "pg_dump") if shutil.which(tool) is None]
    detail = f"{', '.join(missing)} needed for the schema equality tests"
    require_service("psql and pg_dump", not missing, detail)


def _admin_url() -> URL:
    assert TEST_DATABASE_URL is not None
    return TEST_DATABASE_URL


def _run_async(coro: Any) -> Any:
    return asyncio.run(coro)


async def _execute(database: str, statement: str) -> None:
    engine = create_async_engine(_admin_url().set(database=database), isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(statement))
    finally:
        await engine.dispose()


async def _admin_execute(statement: str) -> None:
    await _execute(_admin_url().database or "", statement)


async def _scalars(database: str, statement: str) -> list[Any]:
    engine = create_async_engine(_admin_url().set(database=database))
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(statement))).scalars())
    finally:
        await engine.dispose()


def _scalars_sync(database: str, statement: str) -> list[Any]:
    result: list[Any] = _run_async(_scalars(database, statement))
    return result


@pytest.fixture
def new_database() -> Iterator[Callable[[], str]]:
    created: list[str] = []

    def create() -> str:
        name = f"fa_t9_{uuid.uuid4().hex[:12]}"
        _run_async(_admin_execute(f'CREATE DATABASE "{name}"'))
        created.append(name)
        return name

    yield create
    for name in created:
        _run_async(_admin_execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _pg_env(database: str) -> dict[str, str]:
    url = _admin_url()
    return {
        "PGHOST": url.host or "localhost",
        "PGPORT": str(url.port or 5432),
        "PGUSER": url.username or "",
        "PGPASSWORD": url.password or "",
        "PGDATABASE": database,
    }


def _settings_env(database: str) -> dict[str, str]:
    """Environment for a child process that runs the migrations against `database`."""
    url = _admin_url()
    env = {k: v for k, v in os.environ.items() if k not in _settings_aliases()}
    env.update(TEST_ENV)
    env.update(
        DB_HOST=url.host or "localhost",
        DB_PORT=str(url.port or 5432),
        DB_USER=url.username or "",
        DB_PASSWORD=url.password or "",
        DB_NAME=database,
    )
    return env


def _settings_aliases() -> set[str]:
    return {
        str(field.validation_alias)
        for field in Settings.model_fields.values()
        if isinstance(field.validation_alias, str)
    }


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=CLI_TIMEOUT_S
    )


def _migrate(database: str) -> subprocess.CompletedProcess[str]:
    return _run(
        [sys.executable, "-m", "src.entrypoint", "jobs", "migrate"], _settings_env(database)
    )


def _alembic(database: str, *args: str) -> None:
    result = _run([sys.executable, "-m", "alembic", *args], _settings_env(database))
    assert result.returncode == 0, result.stdout + result.stderr


def _dump(database: str) -> str:
    """Schema-only dump without the alembic bookkeeping table, per-run `\\restrict` tokens or
    btree_gist, which 0002 creates and its downgrade leaves in place."""
    result = subprocess.run(
        [
            "pg_dump",
            "--schema-only",
            "--no-owner",
            "--no-privileges",
            "--exclude-table=alembic_version",
            "--exclude-extension=btree_gist",
        ],
        env={**os.environ, **_pg_env(database)},
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_S,
        check=True,
    )
    dump = re.sub(r"^\\(un)?restrict .*\n", "", result.stdout, flags=re.MULTILINE)
    return _sort_policy_roles(dump)


def _sort_policy_roles(dump: str) -> str:
    """pg_dump prints the roles of a policy in no fixed order."""
    return re.sub(
        r'^(CREATE POLICY .*? TO )([\w"]+(?:, [\w"]+)+)',
        lambda m: m[1] + ", ".join(sorted(m[2].split(", "))),
        dump,
        flags=re.MULTILINE,
    )


def test_migrate_on_empty_database_reaches_head_and_is_idempotent(
    new_database: Callable[[], str],
) -> None:
    database = new_database()
    first = _migrate(database)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _scalars_sync(database, "SELECT version_num FROM alembic_version") == [HEAD]
    dump_after_first = _dump(database)

    second = _migrate(database)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _scalars_sync(database, "SELECT version_num FROM alembic_version") == [HEAD]
    assert _dump(database) == dump_after_first


def _logged_failure(result: subprocess.CompletedProcess[str]) -> tuple[str, str, str]:
    """(sqlstate, revision, source line) of the one `migrate_failed` log line, which carries no
    message text: these three name the step."""
    [line] = [line for line in result.stdout.splitlines() if "migrate_failed" in line]
    logged = json.loads(line)
    [path] = (BACKEND_DIR / "migrations/versions").glob(f"{logged['revision']}_*.py")
    source = path.read_text().splitlines()[logged["line"] - 1].strip()
    return logged["sqlstate"], logged["revision"], source


def test_migrate_failure_names_the_revision_and_sqlstate(
    new_database: Callable[[], str],
) -> None:
    database = new_database()
    # Revision 0002 creates this table; 0001 does not, so the unversioned guard lets it run.
    _run_async(_execute(database, "CREATE TABLE tenants (id int)"))

    failed = _migrate(database)
    output = failed.stdout + failed.stderr
    assert failed.returncode == 1, output
    step = "connection.exec_driver_sql(statement)"
    assert _logged_failure(failed) == ("42P07", "0002", step), output
    assert "CREATE TABLE" not in output


def test_migrated_schema_is_identical_to_schema_sql(new_database: Callable[[], str]) -> None:
    database_a = new_database()
    loaded = _run(
        ["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(SCHEMA_SQL)],
        {**os.environ, **_pg_env(database_a)},
    )
    assert loaded.returncode == 0, loaded.stderr
    database_b = new_database()
    _alembic(database_b, "upgrade", "0001")

    dump_a, dump_b = _dump(database_a), _dump(database_b)
    assert "CREATE TABLE public.chunks" in dump_a
    assert dump_a == dump_b


def _load_schema_sql(database: str) -> None:
    loaded = _run(
        ["psql", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(SCHEMA_SQL)],
        {**os.environ, **_pg_env(database)},
    )
    assert loaded.returncode == 0, loaded.stderr


def _tables(database: str) -> list[str]:
    tables: list[str] = _scalars_sync(
        database, "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
    )
    return tables


def test_migrate_refuses_a_schema_sql_database_and_never_stamps(
    new_database: Callable[[], str],
) -> None:
    database = new_database()
    _load_schema_sql(database)
    tables_before = _tables(database)

    refused = _migrate(database)
    output = refused.stdout + refused.stderr
    assert refused.returncode == 1, output
    assert "migrate_refused" in output
    assert "schema.sql" in output
    assert "python -m alembic stamp 0001" in output
    assert _tables(database) == tables_before
    assert "alembic_version" not in tables_before


def test_stamp_then_migrate_adopts_a_schema_sql_database(
    new_database: Callable[[], str],
) -> None:
    database = new_database()
    _load_schema_sql(database)
    dump_before = _dump(database)

    _alembic(database, "stamp", "0001")
    _alembic(database, "upgrade", "0001")
    assert _dump(database) == dump_before

    migrated = _migrate(database)
    assert migrated.returncode == 0, migrated.stdout + migrated.stderr
    assert _scalars_sync(database, "SELECT version_num FROM alembic_version") == [HEAD]
    _alembic(database, "downgrade", "0001")
    assert _dump(database) == dump_before


def test_downgrade_to_base_leaves_only_alembic_version(new_database: Callable[[], str]) -> None:
    database = new_database()
    migrated = _migrate(database)
    assert migrated.returncode == 0, migrated.stdout + migrated.stderr
    tables_sql = "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
    assert "chunks" in _scalars_sync(database, tables_sql)

    _alembic(database, "downgrade", "base")
    assert _scalars_sync(database, tables_sql) == ["alembic_version"]
    roles = _scalars_sync(
        database, "SELECT rolname FROM pg_roles WHERE rolname LIKE 'finadvisor_%'"
    )
    assert sorted(roles) == ["finadvisor_app", "finadvisor_service"]
    extensions = _scalars_sync(
        database, "SELECT extname FROM pg_extension WHERE extname IN ('vector', 'pgcrypto')"
    )
    assert sorted(extensions) == ["pgcrypto", "vector"]


# Owner and grants of answer_cache, which `_dump` leaves out.
_ANSWER_CACHE_ACCESS = """SELECT line FROM (
  SELECT 'owner ' || relowner::regrole::text AS line
    FROM pg_class WHERE oid = 'answer_cache'::regclass
  UNION ALL
  SELECT 'table ' || a.grantee::regrole::text || ' ' || a.privilege_type
    FROM pg_class c, aclexplode(c.relacl) a WHERE c.oid = 'answer_cache'::regclass
  UNION ALL
  SELECT 'column ' || t.attname || ' ' || a.grantee::regrole::text || ' ' || a.privilege_type
    FROM pg_attribute t, aclexplode(t.attacl) a WHERE t.attrelid = 'answer_cache'::regclass
) s ORDER BY line"""


def test_answer_cache_dropped_and_roundtrip(new_database: Callable[[], str]) -> None:
    database = new_database()
    gone = "SELECT to_regclass('public.answer_cache') IS NULL"
    _alembic(database, "upgrade", "0005")
    dump, access = _dump(database), _scalars_sync(database, _ANSWER_CACHE_ACCESS)
    assert "owner fa_owner" in access

    _alembic(database, "upgrade", "head")
    assert _scalars_sync(database, gone) == [True]
    _alembic(database, "downgrade", "0005")
    assert _dump(database) == dump
    assert _scalars_sync(database, _ANSWER_CACHE_ACCESS) == access

    _alembic(database, "downgrade", "base")
    _alembic(database, "upgrade", "head")
    assert _scalars_sync(database, gone) == [True]
    assert _scalars_sync(database, "SELECT version_num FROM alembic_version") == [HEAD]


def test_conversation_routes_roundtrip_with_rows(new_database: Callable[[], str]) -> None:
    """0009 goes up and down on a database with rows and keeps them."""
    database = new_database()
    _alembic(database, "upgrade", "0008")
    dump = _dump(database)
    tenant, user, conversation, message = (uuid.UUID(int=n) for n in range(1, 5))
    for statement in (
        f"INSERT INTO tenants (id, slug, kind) VALUES ('{tenant}', 't', 'firm')",
        "INSERT INTO users (tenant_id, id, idp_sub, role, tier, jurisdictions) "
        f"VALUES ('{tenant}', '{user}', 's', 'advisor', 2, '{{US}}')",
        "INSERT INTO conversations (tenant_id, id, user_id) "
        f"VALUES ('{tenant}', '{conversation}', '{user}')",
        "INSERT INTO messages (tenant_id, id, conversation_id, turn_id, role, content, status) "
        f"VALUES ('{tenant}', '{message}', '{conversation}', '{uuid.UUID(int=5)}', "
        "'assistant', 'a', 'complete')",
        "INSERT INTO feedback (tenant_id, id, message_id, user_id, score) "
        f"VALUES ('{tenant}', '{uuid.UUID(int=6)}', '{message}', '{user}', 1)",
    ):
        _run_async(_execute(database, statement))
    counted = [f"SELECT count(*) FROM {t}" for t in ("messages", "conversations", "feedback")]

    _alembic(database, "upgrade", "head")
    assert [_scalars_sync(database, q) for q in counted] == [[1]] * 3
    new = "SELECT created_at IS NOT NULL AND steps IS NULL FROM messages"
    assert _scalars_sync(database, new) == [True]
    assert _scalars_sync(database, "SELECT deleted_at IS NULL FROM conversations") == [True]

    _alembic(database, "downgrade", "0008")
    assert _dump(database) == dump
    assert [_scalars_sync(database, q) for q in counted] == [[1]] * 3
