from __future__ import annotations

import json

import httpx
import pytest

from scripts.spikes import s_v1_voyage as spike

KEY = "unit-voyage-key"


def _embeddings(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    vector = [0.0] * body.get("output_dimension", 1024)
    data = [{"embedding": vector} for _ in body["input"]]
    return httpx.Response(200, json={"data": data, "usage": {"total_tokens": 10}})


def test_s_v1_script_measures_all_items() -> None:
    report = spike.measure(KEY, httpx.MockTransport(_embeddings))

    assert report["dims"]["voyage-4"] == {
        "query default": 1024,
        "query 1024": 1024,
        "document default": 1024,
        "document 1024": 1024,
    }
    assert set(report["dims"]) == set(spike.FAMILY)
    assert report["query_samples"] == 50
    assert report["query_p50_ms"] <= report["query_p95_ms"]
    assert report["document_batch_ms"] >= 0
    assert report["query_tokens_mean"] == 10


def test_s_v1_script_retries_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spike.time, "sleep", lambda _: None)
    calls: list[int] = []

    def limited_once(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429) if len(calls) == 1 else _embeddings(request)

    assert spike.measure(KEY, httpx.MockTransport(limited_once))["retries"] == 1


@pytest.mark.parametrize(
    ("key", "status", "message"),
    [("", 200, "VOYAGE_API_KEY is not set"), (KEY, 401, "HTTP 401")],
)
def test_s_v1_script_exits_clearly_without_printing_the_key(
    key: str, status: int, message: str
) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(status, text=f"bad key {KEY}"))

    with pytest.raises(SystemExit) as raised:
        spike.measure(key, transport)

    assert message in str(raised.value)
    assert KEY not in str(raised.value)


def test_s_v1_script_hides_the_key_on_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spike.time, "sleep", lambda _: None)

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom {KEY}", request=request)

    with pytest.raises(SystemExit) as raised:
        spike.measure(KEY, httpx.MockTransport(unreachable))

    assert "ConnectError" in str(raised.value)
    assert KEY not in str(raised.value)
