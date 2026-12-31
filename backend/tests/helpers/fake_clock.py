"""A frozen asyncio clock for tests: timers fire only when the test advances it."""

from __future__ import annotations

import asyncio

import pytest


class FakeClock:
    """Frozen loop time that only advance() moves."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = asyncio.get_running_loop()
        self.now = loop.time()
        monkeypatch.setattr(loop, "time", lambda: self.now)

    async def advance(self, seconds: float, step: float = 0.5) -> None:
        for _ in range(round(seconds / step)):
            self.now += step
            for _ in range(10):  # let due timers and the tasks they wake run
                await asyncio.sleep(0)
