"""The error envelope of the HTTP API (arch 06 6.1)."""

from __future__ import annotations

import structlog
from fastapi.responses import JSONResponse


def error_response(
    status: int,
    code: str,
    message: str,
    retryable: bool,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    error = {
        "code": code,
        "message": message,
        "request_id": structlog.contextvars.get_contextvars().get("request_id"),
        "retryable": retryable,
    }
    return JSONResponse(status_code=status, content={"error": error}, headers=headers)
