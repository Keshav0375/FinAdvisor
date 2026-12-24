"""Voyage embeddings and rerank over REST; document vectors are cached by sha256 (arch 12.6).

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
from src.retrieval.interfaces import EmbedUnavailable, InputType

PROVIDER = "voyage"
CACHE_PREFIX = "embeddings/"

# (provider, model, tokens) of one live call; the ledger of E2-T3 hangs off it.
SpendCallback = Callable[[str, str, int], None]

log = structlog.get_logger()


class EmbedDimMismatch(Exception):  # noqa: N818 (the name is the ticket's)
    """Voyage returned a vector whose length is not EMBED_DIM."""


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
    max_attempts: int | None = None,
) -> Any:
    """POST `body` to the Voyage endpoint `path` and return the decoded JSON.

    429, 5xx, transport and decoding errors are retried with jittered exponential backoff;
    `timeout_s` bounds the whole call, retries included. `max_attempts` overrides
    VOYAGE_MAX_ATTEMPTS. Raises VoyageError.
    """
    if settings.voyage_api_key is None:
        raise VoyageError("VOYAGE_API_KEY is not set")
    url = f"{settings.voyage_base_url.rstrip('/')}/{path}"
    headers = {"Authorization": f"Bearer {settings.voyage_api_key.get_secret_value().strip()}"}
    failure = ""
    try:
        async with asyncio.timeout(timeout_s):
            for attempt in range(max_attempts or settings.voyage_max_attempts):
                if attempt:
                    delay = settings.voyage_backoff_ms / 1000 * 2 ** (attempt - 1)
                    await asyncio.sleep(delay * random.uniform(0.5, 1.5))
                try:
                    response = await http.post(url, json=body, headers=headers, timeout=timeout_s)
                except httpx.RequestError as exc:  # transport and body decoding
                    failure = type(exc).__name__
                    continue
                if response.status_code == 200:
                    return response.json()
                failure = f"HTTP {response.status_code}"
                if response.status_code != 429 and response.status_code < 500:
                    break
    except TimeoutError:
        failure = "deadline exceeded"
    except ValueError:
        failure = "response is not JSON"
    raise VoyageError(f"Voyage {path} failed: {failure}")


def cache_key(text: str, model: str) -> str:
    return f"{hashlib.sha256(text.encode()).hexdigest()}:{model}"


def _finite(x: object) -> bool:
    # Not math.isfinite, which overflows on a huge int; NaN and inf fail this comparison.
    return type(x) in (int, float) and abs(x) <= sys.float_info.max  # type: ignore[arg-type]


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
    """The Embedder of `src.retrieval.interfaces`. Only document vectors are cached."""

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

    async def embed(self, texts: list[str], input_type: InputType) -> list[list[float]]:
        """One vector per text, in input order.

        Raises EmbedUnavailable when Voyage fails for good and EmbedDimMismatch on a wrong
        vector length. EMBED_QUERY_TIMEOUT_MS bounds a whole query call; a document call is
        bounded per batch by EMBED_DOCUMENT_TIMEOUT_S.
        """
        try:
            if input_type == "document":
                return await self._documents(texts)
            timeout_s = self._settings.embed_query_timeout_ms / 1000
            async with asyncio.timeout(timeout_s):
                return [
                    vector
                    for batch in self._batches(texts)
                    for vector in await self._request(batch, input_type, timeout_s)
                ]
        except TimeoutError:
            raise EmbedUnavailable("Voyage embeddings failed: deadline exceeded") from None
        except VoyageError as exc:
            raise EmbedUnavailable(str(exc)) from None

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
                max_attempts=1,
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

    def _batches[T](self, items: list[T]) -> list[list[T]]:
        size = self._settings.embed_batch_size
        return [items[start : start + size] for start in range(0, len(items), size)]

    async def _documents(self, texts: list[str]) -> list[list[float]]:
        keys = [cache_key(text, self._settings.embed_model) for text in texts]
        found = list(await asyncio.gather(*(self._read(key) for key in keys)))
        misses = [index for index, vector in enumerate(found) if vector is None]
        for batch in self._batches(misses):
            fresh = await self._request(
                [texts[i] for i in batch], "document", self._settings.embed_document_timeout_s
            )
            for index, vector in zip(batch, fresh, strict=True):
                found[index] = vector
            # Written per batch, so a later failure does not lose vectors already paid for.
            await asyncio.gather(
                *(self._write(keys[i], v) for i, v in zip(batch, fresh, strict=True))
            )
        return [vector for vector in found if vector is not None]

    async def _request(
        self, texts: list[str], input_type: InputType, timeout_s: float
    ) -> list[list[float]]:
        model = self._settings.embed_model
        dim = self._settings.embed_dim
        body = await voyage_post(
            self._http,
            self._settings,
            "embeddings",
            {"input": texts, "model": model, "input_type": input_type, "output_dimension": dim},
            timeout_s,
        )
        try:
            # Recorded first: the call is paid for even when its vectors are rejected below.
            tokens = int(body["usage"]["total_tokens"])
            if self._on_spend:
                self._on_spend(PROVIDER, model, tokens)
            data = sorted(body["data"], key=lambda item: item["index"])
            if [item["index"] for item in data] != list(range(len(texts))):
                raise ValueError("indexes do not match the input")
            vectors = [item["embedding"] for item in data]
        except (KeyError, TypeError, ValueError):
            raise VoyageError("Voyage embeddings failed: unexpected response") from None
        if not all(self._usable(vector) for vector in vectors):
            raise EmbedDimMismatch(f"Voyage returned a vector that is not {dim} numbers long")
        return vectors

    def _usable(self, vector: object) -> bool:
        return (
            isinstance(vector, list)
            and len(vector) == self._settings.embed_dim
            and all(_finite(x) for x in vector)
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
