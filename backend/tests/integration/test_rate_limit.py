"""Request limits on POST /v1/chat over real Valkey and Postgres (E2-T14).

The app and fakes are those of `test_chat`; only the clock of the limit is fixed.
"""

from __future__ import annotations

import asyncpg
import pytest
from valkey.asyncio import Valkey

from src.auth.principal import get_principal
from tests.helpers import cognito
from tests.integration.rls_support import World
from tests.integration.test_chat import (
    Model,
    Seed,
    counts,
    error_of,
    frames,
    principal_of,
    running,
    seed,  # noqa: F401
)
from tests.integration.test_v3_schema import _insert, _row

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

MINUTE = 29_000_000


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The limit's clock, 15.7 s into a minute. JWT, asyncio and the TTLs keep real time."""
    value = [MINUTE * 60 + 15.7]
    monkeypatch.setattr("src.api.rate_limit.time", lambda: value[0])
    return value


async def test_user_limit(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
    now: list[float],
) -> None:
    model = Model()
    async with running(world, monkeypatch, seed, model) as run:
        for number in range(6):
            frames(await run.post(f"k{number}"))
        before = (await counts(conn), len(model.requests), list(run.calls))

        # A new question: a repeated one would hit the answer cache and call nothing anyway.
        refused = await run.post("k6", "A question not asked before?")
        error = error_of(refused, 429)
        assert (error["code"], error["retryable"]) == ("RATE_LIMITED", True)
        assert refused.headers["retry-after"] == "45"
        assert (await counts(conn), len(model.requests), list(run.calls)) == before

        now[0] += 60
        frames(await run.post("next-minute"))


async def test_tenant_limit_isolated(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
    now: list[float],
) -> None:
    other = _row("users", world.a)
    await _insert(conn, "users", other)
    env = {"RATE_LIMIT_TENANT_PER_MIN": "3"}
    async with running(world, monkeypatch, seed, Model(), env) as run:
        frames(await run.post("a1"))
        frames(await run.post("a2"))
        run.who[0] = principal_of(world.a, other["id"])
        frames(await run.post("b1"))
        assert error_of(await run.post("b2"), 429)["code"] == "RATE_LIMITED"

        run.who[0] = principal_of(world.b)
        assert (await run.post("c1")).status_code == 200


async def test_keys(
    world: World,
    seed: Seed,  # noqa: F811
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
    now: list[float],
) -> None:
    env = {"RATE_LIMIT_USER_PER_MIN": "1"}
    async with running(world, monkeypatch, seed, Model(), env) as run:
        statuses = [(await run.post(f"k{number}")).status_code for number in range(3)]
    assert statuses == [200, 429, 429]

    tenant, user = world.a["tenant"], world.a["user"]
    user_key, tenant_key = f"fa:rl:{tenant}:{user}:{MINUTE}", f"fa:rl:{tenant}:{MINUTE}"
    names = {name.decode() async for name in valkey.scan_iter(match=f"fa:rl:{tenant}:*")}
    assert names == {user_key, tenant_key}
    # Refused requests count for the user, not for the tenant.
    assert await valkey.get(user_key) == b"3"
    assert await valkey.get(tenant_key) == b"1"
    for key in (user_key, tenant_key):
        assert 1 <= await valkey.ttl(key) <= 120


async def test_limit_after_auth(
    world: World,
    seed: Seed,  # noqa: F811
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
    now: list[float],
) -> None:
    async def limit_keys() -> set[bytes]:
        return {name async for name in valkey.scan_iter(match="fa:rl:*")}

    async with running(world, monkeypatch, seed, Model(), cognito.ENV) as run:
        run.app.dependency_overrides.pop(get_principal)
        before = await limit_keys()
        error_of(await run.post("no-token"), 401)
        assert await limit_keys() <= before

        # With a caller the key appears, also for an invalid body: the check above can fail.
        run.app.dependency_overrides[get_principal] = lambda: run.who[0]
        assert error_of(await run.post("bad", extra="x"), 422)
        user_key = f"fa:rl:{world.a['tenant']}:{world.a['user']}:{MINUTE}"
        assert await valkey.get(user_key) == b"1"
