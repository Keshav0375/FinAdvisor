"""S3 embedding cache against moto (in process: no service, no AWS account)."""

from __future__ import annotations

import json
from collections.abc import Iterator

import boto3
import httpx
import pytest
from moto import mock_aws

from src.config import Settings
from src.llm_gateway.transport import KongTransport
from src.retrieval.embeddings import EmbedClient, S3EmbeddingCache, cache_key
from tests.llm_gateway.support import FakeLedger, build_settings, drain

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
    ):
        monkeypatch.setenv(key, value)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        yield


async def embed_in_a_new_process(calls: list[httpx.Request]) -> list[list[float]]:
    """A fresh client, cache and HTTP client, as a second process would build them."""

    def kong(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        data = [{"index": 0, "embedding": [0.5] * 1024}]
        return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 16}})

    settings = build_settings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(kong)) as http:
        transport = KongTransport(settings, http, FakeLedger())
        client = EmbedClient(settings, transport, S3EmbeddingCache(settings))
        vectors = await client.embed_documents([TEXT])
        await drain(transport)
    return vectors


async def test_second_run_zero_calls() -> None:
    first_calls: list[httpx.Request] = []
    second_calls: list[httpx.Request] = []

    first = await embed_in_a_new_process(first_calls)
    second = await embed_in_a_new_process(second_calls)

    assert len(first_calls) == 1
    assert second_calls == []
    assert second == first
    stored = boto3.client("s3").get_object(
        Bucket=BUCKET, Key=f"embeddings/{cache_key(TEXT, 'text-embedding-3-small', 1024)}"
    )
    assert json.loads(stored["Body"].read()) == first[0]


async def test_corrupt_object_is_reembedded() -> None:
    boto3.client("s3").put_object(
        Bucket=BUCKET,
        Key=f"embeddings/{cache_key(TEXT, 'text-embedding-3-small', 1024)}",
        Body=b"{not json",
    )
    calls: list[httpx.Request] = []

    assert await embed_in_a_new_process(calls) == [[0.5] * 1024]
    assert len(calls) == 1


def test_cache_needs_a_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERSIST_BUCKET")
    with pytest.raises(ValueError, match="PERSIST_BUCKET"):
        S3EmbeddingCache(Settings(_env_file=None))  # type: ignore[call-arg]
