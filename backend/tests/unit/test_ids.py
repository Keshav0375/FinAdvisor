"""Cell-ready ids `<cell_id>_<ULID>` (E1-T11)."""

from __future__ import annotations

import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from src import ids
from src.ids import new_id, parse_id, to_uuid

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def test_prefix_and_sortable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ids, "_last", 0)
    made = [new_id() for _ in range(1000)]
    assert all(value.startswith("use1-a_") for value in made)
    assert [f"{cell}_{ulid}" for cell, ulid in map(parse_id, made)] == made
    assert sorted(made) == made and len(set(made)) == 1000
    # The ULID leads with the milliseconds; a clock that steps back does not break the order.
    later = time.time_ns() + 3_600_000_000_000
    monkeypatch.setattr(ids.time, "time_ns", lambda: later)
    first = new_id()
    assert to_uuid(first).int >> 80 == later // 1_000_000
    monkeypatch.setattr(ids.time, "time_ns", lambda: later - 60_000_000_000)
    assert made[-1] < first < new_id()


def test_ids_are_monotonic_across_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    def same_instant() -> int:
        time.sleep(0)  # hands the GIL to another thread in the middle of an id
        return 1 << 80

    monkeypatch.setattr(ids, "_last", 0)
    monkeypatch.setattr(ids, "_fresh", same_instant)
    with ThreadPoolExecutor(max_workers=8) as pool:
        batches = list(pool.map(lambda _: [new_id() for _ in range(200)], range(8)))
    assert all(sorted(batch) == batch for batch in batches)
    assert len({value for batch in batches for value in batch}) == 1600


def test_uuid_round_trip_keeps_the_128_bits_and_the_order() -> None:
    first, second = new_id("eu-1"), new_id("eu-1")
    cell, ulid = parse_id(first)
    number = to_uuid(first).int
    assert cell == "eu-1"
    assert "".join(ALPHABET[(number >> shift) & 31] for shift in range(125, -1, -5)) == ulid
    assert to_uuid(first) < to_uuid(second)
    assert to_uuid("use1-a_7ZZZZZZZZZZZZZZZZZZZZZZZZZ") == uuid.UUID(int=2**128 - 1)


GOOD = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


@pytest.mark.parametrize(
    "value",
    [
        "",
        GOOD,
        f"_{GOOD}",
        f"USE1_{GOOD}",
        f"use1_a_{GOOD}",
        f"use1-a_{GOOD[:-1]}",
        f"use1-a_{GOOD}0",
        f"use1-a_{GOOD}\n",
        f"use1-a_{GOOD.lower()}",
        f"use1-a_{GOOD[:-1]}U",
        f"use1-a_8{GOOD[1:]}",  # over 128 bits
    ],
)
def test_malformed_ids_are_refused(value: str) -> None:
    with pytest.raises(ValueError, match="malformed id"):
        parse_id(value)
    with pytest.raises(ValueError, match="malformed id"):
        to_uuid(value)


def test_malformed_cell_id_is_refused() -> None:
    with pytest.raises(ValueError, match="malformed cell id"):
        new_id("use1_a")
