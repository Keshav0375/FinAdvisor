"""Spike S-V1: Voyage embed dimension, latency and token use. Not product code.

Run from backend/: VOYAGE_API_KEY=... poetry run python scripts/spikes/s_v1_voyage.py
The result and the free-tier arithmetic live in docs/spikes/S-V1.md.
"""

from __future__ import annotations

import json
import os
import random
import statistics
import time
from datetime import date
from typing import Any

import httpx

URL = "https://api.voyageai.com/v1/embeddings"
MODEL = "voyage-4"
FAMILY = ("voyage-4-large", "voyage-4", "voyage-4-lite")
QUERY_SAMPLES = 50
BATCH_SIZE = 64
TIMEOUT_S = 30.0
MAX_ATTEMPTS = 6

QUERY = "Is a 70 percent equity allocation suitable for a client retiring in five years? Case {}."
# Roughly one 512-token chunk, so the batch latency is that of a worst-case ingest batch.
CHUNK = "The fund invests at least 80 percent of its net assets in equity securities. " * 26


def embed(
    client: httpx.Client, texts: list[str], input_type: str, model: str = MODEL, **extra: Any
) -> tuple[dict[str, Any], float, int]:
    """One embeddings request: response body, ms of the successful attempt, retries used."""
    body = {"input": texts, "model": model, "input_type": input_type, **extra}
    for attempt in range(MAX_ATTEMPTS):
        started = time.perf_counter()
        # Only the class name or status is reported: messages and bodies can echo the key.
        try:
            response = client.post(URL, json=body)
        except httpx.TransportError as exc:
            failure = type(exc).__name__
        else:
            elapsed_ms = (time.perf_counter() - started) * 1000
            if response.status_code == 200:
                return response.json(), elapsed_ms, attempt
            if response.status_code in (401, 403):
                raise SystemExit(
                    f"Voyage rejected the key: HTTPStatusError, HTTP {response.status_code}"
                )
            failure = f"HTTP {response.status_code}"
            if response.status_code != 429 and response.status_code < 500:
                break
        if attempt + 1 < MAX_ATTEMPTS:
            time.sleep(2 ** (attempt + 1) + random.random())
    raise SystemExit(f"Voyage request failed: {failure}")


def measure(api_key: str, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    if not api_key.strip():
        raise SystemExit("VOYAGE_API_KEY is not set; nothing was measured")
    retries = 0
    with httpx.Client(
        headers={"Authorization": f"Bearer {api_key.strip()}"},
        timeout=TIMEOUT_S,
        transport=transport,
    ) as client:

        def call(texts: list[str], input_type: str, **kwargs: Any) -> tuple[dict[str, Any], float]:
            nonlocal retries
            body, elapsed_ms, used = embed(client, texts, input_type, **kwargs)
            retries += used
            return body, elapsed_ms

        dims: dict[str, dict[str, int]] = {}
        for model in FAMILY:
            dims[model] = {}
            for input_type in ("query", "document"):
                for label, extra in (("default", {}), ("1024", {"output_dimension": 1024})):
                    body, _ = call([QUERY.format(0)], input_type, model=model, **extra)
                    dims[model][f"{input_type} {label}"] = len(body["data"][0]["embedding"])

        # The calls above opened the connection, so no latency sample pays the TLS handshake.
        latencies, tokens = [], []
        for i in range(QUERY_SAMPLES):
            body, elapsed_ms = call([QUERY.format(i)], "query", output_dimension=1024)
            latencies.append(elapsed_ms)
            tokens.append(body["usage"]["total_tokens"])
        batch, batch_ms = call([CHUNK] * BATCH_SIZE, "document", output_dimension=1024)

    percentiles = statistics.quantiles(latencies, n=100, method="inclusive")
    return {
        "date": date.today().isoformat(),
        "dims": dims,
        "query_samples": len(latencies),
        "query_p50_ms": round(percentiles[49], 1),
        "query_p95_ms": round(percentiles[94], 1),
        "query_tokens_mean": statistics.mean(tokens),
        "document_batch_size": BATCH_SIZE,
        "document_batch_tokens": batch["usage"]["total_tokens"],
        "document_batch_ms": round(batch_ms, 1),
        "retries": retries,
    }


if __name__ == "__main__":
    print(json.dumps(measure(os.environ.get("VOYAGE_API_KEY", "")), indent=2))
