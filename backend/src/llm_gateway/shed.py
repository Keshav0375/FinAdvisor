"""The token shed ladder (arch 12.15): one level per model, from the provider's own replies."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from src.llm_gateway.openai_adapter import usage_event
from src.llm_gateway.types import Role

# Arch 12.15; no config key names them.
TEST_AFTER_S = 10.0
# A nonsense header must not keep a model off for every tenant; a real longer limit just 429s again.
MAX_LEVEL_S = 3600.0
_LOW_PARTS = 5  # "low": under a fifth of the token limit is left
_DURATION = re.compile(r"(?:\d+(?:\.\d+)?(?:ms|d|h|m|s))+")  # `120ms`, `1s`, `6m0s`
_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|d|h|m|s)")
_UNIT_S = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


@dataclass
class _Level:
    limited: bool  # a 429 started it
    refused: bool  # a real 429: no degrade call either
    until: float | None  # None: ends after a healthy reply
    started: float
    tested: float


class ShedLadder:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._levels: dict[str, _Level] = {}

    def level(self, model: str) -> _Level | None:
        level = self._levels.get(model)
        if level is not None and level.until is not None and self._clock() >= level.until:
            del self._levels[model]
            return None
        return level

    def allows(self, role: Role, model: str) -> bool:
        """Whether this call may go out. With no end time, one test call every `TEST_AFTER_S`."""
        level = self.level(model)
        if level is None or (role == "degrade" and not level.refused):
            return True
        now = self._clock()
        if level.until is None and now - level.tested >= TEST_AFTER_S:
            level.tested = now
            return True
        return False

    def observe(self, role: Role, model: str, response: httpx.Response) -> None:
        """One provider reply; Kong's own replies must not reach this."""
        usage = usage_event({}, response.headers)
        limit, remaining = usage.ratelimit_limit_tokens, usage.ratelimit_remaining_tokens
        low = (
            limit is not None
            and limit > 0
            and remaining is not None
            and remaining * _LOW_PARTS < limit
        )
        limited = response.status_code == 429
        slow_down = limited and _error_code(response) == "slow_down"
        refused = limited and role in ("degrade", "aux") and not slow_down
        now = self._clock()
        level = self.level(model)
        if refused or slow_down or low:
            if (
                level is not None
                and (level.until is not None or now - level.started < TEST_AFTER_S)
                and ((level.limited and not limited) or (level.refused and not refused))
            ):
                return  # a late reply of an earlier call must not shorten or weaken a 429's level
            wait = _number(response.headers.get("retry-after")) if limited else None
            if wait is None:
                wait = _seconds(usage.ratelimit_reset_tokens)
            until = None if wait is None else now + min(wait, MAX_LEVEL_S)
            self._levels[model] = _Level(limited, refused, until, now, now)
        elif (
            response.is_success
            and level is not None
            and level.until is None
            and now - level.started >= TEST_AFTER_S
        ):
            del self._levels[model]


def _error_code(response: httpx.Response) -> object:
    try:
        return response.json()["error"]["code"]
    except (httpx.StreamError, ValueError, RecursionError, LookupError, TypeError):
        return None


def _number(text: str | None) -> float | None:
    try:
        value = float(text or "")
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _seconds(text: str | None) -> float | None:
    if text is None or not _DURATION.fullmatch(text):
        return None
    total = sum(float(number) * _UNIT_S[unit] for number, unit in _PART.findall(text))
    return total if math.isfinite(total) else None
