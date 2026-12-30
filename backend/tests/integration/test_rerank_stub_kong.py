"""The reranker against a stub Kong: a real HTTP server on localhost, no OpenAI, no services."""

from __future__ import annotations

import asyncio
import json

import pytest

from src.llm_gateway.transport import KongTransport, build_http_client
from src.retrieval import rerank
from tests.llm_gateway.support import FakeLedger, build_settings, read_head, stub_server

pytestmark = pytest.mark.integration


async def test_rerank_through_stub_kong(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, str]] = []
    delay = 0.0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line, headers = await read_head(reader)
        body = json.loads(await reader.readexactly(int(headers["content-length"])))
        seen.append((request_line, headers.get("apikey", ""), body["model"]))
        await asyncio.sleep(delay)
        scores = [{"id": i, "score": s} for i, s in enumerate((10, 90, 50))]
        message = {"content": json.dumps({"scores": scores}), "refusal": None}
        reply = json.dumps(
            {
                "choices": [{"message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        ).encode()
        head = (
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(reply)}\r\nConnection: close\r\n\r\n"
        )
        writer.write(head.encode() + reply)
        await writer.drain()

    async def call(base_url: str) -> list[tuple[int, float]]:
        monkeypatch.setenv("KONG_LLM_BASE_URL", base_url)
        settings = build_settings()
        async with build_http_client() as http:
            client = rerank.LunaRerankClient(KongTransport(settings, http, FakeLedger()), settings)
            return await client.rerank("q", ["a", "b", "c"])

    async with stub_server(handle) as base_url:
        assert await call(base_url) == [(0, 0.1), (1, 0.9), (2, 0.5)]
        assert seen == [("POST /llm/aux HTTP/1.1", "unit-kong-llm-key", "gpt-6-luna")]

        delay = 0.5
        monkeypatch.setenv("RERANK_TIMEOUT_MS", "100")
        with pytest.raises(rerank.RerankUnavailable):
            await call(base_url)
