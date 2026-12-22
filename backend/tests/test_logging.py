from __future__ import annotations

import json

import pytest
import structlog
from httpx import ASGITransport, AsyncClient

from src.errors import AuthorizationError, FinAdvisorError
from src.main import app
from src.observability.logging import configure_logging


def test_configure_logging_json() -> None:
    configure_logging(json_output=True)
    logger = structlog.get_logger()
    assert logger is not None


def test_configure_logging_console() -> None:
    configure_logging(json_output=False)
    logger = structlog.get_logger()
    assert logger is not None


def test_json_output_format(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(json_output=True)
    structlog.contextvars.clear_contextvars()
    logger = structlog.get_logger()
    logger.info("test_event", key="value")

    captured = capsys.readouterr()
    parsed = json.loads(captured.out.strip())
    assert parsed["event"] == "test_event"
    assert parsed["key"] == "value"
    assert "timestamp" in parsed
    assert parsed["level"] == "info"


def test_contextvars_binding(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(json_output=True)
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id="req-123", user_id="sarah_chen")
    logger = structlog.get_logger()
    logger.info("bound_event")

    captured = capsys.readouterr()
    parsed = json.loads(captured.out.strip())
    assert parsed["request_id"] == "req-123"
    assert parsed["user_id"] == "sarah_chen"
    structlog.contextvars.clear_contextvars()


def test_error_hierarchy() -> None:
    assert issubclass(AuthorizationError, FinAdvisorError)
    assert issubclass(FinAdvisorError, Exception)


@pytest.mark.asyncio
async def test_authorization_error_returns_403() -> None:

    from fastapi import APIRouter

    test_router = APIRouter()

    @test_router.get("/test-authz-error")
    async def trigger_authz_error() -> None:
        raise AuthorizationError("Not allowed")

    app.include_router(test_router, prefix="/api")

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/test-authz-error")
        assert resp.status_code == 403
        data = resp.json()
        assert data["error"] == "AuthorizationError"
        assert "Not allowed" in data["detail"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_unmapped_finadvisor_error_returns_500() -> None:
    from fastapi import APIRouter

    class _UnmappedError(FinAdvisorError): ...

    test_router = APIRouter()

    @test_router.get("/test-unmapped-error")
    async def trigger_unmapped_error() -> None:
        raise _UnmappedError("Not in the status map")

    app.include_router(test_router, prefix="/api")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/test-unmapped-error")
    assert resp.status_code == 500
    assert resp.json()["error"] == "_UnmappedError"


@pytest.mark.asyncio
async def test_unhandled_error_returns_500_generic() -> None:
    from fastapi import APIRouter

    test_router = APIRouter()

    @test_router.get("/test-unhandled-error")
    async def trigger_unhandled() -> None:
        raise RuntimeError("Something unexpected")

    app.include_router(test_router, prefix="/api")

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/test-unhandled-error")
        assert resp.status_code == 500
        data = resp.json()
        assert data["error"] == "InternalServerError"
        assert "unexpected" in data["detail"].lower()
        assert "Something unexpected" not in data["detail"]
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_request_context_middleware_sets_request_id() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/healthz", headers={"X-Request-Id": "custom-req-id"})
    assert resp.headers.get("X-Request-Id") == "custom-req-id"


@pytest.mark.asyncio
async def test_request_context_middleware_generates_request_id() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/healthz")
    request_id = resp.headers.get("X-Request-Id")
    assert request_id is not None
    assert len(request_id) > 0
