from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from fastapi import FastAPI

from src.main import lifespan


async def _enter_lifespan() -> FastAPI:
    app = FastAPI()
    # DB engine and the redactor are not under test here; no network is touched.
    with (
        patch("src.main.build_engine", return_value=MagicMock()),
        patch("src.main.create_redactor", return_value=MagicMock()),
    ):
        async with lifespan(app):
            pass
    return app


@pytest.mark.asyncio
async def test_starts_without_anthropic_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY")

    app = await _enter_lifespan()

    assert app.state.settings.anthropic_api_key is None
    assert not hasattr(app.state, "llm_client")


@pytest.mark.asyncio
async def test_lifespan_puts_one_valkey_client_on_state_and_closes_it() -> None:
    client = MagicMock(aclose=AsyncMock())
    with patch("src.main.build_valkey", return_value=client) as build:
        app = await _enter_lifespan()

    assert app.state.valkey is client
    build.assert_called_once()
    assert client.mock_calls == [call.aclose()]  # no connect or ping at boot
