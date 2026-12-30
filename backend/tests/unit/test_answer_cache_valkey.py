"""The Valkey answer cache when Valkey is down, silent or holds a bad value (arch 04 4.13)."""

from __future__ import annotations

import asyncio
import uuid

import pytest
import structlog
from structlog.testing import capture_logs

from src.cache import answer_cache
from src.cache.valkey import build_valkey
from src.config import Settings
from tests.test_service_gate import _closed_port

TENANT = uuid.UUID(int=1)
KEY = "ab" * 32
ANSWER = "a secret answer"
PASSWORD = "s3cret-pw"
CHUNK = str(uuid.UUID(int=2))


def _settings(monkeypatch: pytest.MonkeyPatch, url: str) -> Settings:
    monkeypatch.setenv("VALKEY_URL", url)
    return Settings(_env_file=None)  # type: ignore[call-arg]


class _Stored:
    """A client that holds one fixed value."""

    def __init__(self, value: bytes) -> None:
        self.value = value

    async def get(self, name: str) -> bytes:
        return self.value


class _Raising:
    """A client whose errors are not ValkeyError and quote the key and the value."""

    async def get(self, name: str) -> bytes:
        raise RuntimeError(f"{name} {ANSWER} {PASSWORD}")

    async def set(self, name: str, value: str, *, ex: int) -> None:
        raise RuntimeError(f"{name} {value} {PASSWORD}")


async def _put(client: object) -> None:
    citations = [{"chunk_id": CHUNK}]
    await answer_cache.put(
        client,  # type: ignore[arg-type]
        TENANT,
        KEY,
        ANSWER,
        citations,
        [uuid.UUID(int=7)],
        "complete",
        ttl_s=60,
    )


async def test_down_is_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"redis://:{PASSWORD}@127.0.0.1:{_closed_port()}/0"
    client = build_valkey(_settings(monkeypatch, url))
    monkeypatch.setattr(answer_cache, "log", structlog.get_logger())  # an uncached logger
    bad_values = [
        b"{not json",
        b"[1]",
        b"\xff",
        b'{"answer": "a secret answer", "citations": [{"chunk_id": 5}], "source_document_ids": []}',
        b'{"answer": "a secret answer", "citations": [{}], "source_document_ids": []}',
    ]
    try:
        with capture_logs() as entries:
            assert await answer_cache.get(client, TENANT, KEY) is None
            await _put(client)
            for value in bad_values:
                assert await answer_cache.get(_Stored(value), TENANT, KEY) is None, value  # type: ignore[arg-type]
            assert await answer_cache.get(_Raising(), TENANT, KEY) is None  # type: ignore[arg-type]
            await _put(_Raising())
    finally:
        await client.aclose()

    assert len(entries) == 4 + len(bad_values)
    for entry in entries:
        assert set(entry) == {"event", "log_level", "operation", "error_type"}, entry
        assert entry["event"] == "valkey_error"
    assert {entry["operation"] for entry in entries} == {"get", "put"}
    logged = repr(entries)
    for secret in (KEY, ANSWER, PASSWORD):
        assert secret not in logged


async def test_silent_server_is_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = build_valkey(_settings(monkeypatch, f"redis://127.0.0.1:{port}/0"))
    try:
        async with asyncio.timeout(1):  # the library default socket timeout is 5 s
            assert await answer_cache.get(client, TENANT, KEY) is None
    finally:
        await client.aclose()  # before the server: wait_closed waits for the handlers
        server.close()
        await server.wait_closed()


async def test_build_valkey_options(monkeypatch: pytest.MonkeyPatch) -> None:
    plain = build_valkey(_settings(monkeypatch, "redis://h:6379/0"))
    kwargs = plain.connection_pool.connection_kwargs
    assert kwargs["socket_connect_timeout"] == 0.05
    assert kwargs["socket_timeout"] == 0.05
    assert kwargs["retry"]._retries == 0
    assert "ssl_check_hostname" not in kwargs

    tls = build_valkey(_settings(monkeypatch, "rediss://u:p@h:6379/0"), socket_timeout_s=15)
    kwargs = tls.connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] == 15
    assert kwargs["ssl_check_hostname"] is True
