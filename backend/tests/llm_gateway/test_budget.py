"""The worst-case turn amount and the placeholder budget (E2-T11)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from src.llm_gateway.budget import AlwaysAllowBudget, turn_amount_usd
from tests.llm_gateway.support import build_settings

TENANT = UUID(int=1)
TURN = UUID(int=2)


async def test_turn_amount_and_always_allow() -> None:
    # 6100 cache-write tokens x 1.25 + 1200 out x 5.00 per million, plus 0.0011 for rerank.
    assert turn_amount_usd(build_settings()) == Decimal("0.014725")

    budget = AlwaysAllowBudget()
    before = datetime.now(UTC).date().replace(day=1)
    reservation = await budget.reserve(TENANT, TURN, Decimal("0.014725"))
    after = datetime.now(UTC).date().replace(day=1)

    assert reservation is not None
    assert before <= reservation.month <= after
    assert reservation.month.day == 1
    assert await budget.top_up(TENANT, TURN, Decimal("1")) is True
    assert await budget.settle(TENANT, TURN) is None
