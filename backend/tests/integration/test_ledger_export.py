"""Ledger export, import and month-to-date check: PostgreSQL and moto S3 (E2-T13).

The commands run through `ledger_export.main`, in a thread of their own, so each exit code is the
one a shell would see.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import asyncpg
import boto3
import httpx
import pytest
from moto import mock_aws
from sqlalchemy import text

from src.db.rls import EVAL_TENANT_ID, PUBLIC_TENANT_ID
from src.db.session import build_engine, dispose_engine
from src.llm_gateway.meter import Ledger
from src.llm_gateway.transport import KongTransport
from tests.integration.rls_support import password
from tests.integration.test_budget import (
    AMOUNT,
    add_ledger,
    app_settings,
    blocked,
    freeze_clock,
    hold_month,
    last_month,
    new_tenant,
    set_used,
    this_month,
    used,
    watch,  # noqa: F401  (fixture)
)
from tests.test_migrations import _admin_url, _migrate

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

BUCKET = "unit-persist-bucket"
KEYS = [
    "id",
    "ts",
    "tenant_id",
    "turn_id",
    "month",
    "estimated",
    "provider",
    "model",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "request_id",
]
A = uuid.UUID(int=1)


@pytest.fixture(autouse=True)
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key, value in (
        ("AWS_ACCESS_KEY_ID", "testing"),
        ("AWS_SECRET_ACCESS_KEY", "testing"),
        ("AWS_DEFAULT_REGION", "us-east-1"),
        ("PERSIST_BUCKET", BUCKET),
    ):
        monkeypatch.setenv(key, value)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield


@pytest.fixture
def target(new_database: Callable[[], str]) -> str:
    name = new_database()
    migrated = _migrate(name)
    assert migrated.returncode == 0, migrated.stdout + migrated.stderr
    return name


async def admin(database: str) -> asyncpg.Connection:
    url = _admin_url()
    return await asyncpg.connect(
        host=url.host, port=url.port, user=url.username, password=url.password, database=database
    )


@pytest.fixture
async def other(target: str) -> AsyncIterator[asyncpg.Connection]:
    """The admin connection to the second database."""
    connection = await admin(target)
    yield connection
    await connection.close()


def use(monkeypatch: pytest.MonkeyPatch, database: str) -> None:
    url = _admin_url()
    for name, value in (
        ("DB_HOST", str(url.host)),
        ("DB_PORT", str(url.port or 5432)),
        ("DB_NAME", database),
        ("DB_USER", "fa_app"),
        ("DB_PASSWORD", password("fa_app")),
    ):
        monkeypatch.setenv(name, value)


async def cli(command: str, key: str | None = None, *extra: str) -> int:
    from src.llm_gateway import ledger_export  # here, so the file collects before it exists

    argv = [command, *([] if key is None else ["--key", key]), *extra]
    return await asyncio.to_thread(ledger_export.main, argv)


def read(key: str) -> bytes:
    return boto3.client("s3").get_object(Bucket=BUCKET, Key=key)["Body"].read()


def write(key: str, data: bytes) -> None:
    boto3.client("s3").put_object(Bucket=BUCKET, Key=key, Body=data)


def parse(data: bytes) -> dict[str, dict[str, Any]]:
    rows = [json.loads(line) for line in data.splitlines()]
    assert len({r["id"] for r in rows}) == len(rows), "an id twice"
    return {r["id"]: r for r in rows}


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def fields(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "ts": stamp(datetime.now(UTC)),
        "tenant_id": str(A),
        "turn_id": None,
        "month": this_month().isoformat(),
        "estimated": False,
        "provider": "openai",
        "model": "gpt-6-luna",
        "tokens_in": 1,
        "tokens_out": 0,
        "cost_usd": "0.001",
        "request_id": None,
    }
    for name, value in over.items():
        row[name] = str(value) if isinstance(value, uuid.UUID) else value
    return row


def line(**over: Any) -> bytes:
    return (json.dumps(fields(**over), separators=(",", ":")) + "\n").encode()


def synthetic_id(turn: uuid.UUID) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, str(turn)))


def synthetic(tenant: uuid.UUID, turn: uuid.UUID, cost: str, **over: Any) -> dict[str, Any]:
    return fields(
        id=synthetic_id(turn),
        tenant_id=tenant,
        turn_id=turn,
        estimated=True,
        model="estimated",
        tokens_in=0,
        cost_usd=cost,
        **over,
    )


async def ledger_row(
    conn: asyncpg.Connection,
    tenant: uuid.UUID | None,
    turn: uuid.UUID | None,
    cost: str,
    month: date | None = None,
    *,
    row_id: uuid.UUID | str | None = None,
    tokens: tuple[int, int] = (1, 0),
    request_id: str | None = None,
) -> str:
    row_id = uuid.UUID(str(row_id)) if row_id else uuid.uuid4()
    await conn.execute(
        "INSERT INTO llm_ledger (id, provider, model, tokens_in, tokens_out, cost_usd, "
        "request_id, tenant_id, turn_id, month) "
        "VALUES ($1, 'openai', 'gpt-6-luna', $2, $3, $4, $5, $6, $7, $8)",
        row_id,
        *tokens,
        Decimal(cost),
        request_id,
        tenant,
        turn,
        month or this_month(),
    )
    return str(row_id)


async def hold(
    conn: asyncpg.Connection,
    tenant: uuid.UUID,
    amount: str = "0.015",
    month: date | None = None,
    turn: uuid.UUID | None = None,
) -> uuid.UUID:
    turn = turn or uuid.uuid4()
    await conn.execute(
        "INSERT INTO budget_reservation (turn_id, tenant_id, month, amount_usd) "
        "VALUES ($1, $2, $3, $4)",
        turn,
        tenant,
        month or this_month(),
        Decimal(amount),
    )
    return turn


async def ledger_ids(conn: asyncpg.Connection, month: date | None = None) -> set[str]:
    rows = await conn.fetch("SELECT id FROM llm_ledger WHERE $1::date IS NULL OR month = $1", month)
    return {str(r["id"]) for r in rows}


async def settle(database: str, tenant: uuid.UUID, turn: uuid.UUID) -> None:
    from src.llm_gateway.budget import TenantBudget

    settings = app_settings(database)
    sessions = build_engine(settings)
    try:
        async with httpx.AsyncClient() as http:  # nothing is sent
            transport = KongTransport(settings, http, Ledger(sessions))
            await TenantBudget(sessions, transport).settle(tenant, turn)
    finally:
        await dispose_engine(sessions)


async def test_roundtrip_keeps_tenant_totals(
    database: str,
    target: str,
    conn: asyncpg.Connection,
    other: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    this, last = this_month(), last_month()
    b = uuid.uuid4()
    for db in (conn, other):
        await new_tenant(db, tenant=A)
        await new_tenant(db, tenant=b)
        await new_tenant(db, tenant=PUBLIC_TENANT_ID, kind="public")
        await new_tenant(db, tenant=EVAL_TENANT_ID, kind="eval")

    await ledger_row(conn, A, None, "0.0000004")
    ta = await hold(conn, A)
    await ledger_row(conn, A, ta, "0.0040004")
    tb = await hold(conn, b)
    te = await hold(conn, EVAL_TENANT_ID)
    await ledger_row(
        conn, PUBLIC_TENANT_ID, uuid.uuid4(), "0.003", tokens=(7, 3), request_id="req-public"
    )
    await ledger_row(conn, None, None, "0.002")
    await ledger_row(conn, b, ta, "0.001", last)  # B's only ledger row
    await ledger_row(conn, None, None, "0.001", last)
    await hold(conn, A, month=last)
    totals = {
        A: Decimal("0.015001"),
        b: Decimal("0.015"),
        PUBLIC_TENANT_ID: Decimal("0.003"),
        EVAL_TENANT_ID: Decimal("0.015"),
    }
    for tenant, total in totals.items():
        await set_used(conn, tenant, this, total)

    use(monkeypatch, database)
    assert await cli("export", "ledger/first.jsonl") == 0
    data = read("ledger/first.jsonl")
    rows = parse(data)
    synthetic_ids = {synthetic_id(t) for t in (ta, tb, te)}
    assert set(rows) == await ledger_ids(conn, this) | synthetic_ids
    assert all(list(r) == KEYS for r in rows.values())
    created = await conn.fetchval(
        "SELECT created_at FROM budget_reservation WHERE turn_id = $1", ta
    )
    assert rows[synthetic_id(ta)] == {
        "id": synthetic_id(ta),
        "ts": stamp(created),
        "tenant_id": str(A),
        "turn_id": str(ta),
        "month": this.isoformat(),
        "estimated": True,
        "provider": "openai",
        "model": "estimated",
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": "0.0109996",
        "request_id": None,
    }

    async def totals_of_target() -> dict[uuid.UUID, Decimal | None]:
        return {tenant: await used(other, tenant, this) for tenant in totals}

    use(monkeypatch, target)
    assert await cli("import", "ledger/first.jsonl") == 0
    assert await totals_of_target() == totals
    imported = await ledger_ids(other)
    assert imported == set(rows)

    # A crash after the inserts: a second import restores the totals and adds no row.
    await other.execute("UPDATE tenant_budget SET used_usd = 0")
    assert await cli("import", "ledger/first.jsonl") == 0
    assert await totals_of_target() == totals
    assert await ledger_ids(other) == imported

    assert await cli("export", "ledger/from-target.jsonl") == 0
    use(monkeypatch, database)
    assert await cli("export", "ledger/from-source.jsonl") == 0
    assert read("ledger/from-source.jsonl") == data
    assert read("ledger/from-target.jsonl") == data
    assert await cli("export", "ledger/first.jsonl") == 0
    assert read("ledger/first.jsonl") == data


async def test_import_with_open_turn(
    database: str,
    conn: asyncpg.Connection,
    watch: asyncpg.Connection,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.llm_gateway import budget, ledger_export

    this, last = this_month(), last_month()
    a, b = await new_tenant(conn, tenant=A), await new_tenant(conn)
    ta = await hold(conn, a)
    await ledger_row(conn, a, ta, "0.004")
    t0 = await hold(conn, b)
    await ledger_row(conn, b, None, "0.001", last)  # without it export never visits B
    await set_used(conn, a, this, AMOUNT)
    await set_used(conn, b, this, AMOUNT)
    await set_used(conn, b, last, Decimal("0.001"))

    use(monkeypatch, database)
    assert await cli("export", "ledger/open.jsonl") == 0
    data = read("ledger/open.jsonl")
    assert synthetic_id(t0) in parse(data)

    assert await cli("import", "ledger/open.jsonl") == 0
    assert synthetic_id(t0) not in await ledger_ids(conn)
    assert await used(conn, a, this) == AMOUNT
    assert await used(conn, b, this) == AMOUNT

    await ledger_row(conn, b, t0, "0.004")
    await settle(database, b, t0)
    assert await used(conn, b, this) == Decimal("0.004")
    assert synthetic_id(t0) not in await ledger_ids(conn)

    await settle(database, a, ta)
    assert await used(conn, a, this) == Decimal("0.004")
    assert await cli("import", "ledger/open.jsonl") == 0
    assert await used(conn, a, this) == Decimal("0.004")
    assert synthetic_id(ta) not in await ledger_ids(conn)

    # Only the open-reservation row of a known turn is skipped, told by its id.
    extra = line(tenant_id=a, turn_id=ta, model="estimated", estimated=True, cost_usd="0.001")
    write("ledger/extra.jsonl", data + extra)
    assert await cli("import", "ledger/extra.jsonl") == 0
    assert await used(conn, a, this) == Decimal("0.005")

    # A turn that settles between the inserts and the recompute.
    c = await new_tenant(conn)
    tc = await hold(conn, c)
    await ledger_row(conn, c, tc, "0.004")
    await set_used(conn, c, this, AMOUNT)
    assert await cli("export", "ledger/gap.jsonl") == 0
    real = ledger_export.recompute
    settled: list[uuid.UUID] = []

    async def settle_first(sessions: Any, tenant_id: uuid.UUID, month: date) -> None:
        if tenant_id == c and month == this:
            await settle(database, c, tc)
            settled.append(tc)
        await real(sessions, tenant_id, month)

    with monkeypatch.context() as patch:
        patch.setattr(ledger_export, "recompute", settle_first)
        assert await cli("import", "ledger/gap.jsonl") == 0
    assert settled == [tc]
    assert await used(conn, c, this) == Decimal("0.004")

    # Recompute locks the month row before it reads.
    d = await new_tenant(conn)
    td = await hold(conn, d)
    await ledger_row(conn, d, td, "0.004")
    await set_used(conn, d, this, AMOUNT)
    sessions = build_engine(app_settings(database))
    try:
        async with asyncio.timeout(20):
            async with conn.transaction():
                await hold_month(conn, d, this)
                await conn.execute("DELETE FROM budget_reservation WHERE turn_id = $1", td)
                task = asyncio.create_task(budget.recompute(sessions, d, this))
                await blocked(watch, 1)
            await task
    finally:
        await dispose_engine(sessions)
    assert await used(conn, d, this) == Decimal("0.004")


def without(name: str) -> bytes:
    row = fields()
    del row[name]
    return (json.dumps(row) + "\n").encode()


def bad_lines() -> dict[str, bytes]:
    repeated = str(uuid.uuid4())
    return {
        "extra key": line(extra=1),
        "missing key": without("request_id"),
        "repeated key": line().replace(b'{"id"', b'{"provider":"x","id"'),
        "not json": b"x\n",
        "blank line": b"\n" + line(),
        "bare NaN": line(tokens_in=float("nan")),
        "text NaN": line(cost_usd="NaN"),
        "negative": line(cost_usd="-0.001"),
        "exponent": line(cost_usd="1e-3"),
        "too large": line(cost_usd="1000000"),
        "number cost": line(cost_usd=0.001),
        "bool tokens": line(tokens_in=True),
        "negative tokens": line(tokens_out=-1),
        "tokens overflow": line(tokens_in=2147483648),
        "text estimated": line(estimated="false"),
        "naive ts": line(ts="2026-01-01T00:00:00"),
        "offset ts": line(ts="2026-01-01T00:00:00+02:00"),
        "month day 2": line(month="2026-01-02"),
        "bad id": line(id="nope"),
        "upper id": line(id=str(uuid.uuid4()).upper()),
        "nul": line(model="a\x00b"),
        "surrogate": line(provider="\ud800"),
        "repeated id": line(id=repeated) + line(id=repeated),
        "total too large": line(cost_usd="999999") + line(cost_usd="999999"),
    }


async def test_bad_line(
    database: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await new_tenant(conn, tenant=A)
    use(monkeypatch, database)

    for name, bad in bad_lines().items():
        write("ledger/bad.jsonl", line() + bad)
        assert await cli("import", "ledger/bad.jsonl") == 1, name
        assert await ledger_ids(conn) == set(), name

    write("ledger/good.jsonl", line())  # the good line alone is accepted
    assert await cli("import", "ledger/good.jsonl") == 0
    assert len(await ledger_ids(conn)) == 1


def on_open_reservations(
    monkeypatch: pytest.MonkeyPatch, first: Callable[[Any, uuid.UUID], Any]
) -> None:
    from src.llm_gateway import ledger_export

    real = ledger_export._open_reservations

    async def wrapper(session: Any, tenant_id: uuid.UUID, month: date) -> Any:
        await first(session, tenant_id)
        return await real(session, tenant_id, month)

    monkeypatch.setattr(ledger_export, "_open_reservations", wrapper)


async def test_export_reads_one_snapshot(
    database: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await new_tenant(conn, tenant=A)
    turn = await hold(conn, A)
    await ledger_row(conn, A, turn, "0.004")
    seen: list[str] = []

    async def settle_meanwhile(session: Any, tenant_id: uuid.UUID) -> None:
        if tenant_id != A or seen:
            return
        seen.append((await session.execute(text("SHOW transaction_isolation"))).scalar_one())
        writer = await admin(database)
        try:
            await ledger_row(writer, A, turn, "0.002")
            await writer.execute("DELETE FROM budget_reservation WHERE turn_id = $1", turn)
        finally:
            await writer.close()

    on_open_reservations(monkeypatch, settle_meanwhile)
    use(monkeypatch, database)
    assert await cli("export", "ledger/snap.jsonl") == 0

    assert seen == ["repeatable read"]
    rows = parse(read("ledger/snap.jsonl")).values()
    assert sum(Decimal(r["cost_usd"]) for r in rows if r["tenant_id"] == str(A)) == AMOUNT


async def test_export_merge_old_rows(
    database: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    last = last_month()
    main, only_old = await new_tenant(conn), await new_tenant(conn)
    await new_tenant(conn, tenant=PUBLIC_TENANT_ID, kind="public")
    old: list[dict[str, Any]] = []

    # Open turn: its old row is replaced by the recomputed one.
    still_open = await hold(conn, main)
    await ledger_row(conn, main, still_open, "0.004")
    old.append(synthetic(main, still_open, "0.015"))
    # Public: an open turn and no ledger row anywhere.
    public_turn = await hold(conn, PUBLIC_TENANT_ID)
    # A tenant known only by its old open-reservation row.
    grown = await hold(conn, only_old, "0.030")
    old.append(synthetic(only_old, grown, "0.015"))
    # Open turns with nothing left to reserve for.
    spent = []
    for cost in ("0.015", "0.020"):
        turn = await hold(conn, main)
        await ledger_row(conn, main, turn, cost)
        old.append(synthetic(main, turn, "0.015"))
        spent.append(turn)
    # Settled here.
    settled = uuid.uuid4()
    real_row = await ledger_row(conn, main, settled, "0.004")
    old.append(synthetic(main, settled, "0.015"))
    # Unknown here.
    unknown = uuid.uuid4()
    old.append(synthetic(main, unknown, "0.015"))
    # An old real row this database lacks, its turn known here; it only looks synthetic.
    shared = uuid.uuid4()
    await ledger_row(conn, main, shared, "0.001")
    lost = fields(tenant_id=main, turn_id=shared, estimated=True, model="estimated", cost_usd="0.5")
    old.append(lost)
    # A row of another month.
    previous = fields(tenant_id=main, month=last.isoformat(), cost_usd="0.25")
    old.append(previous)
    # The same id in both: the database wins.
    both = await ledger_row(conn, main, None, "0.004")
    old.append(fields(id=both, tenant_id=main, cost_usd="0.5"))
    # An imported open-reservation row of last month, its own only row.
    imported = uuid.uuid4()
    await ledger_row(conn, main, imported, "0.015", last, row_id=synthetic_id(imported))
    old.append(synthetic(main, imported, "0.015", month=last.isoformat()))

    write("ledger/merge.jsonl", "".join(json.dumps(r) + "\n" for r in old).encode())
    use(monkeypatch, database)
    assert await cli("export", "ledger/merge.jsonl") == 0
    rows = parse(read("ledger/merge.jsonl"))

    assert rows[synthetic_id(still_open)]["cost_usd"] == "0.011"
    assert rows[synthetic_id(public_turn)]["cost_usd"] == "0.015"
    assert rows[synthetic_id(grown)]["cost_usd"] == "0.03"
    for turn in spent:
        assert synthetic_id(turn) not in rows
    assert synthetic_id(settled) not in rows
    assert rows[real_row]["cost_usd"] == "0.004"
    assert rows[synthetic_id(unknown)]["cost_usd"] == "0.015"
    assert (rows[lost["id"]]["cost_usd"], rows[lost["id"]]["model"]) == ("0.5", "estimated")
    assert rows[previous["id"]]["cost_usd"] == "0.25"
    assert rows[both]["cost_usd"] == "0.004"
    assert synthetic_id(imported) in rows

    # A row that landed after the first export is there once after the next.
    late = await ledger_row(conn, main, None, "0.002")
    assert await cli("export", "ledger/merge.jsonl") == 0
    again = parse(read("ledger/merge.jsonl"))
    assert set(again) == set(rows) | {late}


async def test_export_conflict(
    database: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await new_tenant(conn, tenant=A)
    await ledger_row(conn, A, None, "0.001")
    use(monkeypatch, database)
    theirs = line(cost_usd="0.007")

    for key, before in (("ledger/create.jsonl", None), ("ledger/replace.jsonl", line())):
        if before is not None:
            write(key, before)
        done: list[str] = []

        async def writer(
            session: Any, tenant_id: uuid.UUID, key: str = key, done: list[str] = done
        ) -> None:
            if not done:
                done.append(key)
                write(key, theirs)

        with monkeypatch.context() as patch:
            on_open_reservations(patch, writer)
            assert await cli("export", key) == 1, key
        assert done == [key]
        assert read(key) == theirs

    write("ledger/garbled.jsonl", b"x\n")
    assert await cli("export", "ledger/garbled.jsonl") == 1
    assert read("ledger/garbled.jsonl") == b"x\n"


async def test_import_unknown_tenant(
    database: str, conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    await new_tenant(conn, tenant=A)
    unknown = uuid.UUID(int=2**128 - 1)
    write("ledger/unknown.jsonl", line() + line() + line(tenant_id=unknown))
    use(monkeypatch, database)

    assert await cli("import", "ledger/unknown.jsonl") == 1
    assert await ledger_ids(conn) == set()
    assert await conn.fetchval("SELECT count(*) FROM tenant_budget") == 0


def test_mtd_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from src.llm_gateway import ledger_export

    for name in (
        "DB_HOST",
        "DB_PORT",
        "DB_NAME",
        "DB_USER",
        "DB_PASSWORD",
        "DB_POOL_SIZE",
        "DB_STATEMENT_TIMEOUT_MS",
        "KONG_LLM_API_KEY",
        "PREFLIGHT_LEDGER_MAX_USD",
    ):
        monkeypatch.delenv(name, raising=False)

    def mtd(key: str, bucket: str = BUCKET) -> int:
        return ledger_export.main(["mtd", "--bucket", bucket, "--key", key])

    two_months = line(cost_usd="11", month=last_month().isoformat()) + line(cost_usd="10")
    write("ledger/21.jsonl", two_months)
    write("ledger/20.jsonl", line(cost_usd="20"))
    write("ledger/under.jsonl", line(cost_usd="19.99"))
    write("ledger/empty.jsonl", b"")
    write("ledger/bad.jsonl", b"x\n")

    capsys.readouterr()
    assert mtd("ledger/21.jsonl") == 3
    assert Decimal(capsys.readouterr().out.strip()) == 21
    assert mtd("ledger/20.jsonl") == 3
    assert mtd("ledger/under.jsonl") == 0
    assert mtd("ledger/none.jsonl") == 0
    assert mtd("ledger/empty.jsonl") == 0
    assert mtd("ledger/bad.jsonl") == 1
    assert mtd("ledger/21.jsonl", bucket="no-such-bucket") == 1

    s3 = boto3.client("s3")
    s3.create_bucket(Bucket="denied")
    s3.put_object(Bucket="denied", Key="k", Body=b"")
    deny = {
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:GetObject",
        "Resource": "arn:aws:s3:::denied/*",
    }
    policy = {"Version": "2012-10-17", "Statement": [deny]}
    s3.put_bucket_policy(Bucket="denied", Policy=json.dumps(policy))
    assert mtd("k", bucket="denied") == 1

    with monkeypatch.context() as patch:
        patch.setenv("PREFLIGHT_LEDGER_MAX_USD", "22")
        assert mtd("ledger/21.jsonl") == 0

    # No --bucket and no --key: PERSIST_BUCKET and the UTC month.
    write("ledger/2031-01.jsonl", line(cost_usd="21"))
    freeze_clock(monkeypatch)
    assert ledger_export.main(["mtd"]) == 3


async def test_import_runner_file(
    database: str,
    target: str,
    conn: asyncpg.Connection,
    other: asyncpg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    this, last = this_month(), last_month()
    for db in (conn, other):
        await new_tenant(db, tenant=EVAL_TENANT_ID, kind="eval")
    await hold(conn, EVAL_TENANT_ID, "0.010", last)
    await hold(conn, EVAL_TENANT_ID, "0.020", this)

    def runner_row(cost: str, month: date, turn: uuid.UUID | None) -> bytes:
        return line(tenant_id=EVAL_TENANT_ID, turn_id=turn, month=month.isoformat(), cost_usd=cost)

    write(
        "ledger/runner.jsonl",
        runner_row("0.001", last, uuid.uuid4())
        + runner_row("0.0000004", last, None)
        + runner_row("0.002", this, uuid.uuid4())
        + runner_row("0.0000004", this, None),
    )
    use(monkeypatch, database)
    assert await cli("import", "ledger/runner.jsonl") == 0
    assert await used(conn, EVAL_TENANT_ID, last) == Decimal("0.011001")
    assert await used(conn, EVAL_TENANT_ID, this) == Decimal("0.022001")

    assert await cli("import", "ledger/none.jsonl") == 0
    assert await cli("import", "ledger/runner.jsonl", "--bucket", "no-such-bucket") == 1
    write("ledger/empty.jsonl", b"")
    assert await cli("import", "ledger/empty.jsonl") == 0

    # Export with no --key: the month of the key is the month of the rows, read once.
    january, february = date(2031, 1, 1), date(2031, 2, 1)
    kept = await ledger_row(other, EVAL_TENANT_ID, None, "0.001", january)
    await add_ledger(other, EVAL_TENANT_ID, None, "0.002", february)
    use(monkeypatch, target)
    freeze_clock(monkeypatch)
    assert await cli("export") == 0
    assert set(parse(read("ledger/2031-01.jsonl"))) == {kept}
