"""The principal dependency and the user lookup policy against a real Postgres (E1-T4)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.auth.principal import Auth, Principal, build_auth, get_principal, get_principal_session
from src.config import Settings
from src.db.session import build_engine
from src.main import create_app
from tests.helpers import cognito
from tests.helpers.cognito import FakeJwks, claims, make_key, sign
from tests.integration.rls_support import World, password, session
from tests.test_migrations import _admin_url

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

KEY = make_key("kid-1")
SUB = "shared-sub"
NIL = str(uuid.UUID(int=0))
SEEN_SQL = (
    "SELECT current_setting('app.tenant_id'), current_setting('app.user_id'), "
    "current_setting('app.role'), current_setting('app.tier'), "
    "current_setting('app.jurisdictions'), coalesce(current_setting('app.idp_sub', true), ''), "
    "pg_backend_pid()"
)


@dataclass
class Api:
    client: httpx.AsyncClient
    db: async_sessionmaker[AsyncSession]
    auth: Auth
    statements: list[tuple[str, Any]]
    calls: list[str]

    async def get(self, tenant: uuid.UUID, sub: str = SUB, **extra: str) -> httpx.Response:
        bearer = sign(KEY, claims(tenant, sub, **{"custom:role": "admin"}))
        return await self.client.get(
            "/seen", headers={"Authorization": f"Bearer {bearer}", **extra}
        )


@asynccontextmanager
async def running_api(database: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Api]:
    url = _admin_url()
    env = {
        **cognito.ENV,
        "DB_HOST": str(url.host),
        "DB_PORT": str(url.port or 5432),
        "DB_NAME": database,
        "DB_USER": "fa_app",
        "DB_PASSWORD": password("fa_app"),
        "DB_POOL_SIZE": "1",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    auth = build_auth(settings)
    assert auth is not None
    auth.verifier.jwks.client.fetch_data = FakeJwks([KEY]).fetch  # type: ignore[method-assign]
    app: FastAPI = create_app()
    app.state.auth = auth
    app.state.db = build_engine(settings)
    engine = app.state.db.kw["bind"]
    statements: list[tuple[str, Any]] = []
    calls: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record(_conn: Any, _cursor: Any, statement: str, params: Any, *_: Any) -> None:
        statements.append((statement, params))

    @app.get("/seen")
    async def seen(
        principal: Principal = Depends(get_principal),
        db: AsyncSession = Depends(get_principal_session),
    ) -> dict[str, Any]:
        calls.append(principal.sub)
        first = list((await db.execute(text(SEEN_SQL))).one())
        await db.commit()
        # A second transaction of the same request is scoped again.
        again = list((await db.execute(text(SEEN_SQL))).one())
        return {"first": first, "again": again, "role": principal.role}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            yield Api(client, app.state.db, auth, statements, calls)
        finally:
            await engine.dispose()


async def _same_sub(conn: asyncpg.Connection, world: World) -> None:
    """The one seeded user of tenants A and B (same row id) gets the same idp_sub."""
    await conn.execute(
        "UPDATE users SET idp_sub = $1, role = 'advisor', tier = 2, jurisdictions = '{US,UK}' "
        "WHERE tenant_id = ANY($2)",
        SUB,
        [world.a["tenant"], world.b["tenant"]],
    )


async def test_unknown_user_401(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_api(world.database, monkeypatch) as api:
        response = await api.get(world.a["tenant"], "nobody")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "UNAUTHENTICATED"
        assert api.calls == []
        # Only the lookup set anything, with neutral values; no request scope was ever applied.
        [params] = [params for sql, params in api.statements if "set_config" in sql]
        assert NIL in params and "admin" not in params
        async with api.db() as db:
            left = await db.execute(text("SELECT current_setting('app.tenant_id', true)"))
            assert left.scalar_one() in (None, "")
        assert api.auth.cache.get(world.a["tenant"], "nobody") is None
        # "Not found" is not cached: the user works as soon as the row exists.
        await _same_sub(conn, world)
        assert (await api.get(world.a["tenant"])).status_code == 200


async def test_unknown_tenant_401(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with running_api(world.database, monkeypatch) as api:
        response = await api.get(uuid.uuid4())
        assert response.status_code == 401
        assert api.calls == []


async def test_header_ignored_and_settings_tx_local(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _same_sub(conn, world)
    tenant, user, other = world.a["tenant"], world.a["user"], str(world.b["tenant"])
    async with running_api(world.database, monkeypatch) as api:
        spoofed = {"X-Tenant-Id": other, "X-User-Id": other, "X-Forwarded-User": other}
        response = await api.get(tenant, **spoofed)
        assert response.status_code == 200, response.text
        body = response.json()
        expected = [str(tenant), str(user), "advisor", "2", "US,UK", ""]
        assert body["first"][:6] == expected
        assert body["again"][:6] == expected
        # Same pooled connection, no principal: nothing is left and RLS tables refuse to answer.
        async with api.db() as db:
            left = (
                await db.execute(
                    text("SELECT current_setting('app.tenant_id', true), pg_backend_pid()")
                )
            ).one()
            assert left == ("", body["first"][6])
            with pytest.raises(DBAPIError, match="invalid input syntax for type uuid"):
                await db.execute(text("SELECT id FROM users"))


async def test_role_comes_from_the_users_row_and_is_cached(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _same_sub(conn, world)
    async with running_api(world.database, monkeypatch) as api:
        assert (await api.get(world.a["tenant"])).json()["role"] == "advisor"  # token says admin
        await conn.execute("UPDATE users SET role = 'compliance' WHERE idp_sub = $1", SUB)
        assert (await api.get(world.a["tenant"])).json()["role"] == "advisor"  # cached
        # The key is (tenant, sub): tenant B reads its own row.
        assert (await api.get(world.b["tenant"])).json()["role"] == "compliance"
        lookups = [sql for sql, _ in api.statements if "FROM users" in sql]
        assert len(lookups) == 2


@asynccontextmanager
async def looking_up(world: World, idp_sub: str | None) -> AsyncIterator[asyncpg.Connection]:
    """A fa_app transaction with the lookup's settings; `idp_sub` None leaves it unset."""
    values = {
        "app.tenant_id": str(world.a["tenant"]),
        "app.user_id": NIL,
        "app.role": "",
        "app.tier": "0",
        "app.jurisdictions": "",
    }
    if idp_sub is not None:
        values["app.idp_sub"] = idp_sub
    async with session(world.database, "fa_app") as db, db.transaction():
        for name, value in values.items():
            await db.execute("SELECT set_config($1, $2, true)", name, value)
        yield db


async def _visible(db: asyncpg.Connection) -> list[tuple[uuid.UUID, uuid.UUID]]:
    return [(row[0], row[1]) for row in await db.fetch("SELECT tenant_id, id FROM users")]


async def test_lookup_finds_only_that_user_of_that_tenant(
    world: World, conn: asyncpg.Connection
) -> None:
    await _same_sub(conn, world)
    await conn.execute(
        "INSERT INTO users VALUES ($1, $2, 'a-colleague', 'advisor', 1, '{US}')",
        world.a["tenant"],
        uuid.uuid4(),
    )
    async with looking_up(world, SUB) as db:
        # No WHERE clause: the policy alone limits the rows, tenant B's same sub included.
        assert await _visible(db) == [(world.a["tenant"], world.a["user"])]


async def test_without_idp_sub_the_lookup_policy_gives_no_row(
    world: World, conn: asyncpg.Connection
) -> None:
    await _same_sub(conn, world)
    await conn.execute(
        "INSERT INTO users VALUES ($1, $2, '', 'advisor', 1, '{US}')",
        world.a["tenant"],
        uuid.uuid4(),
    )
    for idp_sub in (None, ""):
        async with looking_up(world, idp_sub) as db:
            assert await _visible(db) == []
    async with looking_up(world, None) as db:
        await db.execute("SELECT set_config('app.user_id', $1, true)", str(world.a["user"]))
        await db.execute("SELECT set_config('app.role', 'advisor', true)")
        assert await _visible(db) == [(world.a["tenant"], world.a["user"])]
