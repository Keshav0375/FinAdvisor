"""The price of a model call and its `llm_ledger` row, the spend truth (arch 09 9.5)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.llm_gateway.prices import FALLBACK_MODEL, PRICES

log = structlog.get_logger()

_APPEND = text(
    "INSERT INTO llm_ledger (id, provider, model, tokens_in, tokens_out, cost_usd, request_id, "
    "tenant_id, turn_id, month, estimated) VALUES (:id, :provider, :model, :tokens_in, "
    ":tokens_out, :cost_usd, :request_id, :tenant_id, :turn_id, "
    "coalesce(CAST(:month AS date), CAST(date_trunc('month', now() AT TIME ZONE 'UTC') AS date)), "
    ":estimated)"
)


def cost_usd(
    provider: str,
    model: str,
    tokens_in: int,
    tokens_cached_in: int,
    tokens_cache_write: int,
    tokens_out: int,
) -> Decimal:
    """Exact USD. `tokens_in` includes the cached and written tokens (ASSUMPTION)."""
    rate = PRICES.get(model)
    if rate is None:
        log.error("ledger_unpriced_model", provider=provider, model=model)
        rate = PRICES[FALLBACK_MODEL]
    tokens_in, cached, written, tokens_out = (
        max(count, 0) for count in (tokens_in, tokens_cached_in, tokens_cache_write, tokens_out)
    )
    ordinary = tokens_in - cached - written
    if ordinary < 0:  # they are not inside `tokens_in` after all: never undercount
        ordinary = tokens_in
    per_million = (
        ordinary * rate.input
        + cached * rate.cached_input
        + written * rate.cache_write
        + tokens_out * rate.output
    )
    return per_million.scaleb(-6)


def worst_case_usd(body: dict[str, Any]) -> Decimal:
    """Upper bound of one call: a token is at least one byte, all input at the cache-write price."""
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    size = len(encoded.encode())
    return cost_usd("openai", body["model"], size, 0, size, body.get("max_completion_tokens", 0))


class Ledger:
    """Appends one row. It raises on failure; the transport logs that and goes on."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def append(
        self,
        provider: str,
        model: str,
        tokens_in: int,
        tokens_out: int,
        cost_usd: Decimal,
        request_id: str | None,
        tenant_id: UUID | None = None,
        turn_id: UUID | None = None,
        month: date | None = None,
        estimated: bool = False,
    ) -> None:
        row = {
            "id": uuid4(),
            "provider": provider,
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": cost_usd,
            "request_id": request_id,
            "tenant_id": tenant_id,
            "turn_id": turn_id,
            "month": month,
            "estimated": estimated,
        }
        async with self._sessionmaker() as session, session.begin():
            await session.execute(_APPEND, row)
