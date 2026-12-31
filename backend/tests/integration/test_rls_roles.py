"""Roles, grants, FORCE RLS and the role assertion (arch 05 5.4, 05-1 5.11)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import asyncpg
import pytest
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine

from src.db.rls import EXPECTED_POLICIES, ROLES, UnsafeRoleError, assert_role_safe
from src.main import create_app, lifespan
from tests.integration.rls_support import (
    APP_ROLES,
    World,
    denied,
    password,
    principal,
    session,
)
from tests.test_migrations import (
    BACKEND_DIR,
    CLI_TIMEOUT_S,
    HEAD,
    _admin_url,
    _alembic,
    _logged_failure,
    _migrate,
    _pg_env,
    _scalars_sync,
    _settings_env,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

SECDEF_SQL = """SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', 'information_schema')"""
ALLOWED_SECURITY_DEFINER = {"erase_subject"}

# Table and column privileges of everyone but the owner, straight from the catalog ACLs.
ACL_SQL = """
SELECT coalesce(r.rolname, 'PUBLIC') || ' ' || x.privilege_type || ' ' || x.object
FROM (
    SELECT (aclexplode(c.relacl)).*, c.relname::text AS object, c.relowner AS owner
    FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v')
    UNION ALL
    SELECT (aclexplode(a.attacl)).*, c.relname || '.' || a.attname, c.relowner
    FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
    WHERE c.relnamespace = 'public'::regnamespace
) x LEFT JOIN pg_roles r ON r.oid = x.grantee
WHERE x.grantee <> x.owner AND coalesce(r.rolname, 'PUBLIC') NOT LIKE 'finadvisor\\_%'"""


def _expected_grants() -> set[str]:
    read = "chunks documents document_versions tenants users embedding_generations"
    subject = "conversations messages turn_events feedback outbox langfuse_usage"
    grants = [
        ("fa_app", "SELECT", f"{read} {subject} llm_ledger"),
        ("fa_app", "INSERT", f"{subject} llm_ledger"),
        ("fa_app", "UPDATE", subject),
        ("fa_eval", "SELECT", f"{read} {subject} llm_ledger"),
        ("fa_worker", "SELECT", "chunks documents document_versions messages"),
        ("fa_worker", "SELECT", "ingest_jobs quarantine_items outbox"),
        ("fa_worker", "INSERT", "chunks documents document_versions"),
        ("fa_worker", "INSERT", "erasure_ledger erasure_proof eval_scores"),
        ("fa_worker", "UPDATE", "chunks documents document_versions"),
        ("fa_worker", "UPDATE", "ingest_jobs quarantine_items outbox"),
        ("fa_worker", "DELETE", "chunks documents document_versions"),
        # Budgets and the ledger (0010, E2-T13).
        ("fa_app", "SELECT", "tenant_budget budget_reservation"),
        ("fa_app", "INSERT", "tenant_budget budget_reservation"),
        ("fa_app", "UPDATE", "tenant_budget budget_reservation"),
        ("fa_app", "DELETE", "budget_reservation"),
        ("fa_worker", "SELECT", "tenant_budget budget_reservation llm_ledger"),
        ("fa_worker", "INSERT", "tenant_budget budget_reservation llm_ledger"),
        ("fa_worker", "UPDATE", "tenant_budget budget_reservation"),
        ("fa_worker", "DELETE", "budget_reservation"),
        ("fa_worker", "SELECT", "tenants.monthly_budget_usd"),
        ("fa_eval", "SELECT", "tenant_budget budget_reservation"),
        ("fa_eval", "INSERT", "tenant_budget budget_reservation llm_ledger"),
        ("fa_eval", "UPDATE", "tenant_budget budget_reservation"),
        ("fa_eval", "DELETE", "budget_reservation"),
        (
            "fa_worker",
            "SELECT",
            "tenants.id tenants.corpus_epoch tenants.active_embed_gen "
            "embedding_generations.gen embedding_generations.model_id embedding_generations.dim "
            "embedding_generations.status",
        ),
        (
            "fa_worker",
            "UPDATE",
            "tenants.corpus_epoch tenants.active_embed_gen embedding_generations.status",
        ),
    ]
    return {
        f"{role} {privilege} {name}" for role, privilege, names in grants for name in names.split()
    }


async def _check(url: URL) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            await assert_role_safe(connection)
    finally:
        await engine.dispose()


def _role_url(database: str, role: str) -> URL:
    return _admin_url().set(username=role, password=password(role), database=database)


async def test_roles_and_force_rls(database: str) -> None:
    for role in ROLES:
        async with session(database, role) as db:
            row = await db.fetchrow(
                "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolreplication "
                "FROM pg_roles WHERE rolname = current_user"
            )
            assert list(row.values()) == [False] * 5, role
            unforced = await db.fetch(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
                "AND relkind IN ('r', 'p') AND NOT (relrowsecurity AND relforcerowsecurity)"
            )
            assert unforced == [], role


async def test_unset_setting_fails_closed(world: World) -> None:
    # Policies are not evaluated on an empty table, hence the seeded rows.
    async with session(world.database, "fa_app") as db:
        with pytest.raises(asyncpg.UndefinedObjectError):
            await db.fetch("SELECT 1 FROM chunks")
    for omitted in ("app.tenant_id", "app.tier", "app.jurisdictions"):
        async with session(world.database, "fa_app") as db:
            with pytest.raises(asyncpg.UndefinedObjectError):
                async with principal(db, world.a["tenant"], omit=omitted):
                    await db.fetch("SELECT 1 FROM chunks")


async def test_grants_are_exact(conn: asyncpg.Connection) -> None:
    assert {row[0] for row in await conn.fetch(ACL_SQL)} == _expected_grants()
    for role in APP_ROLES:
        assert not await conn.fetchval(
            "SELECT has_schema_privilege($1, 'public', 'CREATE')", role
        ), role


async def test_policies_are_exactly_the_expected_ones(conn: asyncpg.Connection) -> None:
    rows = await conn.fetch(
        "SELECT tablename || '.' || policyname FROM pg_policies WHERE schemaname = 'public'"
    )
    assert {row[0] for row in rows} == EXPECTED_POLICIES | {"v2_chunks.chunk_visibility"}


async def test_startup_refuses_unsafe_role(
    database: str,
    conn: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for role in APP_ROLES:
        await _check(_role_url(database, role))
    with pytest.raises(UnsafeRoleError, match="owns tables"):
        await _check(_role_url(database, "fa_owner"))
    with pytest.raises(UnsafeRoleError, match="superuser"):
        await _check(_admin_url().set(database=database))

    for name, value in _settings_env(database).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DB_USER", "fa_owner")
    monkeypatch.setenv("DB_PASSWORD", password("fa_owner"))
    with pytest.raises(UnsafeRoleError):
        async with lifespan(create_app()):
            pass
    monkeypatch.setenv("DB_USER", "fa_app")
    monkeypatch.setenv("DB_PASSWORD", password("fa_app"))
    async with lifespan(create_app()):
        pass


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("ALTER ROLE {role} BYPASSRLS", "role has BYPASSRLS"),
        ("ALTER ROLE {role} REPLICATION", "role has REPLICATION"),
        ("ALTER ROLE {role} CREATEROLE", "role has CREATEROLE"),
        ("ALTER ROLE {role} CREATEDB", "role has CREATEDB"),
        ("GRANT fa_worker TO {role}", "role is a member of: fa_worker"),
        ("GRANT pg_execute_server_program TO {role}", "member of: pg_execute_server_program"),
    ],
)
async def test_assert_role_safe_refuses_attribute_or_membership(
    database: str,
    conn: asyncpg.Connection,
    change: str,
    problem: str,
) -> None:
    role = f"fa_test_unsafe_{uuid.uuid4().hex[:8]}"
    await conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'unsafe-test-only'")
    try:
        url = _role_url(database, "fa_app").set(username=role, password="unsafe-test-only")
        await _check(url)
        await conn.execute(change.format(role=role))
        with pytest.raises(UnsafeRoleError, match=problem):
            await _check(url)
    finally:
        await conn.execute(f"DROP ROLE {role}")


async def test_app_roles_cannot_create_temporary_tables(database: str) -> None:
    for role in APP_ROLES:
        async with session(database, role) as db:
            await denied(db, "CREATE TEMPORARY TABLE outbox (id int)")


@pytest.mark.parametrize(
    ("breakage", "problem"),
    [
        ("ALTER TABLE chunks NO FORCE ROW LEVEL SECURITY", "RLS not forced on: chunks"),
        ("DROP POLICY chunks_worker ON chunks", "missing policies: chunks.chunks_worker"),
        # Fakes an old pgvector in this throwaway database's catalog; none is installed.
        (
            "UPDATE pg_extension SET extversion = '0.7.4' WHERE extname = 'vector'",
            "pgvector 0.8 or later is required",
        ),
    ],
)
async def test_assert_role_safe_checks_the_schema(
    database: str,
    conn: asyncpg.Connection,
    breakage: str,
    problem: str,
) -> None:
    await conn.execute(breakage)
    with pytest.raises(UnsafeRoleError, match=problem):
        await _check(_role_url(database, "fa_app"))


async def test_no_unexpected_security_definer(conn: asyncpg.Connection) -> None:
    async def unexpected() -> set[str]:
        return {row[0] for row in await conn.fetch(SECDEF_SQL)} - ALLOWED_SECURITY_DEFINER

    assert await unexpected() == set()
    await conn.execute(
        "CREATE FUNCTION sneaky() RETURNS int LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'"
    )
    assert await unexpected() == {"sneaky"}


def test_owner_can_migrate_again(database: str) -> None:
    env = _settings_env(database)
    env.update(DB_USER="fa_owner", DB_PASSWORD=password("fa_owner"))
    for name in [f"{role.upper()}_PASSWORD" for role in ROLES]:
        del env[name]
    for args in (
        ["src.entrypoint", "jobs", "migrate"],
        ["alembic", "stamp", "0002"],
        ["alembic", "stamp", HEAD],
        # fa_owner owns the tables, so it can apply and remove a later revision itself.
        ["alembic", "downgrade", "0003"],
        ["alembic", "upgrade", "head"],
    ):
        result = subprocess.run(
            [sys.executable, "-m", *args],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_S,
        )
        assert result.returncode == 0, result.stdout + result.stderr


async def test_owner_owns_every_table(conn: asyncpg.Connection) -> None:
    owners = await conn.fetch("SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname='public'")
    assert [row[0] for row in owners] == ["fa_owner"]


def test_concurrent_migrations_repair_role_attributes(
    new_database: Callable[[], str],
) -> None:
    first = new_database()
    assert _migrate(first).returncode == 0
    subprocess.run(
        ["psql", "-v", "ON_ERROR_STOP=1", "-qc", "ALTER ROLE fa_eval CREATEDB NOLOGIN"],
        env=_psql_env(first),
        check=True,
        timeout=CLI_TIMEOUT_S,
    )
    databases = [new_database() for _ in range(4)]
    running = [
        subprocess.Popen(
            [sys.executable, "-m", "src.entrypoint", "jobs", "migrate"],
            cwd=BACKEND_DIR,
            env=_settings_env(name),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for name in databases
    ]
    for process in running:
        output, _ = process.communicate(timeout=CLI_TIMEOUT_S)
        assert process.returncode == 0, output
    attributes = subprocess.run(
        ["psql", "-tAc", "SELECT rolcreatedb, rolcanlogin FROM pg_roles WHERE rolname='fa_eval'"],
        env=_psql_env(first),
        check=True,
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_S,
    )
    assert attributes.stdout.strip() == "f|t"


def _psql_env(database: str) -> dict[str, str]:
    return {**os.environ, **_pg_env(database)}


Run = Callable[..., subprocess.CompletedProcess[str]]


@asynccontextmanager
async def _rds_like_admin(
    conn: asyncpg.Connection, target: str, *, owns_database: bool
) -> AsyncIterator[tuple[str, Run]]:
    """A CREATEROLE login to migrate `target` with; yields its name and a `python -m` runner.

    It holds the ADMIN OPTION a creator of the roles would have, so they must exist already, and
    a superuser installs the extensions (on RDS the admin may do that itself).
    """
    admin = f"fa_test_admin_{uuid.uuid4().hex[:8]}"
    env = _settings_env(target)
    env.update(DB_USER=admin, DB_PASSWORD="admin-test-only")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", *args],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_S,
        )

    await conn.execute(f"CREATE ROLE {admin} LOGIN CREATEROLE PASSWORD 'admin-test-only'")
    try:
        await conn.execute(
            f"GRANT {', '.join(ROLES)} TO {admin} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE"
        )
        url = _admin_url()
        superuser = await asyncpg.connect(
            host=url.host,
            port=url.port,
            user=url.username,
            password=url.password,
            database=target,
        )
        try:
            await superuser.execute("CREATE EXTENSION vector")
            if owns_database:
                await superuser.execute(f'ALTER DATABASE "{target}" OWNER TO {admin}')
            else:
                await superuser.execute("CREATE EXTENSION pgcrypto")
                await superuser.execute("CREATE EXTENSION btree_gist")
                # Enough for every other statement of 0003, so only the revoke can stop it.
                await superuser.execute(
                    f"GRANT USAGE, CREATE ON SCHEMA public TO {admin} WITH GRANT OPTION"
                )
        finally:
            await superuser.close()
        yield admin, run
    finally:
        await conn.execute(f'DROP DATABASE IF EXISTS "{target}" WITH (FORCE)')
        await conn.execute(f"DROP ROLE {admin}")


async def test_non_superuser_admin_migrates_up_and_down(
    database: str,
    conn: asyncpg.Connection,
    new_database: Callable[[], str],
) -> None:
    """Simulates the RDS admin with a CREATEROLE database owner; it is not real RDS.

    `database` makes the cluster-wide roles exist.
    """
    target = await asyncio.to_thread(new_database)
    async with _rds_like_admin(conn, target, owns_database=True) as (admin, run):
        # A bad attribute this admin cannot clear must stop the migration.
        await conn.execute("ALTER ROLE fa_eval BYPASSRLS")
        try:
            refused = run("src.entrypoint", "jobs", "migrate")
        finally:
            await conn.execute("ALTER ROLE fa_eval NOBYPASSRLS")
        assert refused.returncode != 0
        step = "_run(_role_statement(role, password))"
        assert _logged_failure(refused) == ("42501", "0003", step)
        assert "SCRAM" not in refused.stdout + refused.stderr

        for args, version in (
            (("src.entrypoint", "jobs", "migrate"), HEAD),
            (("alembic", "downgrade", "0002"), "0002"),
            (("alembic", "upgrade", "head"), HEAD),
        ):
            result = run(*args)
            assert result.returncode == 0, result.stdout + result.stderr
            found = await asyncio.to_thread(
                _scalars_sync, target, "SELECT version_num FROM alembic_version"
            )
            # The superuser reads past RLS; the admin's own write is what is checked.
            assert found == [version]

        member = "SELECT pg_has_role($1, $2, 'USAGE') OR pg_has_role($1, $2, 'SET')"
        assert [await conn.fetchval(member, admin, role) for role in ROLES] == [
            True,
            False,
            False,
            False,
        ]


async def test_admin_not_owning_the_database_is_refused(
    database: str,
    conn: asyncpg.Connection,
    new_database: Callable[[], str],
) -> None:
    target = await asyncio.to_thread(new_database)
    async with _rds_like_admin(conn, target, owns_database=False) as (_, run):
        result = run("alembic", "upgrade", "0002")
        assert result.returncode == 0, result.stdout + result.stderr
        refused = run("src.entrypoint", "jobs", "migrate")
        assert refused.returncode != 0
        # P0001 at this line is the RAISE that asks for the database owner or a superuser.
        assert _logged_failure(refused) == ("P0001", "0003", "_run(_TEMPORARY_GONE)")
        assert await asyncio.to_thread(
            _scalars_sync, target, "SELECT version_num FROM alembic_version"
        ) == ["0002"]


def test_downgrade_removes_grants_and_leaves_roles_usable(
    new_database: Callable[[], str],
) -> None:
    downgraded, other = new_database(), new_database()
    assert _migrate(downgraded).returncode == 0
    assert _migrate(other).returncode == 0
    _alembic(downgraded, "downgrade", "0002")
    assert _scalars_sync(downgraded, ACL_SQL) == []
    assert _scalars_sync(downgraded, "SELECT count(*) FROM pg_policies") == [1]
    temporary = "SELECT has_database_privilege('fa_app', current_database(), 'TEMPORARY')"
    assert _scalars_sync(downgraded, temporary) == [True]
    assert _scalars_sync(other, temporary) == [False]
    _alembic(downgraded, "upgrade", "head")

    async def use_other() -> None:
        async with session(other, "fa_app") as db, principal(db, uuid.uuid4()):
            assert await db.fetch("SELECT 1 FROM chunks") == []

    asyncio.run(use_other())
