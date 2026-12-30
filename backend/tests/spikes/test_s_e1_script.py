from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.spikes import IN_CHECKOUT

if not IN_CHECKOUT:
    pytest.skip("needs the repo checkout", allow_module_level=True)

from scripts.spikes import s_e1 as spike  # noqa: E402
from scripts.spikes import s_l1  # noqa: E402
from tests.spikes.test_spike_result_files import _check_note  # noqa: E402


@pytest.fixture(autouse=True)
def _no_kong_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KONG_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("KONG_LLM_API_KEY", raising=False)


def _reply(
    content: str,
    reply_id: str = "chatcmpl-x",
    finish: str = "stop",
    refusal: str | None = None,
) -> dict[str, Any]:
    message = {"content": content, "refusal": refusal}
    return {
        "id": reply_id,
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
    }


def _scores(pairs: list[tuple[Any, Any]]) -> str:
    return json.dumps({"scores": [{"id": i, "score": s} for i, s in pairs]})


def _good(ids: list[int], reply_id: str = "chatcmpl-x") -> httpx.Response:
    return httpx.Response(200, json=_reply(_scores([(i, 50) for i in ids]), reply_id))


def test_request_body() -> None:
    assert spike.build_embedding_body("a query") == {
        "model": "text-embedding-3-small",
        "input": "a query",
        "dimensions": 1024,
    }

    passages = s_l1.load_passages()["passages"]
    for count in (15, 30):
        body = spike.build_rerank_body("What is it?", passages[:count])
        assert set(body) == {
            "model",
            "reasoning_effort",
            "max_completion_tokens",
            "store",
            "prompt_cache_options",
            "messages",
            "response_format",
        }
        assert body["model"] == "gpt-6-luna" and body["reasoning_effort"] == "none"
        assert body["max_completion_tokens"] == 1000 and body["store"] is False
        assert body["prompt_cache_options"] == {"mode": "explicit"}
        assert "prompt_cache_breakpoint" not in json.dumps(body)
        system, user = body["messages"]
        assert system == {"role": "system", "content": spike.RERANK_SYSTEM}
        assert user["role"] == "user"
        assert json.loads(user["content"]) == {
            "question": "What is it?",
            "candidates": [{"id": p["id"], "text": p["text"]} for p in passages[:count]],
        }
        form = body["response_format"]
        assert form["type"] == "json_schema"
        assert form["json_schema"]["name"] == "rerank_scores"
        assert form["json_schema"]["strict"] is True
        schema = form["json_schema"]["schema"]
        assert schema["required"] == ["scores"] and schema["additionalProperties"] is False
        assert schema["properties"]["scores"]["type"] == "array"


def test_parse_scores() -> None:
    ids = [0, 1]
    ok = _reply(_scores([(0, 0), (1, 100)]))
    assert spike.parse_scores(ok, ids) == ({0: 0, 1: 100}, 0)
    # An unknown id is ignored and counted, whatever its score.
    extra = _reply(_scores([(0, 10), (1, 20), (99, 500)]))
    assert spike.parse_scores(extra, ids) == ({0: 10, 1: 20}, 1)

    bad = {
        "missing id": _reply(_scores([(0, 10)])),
        "repeated id": _reply(_scores([(0, 10), (0, 10), (1, 20)])),
        "score 101": _reply(_scores([(0, 101), (1, 20)])),
        "score -1": _reply(_scores([(0, -1), (1, 20)])),
        "true as score": _reply(_scores([(0, True), (1, 20)])),
        "string score": _reply(_scores([(0, "10"), (1, 20)])),
        "refusal": _reply(_scores([(0, 10), (1, 20)]), refusal="no"),
        "cut off": _reply(_scores([(0, 10), (1, 20)]), finish="length"),
        "not json": _reply("oops"),
        "no choices": {"error": "x"},
    }
    for name, reply in bad.items():
        assert spike.parse_scores(reply, ids)[0] is None, name


def _passages(count: int) -> list[dict[str, Any]]:
    return [{"id": i, "title": "t", "text": "t"} for i in range(count)]


async def _run(
    handler: Any, count: int, calls: int, budget: s_l1.Budget | None = None, **options: Any
) -> Any:
    body = spike.build_rerank_body("q", _passages(count))
    async with s_l1.make_client(httpx.MockTransport(handler)) as client:
        return await spike.measure_rerank(
            client, budget or s_l1.Budget(1000.0), body, list(range(count)), calls, **options
        )


@pytest.mark.parametrize("count", [15, 30])
@pytest.mark.parametrize(
    ("calls", "bad", "passes"), [(1000, 3, True), (1000, 4, False), (999, 0, False)]
)
async def test_rerank_failure_rate(count: int, calls: int, bad: int, passes: bool) -> None:
    sent: list[str] = []
    ids = list(range(count))

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        n = len(sent)
        if n <= bad:
            if n == 1:
                raise httpx.ReadTimeout("x", request=request)
            if n == 3:
                return httpx.Response(200, json=_reply(_scores([(0, 1)])))  # ids missing
            return httpx.Response(500, json={"error": "x"})
        return _good([*ids, 999])

    stats = await _run(handler, count, calls)

    assert set(sent) == {"/llm/aux"} and len(sent) == calls  # no retry
    assert (stats.calls, stats.failures) == (calls, bad)
    assert spike.rerank_passes(stats.calls, stats.failures) is passes
    assert len(stats.scores) == calls - bad
    assert stats.unknown_ids == calls - bad
    # Latency holds valid replies and the one timeout, not the 500 or the bad scores.
    assert len(stats.latencies_ms) == calls - bad + (1 if bad else 0)


async def test_rerank_hard_timeout() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return _good([0, 1])

    stats = await _run(handler, 2, 1, timeout_s=0.05)

    assert spike.RERANK_TIMEOUT_S == 1.5
    assert (stats.calls, stats.failures, len(stats.latencies_ms)) == (1, 1, 1)
    assert 40 <= stats.latencies_ms[0] < 2000


@pytest.mark.parametrize(
    ("first", "second", "failures"),
    [("slow", "good", 0), ("error", "good", 0), ("good", "error", 0), ("error", "error", 1)],
)
async def test_rerank_hedge(first: str, second: str, failures: int) -> None:
    sent: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        kind = [first, second][len(sent)]
        sent.append(kind)
        if kind == "slow":
            await asyncio.sleep(5)
        if kind == "good" and first == "good":
            await asyncio.sleep(0.05)  # still in flight when the hedge starts
        return httpx.Response(500) if kind == "error" else _good([0, 1])

    budget = s_l1.Budget(1000.0)
    stats = await _run(handler, 2, 1, budget, timeout_s=0.5, hedge_s=0.01)

    assert sent == [first, second]
    assert (stats.calls, stats.failures) == (1, failures)
    if first == "slow":
        # The abandoned attempt is charged at its upper bound, the good one from usage.
        estimate = s_l1.estimate_tokens(spike.build_rerank_body("q", _passages(2)))
        upper = (estimate * 0.125 + 1000 * 0.50) / 1e6
        used = (100 * 0.125 + 10 * 0.50) / 1e6
        assert budget.spent == pytest.approx(upper + used)


async def test_rerank_over_budget_sends_nothing() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _good([0])

    with pytest.raises(SystemExit):
        await _run(handler, 1, 1, s_l1.Budget(0.000001))
    assert sent == []


def test_stability_and_pace() -> None:
    first = {0: 90, 1: 80, 2: 70, 3: 60, 4: 50, 5: 40, 6: 30}
    second = first | {0: 95}
    third = first | {5: 20, 6: 45}  # 6 replaces 5 in the top 6
    ranges, share = spike.stability([first, second, third])
    assert ranges == {0: 5, 1: 0, 2: 0, 3: 0, 4: 0, 5: 20, 6: 15}
    assert share == pytest.approx(2 / 3)

    # (1000 + 1000) tokens x 60 / (0.8 x 1,000,000) = 0.15 s
    assert spike.pace_s(1000, 1_000_000, False) == pytest.approx(0.15)
    assert spike.pace_s(1000, 1_000_000, True) == pytest.approx(0.30)
    assert spike.pace_s(1000, 500_000, False) == pytest.approx(0.30)
    assert spike.pace_s(1000, None, False) == pytest.approx(0.15)
    assert spike.pace_s(1000, 4_000_000, False) == pytest.approx(0.15)


def _row(text: str, name: str) -> tuple[str, str]:
    found = re.search(
        rf"^## Row: {name}\n\nThreshold: .+\n\nResult: (.+)\n\nVerdict: (.+)$",
        text,
        flags=re.MULTILINE,
    )
    assert found, name
    return found[1], found[2]


def test_live_note(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    now = [0.0]
    monkeypatch.setattr(time, "perf_counter", lambda: now[0])
    monkeypatch.setattr(spike, "pace_s", lambda *a, **k: 0.0)
    # Seconds per request: the warm-up first (never counted), then the measured calls.
    took = {"embed": [5.0, 0.1, 0.3], "warm": [5.0], 15: [0.1, 0.2, 0.3], 30: [0.4, 0.5, 0.6]}
    warmed: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/embeddings"):
            now[0] += took["embed"].pop(0)
            data = {"data": [{"embedding": [0.0] * 1024}], "usage": {"prompt_tokens": 8}}
            return httpx.Response(200, json=data)
        ids = [c["id"] for c in json.loads(body["messages"][-1]["content"])["candidates"]]
        now[0] += took[len(ids) if warmed else "warm"].pop(0)
        warmed.append(True)
        return _good(ids)

    out = tmp_path / "S-E1.md"
    args = ["--live", "--n", "2", "--rerank-n", "3", "--out", str(out)]

    assert spike.main(args, httpx.MockTransport(handler)) == 0
    text = out.read_text(encoding="utf-8")
    _check_note(text, "S-E1")
    # p50 and p95 by hand (inclusive quantiles): [100, 300] and [100, 200, 300] give 200, 290;
    # [400, 500, 600] gives 500, 590.
    assert _row(text, "embedding query") == ("p50 200 ms, p95 290 ms, n=2, failures=0", "PASS")
    assert _row(text, "rerank 15 latency") == ("p50 200 ms, p95 290 ms, n=3, failures=0", "PASS")
    assert _row(text, "rerank 30 latency") == ("p50 500 ms, p95 590 ms, n=3, failures=0", "PASS")
    # Under 1,000 calls there is no PASS.
    assert _row(text, "rerank 15 failures")[1] == "FAIL"
    assert _row(text, "rerank 30 failures")[1] == "FAIL"
    assert spike.latency_text([100.0, 200.0, 300.0]) == "p50 200 ms, p95 290 ms"
    assert spike.latency_text([]) == "TBD (no samples)"


def test_main_aborts(tmp_path: Path) -> None:
    sent: list[str] = []
    status = [200]

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        if status[0] != 200:
            return httpx.Response(status[0], text="secret-body")
        return _good(list(range(30)), "chatcmpl-stub")

    transport = httpx.MockTransport(handler)
    out = tmp_path / "S-E1.md"

    with pytest.raises(SystemExit) as raised:
        spike.main(["--budget-usd", "0.000001", "--out", str(out)], transport)
    assert raised.value.code not in (0, None) and sent == []

    # --live against the stub stops at the rerank warm-up.
    with pytest.raises(SystemExit):
        spike.main(["--live", "--out", str(out)], transport)
    assert sent == ["/llm/aux"]

    status[0] = 401
    with pytest.raises(SystemExit) as raised:
        spike.main(["--out", str(out)], transport)
    assert "401" in str(raised.value) and "secret-body" not in str(raised.value)
    assert not out.exists()


def test_no_live_flag_refuses_a_real_upstream(tmp_path: Path) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return _good(list(range(30)))

    out = tmp_path / "S-E1.md"
    with pytest.raises(SystemExit):
        spike.main(["--out", str(out)], httpx.MockTransport(handler))
    assert sent == ["/llm/aux"] and not out.exists()


def test_bad_out_path_sends_nothing(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _good(list(range(30)))

    out = tmp_path / "missing" / "S-E1.md"
    with pytest.raises(SystemExit):
        args = ["--live", "--n", "1", "--rerank-n", "1", "--out", str(out)]
        spike.main(args, httpx.MockTransport(handler))
    assert sent == []


@pytest.mark.parametrize(
    ("row", "ms", "failures", "passed"),
    [
        ("embedding query", 350.0, 0, True),
        ("embedding query", 350.1, 0, False),
        ("embedding query", 350.0, 1, False),  # a dropped call cannot improve the p95
        # "< 700 ms" is strict.
        ("rerank 15 latency", 699.9, 0, True),
        ("rerank 15 latency", 700.0, 0, False),
        ("rerank 30 latency", 699.9, 0, True),
        ("rerank 30 latency", 700.0, 0, False),
    ],
)
def test_row_limits(row: str, ms: float, failures: int, passed: bool) -> None:
    stats = spike.RerankStats(calls=1, latencies_ms=[ms])
    run = spike.Run([ms], failures, [1024], {15: stats, 30: stats})
    assert {r.name: r.passed for r in spike._rows(run, 1, None)}[row] is passed


def test_rerank_failures_row_passes_at_the_limit() -> None:
    stats = spike.RerankStats(calls=1000, failures=3, latencies_ms=[1.0])
    run = spike.Run([1.0], 0, [1024], {15: stats, 30: stats})
    rows = {r.name: r.passed for r in spike._rows(run, 1, None)}
    assert rows["rerank 15 failures"] and rows["rerank 30 failures"]
