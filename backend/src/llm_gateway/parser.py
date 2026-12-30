"""The SSE reader and the parser of the strict JSON answer (arch 12.4, ADR-057).

Only a whole sentence object that decoded and passed every check is released. Everything else
waits or fails closed.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from src.llm_gateway.types import (
    CitationEvent,
    DeltaEvent,
    GatewayEvent,
    GatewayPassage,
    RefusalEvent,
)

# Safety limits, not tunables.
MAX_ANSWER_CHARS = 65_536
MAX_SSE_LINE_BYTES = 1 << 20

# JSON whitespace only: `\s` and `strip()` accept characters that JSON rejects.
_SPACE = " \t\n\r"
_W = r"[ \t\n\r]*"
_HEADER = re.compile(
    rf'{_W}\{{{_W}"sufficient"{_W}:{_W}(true|false){_W},{_W}"sentences"{_W}:{_W}\['
)


def _data(line: bytes) -> str | None:
    if len(line) > MAX_SSE_LINE_BYTES:
        raise ValueError("SSE line is too long")
    text = line.rstrip(b"\r\n").decode("utf-8")
    return text[5:].removeprefix(" ") if text.startswith("data:") else None


async def iter_sse_data(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    """The `data:` payloads, `[DONE]` included. Raises ValueError for a bad or endless line.

    Bytes are split at CR and LF only; `aiter_lines` also cuts at U+2028 inside a JSON string.
    """
    tail = b""
    async for chunk in chunks:
        lines = (tail + chunk).splitlines(keepends=True)
        tail = lines.pop() if lines and not lines[-1].endswith((b"\r", b"\n")) else b""
        for line in lines:
            if (payload := _data(line)) is not None:
                yield payload
        if len(tail) > MAX_SSE_LINE_BYTES:
            raise ValueError("SSE line is too long")
    if (payload := _data(tail)) is not None:
        yield payload


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _Citation(_Strict):
    source: Literal["S1", "S2", "S3", "S4", "S5", "S6"]
    quote: str


class _Sentence(_Strict):
    text: str
    citations: list[_Citation]


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("repeated key")
    return value


_DECODER = json.JSONDecoder(object_pairs_hook=_unique_keys)


def _sentence(value: object) -> _Sentence:
    """`value` as a sentence, or ValueError: types, keys, key order, storable text."""
    sentence = _Sentence.model_validate(value)
    assert isinstance(value, dict)
    if list(value) != list(_Sentence.model_fields) or any(
        list(citation) != list(_Citation.model_fields) for citation in value["citations"]
    ):
        raise ValueError("wrong key order")
    for text in (sentence.text, *(citation.quote for citation in sentence.citations)):
        text.encode("utf-8")  # a lone surrogate raises UnicodeEncodeError, a ValueError
        if "\0" in text:
            raise ValueError("NUL character")
    return sentence


_State = Literal["header", "item", "sep", "close", "end", "refused", "failed"]


class AnswerParser:
    def __init__(self, passages: list[GatewayPassage]) -> None:
        self._passages = {passage.label: passage for passage in passages}
        self._buf = ""
        self._pos = 0
        self._count = 0  # sentences released
        self._state: _State = "header"

    @property
    def failed(self) -> bool:
        return self._state == "failed"

    @property
    def refused(self) -> bool:
        return self._state == "refused"

    @property
    def complete(self) -> bool:
        return self._state == "end"

    def refuse(self) -> list[GatewayEvent]:
        """The model's own refusal: a clean refusal only while nothing was released."""
        if self._state in ("refused", "failed"):
            return []
        if self._count:
            self._state = "failed"
            return []
        self._state = "refused"
        return [RefusalEvent(reason="POLICY")]

    def feed(self, content: str) -> list[GatewayEvent]:
        """The events that `content` completes; never raises."""
        events: list[GatewayEvent] = []
        if self._state in ("refused", "failed"):
            return events
        self._buf += content
        if len(self._buf) > MAX_ANSWER_CHARS:
            self._state = "failed"
            return events
        if self._state == "header":
            self._header(events)
        while self._state not in ("header", "refused", "failed"):
            while self._pos < len(self._buf) and self._buf[self._pos] in _SPACE:
                self._pos += 1
            if self._pos == len(self._buf):
                break
            char = self._buf[self._pos]
            if self._state == "item" and char == "{":
                if not self._item(events):
                    break
                continue
            if self._state == "item" and char == "]" and not self._count:
                self._state = "close"
            elif self._state == "sep" and char == ",":
                self._state = "item"
            elif self._state == "sep" and char == "]":
                self._state = "close"
            elif self._state == "close" and char == "}":
                self._state = "end"
            else:
                self._state = "failed"
            self._pos += 1
        return events

    def _header(self, events: list[GatewayEvent]) -> None:
        match = _HEADER.match(self._buf)
        if match is None:
            start = self._buf.lstrip(_SPACE)
            if start and not start.startswith("{"):
                self._state = "failed"
        elif match[1] == "false":
            self._state = "refused"
            events.append(RefusalEvent(reason="INSUFFICIENT_CONTEXT"))
        else:
            self._state = "item"
            self._pos = match.end()

    def _item(self, events: list[GatewayEvent]) -> bool:
        """Release the sentence object at `_pos`; False while it is incomplete or broken."""
        try:
            value, end = _DECODER.raw_decode(self._buf, self._pos)
            sentence = _sentence(value)
        except json.JSONDecodeError:
            # Incomplete and never valid look the same: wait. A normal end is then malformed.
            return False
        except (ValueError, RecursionError):
            self._state = "failed"
            return False
        usable = [c for c in sentence.citations if c.source in self._passages]
        events.append(
            DeltaEvent(text=sentence.text, sentence=self._count, citation_count=len(usable))
        )
        events.extend(
            CitationEvent(
                source=c.source,
                chunk_id=self._passages[c.source].chunk_id,
                doc_version=self._passages[c.source].doc_version,
                quote=c.quote,
                sentence=self._count,
            )
            for c in usable
        )
        self._count += 1
        self._pos = end
        self._state = "sep"
        return True
