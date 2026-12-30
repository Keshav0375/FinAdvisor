"""EmbedClient through Kong (httpx MockTransport and one cassette): no key, no network."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from src.llm_gateway.transport import KongTransport, build_http_client
from src.retrieval.embeddings import (
    EmbedClient,
    EmbedDimMismatch,
    InMemoryEmbeddingCache,
    cache_key,
)
from src.retrieval.interfaces import EmbedUnavailable
from tests.helpers.http_replay import replay  # noqa: F401 (fixture)
from tests.llm_gateway.support import FakeLedger, build_settings

KEY = "unit-kong-llm-key"
DIM = 1024
MODEL = "text-embedding-3-small"


def vector(text: str, dim: int = DIM) -> list[float]:
    return [float(len(text))] * dim


class Stub:
    """Kong /llm/embeddings: replies `statuses` in order, then 200. Data comes back reversed."""

    def __init__(self, *statuses: int, dim: int = DIM) -> None:
        self.statuses = list(statuses)
        self.dim = dim
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.pop(0) if self.statuses else 200
        if status != 200:
            return httpx.Response(status, text=f"echo {KEY}")
        texts = json.loads(request.content)["input"]
        data = [{"index": i, "embedding": vector(t, self.dim)} for i, t in enumerate(texts)]
        return httpx.Response(200, json={"data": data[::-1], "usage": {"prompt_tokens": 7}})

    @property
    def inputs(self) -> list[list[str]]:
        return [json.loads(r.content)["input"] for r in self.requests]


@pytest.fixture(autouse=True)
def embed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_BACKOFF_MS", "0")
    monkeypatch.setenv("EMBED_QUERY_TIMEOUT_MS", "5000")


@pytest.fixture
def delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Backoff delays, recorded instead of slept."""
    recorded: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return recorded


def client(handler: Any, cache: Any = None, ledger: FakeLedger | None = None) -> EmbedClient:
    settings = build_settings()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    transport = KongTransport(settings, http, ledger or FakeLedger())
    return EmbedClient(settings, transport, cache or InMemoryEmbeddingCache())


async def hang(request: httpx.Request) -> httpx.Response:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


def body_reply(content: bytes) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(200, content=content)


def data_reply(*items: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    # json.dumps writes NaN, which httpx's `json=` refuses.
    return body_reply(json.dumps({"data": items, "usage": {"prompt_tokens": 1}}).encode())


def raising(error: type[Exception]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error(f"boom {KEY}")

    return handler


def broken_gzip(request: httpx.Request) -> httpx.Response:
    async def body() -> AsyncIterator[bytes]:
        yield b"not gzip"

    return httpx.Response(200, headers={"content-encoding": "gzip"}, content=body())


async def test_request_body() -> None:
    stub = Stub()
    embedder = client(stub)

    await embedder.embed(["a"])
    await embedder.embed_documents(["bb"])

    assert [r.url.path for r in stub.requests] == ["/llm/embeddings"] * 2
    assert [json.loads(r.content) for r in stub.requests] == [
        {"model": MODEL, "input": ["a"], "dimensions": DIM},
        {"model": MODEL, "input": ["bb"], "dimensions": DIM},
    ]
    for request in stub.requests:
        assert "gzip" in request.headers["accept-encoding"]


async def test_replay(replay: Any) -> None:  # noqa: F811
    handle = replay("openai_embeddings")
    settings = build_settings()
    ledger = FakeLedger()
    async with build_http_client() as http:
        transport = KongTransport(settings, http, ledger)
        embedder = EmbedClient(settings, transport, InMemoryEmbeddingCache())
        vectors = await embedder.embed_documents(["first passage", "second passage"])

    assert vectors == [[0.5] * DIM, [0.25] * DIM]
    assert len(handle.served) == 1
    assert [row["estimated"] for row in ledger.rows] == [False]


async def test_gzip_reply() -> None:
    packed = gzip.compress(
        json.dumps(
            {"data": [{"index": 0, "embedding": vector("a")}], "usage": {"prompt_tokens": 7}}
        ).encode()
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert "gzip" in request.headers["accept-encoding"]

        async def body() -> AsyncIterator[bytes]:
            yield packed

        headers = {"content-encoding": "gzip", "content-type": "application/json"}
        return httpx.Response(200, headers=headers, content=body())

    ledger = FakeLedger()
    assert await client(handler, ledger=ledger).embed(["a"]) == [vector("a")]
    assert [(row["estimated"], row["tokens_in"]) for row in ledger.rows] == [(False, 7)]


async def test_cache_key_and_hit() -> None:
    cache = InMemoryEmbeddingCache()
    stub = Stub()
    embedder = client(stub, cache)

    assert await embedder.embed_documents(["a"]) == await embedder.embed_documents(["a"])

    assert len(stub.requests) == 1
    key = f"{hashlib.sha256(b'a').hexdigest()}:{MODEL}:{DIM}"
    assert cache_key("a", MODEL, DIM) == key
    assert await cache.get(key) == vector("a")


async def test_query_not_cached() -> None:
    cache = InMemoryEmbeddingCache()
    stub = Stub()
    embedder = client(stub, cache)

    await embedder.embed(["a"])
    await embedder.embed(["a"])

    assert len(stub.requests) == 2
    assert await cache.get(cache_key("a", MODEL, DIM)) is None


def item(embedding: Any, index: Any = 0) -> dict[str, Any]:
    return {"index": index, "embedding": embedding}


GOOD = [0.0] * DIM
BAD_BODY = "embeddings failed"
# (handler, env, calls, match, input)
FAILURES: dict[str, tuple[Callable[[], Any], dict[str, str], int, str, str]] = {
    "429": (lambda: Stub(429, 429, 429), {}, 3, "HTTP 429", "a"),
    "5xx": (lambda: Stub(500, 502, 503), {}, 3, "HTTP 503", "a"),
    "connect": (lambda: raising(httpx.ConnectError), {}, 3, "ConnectError", "a"),
    "read-timeout": (lambda: raising(httpx.ReadTimeout), {}, 3, "ReadTimeout", "a"),
    "400": (lambda: Stub(400), {}, 1, "HTTP 400", "a"),
    "307": (lambda: Stub(307), {}, 1, "HTTP 307", "a"),
    "broken-gzip": (lambda: broken_gzip, {}, 1, "DecodingError", "a"),
    "html": (lambda: body_reply(b"<html>"), {}, 1, BAD_BODY, "a"),
    "list": (lambda: body_reply(b"[]"), {}, 1, BAD_BODY, "a"),
    "no-data": (lambda: body_reply(b"{}"), {}, 1, BAD_BODY, "a"),
    "only-index-1": (lambda: data_reply(item(GOOD, 1)), {}, 1, BAD_BODY, "a"),
    "bool-index": (lambda: data_reply(item(GOOD, False)), {}, 1, BAD_BODY, "a"),
    "base64": (lambda: data_reply(item("AAAA")), {}, 1, BAD_BODY, "a"),
    "bools": (lambda: data_reply(item([True] * DIM)), {}, 1, BAD_BODY, "a"),
    "nan": (lambda: data_reply(item([float("nan")] * DIM)), {}, 1, BAD_BODY, "a"),
    # Finite, but above the halfvec range: the SQL cast would fail in the retriever.
    "over-halfvec": (lambda: data_reply(item([65505.0, *GOOD[1:]])), {}, 1, BAD_BODY, "a"),
    "deep-json": (lambda: body_reply(b"[" * 100_000), {}, 1, BAD_BODY, "a"),
    "over-cap": (Stub, {}, 0, "HTTP 413", "x" * 1_100_000),
    "bad-url": (Stub, {"KONG_LLM_BASE_URL": "http://kong:abc/llm"}, 0, "InvalidURL", "a"),
    "hang": (lambda: hang, {"EMBED_QUERY_TIMEOUT_MS": "20"}, 1, "deadline", "a"),
}


@pytest.mark.parametrize("case", list(FAILURES))
async def test_failures_are_unavailable(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    factory, env, expected_calls, match, text = FAILURES[case]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    handler = factory()
    calls: list[httpx.Request] = []

    def counted(request: httpx.Request) -> Any:
        calls.append(request)
        return handler(request)

    async def counted_hang(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return await hang(request)

    embedder = client(counted_hang if handler is hang else counted)
    with pytest.raises(EmbedUnavailable, match=match) as exc:
        async with asyncio.timeout(5):
            await embedder.embed([text])

    assert len(calls) == expected_calls
    assert KEY not in str(exc.value)
    assert exc.value.__cause__ is None


async def test_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch, delays: list[float]) -> None:
    monkeypatch.setenv("EMBED_BACKOFF_MS", "100")
    stub = Stub(429, 429)
    ledger = FakeLedger()

    assert await client(stub, ledger=ledger).embed(["a"]) == [vector("a")]

    assert len(stub.requests) == 3
    assert 0.05 <= delays[0] <= 0.15 and 0.1 <= delays[1] <= 0.3
    assert len(ledger.rows) == 1


async def test_deadline_covers_attempts_and_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_BACKOFF_MS", "60000")
    monkeypatch.setenv("EMBED_QUERY_TIMEOUT_MS", "20")
    stub = Stub(429)

    with pytest.raises(EmbedUnavailable, match="deadline"):
        async with asyncio.timeout(5):
            await client(stub).embed(["a"])

    assert len(stub.requests) == 1


async def test_query_deadline_spans_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each request takes 0.6 s of a fake clock: two of them exceed the 1 s of one query call."""
    monkeypatch.setenv("EMBED_BATCH_SIZE", "1")
    monkeypatch.setenv("EMBED_QUERY_TIMEOUT_MS", "1000")
    loop = asyncio.get_running_loop()
    clock, offset, stub = loop.time, [0.0], Stub()
    monkeypatch.setattr(loop, "time", lambda: clock() + offset[0])

    async def slow(request: httpx.Request) -> httpx.Response:
        offset[0] += 0.6
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return stub(request)

    with pytest.raises(EmbedUnavailable, match="deadline"):
        await client(slow).embed(["a", "b"])
    assert await client(slow).embed_documents(["a", "b"]) == [vector("a"), vector("b")]


async def test_document_batch_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_DOCUMENT_TIMEOUT_S", "0.02")

    with pytest.raises(EmbedUnavailable, match="deadline"):
        async with asyncio.timeout(5):
            await client(hang).embed_documents(["a"])


async def test_dim_mismatch_raises() -> None:
    cache = InMemoryEmbeddingCache()
    embedder = client(Stub(dim=1023), cache)

    with pytest.raises(EmbedDimMismatch):
        await embedder.embed(["a"])
    with pytest.raises(EmbedDimMismatch):
        await embedder.embed_documents(["a"])

    assert await cache.get(cache_key("a", MODEL, DIM)) is None


async def test_cache_hit_skips_call() -> None:
    cache = InMemoryEmbeddingCache()
    await cache.put(cache_key("bb", MODEL, DIM), vector("bb"))
    stub = Stub()

    result = await client(stub, cache).embed_documents(["a", "bb", "ccc"])

    assert stub.inputs == [["a", "ccc"]]
    assert result == [vector("a"), vector("bb"), vector("ccc")]


async def test_cached_per_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second batch fails for good: the vectors of the first are paid for and stay."""
    monkeypatch.setenv("EMBED_BATCH_SIZE", "2")
    cache = InMemoryEmbeddingCache()

    with pytest.raises(EmbedUnavailable):
        await client(Stub(200, 400), cache).embed_documents(["a", "bb", "ccc"])

    assert await cache.get(cache_key("a", MODEL, DIM)) == vector("a")
    assert await cache.get(cache_key("bb", MODEL, DIM)) == vector("bb")
    assert await cache.get(cache_key("ccc", MODEL, DIM)) is None


async def test_cache_failure_keeps_the_embedding() -> None:
    class Broken:
        async def get(self, key: str) -> list[float] | None:
            raise ValueError("corrupt json")

        async def put(self, key: str, value: list[float]) -> None:
            raise OSError("bucket gone")

    assert await client(Stub(), Broken()).embed_documents(["a"]) == [vector("a")]


@pytest.mark.parametrize(
    "entry",
    [[0.0] * 3, "not a list", ["x"] * DIM, [float("nan")] * DIM, [True] * DIM, [10**400] * DIM],
    ids=["short", "string", "strings", "nan", "bools", "huge-int"],
)
async def test_corrupt_cache_entry_is_reembedded(entry: Any) -> None:
    cache = InMemoryEmbeddingCache()
    await cache.put(cache_key("a", MODEL, DIM), entry)
    stub = Stub()

    assert await client(stub, cache).embed_documents(["a"]) == [vector("a")]
    assert len(stub.requests) == 1
    assert await cache.get(cache_key("a", MODEL, DIM)) == vector("a")


async def test_empty_input_makes_no_call() -> None:
    stub = Stub()
    embedder = client(stub)

    assert await embedder.embed([]) == []
    assert await embedder.embed_documents([]) == []
    assert stub.requests == []


async def test_batches_keep_input_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_BATCH_SIZE", "2")
    stub = Stub()

    result = await client(stub).embed_documents(["a", "bb", "ccc"])

    assert stub.inputs == [["a", "bb"], ["ccc"]]
    assert result == [vector("a"), vector("bb"), vector("ccc")]


async def test_key_not_leaked(capsys: pytest.CaptureFixture[str]) -> None:
    class Broken(InMemoryEmbeddingCache):
        async def put(self, key: str, value: list[float]) -> None:
            raise OSError("bucket gone")

    await client(Stub(), Broken()).embed_documents(["a"])
    embedder = client(Stub(401))
    with pytest.raises(EmbedUnavailable) as exc:
        await embedder.embed(["a"])

    output = capsys.readouterr()
    for text in (str(exc.value), repr(exc.value), repr(embedder), repr(build_settings()), *output):
        assert KEY not in text
