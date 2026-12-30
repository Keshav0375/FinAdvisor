"""Embeddings through Kong (arch 12.6, ADR-056); Voyage rerank until E2-T9.

Document vectors are cached by sha256, model and dim.

The text of an error holds a status or a class name only: never the key or a response body.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import sys
from collections.abc import Callable
from typing import Any, Protocol

import boto3
import httpx
import structlog
from botocore.config import Config

from src.config import Settings
from src.llm_gateway.types import KongPost
from src.retrieval.interfaces import EmbedUnavailable

PROVIDER = "voyage"
CACHE_PREFIX = "embeddings/"
# The largest halfvec value; the SQL cast refuses a larger one.
_HALFVEC_MAX = 65504

# (provider, model, tokens) of one live call; the ledger of E2-T3 hangs off it.
SpendCallback = Callable[[str, str, int], None]

log = structlog.get_logger()


class EmbedDimMismatch(Exception):  # noqa: N818 (the name is the ticket's)
    """An embedding vector's length is not EMBED_DIM."""


class RerankUnavailable(Exception):  # noqa: N818 (the name is the ticket's)
    """The rerank provider failed for good; retrieval keeps the RRF order."""


class VoyageError(Exception):
    """A Voyage request failed for good."""


async def voyage_post(
    http: httpx.AsyncClient,
    settings: Settings,
    path: str,
    body: dict[str, Any],
    timeout_s: float,
) -> Any:
    """POST `body` to the Voyage endpoint `path` once and return the decoded JSON.

    `timeout_s` bounds the whole call. Raises VoyageError.
    """
    if settings.voyage_api_key is None:
        raise VoyageError("VOYAGE_API_KEY is not set")
    url = f"{settings.voyage_base_url.rstrip('/')}/{path}"
    headers = {"Authorization": f"Bearer {settings.voyage_api_key.get_secret_value().strip()}"}
    try:
        async with asyncio.timeout(timeout_s):
            response = await http.post(url, json=body, headers=headers, timeout=timeout_s)
        if response.status_code == 200:
            return response.json()
        failure = f"HTTP {response.status_code}"
    except TimeoutError:
        failure = "deadline exceeded"
    except httpx.RequestError as exc:  # transport and body decoding
        failure = type(exc).__name__
    except ValueError:
        failure = "response is not JSON"
    raise VoyageError(f"Voyage {path} failed: {failure}")


def cache_key(text: str, model: str, dim: int) -> str:
    return f"{hashlib.sha256(text.encode()).hexdigest()}:{model}:{dim}"


def _finite(x: object) -> bool:
    # Not math.isfinite, which overflows on a huge int; NaN and inf fail this comparison.
    return type(x) in (int, float) and abs(x) <= sys.float_info.max  # type: ignore[arg-type]


def _halfvec(vector: object) -> bool:
    """A list of numbers a halfvec can hold, of any length."""
    return isinstance(vector, list) and all(_finite(x) and abs(x) <= _HALFVEC_MAX for x in vector)


class EmbeddingCache(Protocol):
    async def get(self, key: str) -> list[float] | None: ...

    async def put(self, key: str, vector: list[float]) -> None: ...


class InMemoryEmbeddingCache:
    """For tests and local runs; it grows without a bound."""

    def __init__(self) -> None:
        self._vectors: dict[str, list[float]] = {}

    async def get(self, key: str) -> list[float] | None:
        return self._vectors.get(key)

    async def put(self, key: str, vector: list[float]) -> None:
        self._vectors[key] = vector


class S3EmbeddingCache:
    """One JSON object per vector under `embeddings/` in PERSIST_BUCKET.

    boto3 blocks, so every call runs in a worker thread.
    """

    def __init__(self, settings: Settings) -> None:
        if not settings.persist_bucket:
            raise ValueError("PERSIST_BUCKET is not set")
        self._bucket = settings.persist_bucket
        self._s3 = boto3.session.Session().client(
            "s3",
            config=Config(
                connect_timeout=settings.s3_timeout_s,
                read_timeout=settings.s3_timeout_s,
                retries={"total_max_attempts": settings.s3_max_attempts, "mode": "standard"},
            ),
        )

    async def get(self, key: str) -> list[float] | None:
        return await asyncio.to_thread(self._get, key)

    async def put(self, key: str, vector: list[float]) -> None:
        await asyncio.to_thread(
            self._s3.put_object,
            Bucket=self._bucket,
            Key=CACHE_PREFIX + key,
            Body=json.dumps(vector).encode(),
        )

    def _get(self, key: str) -> list[float] | None:
        try:
            response = self._s3.get_object(Bucket=self._bucket, Key=CACHE_PREFIX + key)
        except self._s3.exceptions.NoSuchKey:
            return None
        vector: list[float] = json.loads(response["Body"].read())
        return vector


class VoyageClient:
    """Voyage rerank only; E2-T9 removes it."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        cache: EmbeddingCache,
        on_spend: SpendCallback | None = None,
    ) -> None:
        self._settings = settings
        self._http = http
        self._cache = cache
        self._on_spend = on_spend

    async def rerank(self, query: str, docs: list[str]) -> list[tuple[int, float]]:
        """(index into `docs`, relevance score), one per document, in the order of the reply.

        One try only, bounded by RERANK_TIMEOUT_MS. Raises RerankUnavailable.
        """
        if not docs:
            return []
        model = self._settings.rerank_model
        try:
            body = await voyage_post(
                self._http,
                self._settings,
                "rerank",
                {"query": query, "documents": docs, "model": model},
                self._settings.rerank_timeout_ms / 1000,
            )
        except VoyageError as exc:
            raise RerankUnavailable(str(exc)) from None
        invalid = RerankUnavailable("Voyage rerank failed: unexpected response")
        try:
            tokens = int(body["usage"]["total_tokens"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise invalid from None
        # Recorded first: the call is paid for even when its scores are rejected below.
        if self._on_spend:
            self._on_spend(PROVIDER, model, tokens)
        try:
            pairs = [(item["index"], item["relevance_score"]) for item in body["data"]]
        except (KeyError, TypeError):
            raise invalid from None
        if not (
            all(type(index) is int and _finite(score) for index, score in pairs)
            and sorted(index for index, _ in pairs) == list(range(len(docs)))
        ):
            raise invalid
        return [(index, float(score)) for index, score in pairs]


class EmbedClient:
    """The Embedder of `src.retrieval.interfaces`, through Kong.

    Only document vectors are cached. The transport writes the ledger row.
    """

    def __init__(self, settings: Settings, transport: KongPost, cache: EmbeddingCache) -> None:
        self._settings = settings
        self._transport = transport
        self._cache = cache

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """The query path: one vector per text, in input order, not cached.

        EMBED_QUERY_TIMEOUT_MS bounds the whole call. Raises EmbedUnavailable and
        EmbedDimMismatch.
        """
        timeout_s = self._settings.embed_query_timeout_ms / 1000
        # shortcut: a reply that lands during post_json's ledger wait (<= 0.1 s) is lost to the
        # deadline; revisit if retrieval_degraded shows it.
        try:
            async with asyncio.timeout(timeout_s):
                return [
                    vector
                    for batch in self._batches(texts)
                    for vector in await self._request(batch, timeout_s)
                ]
        except TimeoutError:
            raise EmbedUnavailable("embeddings failed: deadline exceeded") from None

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """The ingest path: one vector per text, in input order, cached.

        EMBED_DOCUMENT_TIMEOUT_S bounds each batch. Raises EmbedUnavailable and
        EmbedDimMismatch.
        """
        model, dim = self._settings.embed_model, self._settings.embed_dim
        keys = [cache_key(text, model, dim) for text in texts]
        found = list(await asyncio.gather(*(self._read(key) for key in keys)))
        misses = [index for index, vector in enumerate(found) if vector is None]
        timeout_s = self._settings.embed_document_timeout_s
        for batch in self._batches(misses):
            try:
                async with asyncio.timeout(timeout_s):
                    fresh = await self._request([texts[i] for i in batch], timeout_s)
            except TimeoutError:
                raise EmbedUnavailable("embeddings failed: deadline exceeded") from None
            for index, vector in zip(batch, fresh, strict=True):
                found[index] = vector
            # Written per batch, so a later failure does not lose vectors already paid for.
            await asyncio.gather(
                *(self._write(keys[i], v) for i, v in zip(batch, fresh, strict=True))
            )
        return [vector for vector in found if vector is not None]

    async def _request(self, texts: list[str], timeout_s: float) -> list[list[float]]:
        # An error text holds a status or a class name only: httpx's holds the URL.
        body = {
            "model": self._settings.embed_model,
            "input": texts,
            "dimensions": self._settings.embed_dim,
        }
        failure = ""
        for attempt in range(self._settings.embed_max_attempts):
            if attempt:
                delay = self._settings.embed_backoff_ms / 1000 * 2 ** (attempt - 1)
                await asyncio.sleep(delay * random.uniform(0.5, 1.5))
            try:
                reply = await self._transport.post_json("embeddings", body, timeout_s)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                failure = f"HTTP {status}"
                if status != 429 and status < 500:
                    break
            except httpx.TransportError as exc:
                failure = type(exc).__name__
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError) as exc:
                failure = type(exc).__name__
                break
            else:
                return self._vectors(reply, len(texts))
        raise EmbedUnavailable(f"embeddings failed: {failure}")

    def _vectors(self, reply: dict[str, Any], count: int) -> list[list[float]]:
        invalid = EmbedUnavailable("embeddings failed: unexpected response")
        try:
            data = sorted(reply["data"], key=lambda item: item["index"])
            indexes = [item["index"] for item in data]
            vectors = [item["embedding"] for item in data]
        except (KeyError, TypeError):
            raise invalid from None
        if not (
            all(type(index) is int for index in indexes)
            and indexes == list(range(count))
            and all(_halfvec(vector) for vector in vectors)
        ):
            raise invalid
        dim = self._settings.embed_dim
        if any(len(vector) != dim for vector in vectors):
            raise EmbedDimMismatch(f"an embedding is not {dim} numbers long")
        return vectors

    def _batches[T](self, items: list[T]) -> list[list[T]]:
        size = self._settings.embed_batch_size
        return [items[start : start + size] for start in range(0, len(items), size)]

    def _usable(self, vector: object) -> bool:
        return (
            isinstance(vector, list)
            and len(vector) == self._settings.embed_dim
            and _halfvec(vector)
        )

    async def _read(self, key: str) -> list[float] | None:
        """The cached vector, or None on a miss, a bad entry or a failing cache."""
        try:
            vector = await self._cache.get(key)
        except Exception as exc:  # a broken cache must not stop embedding
            log.warning("embedding_cache_read_failed", key=key, error=type(exc).__name__)
            return None
        if vector is not None and not self._usable(vector):
            log.warning("embedding_cache_entry_invalid", key=key)
            return None
        return vector

    async def _write(self, key: str, vector: list[float]) -> None:
        try:
            await self._cache.put(key, vector)
        except Exception as exc:  # the vector is good: return it even if it cannot be stored
            log.warning("embedding_cache_write_failed", key=key, error=type(exc).__name__)
