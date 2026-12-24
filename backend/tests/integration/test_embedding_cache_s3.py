"""S3 embedding cache against moto (in process: no service, no AWS account)."""

from __future__ import annotations

import json
from collections.abc import Iterator

import boto3
import httpx
import pytest
from moto import mock_aws

from src.config import Settings
from src.retrieval.embeddings import S3EmbeddingCache, VoyageClient, cache_key

pytestmark = pytest.mark.integration

BUCKET = "unit-persist-bucket"
TEXT = "The fund invests at least 80 percent of its net assets in equity securities."


@pytest.fixture(autouse=True)
def bucket(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key, value in (
        ("AWS_ACCESS_KEY_ID", "testing"),
        ("AWS_SECRET_ACCESS_KEY", "testing"),
        ("AWS_DEFAULT_REGION", "us-east-1"),
        ("PERSIST_BUCKET", BUCKET),
        ("VOYAGE_API_KEY", "unit-voyage-key"),
    ):
        monkeypatch.setenv(key, value)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield


async def embed_in_a_new_process(calls: list[httpx.Request]) -> list[list[float]]:
    """A fresh client, cache and HTTP client, as a second process would build them."""

    def voyage(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        data = [{"index": 0, "embedding": [0.5] * 1024}]
        return httpx.Response(200, json={"data": data, "usage": {"total_tokens": 16}})

    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    async with httpx.AsyncClient(transport=httpx.MockTransport(voyage)) as http:
        client = VoyageClient(settings, http, S3EmbeddingCache(settings))
        return await client.embed([TEXT], "document")


async def test_second_run_zero_calls() -> None:
    first_calls: list[httpx.Request] = []
    second_calls: list[httpx.Request] = []

    first = await embed_in_a_new_process(first_calls)
    second = await embed_in_a_new_process(second_calls)

    assert len(first_calls) == 1
    assert second_calls == []
    assert second == first
    stored = boto3.client("s3").get_object(
        Bucket=BUCKET, Key=f"embeddings/{cache_key(TEXT, 'voyage-4')}"
    )
    assert json.loads(stored["Body"].read()) == first[0]


async def test_corrupt_object_is_reembedded() -> None:
    boto3.client("s3").put_object(
        Bucket=BUCKET, Key=f"embeddings/{cache_key(TEXT, 'voyage-4')}", Body=b"{not json"
    )
    calls: list[httpx.Request] = []

    assert await embed_in_a_new_process(calls) == [[0.5] * 1024]
    assert len(calls) == 1


def test_cache_needs_a_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERSIST_BUCKET")
    with pytest.raises(ValueError, match="PERSIST_BUCKET"):
        S3EmbeddingCache(Settings(_env_file=None))  # type: ignore[call-arg]
