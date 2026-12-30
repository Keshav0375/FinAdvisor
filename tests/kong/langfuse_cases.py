"""Cases of tests/kong/check_langfuse_tracer.sh, run inside the OpenAI stub container.

`python /tests/langfuse_cases.py <case> [args]`. Stdlib only. A failed expectation or any error
exits non-zero. All keys here are the demo values that the script gives Kong.
"""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import math
import sys
import time
import uuid
from datetime import datetime
from typing import Any

from http_cases import CAP, KEY, ROUTES, case_ready, check, one_record, post, stub  # noqa: F401

LANGFUSE_KEYS = b"demo-langfuse-public:demo-langfuse-secret"
MODELS = {
    "answer": "gpt-6.1-terra",
    "degrade": "gpt-6-luna",
    "aux": "gpt-6-luna",
    "offline": "gpt-6.2-sol",
    "embeddings": "text-embedding-3-small",
}
TENANT_HASH = "0123456789abcdef"
PROMPT_VERSION = "static_policy_v1"
PREFIX = "langfuse.observation."


def request_id(label: str) -> str:
    return f"{label}-{uuid.uuid4().hex}"


def chat(route: str, text: str = "hi", stream: bool = False, **extra: Any) -> bytes:
    values: dict[str, Any] = {
        "model": MODELS[route],
        "messages": [{"role": "user", "content": text}],
        **extra,
    }
    if stream:
        values.update(stream=True, stream_options={"include_usage": True})
    return json.dumps(values).encode()


def embed(text: str = "hi") -> bytes:
    return json.dumps({"model": MODELS["embeddings"], "input": text}).encode()


def call(
    route: str, data: bytes, rid: str, want: int = 200, **headers: str
) -> tuple[Any, bytes]:
    sent = {
        "X-FA-Request-Id": rid,
        **{k.replace("_", "-"): v for k, v in headers.items()},
    }
    got, reply_headers, reply = post(route, data, headers=sent)
    check(got == want, f"{route}: status {got}, not {want}: {reply[:200]!r}")
    return reply_headers, reply


def decoded(headers: Any, data: bytes) -> bytes:
    return gzip.decompress(data) if headers.get("Content-Encoding") == "gzip" else data


def direct(route: str, data: bytes) -> bytes:
    """What the stub itself sends for this body, its event framing included."""
    path = "/v1/embeddings" if route == "embeddings" else "/v1/chat/completions"
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=30)
    conn.request("POST", path, data)
    reply = conn.getresponse()
    return decoded(reply.headers, reply.read())


# The stub Langfuse.


def langfuse(method: str, path: str = "/__requests") -> Any:
    conn = http.client.HTTPConnection("langfuse-stub", 8091, timeout=30)
    conn.request(method, path)
    reply = conn.getresponse()
    check(reply.status == 200, f"langfuse stub {method} {path} gave {reply.status}")
    return json.loads(reply.read())


def otlp_body(record: dict[str, Any]) -> bytes:
    raw = base64.b64decode(record["body_b64"])
    return gzip.decompress(raw) if record["content-encoding"] == "gzip" else raw


def exported() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(span, the POST that carried it); attributes flattened to name -> value."""
    found = []
    for record in langfuse("GET")["requests"]:
        for resource in json.loads(otlp_body(record))["resourceSpans"]:
            for scope in resource["scopeSpans"]:
                for span in scope["spans"]:
                    attrs = {
                        a["key"]: next(iter(a["value"].values()))
                        for a in span["attributes"]
                    }
                    found.append(({**span, "attributes": attrs}, record))
    return found


def spans_of(rid: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    key = PREFIX + "metadata.request_id"
    return [item for item in exported() if item[0]["attributes"].get(key) == rid]


def wait_span(rid: str, limit_s: float = 15) -> None:
    deadline = time.monotonic() + limit_s
    while not spans_of(rid):
        check(
            time.monotonic() < deadline,
            f"no generation for {rid} within {limit_s:.0f} s",
        )
        time.sleep(0.2)


def only_span(rid: str) -> tuple[dict[str, Any], dict[str, Any]]:
    wait_span(rid)
    time.sleep(3)  # longer than the queue's coalescing delay of 1 s
    found = spans_of(rid)
    check(len(found) == 1, f"{len(found)} generations for {rid}, not 1")
    return found[0]


def json_attr(span: dict[str, Any], name: str) -> Any:
    value = span["attributes"].get(PREFIX + name)
    check(value is not None, f"{span['name']}: no {name}")
    return json.loads(value)


def expect_attrs(span: dict[str, Any], want: dict[str, str]) -> None:
    for name, value in want.items():
        got = span["attributes"].get(PREFIX + name)
        check(got == value, f"{span['name']}: {name} is {got!r}, not {value!r}")


def expect_cost(span: dict[str, Any], total: float) -> None:
    got = json_attr(span, "cost_details")["total"]
    check(
        math.isclose(got, total, rel_tol=1e-9),
        f"{span['name']}: cost {got}, not {total}",
    )


# The cases.


def case_generation_fields() -> None:
    langfuse("DELETE")
    trace, parent = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    rid = request_id("gen")
    call(
        "answer",
        chat("answer", stream=True),
        rid,
        X_FA_Prompt_Version=PROMPT_VERSION,
        X_FA_Tenant_Hash=TENANT_HASH,
        X_FA_Trace_Sample="1",
        traceparent=f"00-{trace}-{parent}-01",
        X_Stub_Cached="1000",
    )
    span, record = only_span(rid)
    check(len(exported()) == 1, f"{len(exported())} generations for one call")
    check(span["name"] == "llm.answer", f"span name {span['name']}")
    check(span["traceId"] == trace, "the trace id of traceparent is not used")
    check(
        span.get("parentSpanId") == parent,
        "the parent span id of traceparent is not used",
    )
    expect_attrs(
        span,
        {
            "type": "generation",
            "model.name": "gpt-6.1-terra",
            "metadata.route": "answer",
            "metadata.http_status": "200",
            "metadata.prompt_version": PROMPT_VERSION,
            "metadata.request_id": rid,
            "metadata.tenant_hash": TENANT_HASH,
        },
    )
    usage = json_attr(span, "usage_details")
    check(
        usage == {"input": 6351, "input_cached_tokens": 1000, "output": 2467},
        f"usage {usage}",
    )
    expect_cost(span, 0.018736)
    start_ms = int(span["startTimeUnixNano"]) // 10**6
    end_ms = int(span["endTimeUnixNano"]) // 10**6
    first = span["attributes"].get(PREFIX + "completion_start_time")
    check(first is not None, "no completion_start_time")
    first_ms = round(datetime.fromisoformat(first).timestamp() * 1000)
    check(
        first_ms >= start_ms, f"first chunk {start_ms - first_ms} ms before the start"
    )
    # The stub waits 0.5 s three times after its first event.
    check(
        end_ms - first_ms >= 1000,
        f"only {end_ms - first_ms} ms from first chunk to end",
    )
    for name in ("level", "status_message"):
        check(PREFIX + name not in span["attributes"], f"{name} on a 200")
    check(span.get("status", {}).get("code") != 2, "error status on a 200")
    check(
        record["path"] == "/api/public/otel/v1/traces", f"export path {record['path']}"
    )
    basic = "Basic " + base64.b64encode(LANGFUSE_KEYS).decode()
    check(record["authorization"] == basic, "the export is not Basic public:secret")
    check(record["content-type"] == "application/json", "export Content-Type")
    check(
        record["x-langfuse-ingestion-version"] == "4",
        "no x-langfuse-ingestion-version: 4",
    )
    banned = ("langfuse.trace.", "gen_ai.", PREFIX + "input", PREFIX + "output")
    for name in span["attributes"]:
        check(
            not name.startswith(banned) and name not in ("user.id", "session.id"),
            f"attribute {name} must not be sent",
        )

    rid = request_id("emb")
    call("embeddings", embed(), rid)
    span, _ = only_span(rid)
    check(len(exported()) == 2, f"{len(exported())} generations for two calls")
    check(span["name"] == "llm.embeddings", f"span name {span['name']}")
    check(
        len(span["traceId"]) == 32 and int(span["traceId"], 16) > 0, "no new trace id"
    )
    check(not span.get("parentSpanId"), "a parent span id without traceparent")
    expect_attrs(span, {"type": "generation", "model.name": "text-embedding-3-small"})
    usage = json_attr(span, "usage_details")
    check(usage == {"input": 7351}, f"embeddings usage {usage}")
    expect_cost(span, 0.00014702)

    rid = request_id("err")
    call("answer", chat("answer", fail=True), rid, want=500)
    span, _ = only_span(rid)
    expect_attrs(span, {"level": "ERROR", "status_message": "HTTP 500"})
    check(span.get("status", {}).get("code") == 2, "span status.code is not 2")
    for name in ("usage_details", "cost_details"):
        check(PREFIX + name not in span["attributes"], f"{name} on a failed call")


def case_cost_unknown() -> None:
    rid = request_id("unknown")
    # More cached tokens than prompt tokens: the cached count, and so the cost, is unknown.
    call("answer", chat("answer"), rid, X_Stub_Cached="9000")
    span, _ = only_span(rid)
    usage = json_attr(span, "usage_details")
    check(usage == {"input": 7351, "output": 2467}, f"usage {usage}")
    check(
        PREFIX + "cost_details" not in span["attributes"],
        "a cost with an unknown count",
    )


def stripped(route: str, data: bytes) -> None:
    stub("DELETE")
    # The key goes first: key-auth reads only the first 100 headers.
    sent = {"apikey": KEY}
    sent.update({f"X-Filler-{n}": "x" for n in range(150)})
    sent.update(
        {
            "X-FA-Request-Id": request_id("strip"),
            "X-FA-Prompt-Version": PROMPT_VERSION,
            "X-FA-Tenant-Hash": TENANT_HASH,
            "X-FA-Trace-Sample": "1",
            "X_FA_Under": "zq",
        }
    )
    got, headers, reply = post(route, data, key=None, headers=sent)
    check(got == 200, f"{route}: status {got}: {reply[:200]!r}")
    seen = one_record(route)["headers"]
    check("x-filler-149" in seen, f"{route}: the filler headers did not arrive")
    leaked = sorted(n for n in seen if n.startswith(("x-fa-", "x_fa_")))
    check(not leaked, f"{route}: the stub saw {leaked}")
    if route == "embeddings":
        reply = decoded(
            headers, reply
        )  # ai-proxy gzips again, so compare the decoded bytes
    want = direct(route, data)
    check(
        reply == want,
        f"{route}: the client got {len(reply)} bytes, the stub sends {len(want)}",
    )


def case_headers_stripped(keys: str) -> None:
    langfuse("DELETE")
    for route in ROUTES:
        if route == "embeddings":
            stripped(route, embed())
        else:
            stripped(route, chat(route))
            stripped(route, chat(route, stream=True))
    if keys == "unset":
        time.sleep(3)
        count = langfuse("GET")["connections"]
        check(count == 0, f"{count} connections to Langfuse without keys")


def case_sample_flag() -> None:
    rids = {}
    for label, value in (("off", "0"), ("on", "1"), ("absent", None)):
        stub("DELETE")
        rids[label] = request_id(label)
        headers = {} if value is None else {"X_FA_Trace_Sample": value}
        call("answer", chat("answer"), rids[label], **headers)
        seen = one_record("answer")["headers"]
        check(
            "x-fa-trace-sample" not in seen, f"{label}: the stub saw X-FA-Trace-Sample"
        )
    # Kong answers a chunked body over 1 MiB itself: no model call, so no generation.
    rids["too_large"] = request_id("too-large")
    got, _, _ = post(
        "answer",
        chat("answer", "a" * CAP),
        headers={"X-FA-Request-Id": rids["too_large"]},
        chunked=True,
    )
    check(got == 413, f"chunked body over the cap: status {got}")
    sentinel = request_id("sentinel")
    call("answer", chat("answer"), sentinel)
    only_span(sentinel)  # the queue is FIFO, so earlier calls have arrived too
    counts = {label: len(spans_of(rid)) for label, rid in rids.items()}
    check(
        counts == {"off": 0, "on": 1, "absent": 1, "too_large": 0},
        f"generations {counts}",
    )


def strings(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join([*value, *(strings(v) for v in value.values())])
    if isinstance(value, list):
        return " ".join(strings(v) for v in value)
    return str(value)


def case_no_text_exported(*markers: str) -> None:
    """Markers in halves: system, user, reply, embeddings input, upstream error."""
    sys_a, sys_b, user_a, user_b, reply_a, reply_b, emb_a, emb_b, err_a, err_b = markers
    langfuse("DELETE")
    messages = [
        {"role": "system", "content": sys_a + sys_b},
        {"role": "user", "content": user_a + user_b},
    ]
    reply_header = f"{reply_a},{reply_b}"
    rids = [request_id("text") for _ in range(4)]
    data = chat("answer", stream=True, messages=messages)
    _, streamed = call("answer", data, rids[0], X_Stub_Reply=reply_header)
    check(
        reply_a.encode() in streamed and reply_b.encode() in streamed,
        "no reply in the stream",
    )
    _, plain = call(
        "answer", chat("answer", messages=messages), rids[1], X_Stub_Reply=reply_header
    )
    check((reply_a + reply_b).encode() in plain, "no reply marker in the plain reply")
    call("embeddings", embed(emb_a + emb_b), rids[2])
    data = chat("answer", messages=messages, fail=True)
    _, failed = call("answer", data, rids[3], want=500, X_Stub_Reply=f"{err_a},{err_b}")
    check((err_a + err_b).encode() in failed, "no error marker in the 500 reply")
    for rid in rids:
        only_span(rid)
    for record in langfuse("GET")["requests"]:
        body = otlp_body(record)
        parsed = strings(json.loads(body))
        for marker in markers:
            check(
                marker.encode() not in body and marker not in parsed,
                f"{marker} was exported",
            )


def timed_calls(mode: str) -> list[str]:
    """Four chat calls, one streamed and one embeddings call; each fast, with the stub's own bytes.

    The streamed call is timed to its first chunk: the stub's own stream takes 1.5 s.
    """
    rids = []
    for route, stream in [("answer", False)] * 4 + [
        ("answer", True),
        ("embeddings", False),
    ]:
        data = embed() if route == "embeddings" else chat(route, stream=stream)
        want = direct(route, data)
        rids.append(request_id(mode))
        what = f"Langfuse {mode}: the {'streamed ' if stream else ''}{route}"
        start = time.monotonic()
        got, headers, reply = post(
            route, data, headers={"X-FA-Request-Id": rids[-1]}, stream=True
        )
        first = reply.read1() if stream else reply.read()
        took = time.monotonic() - start
        check(got == 200, f"{what} call gave status {got}")
        check(took < 1.0, f"{what} reply took {took:.3f} s")
        check(decoded(headers, first + reply.read()) == want, f"{what} reply changed")
    return rids


def case_langfuse_failure(where: str) -> None:
    if where == "closed":
        timed_calls("closed")
        return
    # The order matters: a 401 is final and empties the queue; hang and 500 are retried.
    for mode in ("ok", "401", "hang", "500"):
        langfuse("DELETE")
        langfuse("PUT", f"/__mode/{mode}")
        if mode in ("hang", "500"):
            # One call first, so that the timed calls overlap a failing export. In mode 500 its
            # POST waits behind the hang batch, which the queue drops after about 60 to 90 s.
            first = request_id(f"first-{mode}")
            call("answer", chat("answer"), first)
            wait_span(first, 15 if mode == "hang" else 150)
        rids = timed_calls(mode)
        if mode == "401":
            for rid in rids:
                only_span(rid)


def case_bad_host(want: str) -> None:
    langfuse("DELETE")
    stub("DELETE")
    data = json.dumps({"model": MODELS["answer"], "messages": []}).encode()
    call("answer", data, request_id("bad"), want=int(want), X_FA_Trace_Sample="1")
    if want == "200":
        seen = one_record("answer")["headers"]
        leaked = sorted(n for n in seen if n.startswith("x-fa-"))
        check(not leaked, f"the stub saw {leaked}")
    time.sleep(3)
    count = langfuse("GET")["connections"]
    check(count == 0, f"{count} connections to Langfuse with a bad host")


if __name__ == "__main__":
    cases = {
        name: value for name, value in globals().items() if name.startswith("case_")
    }
    if len(sys.argv) < 2 or sys.argv[1] not in cases:
        sys.exit(f"usage: langfuse_cases.py <{'|'.join(cases)}> [args]")
    cases[sys.argv[1]](*sys.argv[2:])
