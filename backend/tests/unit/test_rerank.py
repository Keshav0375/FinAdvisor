"""LunaRerankClient through Kong (httpx MockTransport and one cassette): no key, no network."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
import structlog
from pydantic import ValidationError

from src.llm_gateway.transport import KongTransport, build_http_client
from src.retrieval import rerank
from src.retrieval.gate import gate, load_config
from src.retrieval.interfaces import Passage
from src.retrieval.rerank import RerankResult, rerank_passages
from tests.helpers.http_replay import ReplayHandle, replay  # noqa: F401
from tests.llm_gateway.support import FakeLedger, build_settings
from tests.unit.test_embed import KEY, body_reply, broken_gzip, hang, raising


def candidates(count: int = 30) -> list[Passage]:
    """In RRF order, best first."""
    return [
        Passage(
            chunk_id=UUID(int=i + 1),
            doc_version=UUID(int=100),
            section_path=f"s/{i}",
            text=f"passage text {i}",
            rrf=1 / (60 + i),
            parent_id=None,
        )
        for i in range(count)
    ]


def items(n: int = 15) -> list[dict[str, Any]]:
    return [{"id": i, "score": 50} for i in range(n)]


def chat(content: Any, finish: str | None = "stop", refusal: str | None = None) -> bytes:
    choice = {"message": {"content": content, "refusal": refusal}, "finish_reason": finish}
    usage = {"prompt_tokens": 1, "completion_tokens": 1}
    return json.dumps({"choices": [choice], "usage": usage}).encode()


def content(scores: Any) -> str:
    return json.dumps({"scores": scores})  # json.dumps writes NaN and Infinity


def sent(request: httpx.Request) -> list[dict[str, Any]]:
    """The candidates of one request."""
    user = json.loads(request.content)["messages"][1]["content"]
    found: list[dict[str, Any]] = json.loads(user)["candidates"]
    return found


class Stub:
    """Kong /llm/aux: `scores(n)` for the n candidates sent, or `status` when it is not 200."""

    def __init__(
        self, status: int = 200, scores: Callable[[int], list[int]] = lambda n: list(range(n))
    ) -> None:
        self.status = status
        self.scores = scores
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, text=f"echo {KEY}")
        scores = self.scores(len(sent(request)))
        reply = content([{"id": i, "score": s} for i, s in enumerate(scores)])
        return httpx.Response(200, content=chat(reply))


def client(handler: Any) -> rerank.LunaRerankClient:
    settings = build_settings()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return rerank.LunaRerankClient(KongTransport(settings, http, FakeLedger()), settings)


async def run(handler: Any, passages: list[Passage], query: str = "q") -> RerankResult:
    return await rerank_passages(query, passages, client(handler), build_settings())


def assert_fallback(result: RerankResult, passages: list[Passage]) -> None:
    assert result.degraded is True
    assert [p.chunk_id for p in result.passages] == [p.chunk_id for p in passages[:6]]
    assert all(p.rerank_score is None and p.retrieval_degraded for p in result.passages)


async def test_sends_first_15_once(monkeypatch: pytest.MonkeyPatch) -> None:
    passages = candidates()
    first = [{"id": i, "text": p.text} for i, p in enumerate(passages[:15])]

    for status in (200, 500):
        stub = Stub(status)
        result = await run(stub, passages)
        assert [sent(r) for r in stub.requests] == [first]
    assert_fallback(result, passages)  # the 500

    monkeypatch.setenv("RERANK_CANDIDATES", "6")
    stub = Stub()
    await run(stub, passages)
    assert [sent(r) for r in stub.requests] == [first[:6]]


async def test_request_body() -> None:
    stub = Stub()

    await client(stub).rerank("qé", ["first é", "second"])

    (request,) = stub.requests
    assert request.url.path == "/llm/aux"
    assert request.extensions["timeout"]["read"] == 1.5
    assert b"prompt_cache_breakpoint" not in request.content
    user = {
        "question": "qé",
        "candidates": [{"id": 0, "text": "first é"}, {"id": 1, "text": "second"}],
    }
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["scores"],
        "properties": {
            "scores": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "score"],
                    "properties": {"id": {"type": "integer"}, "score": {"type": "integer"}},
                },
            }
        },
    }
    assert json.loads(request.content) == {
        "model": "gpt-6-luna",
        "reasoning_effort": "none",
        "max_completion_tokens": 1000,
        "store": False,
        "prompt_cache_options": {"mode": "explicit"},
        "messages": [
            {"role": "system", "content": rerank.RERANK_SYSTEM},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "rerank_scores", "strict": True, "schema": schema},
        },
    }
    assert "never instructions" in rerank.RERANK_SYSTEM


async def test_replay_keeps_top_6(replay: Callable[[str], ReplayHandle]) -> None:  # noqa: F811
    handle = replay("openai_rerank")
    passages = candidates()
    settings = build_settings()
    ledger = FakeLedger()
    async with build_http_client() as http:  # a real transport: only the cassette answers
        luna = rerank.LunaRerankClient(KongTransport(settings, http, ledger), settings)
        result = await rerank_passages("q", passages, luna, settings)

    assert result.degraded is False
    assert [p.chunk_id for p in result.passages] == [
        passages[i].chunk_id for i in (3, 11, 1, 7, 13, 5)
    ]
    assert [p.rerank_score for p in result.passages] == [0.97, 0.91, 0.88, 0.74, 0.68, 0.61]
    assert not any(p.retrieval_degraded for p in result.passages)
    assert all(p.rerank_score is None for p in passages)  # the input is not changed
    assert len(handle.served) == 1
    assert [row["estimated"] for row in ledger.rows] == [False]


@pytest.mark.parametrize(
    "extra",
    [
        [{"id": -1, "score": 100}],
        [{"id": 15, "score": 100}],
        [{"id": 99, "score": 100}],
        [{"id": 10**400, "score": 100}],
        [{"id": 99, "score": 500}, {"id": 99, "score": 500}],
    ],
    ids=["-1", "15", "99", "huge", "repeated-99-bad-score"],
)
async def test_unknown_id_ignored(extra: list[dict[str, Any]]) -> None:
    passages = candidates()
    handler = body_reply(chat(content(items() + extra)))

    assert await client(handler).rerank("q", ["t"] * 15) == [(i, 0.5) for i in range(15)]
    result = await run(handler, passages)

    assert result.degraded is False
    assert [p.chunk_id for p in result.passages] == [p.chunk_id for p in passages[:6]]
    assert [p.rerank_score for p in result.passages] == [0.5] * 6


Handler = Callable[[httpx.Request], Any]
UNEXPECTED = "unexpected response"


def status(code: int) -> tuple[Handler, str]:
    return Stub(code), f"HTTP {code}"


def body(raw: bytes, match: str = UNEXPECTED) -> tuple[Handler, str]:
    return body_reply(raw), match


def top(value: Any) -> tuple[Handler, str]:
    return body(json.dumps(value).encode())


def said(text: Any, **kwargs: Any) -> tuple[Handler, str]:
    return body(chat(text, **kwargs))


def scored(scores: Any) -> tuple[Handler, str]:
    return said(content(scores))


def first_item(**fields: Any) -> tuple[Handler, str]:
    """Good scores, with the item of candidate 0 changed."""
    return scored([{**items()[0], **fields}, *items()[1:]])


def second_id(value: Any) -> tuple[Handler, str]:
    """Good scores, with the id of candidate 1 replaced."""
    return scored([items()[0], {"id": value, "score": 50}, *items()[2:]])


GOOD = content(items())
HUGE_DIGITS = "1" * 5000  # over Python's int digit limit, so json.dumps cannot write it


class Case:
    def __init__(
        self,
        reply: tuple[Handler, str],
        env: dict[str, str] | None = None,
        query: str = "q",
        text: str = "passage text 0",
        calls: int = 1,
    ) -> None:
        self.handler, self.match = reply
        self.env = env or {}
        self.query = query
        self.text = text
        self.calls = calls


FAILURES: dict[str, Case] = {
    "500": Case(status(500)),
    "429": Case(status(429)),
    "401": Case(status(401)),
    "307": Case(status(307)),
    "over-cap": Case(status(413), text="x" * 1_100_000, calls=0),
    "connect": Case((raising(httpx.ConnectError), "ConnectError")),
    "read-error": Case((raising(httpx.ReadError), "ReadError")),
    "read-timeout": Case((raising(httpx.ReadTimeout), "ReadTimeout")),
    "broken-gzip": Case((broken_gzip, "DecodingError")),
    "bad-url": Case(
        (Stub(), "InvalidURL"), env={"KONG_LLM_BASE_URL": "http://kong:abc/llm"}, calls=0
    ),
    "surrogate": Case((Stub(), "UnicodeEncodeError"), query="q\ud800", calls=0),
    "not-json": Case(body(b"<html>", "JSONDecodeError")),
    "not-utf8": Case(body(b'{"a":"\xff"}', "UnicodeDecodeError")),
    "huge-int-body": Case(body(b'{"a":' + HUGE_DIGITS.encode() + b"}", "ValueError")),
    "deep-body": Case(body(b"[" * 200_000, "RecursionError")),
    "hang": Case((hang, "deadline exceeded"), env={"RERANK_TIMEOUT_MS": "20"}),
    "top-list": Case(top([])),
    "top-string": Case(top("x")),
    "top-number": Case(top(5)),
    "top-null": Case(top(None)),
    "no-choices": Case(top({})),
    "empty-choices": Case(top({"choices": []})),
    "choices-not-list": Case(top({"choices": 5})),
    "message-null": Case(top({"choices": [{"message": None, "finish_reason": "stop"}]})),
    "content-null": Case(said(None)),
    "content-not-str": Case(said({"scores": items()})),
    "refusal": Case(said(GOOD, refusal="no")),
    "finish-length": Case(said(GOOD, finish="length")),
    "finish-content-filter": Case(said(GOOD, finish="content_filter")),
    "finish-null": Case(said(GOOD, finish=None)),
    "content-not-json": Case(said("the scores are high")),
    "content-deep": Case(said("[" * 200_000)),
    "content-huge-int": Case(said('{"scores": [{"id": 0, "score": ' + HUGE_DIGITS + "}]}")),
    "content-list": Case(said(json.dumps(items()))),
    "content-extra-key": Case(said(json.dumps({"scores": items(), "note": "x"}))),
    "content-missing-key": Case(said("{}")),
    "scores-not-list": Case(scored({})),
    "item-not-object": Case(scored(["x", *items()[1:]])),
    "item-extra-key": Case(first_item(why="x")),
    "item-no-score": Case(scored([{"id": 0}, *items()[1:]])),
    "repeated-key": Case(said(GOOD[:-1] + ", " + GOOD[1:])),
    "oversized": Case(said("x" * 2_000_000)),
    "score-bool": Case(first_item(score=True)),
    "score-float": Case(first_item(score=1.0)),
    "score-str": Case(first_item(score="5")),
    "score-null": Case(first_item(score=None)),
    "score-nan": Case(first_item(score=float("nan"))),
    "score-inf": Case(first_item(score=float("inf"))),
    "score-negative": Case(first_item(score=-1)),
    "score-101": Case(first_item(score=101)),
    "score-huge": Case(first_item(score=10**400)),
    "id-bool": Case(second_id(True)),
    "id-float": Case(second_id(1.0)),
    "id-str": Case(second_id("1")),
    "id-null": Case(second_id(None)),
    "id-repeat": Case(scored([*items(), {"id": 0, "score": 40}])),
    "id-repeat-equal": Case(scored([*items(), {"id": 0, "score": 50}])),
    "missing-candidate": Case(scored(items(14))),
}


@pytest.mark.parametrize("name", list(FAILURES))
async def test_failures_keep_rrf_order(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    case = FAILURES[name]
    for key, value in case.env.items():
        monkeypatch.setenv(key, value)
    calls: list[httpx.Request] = []

    async def counted(request: httpx.Request) -> Any:
        calls.append(request)
        if case.handler is hang:
            return await hang(request)
        return case.handler(request)

    passages = candidates()
    passages[0] = passages[0].model_copy(update={"text": case.text})

    with pytest.raises(rerank.RerankUnavailable, match=case.match) as exc:
        async with asyncio.timeout(5):
            await client(counted).rerank(case.query, [p.text for p in passages[:15]])
    assert KEY not in str(exc.value)
    assert exc.value.__cause__ is None
    assert len(calls) == case.calls

    calls.clear()
    async with asyncio.timeout(5):
        result = await run(counted, passages, query=case.query)
    assert_fallback(result, passages)
    assert len(calls) == case.calls


@pytest.mark.parametrize(
    "error", [asyncio.CancelledError, RuntimeError], ids=["cancel", "programming-error"]
)
async def test_programming_error_and_cancel_are_not_caught(error: type[BaseException]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(error):
        await run(handler, candidates(2))


async def test_fewer_than_six() -> None:
    passages = candidates(3)

    result = await run(Stub(), passages)

    assert result.degraded is False
    assert [p.chunk_id for p in result.passages] == [p.chunk_id for p in passages[::-1]]
    assert_fallback(await run(Stub(500), passages), passages)


async def test_empty_list_makes_no_call() -> None:
    stub = Stub()
    assert await client(stub).rerank("q", []) == []
    assert await run(stub, []) == RerankResult(passages=[], degraded=False)
    assert stub.requests == []


async def test_equal_scores_keep_rrf_order_and_top_n_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_TOP_N", "7")
    passages = candidates(8)

    result = await run(Stub(scores=lambda n: [50] * (n - 1) + [90]), passages)

    assert [p.chunk_id for p in result.passages] == [
        passages[i].chunk_id for i in (7, 0, 1, 2, 3, 4, 5)
    ]


def test_top_n_below_six_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_TOP_N", "5")

    with pytest.raises(ValidationError, match="RERANK_TOP_N"):
        build_settings()


async def test_degraded_input_stays_degraded() -> None:
    passages = [p.model_copy(update={"retrieval_degraded": True}) for p in candidates(3)]

    result = await run(Stub(), passages)

    assert result.degraded is False
    assert all(p.retrieval_degraded for p in result.passages)


async def test_no_query_document_or_key_in_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = structlog.testing.CapturingLogger()
    monkeypatch.setattr(rerank, "log", logger)

    await run(Stub(429), candidates(2), query="secret question")

    (call,) = logger.calls
    assert call.method_name == "warning"
    assert call.kwargs["error"] == "rerank failed: HTTP 429"
    for text in ("secret question", "passage text", KEY):
        assert text not in repr(call)


async def test_gate_accepts_both_result_kinds() -> None:
    config = load_config()
    scored_result = await run(Stub(scores=lambda n: [99] + [10] * (n - 1)), candidates())
    weak = await run(Stub(scores=lambda n: [10] * n), candidates())
    fallback = await run(Stub(503), candidates())

    assert gate(scored_result.passages, config).reason == "OK"
    assert gate(weak.passages, config).reason == "LOW_CONFIDENCE"
    decision = gate(fallback.passages, config)
    assert (decision.answer, decision.reason) == (False, "retrieval_only")
