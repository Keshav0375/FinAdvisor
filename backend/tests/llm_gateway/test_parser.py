"""Reader, adapter and parser together, driven through `LLMGateway.stream` from fake bytes."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.llm_gateway.support import (
    ANSWER,
    DONE_LINE,
    HEAD,
    HEADERS,
    RAW_USAGE,
    S0,
    S1,
    TAIL,
    USAGE_EVENT,
    A,
    B,
    Event,
    build_settings,
    chunk,
    citation,
    collect,
    delta,
    done,
    error,
    gateway_over,
    line,
    make_request,
    refusal,
    reply,
    sse_lines,
    sse_reply,
)

U = USAGE_EVENT
FULL = [*A, *B, U, done("stop")]
MAL = error("MALFORMED_OUTPUT")
INT = error("UPSTREAM_INTERRUPTED")


async def run(response: Callable[[], httpx.Response]) -> list[Event]:
    settings = build_settings()
    return await collect(gateway_over(settings, lambda _: response()), make_request(settings))


async def run_chunks(chunks: list[bytes], raises: Exception | None = None) -> list[Event]:
    return await run(lambda: reply(chunks, raises=raises))


async def run_content(*pieces: str, finish: str | None = "stop") -> list[Event]:
    return await run(lambda: sse_reply(list(pieces), finish))


# ---- any split gives the same events -------------------------------------------------------


def _lines() -> list[bytes]:
    return sse_lines([HEAD, S0, ",", S1, TAIL])


def _with_extra(extra: bytes) -> list[bytes]:
    lines = _lines()
    return [lines[0], extra, *lines[1:]]


def _extra_keys() -> list[bytes]:
    out = []
    for item in _lines()[:-1]:
        payload = json.loads(item[len(b"data: ") :])
        payload.setdefault("usage", None)
        out.append(line({"obfuscation": "xyz", **payload}))
    return [*out, DONE_LINE]


async def _content_offsets() -> None:
    for cut in range(len(ANSWER) + 1):
        assert await run_content(ANSWER[:cut], ANSWER[cut:]) == FULL, cut
    assert await run_content(*ANSWER) == FULL


async def _byte_offsets() -> None:
    blob = b"".join(_lines())
    for cut in range(len(blob) + 1):
        assert await run_chunks([blob[:cut], blob[cut:]]) == FULL, cut
    assert await run_chunks([blob[i : i + 1] for i in range(len(blob))]) == FULL


async def _unicode_line_separators() -> None:
    text = "Alpha\u2028é\u2029😀\u0085."
    content = ANSWER.replace("Alpha é 😀.", text)
    expected = [delta(0, text, 1), A[1], *B, U, done("stop")]
    assert await run_content(content) == expected
    blob = b"".join(sse_lines([content]))
    assert await run_chunks([blob[i : i + 1] for i in range(len(blob))]) == expected


def _same(build: Callable[[], list[bytes]]) -> Callable[[], Any]:
    async def check() -> None:
        assert await run_chunks(build()) == FULL

    return check


async def _error_after_done() -> None:
    assert await run_chunks(_lines(), raises=httpx.ReadError("late")) == FULL


async def _comments_and_blanks() -> None:
    noise = b": ping\r\n\r\n\r\nevent: message\r\nid: 7\r\n"
    assert await run_chunks([noise + item for item in _lines()]) == FULL


SPLITS: dict[str, Callable[[], Any]] = {
    "content_offsets": _content_offsets,
    "byte_offsets": _byte_offsets,
    "unicode_line_separators": _unicode_line_separators,
    "many_events_one_chunk": _same(lambda: [b"".join(_lines())]),
    "comments_and_blanks": _comments_and_blanks,
    "done_blank_line": _same(lambda: [*_lines()[:-1], b"data: [DONE]\r\n\r\n"]),
    "done_no_blank_line": _same(lambda: [*_lines()[:-1], b"data: [DONE]\n"]),
    "done_no_newline": _same(lambda: [*_lines()[:-1], b"data: [DONE]"]),
    "no_done_marker": _same(lambda: _lines()[:-1]),
    "after_done": _same(lambda: [*_lines(), chunk({"content": "junk"}), b"data: not json\r\n\r\n"]),
    "error_after_done": _error_after_done,
    "empty_delta": _same(lambda: _with_extra(chunk({}))),
    "null_content": _same(lambda: _with_extra(chunk({"content": None}))),
    "role_only": _same(lambda: _with_extra(chunk({"role": "assistant"}))),
    "extra_chunk_keys": _same(_extra_keys),
    "pretty_printed": _same(
        lambda: sse_lines(list(json.dumps(json.loads(ANSWER), indent=2, ensure_ascii=False)))
    ),
}


@pytest.mark.parametrize("case", list(SPLITS))
async def test_split_chunks(case: str) -> None:
    await SPLITS[case]()


# ---- usage ---------------------------------------------------------------------------------

NO_DETAILS = {"prompt_tokens": 100, "completion_tokens": 20}
BARE_HEADERS = {"content-type": "text/event-stream"}


@pytest.mark.parametrize(
    ("usage", "headers", "expected"),
    [
        (RAW_USAGE, HEADERS, [U]),
        (
            NO_DETAILS,
            BARE_HEADERS,
            [
                {
                    **U,
                    "tokens_cached_in": 0,
                    "cache_write_tokens": 0,
                    "ratelimit_limit_tokens": None,
                    "ratelimit_remaining_tokens": None,
                    "ratelimit_reset_tokens": None,
                }
            ],
        ),
        (None, HEADERS, []),
        (
            RAW_USAGE,
            {**HEADERS, "x-ratelimit-limit-tokens": "lots"},
            [{**U, "ratelimit_limit_tokens": None}],
        ),
    ],
    ids=["usage_chunk", "fields_absent", "no_usage_chunk", "bad_header"],
)
async def test_usage_event(
    usage: dict[str, Any] | None, headers: dict[str, str], expected: list[Event]
) -> None:
    events = await run(lambda: sse_reply([ANSWER], usage=usage, headers=headers))
    assert events == [*A, *B, *expected, done("stop")]


# ---- citation_count ------------------------------------------------------------------------

TWO = '[{"source":"S1","quote":"a"},{"source":"S2","quote":"b"}]'
ONE_UNKNOWN = '[{"source":"S1","quote":"a"},{"source":"S4","quote":"d"}]'


def _one_sentence(citations: str) -> str:
    return HEAD + '{"text":"T.","citations":' + citations + "}" + TAIL


@pytest.mark.parametrize(
    ("citations", "expected"),
    [
        (TWO, [delta(0, "T.", 2), citation(0, "S1", "a"), citation(0, "S2", "b")]),
        (ONE_UNKNOWN, [delta(0, "T.", 1), citation(0, "S1", "a")]),
        ('[{"source":"S4","quote":"d"}]', [delta(0, "T.", 0)]),
        ("[]", [delta(0, "T.", 0)]),
        (None, []),
    ],
    ids=["two", "unknown_label", "no_usable_label", "empty_list", "released_before_next"],
)
async def test_citation_count(citations: str | None, expected: list[Event]) -> None:
    if citations is not None:
        events = await run_content(_one_sentence(citations))
        assert events == [*expected, U, done("stop")]
    else:
        pulled: list[bytes] = []
        settings = build_settings()
        chunks = sse_lines([HEAD, S0, "," + S1, TAIL])
        gateway = gateway_over(settings, lambda _: reply(chunks, pulled=pulled))
        events = []
        pulled_at = []
        async for event in gateway.stream(make_request(settings)):
            events.append(event.model_dump(mode="json"))
            pulled_at.append(len(pulled))
        assert events == FULL
        # HEAD and sentence 0 are pulled; no chunk of sentence 1 yet.
        assert pulled_at[:2] == [2, 2]

    for position, event in enumerate(events):
        if event["type"] == "delta":
            following = events[position + 1 : position + 1 + event["citation_count"]]
            assert [(e["type"], e["sentence"]) for e in following] == [
                ("citation", event["sentence"])
            ] * event["citation_count"]
            owned = [
                e for e in events if e["type"] == "citation" and e["sentence"] == event["sentence"]
            ]
            assert len(owned) == event["citation_count"]


# ---- sufficient=false and model refusal ----------------------------------------------------

NOT_ENOUGH = '{"sufficient":false,"sentences":['
INSUFFICIENT = [refusal("INSUFFICIENT_CONTEXT"), U, done("refusal")]
REFUSAL_TEXT = "I will not discuss zebra-secret"


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        (sse_lines([NOT_ENOUGH + "]}"]), INSUFFICIENT),
        (sse_lines([NOT_ENOUGH, S0, "," + S1, TAIL]), INSUFFICIENT),
        (sse_lines([NOT_ENOUGH + "oops }{"]), INSUFFICIENT),
        (sse_lines([NOT_ENOUGH + S0[:10]], finish="length"), INSUFFICIENT),
        (sse_lines([HEAD + TAIL]), [U, done("stop")]),
        (
            [chunk({"refusal": REFUSAL_TEXT}), *sse_lines([])],
            [refusal("POLICY"), U, done("refusal")],
        ),
        (
            [chunk({"content": HEAD + S0}), chunk({"refusal": REFUSAL_TEXT}), *sse_lines([])],
            [*A, U, MAL],
        ),
    ],
    ids=[
        "empty_list",
        "with_sentences",
        "then_garbage",
        "then_length",
        "true_no_sentences",
        "model_refusal",
        "refusal_after_text",
    ],
)
async def test_sufficient_false(chunks: list[bytes], expected: list[Event]) -> None:
    events = await run_chunks(chunks)
    assert events == expected
    assert "zebra-secret" not in json.dumps(events)


# ---- cut off and interrupted ---------------------------------------------------------------

FIRST = chunk({"content": HEAD + S0})
REST = chunk({"content": "," + S1 + TAIL})
STOP = chunk({}, "stop")
USAGE_LINE = line({"choices": [], "usage": RAW_USAGE})


def _interrupted_by(*bad: bytes) -> list[tuple[list[bytes], Exception | None]]:
    """Each bad line comes after sentence 0 and before a good rest that must not be read."""
    return [([FIRST, item, REST, STOP, DONE_LINE], None) for item in bad]


AI = [*A, INT]
AM = [*A, U, MAL]
CUT: dict[str, tuple[list[tuple[list[bytes], Exception | None]], list[Event]]] = {
    "length_mid_sentence": (
        [(sse_lines([HEAD + S0, "," + S1[:20]], "length"), None)],
        [*A, U, done("length")],
    ),
    "length_in_header": ([(sse_lines([HEAD[:10]], "length"), None)], [U, done("length")]),
    "length_wrong_header": (
        [(sse_lines(['{"answer":"x'], "length"), None)],
        [U, done("length")],
    ),
    "length_after_close": (
        [(sse_lines([ANSWER], "length"), None)],
        [*A, *B, U, done("length")],
    ),
    "content_filter": ([(sse_lines([HEAD + S0], "content_filter"), None)], AM),
    "tool_calls": ([(sse_lines([HEAD + S0], "tool_calls"), None)], AM),
    "unknown_reason": ([(sse_lines([HEAD + S0], "function_call"), None)], AM),
    "no_finish_reason": ([([FIRST, DONE_LINE], None), ([FIRST], None)], AI),
    "transport_error": ([([FIRST], httpx.ReadError("cut"))], AI),
    "data_not_json": (_interrupted_by(b"data: {oops\r\n\r\n"), AI),
    "bad_chunk_shape": (
        _interrupted_by(
            b"data: []\r\n\r\n",
            b"data: 1\r\n\r\n",
            line({"choices": "x"}),
            line({"choices": [1]}),
            chunk("x"),
            chunk({"content": 5}),
        ),
        AI,
    ),
    "invalid_utf8": (_interrupted_by(b"data: \xff\xfe\r\n\r\n"), AI),
    "error_object": (_interrupted_by(line({"error": {"message": "provider-secret-text"}})), AI),
    "line_over_cap": (_interrupted_by(b"data: " + b"x" * 1_100_000), AI),
    "error_after_finish": (
        [([FIRST, REST, STOP], httpx.ReadError("cut"))],
        [*A, *B, INT],
    ),
    "content_after_finish": (
        [
            (
                [
                    chunk({"content": ANSWER}),
                    STOP,
                    chunk({"content": "junk"}),
                    USAGE_LINE,
                    DONE_LINE,
                ],
                None,
            )
        ],
        FULL,
    ),
    "late_completion": ([([FIRST, STOP, REST, USAGE_LINE, DONE_LINE], None)], AM),
}


@pytest.mark.parametrize("case", list(CUT))
async def test_cut_off(case: str) -> None:
    streams, expected = CUT[case]
    for chunks, raises in streams:
        events = await run_chunks(chunks, raises)
        assert events == expected
        assert "provider-secret-text" not in json.dumps(events)


# ---- schema breaks -------------------------------------------------------------------------


def _top(body: str) -> str:
    return HEAD + body + TAIL


def _second(*sentences: str) -> list[list[str]]:
    """One content per bad sentence 1, after a good sentence 0."""
    return [[_top(S0 + "," + sentence)] for sentence in sentences]


def _cite(body: str) -> str:
    return '{"text":"Beta.","citations":[' + body + "]}"


BETA = '"text":"Beta."'
HEADER_ONLY = [U, MAL]  # nothing was released
AFTER_ONE = [*A, U, MAL]
AFTER_TWO = [*A, *B, U, MAL]
BOTH = HEAD + S0 + "," + S1

# id -> (expected events, one list of content pieces per variant)
BREAKS: dict[str, tuple[list[Event], list[list[str]]]] = {
    "extra_key_top_first": (
        HEADER_ONLY,
        [['{"sufficient":true,"extra":1,"sentences":[' + S0 + TAIL]],
    ),
    "sentences_first": (HEADER_ONLY, [['{"sentences":[' + S0 + '],"sufficient":true}']]),
    "sufficient_type": (
        HEADER_ONLY,
        [
            [f'{{"sufficient":{value},"sentences":[' + S0 + TAIL]
            for value in ("1", '"true"', "null")
        ],
    ),
    "sentences_type": (
        HEADER_ONLY,
        [[f'{{"sufficient":true,"sentences":{value}}}'] for value in ("{}", "null", '"x"')],
    ),
    "dup_key_header": (HEADER_ONLY, [['{"sufficient":true,' + ANSWER[1:]]]),
    "missing_top_key": (
        HEADER_ONLY,
        [['{"sentences":[' + S0 + TAIL], ['{"sufficient":true}']],
    ),
    "non_json_whitespace": (
        HEADER_ONLY,
        [["{\u00a0" + ANSWER[1:]], [ANSWER.replace(":true", ":\x0ctrue")]],
    ),
    "plain_text": (HEADER_ONLY, [["The answer is Alpha."]]),
    "code_fence": (HEADER_ONLY, [["```json\n" + ANSWER + "\n```"]]),
    "empty_content": (HEADER_ONLY, [[""], []]),
    "over_cap": (HEADER_ONLY, [[_top('{"text":"' + "x" * 70_000 + '","citations":[]}')]]),
    "extra_key_sentence": (AFTER_ONE, _second("{" + BETA + ',"citations":[],"x":1}')),
    "extra_key_citation": (AFTER_ONE, _second(_cite('{"source":"S2","quote":"q","x":1}'))),
    "wrong_order_sentence": (AFTER_ONE, _second('{"citations":[],' + BETA + "}")),
    "wrong_order_citation": (AFTER_ONE, _second(_cite('{"quote":"q","source":"S2"}'))),
    "item_type": (AFTER_ONE, _second("null", '"Beta."')),
    "text_type": (
        AFTER_ONE,
        _second('{"text":1,"citations":[]}', '{"text":null,"citations":[]}'),
    ),
    "citations_type": (
        AFTER_ONE,
        _second("{" + BETA + ',"citations":null}', "{" + BETA + ',"citations":{}}'),
    ),
    "quote_type": (AFTER_ONE, _second(_cite('{"source":"S2","quote":null}'))),
    "source_outside_enum": (
        AFTER_ONE,
        _second(*(_cite(f'{{"source":{v},"quote":"q"}}') for v in ('"S7"', '"s1"', "1"))),
    ),
    "dup_key_sentence": (AFTER_ONE, _second('{"text":"x",' + BETA + ',"citations":[]}')),
    "dup_key_citation": (
        AFTER_ONE,
        _second(_cite('{"source":"S2","source":"S2","quote":"q"}')),
    ),
    "missing_key": (AFTER_ONE, _second("{" + BETA + "}", _cite('{"source":"S2"}'))),
    "bad_separator": (AFTER_ONE, [[HEAD + S0 + ",]}"], [HEAD + S0 + S1 + TAIL]]),
    "broken_second_sentence": (AFTER_ONE, _second("{" + BETA + ',"citations":[}]}')),
    "broken_then_good": (AFTER_ONE, _second("{" + BETA + ",oops}," + S1)),
    "unclosed_sentence": (AFTER_ONE, [[HEAD + S0 + ",{" + BETA + ',"citations":[']]),
    "lone_surrogate": (AFTER_ONE, _second('{"text":"\ud83d","citations":[]}')),
    "split_surrogate": (
        AFTER_ONE,
        [[HEAD + S0 + ',{"text":"\ud83d', '\ude00","citations":[]}' + TAIL]],
    ),
    "nul_char": (
        AFTER_ONE,
        _second(
            '{"text":"a\\u0000b","citations":[]}',
            _cite('{"source":"S2","quote":"a\\u0000b"}'),
        ),
    ),
    "deep_nesting": (AFTER_ONE, _second('{"text":' + "[" * 50_000)),
    "huge_number": (AFTER_ONE, _second('{"text":' + "1" * 5_000 + ',"citations":[]}')),
    "nan": (AFTER_ONE, _second('{"text":NaN,"citations":[]}')),
    "extra_key_top_last": (AFTER_TWO, [[BOTH + '],"extra":1}']]),
    "dup_key_top_tail": (AFTER_TWO, [[BOTH + '],"sufficient":true}']]),
    "trailing_data": (AFTER_TWO, [[ANSWER + "x"]]),
    "unclosed_document": (AFTER_TWO, [[ANSWER[:-1]]]),
}


@pytest.mark.parametrize("case", list(BREAKS))
async def test_schema_break_releases_nothing(case: str) -> None:
    expected, variants = BREAKS[case]
    for pieces in variants:
        assert await run_content(*pieces) == expected, str(pieces)[:200]
