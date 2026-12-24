from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.spikes import IN_CHECKOUT

if not IN_CHECKOUT:
    pytest.skip("needs the repo checkout", allow_module_level=True)

from scripts.spikes import s_v1_voyage as spike  # noqa: E402

KEY = "unit-voyage-key"


def _embeddings(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    vector = [0.0] * body.get("output_dimension", 512)
    data = [{"embedding": vector} for _ in body["input"]]
    return httpx.Response(200, json={"data": data, "usage": {"total_tokens": 10}})


def test_s_v1_script_measures_all_items(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []
    now = [0.0]
    monkeypatch.setattr(spike.time, "perf_counter", lambda: now[0])

    def timed(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        now[0] += len(sent) / 1000  # request n takes n ms
        return _embeddings(request)

    report = spike.measure(KEY, httpx.MockTransport(timed))

    assert report["dims"]["voyage-4"] == {
        "query default": 512,
        "query 1024": 1024,
        "document default": 512,
        "document 1024": 1024,
    }
    assert set(report["dims"]) == set(spike.FAMILY)
    probes, queries, batch = sent[:12], sent[12:-1], sent[-1]
    assert {body["model"] for body in probes} == set(spike.FAMILY)
    assert len(queries) == report["query_samples"] == 50
    for body in queries:
        assert body["input_type"] == "query" and body["model"] == "voyage-4"
        assert body["output_dimension"] == 1024 and len(body["input"]) == 1
    assert (batch["input_type"], batch["output_dimension"], len(batch["input"])) == (
        "document",
        1024,
        64,
    )
    # The timed queries are requests 13..62, so they took 13..62 ms.
    assert report["query_p50_ms"] == pytest.approx(37.5)
    assert report["query_p95_ms"] == pytest.approx(59.55, abs=0.1)
    assert report["document_batch_ms"] == pytest.approx(63)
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
