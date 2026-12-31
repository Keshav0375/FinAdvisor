"""Degrade and shed over real HTTP to a stub Kong: no OpenAI, no services (E2-T12)."""

from __future__ import annotations

import asyncio

import pytest

from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport, build_http_client
from tests.chat_pipeline.support import build_deps, run
from tests.llm_gateway.support import (
    ANSWER,
    AlwaysAllowBudget,
    FakeLedger,
    build_settings,
    collect,
    drain,
    make_request,
    read_head,
    send_stream,
    sse_lines,
    stub_server,
)

pytestmark = pytest.mark.integration


async def test_degrade_and_shed_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    routes: list[str] = []
    terra_down = True
    low = {"x-ratelimit-limit-tokens": "500000", "x-ratelimit-remaining-tokens": "99999"}

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line, headers = await read_head(reader)
        await reader.readexactly(int(headers["content-length"]))
        route = request_line.split()[1].rsplit("/", 1)[-1]
        routes.append(route)
        if route == "answer" and terra_down:
            writer.write(
                b"HTTP/1.1 500 Internal Server Error\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            return
        await send_stream(writer, sse_lines([ANSWER]), low if route == "answer" else None)

    async with stub_server(handle) as base_url:
        monkeypatch.setenv("KONG_LLM_BASE_URL", base_url)
        settings = build_settings()
        async with build_http_client() as http:
            transport = KongTransport(settings, http, FakeLedger())
            gateway = LLMGateway(transport, settings, AlwaysAllowBudget())
            deps = build_deps(gateway=gateway)

            events = await run(deps)
            first, routes[:] = list(routes), []
            terra_down = False
            await collect(gateway, make_request(settings))
            second, routes[:] = list(routes), []
            await collect(gateway, make_request(settings))
            await drain(transport)

    shown = [e.event for e in events if e.event in ("degraded", "delta", "done", "error")]
    assert shown == ["degraded", "delta", "delta", "done"]
    assert deps.store.saved[0].model == "gpt-6-luna"  # type: ignore[attr-defined]
    assert first == ["answer", "answer", "degrade"]
    assert second == ["answer"]
    assert routes == ["degrade"]
