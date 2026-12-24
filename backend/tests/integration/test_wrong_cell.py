"""421 WRONG_CELL before any content query, against a real Postgres (E1-T11)."""

from __future__ import annotations

import re

import asyncpg
import pytest

from tests.integration.rls_support import World
from tests.integration.test_principal import SEEN_SQL, SUB, _same_sub, running_api

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]


async def test_421_with_empty_query_log(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _same_sub(conn, world)
    tenant = world.a["tenant"]
    await conn.execute("UPDATE tenants SET home_cell = 'use1-b' WHERE id = $1", tenant)
    rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    tables = {row["tablename"] for row in rows}
    async with running_api(world.database, monkeypatch) as api:
        response = await api.get(tenant)
        assert response.status_code == 421, response.text
        assert response.json()["error"]["code"] == "WRONG_CELL"
        assert "use1" not in response.text and str(tenant) not in response.text
        assert api.calls == []
        sent = [sql for sql, _ in api.statements]
        # The lookup's settings, then the lookup: the only statement that names a table.
        assert len(sent) == 2 and sent[0].startswith("SELECT set_config(")
        [lookup] = [sql for sql in sent if tables & set(re.findall(r"\w+", sql))]
        assert "FROM users u JOIN tenants t" in lookup


async def test_home_cell_passes(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _same_sub(conn, world)
    async with running_api(world.database, monkeypatch) as api:
        response = await api.get(world.a["tenant"])
        assert response.status_code == 200, response.text
        assert api.calls == [SUB]
        # The same log does record what a request sends once it is let in.
        assert any("pg_backend_pid" in sql for sql, _ in api.statements), SEEN_SQL
