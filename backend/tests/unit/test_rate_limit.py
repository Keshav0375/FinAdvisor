"""Request limits without a Valkey server: fail open, and INCR + EXPIRE in one MULTI (E2-T14)."""

from __future__ import annotations

from typing import Any

import pytest
import structlog
import valkey.asyncio.client
from pydantic import SecretStr
from structlog.testing import capture_logs

from src.api import rate_limit
from src.cache.valkey import build_valkey
from tests.chat_pipeline.support import PRINCIPAL
from tests.llm_gateway.support import build_settings
from tests.test_service_gate import _closed_port

MINUTE = 29_000_000
USER_KEY = f"fa:rl:{PRINCIPAL.tenant_id}:{PRINCIPAL.user_id}:{MINUTE}"
TENANT_KEY = f"fa:rl:{PRINCIPAL.tenant_id}:{MINUTE}"


class _Raising:
    """A client whose error is not a ValkeyError and quotes a key."""

    def pipeline(self) -> Any:
        raise RuntimeError(f"fa:rl:{PRINCIPAL.tenant_id}:{PRINCIPAL.user_id}")


async def test_fails_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rate_limit, "log", structlog.get_logger())  # an uncached logger
    settings = build_settings().model_copy(
        update={"valkey_url": SecretStr(f"redis://127.0.0.1:{_closed_port()}/0")}
    )
    client = build_valkey(settings)
    try:
        with capture_logs() as entries:
            assert await rate_limit.check_rate_limit(client, settings, PRINCIPAL) is None
            assert await rate_limit.check_rate_limit(_Raising(), settings, PRINCIPAL) is None  # type: ignore[arg-type]
    finally:
        await client.aclose()

    # The whole list: a key name, an id or a message in any entry fails.
    assert entries == [
        {"event": "rate_limit_unavailable", "log_level": "warning", "error_type": name}
        for name in ("ConnectionError", "RuntimeError")
    ]


async def test_one_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[bool, list[tuple[Any, ...]]]] = []

    async def fake(pipe: Any, raise_on_error: bool = True) -> list[int]:
        sent.append((pipe.is_transaction, [args for args, _ in pipe.command_stack]))
        return [1, True]

    monkeypatch.setattr(valkey.asyncio.client.Pipeline, "execute", fake)
    monkeypatch.setattr("src.api.rate_limit.time", lambda: MINUTE * 60 + 15.7)
    settings = build_settings()
    client = build_valkey(settings)
    try:
        await rate_limit.check_rate_limit(client, settings, PRINCIPAL)
    finally:
        await client.aclose()

    assert sent == [
        (True, [("INCRBY", USER_KEY, 1), ("EXPIRE", USER_KEY, 120)]),
        (True, [("INCRBY", TENANT_KEY, 1), ("EXPIRE", TENANT_KEY, 120)]),
    ]
