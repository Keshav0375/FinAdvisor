"""Spike S-L1 (E2-T2): answer and degrade calls through Kong. Not product code.

Run from backend/, with the spike Kong up (bash scripts/spikes/s_k1/up.sh stub):
  poetry run python scripts/spikes/s_l1.py --out ../docs/spikes/S-L1.md
With a key: OPENAI_API_KEY=... bash scripts/spikes/s_k1/up.sh live, then add --live, then
bash scripts/spikes/s_k1/up.sh down.
Env: KONG_LLM_BASE_URL (default BASE_URL), KONG_LLM_API_KEY (sent as `apikey` when set).
s_e1.py takes the client, price, budget and note helpers from here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict

UNMEASURED = "UNVERIFIED (stub, no OpenAI key)"
STUB_REPLY_ID = "chatcmpl-stub"
NOT_THE_STUB = "no --live, but the reply is not from the stub (live Kong?); nothing was written"
BASE_URL = "http://127.0.0.1:8100/llm"
TERRA, LUNA, EMBED_MODEL = "gpt-6.1-terra", "gpt-6-luna", "text-embedding-3-small"
MAX_OUTPUT_TOKENS = 1200
PASSAGE_CHARS = 2400
# ASSUMPTION: a sufficient=false reply (arch 12.4) has no sentence, so not every call needs one.
SAMPLE_FLOOR = 0.8
PASSAGES_PATH = Path(__file__).with_name("s_l1_passages.json")
TIMEOUT_S = 65.0
# USD per 1M tokens: input, cached, cache write, output (arch 12.3 and the pricing page).
PRICES: dict[str, tuple[float, float, float, float]] = {
    TERRA: (1.00, 0.05, 1.25, 5.00),
    LUNA: (0.10, 0.01, 0.125, 0.50),
    EMBED_MODEL: (0.02, 0.02, 0.02, 0.0),
}
IDENTITY = {"Accept-Encoding": "identity"}  # a compressed SSE would distort the first-delta time
_PADDING = " This paragraph repeats the general wording of the firm and adds no new rule."
_SENTENCES = re.compile(r'"sentences"\s*:\s*\[\s*')


def _object(**properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


_CITATION = _object(
    source={"type": "string", "enum": ["S1", "S2", "S3", "S4", "S5", "S6"]},
    quote={"type": "string"},
)
_SENTENCE = _object(text={"type": "string"}, citations={"type": "array", "items": _CITATION})
# Arch 12.4; "sufficient" first, so it is known before any sentence.
ANSWER_SCHEMA: dict[str, Any] = _object(
    sufficient={"type": "boolean"}, sentences={"type": "array", "items": _SENTENCE}
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Citation(StrictModel):
    source: Literal["S1", "S2", "S3", "S4", "S5", "S6"]
    quote: str


class Sentence(StrictModel):
    text: str
    citations: list[Citation]


class CitedAnswer(StrictModel):
    sufficient: bool
    sentences: list[Sentence]


def load_passages() -> dict[str, Any]:
    data = json.loads(PASSAGES_PATH.read_text(encoding="utf-8"))
    for passage in data["passages"]:
        missing = PASSAGE_CHARS - len(passage["text"])
        if missing > 0:  # pad to a chunk of about 600 tokens, as arch 12.9 counts the input
            passage["text"] += _PADDING * (missing // len(_PADDING) + 1)
    return data


def make_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    key = os.environ.get("KONG_LLM_API_KEY", "").strip()
    return httpx.AsyncClient(
        base_url=os.environ.get("KONG_LLM_BASE_URL") or BASE_URL,
        headers={"apikey": key} if key else {},
        timeout=TIMEOUT_S,
        transport=transport,
        trust_env=False,  # a proxy would read the apikey and the prompts, and skew the times
    )


def build_answer_body(
    model: str, policy: str, passages: list[dict[str, Any]], question: str
) -> dict[str, Any]:
    sources = "\n\n".join(f"S{i}: {p['title']}\n{p['text']}" for i, p in enumerate(passages, 1))
    static = {"type": "text", "text": policy, "prompt_cache_breakpoint": {"mode": "explicit"}}
    return {
        "model": model,
        "reasoning_effort": "none",
        "max_completion_tokens": MAX_OUTPUT_TOKENS,
        "stream": True,
        "stream_options": {"include_usage": True},
        "store": False,
        "prompt_cache_options": {"mode": "explicit"},
        "messages": [
            {"role": "system", "content": [static]},
            {"role": "user", "content": f"{sources}\n\nQuestion: {question}"},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "cited_answer", "strict": True, "schema": ANSWER_SCHEMA},
        },
    }


def estimate_tokens(body: dict[str, Any]) -> int:
    return len(json.dumps(body)) // 4


def cost_usd(
    model: str, usage: dict[str, Any] | None, input_estimate: int, max_output: int
) -> float:
    """What one call cost. A number that is missing is priced at its upper bound."""
    input_rate, cached_rate, write_rate, output_rate = PRICES[model]
    if usage is None:
        return (input_estimate * write_rate + max_output * output_rate) / 1e6
    details = usage.get("prompt_tokens_details") or {}
    prompt = usage.get("prompt_tokens", input_estimate)
    cached = details.get("cached_tokens") or 0
    write = details.get("cache_write_tokens", prompt - cached)
    uncached = max(0, prompt - cached - write)
    completion = usage.get("completion_tokens", max_output)
    return (
        uncached * input_rate + cached * cached_rate + write * write_rate + completion * output_rate
    ) / 1e6


class Budget:
    def __init__(self, limit_usd: float) -> None:
        self.limit_usd = limit_usd
        self.spent = 0.0

    def check(self, upper_usd: float) -> None:
        if self.spent + upper_usd > self.limit_usd:
            raise SystemExit(
                f"over budget: spent ${self.spent:.4f}, the next call can cost ${upper_usd:.4f}, "
                f"the limit is ${self.limit_usd}"
            )

    def charge(self, usd: float) -> None:
        self.spent += usd


def percentile(values: list[float], p: int) -> float:
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[p - 1]


def _pct(values: list[float], p: int) -> float | None:
    return percentile(values, p) if values else None


@dataclass
class AnswerResult:
    status: int  # HTTP status; 0 = timeout, transport error or unreadable stream
    ttft_s: float | None  # request start -> first non-empty delta.content
    sentence_s: float | None  # first delta -> first complete sentence object
    total_s: float  # request start -> end of stream
    content: str
    refusal: str
    finish_reason: str | None
    usage: dict[str, Any] | None
    headers: dict[str, str]  # response headers, lower-case names
    reply_id: str | None
    sources: list[str]  # passage texts, S1 first


def _first_sentence_done(content: str) -> bool:
    found = _SENTENCES.search(content)
    if not found:
        return False
    try:
        value, _ = json.JSONDecoder().raw_decode(content, found.end())
    except ValueError:
        return False
    return isinstance(value, dict)


def _read_chunk(result: AnswerResult, chunk: dict[str, Any], started: float) -> None:
    result.reply_id = chunk.get("id") or result.reply_id
    if isinstance(chunk.get("usage"), dict):
        result.usage = chunk["usage"]
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        result.refusal += delta.get("refusal") or ""
        result.finish_reason = choice.get("finish_reason") or result.finish_reason
        piece = delta.get("content")
        if not piece:
            continue
        elapsed = time.perf_counter() - started
        if result.ttft_s is None:
            result.ttft_s = elapsed
        result.content += piece
        if result.sentence_s is None and _first_sentence_done(result.content):
            result.sentence_s = elapsed - result.ttft_s


async def measure_answer(
    client: httpx.AsyncClient, route: str, body: dict[str, Any], sources: list[str]
) -> AnswerResult:
    result = AnswerResult(0, None, None, 0.0, "", "", None, None, {}, None, sources)
    started = time.perf_counter()
    try:
        async with (
            asyncio.timeout(TIMEOUT_S),
            client.stream("POST", route, json=body, headers=IDENTITY) as response,
        ):
            result.headers = dict(response.headers)
            if response.status_code == 200:
                async for line in response.aiter_lines():
                    if line.startswith("data:") and line[5:].strip() != "[DONE]":
                        _read_chunk(result, json.loads(line[5:]), started)
            # A stream without a finish_reason was cut: it is not a measured call.
            if response.status_code != 200 or result.finish_reason is not None:
                result.status = response.status_code
    except (TimeoutError, httpx.HTTPError, ValueError, AttributeError, TypeError):
        result.status = 0
    result.total_s = time.perf_counter() - started
    return result


def parse_answer(result: AnswerResult) -> CitedAnswer | None:
    if result.status != 200 or result.finish_reason != "stop" or result.refusal:
        return None
    try:
        return CitedAnswer.model_validate_json(result.content)
    except ValueError:
        return None


def _normalized(text: str) -> str:
    return " ".join(text.split()).casefold()


def _quote_hit(citation: Citation, sources: list[str]) -> bool:
    index = int(citation.source[1:]) - 1
    quote = _normalized(citation.quote)
    return bool(quote) and index < len(sources) and quote in _normalized(sources[index])


def summarize(results: list[AnswerResult]) -> dict[str, Any]:
    ok = [r for r in results if r.status == 200]
    ttft = [r.ttft_s * 1000 for r in ok if r.ttft_s is not None]
    sentence = [r.sentence_s * 1000 for r in ok if r.sentence_s is not None]
    full = [r.total_s for r in ok]
    output: list[float] = []
    speed: list[float] = []
    cached: list[float] = []
    written: list[float] = []
    valid = quotes = hits = 0
    for result in ok:
        usage = result.usage or {}
        details = usage.get("prompt_tokens_details") or {}
        if "cached_tokens" in details:
            cached.append(details["cached_tokens"])
        if "cache_write_tokens" in details:
            written.append(details["cache_write_tokens"])
        tokens = usage.get("completion_tokens")
        if tokens is not None:
            output.append(tokens)
            if result.ttft_s is not None and result.total_s > result.ttft_s:
                speed.append(tokens / (result.total_s - result.ttft_s))
        answer = parse_answer(result)
        if answer is None:
            continue
        valid += 1
        for citation in (c for s in answer.sentences for c in s.citations):
            quotes += 1
            hits += _quote_hit(citation, result.sources)
    full_p95 = _pct(full, 95)
    return {
        "calls": len(results),
        "ok": len(ok),
        "valid": valid,
        "ttft_samples": len(ttft),
        "sentence_samples": len(sentence),
        "speed_samples": len(speed),
        "ttft_p50_ms": _pct(ttft, 50),
        "ttft_p95_ms": _pct(ttft, 95),
        "sentence_p50_ms": _pct(sentence, 50),
        "sentence_p95_ms": _pct(sentence, 95),
        "tok_s_p50": _pct(speed, 50),
        "full_p95_s": full_p95,
        # 0.5 s: the stages before the call, ESTIMATE from arch 12.2.
        "full_answer_s": None if full_p95 is None else 0.5 + full_p95,
        "output_tokens_mean": statistics.fmean(output) if output else None,
        "quotes": quotes,
        "quote_hits": hits,
        "quote_accuracy": hits / quotes if quotes else None,
        "cached_tokens_p50": _pct(cached, 50),
        "cache_write_tokens_p50": _pct(written, 50),
    }


@dataclass
class Row:
    name: str
    threshold: str
    result: str  # live text, always holds a digit
    passed: bool
    fallback: str  # the ticket's fallback for this row


def render_note(
    *,
    title: str,
    spike: str,
    adr: str,
    rows: list[Row],
    records: list[tuple[str, str]],
    extra: str,
    notes: list[str],
    command: str,
    live: bool,
) -> str:
    """The whole result file. Without `live` no number is written and no row can pass."""
    today = date.today().isoformat()
    blocks = [f"# {title}", f"Date: {today}. Ticket: E2-T2."]
    for row in rows:
        if not live:
            result, verdict = UNMEASURED, "FAIL (not measured)"
            fallback = f"{row.fallback} (not started, D5)"
        else:
            result, verdict = row.result, "PASS" if row.passed else "FAIL"
            fallback = "none needed" if row.passed else row.fallback
        blocks += [
            f"## Row: {row.name}",
            f"Threshold: {row.threshold}",
            f"Result: {result}",
            f"Verdict: {verdict}",
            f"Fallback: {fallback}",
        ]
    blocks.append("## Record only")
    for label, value in records:
        blocks += [f"### {label}", f"Result: {value if live else UNMEASURED}"]
    if extra:
        blocks.append(extra)
    blocks.append("## Fallback")
    if not live:
        blocks.append("No fallback started: nothing was measured (D5). On a live FAIL:")
    failed = [row for row in rows if not (live and row.passed)]
    blocks.append("\n".join(f"- {row.name}: {row.fallback}" for row in failed) or "no fallback")
    blocks += ["## Command and sample", command, "## Notes", "\n".join(f"- {n}" for n in notes)]
    if live:
        passed = ", ".join(row.name for row in rows if row.passed) or "none"
        lost = ", ".join(row.name for row in failed) or "none"
        addendum = f"measured live. PASS: {passed}. FAIL: {lost}."
    else:
        addendum = (
            "not measured (stub, no OpenAI key). The arch defaults stand and the live run is open."
        )
    blocks.append(f"Addendum {spike} ({today}): for {adr}, {addendum}")
    return "\n\n".join(blocks) + "\n"


def _out_path(value: str) -> Path:
    # Checked while parsing: a bad path found after the calls loses all the paid data.
    path = Path(value)
    if path.is_dir() or not path.parent.is_dir():
        raise argparse.ArgumentTypeError(f"not a file in an existing folder: {value}")
    return path


def arg_parser(description: str, budget_usd: float) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--live", action="store_true", help="Kong calls OpenAI: paid")
    parser.add_argument("--n", type=int, default=20, help="measured calls")
    parser.add_argument("--budget-usd", type=float, default=budget_usd)
    parser.add_argument("--out", type=_out_path, help="write the note here, else to stdout")
    return parser


def command_line(script: str, argv: list[str]) -> str:
    return "`" + shlex.join(["poetry", "run", "python", f"scripts/spikes/{script}", *argv]) + "`"


def emit(note: str, out: Path | None, budget: Budget) -> None:
    if out:
        out.write_text(note, encoding="utf-8")
    else:
        sys.stdout.write(note)
    sys.stderr.write(f"spend (estimate): ${budget.spent:.4f} of ${budget.limit_usd:.2f}\n")


@dataclass
class ModelRun:
    warm_up: AnswerResult
    measured: list[AnswerResult]
    unanswerable: AnswerResult


async def _run_model(
    client: httpx.AsyncClient,
    budget: Budget,
    route: str,
    model: str,
    data: dict[str, Any],
    n: int,
    live: bool,
) -> ModelRun:
    passages = {p["id"]: p for p in data["passages"]}
    answerable = [q for q in data["questions"] if q["answerable"]]
    unanswerable = next(q for q in data["questions"] if not q["answerable"])

    async def call(question: dict[str, Any]) -> AnswerResult:
        chosen = [passages[i] for i in question["passage_ids"]]
        body = build_answer_body(model, data["policy"], chosen, question["text"])
        estimate = estimate_tokens(body)
        budget.check(cost_usd(model, None, estimate, MAX_OUTPUT_TOKENS))
        result = await measure_answer(client, route, body, [p["text"] for p in chosen])
        budget.charge(cost_usd(model, result.usage, estimate, MAX_OUTPUT_TOKENS))
        if live and result.reply_id == STUB_REPLY_ID:
            raise SystemExit("--live reached the stub; nothing was written")
        if not live and result.status == 200 and result.reply_id != STUB_REPLY_ID:
            raise SystemExit(NOT_THE_STUB)
        return result

    warm_up = await call(answerable[0])
    if warm_up.status != 200:
        raise SystemExit(f"warm-up failed: /llm/{route} status {warm_up.status}")
    measured = [await call(answerable[i % len(answerable)]) for i in range(n)]
    return ModelRun(warm_up, measured, await call(unanswerable))


def _fmt(value: float | None, unit: str, spec: str = ".0f") -> str:
    return "TBD" if value is None else f"{value:{spec}} {unit}"


def _within(value: float | None, limit: float) -> bool:
    return value is not None and value <= limit


def _header_max(results: list[AnswerResult], name: str) -> int | None:
    return max(
        (int(r.headers[name]) for r in results if r.headers.get(name, "").isdigit()), default=None
    )


def _rows(terra: ModelRun, luna: ModelRun) -> list[Row]:
    s = summarize(terra.measured)
    ok = f"ok={s['ok']}/{s['calls']}"
    # A failed call fails each row; calls without a sample must not leave a PASS on the few left.
    all_ok = s["ok"] == s["calls"]
    floor = SAMPLE_FLOOR * s["calls"]
    all_deltas = all_ok and s["ttft_samples"] == s["calls"]
    enough_sentences = all_ok and s["sentence_samples"] >= floor
    enough_speeds = all_ok and s["speed_samples"] >= floor
    deltas = f"{ok}, first delta samples={s['ttft_samples']}/{s['calls']}"
    sentences = f"{ok}, sentences={s['sentence_samples']}/{s['calls']}"
    ttft = (s["ttft_p50_ms"], s["ttft_p95_ms"])
    sentence = (s["sentence_p50_ms"], s["sentence_p95_ms"])
    speed, full = s["tok_s_p50"], s["full_answer_s"]
    limits = {
        name: _header_max(run.measured, "x-ratelimit-limit-tokens")
        for name, run in (("terra", terra), ("luna", luna))
    }
    tier = ", ".join(
        f"{name} TBD (no x-ratelimit header)" if value is None else f"{name} {value:,} tokens/min"
        for name, value in limits.items()
    )
    valid = {}
    for name, run in (("terra", terra), ("luna", luna)):
        results = [*run.measured, run.unanswerable]
        valid[name] = (sum(parse_answer(r) is not None for r in results), len(results))
    shorter = "shorter quotes, or Keshav sets a new target"
    cut = "cut output tokens (shorter quotes), or Keshav sets a new target"
    return [
        Row(
            "terra first content delta",
            "p50 <= 700 ms, p95 <= 1800 ms (UNCONFIRMED budget)",
            f"p50 {_fmt(ttft[0], 'ms')}, p95 {_fmt(ttft[1], 'ms')}, {deltas}",
            all_deltas and _within(ttft[0], 700) and _within(ttft[1], 1800),
            shorter,
        ),
        Row(
            "first sentence after first delta",
            "p50 <= 350 ms, p95 <= 700 ms (to measure again)",
            f"p50 {_fmt(sentence[0], 'ms')}, p95 {_fmt(sentence[1], 'ms')}, {sentences}",
            enough_sentences and _within(sentence[0], 350) and _within(sentence[1], 700),
            shorter,
        ),
        Row(
            "terra output rate",
            "p50 >= about 124 tok/s for 800 tokens (ESTIMATE)",
            f"p50 {_fmt(speed, 'tok/s')}, {ok}, speed samples={s['speed_samples']}/{s['calls']}",
            enough_speeds and speed is not None and speed >= 124,
            cut,
        ),
        Row(
            "terra full answer",
            "0.5 s + full call p95 < 8 s",
            f"{_fmt(full, 's', '.2f')} (0.5 s + full call p95), {sentences}",
            enough_sentences and full is not None and full < 8,
            cut,
        ),
        Row(
            "rate tier",
            "terra >= 410,000 and luna >= 550,000 tokens per minute (12.15, ESTIMATE)",
            f"{tier}, n={len(terra.measured) + len(luna.measured)}",
            (limits["terra"] or 0) >= 410_000 and (limits["luna"] or 0) >= 550_000,
            "a higher tier (Keshav buys credit)",
        ),
        Row(
            "strict-schema streaming",
            "every output valid (ASSUMPTION)",
            ", ".join(f"{name} {good}/{total} valid" for name, (good, total) in valid.items()),
            all(good == total for good, total in valid.values()),
            "TBD: stop and report to the boss",
        ),
    ]


def _records(terra: ModelRun, luna: ModelRun) -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    for name, run in (("terra", terra), ("luna", luna)):
        s = summarize(run.measured)
        details = (run.warm_up.usage or {}).get("prompt_tokens_details") or {}
        answer = parse_answer(run.unanswerable)
        accuracy = s["quote_accuracy"]
        records += [
            (f"{name} schema-valid share", f"{s['valid']}/{s['calls']} measured calls"),
            (
                f"{name} output tokens",
                f"mean {_fmt(s['output_tokens_mean'], 'tokens')}, n={s['ok']}",
            ),
            (
                f"{name} cached prefix",
                f"warm-up cache_write_tokens {details.get('cache_write_tokens', 'TBD')}; medians "
                f"cached_tokens {_fmt(s['cached_tokens_p50'], 'tokens')}, cache_write_tokens "
                f"{_fmt(s['cache_write_tokens_p50'], 'tokens')}, n={s['ok']}",
            ),
            (
                f"{name} store: false accepted",
                f"warm-up and {s['ok']}/{s['calls']} measured calls got HTTP 200 with store: false",
            ),
            (
                f"{name} sufficient=false on the unanswerable question",
                f"TBD (no valid answer, status {run.unanswerable.status})"
                if answer is None
                else "no"
                if answer.sufficient
                else "yes",
            ),
            (
                f"{name} quote accuracy",
                f"{s['quote_hits']}/{s['quotes']} quotes"
                + ("" if accuracy is None else f" ({accuracy:.1%})"),
            ),
        ]
    s = summarize(luna.measured)
    estimate = s["full_answer_s"]
    records += [
        (
            "luna first content delta",
            f"p50 {_fmt(s['ttft_p50_ms'], 'ms')}, p95 {_fmt(s['ttft_p95_ms'], 'ms')}, n={s['ok']}",
        ),
        (
            "luna first sentence",
            f"p50 {_fmt(s['sentence_p50_ms'], 'ms')}, p95 {_fmt(s['sentence_p95_ms'], 'ms')}, "
            f"n={s['ok']}",
        ),
        ("luna output rate", f"p50 {_fmt(s['tok_s_p50'], 'tok/s')}, n={s['ok']}"),
        ("luna full call p95", f"{_fmt(s['full_p95_s'], 's', '.2f')}, n={s['ok']}"),
        (
            "luna full-answer estimate",
            f"TBD (no status-200 call, n={s['calls']})"
            if estimate is None
            else f"{estimate:.2f} s (0.5 s + full call p95)",
        ),
    ]
    for name, run in (("terra", terra), ("luna", luna)):
        limit = _header_max(run.measured, "x-ratelimit-limit-requests")
        missing = f"TBD (no x-ratelimit-limit-requests header, n={len(run.measured)})"
        records.append((f"{name} requests per minute", missing if limit is None else str(limit)))
    return records


def _note(terra: ModelRun, luna: ModelRun, n: int, live: bool, argv: list[str]) -> str:
    highest = _header_max([*terra.measured, *luna.measured], "x-ratelimit-limit-requests")
    limit = max(600, highest) if live and highest is not None else "TBD"
    rate_limit = "\n\n".join(
        [
            "## Rate limit",
            f"KONG_LLM_RATE_LIMIT_PER_MINUTE: {limit}",
            "The `/llm/*` limit is a loop guard, not a throttle (arch 6.5). The value is the "
            "larger of 600 and the highest requests per minute of the live tier (ASSUMPTION), and "
            "it must cover the ingest load. While it is TBD, E2-T5 uses 600.",
        ]
    )
    notes = [
        "The schema name `cited_answer` and the strict-mode form are ASSUMPTION until a live run "
        "accepts them; the form follows arch 12.4.",
        "Quote rule (ASSUMPTION): a quote counts when it is a substring of the cited passage after "
        "whitespace and case are normalized.",
        "Sample floor (ASSUMPTION): the first sentence, full answer and output rate rows need "
        f"every call to succeed and a sample from at least {SAMPLE_FLOOR:.0%} of the calls, since "
        "a `sufficient=false` reply holds no sentence; the first content delta row needs a sample "
        "from every call.",
        "The `x-ratelimit-limit-*` headers are read as per-minute values (ASSUMPTION).",
        "The Build tier passes the rate tier row on tokens, but its $500 monthly cap is too small "
        "for L1 (arch 12.15).",
        "The spike Kong asks for no `apikey`, and all four routes drop it before the upstream.",
        "Live run: `OPENAI_API_KEY=... bash scripts/spikes/s_k1/up.sh live`, then "
        "`env -u KONG_LLM_API_KEY poetry run python scripts/spikes/s_l1.py --live "
        "--out ../docs/spikes/S-L1.md`, then `bash scripts/spikes/s_k1/up.sh down`: until then "
        "any local process can spend the key.",
    ]
    sample = (
        f"Run from `backend/`. Sample for each model: 1 warm-up, {n} measured calls and 1 call "
        "with the unanswerable question."
    )
    return render_note(
        title="Spike S-L1: answer and degrade through Kong",
        spike="S-L1",
        adr="ADR-057",
        rows=_rows(terra, luna),
        records=_records(terra, luna),
        extra=rate_limit,
        notes=notes,
        command=f"{command_line('s_l1.py', argv)}\n\n{sample}",
        live=live,
    )


async def _run(
    args: argparse.Namespace, budget: Budget, transport: httpx.AsyncBaseTransport | None
) -> tuple[ModelRun, ModelRun]:
    data = load_passages()
    async with make_client(transport) as client:
        terra = await _run_model(client, budget, "answer", TERRA, data, args.n, args.live)
        luna = await _run_model(client, budget, "degrade", LUNA, data, args.n, args.live)
    return terra, luna


def main(argv: list[str] | None = None, transport: httpx.AsyncBaseTransport | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = arg_parser("Spike S-L1: answer and degrade through Kong", 1.0).parse_args(argv)
    budget = Budget(args.budget_usd)
    terra, luna = asyncio.run(_run(args, budget, transport))
    emit(_note(terra, luna, args.n, args.live, argv), args.out, budget)
    return 0


if __name__ == "__main__":
    sys.exit(main())
