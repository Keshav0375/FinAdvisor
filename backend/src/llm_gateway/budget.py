"""Per-tenant monthly budgets with one reservation per turn (arch 09 9.5, ADR-062).

`used_usd` = settled spend + open reservations. Every change runs in a short READ COMMITTED
transaction with `app.tenant_id` set, and takes its locks in this order: the turn's advisory lock,
one `tenant_budget` row, that turn's reservation row. No transaction holds two budget rows. A lock
and the read it guards are separate statements, so the read sees what the lock waited for.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_CEILING, Decimal
from typing import Protocol
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import Settings
from src.llm_gateway.meter import cost_usd
from src.llm_gateway.transport import KongTransport

# ASSUMPTION (ticket E2-T11): the input size and rerank cost of a worst-case turn.
TURN_INPUT_TOKENS = 6100
RERANK_COST_USD = Decimal("0.0011")
# Arch 09 9.5: the smallest reservation of a turn; it pays the embed and the rerank.
RESERVE_MIN_USD = Decimal("0.015")
# The wait of `settle` for the turn's pending ledger writes, inside the pipeline's 2 s.
SETTLE_DRAIN_S = 1.0

log = structlog.get_logger()


@dataclass(frozen=True)
class Reservation:
    month: date  # first day of the UTC month


class Budget(Protocol):
    async def reserve(
        self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal
    ) -> Reservation | None:
        """None means refused: the turn makes no paid call."""
        ...

    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool: ...

    async def settle(self, tenant_id: UUID, turn_id: UUID) -> None: ...


_SCOPE = text("SELECT set_config('app.tenant_id', :t, true)")  # :t is str
_LOCK_TURN = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")  # :key = str(turn_id)
_ENSURE_MONTH = text(
    "INSERT INTO tenant_budget (tenant_id, month, used_usd) VALUES (:t, :m, 0) "
    "ON CONFLICT (tenant_id, month) DO NOTHING"
)
_LOCK_MONTH = text(
    "SELECT used_usd FROM tenant_budget WHERE tenant_id = :t AND month = :m FOR UPDATE"
)
_INSERT_RESERVATION = text(
    """INSERT INTO budget_reservation (turn_id, tenant_id, month, amount_usd)
    SELECT CAST(:turn AS uuid), b.tenant_id, b.month, CAST(:amount AS numeric)
    FROM tenant_budget b JOIN tenants t ON t.id = b.tenant_id
    WHERE b.tenant_id = :t AND b.month = :m
        AND b.used_usd + CAST(:amount AS numeric) <= t.monthly_budget_usd
        AND NOT EXISTS (SELECT 1 FROM llm_ledger WHERE turn_id = CAST(:turn AS uuid))
    ON CONFLICT (turn_id) DO NOTHING
    RETURNING turn_id"""
)
_CHARGE = text(
    "UPDATE tenant_budget SET used_usd = used_usd + CAST(:amount AS numeric) "
    "WHERE tenant_id = :t AND month = :m"
)
_DEAD_TURNS = text(
    "SELECT turn_id FROM budget_reservation "
    "WHERE tenant_id = :t AND created_at < now() - interval '5 minutes' ORDER BY created_at"
)
_MONTH_OF = text("SELECT month FROM budget_reservation WHERE turn_id = :turn AND tenant_id = :t")
_CLOSE = text(
    "DELETE FROM budget_reservation WHERE turn_id = :turn AND tenant_id = :t RETURNING amount_usd"
)
# :missing = how much may have been billed with no ledger row. 0: none. NULL: the whole rest.
# (LEAST ignores NULL.)
_ESTIMATE = text(
    """INSERT INTO llm_ledger (id, provider, model, tokens_in, tokens_out, cost_usd,
        tenant_id, turn_id, month, estimated)
    SELECT gen_random_uuid(), 'openai', 'estimated', 0, 0,
        LEAST(CAST(:amount AS numeric) - s.cost, CAST(:missing AS numeric)),
        CAST(:t AS uuid), CAST(:turn AS uuid), CAST(:m AS date), true
    FROM (SELECT coalesce(sum(cost_usd), 0) AS cost FROM llm_ledger
          WHERE turn_id = :turn AND tenant_id = :t) s
    WHERE LEAST(CAST(:amount AS numeric) - s.cost, CAST(:missing AS numeric)) > 0"""
)
_SETTLE = text(
    """UPDATE tenant_budget SET used_usd = used_usd - CAST(:amount AS numeric) + (
        SELECT ceil(coalesce(sum(cost_usd), 0) * 1000000) * 0.000001 FROM llm_ledger
        WHERE turn_id = :turn AND tenant_id = :t)
    WHERE tenant_id = :t AND month = :m"""
)
_TOP_UP = text(
    """UPDATE budget_reservation r SET amount_usd = r.amount_usd + CAST(:amount AS numeric)
    FROM tenant_budget b JOIN tenants t ON t.id = b.tenant_id
    WHERE r.turn_id = :turn AND r.tenant_id = :t
        AND b.tenant_id = r.tenant_id AND b.month = r.month
        AND b.used_usd + CAST(:amount AS numeric) <= t.monthly_budget_usd
    RETURNING r.turn_id"""
)
_RECOMPUTE = text(  # ledger_export import
    """UPDATE tenant_budget SET used_usd = (
        SELECT coalesce(sum(ceil(g.cost * 1000000)), 0) * 0.000001 FROM (
            SELECT sum(l.cost_usd) AS cost FROM llm_ledger l
            WHERE l.tenant_id = :t AND l.month = :m AND NOT EXISTS (
                SELECT 1 FROM budget_reservation r
                WHERE r.tenant_id = :t AND r.turn_id = l.turn_id)
            GROUP BY coalesce(l.turn_id, l.id)) g
    ) + (
        SELECT coalesce(sum(amount_usd), 0) FROM budget_reservation
        WHERE tenant_id = :t AND month = :m
    )
    WHERE tenant_id = :t AND month = :m"""
)


def money(value: Decimal) -> Decimal:
    """A value for `numeric(12,6)`, never below the given one."""
    return value.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)


def this_month() -> date:
    """The first day of the UTC month."""
    return datetime.now(UTC).date().replace(day=1)


@contextlib.asynccontextmanager
async def _transaction(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID
) -> AsyncIterator[AsyncSession]:
    async with sessions() as session, session.begin():
        await session.execute(_SCOPE, {"t": str(tenant_id)})
        yield session


class TenantBudget:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], transport: KongTransport
    ) -> None:
        self._sessions = sessions
        self._transport = transport

    async def reserve(
        self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal
    ) -> Reservation | None:
        """None means refused: the turn makes no paid call. A database error refuses too."""
        try:  # one for all steps: no step may go on after another failed
            amount = money(max(amount_usd, RESERVE_MIN_USD))
            month = this_month()
            async with _transaction(self._sessions, tenant_id) as session:
                dead = (await session.execute(_DEAD_TURNS, {"t": tenant_id})).scalars().all()
            for turn in dead:  # each in its own transaction, before the limit check
                await self._close(tenant_id, turn, dead=True)
            async with _transaction(self._sessions, tenant_id) as session:
                row = {"t": tenant_id, "turn": turn_id, "m": month, "amount": amount}
                await session.execute(_LOCK_TURN, {"key": str(turn_id)})
                await session.execute(_ENSURE_MONTH, row)
                await session.execute(_LOCK_MONTH, row)
                if (await session.execute(_INSERT_RESERVATION, row)).first() is None:
                    return None
                await session.execute(_CHARGE, row)
        except Exception as exc:
            log.warning("budget_reserve_failed", error=type(exc).__name__)
            return None
        # The ledger rows of the turn (embed and rerank too) and its logs read these.
        structlog.contextvars.bind_contextvars(
            tenant_id=str(tenant_id), turn_id=str(turn_id), budget_month=month.isoformat()
        )
        return Reservation(month)

    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool:
        """Add to the open reservation, in its own month. False: the extra call is not made."""
        try:
            async with _transaction(self._sessions, tenant_id) as session:
                row = {"t": tenant_id, "turn": turn_id, "amount": money(amount_usd)}
                month = (await session.execute(_MONTH_OF, row)).scalar_one_or_none()
                if month is None:
                    return False
                row["m"] = month
                await session.execute(_LOCK_MONTH, row)
                if (await session.execute(_TOP_UP, row)).first() is None:
                    return False
                await session.execute(_CHARGE, row)
        except Exception as exc:
            log.warning("budget_top_up_failed", error=type(exc).__name__)
            return False
        return True

    async def settle(self, tenant_id: UUID, turn_id: UUID) -> None:
        """Release the reservation and charge the turn's spend. It may raise."""
        # Before the transaction: the wait holds no connection and no lock.
        await self._transport.drain(turn_id, limit_s=SETTLE_DRAIN_S)
        await self._close(tenant_id, turn_id, dead=False)

    async def _close(self, tenant_id: UUID, turn_id: UUID, *, dead: bool) -> None:
        """One transaction: estimate what has no ledger row, delete the reservation, charge.

        A `dead` turn counts the whole rest of its reservation.
        """
        async with _transaction(self._sessions, tenant_id) as session:
            row: dict[str, object] = {"t": tenant_id, "turn": turn_id}
            await session.execute(_LOCK_TURN, {"key": str(turn_id)})
            month = (await session.execute(_MONTH_OF, row)).scalar_one_or_none()
            if month is not None:
                row["m"] = month
                await session.execute(_LOCK_MONTH, row)
                amount = (await session.execute(_CLOSE, row)).scalar_one_or_none()
                if amount is not None:
                    # Read before `_ESTIMATE` sums the ledger: a row committing in between is
                    # then counted twice at worst, never not at all.
                    missing = None if dead else self._transport.missing_usd(turn_id)
                    row |= {"amount": amount, "missing": missing}
                    await session.execute(_ESTIMATE, row)
                    await session.execute(_SETTLE, row)
        # Only after the commit: a failed or cancelled close keeps what the turn still owes.
        self._transport.forget(turn_id)


async def recompute(
    sessions: async_sessionmaker[AsyncSession], tenant_id: UUID, month: date
) -> None:
    """Set `used_usd` from the ledger and the open reservations; only `ledger_export import`."""
    async with _transaction(sessions, tenant_id) as session:
        row = {"t": tenant_id, "m": month}
        await session.execute(_ENSURE_MONTH, row)
        await session.execute(_LOCK_MONTH, row)
        await session.execute(_RECOMPUTE, row)


def turn_amount_usd(settings: Settings) -> Decimal:
    """The worst case of one turn: every input token written to the cache, plus the rerank."""
    answer = cost_usd(
        "openai",
        settings.answer_model,
        TURN_INPUT_TOKENS,
        0,
        TURN_INPUT_TOKENS,
        settings.answer_max_completion_tokens,
    )
    return answer + RERANK_COST_USD
