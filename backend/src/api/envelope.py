"""The error envelope of the HTTP API (arch 06 6.1)."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi.responses import JSONResponse
from pydantic import BaseModel


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str | None
    retryable: bool


class ErrorEnvelope(BaseModel):
    error: ErrorBody


def error_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    """The `responses=` of a route: the envelope on each of these statuses."""
    return {status: {"model": ErrorEnvelope} for status in statuses}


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
