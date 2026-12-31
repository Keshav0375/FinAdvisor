"""Per-tenant monthly budgets on a migrated PostgreSQL, as `fa_app` (E2-T13, arch 09 9.5).

Rows are seeded and read through the superuser connection. A lock or order rule is proved by
holding a row there and waiting for the lock waits in `pg_stat_activity`, never by timing.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
import structlog
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import Settings
from src.db.rls import PUBLIC_TENANT_ID
from src.db.session import build_engine, dispose_engine
from src.llm_gateway.meter import Ledger, cost_usd
from src.llm_gateway.transport import KongTransport
from tests.chat_pipeline.support import FakeRetriever
from tests.integration.rls_support import (
    APP_ROLES,
    World,
    denied,
    password,
    principal,
    session,
    violates_rls,
)
from tests.integration.test_chat import (
    ALPHA,
    BETA,
    PASSAGE_TEXTS,
    Running,
    add_chunk,
    answered,
    build_app,
    client_of,
    closed_port,
    frames,
    of,
    one,
    principal_of,
    set_env,
)
from tests.integration.test_v3_schema import _insert
from tests.llm_gateway.support import FakeLedger
from tests.test_migrations import _admin_url

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

REPO = Path(__file__).resolve().parents[3]
AMOUNT = Decimal("0.015")
HIGH = Decimal(100)


def this_month() -> date:
    return datetime.now(UTC).date().replace(day=1)


def last_month() -> date:
    return (this_month() - timedelta(days=1)).replace(day=1)


def ceil6(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)


def freeze_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The budget's clock: 2031-01-31 23:30 UTC on the first call, 00:30 on 1 February after."""
    seen: list[int] = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            if tz is None:
                return datetime(2031, 2, 1)
            seen.append(1)
            first = datetime(2031, 1, 31, 23, 30, tzinfo=UTC)
            later = datetime(2031, 2, 1, 0, 30, tzinfo=UTC)
            return (first if len(seen) == 1 else later).astimezone(tz)

    monkeypatch.setattr("src.llm_gateway.budget.datetime", Clock)


# ---------------------------------------------------------------------------
# The budget as the app runs it, and the rows it leaves
# ---------------------------------------------------------------------------


def app_settings(database: str, **update: Any) -> Settings:
    url = _admin_url()
    fields = {
        "db_host": url.host,
        "db_port": url.port,
        "db_name": database,
        "db_user": "fa_app",
        "db_password": SecretStr(password("fa_app")),
        **update,
    }
    return Settings(_env_file=None).model_copy(update=fields)  # type: ignore[call-arg]


@dataclasses.dataclass
class Store:
    budget: Any  # TenantBudget
    transport: KongTransport
    settings: Settings
    sessions: async_sessionmaker[AsyncSession]


def usage_reply(_: httpx.Request) -> httpx.Response:
    usage = {"prompt_tokens": 100, "completion_tokens": 20}
    return httpx.Response(200, json={"usage": usage})


@contextlib.asynccontextmanager
async def store_on(
    database: str,
    handler: Callable[[httpx.Request], Any] = usage_reply,
    ledger: Any = None,
) -> AsyncIterator[Store]:
    """A real `TenantBudget` and transport as `fa_app`; the ledger is real unless given."""
    from src.llm_gateway.budget import TenantBudget  # here, so the file collects before it exists

    settings = app_settings(database)
    sessions = build_engine(settings)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            transport = KongTransport(settings, http, ledger or Ledger(sessions))
            yield Store(TenantBudget(sessions, transport), transport, settings, sessions)
    finally:
        await dispose_engine(sessions)


async def new_tenant(
    conn: asyncpg.Connection,
    limit: Decimal | None = HIGH,
    tenant: uuid.UUID | None = None,
    kind: str = "firm",
) -> uuid.UUID:
    tenant = tenant or uuid.uuid4()
    await _insert(conn, "tenants", {"id": tenant, "slug": tenant.hex, "kind": kind})
    if limit is not None:
        await set_limit(conn, tenant, limit)
    return tenant


async def set_limit(conn: asyncpg.Connection, tenant: uuid.UUID, limit: Decimal) -> None:
    await conn.execute("UPDATE tenants SET monthly_budget_usd = $2 WHERE id = $1", tenant, limit)


async def used(conn: asyncpg.Connection, tenant: uuid.UUID, month: date) -> Decimal | None:
    query = "SELECT used_usd FROM tenant_budget WHERE tenant_id = $1 AND month = $2"
    return await conn.fetchval(query, tenant, month)


async def set_used(
    conn: asyncpg.Connection, tenant: uuid.UUID, month: date, value: Decimal
) -> None:
    await conn.execute(
        "INSERT INTO tenant_budget (tenant_id, month, used_usd) VALUES ($1, $2, $3) "
        "ON CONFLICT (tenant_id, month) DO UPDATE SET used_usd = excluded.used_usd",
        tenant,
        month,
        value,
    )


async def reservation(conn: asyncpg.Connection, turn: uuid.UUID) -> asyncpg.Record | None:
    return await conn.fetchrow("SELECT * FROM budget_reservation WHERE turn_id = $1", turn)


async def amount_of(conn: asyncpg.Connection, turn: uuid.UUID) -> Decimal | None:
    row = await reservation(conn, turn)
    return None if row is None else row["amount_usd"]


async def add_ledger(
    conn: asyncpg.Connection,
    tenant: uuid.UUID | None,
    turn: uuid.UUID | None,
    cost: str,
    month: date | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO llm_ledger (id, provider, model, tokens_in, tokens_out, cost_usd, "
        "tenant_id, turn_id, month) VALUES ($1, 'openai', 'gpt-6-luna', 1, 0, $2, $3, $4, $5)",
        uuid.uuid4(),
        Decimal(cost),
        tenant,
        turn,
        month or this_month(),
    )


async def rows_of(conn: asyncpg.Connection, turn: uuid.UUID) -> list[asyncpg.Record]:
    return await conn.fetch("SELECT * FROM llm_ledger WHERE turn_id = $1 ORDER BY ts", turn)


async def estimates(conn: asyncpg.Connection, tenant: uuid.UUID) -> list[asyncpg.Record]:
    query = "SELECT * FROM llm_ledger WHERE tenant_id = $1 AND model = 'estimated' ORDER BY ts"
    return await conn.fetch(query, tenant)


async def reserve(store: Store, tenant: uuid.UUID, amount: Decimal = AMOUNT) -> uuid.UUID:
    turn = uuid.uuid4()
    assert await store.budget.reserve(tenant, turn, amount) is not None
    return turn


async def move_to_last_month(conn: asyncpg.Connection, turn: uuid.UUID) -> None:
    """The reservation, its ledger rows and its amount move from this month to last month."""
    async with conn.transaction():
        row = await reservation(conn, turn)
        assert row is not None
        tenant, amount = row["tenant_id"], row["amount_usd"]
        await conn.execute(
            "UPDATE budget_reservation SET month = $2 WHERE turn_id = $1", turn, last_month()
        )
        await conn.execute(
            "UPDATE llm_ledger SET month = $3 WHERE turn_id = $1 AND tenant_id = $2",
            turn,
            tenant,
            last_month(),
        )
        await conn.execute(
            "UPDATE tenant_budget SET used_usd = used_usd - $3 WHERE tenant_id = $1 AND month = $2",
            tenant,
            this_month(),
            amount,
        )
        await conn.execute(
            "INSERT INTO tenant_budget AS b (tenant_id, month, used_usd) VALUES ($1, $2, $3) "
            "ON CONFLICT (tenant_id, month) DO UPDATE SET used_usd = b.used_usd + $3",
            tenant,
            last_month(),
            amount,
        )


async def age(conn: asyncpg.Connection, turn: uuid.UUID, interval: str) -> None:
    await conn.execute(
        f"UPDATE budget_reservation SET created_at = now() - interval '{interval}' "
        "WHERE turn_id = $1",
        turn,
    )


@pytest.fixture
async def watch(database: str) -> AsyncIterator[asyncpg.Connection]:
    """A second admin connection, outside any transaction, to see who waits."""
    url = _admin_url()
    connection = await asyncpg.connect(
        host=url.host, port=url.port, user=url.username, password=url.password, database=database
    )
    yield connection
    await connection.close()


async def blocked(watch: asyncpg.Connection, count: int) -> None:
    query = (
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with asyncio.timeout(5):
        while await watch.fetchval(query) < count:
            await asyncio.sleep(0.02)


async def hold_month(conn: asyncpg.Connection, tenant: uuid.UUID, month: date) -> None:
    """Inside the caller's open transaction: lock that budget row."""
    rows = await conn.fetch(
        "SELECT used_usd FROM tenant_budget WHERE tenant_id = $1 AND month = $2 FOR UPDATE",
        tenant,
        month,
    )
    assert len(rows) == 1


async def free(conn: asyncpg.Connection, turn: uuid.UUID) -> None:
    """Nobody else has updated, deleted or locked the reservation."""
    rows = await conn.fetch(
        "SELECT 1 FROM budget_reservation WHERE turn_id = $1 FOR UPDATE NOWAIT", turn
    )
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# reserve and top_up
# ---------------------------------------------------------------------------


async def test_first_turn_of_new_month(
    database: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await new_tenant(conn)
    async with store_on(database) as store:
        await set_used(conn, tenant, last_month(), Decimal(1))
        turn = uuid.uuid4()
        got = await store.budget.reserve(tenant, turn, Decimal("0.001"))

        assert got is not None and got.month == this_month()
        assert await used(conn, tenant, this_month()) == Decimal("0.015")
        row = await reservation(conn, turn)
        assert row is not None
        assert (row["tenant_id"], row["month"], row["amount_usd"]) == (
            tenant,
            this_month(),
            Decimal("0.015"),
        )

        second = await reserve(store, tenant, Decimal("0.0200004"))
        assert await amount_of(conn, second) == Decimal("0.020001")
        assert await used(conn, tenant, this_month()) == Decimal("0.035001")
        assert await used(conn, tenant, last_month()) == Decimal(1)

        # The month is the UTC month, read once.
        fresh = await new_tenant(conn)
        turn = uuid.uuid4()
        structlog.contextvars.clear_contextvars()
        freeze_clock(monkeypatch)
        got = await store.budget.reserve(fresh, turn, AMOUNT)
        bound = structlog.contextvars.get_contextvars()
        structlog.contextvars.clear_contextvars()

        january = date(2031, 1, 1)
        assert got is not None and got.month == january
        row = await reservation(conn, turn)
        assert row is not None and row["month"] == january
        assert await used(conn, fresh, january) == Decimal("0.015")
        assert bound.get("tenant_id") == str(fresh)
        assert bound.get("turn_id") == str(turn)
        assert bound.get("budget_month") == "2031-01-01"


async def test_parallel_reserves(
    database: str, conn: asyncpg.Connection, watch: asyncpg.Connection
) -> None:
    tenant = await new_tenant(conn, Decimal("0.045"))
    await set_used(conn, tenant, this_month(), Decimal(0))
    await set_used(conn, tenant, last_month(), Decimal(0))  # it has room

    async with store_on(database) as store:
        async with asyncio.timeout(30):
            async with conn.transaction():
                await hold_month(conn, tenant, this_month())
                tasks = [
                    asyncio.create_task(store.budget.reserve(tenant, uuid.uuid4(), AMOUNT))
                    for _ in range(20)
                ]
                await blocked(watch, 4)
            results = await asyncio.gather(*tasks)

    assert sum(r is not None for r in results) == 3
    assert sum(r is None for r in results) == 17
    assert await used(conn, tenant, this_month()) == Decimal("0.045")
    assert await conn.fetchval("SELECT count(*) FROM budget_reservation") == 3


async def test_top_up(database: str, conn: asyncpg.Connection, watch: asyncpg.Connection) -> None:
    # A rich `public` row: the limit read must be the tenant's own.
    await new_tenant(conn, HIGH, PUBLIC_TENANT_ID, "public")
    tenant = await new_tenant(conn, Decimal("0.040"))
    this, last = this_month(), last_month()

    async with store_on(database) as store:
        top_up = store.budget.top_up
        x = await reserve(store, tenant)
        y = await reserve(store, tenant)

        assert await top_up(tenant, y, Decimal("0.010001")) is False
        assert (await amount_of(conn, x), await amount_of(conn, y)) == (AMOUNT, AMOUNT)
        assert await used(conn, tenant, this) == Decimal("0.030")

        assert await top_up(tenant, y, Decimal("0.010")) is True
        assert await amount_of(conn, y) == Decimal("0.025")
        assert await amount_of(conn, x) == AMOUNT
        assert await used(conn, tenant, this) == Decimal("0.040")

        await set_limit(conn, tenant, Decimal(1))
        assert await top_up(tenant, y, Decimal("0.0000004")) is True
        assert await amount_of(conn, y) == Decimal("0.025001")
        assert await used(conn, tenant, this) == Decimal("0.040001")

        assert await top_up(tenant, uuid.uuid4(), Decimal("0.01")) is False

        # A reservation of last month is checked and charged there.
        await move_to_last_month(conn, y)
        assert await used(conn, tenant, this) == AMOUNT
        assert await used(conn, tenant, last) == Decimal("0.025001")
        await set_used(conn, tenant, this, Decimal(1))
        assert await top_up(tenant, y, Decimal("0.01")) is True
        assert await used(conn, tenant, last) == Decimal("0.035001")
        assert await used(conn, tenant, this) == Decimal(1)
        assert await amount_of(conn, x) == AMOUNT

        await set_used(conn, tenant, this, AMOUNT)
        await set_used(conn, tenant, last, Decimal(1))
        assert await top_up(tenant, y, Decimal("0.01")) is False

        # The stored month is locked before the check.
        await set_used(conn, tenant, last, Decimal("0.035001"))
        async with asyncio.timeout(15):
            async with conn.transaction():
                await hold_month(conn, tenant, last)
                await set_used(conn, tenant, last, Decimal(1))
                task = asyncio.create_task(top_up(tenant, y, Decimal("0.01")))
                await blocked(watch, 1)
                await free(conn, y)
            assert await task is False


async def test_dead_turn(
    database: str, conn: asyncpg.Connection, watch: asyncpg.Connection
) -> None:
    this, last = this_month(), last_month()
    async with store_on(database) as store:
        tenant = await new_tenant(conn)
        other = await new_tenant(conn)
        a = await reserve(store, tenant)
        b = await reserve(store, tenant)
        await add_ledger(conn, tenant, a, "0.004")
        await add_ledger(conn, tenant, b, "0.002")
        await add_ledger(conn, other, a, "1")
        await move_to_last_month(conn, a)
        await age(conn, a, "5 minutes 1 second")
        await age(conn, b, "4 minutes 30 seconds")

        await reserve(store, tenant)  # turn C

        assert await reservation(conn, a) is None
        assert await amount_of(conn, b) == AMOUNT
        [row] = await estimates(conn, tenant)
        columns = ("turn_id", "tenant_id", "month", "cost_usd", "provider", "model")
        assert tuple(row[c] for c in columns) == (
            a,
            tenant,
            last,
            Decimal("0.011"),
            "openai",
            "estimated",
        )
        assert (row["tokens_in"], row["tokens_out"], row["estimated"]) == (0, 0, True)
        assert row["request_id"] is None
        assert await used(conn, tenant, last) == Decimal("0.015")
        assert await used(conn, tenant, this) == Decimal("0.030")

        await store.budget.settle(tenant, a)  # too late: nothing changes
        assert await used(conn, tenant, last) == Decimal("0.015")
        assert await used(conn, tenant, this) == Decimal("0.030")
        assert await conn.fetchval("SELECT count(*) FROM budget_reservation") == 2
        assert len(await estimates(conn, tenant)) == 1

        # Each dead turn closes in its own transaction, before the limit check.
        d = await new_tenant(conn, Decimal("0.040"))
        d1 = await reserve(store, d)
        d2 = await reserve(store, d)
        await add_ledger(conn, d, d2, "0.030")
        await move_to_last_month(conn, d1)
        await age(conn, d1, "7 minutes")
        await age(conn, d2, "6 minutes")

        async with asyncio.timeout(20):
            async with conn.transaction():
                await hold_month(conn, d, this)
                task = asyncio.create_task(store.budget.reserve(d, uuid.uuid4(), AMOUNT))
                gone = "SELECT count(*) FROM budget_reservation WHERE turn_id = $1"
                async with asyncio.timeout(5):
                    while await watch.fetchval(gone, d1):
                        await asyncio.sleep(0.02)
                await blocked(watch, 1)
                rows = await conn.fetch(
                    "SELECT 1 FROM tenant_budget WHERE tenant_id = $1 AND month = $2 "
                    "FOR UPDATE NOWAIT",
                    d,
                    last,
                )
                assert len(rows) == 1
            assert await task is None

        assert [r["turn_id"] for r in await estimates(conn, d)] == [d1]
        assert await used(conn, d, this) == Decimal("0.030")
        assert await used(conn, d, last) == Decimal("0.015")


# ---------------------------------------------------------------------------
# settle
# ---------------------------------------------------------------------------


async def test_settle_twice(database: str, conn: asyncpg.Connection) -> None:
    this, last = this_month(), last_month()
    tenant = await new_tenant(conn)
    other = await new_tenant(conn)
    async with store_on(database) as store:
        x = await reserve(store, tenant)
        late = await reserve(store, tenant, Decimal("0.020"))
        await add_ledger(conn, tenant, x, "0.001")
        await add_ledger(conn, tenant, late, "0.004")
        await add_ledger(conn, other, late, "1")
        await move_to_last_month(conn, late)

        for _ in range(2):
            await store.budget.settle(tenant, late)
            assert await used(conn, tenant, last) == Decimal("0.004")
            assert await used(conn, tenant, this) == AMOUNT
            assert await amount_of(conn, x) == AMOUNT
            assert await reservation(conn, late) is None
            assert await estimates(conn, tenant) == []


async def test_settle_failed_append(database: str, conn: asyncpg.Connection) -> None:
    tenant = await new_tenant(conn)
    async with store_on(database, ledger=FakeLedger(error=RuntimeError("down"))) as store:
        turn = await reserve(store, tenant)
        body = {"model": store.settings.aux_model, "max_completion_tokens": 100, "messages": []}
        await store.transport.post_json("aux", body, 1.0, tenant_id=tenant, turn_id=turn)
        await store.budget.settle(tenant, turn)

        [row] = await estimates(conn, tenant)
        assert (row["turn_id"], row["cost_usd"]) == (turn, AMOUNT)
        assert await used(conn, tenant, this_month()) == AMOUNT

        # Real rows above the amount count in full.
        second = await reserve(store, tenant)
        await add_ledger(conn, tenant, second, "0.030")
        await store.budget.settle(tenant, second)
        assert await used(conn, tenant, this_month()) == AMOUNT + Decimal("0.030")
        assert len(await estimates(conn, tenant)) == 1


async def test_settle_waits_for_pending_write(
    database: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    class Gated(Ledger):
        async def append(self, *args: Any, **row: Any) -> None:
            await gate.wait()
            await super().append(*args, **row)

    tenant = await new_tenant(conn)
    sessions = build_engine(app_settings(database))
    try:
        async with store_on(database, ledger=Gated(sessions)) as store:
            turn = await reserve(store, tenant)
            model = store.settings.aux_model
            body = {"model": model, "max_completion_tokens": 100, "messages": []}
            await store.transport.post_json("aux", body, 1.0)  # ids from the reserve
            assert await rows_of(conn, turn) == []

            monkeypatch.setattr("src.llm_gateway.budget.SETTLE_DRAIN_S", 5.0)
            asyncio.get_running_loop().call_later(0.5, gate.set)
            await store.budget.settle(tenant, turn)
            await store.transport.drain(limit_s=5.0)
    finally:
        await dispose_engine(sessions)

    [row] = await rows_of(conn, turn)
    assert row["estimated"] is False
    assert await used(conn, tenant, this_month()) == ceil6(row["cost_usd"])


async def test_unreached_and_429_cost_zero(database: str, conn: asyncpg.Connection) -> None:
    def unreached(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    tenant = await new_tenant(conn)
    for handler in (unreached, lambda _: httpx.Response(429)):
        async with store_on(database, handler) as store:
            turn = await reserve(store, tenant)
            with pytest.raises(httpx.HTTPError):
                await store.transport.post_json("aux", {"model": store.settings.aux_model}, 1.0)
            await store.budget.settle(tenant, turn)

        assert await conn.fetchval("SELECT count(*) FROM llm_ledger") == 0
        assert await used(conn, tenant, this_month()) == 0
        assert await reservation(conn, turn) is None


async def test_settle_usage_missing(database: str, conn: asyncpg.Connection) -> None:
    from src.retrieval.rerank import rerank_body

    sent: list[int] = []
    current: list[Callable[[httpx.Request], httpx.Response]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(len(request.content))
        return current[0](request)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def unreached(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def status(code: int, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
        return lambda _: httpx.Response(code, headers=headers)

    tenant = await new_tenant(conn)
    this = this_month()
    async with store_on(database, handler) as store:

        async def turn_with(body: dict[str, Any], row: str | None = None) -> uuid.UUID:
            turn = await reserve(store, tenant)
            if row is not None:
                await add_ledger(conn, tenant, turn, row)
            with pytest.raises(httpx.HTTPError):
                await store.transport.post_json("aux", body, 1.0)
            await store.budget.settle(tenant, turn)
            return turn

        body = rerank_body("q", ["doc"], store.settings)
        current[:] = [timeout]
        turn = await turn_with(body)

        out = body["max_completion_tokens"]
        bound = cost_usd("openai", body["model"], sent[0], 0, sent[0], out)
        assert bound < AMOUNT
        [row] = await estimates(conn, tenant)
        assert (row["turn_id"], row["cost_usd"]) == (turn, bound)
        first = ceil6(bound)
        assert await used(conn, tenant, this) == first
        assert store.transport.missing_usd(turn) == 0  # forgotten after the settle

        # The estimate is never above what is left of the amount.
        capped = await turn_with({**body, "max_completion_tokens": 100_000}, row="0.005")
        assert [r["cost_usd"] for r in await estimates(conn, tenant) if r["turn_id"] == capped] == [
            Decimal("0.010")
        ]
        assert await used(conn, tenant, this) == first + AMOUNT

        unbilled = [
            unreached,
            status(401),
            status(404),
            status(429),
            status(502, server="awselb/2.0"),
            status(503, server="awselb/2.0"),
            status(504, server="awselb/2.0"),
            status(429, via="kong/3.9.5"),  # the provider's own 429
        ]
        for case in unbilled:
            current[:] = [case]
            turn = await turn_with(body)
            assert await rows_of(conn, turn) == []
            assert await used(conn, tenant, this) == first + AMOUNT


async def test_default_budget_zero(database: str, conn: asyncpg.Connection) -> None:
    await new_tenant(conn, HIGH, PUBLIC_TENANT_ID, "public")
    tenant = await new_tenant(conn, limit=None)
    query = "SELECT monthly_budget_usd FROM tenants WHERE id = $1"
    assert await conn.fetchval(query, tenant) == 0

    async with store_on(database) as store:
        assert await store.budget.reserve(tenant, uuid.uuid4(), AMOUNT) is None

    assert await conn.fetchval("SELECT count(*) FROM budget_reservation") == 0
    assert not await used(conn, tenant, this_month())


async def test_small_cost_rounds_up(database: str, conn: asyncpg.Connection) -> None:
    from src.llm_gateway.budget import recompute

    tenant = await new_tenant(conn)
    async with store_on(database) as store:
        turn = await reserve(store, tenant)
        await add_ledger(conn, tenant, turn, "0.0000002")
        await add_ledger(conn, tenant, turn, "0.0000002")
        await store.budget.settle(tenant, turn)
        assert await used(conn, tenant, this_month()) == Decimal("0.000001")

        await add_ledger(conn, tenant, None, "0.0000004")
        await add_ledger(conn, tenant, None, "0.0000004")
        await recompute(store.sessions, tenant, this_month())
        assert await used(conn, tenant, this_month()) == Decimal("0.000003")


async def test_reserve_against_settle(
    database: str, conn: asyncpg.Connection, watch: asyncpg.Connection
) -> None:
    tenant = await new_tenant(conn)
    this = this_month()
    await set_used(conn, tenant, this, Decimal(0))
    turn = uuid.uuid4()

    async with store_on(database) as store:
        async with asyncio.timeout(20):
            async with conn.transaction():
                await hold_month(conn, tenant, this)
                reserving = asyncio.create_task(store.budget.reserve(tenant, turn, AMOUNT))
                await blocked(watch, 1)  # it holds the turn lock and waits for the month
                settling = asyncio.create_task(store.budget.settle(tenant, turn))
                await blocked(watch, 2)
            await reserving
            await settling

        assert await reservation(conn, turn) is None
        assert await used(conn, tenant, this) == 0

        await add_ledger(conn, tenant, turn, "0.001")
        assert await store.budget.reserve(tenant, turn, AMOUNT) is None
        assert await used(conn, tenant, this) == 0


FAIL_AT_COMMIT = """
CREATE FUNCTION zz_refuse() RETURNS trigger LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'commit refused'; END $$;
CREATE CONSTRAINT TRIGGER zz_refuse AFTER DELETE ON budget_reservation
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION zz_refuse();
"""


async def test_settle_cancelled(
    database: str,
    conn: asyncpg.Connection,
    watch: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = await new_tenant(conn)
    this, last = this_month(), last_month()

    async with store_on(database, ledger=FakeLedger(error=RuntimeError("down"))) as store:
        turn = await reserve(store, tenant)
        body = {"model": store.settings.aux_model, "max_completion_tokens": 100, "messages": []}
        await store.transport.post_json("aux", body, 1.0, turn_id=turn)
        await move_to_last_month(conn, turn)

        async def unchanged() -> None:
            assert await amount_of(conn, turn) == AMOUNT
            assert await used(conn, tenant, last) == AMOUNT
            assert await used(conn, tenant, this) == 0
            assert await estimates(conn, tenant) == []

        async with asyncio.timeout(20):
            async with conn.transaction():
                await hold_month(conn, tenant, last)
                task = asyncio.create_task(store.budget.settle(tenant, turn))
                await blocked(watch, 1)
                await free(conn, turn)  # the month row is locked before the reservation
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        await unchanged()

        # A statement fails: one transaction, so nothing of it stays.
        with monkeypatch.context() as patch:
            patch.setattr("src.llm_gateway.budget._SETTLE", text("SELECT 1/0"))
            with pytest.raises(DBAPIError):
                await store.budget.settle(tenant, turn)
        await unchanged()

        # COMMIT fails.
        await conn.execute(FAIL_AT_COMMIT)
        try:
            with pytest.raises(DBAPIError):
                await store.budget.settle(tenant, turn)
            await unchanged()
        finally:
            await conn.execute(
                "DROP TRIGGER zz_refuse ON budget_reservation; DROP FUNCTION zz_refuse()"
            )

        await store.budget.settle(tenant, turn)

    [row] = await estimates(conn, tenant)
    assert (row["turn_id"], row["cost_usd"], row["month"]) == (turn, AMOUNT, last)
    assert await reservation(conn, turn) is None
    assert await used(conn, tenant, last) == AMOUNT
    assert await used(conn, tenant, this) == 0


# ---------------------------------------------------------------------------
# The running app
# ---------------------------------------------------------------------------


class Kong:
    """Answers the three routes a live turn calls and counts the requests."""

    def __init__(self) -> None:
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        route = request.url.path.rsplit("/", 1)[-1]
        self.requests.append(route)
        if route == "embeddings":
            data = [{"index": 0, "embedding": [0.0] * 1024}]
            return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 10}})
        if route == "answer":
            return answered(ALPHA, BETA)
        user = json.loads(json.loads(request.content)["messages"][1]["content"])
        scores = [{"id": c["id"], "score": 99 if c["id"] == 0 else 10} for c in user["candidates"]]
        message = {"content": json.dumps({"scores": scores})}
        usage = {"prompt_tokens": 100, "completion_tokens": 20}
        choice = {"message": message, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice], "usage": usage})


@contextlib.asynccontextmanager
async def live_app(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch, kong: Kong
) -> AsyncIterator[Running]:
    """The app's own lifespan: budget, transport, ledger, embedder and reranker are real.

    Only the retriever is replaced; it returns each tenant's six passages and embeds for real.
    """
    from src.main import lifespan

    passages = {}
    for ids in (world.a, world.b):
        await conn.execute("UPDATE tenants SET llm_egress_ack = true WHERE id = $1", ids["tenant"])
        texts = PASSAGE_TEXTS + tuple((f"9.{n}", f"Filler passage {n}.") for n in range(3))
        passages[ids["tenant"]] = [
            (await add_chunk(conn, ids, path, content))[0] for path, content in texts
        ]

    set_env(world, monkeypatch)
    monkeypatch.setattr(
        "src.main.build_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(kong)),
    )
    app, who = build_app(world)

    class PerTenant:
        def __call__(self, db: Any, embedder: Any) -> Any:
            return FakeRetriever(passages[who[0].tenant_id])(db, embedder)

    async with lifespan(app):
        app.state.chat = dataclasses.replace(app.state.chat, make_retriever=PerTenant())
        async with client_of(app) as client:
            run = Running(app, client, who, [])
            try:
                yield run
            finally:
                await run.finish()


async def test_chat_over_budget(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = world.a["tenant"], world.b["tenant"]
    this = this_month()
    await set_limit(conn, a, Decimal(1))
    await set_used(conn, a, this, Decimal(1))
    await set_limit(conn, b, Decimal(4))
    kong = Kong()

    async with live_app(world, conn, monkeypatch, kong) as run:
        events = frames(await run.post("over"))
        assert one(events, "degraded") == {"reason": "retrieval_only"}
        assert of(events, "delta")
        assert of(events, "done") == [{"finish_reason": "retrieval_only"}]
        assert kong.requests == []

        run.who[0] = principal_of(world.b)
        events = frames(await run.post("live"))
        assert of(events, "degraded") == []
        assert of(events, "done") == [{"finish_reason": "stop"}]
        turn = uuid.UUID(one(events, "meta")["turn_id"])
        await run.app.state.chat.gateway._transport.drain(limit_s=5.0)

    assert sorted(kong.requests) == ["answer", "aux", "embeddings"]
    rows = await rows_of(conn, turn)
    found = {(r["model"], r["tenant_id"], r["month"]) for r in rows}
    assert ("text-embedding-3-small", b, this) in found
    assert ("gpt-6-luna", b, this) in found


async def test_reserve_db_error(
    world: World, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.llm_gateway.budget import TenantBudget

    tenant = world.a["tenant"]
    await set_limit(conn, tenant, HIGH)
    kong = Kong()

    async with live_app(world, conn, monkeypatch, kong) as run:
        # Only the budget's database is dead; the rest of the turn is real.
        dead = build_engine(app_settings(world.database, db_port=closed_port()))
        transport = run.app.state.chat.gateway._transport
        budget = TenantBudget(dead, transport)
        run.app.state.chat = dataclasses.replace(run.app.state.chat, budget=budget)
        try:
            assert await budget.reserve(tenant, uuid.uuid4(), AMOUNT) is None
            assert await budget.top_up(tenant, uuid.uuid4(), AMOUNT) is False
            events = frames(await run.post("dead"))
        finally:
            await dispose_engine(dead)

    assert one(events, "degraded") == {"reason": "retrieval_only"}
    assert of(events, "done") == [{"finish_reason": "retrieval_only"}]
    assert kong.requests == []


# ---------------------------------------------------------------------------
# Grants, RLS and the removed global stop
# ---------------------------------------------------------------------------

MONTH = date(2026, 1, 1)
INSERT_BUDGET = "INSERT INTO tenant_budget (tenant_id, month) VALUES ($1, $2)"
INSERT_HOLD = (
    "INSERT INTO budget_reservation (turn_id, tenant_id, month, amount_usd) "
    "VALUES (gen_random_uuid(), $1, $2, 0.015)"
)
INSERT_LEDGER = (
    "INSERT INTO llm_ledger (id, provider, model, tokens_in, tokens_out, cost_usd, tenant_id, "
    "month) VALUES (gen_random_uuid(), 'openai', 'm', 1, 1, 0.001, $1, '2026-01-01')"
)


async def test_budget_grants_and_rls(world: World, conn: asyncpg.Connection) -> None:
    a, b, ev = world.a["tenant"], world.b["tenant"], world.eval["tenant"]

    # `world` holds one budget row (January) and one reservation for each tenant.
    async def closed_to(db: asyncpg.Connection, other: uuid.UUID) -> None:
        for table in ("tenant_budget", "budget_reservation"):
            count = f"SELECT count(*) FROM {table} WHERE tenant_id = $1"
            assert await db.fetchval(count, other) == 0, table
        update = "UPDATE tenant_budget SET used_usd = 9 WHERE tenant_id = $1"
        assert await db.execute(update, other) == "UPDATE 0"
        update = "UPDATE budget_reservation SET amount_usd = 9 WHERE tenant_id = $1"
        assert await db.execute(update, other) == "UPDATE 0"
        delete = "DELETE FROM budget_reservation WHERE tenant_id = $1"
        assert await db.execute(delete, other) == "DELETE 0"
        await violates_rls(db, INSERT_BUDGET, other, date(2027, 1, 1))
        await violates_rls(db, INSERT_HOLD, other, MONTH)

    for role in APP_ROLES:
        own, other = (ev, a) if role == "fa_eval" else (a, b)
        async with session(world.database, role) as db, principal(db, own):
            await closed_to(db, other)
            await db.execute(INSERT_BUDGET, own, date(2027, 2, 1))
            await db.execute(INSERT_HOLD, own, MONTH)
            assert await db.execute("UPDATE tenant_budget SET used_usd = 1") == "UPDATE 2"
            assert await db.execute("DELETE FROM budget_reservation") == "DELETE 2"
            limit = "SELECT monthly_budget_usd FROM tenants WHERE id = $1"
            assert await db.fetchval(limit, own) == 0
            await denied(db, "UPDATE tenants SET monthly_budget_usd = 100")
            await denied(db, "DELETE FROM tenant_budget")
            if role == "fa_worker":
                await db.execute(INSERT_LEDGER, own)
            if role == "fa_eval":
                await db.execute(INSERT_LEDGER, ev)
                await violates_rls(db, INSERT_LEDGER, a)
                await violates_rls(db, INSERT_LEDGER, None)
        # Put back what this role deleted.
        await conn.execute(INSERT_HOLD, own, MONTH)
        await conn.execute("DELETE FROM tenant_budget WHERE month = '2027-02-01'")

    # `fa_eval` is pinned to the eval tenant whatever app.tenant_id says.
    async with session(world.database, "fa_eval") as db, principal(db, a):
        await closed_to(db, a)


def test_no_global_stop() -> None:
    files = [REPO / ".env.example", REPO / "docker-compose.yml"]
    files += sorted((REPO / "backend" / "src").rglob("*.py"))
    assert len(files) > 10
    name = "LLM_MONTHLY_" + "HARD_STOP_USD"
    assert [str(f) for f in files if name in f.read_text(encoding="utf-8")] == []
