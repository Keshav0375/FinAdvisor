"""Match a quote against a passage and map it back to the passage's offsets."""

from __future__ import annotations

import unicodedata

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})


def normalize(text: str) -> tuple[str, list[int], list[int]]:
    """NFKC, straight quotes, single spaces; per output char the original [start, end)."""
    out: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    i = 0
    while i < len(text):
        j = i + 1
        while j < len(text) and unicodedata.combining(text[j]):
            j += 1  # a base and its marks compose together
        for ch in unicodedata.normalize("NFKC", text[i:j]).translate(_QUOTES):
            ch = " " if ch.isspace() else ch
            if ch == " " and out and out[-1] == " ":
                continue
            out.append(ch)
            starts.append(i)
            ends.append(j)
        i = j
    return "".join(out), starts, ends


def locate(quote: str, passage: str) -> tuple[int, int] | None:
    """The [start, end) of `quote` in `passage`, in code points, or None. Case must match."""
    needle = normalize(quote)[0].strip()
    if not needle:
        return None
    hay, starts, ends = normalize(passage)
    at = hay.find(needle)
    return None if at < 0 else (starts[at], ends[at + len(needle) - 1])
