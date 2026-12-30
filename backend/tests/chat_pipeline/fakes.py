"""An in-memory Valkey for the cache and the turn stream; blocking reads follow loop time."""

from __future__ import annotations

import asyncio
from typing import Any

from valkey.exceptions import ConnectionError as ValkeyConnectionError
from valkey.exceptions import ResponseError

Fields = dict[bytes, bytes]


def _order(entry_id: str | bytes) -> tuple[int, int]:
    text = entry_id.decode() if isinstance(entry_id, bytes) else entry_id
    ms, _, seq = text.partition("-")
    return int(ms), int(seq or 0)


def _bytes(value: Any) -> bytes:
    return value if isinstance(value, bytes) else str(value).encode()


class FakeValkey:
    def __init__(self, calls: list[str] | None = None) -> None:
        self.calls = [] if calls is None else calls
        self.data: dict[str, bytes] = {}
        self.streams: dict[str, list[tuple[bytes, Fields]]] = {}
        self.ttls: dict[str, int] = {}
        self.blocks: list[int | None] = []  # the `block` of each xread
        self.broken = False
        self.get_gate: asyncio.Event | None = None

    def _check(self) -> None:
        if self.broken:
            raise ValkeyConnectionError("down")

    async def get(self, name: str) -> bytes | None:
        self.calls.append("get")
        self._check()
        if self.get_gate is not None:
            await self.get_gate.wait()
        return self.data.get(name)

    async def set(self, name: str, value: str | bytes, ex: int | None = None) -> bool:
        self.calls.append("set")
        self._check()
        self.data[name] = _bytes(value)
        if ex is not None:
            self.ttls[name] = ex
        return True

    def add(self, name: str, fields: dict[str, Any], entry_id: str) -> bytes:
        """XADD: like the server, an id that does not grow is refused."""
        stream = self.streams.setdefault(name, [])
        if stream and _order(entry_id) <= _order(stream[-1][0]):
            raise ResponseError("The ID specified in XADD is equal or smaller than the top item")
        stream.append((entry_id.encode(), {_bytes(k): _bytes(v) for k, v in fields.items()}))
        return entry_id.encode()

    def pipeline(self) -> FakePipeline:
        return FakePipeline(self)

    async def xread(self, streams: dict[str, str], block: int | None = None) -> list[list[Any]]:
        self.blocks.append(block)
        self._check()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (block or 0) / 1000
        while True:
            found = [
                [name.encode(), entries]
                for name, cursor in streams.items()
                if (
                    entries := [
                        e for e in self.streams.get(name, []) if _order(e[0]) > _order(cursor)
                    ]
                )
            ]
            if found or block is None or loop.time() >= deadline:
                return found
            await asyncio.sleep(0.1)


class FakePipeline:
    def __init__(self, client: FakeValkey) -> None:
        self._client = client
        self._commands: list[tuple[str, tuple[Any, ...]]] = []

    async def __aenter__(self) -> FakePipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._commands.clear()

    def xadd(self, name: str, fields: dict[str, Any], id: str = "*") -> FakePipeline:  # noqa: A002 (valkey-py name)
        self._commands.append(("add", (name, fields, id)))
        return self

    def expire(self, name: str, time: int) -> FakePipeline:
        self._commands.append(("expire", (name, time)))
        return self

    async def execute(self) -> list[Any]:
        self._client._check()
        results: list[Any] = []
        for command, args in self._commands:
            if command == "add":
                results.append(self._client.add(*args))
            else:
                self._client.ttls[args[0]] = args[1]
                results.append(True)
        self._commands.clear()
        return results
