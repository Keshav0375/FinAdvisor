"""Embedding generations (arch 05-1 5.14, 5.16): built beside the old one, flipped and rolled
back as fa_worker, read by the retriever as fa_app. All on real logins with RLS on."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.auth.principal import Principal, scope_session
from src.config import Settings
from src.db.rls import PUBLIC_TENANT_ID
from src.retrieval import generations
from src.retrieval.embeddings import InMemoryEmbeddingCache, VoyageClient
from src.retrieval.generations import GenerationError, Validation
from tests.integration.rls_support import World, denied, password, principal, session
from tests.integration.test_retrieval_sql import _as_app, _chunk, _ids, _retrieve, _vector
from tests.integration.test_v3_schema import CLOSED, _years
from tests.test_migrations import _admin_url, _alembic, _scalars_sync

pytestmark = pytest.mark.integration

PASSED = Validation(gen=2, recall_drop_points=1.5)
LIVE = _years(2020, None)  # valid today, which the activate chunk check asks for


@asynccontextmanager
async def _as(world: World, role: str, tenant: uuid.UUID) -> AsyncIterator[AsyncSession]:
    """A real login scoped to one tenant, as a worker task would be."""
    url = _admin_url().set(username=role, password=password(role), database=world.database)
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as db:
            scope_session(db, Principal(tenant, uuid.uuid4(), "sub", "admin", 2, ("US",)))
            yield db
    finally:
        await engine.dispose()


async def _run(world: World, tenant: uuid.UUID, step: Callable[..., Any], *args: Any) -> None:
    """One committed step of `generations` as fa_worker."""
    async with _as(world, "fa_worker", tenant) as db:
        await step(db, *args)
        await db.commit()


async def _register(world: World, gen: int = 2) -> None:
    """The owner step: the row and the index."""
    async with session(world.database, "fa_owner") as db:
        for statement in generations.owner_sql(gen, "voyage-4", 1024):
            await db.execute(statement)


async def _pointer(admin: asyncpg.Connection, tenant: uuid.UUID) -> int:
    return int(await admin.fetchval("SELECT active_embed_gen FROM tenants WHERE id = $1", tenant))


async def _status(admin: asyncpg.Connection, gen: int = 2) -> str:
    sql = "SELECT status FROM embedding_generations WHERE gen = $1"
    return str(await admin.fetchval(sql, gen))


async def _validating(world: World) -> None:
    await _register(world)
    await _run(world, PUBLIC_TENANT_ID, generations.start_generation, 2, "voyage-4", 1024)
    await _run(world, PUBLIC_TENANT_ID, generations.mark_validating, 2)


async def _live(world: World, tenant: uuid.UUID, validation: Validation = PASSED) -> None:
    await _run(world, tenant, generations.activate, tenant, validation.gen, validation)


async def _two_generations(
    admin: asyncpg.Connection, world: World
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """An own and a public chunk in each generation: (gen 1 ids, gen 2 ids)."""
    found: list[set[uuid.UUID]] = []
    for gen in (1, 2):
        found.append(
            {
                await _chunk(admin, ids, f"custody {gen}", embed_gen=gen)
                for ids in (world.a, world.public)
            }
        )
    return found[0], found[1]


async def test_activate_gate(world: World, conn: asyncpg.Connection) -> None:
    a = world.a["tenant"]
    await _register(world)
    await _run(world, PUBLIC_TENANT_ID, generations.start_generation, 2, "voyage-4", 1024)
    with pytest.raises(GenerationError, match="building"):
        await _live(world, PUBLIC_TENANT_ID)
    assert await _pointer(conn, PUBLIC_TENANT_ID) == 1

    await _run(world, PUBLIC_TENANT_ID, generations.mark_validating, 2)
    with pytest.raises(GenerationError, match="recall"):
        await _live(world, PUBLIC_TENANT_ID, Validation(2, 2.5))
    assert (await _pointer(conn, PUBLIC_TENANT_ID), await _status(conn)) == (1, "validating")

    await _live(world, PUBLIC_TENANT_ID)
    assert (await _pointer(conn, PUBLIC_TENANT_ID), await _status(conn)) == (2, "active")
    # A second tenant flips to a generation that passed already; the limit itself passes.
    await _live(world, a, Validation(2, 2.0))
    assert await _pointer(conn, a) == 2


@pytest.mark.parametrize(
    ("validation", "message"),
    [(Validation(2, float("nan")), "recall"), (Validation(3, 0.0), "validation record")],
)
async def test_activate_refuses_a_bad_record(
    world: World, conn: asyncpg.Connection, validation: Validation, message: str
) -> None:
    await _validating(world)
    with pytest.raises(GenerationError, match=message):
        await _run(world, PUBLIC_TENANT_ID, generations.activate, PUBLIC_TENANT_ID, 2, validation)
    assert await _pointer(conn, PUBLIC_TENANT_ID) == 1


async def test_public_tenant_flips_first(world: World, conn: asyncpg.Connection) -> None:
    await _validating(world)
    with pytest.raises(GenerationError, match="public"):
        await _live(world, world.a["tenant"])
    assert (await _pointer(conn, world.a["tenant"]), await _status(conn)) == (1, "validating")


async def test_activate_needs_the_tenants_chunks(world: World, conn: asyncpg.Connection) -> None:
    """A tenant with chunks in its generation and none built in the new one would lose them."""
    public, a = PUBLIC_TENANT_ID, world.a["tenant"]
    await _validating(world)
    for ids in (world.a, world.public):
        await _chunk(conn, ids, "custody one", valid_range=LIVE)
    with pytest.raises(GenerationError, match="no chunk"):
        await _live(world, public)
    assert (await _pointer(conn, public), await _status(conn)) == (1, "validating")
    await _chunk(conn, world.public, "custody one", embed_gen=2, valid_range=LIVE)
    await _live(world, public)

    # None of these counts as built: no embedding, superseded, expired (the default range).
    await _chunk(conn, world.a, "custody one", axis=None, embed_gen=2, valid_range=LIVE)
    await _chunk(conn, world.a, "custody old", embed_gen=2, valid_range=LIVE, system_range=CLOSED)
    await _chunk(conn, world.a, "custody 2020", embed_gen=2)
    with pytest.raises(GenerationError, match="no chunk"):
        await _live(world, a)
    assert await _pointer(conn, a) == 1
    await _chunk(conn, world.a, "custody two", embed_gen=2, valid_range=LIVE)
    await _live(world, a)
    await _run(world, a, generations.rollback, a, 1)
    assert await _pointer(conn, a) == 1


async def test_update_of_no_row_is_an_error(world: World, conn: asyncpg.Connection) -> None:
    """Scoped to tenant A, the policy hides the public row from the UPDATE: 0 rows, no error."""
    await _validating(world)
    a = world.a["tenant"]
    with pytest.raises(GenerationError, match="not updated"):
        await _run(world, a, generations.activate, PUBLIC_TENANT_ID, 2, PASSED)
    with pytest.raises(GenerationError, match="not updated"):
        await _run(world, a, generations.rollback, PUBLIC_TENANT_ID, 1)
    # Nothing of the refused flip stays, not even in the caller's transaction.
    async with _as(world, "fa_worker", a) as db:
        with pytest.raises(GenerationError):
            await generations.activate(db, PUBLIC_TENANT_ID, 2, PASSED)
        await db.commit()
    assert (await _pointer(conn, PUBLIC_TENANT_ID), await _status(conn)) == (1, "validating")


@pytest.mark.parametrize("statement", ["_FLIP", "_SET_STATUS"])
async def test_activate_is_all_or_nothing(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    public = PUBLIC_TENANT_ID
    await _validating(world)
    async with _as(world, "fa_worker", public) as db:
        with monkeypatch.context() as patch:
            no_row = text(f"{getattr(generations, statement).text} AND false")
            patch.setattr(generations, statement, no_row)
            with pytest.raises(GenerationError, match="not updated"):
                await generations.activate(db, public, 2, PASSED)
        await db.commit()
    assert (await _pointer(conn, public), await _status(conn)) == (1, "validating")

    async with _as(world, "fa_worker", public) as db:
        await generations.activate(db, public, 2, PASSED)
        assert (await _pointer(conn, public), await _status(conn)) == (1, "validating")
        await db.rollback()
    assert (await _pointer(conn, public), await _status(conn)) == (1, "validating")


async def test_start_and_retire(world: World, conn: asyncpg.Connection) -> None:
    public, a = PUBLIC_TENANT_ID, world.a["tenant"]

    async def refused(message: str, model: str = "voyage-4", dim: int = 1024) -> None:
        with pytest.raises(GenerationError, match=message):
            await _run(world, public, generations.start_generation, 2, model, dim)

    await refused("not registered")
    # FORCE RLS binds the owner too, so the plain insert of the owner is refused.
    async with session(world.database, "fa_owner") as db:
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
            await db.execute("INSERT INTO embedding_generations VALUES (2, 'm', 1, 'building')")
        register, index = generations.owner_sql(2, "voyage-4", 1024)
        await db.execute(register)
        await refused("index")
        await db.execute(index)
    await refused("model", model="other")
    await refused("dim", dim=512)
    await conn.execute(
        "UPDATE pg_index SET indisvalid = false "
        "WHERE indexrelid = 'chunks_embedding_gen2_hnsw'::regclass"
    )
    await refused("index")
    await conn.execute(
        "UPDATE pg_index SET indisvalid = true "
        "WHERE indexrelid = 'chunks_embedding_gen2_hnsw'::regclass"
    )
    await _run(world, public, generations.start_generation, 2, "voyage-4", 1024)
    await _run(world, public, generations.mark_validating, 2)
    with pytest.raises(GenerationError, match="validating"):
        await _run(world, public, generations.mark_validating, 2)
    await refused("validating")

    await _live(world, public)
    with pytest.raises(GenerationError, match="points"):
        await _run(world, public, generations.retire, 2)
    await _run(world, a, generations.rollback, a, 1)
    await _run(world, public, generations.rollback, public, 1)
    await _run(world, public, generations.retire, 2)
    assert await _status(conn) == "retired"
    for step, args in (
        (generations.retire, (2,)),
        (generations.rollback, (public, 2)),
        (generations.activate, (public, 2, PASSED)),
    ):
        with pytest.raises(GenerationError, match="retired"):
            await _run(world, public, step, *args)


async def test_register_gives_up_on_a_held_lock(world: World, conn: asyncpg.Connection) -> None:
    """Waiting for its ACCESS EXCLUSIVE lock, the owner step would queue every later flip."""
    public = PUBLIC_TENANT_ID
    register, _ = generations.owner_sql(2, "voyage-4", 1024)
    forced = "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'embedding_generations'"
    async with session(world.database, "fa_owner") as owner:
        async with _as(world, "fa_worker", public) as flip:
            await generations.rollback(flip, public, 1)  # holds its locks until the commit
            with pytest.raises(asyncpg.LockNotAvailableError):
                async with asyncio.timeout(10):
                    await owner.execute(register)
            await owner.execute("ROLLBACK")
            await flip.commit()
        assert await conn.fetchval(forced)
        assert await conn.fetchval("SELECT count(*) FROM embedding_generations WHERE gen = 2") == 0
        await owner.execute(register)
    assert await conn.fetchval(forced)
    assert await _status(conn) == "building"


async def test_concurrent_flips_wait_for_each_other(world: World, conn: asyncpg.Connection) -> None:
    """A tenant flip must see the public rollback that is in flight, not the pointer before it."""
    public, a = PUBLIC_TENANT_ID, world.a["tenant"]
    await _validating(world)
    await _live(world, public)
    async with _as(world, "fa_worker", public) as first:
        await generations.rollback(first, public, 1)
        second = asyncio.create_task(_live(world, a))
        waiting = (
            "SELECT count(*) FROM pg_stat_activity WHERE datname = $1 AND wait_event_type = 'Lock'"
        )
        async with asyncio.timeout(10):
            while not second.done() and not await conn.fetchval(waiting, world.database):
                await asyncio.sleep(0.02)
        await first.commit()
    with pytest.raises(GenerationError, match="public"):
        await second
    assert await _pointer(conn, a) == 1


async def test_flip_no_downtime(world: World, conn: asyncpg.Connection) -> None:
    await _validating(world)
    old, new = await _two_generations(conn, world)
    seen: list[set[uuid.UUID]] = []

    async def loop(db: AsyncSession, stop: asyncio.Event) -> None:
        while not stop.is_set():
            result = await _retrieve(db, world.a)
            await db.rollback()  # each query is its own transaction, like a request
            assert not result.degraded
            seen.append(_ids(result))

    async def more(count: int) -> None:
        target = len(seen) + count
        async with asyncio.timeout(20):
            while len(seen) < target:
                assert not queries.done(), queries.exception()
                await asyncio.sleep(0.005)

    stop = asyncio.Event()
    async with _as_app(world, world.a) as db:
        queries = asyncio.create_task(loop(db, stop))
        await more(3)
        await _live(world, PUBLIC_TENANT_ID)
        await more(3)
        await _live(world, world.a["tenant"])
        await more(3)
        assert seen[-1] == new
        for tenant in (world.a["tenant"], PUBLIC_TENANT_ID):
            async with _as(world, "fa_worker", tenant) as worker:
                await generations.rollback(worker, tenant, 1)
                await more(3)  # queries run while the rollback holds its locks
                assert await _pointer(conn, tenant) == 2
                await worker.commit()
            await more(3)
        stop.set()
        await queries
    assert all(ids in (old, new) for ids in seen), "a query saw two generations"
    assert seen[0] == old and seen[-1] == old
    for tenant in (world.a["tenant"], PUBLIC_TENANT_ID):
        assert await _pointer(conn, tenant) == 1


async def test_rollback(world: World, conn: asyncpg.Connection) -> None:
    public, a = PUBLIC_TENANT_ID, world.a["tenant"]
    await _validating(world)
    old, new = await _two_generations(conn, world)
    await _live(world, public)
    await _live(world, a)
    async with _as_app(world, world.a) as db:
        assert _ids(await _retrieve(db, world.a)) == new
    await _run(world, a, generations.rollback, a, 1)
    async with _as_app(world, world.a) as db:
        assert _ids(await _retrieve(db, world.a)) == old
    await _register(world, 3)
    with pytest.raises(GenerationError, match="building"):
        await _run(world, a, generations.rollback, a, 3)
    assert await _pointer(conn, a) == 1


async def test_rebuild_embeds_only_cache_misses(world: World, conn: asyncpg.Connection) -> None:
    calls: list[list[str]] = []

    def voyage(request: httpx.Request) -> httpx.Response:  # Voyage costs money
        texts = json.loads(request.content)["input"]
        calls.append(texts)
        data = [{"index": i, "embedding": _vector(0)} for i in range(len(texts))]
        return httpx.Response(200, json={"data": data, "usage": {"total_tokens": 1}})

    a = world.a["tenant"]
    cache = InMemoryEmbeddingCache()
    settings = Settings(_env_file=None, VOYAGE_API_KEY="test")  # type: ignore[call-arg]
    await _chunk(conn, world.a, "custody one", axis=None)
    await _chunk(conn, world.a, "custody two", axis=None)
    texts = ["custody one", "custody two"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(voyage)) as http:
        # Generation 1 was embedded once, which filled the cache.
        await VoyageClient(settings, http, cache).embed(texts, "document")
        assert calls == [texts]
        calls.clear()

        await _register(world)
        await _run(world, a, generations.start_generation, 2, "voyage-4", 1024)
        vectors = await VoyageClient(settings, http, cache).embed(texts, "document")
    for content, vector in zip(texts, vectors, strict=True):
        built = await _chunk(conn, world.a, content, axis=None, embed_gen=2)
        update = "UPDATE chunks SET embedding = $1::text::halfvec WHERE tenant_id = $2 AND id = $3"
        assert await conn.execute(update, str(vector), a, built) == "UPDATE 1"
    await _run(world, PUBLIC_TENANT_ID, generations.mark_validating, 2)
    await _live(world, PUBLIC_TENANT_ID)
    await _live(world, a)
    assert calls == []
    assert (await _pointer(conn, a), await _status(conn)) == (2, "active")
    count = "SELECT count(*) FROM chunks WHERE embed_gen = 2 AND embedding IS NOT NULL"
    assert await conn.fetchval(count) == 2


async def test_app_cannot_flip(world: World, conn: asyncpg.Connection) -> None:
    a = world.a["tenant"]
    await _validating(world)
    async with session(world.database, "fa_app") as db, principal(db, a, role="admin"):
        await denied(db, "UPDATE tenants SET active_embed_gen = 2 WHERE id = $1", a)
        await denied(db, "UPDATE embedding_generations SET status = 'active' WHERE gen = 2")
    async with _as(world, "fa_app", a) as app:
        with pytest.raises(DBAPIError, match="permission denied"):
            await generations.rollback(app, a, 1)
    assert await _pointer(conn, a) == 1


def test_downgrade_of_0005(new_database: Callable[[], str]) -> None:
    name = new_database()
    _alembic(name, "upgrade", "head")
    found = (
        "SELECT concat_ws('|', has_column_privilege('fa_worker', 'embedding_generations', "
        "'model_id', 'SELECT'), (SELECT count(*) FROM pg_policies "
        "WHERE policyname = 'embedding_generations_select_worker'))"
    )
    assert _scalars_sync(name, found) == ["t|1"]
    _alembic(name, "downgrade", "0004")
    assert _scalars_sync(name, found) == ["f|0"]
    _alembic(name, "upgrade", "head")
    assert _scalars_sync(name, found) == ["t|1"]
