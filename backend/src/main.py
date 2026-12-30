from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import anthropic
import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from src.auth.principal import build_auth
from src.cache.valkey import build_valkey
from src.cells import load_directory
from src.config import Settings
from src.db.rls import UnsafeRoleError, assert_role_safe
from src.db.session import build_engine
from src.errors import (
    AuthenticationError,
    AuthorizationError,
    AuthUnavailableError,
    DirectoryInvalid,
    FinAdvisorError,
    WrongCellError,
)
from src.observability.logging import RequestContextMiddleware, configure_logging
from src.observability.tracing import init_tracing
from src.pii import create_redactor

log = structlog.get_logger()

_ERROR_STATUS_MAP: dict[type[FinAdvisorError], int] = {
    AuthorizationError: 403,
}
# status, code, message, retryable (arch 06 error envelope); the message is fixed.
_AUTH_ERRORS: dict[type[FinAdvisorError], tuple[int, str, str, bool]] = {
    AuthenticationError: (401, "UNAUTHENTICATED", "Authentication is required.", False),
    AuthUnavailableError: (503, "UNAVAILABLE", "Authentication is temporarily unavailable.", True),
    WrongCellError: (421, "WRONG_CELL", "This request was sent to the wrong cell.", False),
}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging(json_output=True)

    settings = Settings()
    app.state.settings = settings

    if settings.home_cell not in load_directory():
        log.error("startup_refused_unknown_cell", home_cell=settings.home_cell)
        raise DirectoryInvalid("HOME_CELL is not in the cell directory")

    app.state.db = build_engine(settings)
    log.info(
        "db_pool_initialized",
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
        pool_size=settings.db_pool_size,
    )

    await _check_db_role(app, settings)

    app.state.auth = build_auth(settings)
    if app.state.auth is None:
        log.warning("auth_not_configured", effect="protected routes answer 503")

    app.state.redactor = create_redactor(settings)
    log.info("pii_redactor_initialized", mode=settings.pii_mode)

    app.state.llm_client = anthropic.AsyncAnthropic(
        api_key=settings.anthropic_api_key.get_secret_value(),
        base_url=settings.anthropic_base_url,
    )
    log.info("llm_client_initialized", base_url=settings.anthropic_base_url)

    app.state.valkey = build_valkey(settings)

    app.state.tracer = init_tracing(settings)

    log.info("app_startup_complete")
    yield

    if app.state.tracer is not None:
        app.state.tracer.shutdown()
    await app.state.valkey.aclose()
    log.info("app_shutdown")


async def _check_db_role(app: FastAPI, settings: Settings) -> None:
    """Refuse to start as a role that RLS does not bind.

    A database that cannot be asked does not stop the start: /readyz runs the same check and keeps
    the instance out of service until it passes.
    """
    try:
        async with asyncio.timeout(settings.db_connect_timeout_s):
            async with app.state.db() as session:
                await assert_role_safe(session)
    except UnsafeRoleError as exc:
        log.error("startup_refused_unsafe_db_role", problems=str(exc))
        raise
    except Exception as exc:
        log.warning("startup_db_role_unchecked", error_type=type(exc).__name__)


def create_app() -> FastAPI:
    app = FastAPI(title="FinAdvisor API", lifespan=lifespan)

    app.add_middleware(RequestContextMiddleware)
    app.middleware("http")(request_logging_middleware)

    app.add_exception_handler(FinAdvisorError, finadvisor_exception_handler)
    for auth_error in _AUTH_ERRORS:
        app.add_exception_handler(auth_error, auth_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    from src.api.probes import router as probes_router

    app.include_router(probes_router)

    return app


async def auth_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    status, code, message, retryable = _AUTH_ERRORS[type(exc)]  # type: ignore[index]
    log.warning("auth_rejected", reason=str(exc), status=status, path=request.url.path)
    error = {
        "code": code,
        "message": message,
        "request_id": structlog.contextvars.get_contextvars().get("request_id"),
        "retryable": retryable,
    }
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(status_code=status, content={"error": error}, headers=headers)


async def finadvisor_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, FinAdvisorError)
    status = _ERROR_STATUS_MAP.get(type(exc), 500)

    log.error(
        "finadvisor_error",
        error_type=type(exc).__name__,
        detail=str(exc),
        path=request.url.path,
    )

    return JSONResponse(
        status_code=status,
        content={"error": type(exc).__name__, "detail": str(exc)},
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    log.error(
        "unhandled_error",
        error_type=type(exc).__name__,
        detail=str(exc),
        path=request.url.path,
        exc_info=True,
    )

    return JSONResponse(
        status_code=500,
        content={"error": "InternalServerError", "detail": "An unexpected error occurred."},
    )


async def request_logging_middleware(
    request: Request,
    call_next: Callable[[Request], Coroutine[Any, Any, Response]],
) -> Response:
    start = time.perf_counter()

    try:
        response: Response = await call_next(request)
    except Exception:
        duration_ms = (time.perf_counter() - start) * 1000
        log.error(
            "unhandled_error",
            method=request.method,
            path=request.url.path,
            duration_ms=round(duration_ms, 1),
            exc_info=True,
            **getattr(request.state, "log_ids", {}),
        )
        return JSONResponse(
            status_code=500,
            content={"error": "InternalServerError", "detail": "An unexpected error occurred."},
        )

    duration_ms = (time.perf_counter() - start) * 1000
    log.info(
        "http_request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=round(duration_ms, 1),
        **getattr(request.state, "log_ids", {}),
    )
    return response


app = create_app()
