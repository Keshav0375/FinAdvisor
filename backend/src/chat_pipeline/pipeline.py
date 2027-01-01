"""The answer workflow of a chat turn (arch 12.2): one function per stage, no tool loop.

`answer` runs the turn in its own task, so a client that leaves does not stop it. Events reach the
client through an in-process queue and, for resume, the Valkey stream. No database session is open
across a model call, and no log line holds question, answer, passage or exception text.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from valkey.asyncio import Valkey

from src import textmatch
from src.auth.principal import Principal, scope_session
from src.cache import answer_cache
from src.chat_pipeline.sse import SseEvent
from src.chat_pipeline.sse_schema import (
    Citation,
    Degraded,
    Delta,
    Done,
    ErrorPayload,
    Meta,
    Refusal,
    SourceRef,
    Stage,
    State,
    Status,
    StatusFacts,
)
from src.chat_pipeline.store import (
    SavedTurn,
    TurnContext,
    TurnStore,
    bounded,
    read_exception,
)
from src.chat_pipeline.turn_stream import read_turn, stream_key, write_stream
from src.config import Settings
from src.errors import ApiError, Busy, FinAdvisorError
from src.ids import new_id, to_uuid
from src.llm_gateway.budget import RESERVE_MIN_USD, Budget, turn_amount_usd
from src.llm_gateway.gateway import PROMPT_VERSION, LLMGateway, load_static_policy
from src.llm_gateway.meter import worst_case_usd
from src.llm_gateway.openai_adapter import build_body
from src.llm_gateway.types import (
    CitationEvent,
    DegradedEvent,
    DeltaEvent,
    DoneEvent,
    ErrorEvent,
    GatewayMessage,
    GatewayPassage,
    GatewayRequest,
    RefusalEvent,
)
from src.pii.fallback import RegexRedactor
from src.retrieval.gate import gate
from src.retrieval.interfaces import Embedder, EmbedUnavailable, Passage, RetrievalResult
from src.retrieval.rerank import LunaRerankClient, rerank_body, rerank_passages
from src.retrieval.retriever import Retriever, SourceMeta

log = structlog.get_logger()

# For save, cache put and settle (ASSUMPTION): a hung store must not hold the turn.
STORE_LIMIT_S = 2.0
WRITER_DRAIN_S = 2.0
# For cancelled stages to close what they hold (the model stream) before `settle`.
STAGE_CANCEL_S = 1.0
_TURN_NS = uuid.UUID("b1f0a6e2-4c7d-4f19-9a53-7e2d8c41b905")
_RETRYABLE = frozenset({"UNAVAILABLE", "UPSTREAM_INTERRUPTED", "MALFORMED_OUTPUT", "BUSY"})
# The labels the answer schema allows; they also cap the passages sent at six.
_LABELS: tuple[Literal["S1", "S2", "S3", "S4", "S5", "S6"], ...] = (
    "S1",
    "S2",
    "S3",
    "S4",
    "S5",
    "S6",
)

_Source = tuple[Passage, SourceMeta]


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    conversation_id: uuid.UUID | None = None
    message: str = Field(min_length=1)
    as_of: date | None = None

    @field_validator("message")
    @classmethod
    def _storable(cls, value: str) -> str:
        value.encode()  # a lone surrogate raises UnicodeEncodeError, a ValueError
        if "\0" in value:
            raise ValueError("NUL character")
        return value


@dataclass(frozen=True)
class GuardResult:
    text: str | None = None  # None only with `refusal` or `error`
    as_of: date | None = None  # the date the guard resolved; None: the database's current date
    refusal: Literal["POLICY"] | None = None
    error: str | None = None  # an error code of arch 06 6.1


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    reason: str | None = None
    citations: Sequence[CitationEvent] = ()  # the kept ones; only these are sent


VerifySentence = Callable[
    [str, Sequence[CitationEvent], Sequence[GatewayPassage]], Awaitable[VerifyResult]
]


async def check_input(text: str, request_as_of: date | None) -> GuardResult:
    """The input guard until E6-T2: everything passes."""
    return GuardResult(text=text, as_of=request_as_of)


async def verify_sentence(
    sentence: str,
    citations: Sequence[CitationEvent],
    retrieved: Sequence[GatewayPassage],
) -> VerifyResult:
    """The sentence check until E6-T1: a citation, and only labels that were sent."""
    if not citations:
        return VerifyResult(False, "no_citation")
    labels = {passage.label for passage in retrieved}
    if any(citation.source not in labels for citation in citations):
        return VerifyResult(False, "unknown_source")
    return VerifyResult(True, citations=tuple(citations))


@dataclass(frozen=True)
class ChatDeps:
    settings: Settings
    db: async_sessionmaker[AsyncSession]
    store: TurnStore
    redactor: RegexRedactor
    budget: Budget
    gateway: LLMGateway
    embedder: Embedder
    make_retriever: Callable[[AsyncSession, Embedder], Retriever]
    reranker: LunaRerankClient
    valkey: Valkey
    valkey_stream: Valkey  # its socket timeout allows the blocking reads of a resume
    turns: set[asyncio.Task[None]]  # running turns, store calls and abandoned stages
    check_input: Callable[[str, date | None], Awaitable[GuardResult]] = check_input
    make_verifier: Callable[[Principal, date], VerifySentence] = lambda principal, as_of: (
        verify_sentence
    )


class _TurnError(FinAdvisorError):
    """Ends the turn with `error <code>`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _NoEmbed:
    """The embedder of a turn with no reservation: retrieval then searches by words only."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise EmbedUnavailable("no budget")


@dataclass(frozen=True)
class _Hit:
    sentences: list[str]
    citations: list[CitationEvent]
    payloads: dict[CitationEvent, Citation]  # the stored payload of each
    retrieved: list[GatewayPassage]  # the cited chunks as read again
    chunk_ids: list[uuid.UUID]


class _Turn:
    """The state of one turn, and the events it sends."""

    def __init__(
        self,
        deps: ChatDeps,
        principal: Principal,
        request: ChatRequest,
        *,
        turn_id: uuid.UUID,
        conversation_id: uuid.UUID,
        user_message_id: uuid.UUID,
        message_id: uuid.UUID,
    ) -> None:
        self.deps = deps
        self.principal = principal
        self.request = request
        self.turn_id = turn_id
        self.conversation_id = conversation_id
        self.user_message_id = user_message_id
        self.message_id = message_id
        self.client_queue: asyncio.Queue[SseEvent | None] = asyncio.Queue()
        self.writer_queue: asyncio.Queue[SseEvent | None] = asyncio.Queue()
        self.events: list[SseEvent] = []
        self.open_stages: dict[Stage, float] = {}  # start times, in opening order
        self.question: str | None = None  # redacted; None: no message row is written
        self.as_of: date  # set by the checking stage, like `verify`
        self.verify: VerifySentence
        self.kept = 0
        self.dropped = 0
        self.status: Literal["complete", "refused"] | None = None  # None: it did not finish
        self.refusal_code: str | None = None
        self.model: str | None = None
        self.chunk_ids: list[uuid.UUID] = []
        self.documents: dict[str, uuid.UUID] = {}  # document id by cited chunk id
        self.degraded = False
        self.cache_key: str | None = None  # None: this turn is not stored in the answer cache

    def emit(self, name: str, payload: BaseModel) -> None:
        """Number the event and queue it twice. No await, so the order is fixed and a slow
        Valkey never delays the answer."""
        # The turn is over: an abandoned stage task stops here, before its next paid call.
        if self.events and self.events[-1].event in ("done", "error"):
            raise _TurnError("UPSTREAM_INTERRUPTED")
        data = payload.model_dump(mode="json", exclude_unset=True)
        event = SseEvent(len(self.events) + 1, name, data)
        self.events.append(event)
        self.client_queue.put_nowait(event)
        self.writer_queue.put_nowait(event)

    def start(self, stage: Stage) -> None:
        self.open_stages[stage] = asyncio.get_running_loop().time()
        self.emit("status", Status(stage=stage, state="start"))

    def end(self, stage: Stage, state: State = "done", facts: StatusFacts | None = None) -> None:
        elapsed = asyncio.get_running_loop().time() - self.open_stages.pop(stage)
        extra: dict[str, Any] = {} if facts is None else {"facts": facts}
        status = Status(stage=stage, state=state, duration_ms=round(elapsed * 1000), **extra)
        self.emit("status", status)

    def skip(self, *stages: Stage) -> None:
        for stage in stages:
            self.emit("status", Status(stage=stage, state="skipped", duration_ms=0))

    def meta(self, *, retrieval_degraded: bool) -> None:
        self.degraded = retrieval_degraded
        meta = Meta(
            turn_id=self.turn_id,
            message_id=self.message_id,
            conversation_id=self.conversation_id,
            as_of=self.as_of,
            retrieval_degraded=retrieval_degraded,
        )
        self.emit("meta", meta)

    def refuse(self, reason: str) -> None:
        self.emit("refusal", Refusal.model_validate({"reason": reason}))
        self.emit("done", Done(finish_reason="refusal"))
        self.status, self.refusal_code = "refused", reason

    def fail(self, code: str) -> None:
        """One `error` after the open stages; nothing when the turn already ended."""
        if any(event.event in ("done", "error") for event in self.events):
            return
        for stage in list(self.open_stages):
            self.end(stage, "failed")
        self.emit("error", ErrorPayload(code=code, retryable=code in _RETRYABLE))


async def answer(
    deps: ChatDeps, principal: Principal, request: ChatRequest, idempotency_key: str
) -> AsyncIterator[SseEvent]:
    """Start the turn and return its events; a repeated key resumes the turn it made.

    Raises ApiError before any event: the caller can still answer with an HTTP status.
    """
    if len(request.message.encode()) > deps.settings.request_max_bytes:
        raise ApiError(413, "INPUT_TOO_LONG", "The message is too long.")
    turn_id = uuid.uuid5(_TURN_NS, f"{principal.tenant_id}:{principal.user_id}:{idempotency_key}")
    # No await between the two, the question first: history is ordered by these ids (D7).
    user_message_id = to_uuid(new_id(deps.settings.home_cell))
    message_id = to_uuid(new_id(deps.settings.home_cell))
    opened = await deps.store.open_turn(
        principal,
        turn_id=turn_id,
        message_id=message_id,
        conversation_id=request.conversation_id,
        request_hash=hashlib.sha256(request.model_dump_json().encode()).hexdigest(),
    )
    if not opened.new:
        return await resume(deps, principal, turn_id, 0)
    turn = _Turn(
        deps,
        principal,
        request,
        turn_id=turn_id,
        conversation_id=opened.conversation_id,
        user_message_id=user_message_id,
        message_id=message_id,
    )
    task = asyncio.create_task(_run(turn))
    deps.turns.add(task)
    task.add_done_callback(deps.turns.discard)
    return _drain(turn.client_queue)


async def resume(
    deps: ChatDeps, principal: Principal, turn_id: uuid.UUID, after: int
) -> AsyncIterator[SseEvent]:
    """The events of a turn after `after`; 404 for a turn the principal cannot see."""
    status = await deps.store.seq0_status(principal, turn_id)
    if status is None:
        raise ApiError(404, "NOT_FOUND", "Not found.")
    return read_turn(
        client=deps.valkey,
        stream_client=deps.valkey_stream,
        store=deps.store,
        principal=principal,
        turn_id=turn_id,
        after=after,
        running=status == "running",
    )


async def _drain(queue: asyncio.Queue[SseEvent | None]) -> AsyncGenerator[SseEvent, None]:
    while (event := await queue.get()) is not None:
        yield event


async def _run(turn: _Turn) -> None:
    """The turn task. Whatever happens, the message is saved, the budget settled and both
    queues closed."""
    deps, principal = turn.deps, turn.principal
    # The ledger rows, the model calls and the logs read these; `request_id` came with the context.
    structlog.contextvars.bind_contextvars(
        tenant_id=str(principal.tenant_id), turn_id=str(turn.turn_id)
    )
    key = stream_key(principal.tenant_id, turn.turn_id)
    writer = asyncio.create_task(write_stream(deps.valkey, key, turn.writer_queue))
    writer.add_done_callback(read_exception)
    try:
        try:
            await _within_deadline(turn)
        except Exception as exc:
            code = exc.code if isinstance(exc, (_TurnError, Busy)) else "UNAVAILABLE"
            cause = exc.__cause__ or exc
            log.warning("turn_failed", error_type=type(cause).__name__, code=code)
            turn.fail(code)
        except asyncio.CancelledError:  # shutdown
            turn.fail("UPSTREAM_INTERRUPTED")
            raise
    finally:
        try:
            await _save_and_cache(turn)
        finally:
            try:  # always, once, also with no reservation
                settle = deps.budget.settle(principal.tenant_id, turn.turn_id)
                await bounded(settle, deps.turns, STORE_LIMIT_S)
            except Exception as exc:
                log.warning("settle_failed", error_type=type(exc).__name__)
            finally:
                turn.client_queue.put_nowait(None)
                turn.writer_queue.put_nowait(None)
                try:
                    await asyncio.wait({writer}, timeout=WRITER_DRAIN_S)
                finally:
                    writer.cancel()  # no-op when done


async def _within_deadline(turn: _Turn) -> None:
    """Run the stages for at most TURN_DEADLINE_S, in their own task.

    Not `asyncio.timeout`: it waits for the cancel to finish, which a frozen database can hang.
    A shutdown cancel of the turn takes the same way out.
    """
    stages = asyncio.create_task(_stages(turn))
    stages.add_done_callback(read_exception)
    try:
        done, _ = await asyncio.wait({stages}, timeout=turn.deps.settings.turn_deadline_s)
    finally:
        if not stages.done():
            stages.cancel()
            turn.deps.turns.add(stages)  # a strong reference while an abandoned task unwinds
            stages.add_done_callback(turn.deps.turns.discard)
            await asyncio.wait({stages}, timeout=STAGE_CANCEL_S)
    if not done:
        raise _TurnError("UPSTREAM_INTERRUPTED") from TimeoutError()
    stages.result()


async def _stages(turn: _Turn) -> None:
    context = await _checking(turn)
    if context is None:
        return  # refused before anything paid
    reserved = await _reserve(turn)
    found = await _searching(turn, context, reserved)
    if isinstance(found, _Hit):
        await _cached(turn, found)
        return
    kept, rerank_degraded = await _reranking(turn, found.passages, reserved)
    turn.meta(retrieval_degraded=found.degraded or rerank_degraded)
    decided = await _deciding(turn, kept, found.top_similarity, reserved)
    if decided is None:
        return  # refused
    sources, model_answers = decided
    if model_answers:
        await _answering(turn, context.history, sources)
    else:
        turn.skip("answering", "verifying")
        _passages_only(turn, sources)


async def _checking(turn: _Turn) -> TurnContext | None:
    """Redact, guard and read the tenant's state; None: refused by policy."""
    deps = turn.deps
    turn.start("checking")
    try:
        redaction = await asyncio.to_thread(deps.redactor.redact, turn.request.message)
        redacted = redaction.redacted_text
        guard = await deps.check_input(redacted, turn.request.as_of)
    except Exception as exc:  # fail closed
        raise _TurnError("GUARD_ERROR") from exc
    if guard.error or (guard.text is None and guard.refusal is None):
        raise _TurnError(guard.error or "GUARD_ERROR")
    turn.question = guard.text if guard.text is not None else redacted
    context = await deps.store.context(turn.principal, turn.conversation_id)
    turn.as_of = guard.as_of or context.today  # before any refusal: `meta` sends it
    turn.end("checking")
    if guard.refusal or not context.egress_ack:
        turn.meta(retrieval_degraded=False)
        turn.refuse("POLICY")
        return None
    turn.verify = deps.make_verifier(turn.principal, turn.as_of)
    return context


async def _reserve(turn: _Turn) -> bool:
    """Before the first paid call; False: the turn makes none."""
    amount = turn_amount_usd(turn.deps.settings)
    reservation = await turn.deps.budget.reserve(turn.principal.tenant_id, turn.turn_id, amount)
    if reservation is None:
        return False
    structlog.contextvars.bind_contextvars(budget_month=reservation.month.isoformat())
    return True


async def _searching(turn: _Turn, context: TurnContext, reserved: bool) -> _Hit | RetrievalResult:
    """The cache lookup and the retrieval together; a usable hit cancels the retrieval."""
    settings, principal = turn.deps.settings, turn.principal
    turn.start("searching")
    key = None
    if not context.history:  # a turn with history is neither looked up nor stored
        assert turn.question is not None
        key = answer_cache.cache_key(
            question=turn.question,
            tenant=principal.tenant_id,
            tier=principal.tier,
            jurisdictions=principal.jurisdictions,
            acl_version=context.acl_version,
            user_corpus_epoch=context.user_corpus_epoch,
            public_corpus_epoch=context.public_corpus_epoch,
            as_of=turn.as_of,
            embed_gen=context.embed_gen,
            prompt_version=PROMPT_VERSION,
            model=settings.answer_model,
        )
    retrieval = asyncio.create_task(_retrieve(turn, reserved))
    retrieval.add_done_callback(read_exception)
    try:
        hit = await _lookup(turn, key) if key else None
        if hit is None:
            result = await retrieval
    finally:
        retrieval.cancel()  # no-op when done
        await asyncio.wait({retrieval})  # unlike `await retrieval`, keeps the turn's own cancel
    if hit is not None:
        return hit
    if not result.degraded and result.embed_gen == context.embed_gen:
        turn.cache_key = key
    facts = StatusFacts(cached=False, passages=len(result.passages))
    turn.end("searching", facts=facts)
    return result


async def _retrieve(turn: _Turn, reserved: bool) -> RetrievalResult:
    """Owns its session: the lookup runs beside it."""
    assert turn.question is not None
    embedder = turn.deps.embedder if reserved else _NoEmbed()
    async with turn.deps.db() as session:
        scope_session(session, turn.principal)
        retriever = turn.deps.make_retriever(session, embedder)
        return await retriever.retrieve(turn.principal, turn.question, turn.as_of)


async def _lookup(turn: _Turn, key: str) -> _Hit | None:
    """A cached answer whose cited chunks the principal can still read, else None."""
    deps, principal = turn.deps, turn.principal
    try:
        cached = await answer_cache.get(deps.valkey, principal.tenant_id, key)
        if cached is None:
            return None
        sentences = TypeAdapter(list[str]).validate_json(cached.answer)
        stored = [Citation.model_validate(citation) for citation in cached.citations]
        chunks = await deps.store.cited_chunks(principal, cached.chunk_ids, turn.as_of)
        if chunks is None:
            return None
        labels = dict(zip(cached.chunk_ids, _LABELS, strict=False))
        by_chunk = {citation.chunk_id: citation for citation in stored}
        retrieved = [
            GatewayPassage(
                label=labels[chunk_id],
                chunk_id=chunk_id,
                doc_version=by_chunk[chunk_id].doc_version,
                title=by_chunk[chunk_id].title,
                section_path=by_chunk[chunk_id].section_path,
                text=chunks[chunk_id].content,
            )
            for chunk_id in cached.chunk_ids
        ]
        events = [
            CitationEvent(
                source=labels[c.chunk_id],
                chunk_id=c.chunk_id,
                doc_version=c.doc_version,
                quote=c.quote,
                sentence=c.sentence,
            )
            for c in stored
        ]
    except Exception as exc:  # anything unusable is a miss
        log.warning("cache_hit_unusable", error_type=type(exc).__name__)
        return None
    payloads = dict(zip(events, stored, strict=True))
    return _Hit(sentences, events, payloads, retrieved, cached.chunk_ids)


async def _cached(turn: _Turn, hit: _Hit) -> None:
    """Verify the stored sentences again and release them; no model call."""
    turn.end("searching", facts=StatusFacts(cached=True, passages=len(hit.chunk_ids)))
    turn.meta(retrieval_degraded=False)
    turn.skip("reranking", "deciding", "answering")
    turn.model = turn.deps.settings.answer_model
    turn.chunk_ids = hit.chunk_ids
    for index, sentence in enumerate(hit.sentences):
        citations = [c for c in hit.citations if c.sentence == index]
        await _release(turn, index, sentence, citations, hit.retrieved, hit.payloads.__getitem__)
    _finish(turn, "stop")


async def _reranking(
    turn: _Turn, passages: list[Passage], reserved: bool
) -> tuple[list[Passage], bool]:
    """The passages to decide on, and whether the rerank degraded."""
    if not passages:
        return [], False
    if not reserved:
        turn.skip("reranking")
        return passages, False
    assert turn.question is not None
    # The reservation pays the embed and a usual rerank; only an excess is added (arch 09 9.5).
    settings = turn.deps.settings
    docs = [p.text for p in passages[: settings.rerank_candidates]]
    embed = {
        "model": settings.embed_model,
        "input": [turn.question],
        "dimensions": settings.embed_dim,
    }
    excess = (
        worst_case_usd(rerank_body(turn.question, docs, settings))
        + settings.embed_max_attempts * worst_case_usd(embed)
        - RESERVE_MIN_USD
    )
    if excess > 0 and not await turn.deps.budget.top_up(
        turn.principal.tenant_id, turn.turn_id, excess
    ):
        turn.cache_key = None
        turn.skip("reranking")
        return passages, False
    turn.start("reranking")
    reranked = await rerank_passages(
        turn.question, passages, turn.deps.reranker, turn.deps.settings
    )
    if reranked.degraded:
        turn.cache_key = None
        turn.end("reranking", "failed")
    else:
        scored = sum(p.rerank_score is not None for p in reranked.passages)
        turn.end("reranking", facts=StatusFacts(scored=scored, kept=len(reranked.passages)))
    return reranked.passages, reranked.degraded


async def _deciding(
    turn: _Turn, kept: list[Passage], similarity: float | None, reserved: bool
) -> tuple[list[_Source], bool] | None:
    """The gate. The sources and whether the model answers from them; None: refused."""
    turn.start("deciding")
    send = kept[: len(_LABELS)]
    floor = turn.deps.settings.similarity_floor
    if reserved:
        decision = gate(kept, similarity=similarity, floor=floor)
    else:  # no paid call: passages only
        decision = gate(send, similarity=None, floor=floor)
    metas = await turn.deps.store.source_meta(turn.principal, send, turn.as_of)
    sources = [(p, meta) for p in send if (meta := metas.get((p.chunk_id, p.doc_version)))]
    model_answers = bool(sources) and decision.answer
    if model_answers:
        refs = [SourceRef(title=m.title, section_path=p.section_path) for p, m in sources]
        turn.end("deciding", facts=StatusFacts(answer=True, sources=refs))
    else:
        turn.end("deciding", facts=StatusFacts(answer=False))
    if not sources or (not decision.answer and decision.reason != "retrieval_only"):
        turn.refuse("NO_FIRM_DOCUMENTATION")
        return None
    turn.chunk_ids = [p.chunk_id for p, _ in sources]
    return sources, model_answers


async def _answering(turn: _Turn, history: list[GatewayMessage], sources: list[_Source]) -> None:
    """One model call; each sentence is checked and released as soon as its citations are in."""
    settings, principal = turn.deps.settings, turn.principal
    by_source: dict[str, _Source] = {}
    passages: list[GatewayPassage] = []
    for label, (passage, meta) in zip(_LABELS, sources, strict=False):
        by_source[label] = passage, meta
        passages.append(
            GatewayPassage(
                label=label,
                chunk_id=passage.chunk_id,
                doc_version=passage.doc_version,
                title=meta.title,
                section_path=passage.section_path,
                text=passage.text,
            )
        )
    assert turn.question is not None
    bound = structlog.contextvars.get_contextvars()
    request = GatewayRequest(
        request_id=str(bound.get("request_id") or turn.turn_id),
        tenant_id=principal.tenant_id,
        turn_id=turn.turn_id,
        role="answer",
        model=settings.answer_model,
        system=load_static_policy(),
        messages=history,
        passages=passages,
        question=turn.question,
        as_of=turn.as_of,
        max_completion_tokens=settings.answer_max_completion_tokens,
        prompt_version=PROMPT_VERSION,
        jurisdiction=", ".join(principal.jurisdictions),
    )

    def payload_of(citation: CitationEvent) -> Citation:
        passage, meta = by_source[citation.source]
        span = textmatch.locate(citation.quote, passage.text)
        return _citation(citation.sentence, passage, meta, citation.quote, span)

    turn.documents = {str(passage.chunk_id): meta.document_id for passage, meta in sources}
    # No answer call above the reservation: its whole worst case is added first.
    amount = worst_case_usd(build_body(request, settings))
    if not await turn.deps.budget.top_up(principal.tenant_id, turn.turn_id, amount):
        turn.skip("answering", "verifying")
        _passages_only(turn, sources)
        return
    turn.start("answering")
    turn.model = settings.answer_model
    delta: DeltaEvent | None = None  # waits for its citations
    citations: list[CitationEvent] = []
    refusal: str | None = None
    finish: str | None = None
    async with contextlib.aclosing(turn.deps.gateway.stream(request)) as events:
        async for event in events:
            match event:
                case DeltaEvent():
                    delta, citations = event, []
                case CitationEvent():
                    citations.append(event)
                case RefusalEvent():
                    refusal = event.reason
                case DegradedEvent():
                    turn.cache_key = None
                    # `retrieval_only` shows in the stop reason.
                    if event.reason == "answer_model_unavailable":
                        turn.model = settings.degrade_model
                        turn.emit("degraded", Degraded(reason=event.reason))
                case ErrorEvent():
                    raise _TurnError(event.code)
                case DoneEvent():
                    finish = event.stop_reason
            if delta is not None and len(citations) >= delta.citation_count:
                await _release(turn, delta.sentence, delta.text, citations, passages, payload_of)
                delta = None

    if finish is None:
        raise _TurnError("UPSTREAM_INTERRUPTED")
    if finish == "retrieval_only":
        turn.end("answering", "skipped")
        turn.skip("verifying")
        turn.model = None
        _passages_only(turn, sources)
        return
    if finish == "length":  # the sentence cut at the token limit
        log.warning("verifier_fail", reason="token_limit", sentence=turn.kept + turn.dropped)
        turn.dropped += 1
    turn.end("answering")
    _finish(turn, finish, refusal)


async def _release(
    turn: _Turn,
    index: int,
    sentence: str,
    citations: Sequence[CitationEvent],
    retrieved: Sequence[GatewayPassage],
    payload_of: Callable[[CitationEvent], Citation],
) -> None:
    """Send a sentence only when it passes the check, for a live answer and a cached one."""
    if "verifying" not in turn.open_stages:
        turn.start("verifying")
    result = await turn.verify(sentence, citations, retrieved)
    if not result.ok or not result.citations:
        turn.dropped += 1
        reason = "no_citation" if result.ok else result.reason
        log.warning("verifier_fail", reason=reason, sentence=index)
        return
    turn.emit("delta", Delta(sentence=index, text=sentence))
    for citation in result.citations:
        turn.emit("citation", payload_of(citation))
    turn.kept += 1


def _finish(turn: _Turn, finish: str, refusal: str | None = None) -> None:
    """The end rules of an answer: the model's refusal, too many dropped sentences, or done."""
    if "verifying" in turn.open_stages:
        turn.end("verifying", facts=StatusFacts(kept=turn.kept, dropped=turn.dropped))
    total = turn.kept + turn.dropped
    if refusal is None and (total == 0 or turn.dropped * 2 > total):
        refusal = "UNVERIFIED"
    if refusal is not None:
        turn.refuse(refusal)
        return
    if turn.dropped or finish != "stop":
        turn.cache_key = None
    done: dict[str, Any] = {"finish_reason": finish}
    if turn.dropped:
        done["verification"] = "partial"
    turn.emit("done", Done.model_validate(done))
    turn.status = "complete"


def _citation(
    sentence: int,
    passage: Passage,
    meta: SourceMeta,
    quote: str,
    span: tuple[int, int] | None,
) -> Citation:
    """Every field but `quote` comes from the store, never from the model."""
    start, end = span or (None, None)
    return Citation(
        sentence=sentence,
        chunk_id=passage.chunk_id,
        doc_version=meta.doc_version,
        title=meta.title,
        section_path=passage.section_path,
        quote=quote,
        cited_text=None if span is None else passage.text[start:end],
        start=start,
        end=end,
        licence_class=meta.licence_class,
    )


def _passages_only(turn: _Turn, sources: list[_Source]) -> None:
    """Stored source text and no model text, so nothing to verify."""
    turn.cache_key = None
    turn.emit("degraded", Degraded(reason="retrieval_only"))
    for index, (passage, meta) in enumerate(sources):
        text = passage.text
        turn.emit("delta", Delta(sentence=index, text=text))
        turn.emit("citation", _citation(index, passage, meta, text, (0, len(text))))
    turn.emit("done", Done(finish_reason="retrieval_only"))
    turn.status = "complete"


async def _save_and_cache(turn: _Turn) -> None:
    deps, principal = turn.deps, turn.principal
    released = any(event.event == "delta" for event in turn.events)
    saved = SavedTurn(
        turn_id=turn.turn_id,
        conversation_id=turn.conversation_id,
        user_message_id=turn.user_message_id,
        message_id=turn.message_id,
        status=turn.status or ("interrupted" if released else "failed"),
        question=turn.question,
        events=turn.events,
        model=turn.model,
        chunk_ids=turn.chunk_ids,
        degraded=turn.degraded,
        refusal_code=turn.refusal_code,
    )
    # One retry. The message ids are fixed, so after a late commit it writes nothing twice.
    for retry in (True, False):
        try:
            await bounded(deps.store.save(principal, saved), deps.turns, STORE_LIMIT_S)
            break
        except Exception as exc:
            if not retry:
                log.warning("turn_save_failed", error_type=type(exc).__name__)
                return
    if turn.cache_key is None or turn.status != "complete":
        return
    try:
        sentences = [e.data["text"] for e in turn.events if e.event == "delta"]
        citations = [e.data for e in turn.events if e.event == "citation"]
        documents = list(dict.fromkeys(turn.documents[c["chunk_id"]] for c in citations))
        put = answer_cache.put(
            deps.valkey,
            principal.tenant_id,
            turn.cache_key,
            json.dumps(sentences),
            citations,
            documents,
            "complete",
            ttl_s=deps.settings.answer_cache_ttl_s,
        )
        await bounded(put, deps.turns, STORE_LIMIT_S)
    except Exception as exc:
        log.warning("cache_put_failed", error_type=type(exc).__name__)
