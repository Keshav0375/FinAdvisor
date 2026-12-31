"""The chat route and a whole turn over real Postgres and Valkey (E2-T11).

The app runs with its own lifespan as `fa_app`. Retrieval, rerank, embed and budget are fakes; the
model is a cassette or a handler behind the real gateway. Each test reads the rows with an admin
connection and the bytes the client got.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import json
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import date, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
import structlog
from fastapi import FastAPI
from valkey.asyncio import Valkey

from src.auth.principal import Principal, get_principal
from src.cache import answer_cache
from src.cache.valkey import build_valkey
from src.config import Settings
from src.llm_gateway.gateway import PROMPT_VERSION
from src.llm_gateway.types import ErrorEvent, RefusalEvent
from src.main import create_app, lifespan
from src.retrieval.interfaces import Passage
from tests.chat_pipeline.support import (
    DONE,
    FakeBudget,
    FakeEmbedder,
    FakeGateway,
    FakeReranker,
    FakeRetriever,
    answer_events,
    cited,
    hanging_gateway,
)
from tests.conftest import TEST_VALKEY_URL, VALKEY_TEST_TIMEOUT_S
from tests.helpers.http_replay import replay  # noqa: F401
from tests.integration.rls_support import World, password
from tests.integration.test_v3_schema import _insert, _row, _years
from tests.llm_gateway.support import chunk, gateway_over, reply, sse_reply
from tests.test_migrations import _admin_url

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("postgres_available")]

QUESTION = "What is the custody rule?"
ANSWER = "Alpha. Beta."
PASSAGE_TEXTS = (
    ("1.1", "Rule: q one applies."),
    ("2.3", "Also q two holds."),
    ("4.5", "A third passage that nothing cites."),
)
STREAM_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}


# ---------------------------------------------------------------------------
# The answer the model sends
# ---------------------------------------------------------------------------


def sentence(text: str, source: str | None, quote: str = "") -> dict[str, Any]:
    citations = [] if source is None else [{"source": source, "quote": quote}]
    return {"text": text, "citations": citations}


ALPHA = sentence("Alpha.", "S1", "q one")
BETA = sentence("Beta.", "S2", "q two")


def answered(*sentences: dict[str, Any]) -> httpx.Response:
    return sse_reply([json.dumps({"sufficient": True, "sentences": list(sentences)})])


def interrupted() -> httpx.Response:
    """One whole cited sentence, then the body ends."""
    content = '{"sufficient":true,"sentences":[' + json.dumps(ALPHA)
    return reply([chunk({"content": content})])


class Model:
    """The Kong side of the real gateway: the scripted replies, the last one repeated."""

    def __init__(self, *replies: Callable[[], httpx.Response]) -> None:
        self.replies = list(replies) or [lambda: answered(ALPHA, BETA)]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.replies[min(len(self.requests), len(self.replies)) - 1]()


# ---------------------------------------------------------------------------
# What the client got
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Frame:
    seq: int
    event: str
    data: dict[str, Any]


def frames(response: httpx.Response) -> list[Frame]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    for name, value in STREAM_HEADERS.items():
        assert response.headers[name] == value
    found = []
    for block in response.content.decode().split("\n\n"):
        lines = [line for line in block.split("\n") if line and not line.startswith(":")]
        fields = dict(line.split(": ", 1) for line in lines)
        if fields.get("event"):
            found.append(Frame(int(fields["id"]), fields["event"], json.loads(fields["data"])))
    assert [f.seq for f in found] == list(range(found[0].seq, found[0].seq + len(found)))
    return found


def of(events: Sequence[Frame], name: str) -> list[dict[str, Any]]:
    return [f.data for f in events if f.event == name]


def one(events: Sequence[Frame], name: str) -> dict[str, Any]:
    [data] = of(events, name)
    return data


def texts(events: Sequence[Frame]) -> list[str]:
    return [d["text"] for d in of(events, "delta")]


def error_of(response: httpx.Response, status: int) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/json")
    error = response.json()["error"]
    assert set(error) == {"code", "message", "request_id", "retryable"}
    return error


# ---------------------------------------------------------------------------
# Seeds and the running app
# ---------------------------------------------------------------------------


async def add_chunk(
    conn: asyncpg.Connection,
    ids: dict[str, uuid.UUID],
    section_path: str,
    content: str,
    title: str = "Custody rules",
    versions: Sequence[tuple[Any, str]] = ((_years(2020, None), "active"),),
) -> tuple[Passage, uuid.UUID, list[uuid.UUID]]:
    """A document with `versions` (valid range, status) and one chunk of its last version."""
    document = {**_row("documents", ids), "title": title, "licence_class": "public"}
    await _insert(conn, "documents", document)
    found = []
    for valid_range, status in versions:
        version = _row("document_versions", {**ids, "document": document["id"]})
        version.update(valid_range=valid_range, status=status)
        await _insert(conn, "document_versions", version)
        found.append(version["version_id"])
    row = _row("chunks", {**ids, "document": document["id"], "version": found[0]})
    row.update(
        version_last_id=found[-1],
        section_path=section_path,
        content=content,
        valid_range=_years(2020, None),
    )
    await _insert(conn, "chunks", row)
    passage = Passage(
        chunk_id=row["id"],
        doc_version=found[-1],
        section_path=section_path,
        text=content,
        rrf=0.03,
        parent_id=None,
    )
    return passage, document["id"], found


@dataclasses.dataclass
class Seed:
    passages: list[Passage]
    documents: list[uuid.UUID]


async def allow_egress(conn: asyncpg.Connection, world: World) -> None:
    await conn.execute(
        "UPDATE tenants SET llm_egress_ack = true, monthly_budget_usd = 100 WHERE id = $1",
        world.a["tenant"],
    )


@pytest.fixture
async def seed(world: World, conn: asyncpg.Connection) -> Seed:
    await allow_egress(conn, world)
    added = [await add_chunk(conn, world.a, path, text) for path, text in PASSAGE_TEXTS]
    return Seed([a[0] for a in added], [a[1] for a in added])


def principal_of(ids: dict[str, uuid.UUID], user: uuid.UUID | None = None) -> Principal:
    return Principal(ids["tenant"], user or ids["user"], "sub", "advisor", 2, ("US", "UK"))


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclasses.dataclass
class Running:
    app: FastAPI
    client: httpx.AsyncClient
    who: list[Principal]  # the caller of the next request
    calls: list[str]  # of the budget, retriever, reranker and a fake gateway

    async def post(self, key: str, message: str = QUESTION, **body: Any) -> httpx.Response:
        response = await self.client.post(
            "/v1/chat", json={"message": message, **body}, headers={"Idempotency-Key": key}
        )
        await self.finish()
        return response

    async def resume(self, turn_id: str, last_event_id: int | None = None) -> httpx.Response:
        headers = {} if last_event_id is None else {"Last-Event-ID": str(last_event_id)}
        return await self.client.get(f"/v1/chat/{turn_id}/events", headers=headers)

    async def finish(self) -> None:
        """Wait for the turn tasks: the stream writer ends after the response."""
        while turns := set(self.app.state.chat.turns):
            await asyncio.wait(turns)


def set_env(world: World, monkeypatch: pytest.MonkeyPatch, **env: str) -> None:
    url = _admin_url()
    values = {
        "DB_HOST": str(url.host),
        "DB_PORT": str(url.port or 5432),
        "DB_NAME": world.database,
        "DB_USER": "fa_app",
        "DB_PASSWORD": password("fa_app"),
        "VALKEY_URL": TEST_VALKEY_URL,
        **env,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    # The same limits for the app's two clients; the keyword of a call still wins (XREAD, 15 s).
    monkeypatch.setattr("src.cache.valkey._CONNECT_TIMEOUT_S", VALKEY_TEST_TIMEOUT_S)
    patient = functools.partial(build_valkey, socket_timeout_s=VALKEY_TEST_TIMEOUT_S)
    monkeypatch.setattr("src.main.build_valkey", patient)


def build_app(
    world: World,
) -> tuple[FastAPI, list[Principal]]:
    app = create_app()
    who = [principal_of(world.a)]
    app.dependency_overrides[get_principal] = lambda: who[0]
    return app, who


def fake_models(
    app: FastAPI,
    seed: Seed,
    model: Model | FakeGateway | None,
    calls: list[str],
    **deps: Any,
) -> None:
    """Keep the store, stream and redactor the lifespan built; `model=None` keeps its gateway."""
    fields: dict[str, Any] = {
        "make_retriever": FakeRetriever(seed.passages, calls=calls),
        "reranker": FakeReranker(calls),
        "embedder": FakeEmbedder(calls),
        "budget": FakeBudget(calls),
    }
    if isinstance(model, Model):
        fields["gateway"] = gateway_over(app.state.settings, model)
    elif model is not None:
        fields["gateway"] = model
    app.state.chat = dataclasses.replace(app.state.chat, **{**fields, **deps})


def client_of(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@contextlib.asynccontextmanager
async def running(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    seed: Seed,
    model: Model | FakeGateway | None = None,
    env: dict[str, str] | None = None,
    calls: list[str] | None = None,
    **deps: Any,
) -> AsyncIterator[Running]:
    set_env(world, monkeypatch, **(env or {}))
    app, who = build_app(world)
    calls = [] if calls is None else calls
    async with lifespan(app):
        fake_models(app, seed, model, calls, **deps)
        async with client_of(app) as client:
            run = Running(app, client, who, calls)
            try:
                yield run
            finally:
                await run.finish()


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------


async def messages(conn: asyncpg.Connection, turn_id: str) -> dict[str, dict[str, Any]]:
    """The message rows of a turn by role."""
    rows = await conn.fetch("SELECT * FROM messages WHERE turn_id = $1", uuid.UUID(turn_id))
    found = {row["role"]: dict(row) for row in rows}
    assert len(found) == len(rows)
    return found


async def seq0(conn: asyncpg.Connection, turn_id: str) -> dict[str, Any]:
    """The one `turn_events` row of a turn."""
    [row] = await conn.fetch("SELECT * FROM turn_events WHERE turn_id = $1", uuid.UUID(turn_id))
    assert row["seq"] == 0
    return {**dict(row), "data": json.loads(row["data"])}


async def counts(conn: asyncpg.Connection) -> dict[str, int]:
    return {
        table: await conn.fetchval(f"SELECT count(*) FROM {table}")
        for table in ("conversations", "messages", "turn_events", "outbox")
    }


async def check_saved(
    conn: asyncpg.Connection, events: Sequence[Frame], status: str = "complete"
) -> dict[str, Any]:
    """The assistant row holds what the client was sent, and seq 0 the end state."""
    meta = one(events, "meta")
    rows = await messages(conn, meta["turn_id"])
    assert set(rows) == {"user", "assistant"}
    saved = rows["assistant"]
    assert str(saved["id"]) == meta["message_id"]
    assert str(saved["conversation_id"]) == meta["conversation_id"]
    assert saved["status"] == status
    assert saved["content"] == " ".join(texts(events))
    assert json.loads(saved["citations"]) == of(events, "citation")
    steps = []
    for data in of(events, "status"):
        if data["state"] != "start":
            if "facts" in data:  # a copy: callers use `events` again
                facts = {k: v for k, v in data["facts"].items() if k != "sources"}
                data = {**data, "facts": facts}
            steps.append(data)
    assert json.loads(saved["steps"]) == steps
    assert rows["user"]["steps"] is None
    state = "done" if status in ("complete", "refused") else "failed"
    assert (await seq0(conn, meta["turn_id"]))["data"]["status"] == state
    return saved


async def cache_names(valkey: Valkey, world: World) -> set[str]:
    return {name.decode() async for name in valkey.scan_iter(match=f"fa:ac:{world.a['tenant']}:*")}


def capture_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh loggers, so the lines go to the streams `capsys` holds now."""
    for module in ("main", "api.chat", "chat_pipeline.pipeline", "chat_pipeline.sse",
                   "chat_pipeline.turn_stream", "retrieval.retriever"):  # fmt: skip
        monkeypatch.setattr(f"src.{module}.log", structlog.get_logger(), raising=False)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_failure_replay_resume(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = Model(interrupted, lambda: answered(ALPHA, BETA))
    async with running(world, monkeypatch, seed, model) as run:
        first = await run.post("fail")
        events = frames(first)
        turn_id = one(events, "meta")["turn_id"]

        assert texts(events) == ["Alpha."]
        assert events[-1].event == "error"
        assert events[-1].data == {"code": "UPSTREAM_INTERRUPTED", "retryable": True}
        assert not of(events, "done")
        saved = await check_saved(conn, events, "interrupted")
        assert saved["content"] == "Alpha."
        assert await cache_names(valkey, world) == set()

        again = await run.post("fail")
        assert again.content == first.content
        assert len(model.requests) == 1

        changed = await run.post("fail", "Another question?")
        assert error_of(changed, 409)["code"] == "IDEMPOTENCY_KEY_REUSED"

        rest = frames(await run.resume(turn_id, 3))
        assert rest == events[3:]

        row = await seq0(conn, turn_id)
        assert row["data"]["status"] == "failed"
        assert await conn.fetchval("SELECT count(*) FROM outbox WHERE aggregate_id = $1",
                                   uuid.UUID(turn_id)) == 0  # fmt: skip

        # Without the stream an interrupted message is not replayed.
        await valkey.delete(f"fa:turn:{world.a['tenant']}:{turn_id}")
        gone = frames(await run.resume(turn_id, 3))
        assert [(f.seq, f.event, f.data) for f in gone] == [
            (4, "error", {"code": "UPSTREAM_INTERRUPTED", "retryable": True})
        ]

        full = frames(await run.post("full"))
        assert full[-1].data == {"finish_reason": "stop"}
        await check_saved(conn, full)
    assert len(model.requests) == 2


async def test_no_cache_write(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    partial = Model(lambda: answered(ALPHA, sentence("Gamma.", None)))
    # With a floor under the similarity, a turn without rerank scores still calls the model.
    env = {"SIMILARITY_FLOOR": "0.5"}
    async with running(world, monkeypatch, seed, Model(), env, calls) as run:
        clean = frames(await run.post("clean", "Question zero?"))
        await check_saved(conn, clean)
        stored = await cache_names(valkey, world)
        assert len(stored) == 1  # the check below is not vacuous
        base = run.app.state.chat

        async def turn(key: str, status: str, body: dict[str, Any] | None = None,
                       **deps: Any) -> list[Frame]:  # fmt: skip
            run.app.state.chat = dataclasses.replace(base, **deps)
            events = frames(await run.post(key, f"Question {key}?", **(body or {})))
            await check_saved(conn, events, status)
            assert await cache_names(valkey, world) == stored, key
            return events

        degraded = FakeRetriever(seed.passages, degraded=True)
        events = await turn("retrieval", "complete", make_retriever=degraded)
        assert one(events, "meta")["retrieval_degraded"] is True

        events = await turn("rerank", "complete", reranker=FakeReranker(top=None))
        assert one(events, "meta")["retrieval_degraded"] is True
        assert texts(events) == ["Alpha.", "Beta."]

        events = await turn("refusal", "refused", reranker=FakeReranker(top=0.1))
        assert one(events, "refusal") == {"reason": "NO_FIRM_DOCUMENTATION"}

        events = await turn("partial", "complete",
                            gateway=gateway_over(base.settings, partial))  # fmt: skip
        assert one(events, "done") == {"finish_reason": "stop", "verification": "partial"}

        history = {"conversation_id": one(clean, "meta")["conversation_id"]}
        events = await turn("history", "complete", history)
        assert one(events, "done") == {"finish_reason": "stop"}


class Bumping:
    """A retriever that changes the tenant's corpus epoch before it answers."""

    def __init__(self, fake: FakeRetriever, bump: Callable[[], Any]) -> None:
        self.fake, self.bump = fake, bump

    def __call__(self, session: Any, embedder: Any) -> Any:
        bound, bump = self.fake(session, embedder), self.bump

        class Bound:
            async def retrieve(self, *args: Any) -> Any:
                await bump()
                return await bound.retrieve(*args)

        return Bound()


async def test_cache_key_and_sources(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = world.a["tenant"]
    before = await conn.fetchrow(
        "SELECT acl_version, corpus_epoch, active_embed_gen, current_date AS today "
        "FROM tenants WHERE id = $1",
        tenant,
    )
    public_epoch = await conn.fetchval("SELECT corpus_epoch FROM tenants WHERE slug = 'public'")

    async def bump() -> None:
        await conn.execute(
            "UPDATE tenants SET corpus_epoch = corpus_epoch + 1 WHERE id = $1", tenant
        )

    retriever = Bumping(FakeRetriever(seed.passages, embed_gen=before["active_embed_gen"]), bump)
    async with running(world, monkeypatch, seed, Model(), make_retriever=retriever) as run:
        events = frames(await run.post("bumped"))
        await check_saved(conn, events)
        old_key = answer_cache.cache_key(
            question=QUESTION,
            tenant=tenant,
            tier=2,
            jurisdictions=("US", "UK"),
            acl_version=before["acl_version"],
            user_corpus_epoch=before["corpus_epoch"],
            public_corpus_epoch=public_epoch,
            as_of=before["today"],
            embed_gen=before["active_embed_gen"],
            prompt_version=PROMPT_VERSION,
            model=run.app.state.settings.answer_model,
        )
        name = f"fa:ac:{tenant}:{old_key}"
        assert await cache_names(valkey, world) == {name}
        entry = json.loads(await valkey.get(name))
        assert json.loads(entry["answer"]) == texts(events)
        assert entry["citations"] == of(events, "citation")
        # Only the documents of the two cited chunks, not the third one retrieved.
        assert sorted(entry["source_document_ids"]) == sorted(map(str, seed.documents[:2]))

        other = FakeRetriever(seed.passages, embed_gen=before["active_embed_gen"] + 1)
        run.app.state.chat = dataclasses.replace(run.app.state.chat, make_retriever=other)
        events = frames(await run.post("other-gen", "Another question?"))
        assert one(events, "done") == {"finish_reason": "stop"}
        assert await cache_names(valkey, world) == {name}

        run.app.state.chat = dataclasses.replace(run.app.state.chat, reranker=FakeReranker(top=0.1))
        events = frames(await run.post("refused", "A third question?"))
        assert one(events, "done") == {"finish_reason": "refusal"}
        saved = await check_saved(conn, events, "refused")
        assert saved["refusal_code"] == "NO_FIRM_DOCUMENTATION"
        assert await cache_names(valkey, world) == {name}


async def test_db_down(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = await counts(conn)
    model = Model()
    env = {"DB_HOST": "127.0.0.1", "DB_PORT": str(closed_port())}
    async with running(world, monkeypatch, seed, model, env) as run:
        response = await run.post("down")
        error = error_of(response, 503)
    assert (error["code"], error["retryable"]) == ("UNAVAILABLE", True)
    assert error["request_id"]
    assert model.requests == [] and run.calls == []
    assert await counts(conn) == rows


async def test_citation_version_on_as_of(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passage, _, [first, last] = await add_chunk(
        conn,
        world.a,
        "9.1",
        "Rule: q one applies.",
        versions=((_years(2020, 2021), "superseded"), (_years(2021, None), "active")),
    )
    # A second passage: the gate needs a score gap, so it refuses a single one.
    retriever = FakeRetriever([passage, seed.passages[1]])
    model = Model(lambda: answered(ALPHA))
    async with running(world, monkeypatch, seed, model, make_retriever=retriever) as run:
        old = frames(await run.post("old", as_of="2020-06-01"))
        new = frames(await run.post("new"))

    for events, version in ((old, first), (new, last)):
        assert one(events, "citation")["doc_version"] == str(version)
        saved = await check_saved(conn, events)
        assert json.loads(saved["citations"])[0]["doc_version"] == str(version)
    assert one(old, "meta")["as_of"] == "2020-06-01"
    assert retriever.queries[0][1] == date(2020, 6, 1)


async def test_no_exception_text(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = "MARKERQUESTION"
    question = f"What is {marker}?"

    def boom() -> None:
        raise RuntimeError(question)

    def gateway_boom(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"{question} {request.content.decode()}")

    async def open_boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(question)

    async with running(world, monkeypatch, seed) as run:
        capture_logs(monkeypatch)
        base = run.app.state.chat

        run.app.state.chat = dataclasses.replace(
            base, make_retriever=FakeRetriever(seed.passages, on_retrieve=boom)
        )
        retrieval = await run.post("retrieval", question)
        run.app.state.chat = dataclasses.replace(
            base, gateway=gateway_over(base.settings, gateway_boom)
        )
        gateway = await run.post("gateway", question)
        monkeypatch.setattr(base.store, "open_turn", open_boom)
        run.app.state.chat = base
        route = await run.post("route", question)

    for response in (retrieval, gateway):
        events = frames(response)  # failed after the stream had started
        assert events[-1].data["code"] == "UNAVAILABLE"
    assert error_of(route, 503)["code"] == "UNAVAILABLE"
    statuses = await conn.fetch("SELECT data ->> 'status' AS s FROM turn_events WHERE data ? $1",
                                "events")  # fmt: skip
    assert sorted(row["s"] for row in statuses) == ["failed", "failed"]
    assistants = await conn.fetch(
        "SELECT status, content FROM messages WHERE role = 'assistant' AND content <> 'q'"
    )
    assert [tuple(row) for row in assistants] == [("failed", "")] * 2

    captured = capsys.readouterr()
    logged = captured.out + captured.err + caplog.text
    assert "turn_failed" in logged and "RuntimeError" in logged
    assert marker not in logged
    for response in (retrieval, gateway, route):
        assert marker.encode() not in response.content


async def test_citation_fields_from_store(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = "Rule: \u201cclient   money\u201d is held\n  apart, always."
    passage, document, _ = await add_chunk(conn, world.a, "7.4(a)", content, title="CASS 7")
    quote = '"client money" is held apart'
    model = Model(lambda: answered(sentence("Alpha.", "S1", quote)))
    retriever = FakeRetriever([passage, seed.passages[1]])
    async with running(world, monkeypatch, seed, model, make_retriever=retriever) as run:
        events = frames(await run.post("quote"))

    cited = one(events, "citation")
    row = await conn.fetchrow(
        "SELECT c.content, c.section_path, d.title, d.licence_class FROM chunks c "
        "JOIN documents d ON d.tenant_id = c.tenant_id AND d.id = c.document_id "
        "WHERE c.id = $1 AND d.id = $2",
        passage.chunk_id,
        document,
    )
    assert cited["quote"] == quote
    assert cited["cited_text"] == row["content"][cited["start"] : cited["end"]]
    assert cited["cited_text"] == "\u201cclient   money\u201d is held\n  apart"
    for name in ("title", "section_path", "licence_class"):
        assert cited[name] == row[name], name
    assert cited["chunk_id"] == str(passage.chunk_id)
    saved = await check_saved(conn, events)
    assert saved["retrieval_chunk_ids"] == [passage.chunk_id, seed.passages[1].chunk_id]


async def test_new_conversation(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
    replay: Callable[[str], Any],  # noqa: F811
) -> None:
    served = replay("openai_answer_cited")
    rows = await counts(conn)
    # The gateway, transport and ledger are the ones the lifespan built.
    async with running(world, monkeypatch, seed) as run:
        first = await run.post("new")
        events = frames(first)
        assert texts(events) == ["Alpha.", "Beta."]
        conversation = uuid.UUID(one(events, "meta")["conversation_id"])
        owner = await conn.fetchrow(
            "SELECT tenant_id, user_id FROM conversations WHERE id = $1", conversation
        )
        assert tuple(owner) == (world.a["tenant"], world.a["user"])
        await check_saved(conn, events)

        again = await run.post("new")
        assert again.content == first.content
    after = await counts(conn)
    assert after["conversations"] == rows["conversations"] + 1
    assert after["messages"] == rows["messages"] + 2
    assert len(served.served) == 1


async def test_foreign_conversation_404(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _row("users", world.a)
    await _insert(conn, "users", other)
    theirs = _row("conversations", {**world.a, "user": other["id"]})
    await _insert(conn, "conversations", theirs)
    in_b = _row("conversations", world.b)
    await _insert(conn, "conversations", in_b)
    deleted = _row("conversations", world.a)
    await _insert(conn, "conversations", deleted)
    await conn.execute("UPDATE conversations SET deleted_at = now() WHERE id = $1", deleted["id"])
    rows = await counts(conn)
    model = Model()
    async with running(world, monkeypatch, seed, model) as run:
        refused = (uuid.uuid4(), theirs["id"], in_b["id"], deleted["id"])
        for key, conversation in enumerate(refused):
            response = await run.post(f"k{key}", conversation_id=str(conversation))
            assert error_of(response, 404)["code"] == "NOT_FOUND"
    assert model.requests == [] and run.calls == []
    assert await counts(conn) == rows


async def test_meta_conversation_id(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running(world, monkeypatch, seed, Model()) as run:
        first = frames(await run.post("one"))
        conversation = one(first, "meta")["conversation_id"]
        rows = await counts(conn)

        async def stamps() -> tuple[Any, Any]:
            row = await conn.fetchrow(
                "SELECT created_at, updated_at FROM conversations WHERE id = $1",
                uuid.UUID(conversation),
            )
            return row["created_at"], row["updated_at"]

        created, after_one = await stamps()
        assert after_one > created
        second = frames(await run.post("two", "And then?", conversation_id=conversation))
        _, after_two = await stamps()
        assert after_two > after_one
        await run.post("two", "And then?", conversation_id=conversation)  # a replay
        assert await stamps() == (created, after_two)

    assert one(second, "meta")["conversation_id"] == conversation
    await check_saved(conn, second)
    assert (await counts(conn))["conversations"] == rows["conversations"]
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM messages WHERE conversation_id = $1", uuid.UUID(conversation)
        )
        == 4
    )


async def test_cache_hit_replay(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = Model()
    async with running(world, monkeypatch, seed, model) as run:
        first = frames(await run.post("one"))
        second = frames(await run.post("two"))

    assert len(model.requests) == 1
    assert one(second, "meta")["turn_id"] != one(first, "meta")["turn_id"]
    searching = [d for d in of(second, "status") if d["stage"] == "searching"][-1]
    assert searching["facts"] == {"cached": True, "passages": 2}
    assert [(f.event, f.data) for f in second if f.event in ("delta", "citation")] == [
        (f.event, f.data) for f in first if f.event in ("delta", "citation")
    ]
    assert one(second, "done") == {"finish_reason": "stop"}
    saved = await check_saved(conn, second)
    original = await check_saved(conn, first)
    assert (saved["content"], saved["citations"]) == (original["content"], original["citations"])
    assert sorted(saved["retrieval_chunk_ids"]) == sorted(p.chunk_id for p in seed.passages[:2])


async def test_valkey_stopped(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = {"VALKEY_URL": f"redis://127.0.0.1:{closed_port()}/0"}
    async with running(world, monkeypatch, seed, Model(), env) as run:
        capture_logs(monkeypatch)
        events = frames(await run.post("no-valkey"))
        assert texts(events) == ["Alpha.", "Beta."]
        assert one(events, "done") == {"finish_reason": "stop"}
        await check_saved(conn, events)
        turn_id = one(events, "meta")["turn_id"]

        replayed = frames(await run.resume(turn_id))
        after = events[-4].seq
        rest = frames(await run.resume(turn_id, after))

    # The saved form keeps no `facts.sources`; everything else comes back with the same id.
    for data in of(events, "status"):
        data.get("facts", {}).pop("sources", None)
    assert replayed == events
    assert rest == events[-3:]
    assert "valkey_error" in capsys.readouterr().out


async def test_foreign_resume_404(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _row("users", world.a)
    await _insert(conn, "users", other)
    async with running(world, monkeypatch, seed, Model()) as run:
        events = frames(await run.post("mine"))
        turn_id = one(events, "meta")["turn_id"]
        # A colleague in the tenant, and the same user id in another tenant.
        for stranger in (principal_of(world.a, other["id"]), principal_of(world.b)):
            run.who[0] = stranger
            response = await run.resume(turn_id)
            assert error_of(response, 404)["code"] == "NOT_FOUND"
            assert b"Alpha" not in response.content
        run.who[0] = principal_of(world.a)
        assert frames(await run.resume(turn_id)) == events


async def start_post(run: Running, gateway: FakeGateway, key: str) -> asyncio.Task[httpx.Response]:
    """A POST that is inside the model call. The key is in the question, so no cache hit."""
    post = asyncio.create_task(
        run.client.post(
            "/v1/chat", json={"message": f"Question {key}?"}, headers={"Idempotency-Key": key}
        )
    )
    async with asyncio.timeout(10):
        await gateway.paused.wait()
    return post


async def test_delete_during_turn(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn ends and is saved; nothing of it can be read or continued afterwards."""
    gateway = FakeGateway(answer_events(), pause_at=2)
    async with running(world, monkeypatch, seed, gateway) as run:
        post = await start_post(run, gateway, "del")
        try:
            turn_id, conversation = await conn.fetchrow(
                "SELECT turn_id::text, data ->> 'conversation_id' FROM turn_events "
                "WHERE tenant_id = $1 AND data ->> 'conversation_id' IS NOT NULL",
                world.a["tenant"],
            )
            deleted = await run.client.delete(f"/v1/conversations/{conversation}")
            assert deleted.status_code == 204, deleted.text
            async with asyncio.timeout(10):
                assert error_of(await run.resume(turn_id), 404)["code"] == "NOT_FOUND"
        finally:
            gateway.resume.set()
        events = frames(await post)
        await run.finish()
        assert events[-1].data == {"finish_reason": "stop"}
        await check_saved(conn, events)
        stamp = "SELECT deleted_at FROM conversations WHERE id = $1"
        assert await conn.fetchval(stamp, uuid.UUID(conversation)) is not None

        for response in (
            await run.resume(turn_id),
            await run.post("del", "Question del?"),
            await run.post("new", conversation_id=conversation),
        ):
            assert error_of(response, 404)["code"] == "NOT_FOUND"
    assert len(gateway.requests) == 1


async def test_shutdown_waits_for_turns(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextlib.asynccontextmanager
    async def shutting_down(
        gateway: FakeGateway, key: str, **deps: Any
    ) -> AsyncIterator[tuple[Running, asyncio.Task[httpx.Response], asyncio.Task[Any]]]:
        """The lifespan by hand: its exit starts while a turn is in the model call."""
        app, who = build_app(world)
        calls: list[str] = []
        context = lifespan(app)
        await context.__aenter__()
        fake_models(app, seed, gateway, calls, **deps)
        async with client_of(app) as client:
            run = Running(app, client, who, calls)
            post = await start_post(run, gateway, key)
            assert app.state.db.kw["bind"].pool.checkedout() == 0
            exit_ = asyncio.create_task(context.__aexit__(None, None, None))
            yield run, post, exit_

    # A turn that finishes: the exit waits for it.
    set_env(world, monkeypatch)
    gateway = FakeGateway(answer_events(), pause_at=2)
    async with shutting_down(gateway, "finishes") as (run, post, exit_):
        done, _ = await asyncio.wait({exit_}, timeout=0.3)
        assert not done and "settle" not in run.calls
        gateway.resume.set()
        async with asyncio.timeout(10):
            await exit_
        assert run.calls.count("settle") == 1
        events = frames(await post)
    assert events[-1].data == {"finish_reason": "stop"}
    await check_saved(conn, events)

    # A turn that hangs: its own deadline ends it, and the exit with it.
    set_env(world, monkeypatch, TURN_DEADLINE_S="1")
    started = time.monotonic()
    async with shutting_down(hanging_gateway(), "deadline") as (run, post, exit_):
        async with asyncio.timeout(10):
            await exit_
        assert time.monotonic() - started < 6
        assert run.calls.count("settle") == 1
        events = frames(await post)
    assert events[-1].data == {"code": "UPSTREAM_INTERRUPTED", "retryable": True}
    await check_saved(conn, events, "interrupted")

    # A turn past the wait of the shutdown is cancelled, and still saves and settles. The turn
    # itself gets a long deadline, so that only the shutdown can end it.
    monkeypatch.setattr("src.main.SHUTDOWN_GRACE_S", 0.0)
    set_env(world, monkeypatch, TURN_DEADLINE_S="1")
    long = Settings().model_copy(update={"turn_deadline_s": 60.0})  # type: ignore[call-arg]
    started = time.monotonic()
    async with shutting_down(hanging_gateway(), "cancelled", settings=long) as (run, post, exit_):
        async with asyncio.timeout(10):
            await exit_
        assert time.monotonic() - started < 6
        assert run.calls.count("settle") == 1
        events = frames(await post)
    assert events[-1].data == {"code": "UPSTREAM_INTERRUPTED", "retryable": True}
    assert not of(events, "done")
    await check_saved(conn, events, "interrupted")


async def test_seq0_expires_at(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running(world, monkeypatch, seed, Model(), {"ANSWER_CACHE_TTL_S": "3600"}) as run:
        before = await conn.fetchval("SELECT clock_timestamp()")
        events = frames(await run.post("ttl"))
        after = await conn.fetchval("SELECT clock_timestamp()")

    row = await seq0(conn, one(events, "meta")["turn_id"])
    assert before <= row["expires_at"] - timedelta(seconds=3600) <= after
    assert (row["user_id"], row["data"]["status"]) == (world.a["user"], "done")


async def test_turn_completed_outbox(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running(world, monkeypatch, seed, Model()) as run:
        events = frames(await run.post("once"))
        await run.post("once")

    meta = one(events, "meta")
    [row] = await conn.fetch("SELECT * FROM outbox WHERE event_type = 'turn.completed'")
    assert (row["tenant_id"], row["schema_version"]) == (world.a["tenant"], 1)
    assert str(row["aggregate_id"]) == meta["turn_id"]
    rows = await messages(conn, meta["turn_id"])
    assert json.loads(row["payload"]) == {
        "turn_id": meta["turn_id"],
        "conversation_id": meta["conversation_id"],
        "message_id": meta["message_id"],
        "question_message_id": str(rows["user"]["id"]),
        "question_sha256": hashlib.sha256(QUESTION.encode()).hexdigest(),
        "answer_sha256": hashlib.sha256(ANSWER.encode()).hexdigest(),
    }
    # Seq 0 keeps the events without answer or source text.
    stored = json.dumps((await seq0(conn, meta["turn_id"]))["data"])
    # A citation entry is an index only, and the deciding entry has no sources.
    for text in ("Alpha", "Beta", "q one", "q two", "Custody rules", "custody rule"):
        assert text not in stored, text


async def test_meta_message_id(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running(world, monkeypatch, seed, Model()) as run:
        first = await run.post("id")
        events = frames(first)
        meta = one(events, "meta")
        saved = await check_saved(conn, events)
        from_stream = frames(await run.post("id"))
        await valkey.delete(f"fa:turn:{world.a['tenant']}:{meta['turn_id']}")
        from_rows = frames(await run.post("id"))

    assert str(saved["id"]) == meta["message_id"]
    assert one(from_stream, "meta") == meta
    assert one(from_rows, "meta") == meta
    for data in of(events, "status"):
        data.get("facts", {}).pop("sources", None)
    assert from_rows == events


async def test_history_rows(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = FakeGateway()
    refused = FakeGateway([RefusalEvent(reason="INSUFFICIENT_CONTEXT"), DONE])
    broken = FakeGateway([*cited(0, "Half."), ErrorEvent(code="UPSTREAM_INTERRUPTED")])
    # Turns that stay out of the history: refused, interrupted, passages only (no model).
    left_out: tuple[tuple[str, dict[str, Any], tuple[str, bool]], ...] = (
        ("refused", {"gateway": refused}, ("refused", True)),
        ("interrupted", {"gateway": broken}, ("interrupted", True)),
        ("passages", {"budget": FakeBudget(refused=True)}, ("complete", False)),
    )
    async with running(world, monkeypatch, seed, gateway) as run:
        first = frames(await run.post("one"))
        meta = one(first, "meta")
        rows = await messages(conn, meta["turn_id"])
        deps = run.app.state.chat
        for key, override, expected in left_out:
            run.app.state.chat = dataclasses.replace(deps, **override)
            events = frames(await run.post(key, conversation_id=meta["conversation_id"]))
            row = (await messages(conn, one(events, "meta")["turn_id"]))["assistant"]
            assert (row["status"], row["model"] is not None) == expected, key
        run.app.state.chat = deps
        second = frames(await run.post("two", "And then?", conversation_id=meta["conversation_id"]))

    assert set(rows) == {"user", "assistant"}
    assert (rows["user"]["content"], rows["user"]["status"]) == (QUESTION, "complete")
    assert (rows["assistant"]["content"], rows["assistant"]["status"]) == (ANSWER, "complete")
    assert rows["assistant"]["model"] and rows["assistant"]["prompt_version"] == PROMPT_VERSION
    assert rows["user"]["id"] < rows["assistant"]["id"]
    assert [(m.role, m.content) for m in gateway.requests[0].messages] == []
    assert [(m.role, m.content) for m in gateway.requests[1].messages] == [
        ("user", QUESTION),
        ("assistant", ANSWER),
    ]
    assert gateway.requests[1].question == "And then?"
    await check_saved(conn, second)


async def test_concurrent_same_key(
    world: World,
    conn: asyncpg.Connection,
    seed: Seed,
    valkey: Valkey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = FakeGateway(pause_at=2)
    async with running(world, monkeypatch, seed, gateway) as run:

        def post() -> asyncio.Task[httpx.Response]:
            return asyncio.create_task(
                run.client.post(
                    "/v1/chat", json={"message": QUESTION}, headers={"Idempotency-Key": "same"}
                )
            )

        both = [post(), post()]
        async with asyncio.timeout(10):
            await gateway.paused.wait()
        repeat = post()
        done, _ = await asyncio.wait({*both, repeat}, timeout=0.3)
        assert not done  # every one waits for the running turn
        gateway.resume.set()
        async with asyncio.timeout(10):
            responses = await asyncio.gather(*both, repeat)

    first, *others = [frames(response) for response in responses]
    assert texts(first) == ["Alpha.", "Beta."]
    assert all(events == first for events in others)
    assert len(gateway.requests) == 1
    await check_saved(conn, first)
    assert (
        await conn.fetchval(
            "SELECT count(*) FROM turn_events WHERE turn_id = $1",
            uuid.UUID(one(first, "meta")["turn_id"]),
        )
        == 1
    )
