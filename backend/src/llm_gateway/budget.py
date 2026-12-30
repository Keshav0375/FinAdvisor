"""The per-turn spend reservation (arch 09 9.5). E2-T13 replaces the placeholder."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from src.config import Settings
from src.llm_gateway.meter import cost_usd

# ASSUMPTION (ticket E2-T11): the input size and rerank cost of a worst-case turn.
TURN_INPUT_TOKENS = 6100
RERANK_COST_USD = Decimal("0.0011")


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


class AlwaysAllowBudget:
    async def reserve(
        self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal
    ) -> Reservation | None:
        return Reservation(datetime.now(UTC).date().replace(day=1))

    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool:
        return True

    async def settle(self, tenant_id: UUID, turn_id: UUID) -> None:
        return None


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
