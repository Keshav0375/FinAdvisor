"""USD per 1M tokens, https://platform.openai.com/docs/pricing, read 2026-12-24.

A cache write is billed at 1.25x the input price (decision-v3.2 section 1, row 21).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Price:
    input: Decimal
    cached_input: Decimal
    cache_write: Decimal
    output: Decimal


def _price(input_: str, cached_input: str, cache_write: str, output: str) -> Price:
    return Price(Decimal(input_), Decimal(cached_input), Decimal(cache_write), Decimal(output))


PRICES: dict[str, Price] = {
    "gpt-6.1-terra": _price("1.00", "0.05", "1.25", "5.00"),
    "gpt-6-luna": _price("0.10", "0.01", "0.125", "0.50"),
    "gpt-6.2-sol": _price("2.00", "0.10", "2.50", "10.00"),
    "text-embedding-3-small": _price("0.02", "0.02", "0.02", "0"),
}
# The dearest row: an unpriced model is billed with it, so it is never undercounted (ASSUMPTION).
FALLBACK_MODEL = "gpt-6.2-sol"
