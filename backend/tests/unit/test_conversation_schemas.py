"""Request checks and the cursor of the conversation and feedback routes (E2-T17)."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime

import pytest

from src.errors import ApiError
from tests.chat_pipeline.support import FakeDb
from tests.unit.test_chat_route import build_app, check_error, client_of


def _cursor_of(*parts: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(parts).encode()).decode()


async def test_validation_and_cursor() -> None:
    app = build_app()
    app.state.db = FakeDb()  # else 503 comes before the 422
    feedback = f"/v1/messages/{uuid.uuid4()}/feedback"
    bodies = (
        {"score": 0},
        {"score": "1"},
        {"score": 1.0},
        {"score": True},
        {"score": 1, "other": "MARKER"},
        {"score": 1, "comment": "x" * 2001},
        {"score": 1, "comment": "MARKER\x00"},
    )
    paths = (
        "/v1/conversations?cursor=bad",
        "/v1/conversations?cursor=",
        f"/v1/conversations?cursor={'a' * 201}",
        # The fake session cannot execute: a query before the decode would answer 503.
        f"/v1/conversations/{uuid.uuid4()}/messages?cursor=bad",
        "/v1/conversations/not-a-uuid",
    )
    async with client_of(app) as client:
        for body in bodies:
            check_error(await client.post(feedback, json=body), 422, "INVALID_REQUEST", False)
        surrogate = await client.post(
            feedback,
            content=b'{"score": 1, "comment": "\\ud800"}',
            headers={"Content-Type": "application/json"},
        )
        check_error(surrogate, 422, "INVALID_REQUEST", False)
        for path in paths:
            check_error(await client.get(path), 422, "INVALID_REQUEST", False)

    from src.conversations import decode_cursor, encode_cursor

    at, row_id = datetime(2026, 3, 4, 5, 6, 7, 891011, tzinfo=UTC), uuid.uuid4()
    assert decode_cursor(encode_cursor(at, row_id)) == (at, row_id)
    for cursor in (
        _cursor_of("2026-01-01T00:00:00", str(row_id)),  # naive time
        _cursor_of(at.isoformat(), 5),
        _cursor_of("0001-01-01T00:00:00+01:00", str(row_id)),
    ):
        with pytest.raises(ApiError) as raised:
            decode_cursor(cursor)
        assert (raised.value.status, raised.value.code) == (422, "INVALID_REQUEST")
