"""Prices and call cost (E2-T7). Every expected number is typed out from the ticket's table."""

from __future__ import annotations

from decimal import Decimal

import pytest
import structlog
from structlog.testing import capture_logs

from src.llm_gateway import meter
from src.llm_gateway.meter import cost_usd
from src.llm_gateway.prices import PRICES

TERRA = "gpt-6.1-terra"
MILLION = 1_000_000


def test_answered_request_cost() -> None:
    assert cost_usd("openai", TERRA, 6100, 1800, 0, 800) == Decimal("0.00839")


def test_cache_write_price() -> None:
    assert cost_usd("openai", TERRA, 6100, 0, 1800, 800) == Decimal("0.01055")


@pytest.mark.parametrize(
    ("model", "input_", "cached", "write", "out"),
    [
        ("gpt-6.1-terra", "1.00", "0.05", "1.25", "5.00"),
        ("gpt-6-luna", "0.10", "0.01", "0.125", "0.50"),
        ("gpt-6.2-sol", "2.00", "0.10", "2.50", "10.00"),
        ("text-embedding-3-small", "0.02", "0.02", "0.02", "0"),
    ],
)
def test_every_model(model: str, input_: str, cached: str, write: str, out: str) -> None:
    assert set(PRICES) == {"gpt-6.1-terra", "gpt-6-luna", "gpt-6.2-sol", "text-embedding-3-small"}
    assert cost_usd("openai", model, MILLION, 0, 0, 0) == Decimal(input_)
    assert cost_usd("openai", model, MILLION, MILLION, 0, 0) == Decimal(cached)
    assert cost_usd("openai", model, MILLION, 0, MILLION, 0) == Decimal(write)
    assert cost_usd("openai", model, 0, 0, 0, MILLION) == Decimal(out)


def test_cached_and_written_above_input() -> None:
    # 80 + 50 > 100: the whole input is priced as ordinary, so the call is never undercounted.
    assert cost_usd("openai", TERRA, 100, 80, 50, 0) == Decimal("0.0001665")
    assert cost_usd("openai", TERRA, -5, -5, -5, -5) == 0


def test_unpriced_model_billed_as_sol(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fresh logger: a cached one ignores `capture_logs`.
    monkeypatch.setattr(meter, "log", structlog.get_logger())
    with capture_logs() as logs:
        assert cost_usd("openai", "gpt-unknown", 6100, 1800, 0, 800) == Decimal("0.01678")
        assert cost_usd("openai", "gpt-unknown", 6100, 0, 1800, 800) == Decimal("0.0211")
    errors = [entry for entry in logs if entry["event"] == "ledger_unpriced_model"]
    assert errors and all(entry["log_level"] == "error" for entry in errors)
    assert errors[0]["model"] == "gpt-unknown"
