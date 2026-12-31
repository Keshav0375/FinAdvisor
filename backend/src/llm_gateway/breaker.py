"""One circuit breaker per model (arch 12.3): many failures in a short time stop the calls."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import Literal

# Arch 12.3; no config key names it.
OPEN_S = 30.0

CallKind = Literal["call", "probe"]


class Breaker:
    def __init__(self, fails: int, window_s: float, clock: Callable[[], float]) -> None:
        self._window_s = window_s
        self._clock = clock
        self._times: deque[float] = deque(maxlen=fails)
        self._opened: float | None = None
        self._probing = False

    @property
    def blocked(self) -> bool:
        if self._opened is None:
            return False
        return self._probing or self._clock() - self._opened < OPEN_S

    def start(self) -> CallKind | None:
        """Before each attempt. None: make no request. Every other answer needs one `finish`."""
        if self.blocked:
            return None
        if self._opened is None:
            return "call"
        self._probing = True
        return "probe"

    def finish(self, kind: CallKind, ok: bool | None) -> None:
        """`ok` None: the attempt says nothing about the model (429, 4xx, cancel)."""
        if kind == "probe":
            self._probing = False
            if ok:
                self._opened = None
                self._times.clear()
            elif ok is False:
                self._opened = self._clock()
        elif ok is False and self._opened is None:  # a slow old call never extends an open time
            now = self._clock()
            self._times.append(now)
            if len(self._times) == self._times.maxlen and now - self._times[0] <= self._window_s:
                self._opened = now
