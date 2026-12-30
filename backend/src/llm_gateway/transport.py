"""The only code that sends HTTP to Kong (arch 12.1, ADR-054)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import httpx

from src.config import Settings
from src.llm_gateway.types import Role

# Mirrors KONG_NGINX_HTTP_CLIENT_MAX_BODY_SIZE=1m in kong/Dockerfile.
KONG_MAX_BODY_BYTES = 1_048_576


def build_http_client() -> httpx.AsyncClient:
    # A proxy taken from the environment would read the key and the prompts.
    return httpx.AsyncClient(trust_env=False)


class KongTransport:
    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http = http

    @contextlib.asynccontextmanager
    async def stream(self, role: Role, body: dict[str, Any]) -> AsyncIterator[httpx.Response]:
        """The open response, so the caller reads status, headers and the body as it arrives."""
        response = await self._send(role, body, stream=True)
        try:
            yield response
        finally:
            await response.aclose()

    async def post_json(self, role: Role, body: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        """One call, no retry. Raises `httpx.HTTPStatusError` on a non-2xx reply."""
        response = await self._send(role, body, stream=False, timeout_s=timeout_s)
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    async def _send(
        self,
        role: Role,
        body: dict[str, Any],
        *,
        stream: bool,
        timeout_s: float | None = None,
    ) -> httpx.Response:
        request = self._http.build_request(
            "POST",
            f"{self._settings.kong_llm_base_url.rstrip('/')}/{role}",
            json=body,
            headers={"apikey": self._settings.kong_llm_api_key.get_secret_value().strip()},
            timeout=httpx.USE_CLIENT_DEFAULT if timeout_s is None else timeout_s,
        )
        # Answered here, not by Kong: its early 413 can be lost as a ReadError and then retried.
        if len(request.content) > KONG_MAX_BODY_BYTES:
            return httpx.Response(413, request=request)
        return await self._http.send(request, stream=stream)
