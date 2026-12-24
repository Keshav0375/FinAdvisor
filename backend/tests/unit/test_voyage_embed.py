"""VoyageClient against a stubbed Voyage (httpx MockTransport): no key, no network, no sleeps."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from src.config import Settings
from src.retrieval.embeddings import (
    EmbedDimMismatch,
    InMemoryEmbeddingCache,
    VoyageClient,
    cache_key,
)
from src.retrieval.interfaces import EmbedUnavailable

KEY = "unit-voyage-key"
DIM = 1024


def vector(text: str, dim: int = DIM) -> list[float]:
    return [float(len(text))] * dim


class Stub:
    """Voyage /embeddings: replies `statuses` in order, then 200. Data comes back reversed."""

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
        return httpx.Response(200, json={"data": data[::-1], "usage": {"total_tokens": 7}})

    @property
    def inputs(self) -> list[list[str]]:
        return [json.loads(r.content)["input"] for r in self.requests]


@pytest.fixture(autouse=True)
def delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Backoff delays, recorded instead of slept."""
    monkeypatch.setenv("VOYAGE_API_KEY", KEY)
    recorded: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return recorded


def settings() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def client(handler: Any, cache: Any = None, **kwargs: Any) -> VoyageClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VoyageClient(settings(), http, cache or InMemoryEmbeddingCache(), **kwargs)


async def test_cache_hit_skips_call() -> None:
    cache = InMemoryEmbeddingCache()
    await cache.put(cache_key("bb", "voyage-4"), vector("bb"))
    stub = Stub()

    result = await client(stub, cache).embed(["a", "bb", "ccc"], "document")

    assert stub.inputs == [["a", "ccc"]]
    assert result == [vector("a"), vector("bb"), vector("ccc")]


async def test_dim_mismatch_raises() -> None:
    cache = InMemoryEmbeddingCache()
    with pytest.raises(EmbedDimMismatch):
        await client(Stub(dim=1023), cache).embed(["a"], "document")
    assert await cache.get(cache_key("a", "voyage-4")) is None


async def test_retry_then_unavailable(delays: list[float]) -> None:
    stub = Stub(429, 429)
    assert await client(stub).embed(["a"], "document") == [vector("a")]
    assert len(stub.requests) == 3
    # Jittered exponential backoff from VOYAGE_BACKOFF_MS=100.
    assert 0.05 <= delays[0] <= 0.15 and 0.1 <= delays[1] <= 0.3

    stub = Stub(500, 502, 503, 500)
    with pytest.raises(EmbedUnavailable, match="HTTP 503"):
        await client(stub).embed(["a"], "document")
    assert len(stub.requests) == 3


async def test_query_not_cached() -> None:
    cache = InMemoryEmbeddingCache()
    stub = Stub()
    voyage = client(stub, cache)

    await voyage.embed(["a"], "query")
    await voyage.embed(["a"], "query")

    assert len(stub.requests) == 2
    assert await cache.get(cache_key("a", "voyage-4")) is None


async def test_request_shape_batches_and_spend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_BATCH_SIZE", "2")
    spent: list[tuple[str, str, int]] = []
    stub = Stub()

    result = await client(stub, on_spend=lambda *record: spent.append(record)).embed(
        ["a", "bb", "ccc"], "document"
    )

    assert result == [vector("a"), vector("bb"), vector("ccc")]
    assert stub.inputs == [["a", "bb"], ["ccc"]]
    request = stub.requests[0]
    assert str(request.url) == "https://api.voyageai.com/v1/embeddings"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert (body["model"], body["input_type"], body["output_dimension"]) == (
        "voyage-4",
        "document",
        DIM,
    )
    assert spent == [("voyage", "voyage-4", 7)] * 2


async def test_empty_input_makes_no_call() -> None:
    stub = Stub()
    assert await client(stub).embed([], "query") == []
    assert stub.requests == []


@pytest.mark.parametrize("status", [400, 401, 302])
async def test_other_status_not_retried(status: int) -> None:
    stub = Stub(status)
    with pytest.raises(EmbedUnavailable, match=f"HTTP {status}"):
        await client(stub).embed(["a"], "document")
    assert len(stub.requests) == 1


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
async def test_transport_error_retried_then_unavailable(error: type[Exception]) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise error(f"boom {KEY}")

    with pytest.raises(EmbedUnavailable, match=error.__name__) as exc:
        await client(handler).embed(["a"], "document")
    assert len(calls) == 3
    assert KEY not in str(exc.value) and exc.value.__cause__ is None


async def test_query_deadline_covers_the_whole_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider that never answers: the query knob ends the call, the document knob does not."""
    monkeypatch.setenv("EMBED_QUERY_TIMEOUT_MS", "20")
    monkeypatch.setenv("EMBED_DOCUMENT_TIMEOUT_S", "30")

    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    voyage = client(hang)
    with pytest.raises(EmbedUnavailable, match="deadline"):
        async with asyncio.timeout(5):
            await voyage.embed(["a"], "query")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await voyage.embed(["a"], "document")
    monkeypatch.setenv("EMBED_DOCUMENT_TIMEOUT_S", "0.02")
    with pytest.raises(EmbedUnavailable, match="deadline"):
        async with asyncio.timeout(5):
            await client(hang).embed(["a"], "document")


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
        await client(slow).embed(["a", "b"], "query")
    assert await client(slow).embed(["a", "b"], "document") == [vector("a"), vector("b")]


@pytest.mark.parametrize(
    "body",
    [
        b"<html>",
        b"{}",
        json.dumps({"data": [], "usage": {"total_tokens": 1}}).encode(),
        json.dumps(
            {
                "data": [{"index": 1, "embedding": [0.0] * DIM}],
                "usage": {"total_tokens": 1},
            }
        ).encode(),
    ],
)
async def test_bad_response_is_unavailable(body: bytes) -> None:
    voyage = client(lambda request: httpx.Response(200, content=body))
    with pytest.raises(EmbedUnavailable):
        await voyage.embed(["a"], "document")


@pytest.mark.parametrize(
    "entry",
    [[0.0] * 3, "not a list", ["x"] * DIM, [float("nan")] * DIM, [True] * DIM, [10**400] * DIM],
    ids=["short", "string", "strings", "nan", "bools", "huge-int"],
)
async def test_corrupt_cache_entry_is_reembedded(entry: Any) -> None:
    cache = InMemoryEmbeddingCache()
    await cache.put(cache_key("a", "voyage-4"), entry)
    stub = Stub()

    assert await client(stub, cache).embed(["a"], "document") == [vector("a")]
    assert len(stub.requests) == 1
    assert await cache.get(cache_key("a", "voyage-4")) == vector("a")


@pytest.mark.parametrize("status", [200, 503])
async def test_undecodable_body_retried_then_unavailable(status: int) -> None:
    calls: list[httpx.Request] = []

    async def body() -> AsyncIterator[bytes]:
        yield b"not gzip"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, headers={"content-encoding": "gzip"}, content=body())

    with pytest.raises(EmbedUnavailable, match="DecodingError"):
        await client(handler).embed(["a"], "document")
    assert len(calls) == 3


async def test_spend_recorded_when_vectors_are_rejected() -> None:
    spent: list[tuple[str, str, int]] = []
    voyage = client(Stub(dim=1023), on_spend=lambda *record: spent.append(record))

    with pytest.raises(EmbedDimMismatch):
        await voyage.embed(["a"], "document")

    assert spent == [("voyage", "voyage-4", 7)]


async def test_cached_per_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The second batch fails for good: the vectors of the first are paid for and stay."""
    monkeypatch.setenv("EMBED_BATCH_SIZE", "2")
    cache = InMemoryEmbeddingCache()

    with pytest.raises(EmbedUnavailable):
        await client(Stub(200, 400), cache).embed(["a", "bb", "ccc"], "document")

    assert await cache.get(cache_key("a", "voyage-4")) == vector("a")
    assert await cache.get(cache_key("bb", "voyage-4")) == vector("bb")
    assert await cache.get(cache_key("ccc", "voyage-4")) is None


async def test_cache_failure_keeps_the_embedding() -> None:
    class Broken:
        async def get(self, key: str) -> list[float] | None:
            raise ValueError("corrupt json")

        async def put(self, key: str, value: list[float]) -> None:
            raise OSError("bucket gone")

    assert await client(Stub(), Broken()).embed(["a"], "document") == [vector("a")]


async def test_missing_key_is_unavailable_without_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VOYAGE_API_KEY")
    stub = Stub()
    with pytest.raises(EmbedUnavailable, match="VOYAGE_API_KEY"):
        await client(stub).embed(["a"], "query")
    assert stub.requests == []


async def test_key_not_leaked(capsys: pytest.CaptureFixture[str]) -> None:
    class Broken(InMemoryEmbeddingCache):
        async def put(self, key: str, value: list[float]) -> None:
            raise OSError("bucket gone")

    await client(Stub(), Broken()).embed(["a"], "document")
    voyage = client(Stub(401))
    with pytest.raises(EmbedUnavailable) as exc:
        await voyage.embed(["a"], "query")

    output = capsys.readouterr()
    for text in (str(exc.value), repr(exc.value), repr(voyage), repr(settings()), *output):
        assert KEY not in text
