"""A quote found after normalization maps back to offsets in the stored passage (E2-T11)."""

from __future__ import annotations

from src.textmatch import locate


def test_offsets_map_back() -> None:
    found = [
        # quote, passage, the stored text the offsets must cover
        (
            "client assets must be held",
            "All client  assets\n must   be held here",
            "client  assets\n must   be held",
        ),
        (
            "the 'client' said \"no\"",
            "When the ‘client’ said “no” today",
            "the ‘client’ said “no”",
        ),
        ("the ‘client’", "When the 'client' left", "the 'client'"),
        ("financial firm", "a ﬁnancial ﬁrm here", "ﬁnancial ﬁrm"),
        ("café rules", "The cafe\u0301 rules apply", "cafe\u0301 rules"),
        ("  held  ", "are held.", "held"),
        ("10 %", "up to 10\u00a0% now", "10\u00a0%"),
    ]
    for quote, passage, stored in found:
        span = locate(quote, passage)
        assert span is not None, quote
        assert passage[span[0] : span[1]] == stored, quote

    missing = [("", "text"), ("  \n ", "text"), ("absent", "text"), ("Text", "text"), ("text", "")]
    for quote, passage in missing:
        assert locate(quote, passage) is None, (quote, passage)
