"""A retry is paid only after `top_up` allows it (E2-T11)."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import httpx

from tests.llm_gateway.support import (
    ANSWER,
    AlwaysAllowBudget,
    build_settings,
    collect,
    error,
    gateway_over,
    make_request,
    sse_reply,
)

PASSAGES_ONLY = [
    {"type": "degraded", "reason": "retrieval_only"},
    {"type": "done", "stop_reason": "retrieval_only"},
]


class TopUps(AlwaysAllowBudget):
    def __init__(self, allowed: bool = True, raises: Exception | None = None) -> None:
        self.allowed = allowed
        self.raises = raises
        self.calls: list[tuple[UUID, UUID, Decimal]] = []

    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool:
        self.calls.append((tenant_id, turn_id, amount_usd))
        if self.raises is not None:
            raise self.raises
        return self.allowed


async def _call(budget: TopUps, role: str = "answer") -> tuple[list[httpx.Request], list[dict]]:
    settings = build_settings()
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500) if len(sent) == 1 else sse_reply([ANSWER])

    gateway = gateway_over(settings, handler, budget=budget)
    return sent, await collect(gateway, make_request(settings, role))


async def test_retry_needs_top_up() -> None:
    refused = TopUps(allowed=False)
    sent, events = await _call(refused)
    assert len(sent) == 1
    assert events == PASSAGES_ONLY  # the retry and then the fallback were refused (E2-T12)
    assert len(refused.calls) == 2

    allowed = TopUps()
    sent, events = await _call(allowed)
    assert len(sent) == 2
    assert events[-1]["type"] == "done"
    request = make_request(build_settings())
    tokens = len(sent[0].content)
    amount = (tokens * Decimal("1.25") + 1200 * Decimal("5.00")).scaleb(-6)
    assert allowed.calls == [(request.tenant_id, request.turn_id, amount)]

    broken = TopUps(raises=RuntimeError("budget store down"))
    sent, events = await _call(broken)
    assert len(sent) == 1
    assert events == PASSAGES_ONLY
    assert len(broken.calls) == 2

    aux = TopUps()
    sent, events = await _call(aux, "aux")
    assert len(sent) == 1
    assert events == [error("UNAVAILABLE")]
    assert aux.calls == []
