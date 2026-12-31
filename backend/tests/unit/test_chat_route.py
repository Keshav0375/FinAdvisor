"""The chat route without lifespan: error envelopes and stream headers (E2-T11)."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from src.api.rate_limit import limit_chat
from src.auth.principal import get_principal
from src.chat_pipeline.store import TurnStore
from src.errors import ApiError, AuthenticationError
from src.main import create_app
from tests.chat_pipeline.support import (
    PRINCIPAL,
    FakeSession,
    FakeStore,
    Stuck,
    build_deps,
    finish,
    spin,
)
from tests.helpers.fake_clock import FakeClock
from tests.llm_gateway.support import build_settings

KEY = {"Idempotency-Key": "k1"}


def build_app(**deps: Any) -> FastAPI:
    app = create_app()
    app.state.chat = build_deps(**deps)
    app.state.settings = app.state.chat.settings
    app.dependency_overrides[get_principal] = lambda: PRINCIPAL
    app.dependency_overrides[limit_chat] = lambda: None  # no app.state.valkey here
    return app


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def check_error(response: httpx.Response, status: int, code: str, retryable: bool) -> None:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert set(error) == {"code", "message", "request_id", "retryable"}
    assert (error["code"], error["retryable"]) == (code, retryable)
    assert error["request_id"] and error["message"]
    assert "MARKER" not in response.text


async def test_http_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []
    store = FakeStore(calls)
    app = build_app(calls=calls, store=store)
    # The 16,384-byte message is a 16,398-byte body: the edge passes it, the pipeline tests it.
    app.state.settings = app.state.chat.settings.model_copy(update={"request_max_bytes": 32768})
    async with client_of(app) as client:

        async def post(headers: dict[str, str] = KEY, **kwargs: Any) -> httpx.Response:
            return await client.post("/v1/chat", headers=headers, **kwargs)

        # 16,385 bytes, not characters.
        long = await post(json={"message": "\u00e9" * 8192 + "a"})
        check_error(long, 413, "INPUT_TOO_LONG", False)
        assert "open_turn" not in calls
        fits = await post(json={"message": "\u00e9" * 8192})
        assert fits.status_code == 200
        await finish(app.state.chat)
        calls.clear()

        json_type = {**KEY, "content-type": "application/json"}
        for raw in (
            rb'{"message":"MARKER\ud800"}',
            rb'{"message":"MARKER\u0000"}',
            rb'{"message":"MARKER',
            rb'{"message":"MARKER","extra":"MARKER"}',
            rb'{"message":""}',
        ):
            check_error(await post(json_type, content=raw), 422, "INVALID_REQUEST", False)
        for headers in ({}, {"Idempotency-Key": "a b"}, {"Idempotency-Key": "k" * 256}):
            response = await post(headers, json={"message": "MARKER"})
            check_error(response, 422, "INVALID_REQUEST", False)
        bad_turn = await client.get("/v1/chat/not-a-uuid/events")
        check_error(bad_turn, 422, "INVALID_REQUEST", False)
        assert calls == []

        async def broken(*args: Any, **kwargs: Any) -> None:
            raise OSError("MARKER")

        monkeypatch.setattr(store, "open_turn", broken)
        check_error(await post(json={"message": "MARKER"}), 503, "UNAVAILABLE", True)

        async def reused(*args: Any, **kwargs: Any) -> None:
            raise ApiError(409, "IDEMPOTENCY_KEY_REUSED", "Used with another request.")

        monkeypatch.setattr(store, "open_turn", reused)
        check_error(await post(json={"message": "x"}), 409, "IDEMPOTENCY_KEY_REUSED", False)

        def nobody() -> None:
            raise AuthenticationError("no bearer token")

        app.dependency_overrides[get_principal] = nobody
        check_error(await post(json={"message": "x"}), 401, "UNAUTHENTICATED", False)

    captured = capsys.readouterr()
    assert "MARKER" not in captured.out + captured.err
    assert "OSError" in captured.out  # the class name is logged


async def test_frozen_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store calls that are not inside the turn have their own limit."""
    clock = FakeClock(monkeypatch)
    stuck = Stuck()

    @contextlib.asynccontextmanager
    async def frozen() -> AsyncIterator[FakeSession]:
        session = FakeSession()
        session.execute = stuck  # type: ignore[attr-defined]
        yield session

    settings = build_settings()
    store = TurnStore(frozen, settings)  # type: ignore[arg-type]
    app = build_app(store=store)
    events_url = f"/v1/chat/{uuid.uuid4()}/events"

    async def answered(request: Any) -> httpx.Response:
        stuck.hanging.clear()
        task = asyncio.create_task(request)
        await asyncio.wait_for(stuck.hanging.wait(), 5)
        await clock.advance(settings.db_connect_timeout_s + 1)
        await spin()
        assert task.done()
        response: httpx.Response = task.result()
        return response

    try:
        async with client_of(app) as client:
            post = client.post("/v1/chat", json={"message": "x"}, headers=KEY)  # open_turn
            check_error(await answered(post), 503, "UNAVAILABLE", True)
            resume = client.get(events_url)  # seq0_status
            check_error(await answered(resume), 503, "UNAVAILABLE", True)

            async def done(*args: Any) -> str:
                return "done"

            fake = FakeStore()
            fake.seq0_status = done  # type: ignore[method-assign]
            fake.replay = store.replay  # type: ignore[method-assign]
            app.state.chat = build_deps(store=fake)
            replayed = await answered(client.get(events_url))
            assert replayed.status_code == 200
            assert b"event: error\n" in replayed.content
            assert b'"code":"UNAVAILABLE","retryable":true' in replayed.content.replace(b" ", b"")
    finally:
        stuck.release.set()
        await spin()


async def test_stream_headers() -> None:
    app = build_app()
    async with client_of(app) as client:
        response = await client.post("/v1/chat", json={"message": "What is alpha?"}, headers=KEY)
        await finish(app.state.chat)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert b"event: meta\n" in response.content
    assert b"event: done\n" in response.content
