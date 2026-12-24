"""The Postgres answer cache, run as a real fa_app login so RLS and grants apply (arch 12.6)."""

from __future__ import annotations

import traceback
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import date
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.cache.answer_cache import cache_key, get, put, refetch_cited_chunks
from src.config import Settings
from src.db.rls import PUBLIC_TENANT_ID
from src.db.session import build_engine
from tests.integration.rls_support import World, password
from tests.integration.test_v3_schema import CLOSED, _insert, _row
from tests.test_migrations import _admin_url

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

AS_OF = date(2020, 6, 1)  # inside the valid_range of `_row("chunks", ...)`

Principal = Callable[[dict[str, uuid.UUID]], AbstractAsyncContextManager[AsyncSession]]


@pytest.fixture
async def app(database: str) -> AsyncIterator[Principal]:
    """`app(ids)`: one committed transaction of fa_app as the advisor (tier 2) of that tenant."""
    url = _admin_url().set(
        drivername="postgresql+asyncpg",
        username="fa_app",
        password=password("fa_app"),
        database=database,
    )
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine)

    @asynccontextmanager
    async def principal(ids: dict[str, uuid.UUID]) -> AsyncIterator[AsyncSession]:
        settings = {
            "app.tenant_id": str(ids["tenant"]),
            "app.user_id": str(ids["user"]),
            "app.role": "advisor",
            "app.tier": "2",
            "app.jurisdictions": "US,UK",
        }
        async with sessions() as session, session.begin():
            for name, value in settings.items():
                await session.execute(
                    text("SELECT set_config(:name, :value, true)"), {"name": name, "value": value}
                )
            yield session

    yield principal
    await engine.dispose()


async def _key(conn: asyncpg.Connection, ids: dict[str, uuid.UUID]) -> str:
    """The key of one fixed question, with the versions the database holds now."""
    tenant = await conn.fetchrow(
        "SELECT acl_version, corpus_epoch, active_embed_gen FROM tenants WHERE id = $1",
        ids["tenant"],
    )
    public_epoch = await conn.fetchval(
        "SELECT corpus_epoch FROM tenants WHERE id = $1", PUBLIC_TENANT_ID
    )
    return cache_key(
        question="What is the custody rule?",
        tenant=ids["tenant"],
        tier=2,
        jurisdictions=["US", "UK"],
        acl_version=tenant["acl_version"],
        user_corpus_epoch=tenant["corpus_epoch"],
        public_corpus_epoch=public_epoch,
        as_of=AS_OF,
        embed_gen=tenant["active_embed_gen"],
        prompt_version="p1",
        model="claude-sonnet-5-5",
    )


async def _store(
    session: AsyncSession,
    key: str,
    answer: str = "an answer [1]",
    status: str = "complete",
    chunk_ids: tuple[uuid.UUID, ...] = (),
    ttl_s: int = 86400,
) -> None:
    citations = [{"chunk_id": str(chunk_id)} for chunk_id in chunk_ids]
    await put(session, key, answer, citations, [uuid.UUID(int=7)], status, ttl_s=ttl_s)


async def _rows(conn: asyncpg.Connection, key: str) -> int:
    return await conn.fetchval("SELECT count(*) FROM answer_cache WHERE cache_key = $1", key)


async def _age(conn: asyncpg.Connection, key: str, seconds: int) -> None:
    """Move the entry `seconds` closer to expiry: the same as the clock moving on."""
    await conn.execute(
        "UPDATE answer_cache SET expires_at = expires_at - make_interval(secs => $1) "
        "WHERE cache_key = $2",
        seconds,
        key,
    )


async def test_ttl_expiry(world: World, conn: asyncpg.Connection, app: Principal) -> None:
    key = await _key(conn, world.a)
    ttl_s = Settings(_env_file=None).answer_cache_ttl_s  # type: ignore[call-arg]
    chunk_id = world.a["chunk"]
    async with app(world.a) as session:
        await _store(session, key, chunk_ids=(chunk_id, chunk_id), ttl_s=ttl_s)
    async with app(world.a) as session:
        hit = await get(session, key)
    assert hit is not None
    assert hit.answer == "an answer [1]"
    assert hit.citations == [{"chunk_id": str(chunk_id)}] * 2
    assert hit.source_document_ids == [uuid.UUID(int=7)]
    assert hit.chunk_ids == [chunk_id]

    await _age(conn, key, 86400 - 60)
    async with app(world.a) as session:
        assert await get(session, key) is not None
    await _age(conn, key, 61)  # 24 h + 1 s after the put
    async with app(world.a) as session:
        assert await get(session, key) is None


async def test_expiry_is_on_the_database_clock(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    key = await _key(conn, world.a)
    async with app(world.a) as session:
        await _store(session, key, ttl_s=90)
        left = await session.execute(
            text(
                "SELECT extract(epoch FROM expires_at - now()) FROM answer_cache "
                "WHERE cache_key = :key"
            ),
            {"key": key},
        )
        assert left.scalar_one() == 90
        await session.execute(
            text("UPDATE answer_cache SET expires_at = now() WHERE cache_key = :key"), {"key": key}
        )
        assert await get(session, key) is None  # expires_at == now() is already expired


async def test_miss_after_new_version(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    for bumped in (world.a["tenant"], PUBLIC_TENANT_ID):
        key = await _key(conn, world.a)
        async with app(world.a) as session:
            await _store(session, key)
        async with app(world.a) as session:
            assert await get(session, await _key(conn, world.a)) is not None
        await conn.execute(
            "UPDATE tenants SET corpus_epoch = corpus_epoch + 1 WHERE id = $1", bumped
        )
        async with app(world.a) as session:
            assert await get(session, await _key(conn, world.a)) is None


async def test_incomplete_turns_not_cached(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    key = await _key(conn, world.a)
    for status in ("failed", "refused", "interrupted"):
        async with app(world.a) as session:
            await _store(session, key, status=status)
        assert await _rows(conn, key) == 0, status
    async with app(world.a) as session:
        await _store(session, key)
    assert await _rows(conn, key) == 1


async def test_cross_tenant_miss(world: World, conn: asyncpg.Connection, app: Principal) -> None:
    key = await _key(conn, world.a)
    async with app(world.a) as session:
        await _store(session, key)
    async with app(world.a) as session:
        assert await get(session, key) is not None
    async with app(world.b) as session:
        assert await get(session, key) is None


async def test_put_replaces_the_entry(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    key = await _key(conn, world.a)
    async with app(world.a) as session:
        await _store(session, key, answer="first")
    await _age(conn, key, 2 * 86400)
    async with app(world.a) as session:
        await _store(session, key, answer="second", chunk_ids=(world.a["chunk"],))
    async with app(world.a) as session:
        hit = await get(session, key)
    assert hit is not None
    assert (hit.answer, hit.chunk_ids) == ("second", [world.a["chunk"]])
    assert await _rows(conn, key) == 1


async def test_put_refuses_citations_without_a_chunk_id(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    async with app(world.a) as session:
        with pytest.raises(KeyError):
            await put(session, "k", "a", [{"title": "t"}], [], "complete", ttl_s=60)
    assert await _rows(conn, "k") == 0


async def test_database_errors_do_not_hold_bound_values(database: str) -> None:
    url = _admin_url()
    settings = Settings(_env_file=None).model_copy(  # type: ignore[call-arg]
        update={
            "db_host": url.host,
            "db_port": url.port,
            "db_name": database,
            "db_user": "fa_app",
            "db_password": SecretStr(password("fa_app")),
        }
    )
    sessions = build_engine(settings)
    answer = "a secret answer"  # not inline below: a traceback quotes its source lines
    try:
        async with sessions() as session:
            # No principal settings, so the insert fails with the answer among its parameters.
            with pytest.raises(DBAPIError, match="app.tenant_id") as raised:
                await put(session, "k", answer, [], [], "complete", ttl_s=60)
    finally:
        await sessions.kw["bind"].dispose()
    assert answer not in "".join(traceback.format_exception(raised.value))


async def _chunk(conn: asyncpg.Connection, ids: dict[str, uuid.UUID], **values: Any) -> uuid.UUID:
    """A new child chunk of the tenant; its id is in no other tenant."""
    row = {**_row("chunks", ids), **values}
    await _insert(conn, "chunks", row)
    return row["id"]


async def _refetch(
    app: Principal, ids: dict[str, uuid.UUID], chunk_ids: list[uuid.UUID], as_of: date = AS_OF
) -> Any:
    async with app(ids) as session:
        return await refetch_cited_chunks(session, chunk_ids, as_of=as_of)


async def test_refetch_returns_every_cited_chunk(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    first = await _chunk(conn, world.a, content="one")
    second = await _chunk(conn, world.a, content="two")
    found = await _refetch(app, world.a, [first, second, first])
    assert {chunk_id: chunk.content for chunk_id, chunk in found.items()} == {
        first: "one",
        second: "two",
    }
    assert found[first].parent_id == world.a["chunk"]
    assert await _refetch(app, world.a, []) is None


@pytest.mark.parametrize(
    "hidden",
    [{"tier_required": 3}, {"jurisdiction": "EU"}],
    ids=["tier", "jurisdiction"],
)
async def test_refetch_misses_a_chunk_hidden_by_rls(
    world: World, conn: asyncpg.Connection, app: Principal, hidden: dict[str, Any]
) -> None:
    visible = await _chunk(conn, world.a)
    unseen = await _chunk(conn, world.a, **hidden)
    assert await _refetch(app, world.a, [visible]) is not None
    assert await _refetch(app, world.a, [visible, unseen]) is None


async def test_refetch_misses_a_chunk_of_another_tenant(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    theirs = await _chunk(conn, world.b)
    assert await _refetch(app, world.b, [theirs]) is not None
    assert await _refetch(app, world.a, [theirs]) is None


async def test_refetch_misses_a_chunk_not_valid_at_as_of(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    chunk_id = await _chunk(conn, world.a)  # valid [2020-01-01, 2021-01-01)
    assert await _refetch(app, world.a, [chunk_id], as_of=date(2020, 1, 1)) is not None
    assert await _refetch(app, world.a, [chunk_id], as_of=date(2019, 12, 31)) is None
    assert await _refetch(app, world.a, [chunk_id], as_of=date(2021, 1, 1)) is None


async def test_refetch_misses_a_superseded_chunk(
    world: World, conn: asyncpg.Connection, app: Principal
) -> None:
    current = await _chunk(conn, world.a)
    closed = await _chunk(conn, world.a, system_range=CLOSED)
    assert await _refetch(app, world.a, [current]) is not None
    assert await _refetch(app, world.a, [current, closed]) is None
