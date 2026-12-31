"""The api edge (ADR-070, E2-T16): header strip, body limit, fuse, request id, SSE pass-through."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request
from starlette.types import Message, Receive, Scope, Send
from structlog.testing import capture_logs

from src.api.rate_limit import limit_chat
from src.auth.principal import get_principal
from src.main import create_app
from src.observability.logging import configure_logging
from tests.chat_pipeline.support import PRINCIPAL, FakeGateway, build_deps, finish, spin
from tests.helpers.fake_clock import FakeClock
from tests.llm_gateway.support import build_settings, gateway_over, sse_reply
from tests.unit.test_chat_route import build_app, client_of

JSON = "application/json"
FORGED = (
    "X-User-Id",
    "X-Tenant-Id",
    "X-Forwarded-User",
    "TraceParent",
    "X-FA-Tenant-Hash",
    "X-FA-Not-Listed",  # in no list: a strip of exact names must go red
    "X_User_Id",
)


def chat_headers(**extra: str) -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex, "content-type": JSON, **extra}


def body_of(size: int) -> bytes:
    """A chat body of exactly `size` bytes; its message stays under the pipeline's cap."""
    return b'{"message":"' + b"a" * (size - 14) + b'"}'


async def in_parts(raw: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(raw), 4096):
        yield raw[start : start + 4096]


async def test_forged_headers() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return sse_reply(["Alpha."])

    app = build_app(gateway=gateway_over(build_settings(), handler))

    @app.get("/echo")
    async def echo(request: Request) -> dict[str, str]:
        return dict(request.headers)

    forged = {name: f"forged-{name}" for name in FORGED}
    async with client_of(app) as client:
        seen = (await client.get("/echo", headers={**forged, "X-Control": "kept"})).json()
        assert [name for name in FORGED if name.lower() in seen] == []
        assert seen["x-control"] == "kept"

        response = await client.post(
            "/v1/chat", headers=chat_headers(**forged), json={"message": "What is alpha?"}
        )
        assert response.status_code == 200
        await finish(app.state.chat)

    assert captured
    for request in captured:
        assert not any("forged" in value for value in request.headers.values())
        assert b"forged" not in request.content
        assert request.headers["x-fa-request-id"] == response.headers["X-Request-Id"]


@pytest.mark.parametrize("chunked", [False, True])
async def test_body_limit(chunked: bool) -> None:
    calls: list[str] = []
    app = build_app(calls=calls)
    async with client_of(app) as client:

        async def post(size: int) -> httpx.Response:
            raw = body_of(size)
            assert len(raw) == size
            content = in_parts(raw) if chunked else raw
            response = await client.post("/v1/chat", headers=chat_headers(), content=content)
            assert ("content-length" in response.request.headers) is not chunked
            return response

        refused = await post(16_385)
        assert refused.status_code == 413, refused.text
        error = refused.json()["error"]
        assert (error["code"], error["retryable"]) == ("INPUT_TOO_LONG", False)
        assert error["request_id"]
        assert calls == []

        fits = await post(16_384)
        assert fits.status_code == 200, fits.text
        await finish(app.state.chat)


async def test_fuse(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "RATE_LIMIT_FUSE_CHAT_PER_MIN": "6",
        "RATE_LIMIT_FUSE_RESUME_PER_MIN": "1",
        "RATE_LIMIT_FUSE_OTHER_PER_MIN": "2",
        "API_WORKERS": "2",
    }.items():
        monkeypatch.setenv(name, value)
    clock = [6015.7]
    monkeypatch.setattr("src.api.edge.monotonic", lambda: clock[0])
    app = build_app()
    async with client_of(app) as client:

        async def chat() -> httpx.Response:
            return await client.post("/v1/chat", headers=chat_headers(), json={"message": "x"})

        for _ in range(5):
            assert (await client.get("/healthz")).status_code == 200
        for _ in range(3):
            assert (await chat()).status_code == 200
        over = await chat()
        assert over.status_code == 429, over.text
        error = over.json()["error"]
        assert (error["code"], error["retryable"]) == ("RATE_LIMITED", True)
        assert over.headers["Retry-After"] == "45"

        # Each group has its own counter, and a share below 1 is 1.
        events = f"/v1/chat/{uuid.uuid4()}/events"
        assert (await client.get(events)).status_code != 429
        assert (await client.get(events)).status_code == 429
        assert (await client.get("/v1/nothing")).status_code != 429
        assert (await client.get("/v1/nothing")).status_code == 429

        # The fuse runs before the token check.
        override = app.dependency_overrides.pop(get_principal)
        assert (await chat()).status_code == 429
        app.dependency_overrides[get_principal] = override

        clock[0] += 60
        assert (await chat()).status_code == 200
        # The method is part of the group: both count as "other", whose share is 1.
        assert (await client.get("/v1/chat")).status_code != 429
        assert (await client.post(events)).status_code == 429
        await finish(app.state.chat)


async def test_request_id(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RATE_LIMIT_FUSE_OTHER_PER_MIN", "1")
    app = build_app()

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    app.add_api_route("/v1/boom", boom)

    configure_logging(json_output=True)
    async with client_of(app) as client:

        async def returned(sent: str) -> str:
            response = await client.get("/healthz", headers={"X-Request-Id": sent})
            return response.headers["X-Request-Id"]

        for good in (str(uuid.uuid4()), str(uuid.uuid4()).upper()):
            assert await returned(good) == good

        braced, urn, control = (str(uuid.uuid4()) for _ in range(3))
        for sent, marker in (
            ("MARKER" * 100, "MARKER"),
            ("MARKER-not-a-uuid", "MARKER"),
            (f"{{{braced}}}", braced),
            (f"urn:uuid:{urn}", urn),
            (f"{control}\x01", control),
        ):
            capsys.readouterr()
            new = await returned(sent)
            assert new != sent
            assert str(uuid.UUID(new)) == new
            output = capsys.readouterr().out
            assert "http_request" in output
            assert marker not in output

        sent = str(uuid.uuid4())
        own = {"X-Request-Id": sent}
        too_long = await client.post(
            "/v1/chat", headers=chat_headers(**own), content=body_of(16_385)
        )
        assert (too_long.status_code, too_long.headers.get("X-Request-Id")) == (413, sent)
        # Both /v1/nothing calls must fall in one window.
        monkeypatch.setattr("src.api.edge.monotonic", lambda: 6000.0)
        await client.get("/v1/nothing", headers=own)
        limited = await client.get("/v1/nothing", headers=own)
        assert (limited.status_code, limited.headers.get("X-Request-Id")) == (429, sent)
        failed = await client.get("/boom", headers=own)
        assert (failed.status_code, failed.headers.get("X-Request-Id")) == (500, sent)
        assert "cache-control" not in failed.headers
        # The edge's own refusals and the 500 of a /v1/ route are not stored either.
        monkeypatch.setattr("src.api.edge.monotonic", lambda: 6060.0)
        crashed = await client.get("/v1/boom", headers=own)
        limited = await client.get("/v1/boom", headers=own)
        assert (crashed.status_code, limited.status_code) == (500, 429)
        for refused in (too_long, crashed, limited):
            assert refused.headers.get("cache-control") == "no-store"
        assert "cache-control" not in (await client.get("/healthz")).headers


async def test_ping_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    # Raw ASGI: httpx.ASGITransport gives the response only at its end.
    clock = FakeClock(monkeypatch)
    gateway = FakeGateway(pause_at=0)
    app = create_app()
    app.state.chat = build_deps(gateway=gateway)
    app.state.settings = app.state.chat.settings
    app.dependency_overrides[get_principal] = lambda: PRINCIPAL
    app.dependency_overrides[limit_chat] = lambda: None
    scope: Scope = {"type": "http", "method": "POST", "path": "/v1/chat", "query_string": b""}
    scope["headers"] = [(b"content-type", JSON.encode()), (b"idempotency-key", b"k1")]
    body = b'{"message":"What is alpha?"}'
    requests: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]
    sent: list[Message] = []

    async def receive() -> Message:
        if not requests:
            await asyncio.Event().wait()  # the client stays connected
        return requests.pop()

    async def send(message: Message) -> None:
        sent.append(message)

    def received() -> bytes:
        return b"".join(message.get("body", b"") for message in sent)

    task = asyncio.create_task(app(scope, receive, send))
    try:
        await gateway.paused.wait()
        await spin()
        assert b": ping" not in received()
        await clock.advance(16)
        assert b": ping\n\n" in received()
        assert not task.done()
        assert b"event: done" not in received()
    finally:
        gateway.resume.set()
        await task
        await finish(app.state.chat)
    assert sent[0]["status"] == 200
    assert b"x-request-id" in dict(sent[0]["headers"])
    assert b"event: done" in received()


async def test_disconnect_while_body_is_read() -> None:
    from src.api.edge import EdgeMiddleware

    called: list[str] = []
    sent: list[Message] = []

    async def stub(scope: Scope, receive: Receive, send: Send) -> None:
        called.append("app")

    messages: list[Message] = [
        {"type": "http.request", "body": b"{", "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        return messages.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    app = SimpleNamespace(state=SimpleNamespace(settings=build_settings()))
    scope: Scope = {"type": "http", "method": "POST", "path": "/v1/chat", "headers": [], "app": app}
    await EdgeMiddleware(stub)(scope, receive, send)
    assert (called, sent) == ([], [])


@pytest.mark.parametrize(("headers", "reads"), [([], 5), ([(b"content-length", b"16385")], 0)])
async def test_endless_body(headers: list[tuple[bytes, bytes]], reads: int) -> None:
    from src.api.edge import EdgeMiddleware

    called: list[str] = []
    read: list[int] = []
    sent: list[Message] = []

    async def stub(scope: Scope, receive: Receive, send: Send) -> None:
        called.append("app")

    async def receive() -> Message:
        read.append(1)
        if len(read) > 8:  # a broken stop must fail, not hang
            raise AssertionError("the body read did not stop")
        return {"type": "http.request", "body": b"a" * 4096, "more_body": True}

    async def send(message: Message) -> None:
        sent.append(message)

    app = SimpleNamespace(state=SimpleNamespace(settings=build_settings()))
    scope: Scope = {"type": "http", "method": "POST", "path": "/v1/chat", "app": app}
    scope["headers"] = headers
    await EdgeMiddleware(stub)(scope, receive, send)
    assert (len(read), sent[0]["status"], called) == (reads, 413, [])


async def test_failure_after_response_start() -> None:
    from src.api.edge import EdgeMiddleware

    sent: list[Message] = []

    async def stub(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        raise RuntimeError("mid-stream")

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {"type": "http", "method": "GET", "path": "/stream", "headers": []}
    with capture_logs() as logs:
        await EdgeMiddleware(stub)(scope, receive, send)
    assert sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert [entry["event"] for entry in logs] == ["http_request", "unhandled_error"]
