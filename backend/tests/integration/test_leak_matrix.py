"""Leak matrix of arch 05-1 5.11: each role logs in for real against seeded tenants.

Where a missing grant would stop a write before the policy does, the test first expects the
grant refusal, then grants the privilege in its throwaway database and expects the policy to hold.
"""

from __future__ import annotations

import uuid

import asyncpg
import pytest

from tests.integration.rls_support import (
    APP_ROLES,
    TENANT_TABLES,
    World,
    denied,
    insert_sql,
    principal,
    row_for,
    session,
    violates_rls,
)
from tests.integration.test_v3_schema import _insert

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

SUBJECT_TABLES = ("conversations", "messages", "turn_events", "feedback")


def _principal_ids(world: World, role: str) -> dict[str, uuid.UUID]:
    """The tenant a role normally works for."""
    return world.eval if role == "fa_eval" else world.a


async def _readable(conn: asyncpg.Connection, role: str) -> list[str]:
    return [
        table
        for table in TENANT_TABLES
        if await conn.fetchval("SELECT has_any_column_privilege($1, $2, 'SELECT')", role, table)
    ]


async def _count(conn: asyncpg.Connection, table: str, tenant: uuid.UUID) -> int:
    return int(await conn.fetchval(f"SELECT count(*) FROM {table} WHERE tenant_id = $1", tenant))


async def _grant_writes(admin: asyncpg.Connection, role: str) -> None:
    await admin.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}"
    )


# A tenant writes its own budget rows; fa_eval only as the eval tenant (0010).
BUDGET_TABLES = ("tenant_budget", "budget_reservation")


@pytest.mark.parametrize("role", APP_ROLES)
async def test_cross_tenant_read(
    conn: asyncpg.Connection,
    world: World,
    role: str,
) -> None:
    own = _principal_ids(world, role)
    tables = await _readable(conn, role)
    assert "chunks" in tables
    async with session(world.database, role) as db, principal(db, own["tenant"], own["user"]):
        for table in tables:
            assert await _count(conn, table, world.b["tenant"]) > 0, table
            assert await _count(db, table, world.b["tenant"]) == 0, table
            assert await _count(db, table, own["tenant"]) > 0, table
        ids = [row["id"] for row in await db.fetch("SELECT id FROM tenants")]
        assert sorted(ids) == sorted([own["tenant"], world.public["tenant"]])


async def test_eval_is_pinned_whatever_the_tenant_setting(
    conn: asyncpg.Connection,
    world: World,
) -> None:
    async with (
        session(world.database, "fa_eval") as db,
        principal(db, world.a["tenant"], world.a["user"], role="admin"),
    ):
        for table in await _readable(conn, "fa_eval"):
            assert await _count(db, table, world.a["tenant"]) == 0, table
        ids = [row["id"] for row in await db.fetch("SELECT id FROM tenants")]
        assert ids == [world.public["tenant"]]


@pytest.mark.parametrize("role", ["fa_app", "fa_eval"])
async def test_cross_user_read(
    conn: asyncpg.Connection,
    world: World,
    role: str,
) -> None:
    own = _principal_ids(world, role)
    other = row_for("users", own)
    await _insert(conn, "users", other)
    async with session(world.database, role) as db:
        async with principal(db, own["tenant"], other["id"]):
            for table in SUBJECT_TABLES:
                assert await _count(db, table, own["tenant"]) == 0, table
            assert [r["id"] for r in await db.fetch("SELECT id FROM users")] == [other["id"]]
        async with principal(db, own["tenant"], other["id"], role="admin"):
            assert await _count(db, "users", own["tenant"]) == 2
            assert await _count(db, "users", world.b["tenant"]) == 0
            assert await _count(db, "messages", own["tenant"]) == 0


async def test_cross_user_write(conn: asyncpg.Connection, world: World) -> None:
    """One advisor cannot write as, to or about another advisor of the same tenant."""
    a = world.a
    other = row_for("users", a)
    await _insert(conn, "users", other)
    theirs = {**a, "user": other["id"]}
    mine = {**a, "user": other["id"], "conversation": uuid.uuid4()}
    async with session(world.database, "fa_app") as db:
        async with principal(db, a["tenant"], a["user"]):
            for table in ("conversations", "turn_events", "feedback"):
                await violates_rls(db, *insert_sql(table, row_for(table, theirs)))
            await violates_rls(db, "UPDATE conversations SET user_id = $1", other["id"])
        async with principal(db, a["tenant"], other["id"]):
            await db.execute(
                *insert_sql(
                    "conversations", {**row_for("conversations", mine), "id": mine["conversation"]}
                )
            )
            # a's conversation and message are invisible to this user.
            await violates_rls(db, *insert_sql("messages", row_for("messages", theirs)))
            await violates_rls(db, *insert_sql("feedback", row_for("feedback", theirs)))


async def test_each_role_can_do_its_own_work(world: World) -> None:
    """The policies refuse others without locking the owner of the work out."""
    a, public = world.a, world.public
    ledger = (
        "INSERT INTO llm_ledger (id, provider, model, tokens_in, tokens_out, cost_usd, month) "
        "VALUES ($1, 'p', 'm', 1, 1, 0.5, '2026-12-01')"
    )
    async with session(world.database, "fa_app") as db, principal(db, a["tenant"], a["user"]):
        rows = {table: row_for(table, a) for table in (*SUBJECT_TABLES, "outbox")}
        # One feedback row per user and message (0009): the new row points at the new message.
        rows["feedback"]["message_id"] = rows["messages"]["id"]
        for table, row in rows.items():
            await db.execute(*insert_sql(table, row))
        await db.execute(ledger, uuid.uuid4())
        assert await db.fetchval("SELECT sum(cost_usd) FROM llm_ledger") > 0
        await db.execute(
            "INSERT INTO langfuse_usage (month, units) VALUES ('2026-12-01', 1) "
            "ON CONFLICT (month) DO UPDATE SET units = langfuse_usage.units + 1"
        )
    async with session(world.database, "fa_worker") as db:
        for ids in (a, public):
            async with principal(db, ids["tenant"]):
                for table in ("documents", "document_versions", "chunks", "eval_scores"):
                    row = row_for(table, ids)
                    if table == "document_versions":
                        document = row_for("documents", ids)
                        await db.execute(*insert_sql("documents", document))
                        row = row_for(table, {**ids, "document": document["id"]})
                    await db.execute(*insert_sql(table, row))
                for table in ("erasure_ledger", "erasure_proof"):
                    await db.execute(*insert_sql(table, row_for(table, ids)))
                assert await db.execute("UPDATE tenants SET corpus_epoch = 5") == "UPDATE 1"
        async with principal(db, a["tenant"]):
            status = await db.execute("UPDATE embedding_generations SET status = 'active'")
            assert status == "UPDATE 2"


@pytest.mark.parametrize("role", APP_ROLES)
async def test_cross_tenant_insert(
    conn: asyncpg.Connection,
    world: World,
    role: str,
) -> None:
    own = _principal_ids(world, role)
    tables = ("tenants", *TENANT_TABLES)
    async with session(world.database, role) as db:
        async with principal(db, own["tenant"], own["user"], role="admin"):
            for table in tables:
                statement = insert_sql(table, row_for(table, world.b))
                if await conn.fetchval("SELECT has_table_privilege($1, $2, 'INSERT')", role, table):
                    await violates_rls(db, *statement)
                else:
                    await denied(db, *statement)
        await _grant_writes(conn, role)
        async with principal(db, own["tenant"], own["user"], role="admin"):
            for table in tables:
                await violates_rls(db, *insert_sql(table, row_for(table, world.b)))


@pytest.mark.parametrize("role", APP_ROLES)
async def test_update_into_public(
    conn: asyncpg.Connection,
    world: World,
    role: str,
) -> None:
    own = _principal_ids(world, role)
    public = world.public["tenant"]
    move = "UPDATE {} SET tenant_id = $1 WHERE tenant_id = $2"
    async with session(world.database, role) as db:
        async with principal(db, own["tenant"], own["user"], role="admin"):
            for table in TENANT_TABLES:
                if not await conn.fetchval(
                    "SELECT has_table_privilege($1, $2, 'UPDATE')", role, table
                ):
                    await denied(db, move.format(table), public, own["tenant"])
        await _grant_writes(conn, role)
        # The tables where this role has an update policy refuse the new row; elsewhere no row
        # can be updated at all.
        writable = {
            "fa_app": {*SUBJECT_TABLES, "outbox", "users", *BUDGET_TABLES},
            "fa_worker": set(TENANT_TABLES) - {"users", "messages", *SUBJECT_TABLES},
            "fa_eval": set(BUDGET_TABLES),
        }[role]
        async with principal(db, own["tenant"], own["user"], role="admin"):
            for table in TENANT_TABLES:
                if table in writable:
                    await violates_rls(db, move.format(table), public, own["tenant"])
                else:
                    status = await db.execute(move.format(table), public, own["tenant"])
                    assert status == "UPDATE 0", table
                assert await db.execute(move.format(table), public, public) == "UPDATE 0", table


async def test_app_cannot_write_public_even_as_public_principal(world: World) -> None:
    public = world.public
    async with (
        session(world.database, "fa_app") as db,
        principal(db, public["tenant"], public["user"], role="admin"),
    ):
        for table in (*SUBJECT_TABLES, "outbox"):
            await violates_rls(db, *insert_sql(table, row_for(table, public)))
            await violates_rls(
                db,
                f"UPDATE {table} SET tenant_id = tenant_id WHERE tenant_id = $1",
                public["tenant"],
            )


async def test_admin_cannot_update_public_users(world: World, conn: asyncpg.Connection) -> None:
    # fa_app has no UPDATE grant on users; grant it in this database to reach the policy itself.
    await conn.execute("GRANT UPDATE ON users TO fa_app")
    for ids, status in ((world.a, "UPDATE 1"), (world.public, "UPDATE 0")):
        async with (
            session(world.database, "fa_app") as db,
            principal(db, ids["tenant"], ids["user"], role="admin"),
        ):
            assert (
                await db.execute("UPDATE users SET tier = 3 WHERE id = $1", ids["user"]) == status
            )


@pytest.mark.parametrize("role", APP_ROLES)
async def test_delete_in_public(
    conn: asyncpg.Connection,
    world: World,
    role: str,
) -> None:
    own = _principal_ids(world, role)
    public = world.public["tenant"]
    delete = "DELETE FROM {} WHERE tenant_id = $1"
    async with session(world.database, role) as db:
        async with principal(db, own["tenant"], own["user"], role="admin"):
            for table in TENANT_TABLES:
                if not await conn.fetchval(
                    "SELECT has_table_privilege($1, $2, 'DELETE')", role, table
                ):
                    await denied(db, delete.format(table), public)
        await _grant_writes(conn, role)
        async with principal(db, own["tenant"], own["user"], role="admin"):
            for table in TENANT_TABLES:
                for tenant in (public, world.b["tenant"]):
                    assert await db.execute(delete.format(table), tenant) == "DELETE 0", table
                    assert await _count(conn, table, tenant) > 0, table


async def test_fk_existence_probe_app(conn: asyncpg.Connection, world: World) -> None:
    """A reference to B's row fails exactly like a reference to nothing."""
    a = world.a
    only_b = {name: uuid.uuid4() for name in ("user", "conversation", "message")}
    b = {**world.b, **only_b}
    for table, key in (
        ("users", "user"),
        ("conversations", "conversation"),
        ("messages", "message"),
    ):
        await _insert(conn, table, {**row_for(table, b), "id": only_b[key]})

    async with session(world.database, "fa_app") as db:
        for user in (only_b["user"], uuid.uuid4()):
            async with principal(db, a["tenant"], user):
                for table in ("conversations", "turn_events"):
                    with pytest.raises(asyncpg.ForeignKeyViolationError):
                        async with db.transaction():
                            await db.execute(
                                *insert_sql(table, row_for(table, {**a, "user": user}))
                            )
        async with principal(db, a["tenant"], a["user"]):
            for conversation in (only_b["conversation"], uuid.uuid4()):
                ids = {**a, "conversation": conversation}
                await violates_rls(db, *insert_sql("messages", row_for("messages", ids)))
            for message in (only_b["message"], uuid.uuid4()):
                ids = {**a, "message": message}
                await violates_rls(db, *insert_sql("feedback", row_for("feedback", ids)))


async def test_fk_existence_probe_worker(
    conn: asyncpg.Connection,
    world: World,
) -> None:
    a = world.a
    only_b = {name: uuid.uuid4() for name in ("document", "message")}
    b = {**world.b, **only_b}
    await _insert(conn, "documents", {**row_for("documents", b), "id": only_b["document"]})
    await _insert(conn, "messages", {**row_for("messages", b), "id": only_b["message"]})
    async with session(world.database, "fa_worker") as db, principal(db, a["tenant"]):
        for table, name in (
            ("chunks", "document"),
            ("document_versions", "document"),
            ("eval_scores", "message"),
        ):
            errors = []
            for target in (only_b[name], uuid.uuid4()):
                with pytest.raises(asyncpg.ForeignKeyViolationError) as raised:
                    async with db.transaction():
                        row = row_for(table, {**a, name: target})
                        await db.execute(*insert_sql(table, row))
                errors.append(raised.value.constraint_name)
            assert errors[0] == errors[1], table


@pytest.mark.parametrize("role", ["fa_app", "fa_eval"])
async def test_tier_and_jurisdiction(conn: asyncpg.Connection, world: World, role: str) -> None:
    own = _principal_ids(world, role)
    for ids in (own, world.public):
        for tier, jurisdiction in ((2, "US"), (1, "EU")):
            document = {**row_for("documents", ids), "tier_required": tier}
            document["jurisdiction"] = jurisdiction
            await _insert(conn, "documents", document)
            owned = {**ids, "document": document["id"]}
            await _insert(conn, "document_versions", row_for("document_versions", owned))
            chunk = {**row_for("chunks", ids), "tier_required": tier, "jurisdiction": jurisdiction}
            await _insert(conn, "chunks", {**chunk, "parent_id": None, "kind": "parent"})

    hidden = "tier_required = 2 OR jurisdiction = 'EU'"
    async with session(world.database, role) as db:
        for tenant in (own["tenant"], world.public["tenant"]):
            async with principal(db, own["tenant"], tier=1, jurisdictions="US"):
                for table in ("chunks", "documents"):
                    query = f"SELECT count(*) FROM {table} WHERE tenant_id = $1"
                    assert await db.fetchval(f"{query} AND ({hidden})", tenant) == 0, table
                    assert await db.fetchval(query, tenant) == 1, table
                assert await _count(db, "document_versions", tenant) == 1
            async with principal(db, own["tenant"], tier=2, jurisdictions="US,EU"):
                assert await _count(db, "chunks", tenant) == 3


async def test_advisor_self_escalation(
    conn: asyncpg.Connection,
    world: World,
) -> None:
    a = world.a
    raise_tier = "UPDATE users SET tier = 3, role = 'admin' WHERE id = $1"
    async with session(world.database, "fa_app") as db:
        async with principal(db, a["tenant"], a["user"]):
            await denied(db, raise_tier, a["user"])
        await _grant_writes(conn, "fa_app")
        async with principal(db, a["tenant"], a["user"]):
            assert await db.execute(raise_tier, a["user"]) == "UPDATE 0"
        async with principal(db, a["tenant"], a["user"], role="admin"):
            # Same user id in all four tenants: only A's row may change.
            assert await db.execute(raise_tier, a["user"]) == "UPDATE 1"
            await violates_rls(db, "UPDATE users SET tenant_id = $1", world.b["tenant"])


@pytest.mark.parametrize("role", ["fa_worker", "fa_eval"])
async def test_advisor_self_escalation_other_roles(
    conn: asyncpg.Connection,
    world: World,
    role: str,
) -> None:
    own = _principal_ids(world, role)
    async with session(world.database, role) as db:
        async with principal(db, own["tenant"], own["user"], role="admin"):
            await denied(db, "UPDATE users SET tier = 3")
        await _grant_writes(conn, role)
        async with principal(db, own["tenant"], own["user"], role="admin"):
            assert await db.execute("UPDATE users SET tier = 3") == "UPDATE 0"


@pytest.mark.parametrize("role", APP_ROLES)
async def test_pooled_connection_reuse(
    conn: asyncpg.Connection,
    world: World,
    role: str,
) -> None:
    own = _principal_ids(world, role)
    tables = await _readable(conn, role)
    async with session(world.database, role) as db:
        async with principal(db, own["tenant"], own["user"]):
            for table in tables:
                assert await _count(db, table, own["tenant"]) > 0, table
        # The settings now read as '' rather than unset: every policy must still refuse.
        assert await db.fetchval("SELECT current_setting('app.tenant_id')") == ""
        for table in ("tenants", *tables):
            with pytest.raises(asyncpg.InvalidTextRepresentationError):
                await db.fetch(f"SELECT count(*) FROM {table}")
        # The worker's policy reads the tenant only.
        for omitted in ("app.tenant_id",) if role == "fa_worker" else ("app.tenant_id", "app.tier"):
            if "chunks" in tables:
                with pytest.raises(asyncpg.InvalidTextRepresentationError):
                    async with principal(db, own["tenant"], omit=omitted):
                        await db.fetch("SELECT 1 FROM chunks")
        if role == "fa_app":
            async with principal(db, own["tenant"], own["user"], omit="app.jurisdictions"):
                assert await db.fetch("SELECT 1 FROM chunks") == []
                assert await db.fetch("SELECT 1 FROM documents") == []
        if role != "fa_eval":
            async with principal(db, world.b["tenant"], world.b["user"]):
                for table in tables:
                    assert await _count(db, table, own["tenant"]) == 0, table
