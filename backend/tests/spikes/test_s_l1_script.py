from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.spikes import IN_CHECKOUT

if not IN_CHECKOUT:
    pytest.skip("needs the repo checkout", allow_module_level=True)

from scripts.spikes import s_l1 as spike  # noqa: E402
from tests.spikes.test_spike_result_files import _check_note  # noqa: E402

PASSAGES = [{"id": i, "title": f"Title {i}", "text": f"Text {i}."} for i in range(6)]
SOURCES = ["The alpha limit is 5 percent.", "Beta accounts close after 90 days."]
USAGE = {
    "prompt_tokens": 1000,
    "completion_tokens": 200,
    "prompt_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 300},
}


@pytest.fixture(autouse=True)
def _no_kong_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KONG_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("KONG_LLM_API_KEY", raising=False)


def _event(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _delta(content: str, finish: str | None = None, reply_id: str = "chatcmpl-x") -> bytes:
    choice = {"index": 0, "delta": {"content": content}, "finish_reason": finish}
    return _event({"id": reply_id, "choices": [choice]})


def _answer(sentences: list[dict[str, Any]]) -> str:
    return json.dumps({"sufficient": True, "sentences": sentences})


def _sse(
    content: str, reply_id: str = "chatcmpl-x", headers: dict[str, str] | None = None
) -> httpx.Response:
    async def body() -> AsyncIterator[bytes]:
        yield _delta(content, "stop", reply_id)
        yield _event({"id": reply_id, "choices": [], "usage": USAGE})
        yield b"data: [DONE]\n\n"

    return httpx.Response(200, content=body(), headers=headers)


VALID = _answer(
    [{"text": "A.", "citations": [{"source": "S1", "quote": "alpha"}]}],
)


def test_request_body(monkeypatch: pytest.MonkeyPatch) -> None:
    body = spike.build_answer_body(spike.TERRA, "Static policy.", PASSAGES, "What is the limit?")

    blocks = "\n\n".join(f"S{i + 1}: Title {i}\nText {i}." for i in range(6))
    assert body == {
        "model": "gpt-6.1-terra",
        "reasoning_effort": "none",
        "max_completion_tokens": 1200,
        "stream": True,
        "stream_options": {"include_usage": True},
        "store": False,
        "prompt_cache_options": {"mode": "explicit"},
        "messages": [
            {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": "Static policy.",
                        "prompt_cache_breakpoint": {"mode": "explicit"},
                    }
                ],
            },
            {"role": "user", "content": blocks + "\n\nQuestion: What is the limit?"},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "cited_answer", "strict": True, "schema": spike.ANSWER_SCHEMA},
        },
    }
    assert spike.build_answer_body(spike.LUNA, "p", PASSAGES, "q")["model"] == "gpt-6-luna"
    assert list(spike.ANSWER_SCHEMA["properties"]) == ["sufficient", "sentences"]
    assert spike.ANSWER_SCHEMA["required"] == ["sufficient", "sentences"]
    assert spike.ANSWER_SCHEMA["additionalProperties"] is False
    for part in ('"sufficient"', '"sentences"', '"text"', '"citations"', '"source"', '"quote"'):
        assert part in json.dumps(spike.ANSWER_SCHEMA)

    data = spike.load_passages()
    assert [p["id"] for p in data["passages"]] == list(range(30))
    assert all(len(p["text"]) >= spike.PASSAGE_CHARS for p in data["passages"])
    assert all(len(set(q["passage_ids"])) == 6 for q in data["questions"])
    assert [q["answerable"] for q in data["questions"]].count(False) == 1
    assert [q["answerable"] for q in data["questions"]].count(True) >= 2
    assert len(data["policy"].split()) >= 1100


@pytest.mark.parametrize("key", [None, "   ", "unit-kong-key"])
async def test_client_url_and_headers(monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    if key is not None:
        monkeypatch.setenv("KONG_LLM_API_KEY", key)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _sse(VALID)

    async with spike.make_client(httpx.MockTransport(handler)) as client:
        assert client.trust_env is False  # no proxy from the environment
        for route in ("answer", "degrade"):
            body = spike.build_answer_body(spike.TERRA, "p", PASSAGES, "q")
            await spike.measure_answer(client, route, body, SOURCES)

    assert [str(r.url) for r in seen] == [
        "http://127.0.0.1:8100/llm/answer",
        "http://127.0.0.1:8100/llm/degrade",
    ]
    assert {r.headers["accept-encoding"] for r in seen} == {"identity"}
    expected = "unit-kong-key" if key == "unit-kong-key" else None
    assert {r.headers.get("apikey") for r in seen} == {expected}


async def test_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(spike.time, "perf_counter", lambda: now[0])
    sentence = {
        "text": "Alpha is capped.",
        "citations": [
            {"source": "S1", "quote": "  THE   Alpha LIMIT "},  # case and spaces only: hit
            {"source": "S1", "quote": "close after 90 days"},  # text of S2: miss
        ],
    }

    async def stream() -> AsyncIterator[bytes]:
        now[0] = 0.1
        yield _delta("")  # an empty delta is not the first token
        now[0] = 0.4
        yield _delta('{"sufficient": true, "sentences": [')
        now[0] = 0.7
        yield _delta(json.dumps(sentence))
        now[0] = 1.0
        yield _delta("]}", "stop")
        now[0] = 1.4
        yield _event({"id": "chatcmpl-x", "choices": [], "usage": USAGE})
        yield b"data: [DONE]\n\n"

    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=stream()))
    async with spike.make_client(transport) as client:
        result = await spike.measure_answer(client, "answer", {}, SOURCES)

    assert (result.status, result.finish_reason, result.reply_id) == (200, "stop", "chatcmpl-x")
    assert result.usage == USAGE and result.sources == SOURCES and result.refusal == ""
    summary = spike.summarize([result])
    assert (summary["calls"], summary["ok"], summary["valid"]) == (1, 1, 1)
    assert summary["ttft_p50_ms"] == pytest.approx(400)
    assert summary["ttft_p95_ms"] == pytest.approx(400)
    assert summary["sentence_p50_ms"] == pytest.approx(300)
    assert summary["sentence_p95_ms"] == pytest.approx(300)
    assert summary["tok_s_p50"] == pytest.approx(200)  # 200 tokens in 1.4 - 0.4 s
    assert summary["full_p95_s"] == pytest.approx(1.4)
    assert summary["full_answer_s"] == pytest.approx(1.9)
    assert summary["output_tokens_mean"] == pytest.approx(200)
    assert (summary["quotes"], summary["quote_hits"]) == (2, 1)
    assert summary["quote_accuracy"] == pytest.approx(0.5)
    assert summary["cached_tokens_p50"] == pytest.approx(200)
    assert summary["cache_write_tokens_p50"] == pytest.approx(300)
    assert spike.percentile([100.0, 200.0, 300.0], 50) == pytest.approx(200)
    assert spike.percentile([100.0, 200.0, 300.0], 95) == pytest.approx(290)
    assert spike.percentile([7.0], 95) == 7.0


@pytest.mark.parametrize(
    "content",
    ['{"sufficient": true, "sentences": [], "extra": 1}', '{"sufficient": "true"}', "not json"],
)
async def test_invalid_output_is_not_valid(content: str) -> None:
    transport = httpx.MockTransport(lambda request: _sse(content))
    async with spike.make_client(transport) as client:
        result = await spike.measure_answer(client, "answer", {}, SOURCES)

    summary = spike.summarize([result])
    assert (summary["ok"], summary["valid"], summary["quotes"]) == (1, 0, 0)


async def test_failed_calls_have_no_times() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("answer"):
            return httpx.Response(500, json={"error": "x"})
        raise httpx.ReadTimeout("x", request=request)

    async with spike.make_client(httpx.MockTransport(handler)) as client:
        error = await spike.measure_answer(client, "answer", {}, SOURCES)
        timeout = await spike.measure_answer(client, "degrade", {}, SOURCES)

    assert (error.status, timeout.status) == (500, 0)
    summary = spike.summarize([error, timeout])
    assert (summary["calls"], summary["ok"], summary["valid"]) == (2, 0, 0)
    for key in ("ttft_p50_ms", "full_p95_s", "full_answer_s", "tok_s_p50", "quote_accuracy"):
        assert summary[key] is None, key


def test_over_budget_aborts(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _sse(VALID)

    out = tmp_path / "note.md"
    with pytest.raises(SystemExit) as raised:
        spike.main(["--budget-usd", "0.0001", "--out", str(out)], httpx.MockTransport(handler))
    assert raised.value.code not in (0, None)
    assert sent == [] and not out.exists()

    budget = spike.Budget(1.0)
    budget.charge(0.75)
    budget.check(0.25)
    with pytest.raises(SystemExit):
        budget.check(0.26)

    # USD per 1M: input 1.00, cached 0.05, cache write 1.25, output 5.00.
    # 500 x 1.00 + 200 x 0.05 + 300 x 1.25 + 100 x 5.00 = 1385
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 300},
    }
    assert spike.cost_usd(spike.TERRA, usage, 1, 1200) == pytest.approx(0.001385)
    # no write field: 200 x 0.05 + 800 x 1.25 + 100 x 5.00 = 1510
    usage["prompt_tokens_details"] = {"cached_tokens": 200}
    assert spike.cost_usd(spike.TERRA, usage, 1, 1200) == pytest.approx(0.00151)
    # no usage: 1000 x 1.25 + 1200 x 5.00 = 7250
    assert spike.cost_usd(spike.TERRA, None, 1000, 1200) == pytest.approx(0.00725)


def _result_of(text: str, label: str) -> str:
    found = re.search(rf"^### {re.escape(label)}\n\nResult: (.+)$", text, flags=re.MULTILINE)
    assert found, label
    return found[1]


def _rate_lines(text: str) -> list[str]:
    return re.findall(r"^KONG_LLM_RATE_LIMIT_PER_MINUTE: (.+)$", text, flags=re.MULTILINE)


def _live(headers: bool, reply_id: str = "chatcmpl-x") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        rpm = "500" if request.url.path.endswith("/answer") else "5000"
        limits = {"x-ratelimit-limit-tokens": "1000000", "x-ratelimit-limit-requests": rpm}
        return _sse(VALID, reply_id, limits if headers else None)

    return httpx.MockTransport(handler)


def test_live_note(tmp_path: Path) -> None:
    out = tmp_path / "S-L1.md"
    args = ["--live", "--n", "2", "--out", str(out)]

    assert spike.main(args, _live(headers=True)) == 0
    text = out.read_text(encoding="utf-8")
    _check_note(text, "S-L1")
    assert _rate_lines(text) == ["5000"]
    assert _result_of(text, "terra requests per minute") == "500"
    assert _result_of(text, "luna requests per minute") == "5000"
    estimate = _result_of(text, "luna full-answer estimate")
    assert re.fullmatch(r"\d+(\.\d+)? s \(0\.5 s \+ full call p95\)", estimate), estimate

    assert spike.main(args, _live(headers=False)) == 0
    text = out.read_text(encoding="utf-8")
    _check_note(text, "S-L1")
    assert _rate_lines(text) == ["TBD"]
    assert _result_of(text, "terra requests per minute").startswith("TBD")
    assert _result_of(text, "luna requests per minute").startswith("TBD")


def test_live_refuses_stub_and_failed_warm_up(tmp_path: Path) -> None:
    out = tmp_path / "S-L1.md"
    args = ["--live", "--n", "2", "--out", str(out)]

    with pytest.raises(SystemExit):
        spike.main(args, _live(headers=True, reply_id="chatcmpl-stub"))

    failing = httpx.MockTransport(lambda request: httpx.Response(401, text="secret-body"))
    with pytest.raises(SystemExit) as raised:
        spike.main(args, failing)
    assert "401" in str(raised.value) and "secret-body" not in str(raised.value)
    assert not out.exists()


@pytest.mark.parametrize("live", [True, False])
def test_live_flag_must_match_the_upstream(tmp_path: Path, live: bool) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _sse(VALID, "chatcmpl-stub" if live else "chatcmpl-x")

    out = tmp_path / "S-L1.md"
    args = ["--live"] if live else []
    with pytest.raises(SystemExit):
        spike.main([*args, "--n", "2", "--out", str(out)], httpx.MockTransport(handler))
    assert len(sent) == 1 and not out.exists()


@pytest.mark.parametrize("out", ["missing/note.md", "."])
def test_bad_out_path_sends_nothing(tmp_path: Path, out: str) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _sse(VALID)

    with pytest.raises(SystemExit):
        spike.main(["--live", "--out", str(tmp_path / out)], httpx.MockTransport(handler))
    assert sent == []


def _call(
    *,
    ttft_s: float = 0.5,
    sentence_s: float | None = 0.1,
    total_s: float = 1.5,
    tokens: int | None = 124,
    content: str = VALID,
    tier: int = 1_000_000,
) -> spike.AnswerResult:
    usage = {} if tokens is None else {"completion_tokens": tokens}
    headers = {"x-ratelimit-limit-tokens": str(tier)}
    return spike.AnswerResult(
        200, ttft_s, sentence_s, total_s, content, "", "stop", usage, headers, "x", SOURCES
    )


def _model_run(measured: list[spike.AnswerResult]) -> spike.ModelRun:
    return spike.ModelRun(measured[0], measured, measured[0])


SENTENCE = "first sentence after first delta"


# Of 21 calls, 19 are `most` and 2 are `slow`: p50 is the value of `most`, p95 that of `slow`.
@pytest.mark.parametrize(
    ("row", "most", "slow", "luna", "passed"),
    [
        ("terra first content delta", {"ttft_s": 0.7}, {"ttft_s": 1.8}, {}, True),
        ("terra first content delta", {"ttft_s": 0.701}, {"ttft_s": 1.8}, {}, False),
        ("terra first content delta", {"ttft_s": 0.7}, {"ttft_s": 1.801}, {}, False),
        (SENTENCE, {"sentence_s": 0.35}, {"sentence_s": 0.7}, {}, True),
        (SENTENCE, {"sentence_s": 0.351}, {"sentence_s": 0.7}, {}, False),
        (SENTENCE, {"sentence_s": 0.35}, {"sentence_s": 0.701}, {}, False),
        ("terra output rate", {"tokens": 124}, {"tokens": 124}, {}, True),
        ("terra output rate", {"tokens": 123}, {"tokens": 123}, {}, False),
        # "< 8 s" is strict: 0.5 + 7.5 is already too slow.
        ("terra full answer", {"total_s": 7.49}, {"total_s": 7.49}, {}, True),
        ("terra full answer", {"total_s": 7.5}, {"total_s": 7.5}, {}, False),
        ("rate tier", {"tier": 410_000}, {"tier": 410_000}, {"tier": 550_000}, True),
        ("rate tier", {"tier": 409_999}, {"tier": 409_999}, {"tier": 550_000}, False),
        ("rate tier", {"tier": 410_000}, {"tier": 410_000}, {"tier": 549_999}, False),
        ("strict-schema streaming", {}, {}, {}, True),
        ("strict-schema streaming", {}, {"content": "{}"}, {}, False),
        ("strict-schema streaming", {}, {}, {"content": "{}"}, False),
    ],
)
def test_row_limits(
    row: str, most: dict[str, Any], slow: dict[str, Any], luna: dict[str, Any], passed: bool
) -> None:
    terra = _model_run([_call(**most)] * 19 + [_call(**slow)] * 2)
    rows = spike._rows(terra, _model_run([_call(**luna)]))
    assert {r.name: r.passed for r in rows}[row] is passed


LATENCY_ROWS = ("first sentence after first delta", "terra full answer")


def _terra_rows(measured: list[spike.AnswerResult]) -> dict[str, spike.Row]:
    return {r.name: r for r in spike._rows(_model_run(measured), _model_run([_call()]))}


# A sufficient=false reply has no sentence: 80% of the calls must have one.
@pytest.mark.parametrize(("missing", "passed"), [(1, True), (4, True), (5, False), (19, False)])
def test_sentence_floor(missing: int, passed: bool) -> None:
    refusal = _call(sentence_s=None, content='{"sufficient": false, "sentences": []}')

    rows = _terra_rows([_call()] * (20 - missing) + [refusal] * missing)

    assert rows["terra first content delta"].passed  # it needs no sentence
    assert "first delta samples=20/20" in rows["terra first content delta"].result
    for name in LATENCY_ROWS:
        assert rows[name].passed is passed, name
        assert f"sentences={20 - missing}/20" in rows[name].result, name


@pytest.mark.parametrize(("missing", "passed"), [(1, True), (4, True), (5, False)])
def test_speed_sample_floor(missing: int, passed: bool) -> None:
    rows = _terra_rows([_call()] * (20 - missing) + [_call(tokens=None)] * missing)

    assert rows["terra output rate"].passed is passed
    assert f"speed samples={20 - missing}/20" in rows["terra output rate"].result


def test_first_delta_needs_every_sample_and_no_row_allows_a_failed_call() -> None:
    silent = _call()
    silent.ttft_s = None
    first = _terra_rows([_call()] * 19 + [silent])["terra first content delta"]
    assert not first.passed and "first delta samples=19/20" in first.result

    failed = _call()
    failed.status = 500
    rows = _terra_rows([_call()] * 19 + [failed])
    for name in ("terra first content delta", "terra output rate", *LATENCY_ROWS):
        assert not rows[name].passed, name
