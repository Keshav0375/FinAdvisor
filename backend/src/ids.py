"""Cell-ready ids: `<cell_id>_<ULID>` (arch 05 5.3, ADR-049).

The database columns are uuid and hold the ULID's 128 bits (`to_uuid`); the cell of a stored row is
its tenant's `home_cell`.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid

from src.config import CELL_ID_PATTERN, DEFAULT_HOME_CELL

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32
_CELL = re.compile(CELL_ID_PATTERN)
# 26 base32 digits hold 130 bits, so the first one stops at 7.
_ID = re.compile(rf"({CELL_ID_PATTERN})_([0-7][{_ALPHABET}]{{25}})")

# The last id of this process: what keeps ids of one millisecond in order, also across threads.
_lock = threading.Lock()
_last = 0


def _fresh() -> int:
    """48 bits of milliseconds, then 80 random bits."""
    return (time.time_ns() // 1_000_000) << 80 | int.from_bytes(os.urandom(10))


def new_id(cell_id: str = DEFAULT_HOME_CELL) -> str:
    """A new id, greater than every earlier one of this process.

    Callers in a running app pass `settings.home_cell`: there is no cached settings accessor to
    read it from here. The default is the one cell of the directory."""
    global _last
    if not _CELL.fullmatch(cell_id):
        raise ValueError("malformed cell id")
    with _lock:
        _last = value = max(_last + 1, _fresh())
    return f"{cell_id}_" + "".join(_ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))


def parse_id(value: str) -> tuple[str, str]:
    """(cell_id, ulid); anything else than a well-formed id raises ValueError."""
    match = _ID.fullmatch(value)
    if match is None:
        raise ValueError("malformed id")
    return match[1], match[2]


def to_uuid(value: str) -> uuid.UUID:
    """The id's ULID as the uuid a database column stores (same 128 bits, same order)."""
    number = 0
    for char in parse_id(value)[1]:
        number = number * 32 + _ALPHABET.index(char)
    return uuid.UUID(int=number)
