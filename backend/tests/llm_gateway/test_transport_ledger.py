"""Every paid answer of Kong becomes one `llm_ledger` row (E2-T7).

Expected tokens and costs are literals, or computed from the bytes the client really sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
from collections.abc import AsyncIterator, Callable, Iterator, MutableMapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import anyio
import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from src.llm_gateway import meter
from src.llm_gateway import transport as transport_module
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport, build_http_client
from tests.helpers.http_replay import replay  # noqa: F401  (fixture)
from tests.llm_gateway.support import (
    ANSWER,
    HEAD,
    HEADERS,
    S0,
    USAGE_EVENT,
    A,
    AlwaysAllowBudget,
    B,
    FakeLedger,
    build_settings,
    chunk,
    collect,
    done,
    drain,
    error,
    gateway_over,
    line,
    make_request,
    reply,
    sse_lines,
)
from tests.llm_gateway.test_retry import (
    drop_before_first_token,
    full_answer_close_fails,
    ok,
    status,
)

Logs = list[MutableMapping[str, Any]]

TENANT = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
TURN = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
OTHER_ID = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
TERRA = "gpt-6.1-terra"
LUNA = "gpt-6-luna"
EMBED = "text-embedding-3-small"
EMBED_BODY: dict[str, Any] = {"model": EMBED, "input": "What is alpha?"}
AUX_BODY: dict[str, Any] = {"model": LUNA, "messages": [{"role": "user", "content": "Rank."}]}
# RAW_USAGE on terra: 4 x 1.00 + 64 x 0.05 + 32 x 1.25 + 20 x 5.00, per million.
SMALL_COST = Decimal("0.0001472")


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> Iterator[Logs]:
    structlog.contextvars.clear_contextvars()
    # Fresh loggers: a cached one ignores `capture_logs`.
    monkeypatch.setattr(transport_module, "log", structlog.get_logger())
    monkeypatch.setattr(meter, "log", structlog.get_logger())
    with capture_logs() as entries:
        yield entries
    structlog.contextvars.clear_contextvars()


def row(
    model: str,
    tokens_in: int,
    tokens_out: int,
    cost: Decimal,
    *,
    request_id: str | None = "req-1",
    tenant_id: UUID | None = TENANT,
    turn_id: UUID | None = TURN,
    month: date | None = None,
    estimated: bool = False,
) -> dict[str, Any]:
    return {
        "provider": "openai",
        "model": model,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": cost,
        "request_id": request_id,
        "tenant_id": tenant_id,
        "turn_id": turn_id,
        "month": month,
        "estimated": estimated,
    }


def bound(sent: httpx.Request) -> int:
    """The token bound of a request: a token is at least one byte of the body."""
    return len(sent.content)


def cost_of(tokens_in: int, rate_in: str, tokens_out: int = 0, rate_out: str = "0") -> Decimal:
    return (tokens_in * Decimal(rate_in) + tokens_out * Decimal(rate_out)).scaleb(-6)


def events_of(logs: Logs, name: str) -> Logs:
    return [entry for entry in logs if entry["event"] == name]


def client(handler: Callable[[httpx.Request], Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def json_reply(payload: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(200, json=payload)


async def test_stream_and_post_json_append(
    logs: Logs,
    replay: Callable[[str], Any],  # noqa: F811
) -> None:
    replay("openai_answer_cited")
    settings = build_settings()
    ledger = FakeLedger()

    async with build_http_client() as http:
        transport = KongTransport(settings, http, ledger)
        with structlog.contextvars.bound_contextvars(
            request_id="other", tenant_id=OTHER_ID, turn_id=OTHER_ID
        ):
            await collect(
                LLMGateway(transport, settings, AlwaysAllowBudget()), make_request(settings)
            )
        await drain(transport)

    usages = [
        {"prompt_tokens": 1000, "total_tokens": 1000},
        {"prompt_tokens": 1000, "completion_tokens": 100},
    ]
    async with client(lambda _: httpx.Response(200, json={"usage": usages.pop(0)})) as http:
        transport = KongTransport(settings, http, ledger)
        with structlog.contextvars.bound_contextvars(request_id="req-embed"):
            await transport.post_json("embeddings", EMBED_BODY, 5)
        await drain(transport)
        await transport.post_json("aux", AUX_BODY, 5, request_id="req-aux")
        await drain(transport)

    none = {"tenant_id": None, "turn_id": None}
    assert ledger.rows == [
        row(TERRA, 6100, 800, Decimal("0.00839")),
        row(EMBED, 1000, 0, Decimal("0.00002"), request_id="req-embed", **none),
        row(LUNA, 1000, 100, Decimal("0.00015"), request_id="req-aux", **none),
    ]


async def test_interrupted_stream_upper_bound(
    logs: Logs,
    replay: Callable[[str], Any],  # noqa: F811
) -> None:
    replay("openai_answer_interrupted")
    settings = build_settings()
    ledger = FakeLedger()
    sent: list[httpx.Request] = []

    async def keep(request: httpx.Request) -> None:
        sent.append(request)

    async with build_http_client() as http:
        http.event_hooks["request"].append(keep)
        transport = KongTransport(settings, http, ledger)
        events = await collect(
            LLMGateway(transport, settings, AlwaysAllowBudget()), make_request(settings)
        )
        await drain(transport)

    assert events[-1] == error("UPSTREAM_INTERRUPTED")
    assert len(sent) == 1
    n = bound(sent[0])
    cost = cost_of(n, "1.25", 1200, "5.00")
    assert ledger.rows == [row(TERRA, n, 1200, cost, estimated=True)]
    warnings = events_of(logs, "ledger_usage_missing")
    assert [(w["log_level"], w["request_id"]) for w in warnings] == [("warning", "req-1")]

    gateway = gateway_over(settings, lambda _: httpx.Response(500), ledger)
    assert await collect(gateway, make_request(settings)) == [
        {"type": "degraded", "reason": "answer_model_unavailable"},
        {"type": "degraded", "reason": "retrieval_only"},
        done("retrieval_only"),
    ]
    await drain(gateway._transport)
    assert len(ledger.rows) == 1


async def test_ids_from_contextvars(logs: Logs) -> None:
    ledger = FakeLedger()
    async with client(json_reply({"usage": {"prompt_tokens": 1000}})) as http:
        transport = KongTransport(build_settings(), http, ledger)
        with structlog.contextvars.bound_contextvars(
            request_id="req-ctx",
            tenant_id=str(TENANT),
            turn_id=str(TURN),
            budget_month="2026-11-01",
        ):
            await transport.post_json("embeddings", EMBED_BODY, 5)
        await drain(transport)
        await transport.post_json("embeddings", EMBED_BODY, 5)
        await drain(transport)

    cost = Decimal("0.00002")
    assert ledger.rows == [
        row(EMBED, 1000, 0, cost, request_id="req-ctx", month=date(2026, 11, 1)),
        row(EMBED, 1000, 0, cost, request_id=None, tenant_id=None, turn_id=None),
    ]


async def test_append_failure_does_not_fail_call(logs: Logs) -> None:
    settings = build_settings()
    ledger = FakeLedger(error=RuntimeError("secret answer"))
    gateway = gateway_over(settings, lambda _: ok(), ledger)

    assert await collect(gateway, make_request(settings)) == [*A, *B, USAGE_EVENT, done("stop")]
    await drain(gateway._transport)
    data = {"data": [1], "usage": {"prompt_tokens": 1000}}
    async with client(json_reply(data)) as http:
        transport = KongTransport(settings, http, ledger)
        assert await transport.post_json("embeddings", EMBED_BODY, 5, request_id="req-2") == data
        await drain(transport)

    failed = events_of(logs, "ledger_append_failed")
    assert [
        (f["request_id"], f["model"], f["tokens_in"], f["tokens_out"], f["error"]) for f in failed
    ] == [
        ("req-1", TERRA, 100, 20, "RuntimeError"),
        ("req-2", EMBED, 1000, 0, "RuntimeError"),
    ]
    for text in ("Alpha", "Beta", "q one", "secret"):
        assert text not in str(logs)


async def test_hanging_ledger_does_not_delay_call(
    logs: Logs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_module, "LEDGER_WRITE_LIMIT_S", 1.0)
    settings = build_settings()
    ledger = FakeLedger(gate=asyncio.Event())  # never set
    gateway = gateway_over(settings, lambda _: ok(), ledger)
    data = {"usage": {"prompt_tokens": 1000}}

    async with asyncio.timeout(0.8):
        events = await collect(gateway, make_request(settings))
    assert events == [*A, *B, USAGE_EVENT, done("stop")]
    assert len(gateway._transport._writes) == 1

    async with client(json_reply(data)) as http:
        transport = KongTransport(settings, http, ledger)
        async with asyncio.timeout(0.8):
            assert await transport.post_json("embeddings", EMBED_BODY, 5) == data
        assert len(transport._writes) == 1
        await drain(transport)
    await drain(gateway._transport)

    failed = events_of(logs, "ledger_append_failed")
    assert [f["error"] for f in failed] == ["TimeoutError", "TimeoutError"]


@pytest.mark.parametrize(
    ("first", "estimated"),
    [
        (status(429, **{"retry-after": "0"}), [False]),
        (status(500), [False]),
        (drop_before_first_token, [True, False]),
    ],
    ids=["429", "500", "drop_before_first_token"],
)
async def test_retry_gives_one_row_per_2xx(
    logs: Logs, first: Callable[[], httpx.Response], estimated: list[bool]
) -> None:
    settings = build_settings()
    ledger = FakeLedger()
    replies = [first, ok]
    gateway = gateway_over(settings, lambda _: replies.pop(0)(), ledger)

    events = await collect(gateway, make_request(settings))
    await drain(gateway._transport)

    assert events == [*A, *B, USAGE_EVENT, done("stop")]
    assert [r["estimated"] for r in ledger.rows] == estimated


def stalled_after_one_sentence(_: httpx.Request) -> httpx.Response:
    async def body() -> AsyncIterator[bytes]:
        yield chunk({"content": HEAD + S0})
        await asyncio.Event().wait()

    return httpx.Response(200, headers=HEADERS, content=body())


@pytest.mark.parametrize("how", ["task", "anyio_scope"])
async def test_cancel_while_reading_keeps_one_row(logs: Logs, how: str) -> None:
    settings = build_settings()
    ledger = FakeLedger()
    gateway = gateway_over(settings, stalled_after_one_sentence, ledger)
    got = asyncio.Event()

    async def consume() -> None:
        async for _ in gateway.stream(make_request(settings)):
            got.set()

    async with asyncio.timeout(3):
        if how == "task":
            task = asyncio.create_task(consume())
            await got.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            async with anyio.create_task_group() as group:
                group.start_soon(consume)
                await got.wait()
                group.cancel_scope.cancel()
        await drain(gateway._transport)

    assert [(r["estimated"], r["tokens_out"]) for r in ledger.rows] == [(True, 1200)]


@pytest.mark.parametrize("call", ["stream", "post_json"])
async def test_cancel_during_append_keeps_one_row(
    logs: Logs, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    monkeypatch.setattr(transport_module, "LEDGER_WAIT_S", 5.0)
    settings = build_settings()
    ledger = FakeLedger(gate=asyncio.Event())

    def handler(_: httpx.Request) -> httpx.Response:
        if call == "stream":
            return ok()
        return httpx.Response(200, json={"usage": {"prompt_tokens": 1000}})

    gateway = gateway_over(settings, handler, ledger)
    transport = gateway._transport
    work = (
        collect(gateway, make_request(settings))
        if call == "stream"
        else transport.post_json("embeddings", EMBED_BODY, 5)
    )

    async with asyncio.timeout(3):
        caller = asyncio.ensure_future(work)
        await ledger.started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        ledger.gate.set()  # type: ignore[union-attr]
        await drain(transport)

    assert [r["estimated"] for r in ledger.rows] == [False]


@pytest.mark.parametrize(("stop_at", "estimated"), [("delta", True), ("done", False)])
async def test_consumer_closes_keeps_one_row(logs: Logs, stop_at: str, estimated: bool) -> None:
    settings = build_settings()
    ledger = FakeLedger()
    gateway = gateway_over(settings, lambda _: ok(), ledger)
    events = gateway.stream(make_request(settings))

    async for event in events:
        if event.type == stop_at:
            break
    await events.aclose()  # type: ignore[attr-defined]
    await drain(gateway._transport)

    assert [r["estimated"] for r in ledger.rows] == [estimated]


async def test_aclosing_writes_the_row_before_exit(logs: Logs) -> None:
    settings = build_settings()
    ledger = FakeLedger()
    response = ok()
    gateway = gateway_over(settings, lambda _: response, ledger)

    async with contextlib.aclosing(gateway.stream(make_request(settings))) as events:
        async for event in events:
            if event.type == "done":
                break
    await drain(gateway._transport)

    assert response.is_closed
    assert [r["estimated"] for r in ledger.rows] == [False]


async def test_close_failure_still_appends(logs: Logs) -> None:
    settings = build_settings()
    ledger = FakeLedger()
    gateway = gateway_over(settings, lambda _: full_answer_close_fails(), ledger)

    events = await collect(gateway, make_request(settings))
    await drain(gateway._transport)

    assert events == [*A, *B, USAGE_EVENT, done("stop")]
    assert ledger.rows == [row(TERRA, 100, 20, SMALL_COST)]


@pytest.mark.parametrize("encoding", ["plain", "gzip"])
async def test_usage_read_across_chunk_boundaries(logs: Logs, encoding: str) -> None:
    lines = sse_lines([ANSWER])
    lines.insert(1, b'data: {"choices":[],"usage":null}\r\n\r\n')
    raw = b"".join(lines)
    headers = dict(HEADERS)
    if encoding == "gzip":
        raw = gzip.compress(raw)
        headers["content-encoding"] = "gzip"
    pieces = [raw[i : i + 7] for i in range(0, len(raw), 7)]
    settings = build_settings()
    ledger = FakeLedger()
    gateway = gateway_over(settings, lambda _: reply(pieces, headers), ledger)

    events = await collect(gateway, make_request(settings))
    await drain(gateway._transport)

    assert events == [*A, *B, USAGE_EVENT, done("stop")]
    assert ledger.rows == [row(TERRA, 100, 20, SMALL_COST)]


async def test_unreadable_chunk_is_estimated(logs: Logs) -> None:
    lines = sse_lines([ANSWER])
    lines.insert(1, b"data: not json\r\n\r\n")
    settings = build_settings()
    ledger = FakeLedger()
    gateway = gateway_over(settings, lambda _: reply(lines), ledger)

    events = await collect(gateway, make_request(settings))
    await drain(gateway._transport)

    assert events[-1] == error("UPSTREAM_INTERRUPTED")
    assert [(r["estimated"], r["tokens_out"]) for r in ledger.rows] == [(True, 1200)]


def usage_of(**fields: Any) -> bytes:
    return json.dumps({"usage": fields}).encode()


# id -> (role, reply body, max_completion_tokens of the request body, tokens_out of the row)
NO_USAGE: dict[str, tuple[str, bytes, int | None, int]] = {
    "no_usage": ("embeddings", b'{"data":[1]}', None, 0),
    "empty_usage": ("embeddings", b'{"usage":{}}', None, 0),
    "zero_prompt": ("embeddings", usage_of(prompt_tokens=0), None, 0),
    "bool_prompt": ("embeddings", usage_of(prompt_tokens=True), None, 0),
    "str_prompt": ("embeddings", usage_of(prompt_tokens="5"), None, 0),
    "aux_no_completion": ("aux", usage_of(prompt_tokens=10), None, 1200),
    "aux_body_limit": ("aux", b"{}", 1000, 1000),
    "reply_is_a_list": ("embeddings", b"[1]", None, 0),
    "reply_not_json": ("embeddings", b"nope", None, 0),
    **{
        f"{key}_{name}": (
            "aux",
            usage_of(prompt_tokens=100, completion_tokens=20, prompt_tokens_details={key: count}),
            None,
            1200,
        )
        for key in ("cached_tokens", "cache_write_tokens")
        for name, count in (("over_prompt", 101), ("huge", 10**15), ("negative", -1))
    },
}


@pytest.mark.parametrize("case", list(NO_USAGE))
async def test_post_json_without_usage_is_estimated(logs: Logs, case: str) -> None:
    role, content, limit, tokens_out = NO_USAGE[case]
    body = dict(EMBED_BODY if role == "embeddings" else AUX_BODY)
    if limit is not None:
        body["max_completion_tokens"] = limit
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=content)

    ledger = FakeLedger()
    async with client(handler) as http:
        transport = KongTransport(build_settings(), http, ledger)
        call = transport.post_json(role, body, 5, request_id="req-1")  # type: ignore[arg-type]
        if case == "reply_not_json":
            with pytest.raises(ValueError):
                await call
        else:
            assert await call == json.loads(content)
        await drain(transport)

    n = bound(sent[0])
    cost = (
        cost_of(n, "0.02")
        if role == "embeddings"
        else cost_of(n, "0.125", tokens_out, "0.50")  # aux: all input priced as cache writes
    )
    assert ledger.rows == [
        row(body["model"], n, tokens_out, cost, tenant_id=None, turn_id=None, estimated=True)
    ]
    assert len(events_of(logs, "ledger_usage_missing")) == 1


@pytest.mark.parametrize(
    ("key", "rate"), [("cached_tokens", "0.01"), ("cache_write_tokens", "0.125")]
)
async def test_detail_equal_to_prompt_tokens_is_priced(logs: Logs, key: str, rate: str) -> None:
    usage = {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {key: 100}}
    ledger = FakeLedger()
    async with client(json_reply({"usage": usage})) as http:
        transport = KongTransport(build_settings(), http, ledger)
        await transport.post_json("aux", AUX_BODY, 5, request_id="req-1")
        await drain(transport)

    cost = cost_of(100, rate, 20, "0.50")
    assert ledger.rows == [row(LUNA, 100, 20, cost, tenant_id=None, turn_id=None)]


def read_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize(
    ("handler", "text", "raised"),
    [
        (lambda _: httpx.Response(400), "x", httpx.HTTPStatusError),
        (lambda _: httpx.Response(500), "x", httpx.HTTPStatusError),
        (lambda _: httpx.Response(307), "x", httpx.HTTPStatusError),
        (lambda _: httpx.Response(200), "x" * 1_100_000, httpx.HTTPStatusError),
        (read_timeout, "x", httpx.ReadTimeout),
        (None, "x", None),
    ],
    ids=["400", "500", "307", "local_413", "read_timeout", "stream_400"],
)
async def test_no_row_for_error_status(
    logs: Logs,
    handler: Callable[[httpx.Request], httpx.Response] | None,
    text: str,
    raised: type[Exception] | None,
) -> None:
    settings = build_settings()
    ledger = FakeLedger()
    gateway = gateway_over(settings, handler or (lambda _: httpx.Response(400)), ledger)
    transport = gateway._transport

    if raised is None:
        assert await collect(gateway, make_request(settings)) == [error("UNAVAILABLE")]
    else:
        with pytest.raises(raised):
            await transport.post_json("embeddings", {"model": EMBED, "input": text}, 5)
    await drain(transport)

    assert ledger.rows == []


async def test_null_max_completion_tokens_is_estimated(logs: Logs) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=b"{}")

    settings = build_settings()
    ledger = FakeLedger()
    async with client(handler) as http:
        transport = KongTransport(settings, http, ledger)
        body = {**AUX_BODY, "max_completion_tokens": None}
        await transport.post_json("aux", body, 5, request_id="req-1")
        await drain(transport)

    assert [(r["estimated"], r["tokens_out"]) for r in ledger.rows] == [
        (True, settings.answer_max_completion_tokens)
    ]


async def test_ids_are_read_at_stream_open(logs: Logs) -> None:
    ledger = FakeLedger()
    async with client(lambda _: ok()) as http:
        transport = KongTransport(build_settings(), http, ledger)
        with structlog.contextvars.bound_contextvars(request_id="req-first"):
            async with transport.stream("answer", {"model": TERRA}) as response:
                structlog.contextvars.bind_contextvars(request_id="req-later")
                async for _ in response.aiter_bytes():
                    pass
        await drain(transport)

    assert [r["request_id"] for r in ledger.rows] == ["req-first"]


async def test_usage_on_a_chunk_with_choices_is_estimated(logs: Logs) -> None:
    lines = sse_lines([ANSWER], usage=None)
    usage = {"prompt_tokens": 100, "completion_tokens": 20}
    lines.insert(1, line({"choices": [{"index": 0, "delta": {}}], "usage": usage}))
    settings = build_settings()
    ledger = FakeLedger()
    gateway = gateway_over(settings, lambda _: reply(lines), ledger)

    await collect(gateway, make_request(settings))
    await drain(gateway._transport)

    assert [r["estimated"] for r in ledger.rows] == [True]


# ---------------------------------------------------------------------------
# What may have been billed with no row (E2-T13): the call entries of a turn
# ---------------------------------------------------------------------------


def turn_id_of(n: int) -> UUID:
    return UUID(int=1000 + n)


async def send(
    transport: KongTransport, role: str, body: dict[str, Any], turn: UUID, how: str = "post_json"
) -> None:
    """One call of `turn`; an error of the call itself is the caller's business, not the test's."""
    with contextlib.suppress(httpx.HTTPError):
        if how == "post_json":
            await transport.post_json(role, body, 5, turn_id=turn)  # type: ignore[arg-type]
        else:
            async with transport.stream(role, body, turn_id=turn) as response:  # type: ignore[arg-type]
                if response.is_success:
                    await response.aread()


def fails(exc: type[httpx.TransportError]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("no reply", request=request)

    return handler


def answers(code: int, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    return lambda _: httpx.Response(code, headers=names)


KONG_ITSELF = {"x_kong_response_latency": "1"}
ALB = {"server": "awselb/2.0"}


async def test_unbilled_outcomes_leave_nothing(logs: Logs) -> None:
    outcomes = [
        fails(httpx.ConnectError),
        fails(httpx.ConnectTimeout),
        fails(httpx.PoolTimeout),
        answers(302),
        answers(401),
        answers(404),
        answers(413),
        answers(429),
        answers(500, **KONG_ITSELF),
        answers(503, **KONG_ITSELF),
        answers(502, **ALB),
        answers(503, **ALB),
        answers(504, **ALB),
    ]
    big = {"model": LUNA, "input": "x" * 1_100_000}  # the local 413: nothing is sent
    cases = [(handler, AUX_BODY) for handler in outcomes] + [(fails(httpx.ReadTimeout), big)]
    ledger = FakeLedger()

    for number, (handler, body) in enumerate(cases):
        for how in ("post_json", "stream"):
            turn = turn_id_of(number * 2 + (how == "stream"))
            async with client(handler) as http:
                transport = KongTransport(build_settings(), http, ledger)
                await send(transport, "aux", body, turn, how)
                await drain(transport)
                assert transport.missing_usd(turn) == Decimal(0), (number, how)

    assert ledger.rows == []


def luna_bound(sent: httpx.Request, out: int = 1200) -> Decimal:
    """Every body byte a token at the cache-write price, plus the whole output."""
    return cost_of(len(sent.content), "0.125", out, "0.50")


async def test_billable_outcomes_stay_missing(logs: Logs) -> None:
    settings = build_settings()
    assert settings.answer_max_completion_tokens == 1200
    outcomes = [
        fails(httpx.ReadTimeout),
        fails(httpx.WriteTimeout),
        fails(httpx.ReadError),
        fails(httpx.RemoteProtocolError),
        answers(500),
        answers(500, **ALB),  # the ALB answers 0 only for 502, 503 and 504
        answers(502, via="kong/3.9.5"),  # proxied: the provider may have billed
    ]
    # (body, its bound from the sent request)
    bodies: list[tuple[dict[str, Any], Callable[[httpx.Request], Decimal]]] = [
        (AUX_BODY, luna_bound),
        (
            {**AUX_BODY, "model": TERRA},
            lambda sent: cost_of(len(sent.content), "1.25", 1200, "5.00"),
        ),
        ({**AUX_BODY, "max_completion_tokens": 100}, lambda sent: luna_bound(sent, 100)),
        # No model: priced with the dearest row; a null limit: the answer's.
        (
            {"messages": [], "max_completion_tokens": None},
            lambda sent: cost_of(len(sent.content), "2.50", 1200, "10.00"),
        ),
    ]
    cases = [(handler, *bodies[0]) for handler in outcomes]
    cases += [(fails(httpx.ReadTimeout), *item) for item in bodies[1:]]

    for number, (handler, body, expected) in enumerate(cases):
        for how in ("post_json", "stream"):
            turn = turn_id_of(number * 2 + (how == "stream"))
            sent: list[httpx.Request] = []

            def keep(
                request: httpx.Request,
                handler: Callable[[httpx.Request], httpx.Response] = handler,
                sent: list[httpx.Request] = sent,
            ) -> httpx.Response:
                sent.append(request)
                return handler(request)

            ledger = FakeLedger()
            async with client(keep) as http:
                # `turn_id` is the argument; nothing is bound in contextvars.
                transport = KongTransport(settings, http, ledger)
                await send(transport, "aux", body, turn, how)
                await drain(transport)
                assert transport.missing_usd(turn) == expected(sent[0]), (number, how)
            assert ledger.rows == []

    # Two unanswered calls of one turn add up, and a later answered one takes neither away.
    turn = turn_id_of(500)
    replies = [fails(httpx.ReadTimeout), fails(httpx.ReadTimeout), json_reply({"usage": {}})]
    sent = []

    def script(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return replies[len(sent) - 1](request)

    longer = {**AUX_BODY, "messages": [{"role": "user", "content": "Rank these again."}]}
    async with client(script) as http:
        transport = KongTransport(settings, http, FakeLedger())
        await send(transport, "aux", AUX_BODY, turn)
        await send(transport, "aux", longer, turn)
        both = luna_bound(sent[0]) + luna_bound(sent[1])
        assert transport.missing_usd(turn) == both
        await send(transport, "aux", AUX_BODY, turn)
        await drain(transport)
        assert transport.missing_usd(turn) == both


@pytest.mark.parametrize(
    ("how", "where"),
    [("post_json", "headers"), ("stream", "headers"), ("post_json", "body")],
)
async def test_cancel_points_stay_missing(logs: Logs, how: str, where: str) -> None:
    reached = asyncio.Event()
    sent: list[httpx.Request] = []

    async def hang() -> AsyncIterator[bytes]:
        reached.set()
        await asyncio.Event().wait()
        yield b""

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if where == "body":
            return httpx.Response(200, content=hang())
        reached.set()
        await asyncio.Event().wait()
        raise AssertionError("never")

    turn = turn_id_of(1)
    async with client(handler) as http:
        transport = KongTransport(build_settings(), http, FakeLedger())
        async with asyncio.timeout(3):
            task = asyncio.create_task(send(transport, "aux", AUX_BODY, turn, how))
            await reached.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await drain(transport)
        assert transport.missing_usd(turn) == luna_bound(sent[0])


async def test_open_stream_is_missing(logs: Logs) -> None:
    turn = turn_id_of(1)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return ok()

    async with client(handler) as http:
        transport = KongTransport(build_settings(), http, FakeLedger())
        async with transport.stream("aux", AUX_BODY, turn_id=turn) as response:
            assert transport.missing_usd(turn) == luna_bound(sent[0])
            await response.aread()
        await drain(transport)
        assert transport.missing_usd(turn) == Decimal(0)


async def test_committed_row_closes_entry(logs: Logs) -> None:
    settings = build_settings()
    good = {"usage": {"prompt_tokens": 1000, "completion_tokens": 10}}
    turn, other = turn_id_of(1), turn_id_of(2)
    timeout = fails(httpx.ReadTimeout)
    replies: list[Callable[[httpx.Request], httpx.Response]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return replies.pop(0)(request)

    async with client(handler) as http:
        # A committed row: nothing is missing.
        transport = KongTransport(settings, http, FakeLedger())
        replies[:] = [json_reply(good)]
        await send(transport, "aux", AUX_BODY, turn)
        await drain(transport)
        assert transport.missing_usd(turn) == Decimal(0)

        # A failed append: the whole rest, also beside an unanswered call with a known bound.
        transport = KongTransport(settings, http, FakeLedger(error=RuntimeError("down")))
        replies[:] = [json_reply(good), timeout, timeout]
        await send(transport, "aux", AUX_BODY, turn)
        await drain(transport)
        assert transport.missing_usd(turn) is None
        await send(transport, "aux", AUX_BODY, turn)
        assert transport.missing_usd(turn) is None

        # `forget` drops one turn only.
        await send(transport, "aux", AUX_BODY, other)
        kept = transport.missing_usd(other)
        assert kept is not None and kept > 0
        transport.forget(turn)
        assert transport.missing_usd(turn) == Decimal(0)
        assert transport.missing_usd(other) == kept

        # A write that fails after `forget` does not file the turn again.
        gate = asyncio.Event()
        transport = KongTransport(settings, http, FakeLedger(error=RuntimeError("down"), gate=gate))
        replies[:] = [json_reply(good)]
        await send(transport, "aux", AUX_BODY, turn)
        transport.forget(turn)
        gate.set()
        await drain(transport)
        assert transport.missing_usd(turn) == Decimal(0)


@pytest.mark.parametrize("field", ["tenant_id", "turn_id", "month"])
async def test_bad_id_writes_row_with_null(logs: Logs, field: str) -> None:
    bound = {"tenant_id": str(TENANT), "turn_id": str(TURN), "budget_month": "2026-11-01"}
    bound["budget_month" if field == "month" else field] = "bad-value"
    reply_body = {"usage": {"prompt_tokens": 1000}}
    ledger = FakeLedger()

    async with client(json_reply(reply_body)) as http:
        transport = KongTransport(build_settings(), http, ledger)
        with structlog.contextvars.bound_contextvars(**bound):
            assert await transport.post_json("embeddings", EMBED_BODY, 5) == reply_body
        await drain(transport)

    good = {"tenant_id": TENANT, "turn_id": TURN, "month": date(2026, 11, 1)}
    [written] = ledger.rows
    assert {name: written[name] for name in good} == {**good, field: None}
    [line_] = events_of(logs, "ledger_bad_id")
    assert (line_["log_level"], line_["field"]) == ("error", field)
    assert "bad-value" not in str(line_)


async def test_ledger_writes_are_capped(logs: Logs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport_module, "LEDGER_WRITE_LIMIT_S", 0.5)
    settings = build_settings()

    class Counting(FakeLedger):
        inside = peak = 0

        async def append(self, **row: Any) -> None:
            self.inside += 1
            self.peak = max(self.peak, self.inside)
            try:
                await super().append(**row)
            finally:
                self.inside -= 1

    ledger = Counting(gate=asyncio.Event())  # never set
    turn = turn_id_of(1)
    async with client(json_reply({"usage": {"prompt_tokens": 1000}})) as http:
        transport = KongTransport(settings, http, ledger)
        async with asyncio.timeout(5):
            await asyncio.gather(
                *(
                    send(transport, "embeddings", EMBED_BODY, turn)
                    for _ in range(settings.db_pool_size + 3)
                )
            )
            # Past one limit, short of two: the wait for a slot is inside the limit.
            await transport.drain(limit_s=0.75)
        assert ledger.peak == settings.db_pool_size
        assert len(transport._writes) == 0
        assert transport.missing_usd(turn) is None


async def test_drain_waits_then_leaves_pending(logs: Logs) -> None:
    gate = asyncio.Event()
    ledger = FakeLedger(gate=gate)
    turn, other = turn_id_of(1), turn_id_of(2)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        usage = {"prompt_tokens": 1000, "completion_tokens": 10}
        return httpx.Response(200, json={"usage": usage})

    async with client(handler) as http:
        transport = KongTransport(build_settings(), http, ledger)
        await send(transport, "aux", AUX_BODY, turn)
        async with asyncio.timeout(3):
            await transport.drain(turn, limit_s=0.05)
        assert ledger.rows == []
        assert transport.missing_usd(turn) == luna_bound(sent[0])

        async with asyncio.timeout(0.5):  # another turn has nothing to wait for
            await transport.drain(other, limit_s=5)
        assert transport.missing_usd(other) == Decimal(0)

        gate.set()
        async with asyncio.timeout(3):
            await transport.drain(turn, limit_s=5)
        assert len(ledger.rows) == 1  # the drain cancelled nothing
        assert transport.missing_usd(turn) == Decimal(0)
