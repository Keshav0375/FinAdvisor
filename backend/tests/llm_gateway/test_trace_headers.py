"""The `X-FA-*` headers and `traceparent` that every Kong request carries (E2-T15, ADR-054)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog

from src.llm_gateway.transport import KongTransport
from src.observability.tracing import user_hash
from tests.llm_gateway.support import (
    ANSWER,
    FakeLedger,
    build_settings,
    collect,
    drain,
    gateway_over,
    make_request,
    sse_reply,
)

TENANT = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
OTHER_TENANT = UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee")
TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-00f067aa0ba902b7-01"
BODY: dict[str, Any] = {"model": "text-embedding-3-small", "input": "hi"}
METHODS = ("stream", "post_json")


@pytest.fixture(autouse=True)
def clean_context() -> Iterator[None]:
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


def fa_headers(request: httpx.Request) -> dict[str, str]:
    return {name: value for name, value in request.headers.items() if name.startswith("x-fa-")}


async def send(method: str, role: str = "aux", **keywords: Any) -> httpx.Request:
    """One call through the transport; the request it sent."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        transport = KongTransport(build_settings(), http, FakeLedger())
        if method == "stream":
            async with transport.stream(role, BODY, **keywords) as response:  # type: ignore[arg-type]
                await response.aread()
        else:
            await transport.post_json(role, BODY, 5, **keywords)  # type: ignore[arg-type]
        await drain(transport)
    assert len(sent) == 1
    return sent[0]


async def gateway_send(role: str) -> httpx.Request:
    """One answer through the gateway, which takes the values from `GatewayRequest`."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return sse_reply([ANSWER])

    settings = build_settings()
    gateway = gateway_over(settings, handler)
    await collect(gateway, make_request(settings, role))
    await drain(gateway._transport)
    assert len(sent) == 1
    return sent[0]


async def test_headers_sent() -> None:
    for role in ("answer", "degrade"):
        request = await gateway_send(role)
        assert fa_headers(request) == {
            "x-fa-request-id": "req-1",
            "x-fa-tenant-hash": user_hash(str(TENANT)),
            "x-fa-prompt-version": "static_policy_v1",
            "x-fa-trace-sample": "1",
        }, role

    for method, role in (("stream", "aux"), ("post_json", "embeddings")):
        request = await send(method, role, request_id="req-2", tenant_id=TENANT, prompt_version="p")
        assert fa_headers(request) == {
            "x-fa-request-id": "req-2",
            "x-fa-tenant-hash": user_hash(str(TENANT)),
            "x-fa-trace-sample": "1",
        }, method

    with structlog.contextvars.bound_contextvars(request_id="req-ctx", tenant_id=str(TENANT)):
        for method in METHODS:
            request = await send(method)
            assert request.headers.get("x-fa-request-id") == "req-ctx", method
            assert request.headers.get("x-fa-tenant-hash") == user_hash(str(TENANT)), method

    request = await send("post_json", "embeddings")
    assert fa_headers(request) == {"x-fa-trace-sample": "1"}
    assert "traceparent" not in request.headers

    with structlog.contextvars.bound_contextvars(traceparent=TRACEPARENT):
        for method in METHODS:
            request = await send(method)
            assert request.headers.get("traceparent") == TRACEPARENT, method


@pytest.mark.parametrize("method", METHODS)
async def test_sample_flag(method: str) -> None:
    request = await send(method)
    assert request.headers.get("x-fa-trace-sample") == "1"

    for value, want in ((False, "0"), (True, "1"), (0, "1"), ("false", "1")):
        with structlog.contextvars.bound_contextvars(trace_sample=value):
            request = await send(method)
        assert request.headers.get("x-fa-trace-sample") == want, repr(value)


async def test_tenant_hash() -> None:
    request = await send("post_json", "embeddings", tenant_id=OTHER_TENANT)
    assert request.headers.get("x-fa-tenant-hash") == user_hash(str(OTHER_TENANT))

    with structlog.contextvars.bound_contextvars(tenant_id=str(TENANT)):
        request = await send("post_json", "embeddings")
    assert request.headers.get("x-fa-tenant-hash") == user_hash(str(TENANT))

    request = await gateway_send("answer")
    assert request.headers.get("x-fa-tenant-hash") == user_hash(str(TENANT))


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    "bad",
    ["a\nb", "é", "x" * 129, "a ", "a b"],
    ids=["newline", "non_ascii", "too_long", "trailing_space", "inner_space"],
)
async def test_unsafe_header_values_dropped(method: str, bad: str) -> None:
    # Absence, not a raise: MockTransport skips the h11 checks.
    with structlog.contextvars.bound_contextvars(traceparent=bad):
        request = await send(method, request_id=bad)
    assert "x-fa-request-id" not in request.headers
    assert "traceparent" not in request.headers
    # The control: the headers are built at all, so the absence above means "left out".
    assert request.headers.get("x-fa-trace-sample") == "1"
