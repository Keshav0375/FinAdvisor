"""A full gateway ends the stream with `error BUSY` (E2-T12)."""

from __future__ import annotations

import json

from tests.chat_pipeline.support import QUESTION, FakeGateway, cache_names, finish
from tests.unit.test_chat_route import KEY, build_app, client_of


async def test_error_busy() -> None:
    from src.errors import Busy  # here, so the file still collects without it

    def busy() -> None:
        raise Busy

    calls: list[str] = []
    app = build_app(calls=calls, gateway=FakeGateway(calls=calls, on_start=busy))
    deps = app.state.chat

    async with client_of(app) as client:
        response = await client.post("/v1/chat", json={"message": QUESTION}, headers=KEY)
    await finish(deps)

    assert response.status_code == 200
    lines = response.text.splitlines()
    data = next(line for line in lines[lines.index("event: error") :] if line.startswith("data: "))
    assert json.loads(data.removeprefix("data: ")) == {"code": "BUSY", "retryable": True}
    assert deps.store.saved[0].status == "failed"
    assert calls.count("settle") == 1
    assert cache_names(deps) == []
    assert "set" not in calls
