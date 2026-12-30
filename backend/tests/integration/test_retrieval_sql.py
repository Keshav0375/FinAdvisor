"""`Retriever` against the real database, logged in as fa_app with RLS on (arch 05-1 5.12)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import asyncpg
import pytest
import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

from src.auth.principal import Principal, scope_session
from src.config import Settings
from src.db.session import build_engine
from src.retrieval import retriever
from src.retrieval.interfaces import EmbedUnavailable, RetrievalResult
from tests.integration.rls_support import World, password
from tests.integration.test_v3_schema import CLOSED, _insert, _row, _years
from tests.test_migrations import _admin_url

pytestmark = pytest.mark.integration

IN_2020 = date(2020, 6, 1)
IN_2021 = date(2021, 6, 1)


def _vector(axis: int) -> list[float]:
    values = [0.0] * 1024
    values[axis] = 1.0
    return values


class FakeEmbedder:
    """Stands in for EmbedClient, which costs money; always the vector of axis 0."""

    def __init__(self, fail: bool = False, dim: int = 1024) -> None:
        self.fail = fail
        self.dim = dim
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        if self.fail:
            raise EmbedUnavailable("down")
        return [_vector(0)[: self.dim] for _ in texts]


async def _chunk(
    admin: asyncpg.Connection,
    ids: dict[str, uuid.UUID],
    content: str,
    *,
    axis: int | None = 0,
    **columns: Any,
) -> uuid.UUID:
    """One child chunk under the tenant's seeded parent; `axis` None means no embedding."""
    row = _row("chunks", ids)
    row.update(content=content, **columns)
    await _insert(admin, "chunks", row)
    if axis is not None:
        await admin.execute(
            "UPDATE chunks SET embedding = $1::text::halfvec WHERE tenant_id = $2 AND id = $3",
            str(_vector(axis)),
            row["tenant_id"],
            row["id"],
        )
    return uuid.UUID(str(row["id"]))


def _principal(ids: dict[str, uuid.UUID]) -> Principal:
    return Principal(ids["tenant"], ids["user"], "sub", "advisor", 2, ("US", "UK"))


@asynccontextmanager
async def _as_app(world: World, ids: dict[str, uuid.UUID]) -> AsyncIterator[AsyncSession]:
    """A real fa_app login, scoped like the request session of the api."""
    url = _admin_url().set(username="fa_app", password=password("fa_app"), database=world.database)
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            scope_session(session, _principal(ids))
            yield session
    finally:
        await engine.dispose()


async def _retrieve(
    session: AsyncSession,
    ids: dict[str, uuid.UUID],
    query: str = "custody",
    as_of: date = IN_2020,
    embedder: FakeEmbedder | None = None,
    **knobs: Any,
) -> RetrievalResult:
    settings = Settings(_env_file=None, **knobs)  # type: ignore[call-arg]
    return await retriever.Retriever(session, embedder or FakeEmbedder(), settings).retrieve(
        _principal(ids), query, as_of
    )


def _ids(result: RetrievalResult) -> set[uuid.UUID]:
    return {p.chunk_id for p in result.passages}


async def test_as_of_hard_filter(world: World, conn: asyncpg.Connection) -> None:
    first = await _chunk(conn, world.a, "custody one", valid_range=_years(2020, 2021))
    second = await _chunk(conn, world.a, "custody two", valid_range=_years(2021, 2022))
    await _chunk(conn, world.a, "custody superseded", system_range=CLOSED)
    async with _as_app(world, world.a) as session:
        embedder = FakeEmbedder()
        old = await _retrieve(session, world.a, embedder=embedder)
        new = await _retrieve(session, world.a, as_of=IN_2021)
        assert old.embed_gen == 2
        assert old.top_similarity == pytest.approx(1.0)
        meta = await retriever.source_meta(session, old.passages, IN_2020)
        document = await conn.fetchrow(
            "SELECT title, licence_class FROM documents WHERE tenant_id = $1 AND id = $2",
            world.a["tenant"],
            world.a["document"],
        )
        source = meta[(first, world.a["version"])]
        assert (source.title, source.licence_class) == (
            document["title"],
            document["licence_class"],
        )
        assert source.doc_version == world.a["version"]
        assert await retriever.source_meta(session, [], IN_2020) == {}
    assert embedder.calls == [["custody"]]
    assert _ids(old) == {first} and _ids(new) == {second}
    assert not old.degraded and not old.passages[0].retrieval_degraded
    passage = old.passages[0]
    assert passage.doc_version == world.a["version"]
    assert passage.parent_id == world.a["chunk"]
    # The seeded parent is valid in 2020 only: its text then, the child's own content later.
    assert passage.text == "custody of client assets"
    assert new.passages[0].text == "custody two"


async def test_tenant_isolation_and_same_id_in_public(
    world: World, conn: asyncpg.Connection
) -> None:
    shared = await _chunk(conn, world.a, "custody of tenant a")
    await _chunk(conn, world.public, "custody of public", id=shared)
    hidden = await _chunk(conn, world.b, "custody of tenant b")
    async with _as_app(world, world.a) as session:
        result = await _retrieve(session, world.a)
    assert hidden not in _ids(result)
    assert [p.chunk_id for p in result.passages] == [shared, shared]
    # Not merged: each has its own score (both legs) and they tie on rank, not on identity.
    assert sorted(p.rrf for p in result.passages) == pytest.approx([2 / 62, 2 / 61])


async def test_rrf_k60_math(world: World, conn: asyncpg.Connection) -> None:
    both = await _chunk(conn, world.a, "custody custody custody")
    fts_only = await _chunk(conn, world.a, "custody", axis=None)
    async with _as_app(world, world.a) as session:
        result = await _retrieve(session, world.a)
        limited = await _retrieve(session, world.a, RETRIEVAL_CANDIDATE_LIMIT="1")
        smaller_k = await _retrieve(session, world.a, RRF_K="1")
    assert [p.chunk_id for p in result.passages] == [both, fts_only]
    assert [p.rrf for p in result.passages] == pytest.approx([1 / 61 + 1 / 61, 1 / 62])
    assert _ids(limited) == {both}
    assert [p.rrf for p in smaller_k.passages] == pytest.approx([1.0, 1 / 3])


async def test_active_generation_only_and_hnsw_used(world: World, conn: asyncpg.Connection) -> None:
    await conn.execute(
        "INSERT INTO embedding_generations (gen, model_id, dim, status) "
        "VALUES (3, 'text-embedding-3-small', 1024, 'building')"
    )
    current = await _chunk(conn, world.a, "custody gen two", axis=1)
    half_built = await _chunk(conn, world.a, "custody gen three", embed_gen=3)
    async with _as_app(world, world.a) as session:
        assert _ids(await _retrieve(session, world.a)) == {current}
        # The table is tiny, so the planner would rather scan and sort; forbid both.
        for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
            await session.execute(text(f"SET LOCAL {setting} = off"))
        plan = await session.execute(
            text("EXPLAIN " + retriever.statement(2, dense=True)),
            {
                "embedding": str(_vector(0)),
                "query": "custody",
                "as_of": IN_2020,
                "leg_limit": 30,
                "candidates": 30,
                "rrf_k": 60,
            },
        )
        assert "chunks_embedding_gen2_hnsw" in "\n".join(row[0] for row in plan)
    await conn.execute("UPDATE tenants SET active_embed_gen = 3 WHERE id = $1", world.a["tenant"])
    async with _as_app(world, world.a) as session:
        result = await _retrieve(session, world.a)
    assert _ids(result) == {half_built}
    assert not result.degraded


_CUSTOM = {
    "statement_timeout": "12345ms",
    "hnsw.ef_search": "77",
    "hnsw.iterative_scan": "strict_order",
}


async def _current(session: AsyncSession, name: str) -> str:
    return str(await session.scalar(text("SELECT current_setting(:name)"), {"name": name}))


async def _set_custom(session: AsyncSession) -> None:
    for name, value in _CUSTOM.items():
        await session.execute(
            text("SELECT set_config(:name, :value, true)"), {"name": name, "value": value}
        )


async def _assert_untouched(session: AsyncSession, ids: dict[str, uuid.UUID]) -> None:
    """The caller's settings are what they were, and the session still reads under RLS."""
    for name, value in _CUSTOM.items():
        assert await _current(session, name) == (
            "12345ms" if name == "statement_timeout" else value
        )
    assert await _current(session, "app.tenant_id") == str(ids["tenant"])
    assert await _current(session, "app.user_id") == str(ids["user"])
    assert await session.scalar(text("SELECT count(*) FROM chunks")) > 0


async def test_degrades_to_fts_only(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = await _chunk(conn, world.a, "custody rules")
    async with _as_app(world, world.a) as session:
        await _set_custom(session)
        healthy = await _retrieve(session, world.a)
        assert not healthy.degraded
        await _assert_untouched(session, world.a)

        monkeypatch.setattr(retriever, "log", structlog.get_logger())
        with capture_logs() as logs:
            down = await _retrieve(session, world.a, embedder=FakeEmbedder(fail=True))
        errors = [e.get("error") for e in logs if e.get("reason") == "embed_unavailable"]
        assert errors == ["down"]
        assert down.top_similarity is None
        assert down.degraded and down.passages[0].retrieval_degraded
        assert _ids(down) == {found} and down.passages[0].rrf == pytest.approx(1 / 61)

        slow = retriever._DENSE.replace(
            "upper_inf(system_range)", "upper_inf(system_range) AND pg_sleep(2) IS NOT NULL"
        )
        monkeypatch.setattr(retriever, "_DENSE", slow)
        late = await _retrieve(session, world.a, RETRIEVAL_TIMEOUT_MS="300")
        assert late.degraded and late.passages[0].retrieval_degraded
        assert late.top_similarity is None
        assert _ids(late) == {found} and late.passages[0].rrf == pytest.approx(1 / 61)
        await _assert_untouched(session, world.a)


async def test_or_words_without_vector(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = await _chunk(conn, world.a, "custody rules", axis=None)
    down = FakeEmbedder(fail=True)
    async with _as_app(world, world.a) as session:
        # Any word matches, and operators in the question stay plain text.
        for query in ("custody zebra", '-custody "rule'):
            result = await _retrieve(session, world.a, query=query, embedder=down)
            assert result.degraded and _ids(result) == {found}, query
        empty = await _retrieve(session, world.a, query="", embedder=down)
        assert _ids(empty) == set()
        # A URL lexeme holds '&': the query only has to run.
        await _retrieve(session, world.a, query="see example.com/a?x=1&y=2", embedder=down)

        # With a vector all words are still needed.
        healthy = await _retrieve(session, world.a, query="custody zebra")
        assert not healthy.degraded and healthy.passages == []
        statement = retriever.statement(2, dense=True)
        assert "websearch_to_tsquery" in statement and "plainto_tsquery" not in statement

        # So do they after a dense timeout. The slow leg needs a row to sleep on.
        await _chunk(conn, world.a, "unrelated words")
        slow = retriever._DENSE.replace(
            "upper_inf(system_range)", "upper_inf(system_range) AND pg_sleep(2) IS NOT NULL"
        )
        monkeypatch.setattr(retriever, "_DENSE", slow)
        late = await _retrieve(session, world.a, query="custody zebra", RETRIEVAL_TIMEOUT_MS="300")
        assert late.degraded and late.passages == []


async def test_other_model_is_full_text_only(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    dense_only = await _chunk(conn, world.a, "unrelated words")
    by_word = await _chunk(conn, world.a, "custody rules", axis=None)
    monkeypatch.setattr(retriever, "log", structlog.get_logger())
    async with _as_app(world, world.a) as session:
        same = await _retrieve(session, world.a)
        assert _ids(same) == {dense_only, by_word} and not same.degraded
        with capture_logs() as logs:
            other = await _retrieve(session, world.a, EMBED_MODEL="text-embedding-3-large")
    assert _ids(other) == {by_word} and other.degraded
    reasons = [e["reason"] for e in logs if e["event"] == "retrieval_degraded"]
    assert reasons == ["embed_model_mismatch"]


async def test_both_legs_time_out(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _chunk(conn, world.a, "custody rules")
    for leg in ("_DENSE", "_FTS"):
        slow = getattr(retriever, leg).replace(
            "upper_inf(system_range)", "upper_inf(system_range) AND pg_sleep(2) IS NOT NULL"
        )
        monkeypatch.setattr(retriever, leg, slow)
    async with _as_app(world, world.a) as session:
        await _set_custom(session)
        with pytest.raises(DBAPIError, match="statement timeout"):
            await _retrieve(session, world.a, RETRIEVAL_TIMEOUT_MS="300")
        await _assert_untouched(session, world.a)


async def test_ef_search_is_set_for_the_dense_leg(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _chunk(conn, world.a, "custody rules")
    # The dense leg finds its row only while the setting has the configured value.
    probe = retriever._DENSE.replace(
        "upper_inf(system_range)",
        "upper_inf(system_range) AND current_setting('hnsw.ef_search', true) = '123'",
    )
    monkeypatch.setattr(retriever, "_DENSE", probe)
    async with _as_app(world, world.a) as session:
        result = await _retrieve(session, world.a, HNSW_EF_SEARCH="123")
    assert [p.rrf for p in result.passages] == pytest.approx([2 / 61])


async def test_other_database_errors_propagate(world: World, conn: asyncpg.Connection) -> None:
    await _chunk(conn, world.a, "custody rules")
    async with _as_app(world, world.a) as session:
        with pytest.raises(DBAPIError):
            await _retrieve(session, world.a, embedder=FakeEmbedder(dim=3))


async def test_database_errors_do_not_carry_the_query(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _chunk(conn, world.a, "custody rules")
    url = _admin_url()
    for name, value in (
        ("DB_HOST", url.host),
        ("DB_PORT", str(url.port)),
        ("DB_NAME", world.database),
        ("DB_USER", "fa_app"),
        ("DB_PASSWORD", password("fa_app")),
    ):
        monkeypatch.setenv(name, str(value))
    sessions = build_engine(Settings(_env_file=None))  # type: ignore[call-arg]
    async with sessions() as session:
        scope_session(session, _principal(world.a))
        with pytest.raises(DBAPIError) as raised:
            # A vector of the wrong size fails the statement that also binds the query.
            await _retrieve(
                session, world.a, query="private client question", embedder=FakeEmbedder(dim=3)
            )
    await sessions.kw["bind"].dispose()
    assert "private client question" not in str(raised.value)


async def test_unknown_guc_is_logged_and_ignored(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = await _chunk(conn, world.a, "custody rules")
    monkeypatch.setattr(retriever, "_ITERATIVE_SCAN_GUC", "no_such_setting")
    monkeypatch.setattr(retriever, "log", structlog.get_logger())
    async with _as_app(world, world.a) as session:
        with capture_logs() as logs:
            result = await _retrieve(session, world.a)
    assert _ids(result) == {found} and not result.degraded
    assert [e["guc"] for e in logs if e["event"] == "retrieval_guc_rejected"] == ["no_such_setting"]


@pytest.mark.parametrize(
    "query", ['"unclosed', "a & | ! <-> (", "?!.,;:", "", "'; DROP TABLE chunks; --", "cus\0tody"]
)
async def test_hostile_query_text(world: World, conn: asyncpg.Connection, query: str) -> None:
    await _chunk(conn, world.a, "custody rules")
    async with _as_app(world, world.a) as session:
        result = await _retrieve(session, world.a, query=query)
    assert not result.degraded and len(result.passages) == 1
