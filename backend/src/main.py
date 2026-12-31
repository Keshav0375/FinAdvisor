from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from src.api.envelope import error_response
from src.auth.principal import build_auth
from src.cache.valkey import build_valkey
from src.cells import load_directory
from src.chat_pipeline.pipeline import ChatDeps
from src.chat_pipeline.store import TurnStore
from src.chat_pipeline.turn_stream import STREAM_SOCKET_TIMEOUT_S
from src.config import Settings
from src.db.rls import UnsafeRoleError, assert_role_safe
from src.db.session import build_engine, dispose_engine
from src.errors import (
    AuthenticationError,
    AuthorizationError,
    AuthUnavailableError,
    DirectoryInvalid,
    FinAdvisorError,
    WrongCellError,
)
from src.llm_gateway.budget import AlwaysAllowBudget
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.meter import Ledger
from src.llm_gateway.transport import KongTransport, build_http_client
from src.observability.logging import RequestContextMiddleware, configure_logging
from src.observability.tracing import init_tracing
from src.pii import create_redactor
from src.retrieval.embeddings import EmbedClient, InMemoryEmbeddingCache
from src.retrieval.rerank import LunaRerankClient
from src.retrieval.retriever import Retriever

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
# Shutdown: how long past the turn deadline running turns may save and settle, and how long the
# turns cancelled after that get for the same. Both fit `stop_grace_period` in docker-compose.yml.
SHUTDOWN_GRACE_S = 4.0
SHUTDOWN_CANCEL_S = 9.0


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

    app.state.valkey = build_valkey(settings)

    app.state.tracer = init_tracing(settings)

    app.state.valkey_stream = build_valkey(settings, socket_timeout_s=STREAM_SOCKET_TIMEOUT_S)
    turns: set[asyncio.Task[None]] = set()
    async with build_http_client() as http:
        transport = KongTransport(settings, http, Ledger(app.state.db))
        budget = AlwaysAllowBudget()
        app.state.chat = ChatDeps(
            settings=settings,
            db=app.state.db,
            store=TurnStore(app.state.db, settings),
            redactor=app.state.redactor,
            budget=budget,
            gateway=LLMGateway(transport, settings, budget),
            embedder=EmbedClient(settings, transport, InMemoryEmbeddingCache()),
            make_retriever=lambda session, embedder: Retriever(session, embedder, settings),
            reranker=LunaRerankClient(transport, settings),
            valkey=app.state.valkey,
            valkey_stream=app.state.valkey_stream,
            turns=turns,
        )
        log.warning("verification_off", effect="only the presence of a citation is checked")
        log.info("app_startup_complete")
        yield
        # Let running turns save and settle while their clients are open. A turn past the wait is
        # cancelled, which makes it end, save and settle; neither wait outlasts its own limit.
        if turns:
            _, pending = await asyncio.wait(
                set(turns), timeout=settings.turn_deadline_s + SHUTDOWN_GRACE_S
            )
            if pending:
                for task in pending:
                    task.cancel()
                # `gather` keeps the CancelledError of those tasks out of the lifespan.
                await asyncio.wait(
                    {asyncio.gather(*pending, return_exceptions=True)}, timeout=SHUTDOWN_CANCEL_S
                )

    if app.state.tracer is not None:
        app.state.tracer.shutdown()
    await dispose_engine(app.state.db)
    await app.state.valkey_stream.aclose()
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
    app = FastAPI(
        title="FinAdvisor API",
        lifespan=lifespan,
        # FastAPI's own telemetry can log exception text, which may hold a question.
        telemetry={"tracing": False, "metrics": False, "logs": False, "operation_spans": False},
    )

    app.add_middleware(RequestContextMiddleware)
    app.middleware("http")(request_logging_middleware)

    app.add_exception_handler(FinAdvisorError, finadvisor_exception_handler)
    for auth_error in _AUTH_ERRORS:
        app.add_exception_handler(auth_error, auth_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    from src.api.chat import router as chat_router
    from src.api.probes import router as probes_router

    app.include_router(probes_router)
    app.include_router(chat_router)

    return app


async def auth_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    status, code, message, retryable = _AUTH_ERRORS[type(exc)]  # type: ignore[index]
    log.warning("auth_rejected", reason=str(exc), status=status, path=request.url.path)
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return error_response(status, code, message, retryable, headers)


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
