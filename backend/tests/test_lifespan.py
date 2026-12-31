from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
import pytest
import structlog
from fastapi import FastAPI

from src.llm_gateway.transport import KongTransport
from src.main import lifespan
from tests.llm_gateway.support import FakeLedger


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
async def test_lifespan_puts_one_valkey_client_on_state_and_closes_it() -> None:
    client = MagicMock(aclose=AsyncMock())
    blocking = MagicMock(aclose=AsyncMock())  # for XREAD: its socket timeout allows a block
    with patch("src.main.build_valkey", side_effect=[client, blocking]) as build:
        app = await _enter_lifespan()

    assert app.state.valkey is client
    assert app.state.valkey_stream is blocking
    assert [c.kwargs for c in build.call_args_list] == [{}, {"socket_timeout_s": 15.0}]
    assert client.mock_calls == [call.aclose()]  # no connect or ping at boot
    assert blocking.mock_calls == [call.aclose()]


@pytest.mark.asyncio
async def test_lifespan_builds_and_closes_the_clients(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A fresh logger, so the line goes to the stream `capsys` holds now.
    monkeypatch.setattr("src.main.log", structlog.get_logger())
    http = httpx.AsyncClient()
    valkeys = [MagicMock(aclose=AsyncMock()), MagicMock(aclose=AsyncMock())]
    with (
        patch("src.main.build_valkey", side_effect=valkeys),
        patch("src.main.build_http_client", return_value=http),
    ):
        app = await _enter_lifespan()

    chat = app.state.chat
    transport = chat.gateway._transport
    assert isinstance(transport, KongTransport)
    assert chat.embedder._transport is transport
    assert chat.reranker._transport is transport
    from src.llm_gateway.budget import TenantBudget

    assert isinstance(chat.budget, TenantBudget)
    assert chat.budget is chat.gateway._budget
    # The budget asks the transport that sends what may have been billed.
    assert chat.budget._transport is chat.gateway._transport
    assert chat.db is app.state.db
    assert chat.redactor is app.state.redactor
    assert (chat.valkey, chat.valkey_stream) == tuple(valkeys)
    assert chat.turns == set()
    assert http.is_closed
    assert "verification_off" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_shutdown_drains_ledger_writes() -> None:
    gate = asyncio.Event()
    ledger = FakeLedger(gate=gate)  # a write is still running when the lifespan ends
    reply = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"usage": {"prompt_tokens": 1000}})
    )
    valkeys = [MagicMock(aclose=AsyncMock()), MagicMock(aclose=AsyncMock())]
    app = FastAPI()
    with (
        patch("src.main.build_engine", return_value=MagicMock()),
        patch("src.main.create_redactor", return_value=MagicMock()),
        patch("src.main.build_valkey", side_effect=valkeys),
        patch("src.main.build_http_client", return_value=httpx.AsyncClient(transport=reply)),
        patch("src.main.Ledger", return_value=ledger),
    ):
        async with lifespan(app):
            transport = app.state.chat.gateway._transport
            await transport.post_json("embeddings", {"model": "m", "input": "x"}, 5)
            assert ledger.rows == []
            # Under SHUTDOWN_DRAIN_S, and longer than an exit without a drain takes.
            asyncio.get_running_loop().call_later(0.5, gate.set)

    assert len(ledger.rows) == 1
