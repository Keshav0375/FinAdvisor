"""The gateway against a stub Kong: a real HTTP server on localhost, no OpenAI, no services."""

from __future__ import annotations

import asyncio
import json

import pytest

from src.llm_gateway.budget import AlwaysAllowBudget
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport, build_http_client
from tests.llm_gateway.support import (
    HEAD,
    S0,
    TAIL,
    FakeLedger,
    build_settings,
    collect,
    make_request,
    read_head,
    send_stream,
    sse_lines,
    stub_server,
)

pytestmark = pytest.mark.integration


async def test_answer_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, str]] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line, headers = await read_head(reader)
        body = json.loads(await reader.readexactly(int(headers["content-length"])))
        seen.append((request_line, headers.get("apikey", ""), body["model"]))
        await send_stream(writer, sse_lines([HEAD, S0[:12], S0[12:], TAIL]))

    async with stub_server(handle) as base_url:
        monkeypatch.setenv("KONG_LLM_BASE_URL", base_url)
        settings = build_settings()
        async with build_http_client() as http:
            gateway = LLMGateway(
                KongTransport(settings, http, FakeLedger()), settings, AlwaysAllowBudget()
            )
            events = await collect(gateway, make_request(settings))

    assert [event["type"] for event in events] == ["delta", "citation", "usage", "done"]
    assert seen == [("POST /llm/answer HTTP/1.1", "unit-kong-llm-key", "gpt-6.1-terra")]
