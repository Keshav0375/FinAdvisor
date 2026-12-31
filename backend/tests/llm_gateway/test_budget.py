"""The worst-case turn amount (E2-T11)."""

from __future__ import annotations

from decimal import Decimal

from src.llm_gateway.budget import turn_amount_usd
from tests.llm_gateway.support import build_settings


def test_turn_amount() -> None:
    # 6100 cache-write tokens x 1.25 + 1200 out x 5.00 per million, plus 0.0011 for rerank.
    assert turn_amount_usd(build_settings()) == Decimal("0.014725")
