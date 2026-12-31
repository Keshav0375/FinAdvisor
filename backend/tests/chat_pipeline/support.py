"""Fakes and builders for the answer pipeline (E2-T11).

Every fake appends to one shared `calls` list, so a test can assert the order across them.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from src.auth.principal import Principal
from src.cache.answer_cache import CitedChunk
from src.chat_pipeline import pipeline
from src.chat_pipeline.sse import SseEvent
from src.chat_pipeline.store import Opened, SavedTurn, TurnContext
from src.llm_gateway.budget import Reservation
from src.llm_gateway.types import (
    CitationEvent,
    DeltaEvent,
    DoneEvent,
    GatewayEvent,
    GatewayMessage,
    GatewayRequest,
    UsageEvent,
)
from src.pii.fallback import RegexRedactor
from src.retrieval.interfaces import EmbedUnavailable, Passage, RetrievalResult
from src.retrieval.rerank import RerankUnavailable
from src.retrieval.retriever import SourceMeta
from tests.chat_pipeline.fakes import FakeValkey
from tests.llm_gateway.support import CHUNK_1, CHUNK_2, DOC_1, DOC_2, build_settings

TENANT = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
PRINCIPAL = Principal(
    tenant_id=TENANT,
    user_id=UUID("eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"),
    sub="sub-1",
    role="adviser",
    tier=1,
    jurisdictions=("CA",),
    home_cell="ca-1",
)
QUESTION = "What is alpha?"
TODAY = date(2026, 3, 4)
MONTH = date(2026, 3, 1)


def make_passage(chunk_id: str | UUID, doc_version: str | UUID, path: str, text: str) -> Passage:
    return Passage(
        chunk_id=UUID(str(chunk_id)),
        doc_version=UUID(str(doc_version)),
        section_path=path,
        text=text,
        rrf=0.03,
        parent_id=None,
    )


PASSAGES = [
    make_passage(CHUNK_1, DOC_1, "1.1", "Rule: q one applies."),
    make_passage(CHUNK_2, DOC_2, "2.3", "Also 😀 q two holds."),
]


def title_of(passage: Passage) -> str:
    return f"Title of {passage.section_path}"


def version_of(chunk_id: UUID) -> UUID:
    """The document version valid on `as_of`: on purpose not the passage's own."""
    return uuid.uuid5(chunk_id, "version-on-as-of")


def cited(sentence: int, text: str, source: str = "S1", quote: str = "q one") -> list[Any]:
    chunk_id, doc_version = (CHUNK_2, DOC_2) if source == "S2" else (CHUNK_1, DOC_1)
    return [
        DeltaEvent(text=text, sentence=sentence, citation_count=1),
        CitationEvent(
            source=source,
            chunk_id=UUID(chunk_id),
            doc_version=UUID(doc_version),
            quote=quote,
            sentence=sentence,
        ),
    ]


def uncited(sentence: int, text: str) -> list[Any]:
    return [DeltaEvent(text=text, sentence=sentence, citation_count=0)]


USAGE = UsageEvent(
    tokens_in=100,
    tokens_cached_in=0,
    cache_write_tokens=0,
    tokens_out=20,
    ratelimit_limit_tokens=None,
    ratelimit_remaining_tokens=None,
    ratelimit_reset_tokens=None,
)
DONE = DoneEvent(stop_reason="stop")


def answer_events() -> list[Any]:
    return [*cited(0, "Alpha."), *cited(1, "Beta.", "S2", "q two"), USAGE, DONE]


class FakeDb:
    """A session factory that counts the sessions still open."""

    def __init__(self) -> None:
        self.open = 0
        self.opened = 0

    def __call__(self) -> Any:
        return self._session()

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[FakeSession]:
        self.open += 1
        self.opened += 1
        try:
            yield FakeSession()
        finally:
            self.open -= 1


class FakeSession:
    def __init__(self) -> None:
        self.sync_session = Session()  # `scope_session` listens on it

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class FakeStore:
    """The seven `TurnStore` methods over memory."""

    def __init__(
        self,
        calls: list[str] | None = None,
        *,
        egress_ack: bool = True,
        embed_gen: int = 2,
        history: Sequence[GatewayMessage] = (),
        passages: Sequence[Passage] = PASSAGES,
        on_source_meta: Callable[[], None] = lambda: None,
    ) -> None:
        self.calls = [] if calls is None else calls
        self.egress_ack = egress_ack
        self.embed_gen = embed_gen
        self.history = list(history)
        self.passages = list(passages)
        self.on_source_meta = on_source_meta
        self.saved: list[SavedTurn] = []

    async def open_turn(
        self,
        principal: Principal,
        *,
        turn_id: UUID,
        message_id: UUID,
        conversation_id: UUID | None,
        request_hash: str,
    ) -> Opened:
        self.calls.append("open_turn")
        return Opened(True, conversation_id or uuid.uuid5(turn_id, "conversation"))

    async def context(self, principal: Principal, conversation_id: UUID) -> TurnContext:
        self.calls.append("context")
        return TurnContext(
            egress_ack=self.egress_ack,
            acl_version=7,
            user_corpus_epoch=3,
            public_corpus_epoch=5,
            embed_gen=self.embed_gen,
            today=TODAY,
            history=list(self.history),
        )

    async def save(self, principal: Principal, turn: SavedTurn) -> None:
        self.calls.append("save")
        self.saved.append(turn)

    async def seq0_status(self, principal: Principal, turn_id: UUID) -> str | None:
        self.calls.append("seq0_status")
        return None

    async def replay(
        self, principal: Principal, turn_id: UUID, after: int
    ) -> list[SseEvent] | None:
        self.calls.append("replay")
        return None

    async def source_meta(
        self, principal: Principal, passages: Sequence[Passage], as_of: date
    ) -> dict[tuple[UUID, UUID], SourceMeta]:
        self.calls.append("source_meta")
        self.on_source_meta()
        return {
            (p.chunk_id, p.doc_version): SourceMeta(
                uuid.uuid5(p.chunk_id, "document"), title_of(p), "open", version_of(p.chunk_id)
            )
            for p in passages
        }

    async def cited_chunks(
        self, principal: Principal, chunk_ids: Sequence[UUID], as_of: date
    ) -> dict[UUID, CitedChunk] | None:
        self.calls.append("cited_chunks")
        known = {p.chunk_id: CitedChunk(p.text, p.parent_id) for p in self.passages}
        if not chunk_ids or any(i not in known for i in chunk_ids):
            return None
        return {i: known[i] for i in chunk_ids}


class FakeEmbedder:
    def __init__(self, calls: list[str] | None = None, *, fail: bool = False) -> None:
        self.calls = [] if calls is None else calls
        self.fail = fail
        self.started = asyncio.Event()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append("embed")
        self.started.set()
        if self.fail:
            raise EmbedUnavailable("down")
        return [[0.0] for _ in texts]


class FakeRetriever:
    """Also the `make_retriever` factory: it keeps the embedder of the turn."""

    def __init__(
        self,
        passages: Sequence[Passage] = PASSAGES,
        *,
        calls: list[str] | None = None,
        degraded: bool = False,
        embed_gen: int = 2,
        similarity: float | None = 0.9,
        on_retrieve: Callable[[], None] = lambda: None,
    ) -> None:
        self.calls = [] if calls is None else calls
        self.passages = list(passages)
        self.degraded = degraded
        self.embed_gen = embed_gen
        self.similarity = similarity
        self.on_retrieve = on_retrieve
        self.queries: list[tuple[str, date]] = []

    def __call__(self, session: Any, embedder: Any) -> _Bound:
        return _Bound(self, embedder)


class _Bound:
    def __init__(self, fake: FakeRetriever, embedder: Any) -> None:
        self._fake = fake
        self._embedder = embedder

    async def retrieve(self, principal: Principal, query: str, as_of: date) -> RetrievalResult:
        fake = self._fake
        fake.calls.append("retrieve")
        fake.queries.append((query, as_of))
        fake.on_retrieve()
        degraded, similarity = fake.degraded, fake.similarity
        try:
            await self._embedder.embed([query])
        except EmbedUnavailable:
            degraded, similarity = True, None
        return RetrievalResult(
            passages=fake.passages,
            degraded=degraded,
            embed_gen=fake.embed_gen,
            top_similarity=similarity,
        )


class FakeReranker:
    """`top` for the first document, 0.1 for the rest; `top=None` is a failed call."""

    def __init__(
        self,
        calls: list[str] | None = None,
        *,
        top: float | None = 0.99,
        on_rerank: Callable[[], None] = lambda: None,
    ) -> None:
        self.calls = [] if calls is None else calls
        self.top = top
        self.on_rerank = on_rerank

    async def rerank(self, query: str, docs: list[str]) -> list[tuple[int, float]]:
        self.calls.append("rerank")
        self.on_rerank()
        if self.top is None:
            raise RerankUnavailable("rerank failed: deadline exceeded")
        return [(i, self.top if i == 0 else 0.1) for i in range(len(docs))]


class FakeGateway:
    """Scripted events. It stops before event `pause_at` until `resume` is set."""

    def __init__(
        self,
        events: Sequence[GatewayEvent] | None = None,
        *,
        calls: list[str] | None = None,
        pause_at: int | None = None,
        on_start: Callable[[], None] = lambda: None,
    ) -> None:
        self.calls = [] if calls is None else calls
        self.events = answer_events() if events is None else list(events)
        self.pause_at = pause_at
        self.on_start = on_start
        self.requests: list[GatewayRequest] = []
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()

    async def stream(self, request: GatewayRequest) -> AsyncGenerator[GatewayEvent, None]:
        self.calls.append("gateway")
        self.requests.append(request)
        try:
            self.on_start()
            for index in range(len(self.events) + 1):
                if index == self.pause_at:
                    self.paused.set()
                    await self.resume.wait()
                if index < len(self.events):
                    yield self.events[index]
        finally:
            self.calls.append("gateway_closed")


def hanging_gateway(calls: list[str] | None = None) -> FakeGateway:
    """One cited sentence, then nothing."""
    events = cited(0, "Alpha.")
    return FakeGateway(events, calls=calls, pause_at=len(events))


class Stuck:
    """A call on a frozen connection: it swallows the cancel and returns only after `release`."""

    def __init__(self, real: Callable[..., Awaitable[Any]] | None = None) -> None:
        self.real = real
        self.hanging = asyncio.Event()
        self.release = asyncio.Event()
        self.cancels = 0

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.hanging.set()
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancels += 1
        return None if self.real is None else await self.real(*args, **kwargs)


class FakeBudget:
    def __init__(
        self,
        calls: list[str] | None = None,
        *,
        refused: bool = False,
        refuse_top_up: bool = False,
    ) -> None:
        self.calls = [] if calls is None else calls
        self.refused = refused
        self.refuse_top_up = refuse_top_up
        self.amounts: list[Decimal] = []  # of `reserve` only
        self.top_ups: list[Decimal] = []

    async def reserve(
        self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal
    ) -> Reservation | None:
        self.calls.append("reserve")
        self.amounts.append(amount_usd)
        return None if self.refused else Reservation(MONTH)

    async def top_up(self, tenant_id: UUID, turn_id: UUID, amount_usd: Decimal) -> bool:
        self.calls.append("top_up")
        self.top_ups.append(amount_usd)
        return not self.refuse_top_up

    async def settle(self, tenant_id: UUID, turn_id: UUID) -> None:
        self.calls.append("settle")


def build_deps(*, calls: list[str] | None = None, **overrides: Any) -> pipeline.ChatDeps:
    calls = [] if calls is None else calls
    valkey = overrides.get("valkey") or FakeValkey(calls)
    fields: dict[str, Any] = {
        "settings": build_settings(),
        "db": FakeDb(),
        "store": FakeStore(calls),
        "redactor": RegexRedactor(),
        "budget": FakeBudget(calls),
        "gateway": FakeGateway(calls=calls),
        "embedder": FakeEmbedder(calls),
        "make_retriever": FakeRetriever(calls=calls),
        "reranker": FakeReranker(calls),
        "valkey": valkey,
        "valkey_stream": valkey,
        "turns": set(),
    }
    return pipeline.ChatDeps(**{**fields, **overrides})


async def start(
    deps: pipeline.ChatDeps, request: pipeline.ChatRequest | None = None, key: str = "k1"
) -> AsyncIterator[SseEvent]:
    request = request or pipeline.ChatRequest(message=QUESTION)
    return await pipeline.answer(deps, PRINCIPAL, request, key)


async def collect(events: AsyncIterator[SseEvent], into: list[SseEvent] | None = None) -> list[Any]:
    into = [] if into is None else into
    async for event in events:
        into.append(event)
    return into


async def finish(deps: pipeline.ChatDeps) -> None:
    """Wait for the turn tasks: the save and the cache put go on after the last event."""
    while deps.turns:
        await asyncio.wait(deps.turns)


async def run(
    deps: pipeline.ChatDeps, request: pipeline.ChatRequest | None = None, key: str = "k1"
) -> list[SseEvent]:
    events = await collect(await start(deps, request, key))
    await finish(deps)
    return events


async def spin() -> None:
    """Let every ready task run; no time passes."""
    for _ in range(200):
        await asyncio.sleep(0)


def shape(events: Sequence[SseEvent]) -> list[tuple[str, ...]]:
    return [
        (e.event, e.data["stage"], e.data["state"]) if e.event == "status" else (e.event,)
        for e in events
    ]


def of(events: Sequence[SseEvent], name: str) -> list[dict[str, Any]]:
    return [e.data for e in events if e.event == name]


def status(stage: str, state: str) -> tuple[str, str, str]:
    return ("status", stage, state)


def ran(*stages: str) -> list[tuple[str, ...]]:
    return [status(stage, state) for stage in stages for state in ("start", "done")]


def pairs(count: int) -> list[tuple[str, ...]]:
    return [("delta",), ("citation",)] * count


def facts(events: Sequence[SseEvent], stage: str) -> dict[str, Any]:
    """The facts of the closing status of `stage`."""
    [data] = [d for d in of(events, "status") if d["stage"] == stage and d["state"] != "start"]
    return data.get("facts") or {}


def cache_names(deps: pipeline.ChatDeps) -> list[str]:
    return [name for name in deps.valkey.data if name.startswith(f"fa:ac:{TENANT}:")]  # type: ignore[attr-defined]


# The "cited" row of the research table "Event order".
CITED_HEAD = [
    *ran("checking", "searching", "reranking"),
    ("meta",),
    *ran("deciding"),
    status("answering", "start"),
]
CITED_ROW = [
    *CITED_HEAD,
    status("verifying", "start"),
    *pairs(2),
    status("answering", "done"),
    status("verifying", "done"),
    ("done",),
]
