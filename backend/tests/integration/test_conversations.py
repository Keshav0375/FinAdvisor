"""The conversation, message and feedback routes over real Postgres with RLS (E2-T17).

The app and its helpers are those of `test_chat.py`: `run.who[0]` is the caller. Rows are written
and read back with an admin connection. Tenants A and B share the seeded row ids, so every new row
here gets a fresh id.
"""

from __future__ import annotations

import dataclasses
import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
import structlog
from sqlalchemy import TextClause
from sqlalchemy.dialects import postgresql
from valkey.asyncio import Valkey

from src.chat_pipeline import store
from src.ids import new_id, to_uuid
from tests.helpers import cognito
from tests.helpers.cognito import FakeJwks, claims, make_key, sign
from tests.integration.rls_support import World, principal, session
from tests.integration.test_chat import (
    Model,
    Running,
    Seed,
    capture_logs,
    error_of,
    frames,
    of,
    one,
    principal_of,
    running,
    seed,  # noqa: F401
    texts,
)
from tests.integration.test_v3_schema import _insert, _row

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

KEY = make_key("kid-1")
T = datetime(2026, 1, 1, tzinfo=UTC)
ITEM_FIELDS = {"id", "title", "created_at", "updated_at"}
MESSAGE_FIELDS = {
    "id",
    "turn_id",
    "role",
    "content",
    "status",
    "citations",
    "refusal_code",
    "retrieval_degraded",
    "steps",
    "created_at",
    "feedback_score",
}


async def _new(
    conn: asyncpg.Connection, table: str, ids: dict[str, uuid.UUID], **values: Any
) -> Any:
    """Insert a `_row` with `values` over it and return its id."""
    row = {**_row(table, ids), **values}
    await _insert(conn, table, row)
    return row["id"]


async def _conversation_with_turn(
    conn: asyncpg.Connection, ids: dict[str, uuid.UUID]
) -> tuple[uuid.UUID, uuid.UUID]:
    """A conversation of the seeded user with a question and an answer: its id and the answer id."""
    conversation = await _new(conn, "conversations", ids)
    turn = uuid.uuid4()
    mine = {**ids, "conversation": conversation}
    answer = uuid.uuid4()
    await _new(conn, "messages", mine, id=to_uuid(new_id()), turn_id=turn)
    await _new(conn, "messages", mine, id=answer, turn_id=turn, role="assistant")
    return conversation, answer


async def _walk(run: Running, path: str) -> list[list[dict[str, Any]]]:
    """The items of every page, following `next_cursor` until it is null."""
    pages: list[list[dict[str, Any]]] = []
    params: dict[str, str] = {}
    for _ in range(10):
        response = await run.client.get(path, params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"items", "next_cursor"}
        pages.append(body["items"])
        if body["next_cursor"] is None:
            return pages
        params = {"cursor": body["next_cursor"]}
    raise AssertionError("next_cursor never became null")


async def _listed(run: Running) -> dict[str, dict[str, Any]]:
    pages = await _walk(run, "/v1/conversations")
    return {item["id"]: item for page in pages for item in page}


async def _get(run: Running, path: str) -> Any:
    response = await run.client.get(path)
    assert response.status_code == 200, response.text
    return response.json()


async def _feedback(run: Running, message: Any, score: int, **body: Any) -> Any:
    return await run.client.post(f"/v1/messages/{message}/feedback", json={"score": score, **body})


def _finished_steps(events: Any) -> list[dict[str, Any]]:
    steps = []
    for data in of(events, "status"):
        if data["state"] == "start":
            continue
        if "facts" in data:
            facts = {k: v for k, v in data["facts"].items() if k != "sources"}
            data = {**data, "facts": facts}
        steps.append(data)
    return steps


async def test_me(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant, user = world.a["tenant"], world.a["user"]
    await conn.execute(
        "UPDATE users SET idp_sub = 'me-sub', role = 'advisor', tier = 3, jurisdictions = '{UK}' "
        "WHERE tenant_id = $1 AND id = $2",
        tenant,
        user,
    )
    # The token claims another role: the answer comes from the row.
    token = sign(KEY, claims(tenant, "me-sub", **{"custom:role": "admin"}))
    bearer = {"Authorization": f"Bearer {token}"}
    expected = {
        "user_id": str(user),
        "tenant_id": str(tenant),
        "display_name": None,
        "role": "advisor",
        "tier": 3,
        "jurisdictions": ["UK"],
    }
    env = {**cognito.ENV, "PRINCIPAL_CACHE_TTL_S": "0"}
    async with running(world, monkeypatch, seed, env=env) as run:
        run.app.dependency_overrides.clear()  # the real token path
        run.app.state.auth.verifier.jwks.client.fetch_data = FakeJwks([KEY]).fetch

        async def me() -> Any:
            response = await run.client.get("/v1/me", headers=bearer)
            assert response.status_code == 200, response.text
            assert response.headers.get("cache-control") == "no-store"
            return response.json()

        assert await me() == expected
        await conn.execute(
            "UPDATE users SET display_name = 'Ada Advisor' WHERE tenant_id = $1 AND id = $2",
            tenant,
            user,
        )
        assert await me() == {**expected, "display_name": "Ada Advisor"}

        # An admin's policy shows every user of the tenant: the name is still the caller's own.
        await _new(conn, "users", world.a, display_name="Colleague")
        await conn.execute(
            "UPDATE users SET role = 'admin' WHERE tenant_id = $1 AND id = $2", tenant, user
        )
        assert await me() == {**expected, "display_name": "Ada Advisor", "role": "admin"}

        anonymous = await run.client.get("/v1/me")
        assert error_of(anonymous, 401)["code"] == "UNAUTHENTICATED"


async def test_list_pages(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    distinct = await _new(conn, "users", world.a)
    equal = await _new(conn, "users", world.a)
    newest_first = []
    for n in range(25):
        conversation = await _new(
            conn,
            "conversations",
            {**world.a, "user": distinct},
            updated_at=T + timedelta(minutes=n),
            title="Stored title" if n == 24 else None,
        )
        newest_first.insert(0, str(conversation))
    tied = [
        await _new(conn, "conversations", {**world.a, "user": equal}, updated_at=T)
        for _ in range(25)
    ]

    async with running(world, monkeypatch, seed) as run:
        run.who[0] = principal_of(world.a, distinct)
        first, second = await _walk(run, "/v1/conversations")
        assert (len(first), len(second)) == (20, 5)
        assert [item["id"] for item in first + second] == newest_first
        assert all(set(item) == ITEM_FIELDS for item in first + second)
        assert first[0]["title"] == "Stored title"
        assert first[1]["title"] is None  # no message

        run.who[0] = principal_of(world.a, equal)
        first, second = await _walk(run, "/v1/conversations")
        assert (len(first), len(second)) == (20, 5)
        assert [item["id"] for item in first + second] == [str(c) for c in sorted(tied)[::-1]]


async def test_message_pages(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = await _new(conn, "conversations", world.a)
    mine = {**world.a, "conversation": conversation}
    # A lone question, then 26 pairs: one pair is split over the two pages.
    turns = [(uuid.uuid4(), "user")]
    for _ in range(26):
        turn = uuid.uuid4()
        turns += [(turn, "user"), (turn, "assistant")]
    rows = [(to_uuid(new_id()), turn, role) for turn, role in turns]
    for message_id, turn, role in random.sample(rows, len(rows)):
        await _new(conn, "messages", mine, id=message_id, turn_id=turn, role=role, created_at=T)

    async with running(world, monkeypatch, seed) as run:
        first, second = await _walk(run, f"/v1/conversations/{conversation}/messages")

    assert (len(first), len(second)) == (50, 3)
    items = first + second
    assert [(i["id"], i["turn_id"], i["role"]) for i in items] == [
        (str(m), str(t), r) for m, t, r in rows
    ]
    for item in items:
        assert set(item) == MESSAGE_FIELDS
        if item["role"] == "user":
            assert item["citations"] == [] and item["steps"] is None


async def test_messages_after_turn(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    question = (
        "What is the custody rule for client assets that an investment adviser holds under "
        "the current regulation?"
    )
    async with running(world, monkeypatch, seed, Model()) as run:
        events = frames(await run.post("k", message=question))
        meta = one(events, "meta")
        conversation = meta["conversation_id"]
        page = await _get(run, f"/v1/conversations/{conversation}/messages")
        item = await _get(run, f"/v1/conversations/{conversation}")
        listed = await _listed(run)

    assert page["next_cursor"] is None
    asked, answer = page["items"]
    assert set(asked) == set(answer) == MESSAGE_FIELDS
    assert (asked["role"], answer["role"]) == ("user", "assistant")
    assert asked["created_at"] == answer["created_at"]
    assert asked["turn_id"] == answer["turn_id"] == meta["turn_id"]
    assert asked["content"] == question
    assert answer["id"] == meta["message_id"]
    assert answer["content"] == " ".join(texts(events))
    assert (answer["status"], answer["refusal_code"]) == ("complete", None)
    assert answer["retrieval_degraded"] is False
    assert of(events, "citation")
    assert answer["citations"] == of(events, "citation")
    assert answer["steps"] == _finished_steps(events)
    assert asked["feedback_score"] is None and answer["feedback_score"] is None
    assert item == listed[conversation]
    assert set(item) == ITEM_FIELDS
    assert item["title"] == question[:80]


async def test_other_user_404(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, answer = await _conversation_with_turn(conn, world.a)
    colleague = await _new(conn, "users", world.a)
    admin = await _new(conn, "users", world.a, role="admin")
    path = f"/v1/conversations/{conversation}"
    count = "SELECT (SELECT count(*) FROM messages), (SELECT count(*) FROM feedback)"
    before = tuple(await conn.fetchrow(count))

    async with running(world, monkeypatch, seed) as run:
        # The owner sees it, so the refusals below are about the caller.
        assert (await _get(run, path))["id"] == str(conversation)
        assert len((await _get(run, f"{path}/messages"))["items"]) == 2
        for stranger in (
            principal_of(world.a, colleague),
            dataclasses.replace(principal_of(world.a, admin), role="admin"),
            principal_of(world.b),
        ):
            run.who[0] = stranger
            for response in (
                await run.client.get(path),
                await run.client.get(f"{path}/messages"),
                await run.client.delete(path),
                await _feedback(run, answer, 1),
            ):
                assert error_of(response, 404)["code"] == "NOT_FOUND"
                assert response.headers.get("cache-control") == "no-store"
            assert str(conversation) not in await _listed(run)

    deleted = "SELECT deleted_at FROM conversations WHERE id = $1"
    assert await conn.fetchval(deleted, conversation) is None
    assert tuple(await conn.fetchrow(count)) == before


async def test_soft_delete(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = Model()
    async with running(world, monkeypatch, seed, model) as run:
        meta = one(frames(await run.post("k1")), "meta")
        conversation = meta["conversation_id"]
        path = f"/v1/conversations/{conversation}"
        assert conversation in await _listed(run)
        rows = await conn.fetchval("SELECT count(*) FROM messages")

        deleted = await run.client.delete(path)
        assert (deleted.status_code, deleted.content) == (204, b"")

        assert conversation not in await _listed(run)
        for response in (
            await run.client.get(path),
            await run.client.get(f"{path}/messages"),
            await _feedback(run, meta["message_id"], 1),
            await run.post("k2", conversation_id=conversation),
            await run.client.delete(path),
        ):
            assert error_of(response, 404)["code"] == "NOT_FOUND"

    assert len(model.requests) == 1
    assert await conn.fetchval("SELECT count(*) FROM messages") == rows
    stamp = "SELECT deleted_at FROM conversations WHERE id = $1"
    assert await conn.fetchval(stamp, uuid.UUID(conversation)) is not None


async def test_feedback_upsert(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,  # noqa: F811
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stored = "SELECT score, comment FROM feedback WHERE message_id = $1"
    async with running(world, monkeypatch, seed, Model()) as run:
        first = one(frames(await run.post("k1")), "meta")
        answer = uuid.UUID(first["message_id"])
        messages = f"/v1/conversations/{first['conversation_id']}/messages"

        assert (await _feedback(run, answer, 1)).status_code == 204
        changed = await _feedback(run, answer, -1, comment="Call 212-555-0147, wrong source.")
        assert changed.status_code == 204, changed.text
        [row] = await conn.fetch(stored, answer)
        assert row["score"] == -1
        assert "[PHONE_REDACTED]" in row["comment"] and "555-0147" not in row["comment"]

        asked, answered = (await _get(run, messages))["items"]
        assert (asked["feedback_score"], answered["feedback_score"]) == (None, -1)
        on_question = await _feedback(run, asked["id"], 1)
        assert error_of(on_question, 404)["code"] == "NOT_FOUND"

        second = one(frames(await run.post("k2", "And for a second client?")), "meta")

        def boom(*_: Any, **__: Any) -> Any:
            raise RuntimeError("MARKER-redactor")

        monkeypatch.setattr(run.app.state.redactor, "redact", boom)
        capture_logs(monkeypatch)
        monkeypatch.setattr("src.conversations.log", structlog.get_logger())
        refused = await _feedback(run, second["message_id"], 1, comment="Good.")
        error = error_of(refused, 503)
        assert (error["code"], error["retryable"]) == ("GUARD_ERROR", False)
        assert "MARKER" not in refused.text

    out = capsys.readouterr()
    assert "redaction_failed" in out.out
    assert "MARKER" not in out.out + out.err
    assert await conn.fetch(stored, uuid.UUID(second["message_id"])) == []


def _index_names(plan: dict[str, Any]) -> set[str]:
    found = {plan["Index Name"]} if "Index Name" in plan else set()
    for child in plan.get("Plans", []):
        found |= _index_names(child)
    return found


async def test_query_plans(world: World, conn: asyncpg.Connection) -> None:
    """The reads of a chat turn and of the two lists can use their index, as `fa_app` under RLS."""
    from src import conversations

    ids = world.a
    turn = uuid.uuid4()
    for n in range(4):
        conversation = await _new(conn, "conversations", ids)
        mine = {**ids, "conversation": conversation}
        for role in ("user", "assistant"):
            await _new(conn, "messages", mine, role=role, **({"turn_id": turn} if n == 0 else {}))
    await _insert(conn, "turn_events", {**_row("turn_events", ids), "turn_id": turn})

    t = ids["tenant"]
    far, top = "9999-12-31 00:00:00+00", uuid.UUID(int=2**128 - 1)
    cases: list[tuple[TextClause, dict[str, Any], str]] = [
        (store._HISTORY, {"t": t, "c": conversation}, "messages_conversation_idx"),
        (store._SAVED, {"t": t, "turn": turn}, "messages_turn_idx"),
        (
            conversations._MESSAGES,
            {"t": t, "c": conversation, "after": uuid.UUID(int=0), "n": 51},
            "messages_conversation_idx",
        ),
        (conversations._LIST, {"t": t, "at": far, "id": top, "n": 21}, "conversations_list_idx"),
    ]
    async with session(world.database, "fa_app") as db, principal(db, t, ids["user"]):
        # A few rows would be read in full: the question is whether an index can serve.
        await db.execute("SET LOCAL enable_seqscan = off")
        await db.execute("SET LOCAL plan_cache_mode = force_generic_plan")
        for number, (statement, params, index) in enumerate(cases):
            compiled = statement.compile(dialect=postgresql.asyncpg.dialect())
            values = ", ".join(f"'{params[name]}'" for name in compiled.positiontup or [])
            await db.execute(f"PREPARE q_{number} AS {compiled}")
            raw = await db.fetchval(f"EXPLAIN (FORMAT JSON) EXECUTE q_{number}({values})")
            assert index in _index_names(json.loads(raw)[0]["Plan"]), (index, raw)
