"""The spend ledger on PERSIST_BUCKET: export, import and month-to-date check (arch 09 9.5).

    python -m src.llm_gateway.ledger_export {export|import|mtd} [--bucket B] [--key K]

The object holds one JSON ledger row per line. Export also writes one `estimated` row for what an
open reservation holds above its ledger rows; its id comes from the turn id, so it is told apart
from a real row and a second import adds nothing. Exit codes: 0, 1 on any error, and for `mtd`
3 at or above PREFLIGHT_LEDGER_MAX_USD.

Known limits:
- L1: a tenant other than `public` and `eval` with no ledger row in any month and no such row in
  the object is not visited, so its open reservations are not written.
- L2: what is written after the last export of an environment that is then destroyed is lost, also
  a turn reserved after that export read the database.
- L3 (over-counts only, at most one reservation per turn): a turn open at one export that later
  settles with no ledger row keeps its `estimated` row; an imported `estimated` row and that turn's
  real rows from a source that was still running both count.
- One key belongs to one month: an export with an explicit `--key` onto an object of another month
  drops that month's `estimated` rows of turns known here and does not write their real rows. The
  default key never does this.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import sys
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_OID, UUID, uuid5

import boto3
import structlog
from botocore.config import Config
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import LedgerStoreSettings, Settings
from src.db.rls import EVAL_TENANT_ID, PUBLIC_TENANT_ID
from src.db.session import build_engine, dispose_engine
from src.errors import FinAdvisorError
from src.llm_gateway.budget import recompute, this_month
from src.observability.logging import configure_logging

_COST = re.compile(r"[0-9]{1,6}(\.[0-9]{1,18})?")
_MAX_TOTAL_USD = Decimal("999999.999999")  # `used_usd` is numeric(12,6)
_MAX_INT = 2_147_483_647
# What S3 answers when the object changed since it was read.
_PUT_CONFLICTS = frozenset({"PreconditionFailed", "ConditionalRequestConflict", "NoSuchKey"})

_COLUMNS = (
    "id, ts, tenant_id, turn_id, month, estimated, provider, model, tokens_in, tokens_out, "
    "cost_usd, request_id"
)
_SCOPE = text("SELECT set_config('app.tenant_id', :t, true)")
_TENANTS = text("SELECT DISTINCT tenant_id FROM llm_ledger WHERE tenant_id IS NOT NULL")
# The ledger policy is USING (true): every ledger read names its tenant.
_TENANT_ROWS = text(f"SELECT {_COLUMNS} FROM llm_ledger WHERE tenant_id = :t AND month = :m")
_NO_TENANT_ROWS = text(f"SELECT {_COLUMNS} FROM llm_ledger WHERE tenant_id IS NULL AND month = :m")
_OPEN = text(
    "SELECT turn_id, month, amount_usd, created_at FROM budget_reservation "
    "WHERE tenant_id = :t AND month = :m"
)
_SPENT = text(
    "SELECT coalesce(sum(cost_usd), 0) FROM llm_ledger WHERE turn_id = :turn AND tenant_id = :t"
)
# A turn this database knows: a reservation, or a ledger row other than its `estimated` one.
_KNOWN = text(
    "SELECT turn_id FROM budget_reservation WHERE turn_id = ANY(CAST(:turns AS uuid[])) "
    "UNION SELECT turn_id FROM llm_ledger WHERE turn_id = ANY(CAST(:turns AS uuid[])) "
    "AND NOT (id = ANY(CAST(:ids AS uuid[])))"
)
_TENANT = text("SELECT 1 FROM tenants WHERE id = :t")
_INSERT = text(
    f"INSERT INTO llm_ledger ({_COLUMNS}) VALUES (:id, :ts, :tenant_id, :turn_id, :month, "
    ":estimated, :provider, :model, :tokens_in, :tokens_out, :cost_usd, :request_id) "
    "ON CONFLICT (id) DO NOTHING"
)

log = structlog.get_logger()


class LedgerFileInvalid(FinAdvisorError):  # noqa: N818
    """A bad line. It names the line and the field or error type, never a value."""

    def __init__(self, line: int, field: str) -> None:
        super().__init__(f"line {line}: {field}")
        self.line = line
        self.field = field


class LedgerImportRefused(FinAdvisorError):  # noqa: N818
    """A row of a tenant that this database does not have: nothing is imported."""


class LedgerRow(BaseModel):
    """One line of the object, in the order of its keys."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: UUID
    ts: datetime
    tenant_id: UUID | None
    turn_id: UUID | None
    month: date
    estimated: bool
    provider: str
    model: str
    tokens_in: int = Field(ge=0, le=_MAX_INT)
    tokens_out: int = Field(ge=0, le=_MAX_INT)
    cost_usd: Decimal
    request_id: str | None

    # A string of the file is checked and parsed here; strict mode refuses every other JSON type.
    @field_validator("id", "tenant_id", "turn_id", mode="before")
    @classmethod
    def _uuid(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        parsed = UUID(value)
        if str(parsed) != value:
            raise ValueError("not the canonical form")
        return parsed

    @field_validator("ts", mode="before")
    @classmethod
    def _utc(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() != timedelta(0):
            raise ValueError("not UTC")
        return parsed

    @field_validator("month", mode="before")
    @classmethod
    def _first_day(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value or parsed.day != 1:
            raise ValueError("not a month")
        return parsed

    @field_validator("cost_usd", mode="before")
    @classmethod
    def _decimal_text(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if not _COST.fullmatch(value):
            raise ValueError("not a plain decimal")
        return Decimal(value)

    @field_validator("provider", "model", "request_id", mode="before")
    @classmethod
    def _storable(cls, value: object) -> object:
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("holds NUL")
            value.encode()  # a lone surrogate raises
        return value


def row_line(row: LedgerRow) -> str:
    """The canonical line: equal rows give equal bytes."""
    values = {
        "id": str(row.id),
        "ts": row.ts.astimezone(UTC).isoformat(timespec="microseconds"),
        "tenant_id": None if row.tenant_id is None else str(row.tenant_id),
        "turn_id": None if row.turn_id is None else str(row.turn_id),
        "month": row.month.isoformat(),
        "estimated": row.estimated,
        "provider": row.provider,
        "model": row.model,
        "tokens_in": row.tokens_in,
        "tokens_out": row.tokens_out,
        "cost_usd": format(row.cost_usd.normalize(), "f"),
        "request_id": row.request_id,
    }
    return json.dumps(values, separators=(",", ":")) + "\n"


def reservation_row_id(turn_id: UUID) -> UUID:
    return uuid5(NAMESPACE_OID, str(turn_id))


def _is_reservation_row(row: LedgerRow) -> bool:
    return (
        row.tenant_id is not None
        and row.turn_id is not None
        and row.id == reservation_row_id(row.turn_id)
    )


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("repeated key")
    return value


def _no_constant(_: str) -> None:
    raise ValueError("NaN or Infinity")


def parse_file(data: bytes) -> list[LedgerRow]:
    """Every row of an object. Raises LedgerFileInvalid before the caller writes anything."""
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    rows: list[LedgerRow] = []
    ids: set[UUID] = set()
    total = Decimal(0)
    for number, line in enumerate(lines, 1):
        try:
            values = json.loads(
                line.decode(), object_pairs_hook=_unique_keys, parse_constant=_no_constant
            )
            row = LedgerRow.model_validate(values)
        except ValidationError as exc:
            error = exc.errors()[0]
            where = error["loc"][0] if error["loc"] else None
            known = isinstance(where, str) and where in LedgerRow.model_fields
            raise LedgerFileInvalid(number, str(where) if known else error["type"]) from None
        except (ValueError, RecursionError) as exc:
            raise LedgerFileInvalid(number, type(exc).__name__) from None
        total += row.cost_usd
        if row.id in ids:
            raise LedgerFileInvalid(number, "id repeated")
        if total > _MAX_TOTAL_USD:
            raise LedgerFileInvalid(number, "cost_usd total too large")
        ids.add(row.id)
        rows.append(row)
    return rows


def _s3_client(settings: LedgerStoreSettings) -> Any:
    return boto3.session.Session().client(
        "s3",
        config=Config(
            connect_timeout=settings.s3_timeout_s,
            read_timeout=settings.s3_timeout_s,
            retries={"total_max_attempts": settings.s3_max_attempts, "mode": "standard"},
        ),
    )


def _get(s3: Any, bucket: str, key: str) -> tuple[bytes, str] | None:
    """(body, ETag), or None when there is no object. Every other error raises."""
    try:
        reply = s3.get_object(Bucket=bucket, Key=key)
    except s3.exceptions.NoSuchKey:
        return None
    return reply["Body"].read(), reply["ETag"]


@contextlib.asynccontextmanager
async def _snapshot(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID | None
) -> AsyncIterator[AsyncSession]:
    """One REPEATABLE READ, READ ONLY transaction, scoped to the tenant."""
    async with sessions() as session, session.begin():
        # Before the first statement, or SQLAlchemy ignores it.
        await session.connection(
            execution_options={
                "isolation_level": "REPEATABLE READ",
                "postgresql_readonly": True,
            }
        )
        if tenant_id is not None:
            await session.execute(_SCOPE, {"t": str(tenant_id)})
        yield session


def _row(values: RowMapping) -> LedgerRow:
    return LedgerRow.model_validate(dict(values), strict=False)


async def _open_reservations(
    session: AsyncSession, tenant_id: UUID, month: date
) -> Sequence[RowMapping]:
    return (await session.execute(_OPEN, {"t": tenant_id, "m": month})).mappings().all()


async def _known_turns(session: AsyncSession, turns: list[UUID]) -> set[UUID]:
    if not turns:
        return set()
    params = {"turns": turns, "ids": [reservation_row_id(turn) for turn in turns]}
    return {UUID(str(turn)) for turn in (await session.execute(_KNOWN, params)).scalars()}


async def export_ledger(
    sessions: async_sessionmaker[AsyncSession],
    settings: LedgerStoreSettings,
    bucket: str,
    key: str,
    month: date,
) -> None:
    """Merge the month's rows into the object. A write by someone else meanwhile raises."""
    s3 = _s3_client(settings)
    # The object before the database: a row that lands between them is in the next export.
    found = await asyncio.to_thread(_get, s3, bucket, key)
    old = [] if found is None else parse_file(found[0])
    old_held = [row for row in old if _is_reservation_row(row)]

    async with _snapshot(sessions, None) as session:
        listed = (await session.execute(_TENANTS)).scalars()
        tenants = {UUID(str(tenant)) for tenant in listed}
        no_tenant = (await session.execute(_NO_TENANT_ROWS, {"m": month})).mappings()
        rows = [_row(values) for values in no_tenant]
    tenants |= {PUBLIC_TENANT_ID, EVAL_TENANT_ID}
    tenants |= {row.tenant_id for row in old_held if row.tenant_id is not None}

    settled_here: set[UUID] = set()  # known turns: their old `estimated` rows go
    for tenant in sorted(tenants, key=str):
        async with _snapshot(sessions, tenant) as session:
            held = await _open_reservations(session, tenant, month)
            spent_rows = (await session.execute(_TENANT_ROWS, {"t": tenant, "m": month})).mappings()
            rows += [_row(values) for values in spent_rows]
            for reservation in held:
                turn = UUID(str(reservation["turn_id"]))
                spent = (await session.execute(_SPENT, {"t": tenant, "turn": turn})).scalar_one()
                rest = reservation["amount_usd"] - spent
                if rest > 0:
                    rows.append(
                        LedgerRow(
                            id=reservation_row_id(turn),
                            ts=reservation["created_at"],
                            tenant_id=tenant,
                            turn_id=turn,
                            month=reservation["month"],
                            estimated=True,
                            provider="openai",
                            model="estimated",
                            tokens_in=0,
                            tokens_out=0,
                            cost_usd=rest,
                            request_id=None,
                        )
                    )
            settled_here |= await _known_turns(
                session,
                [r.turn_id for r in old_held if r.tenant_id == tenant and r.turn_id is not None],
            )

    merged = {
        row.id: row for row in old if not (_is_reservation_row(row) and row.turn_id in settled_here)
    }
    merged.update({row.id: row for row in rows})  # the database wins
    body = "".join(
        row_line(row) for row in sorted(merged.values(), key=lambda row: (row.ts, str(row.id)))
    )
    condition = {"IfNoneMatch": "*"} if found is None else {"IfMatch": found[1]}
    try:
        await asyncio.to_thread(
            s3.put_object, Bucket=bucket, Key=key, Body=body.encode(), **condition
        )
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in _PUT_CONFLICTS:  # no retry: the next run merges again
            log.error("ledger_export_conflict", error=code)
        raise
    log.info("ledger_exported", rows=len(merged))


async def _insert(session: AsyncSession, rows: list[LedgerRow]) -> None:
    if rows:
        await session.execute(_INSERT, [row.model_dump() for row in rows])


async def import_ledger(
    sessions: async_sessionmaker[AsyncSession],
    settings: LedgerStoreSettings,
    bucket: str,
    key: str,
) -> None:
    """Add the object's rows to the ledger, then set `used_usd` of every (tenant, month) in it."""
    found = await asyncio.to_thread(_get, _s3_client(settings), bucket, key)
    if found is None:
        log.info("ledger_import_no_object")
        return
    rows = parse_file(found[0])
    held = [row for row in rows if _is_reservation_row(row)]
    async with sessions() as session, session.begin():
        # The `estimated` rows of open reservations go first: once the turn's real rows are in,
        # the turn would read as known and the rest of its reservation would be lost.
        for tenant in sorted({r.tenant_id for r in rows if r.tenant_id is not None}, key=str):
            await session.execute(_SCOPE, {"t": str(tenant)})
            if (await session.execute(_TENANT, {"t": tenant})).first() is None:
                raise LedgerImportRefused("a tenant of the file is not in this database")
            mine = [row for row in held if row.tenant_id == tenant]
            known = await _known_turns(session, [r.turn_id for r in mine if r.turn_id is not None])
            await _insert(session, [row for row in mine if row.turn_id not in known])
        await _insert(session, [row for row in rows if not _is_reservation_row(row)])
    # After the inserts committed, one transaction each; a run cut here is healed by the next one.
    months = {(row.tenant_id, row.month) for row in rows if row.tenant_id is not None}
    for tenant_id, month in sorted(months, key=str):
        await recompute(sessions, tenant_id, month)
    log.info("ledger_imported", rows=len(rows))


def _mtd(settings: LedgerStoreSettings, bucket: str, key: str) -> int:
    found = _get(_s3_client(settings), bucket, key)
    rows = [] if found is None else parse_file(found[0])
    total = sum((row.cost_usd for row in rows), Decimal(0))
    sys.stdout.write(f"{total:f}\n")
    return 3 if total >= settings.preflight_ledger_max_usd else 0


async def _with_database(
    command: str, settings: Settings, bucket: str, key: str, month: date
) -> None:
    sessions = build_engine(settings)
    try:
        if command == "export":
            await export_ledger(sessions, settings, bucket, key, month)
        else:
            await import_ledger(sessions, settings, bucket, key)
    finally:
        await dispose_engine(sessions)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.llm_gateway.ledger_export")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "import", "mtd"):
        command = commands.add_parser(name)
        command.add_argument("--bucket", help="default: PERSIST_BUCKET")
        command.add_argument("--key", help="default: ledger/<YYYY-MM>.jsonl of this UTC month")
    args = parser.parse_args(argv)
    configure_logging(json_output=True)
    try:
        # `mtd` runs where there is no database and no Kong key.
        database = None if args.command == "mtd" else Settings()
        settings = database or LedgerStoreSettings()
        bucket = args.bucket or settings.persist_bucket
        if not bucket:
            raise FinAdvisorError("no bucket: set PERSIST_BUCKET or --bucket")
        month = this_month()  # once: the key and the exported rows name the same month
        key = args.key or f"ledger/{month:%Y-%m}.jsonl"
        if database is None:
            return _mtd(settings, bucket, key)
        asyncio.run(_with_database(args.command, database, bucket, key, month))
    except LedgerFileInvalid as exc:
        log.error("ledger_file_invalid", line=exc.line, field=exc.field)
        return 1
    except Exception as exc:  # never 0 or 3 after an error
        log.error("ledger_export_failed", command=args.command, error=type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
