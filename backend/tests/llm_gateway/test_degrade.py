"""Terra, then luna, then passages only (E2-T12)."""

from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest

from src.config import Settings
from src.llm_gateway.budget import Budget
from src.llm_gateway.gateway import LLMGateway
from tests.chat_pipeline.support import build_deps, cache_names, run
from tests.llm_gateway.support import (
    USAGE_EVENT,
    A,
    B,
    Event,
    FakeLedger,
    ManualClock,
    build_settings,
    collect,
    done,
    drain,
    error,
    gateway_over,
    make_request,
)
from tests.llm_gateway.test_retry import drop_after_delta, ok, read_error, status
from tests.llm_gateway.test_retry_top_up import TopUps

D1: Event = {"type": "degraded", "reason": "answer_model_unavailable"}
D2: Event = {"type": "degraded", "reason": "retrieval_only"}
DR = done("retrieval_only")
ANSWERED = [*A, *B, USAGE_EVENT, done("stop")]


class Kong:
    """One reply factory per route; keeps each request."""

    def __init__(self, answer: Any = ok, degrade: Any = ok, aux: Any = ok) -> None:
        self.answer = answer
        self.degrade = degrade
        self.aux = aux
        self.requests: list[httpx.Request] = []
        self._taken = 0

    def __call__(self, request: httpx.Request) -> Any:
        self.requests.append(request)
        return getattr(self, request.url.path.rsplit("/", 1)[-1])()

    def take(self) -> list[str]:
        """The routes called since the last `take`."""
        new = self.requests[self._taken :]
        self._taken = len(self.requests)
        return [request.url.path.rsplit("/", 1)[-1] for request in new]


class Held:
    """A reply that waits for `release`."""

    def __init__(self, then: Any = ok) -> None:
        self.then = then
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self) -> httpx.Response:
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        response: httpx.Response = self.then()
        return response


async def entered(held: Held) -> None:
    async with asyncio.timeout(5):
        await held.entered.wait()


def build(
    kong: Kong, budget: Budget | None = None, ledger: FakeLedger | None = None
) -> tuple[Settings, LLMGateway, ManualClock]:
    settings = build_settings()
    clock = ManualClock()
    return settings, gateway_over(settings, kong, ledger, budget, clock), clock


async def trip(settings: Settings, gateway: LLMGateway, kong: Kong) -> None:
    """Open terra's breaker: three turns of 500, the third one stops at the fifth failure."""
    kong.answer = status(500)
    for _ in range(3):
        await collect(gateway, make_request(settings))
    kong.take()


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.llm_gateway.gateway.RETRY_BACKOFF_S", 0)


pytestmark = pytest.mark.usefixtures("no_backoff")


async def test_terra_to_luna() -> None:
    kong = Kong(answer=status(500))
    settings = build_settings()
    gateway = gateway_over(settings, kong)

    events = await collect(gateway, make_request(settings))

    assert events == [D1, *ANSWERED]
    assert kong.take() == ["answer", "answer", "degrade"]
    assert b'"model":"gpt-6-luna"' in kong.requests[-1].content


async def test_open_breaker_skips_terra() -> None:
    kong = Kong()
    settings, gateway, _ = build(kong)
    await trip(settings, gateway, kong)

    events = await collect(gateway, make_request(settings))

    assert events == [D1, *ANSWERED]
    assert kong.take() == ["degrade"]


async def test_retrieval_only() -> None:
    kong = Kong(answer=status(500), degrade=status(500))
    settings = build_settings()

    events = await collect(gateway_over(settings, kong), make_request(settings))

    assert events == [D1, D2, DR]
    assert kong.take() == ["answer", "answer", "degrade", "degrade"]


async def test_no_degrade_mid_stream() -> None:
    kong = Kong(answer=drop_after_delta)
    settings = build_settings()

    events = await collect(gateway_over(settings, kong), make_request(settings))

    assert events == [*A, error("UPSTREAM_INTERRUPTED")]
    assert kong.take() == ["answer"]


class AllowOnce(TopUps):
    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool:
        await super().top_up(tenant_id, turn_id, amount_usd)
        return len(self.calls) == 1


@pytest.mark.parametrize("how", ["allow_then_refuse", "always_refuse"])
async def test_fallback_needs_top_up(how: str) -> None:
    budget = AllowOnce() if how == "allow_then_refuse" else TopUps(allowed=False)
    kong = Kong(answer=status(500))
    settings = build_settings()

    events = await collect(gateway_over(settings, kong, budget=budget), make_request(settings))

    assert events == [D2, DR]
    assert len(budget.calls) == 2
    if how == "always_refuse":
        assert kong.take() == ["answer"]
        return
    assert kong.take() == ["answer", "answer"]
    # The luna body that was not sent: the same call made directly on the degrade role.
    direct = Kong()
    await collect(gateway_over(settings, direct), make_request(settings, "degrade"))
    size = len(direct.requests[0].content)
    amount = (size * Decimal("0.125") + 1200 * Decimal("0.50")).scaleb(-6)
    assert budget.calls[1][2] == amount


async def test_transport_error_degrades() -> None:
    kong = Kong(answer=read_error)
    settings = build_settings()

    events = await collect(gateway_over(settings, kong), make_request(settings))

    assert events == [D1, *ANSWERED]
    assert kong.take() == ["answer", "answer", "degrade"]


async def test_fallback_saved_cached_and_metered_as_luna() -> None:
    ledger = FakeLedger()
    gateway = gateway_over(build_settings(), Kong(answer=status(500)), ledger)
    deps = build_deps(gateway=gateway)

    await run(deps)
    await drain(gateway._transport)

    assert deps.store.saved[0].model == "gpt-6-luna"  # type: ignore[attr-defined]
    assert cache_names(deps) == []
    assert [row["model"] for row in ledger.rows] == ["gpt-6-luna"]


async def _swallow_a_cancel() -> None:
    task = asyncio.current_task()
    assert task is not None
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.sleep(0)


class CancelledTopUp(TopUps):
    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool:
        await _swallow_a_cancel()
        return await super().top_up(tenant_id, turn_id, amount_usd)


# id -> (terra's status, where the cancel is swallowed, top_up calls)
CANCELS = {
    "before_retry_top_up": (500, "handler", 0),
    "before_retry": (500, "top_up", 1),
    "before_fallback_top_up": (429, "handler", 0),
    "before_fallback": (429, "top_up", 1),
}


@pytest.mark.parametrize("case", list(CANCELS))
async def test_cancel_starts_no_new_call(case: str) -> None:
    code, where, top_ups = CANCELS[case]

    async def swallowing() -> httpx.Response:
        await _swallow_a_cancel()
        return httpx.Response(code)

    budget = CancelledTopUp() if where == "top_up" else TopUps()
    kong = Kong(answer=swallowing if where == "handler" else status(code))
    settings = build_settings()
    gateway = gateway_over(settings, kong, budget=budget)
    task = asyncio.create_task(collect(gateway, make_request(settings)))

    with pytest.raises(asyncio.CancelledError):
        await task

    assert kong.take() == ["answer"]
    assert len(budget.calls) == top_ups


@pytest.mark.parametrize("why", ["shed", "breaker"])
async def test_skipped_terra_needs_no_top_up(why: str) -> None:
    budget = TopUps()
    kong = Kong()
    settings, gateway, _ = build(kong, budget)
    if why == "breaker":
        await trip(settings, gateway, kong)
    else:
        low = {"x-ratelimit-limit-tokens": "500000", "x-ratelimit-remaining-tokens": "99999"}
        kong.answer = lambda: httpx.Response(429, headers=low)
        await collect(gateway, make_request(settings))
        kong.take()
    budget.calls.clear()

    events = await collect(gateway, make_request(settings))

    assert events == [D1, *ANSWERED]
    assert kong.take() == ["degrade"]
    assert budget.calls == []


async def test_terra_400_does_not_degrade() -> None:
    kong = Kong(answer=status(400))
    settings = build_settings()

    events = await collect(gateway_over(settings, kong), make_request(settings))

    assert events == [error("UNAVAILABLE")]
    assert kong.take() == ["answer"]
