from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from src.llm_gateway.gateway import load_static_policy
from src.llm_gateway.transport import KongTransport
from tests.llm_gateway.support import (
    ANSWER,
    SCHEMA,
    FakeLedger,
    build_settings,
    collect,
    gateway_over,
    make_request,
    passage,
    sse_reply,
)

ROLE_MODELS = {
    "answer": "m-answer",
    "degrade": "m-degrade",
    "aux": "m-aux",
    "offline": "m-offline",
}


class Capture:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return sse_reply([ANSWER])

    @property
    def body(self) -> dict[str, Any]:
        assert len(self.requests) == 1
        return json.loads(self.requests[0].content)


async def test_request_body_exact() -> None:
    settings = build_settings()
    capture = Capture()
    request = make_request(
        settings,
        messages=[
            {"role": "user", "content": "Earlier?"},
            {"role": "assistant", "content": "Earlier answer."},
        ],
        passages=[
            passage("S1", "Text one.", title="Title one", section_path="1.2"),
            passage("S2", "Text two.", title="Title two", section_path="2"),
        ],
    )

    await collect(gateway_over(settings, capture), request)

    expected = {
        "model": "gpt-6.1-terra",
        "reasoning_effort": "none",
        "max_completion_tokens": 1200,
        "stream": True,
        "stream_options": {"include_usage": True},
        "store": False,
        "prompt_cache_options": {"mode": "explicit"},
        "messages": [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "Static policy.",
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ],
            },
            {"role": "user", "content": "Earlier?"},
            {"role": "assistant", "content": "Earlier answer."},
            {
                "role": "user",
                "content": (
                    "[S1] Title one | 1.2\nText one.\n\n"
                    "[S2] Title two | 2\nText two.\n\n"
                    "What is alpha? (as_of=2026-01-31, jurisdiction=CA, "
                    "answer only from the sources)"
                ),
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "cited_answer", "strict": True, "schema": SCHEMA},
        },
    }
    body = capture.body
    sent = capture.requests[0]
    assert sent.method == "POST"
    assert str(sent.url) == "http://localhost:8000/llm/answer"
    assert sent.headers["apikey"] == "unit-kong-llm-key"
    assert body == expected
    assert list(body) == list(expected)
    schema = body["response_format"]["json_schema"]["schema"]
    item = schema["properties"]["sentences"]["items"]
    assert list(schema["properties"]) == ["sufficient", "sentences"]
    assert list(item["properties"]) == ["text", "citations"]
    assert list(item["properties"]["citations"]["items"]["properties"]) == ["source", "quote"]
    assert sent.content.index(b'"sufficient"') < sent.content.index(b'"sentences"')


@pytest.mark.parametrize("role", ["answer", "degrade", "aux", "offline"])
async def test_cache_breakpoint(role: str) -> None:
    settings = build_settings()
    capture = Capture()

    await collect(gateway_over(settings, capture), make_request(settings, role))

    body = capture.body
    cached = role in ("answer", "degrade")
    assert body["prompt_cache_options"] == {"mode": "explicit"}
    assert capture.requests[0].content.count(b'"prompt_cache_breakpoint"') == (1 if cached else 0)
    part = {
        "type": "text",
        "text": "Static policy.",
        "prompt_cache_breakpoint": {"mode": "explicit"},
    }
    content = [part] if cached else "Static policy."
    assert body["messages"][0] == {"role": "system", "content": content}
    assert body["reasoning_effort"] == ("low" if role == "offline" else "none")


@pytest.mark.parametrize("role", list(ROLE_MODELS))
async def test_model_matches_route(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    for name, model in ROLE_MODELS.items():
        monkeypatch.setenv(f"{name.upper()}_MODEL", model)
    monkeypatch.setenv("RERANK_MODEL", ROLE_MODELS["aux"])
    settings = build_settings()
    capture = Capture()
    gateway = gateway_over(settings, capture)

    for other, model in ROLE_MODELS.items():
        if other == role:
            continue
        wrong = make_request(settings, role, model=model)
        with pytest.raises(ValueError):
            await collect(gateway, wrong)
    embeddings = make_request(settings, "embeddings", model=ROLE_MODELS[role])
    with pytest.raises(ValueError):
        await collect(gateway, embeddings)
    assert capture.requests == []

    await collect(gateway, make_request(settings, role))
    assert capture.requests[0].url.path == f"/llm/{role}"
    assert capture.body["model"] == ROLE_MODELS[role]


@pytest.mark.parametrize(
    ("status", "text", "calls"),
    [(200, "x", 1), (500, "x", 1), (200, "x" * 1_100_000, 0)],
    ids=["ok", "server_error", "over_cap"],
)
async def test_post_json(status: int, text: str, calls: int) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"data": [1]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        transport = KongTransport(build_settings(), http, FakeLedger())
        if status == 200 and calls:
            assert await transport.post_json("embeddings", {"input": text}, 5) == {"data": [1]}
        else:
            with pytest.raises(httpx.HTTPStatusError):
                await transport.post_json("embeddings", {"input": text}, 5)
    assert len(seen) == calls


def test_static_policy() -> None:
    text = load_static_policy()
    assert "informational only, no personalised advice; not an authorised firm" in text
    assert "180" in text
