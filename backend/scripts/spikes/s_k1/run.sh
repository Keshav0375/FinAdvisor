#!/usr/bin/env bash
# Spike S-K1 (E2-T1): can Kong OSS 3.9.5 without a licence carry every model call?
# Starts Kong and a stub OpenAI upstream and prints one PASS or FAIL line per question, then
# detail lines on two fallbacks for the chat routes (kong-fallback.yml).
# Exit 0: all checks ran, whatever the results. Exit 2: a check could not run.
# Needs docker, curl and python3; no OpenAI key. Run from any directory.
# Knob: S_K1_KONG_IMAGE (default kong:3.9.5).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${S_K1_KONG_IMAGE:-kong:3.9.5}"
PY_IMAGE="python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14"
NET="fa-s-k1-$$-net"
STUB="fa-s-k1-$$-stub"
KONG="fa-s-k1-$$-kong"
TMP=""
CONTAINER_CMD=""
# The exit status comes from this flag, never from $?: bash 3.2 reports 0 to the trap when the
# script dies on an unbound variable.
COMPLETED=0

cleanup() {
  docker rm -f "$KONG" >/dev/null 2>&1 || true
  docker rm -f "$STUB" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  [ -n "$TMP" ] && rm -r "$TMP" || true
  [ "$COMPLETED" = 1 ] && exit 0
  exit 2
}
trap cleanup EXIT
trap 'exit 2' HUP INT TERM

could_not_run() {
  echo "could not run: $*" >&2
  exit 2
}

TMP="$(mktemp -d)"
RANDOM_PART="$(od -An -N12 -tx1 /dev/urandom | tr -d ' \n')"
export S_K1_AUTH_HEADER="Bearer demo-$RANDOM_PART"

docker image inspect "$IMAGE" >/dev/null 2>&1 || docker pull -q "$IMAGE" >/dev/null ||
  could_not_run "cannot pull $IMAGE"

# The defaults variant: no upstream_url, no body limit, default response buffering.
sed -E '/(upstream_url|max_request_body_size|response_buffering):/d' "$HERE/kong.yml" \
  >"$TMP/defaults.yml"
for key in upstream_url max_request_body_size response_buffering; do
  [ "$(grep -c "$key:" "$HERE/kong.yml")" = 2 ] && ! grep -q "$key:" "$TMP/defaults.yml" ||
    could_not_run "expected to remove 2 '$key' lines from kong.yml"
done
chmod 644 "$TMP/defaults.yml"

docker network create --label fa.spike=s-k1 "$NET" >/dev/null
docker run -d --name "$STUB" --label fa.spike=s-k1 --network "$NET" \
  --network-alias openai-stub --network-alias api.openai.com -p 127.0.0.1::8080 \
  -v "$HERE/stub_openai.py:/stub_openai.py:ro" "$PY_IMAGE" python -u /stub_openai.py >/dev/null
STUB_ADDR="$(docker port "$STUB" 8080/tcp | head -n 1)"
for _ in $(seq 1 60); do
  curl -fs -o /dev/null --max-time 2 "http://$STUB_ADDR/__requests" && break
  sleep 0.5
done
curl -fs -o /dev/null --max-time 2 "http://$STUB_ADDR/__requests" || {
  docker logs "$STUB" >&2
  could_not_run "the stub did not start"
}

# start_kong <config file> [docker run args]; sets PROXY_ADDR. CONTAINER_CMD replaces the
# image command.
start_kong() {
  local config="$1" status=""
  shift
  docker run -d --name "$KONG" --label fa.spike=s-k1 --network "$NET" \
    -p 127.0.0.1::8000 -p 127.0.0.1::8100 \
    -v "$HERE/plugins:/opt/s-k1:ro" -v "$config:/opt/kong.yml:ro" \
    -e KONG_DATABASE=off -e KONG_DECLARATIVE_CONFIG=/opt/kong.yml \
    -e KONG_PLUGINS=bundled,s-k1-hello -e 'KONG_LUA_PACKAGE_PATH=/opt/s-k1/?.lua;;' \
    -e KONG_STATUS_LISTEN=0.0.0.0:8100 -e KONG_PROXY_ERROR_LOG=/dev/stderr \
    -e S_K1_AUTH_HEADER "$@" "$IMAGE" ${CONTAINER_CMD:+sh -c "$CONTAINER_CMD"} >/dev/null
  for _ in $(seq 1 120); do
    [ "$(docker inspect -f '{{.State.Running}}' "$KONG")" = true ] || break
    status="$(docker port "$KONG" 8100/tcp | head -n 1)" || break
    if curl -fs -o /dev/null --max-time 2 "http://$status/status/ready"; then
      PROXY_ADDR="$(docker port "$KONG" 8000/tcp | head -n 1)"
      return 0
    fi
    sleep 0.5
  done
  docker logs "$KONG" >&2
  could_not_run "Kong did not get ready"
}

cat >"$TMP/checks.py" <<'PY'
"""The checks of spike S-K1. argv: phase, proxy address, stub address, Kong container, temp dir,
main config. A false assertion is FAIL; an exception means the check could not run."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections import Counter

PHASE, PROXY, STUB, KONG, TMP, MAIN_CONFIG = sys.argv[1:7]
AUTH = os.environ["S_K1_AUTH_HEADER"]
CLIENT_AUTH = "Bearer " + "not-the-key"  # what the caller sends; Kong must replace it
CHAT = "/llm/answer"
EMBED = "/llm/embeddings"
D4_CHAT = "/llm/d4"  # kong-fallback.yml
PRESERVE_CHAT = "/llm/preserve-chat"  # kong-fallback.yml
VAULT_REF = "{vault://env/s-k1-auth-header}"
CHAT_MODEL = "gpt-6.1-terra"
EMBED_MODEL = "text-embedding-3-small"
EMBED_BODY = {"model": EMBED_MODEL, "input": "one passage", "dimensions": 1024}
# Expected values are written here, not read from the stub file.
ROW1_EVENTS = 4
GAP_S = 0.5
NEED_S = 0.8 * (ROW1_EVENTS - 1) * GAP_S
ROW2_REQUESTS = 8  # Kong's key order differs per call, so one request can pass by luck
SPLITS = (("whole usage line", None), ("split usage line", {"X-Stub-Split": "1"}))
RATE_LIMITS = {
    "x-ratelimit-limit-requests": "5003",
    "x-ratelimit-limit-tokens": "800009",
    "x-ratelimit-remaining-requests": "4997",
    "x-ratelimit-remaining-tokens": "799993",
    "x-ratelimit-reset-requests": "13ms",
    "x-ratelimit-reset-tokens": "7s",
}
CACHE_WRITE_STREAM = 5813
CACHE_WRITE_JSON = 6199
USAGE_LOG = re.compile(
    r"s-k1 usage prompt_tokens=7351 completion_tokens=2467 cache_write_tokens=5813(?!\d)"
)
SIZES = (4096, 8193, 10241, 12288, 16384, 20480, 1100000)
EDGE_SIZES = (10000, 10241, 10800, 11500)
EDGE_TRIES = 5
MIB = 1048576
LARGE = 1500000
CACHE_PATH = ("usage", "prompt_tokens_details", "cache_write_tokens")
MISSING = object()


def dig(obj, *path):
    for key in path:
        try:
            obj = obj[key]
        except (KeyError, IndexError, TypeError):
            return MISSING
    return obj


def as_json(raw):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return MISSING


def canon(obj):
    return json.dumps(obj, sort_keys=True)


def same(got, sent):
    return got is not MISSING and canon(got) == canon(sent)


def ordered_format(raw):
    """`response_format` as nested (key, value) lists, so that == sees the key order."""
    try:
        return dict(json.loads(raw, object_pairs_hook=list))["response_format"]
    except (ValueError, TypeError, KeyError):
        return MISSING


def show(value):
    return "missing" if value is MISSING else json.dumps(value)


def yes(flag):
    return "yes" if flag else "no"


def stub(method):
    conn = http.client.HTTPConnection(STUB, timeout=30)
    conn.request(method, "/__requests")
    response = conn.getresponse()
    data = response.read()
    conn.close()
    if response.status != 200:
        raise RuntimeError("stub /__requests answered %s" % response.status)
    return json.loads(data)


class Reply:
    """What the caller got, and what the stub received for this one call."""


def send(path, data, headers=None, chunked=False):
    if not isinstance(data, bytes):
        data = json.dumps(data).encode()
    stub("DELETE")
    head = {"Content-Type": "application/json", "Authorization": CLIENT_AUTH}
    head.update(headers or {})
    body = data
    if chunked:
        body = (data[i : i + 65536] for i in range(0, len(data), 65536))
    conn = http.client.HTTPConnection(PROXY, timeout=90)
    conn.request("POST", path, body=body, headers=head)
    response = conn.getresponse()
    reply = Reply()
    reply.status, reply.headers, reply.events, lines = response.status, response.headers, [], []
    for line in iter(response.readline, b""):
        if line.startswith(b"data:"):
            payload = line[5:].rstrip(b"\r\n").decode()
            reply.events.append((time.monotonic(), payload[1:] if payload[:1] == " " else payload))
        lines.append(line)
    conn.close()
    reply.raw = b"".join(lines)
    reply.payloads = [payload for _, payload in reply.events]
    records = stub("GET")
    reply.rec = records[-1] if records else None
    reply.got_raw = base64.b64decode(reply.rec["body_b64"]) if reply.rec else None
    reply.got = as_json(reply.got_raw)
    return reply


def error_of(reply):
    message = dig(as_json(reply.raw), "error", "message")
    if message is MISSING:
        message = reply.raw[:200].decode(errors="replace")
    return message


def answer_body():
    """The answer call of arch 12.4, with a short policy and passage."""
    quote = {
        "type": "object",
        "additionalProperties": False,
        "required": ["source", "quote"],
        "properties": {
            "source": {"type": "string", "enum": ["S1", "S2", "S3", "S4", "S5", "S6"]},
            "quote": {"type": "string"},
        },
    }
    sentence = {
        "type": "object",
        "additionalProperties": False,
        "required": ["text", "citations"],
        "properties": {"text": {"type": "string"}, "citations": {"type": "array", "items": quote}},
    }
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["sufficient", "sentences"],
        "properties": {
            "sufficient": {"type": "boolean"},
            "sentences": {"type": "array", "items": sentence},
        },
    }
    body = {
        "model": CHAT_MODEL,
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
                    {"type": "text", "text": "Answer only from the sources."},
                    {"type": "text", "text": "Cite every claim with an exact quote."},
                ],
            },
            {"role": "user", "content": "S1: a passage. The question? (as_of=2026-01-01)"},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "cited_answer", "strict": True, "schema": schema},
        },
    }
    body["messages"][0]["content"][-1]["prompt_cache_breakpoint"] = {"mode": "explicit"}  # row10-breakpoint
    return body


def plain_body():
    body = answer_body()
    body["stream"] = False
    del body["stream_options"]
    return body


def usage_events(reply):
    events = [as_json(payload) for payload in reply.payloads]
    return [event for event in events if isinstance(dig(event, "usage"), dict)]


def spread(reply):
    return reply.events[-1][0] - reply.events[0][0] if reply.events else 0.0


def sse_check():
    reply = send(CHAT, answer_body())
    ok = (
        reply.status == 200
        and reply.rec is not None
        and len(reply.events) >= ROW1_EVENTS
        and spread(reply) >= NEED_S
    )
    detail = "status=%s data_lines=%d first_to_last=%.2fs needed>=%.2fs stream_bytes=%d" % (
        reply.status, len(reply.events), spread(reply), NEED_S, len(reply.raw))
    return ok, detail


def row_01():
    ok, detail = sse_check()
    saved = SAVED.get("row1", "not measured")
    return ok, ["response_buffering false: " + detail, "default response_buffering: " + saved]


def row_02():
    body = answer_body()
    sent_order = ordered_format(json.dumps(body))
    replies = [send(CHAT, body) for _ in range(ROW2_REQUESTS)]
    status_ok = sum(r.status == 200 for r in replies)
    field = all(same(dig(r.got, "response_format"), body["response_format"]) for r in replies)
    whole = all(same(r.got, body) for r in replies)
    differ = sorted({
        key
        for r in replies
        for key in set(r.got if isinstance(r.got, dict) else {}) | set(body)
        if not same(dig(r.got, key), body.get(key, MISSING))
    })
    ordered = sum(ordered_format(r.got_raw) == sent_order for r in replies)
    first = 0
    for r in replies:
        properties = dig(r.got, "response_format", "json_schema", "schema", "properties")
        first += isinstance(properties, dict) and list(properties)[:1] == ["sufficient"]
    control = send(CHAT, dict(answer_body(), top_k=5))
    dropped = isinstance(control.got, dict) and "top_k" not in control.got
    ok = status_ok == ROW2_REQUESTS and field and whole and ordered == ROW2_REQUESTS and dropped
    return ok, [
        "status=200 on %d of %d equal requests; response_format values equal: %s; whole body "
        "values equal: %s; keys that differ: %s" % (
            status_ok, ROW2_REQUESTS, yes(field), yes(whole), ", ".join(differ) or "none"),
        "response_format key order at the stub as sent: %d of %d requests" % (
            ordered, ROW2_REQUESTS),
        "schema properties at the stub with sufficient first: %d of %d requests" % (
            first, ROW2_REQUESTS),
        "control: top_k sent to the chat route was removed before the stub: %s" % yes(dropped),
    ]


def row_03():
    ok, details = True, []
    for effort in ("none", "low"):
        reply = send(CHAT, dict(answer_body(), reasoning_effort=effort))
        got = dig(reply.got, "reasoning_effort")
        ok = ok and reply.status == 200 and got == effort
        details.append("sent %s, stub got %s, status=%s" % (effort, show(got), reply.status))
    return ok, details


def row_04():
    ok, details = True, []
    for name, headers in SPLITS:
        reply = send(CHAT, answer_body(), headers)
        options = dig(reply.got, "stream_options")
        sent = reply.rec["sent"] if reply.rec else []
        usage = usage_events(reply)
        equal = bool(sent) and reply.payloads == sent
        once = len(usage) == 1 and dig(usage[0], "choices") == []
        done = reply.payloads[-1:] == ["[DONE]"]
        ok = (ok and reply.status == 200 and options == {"include_usage": True}
              and equal and once and done)
        details.append(
            "%s: status=%s stream_options=%s; data payloads equal the stub's: %s (%d of %d); "
            "usage chunk once: %s; [DONE] last: %s; blank line after data: [DONE]: %s" % (
                name, reply.status, show(options), yes(equal), len(reply.payloads), len(sent),
                yes(once), yes(done), yes(reply.raw.endswith(b"data: [DONE]\n\n"))))
    return ok, details


def row_05():
    reply = send(CHAT, answer_body())
    got = dig(reply.got, "store")
    return reply.status == 200 and got is False, [
        "status=%s stub got store=%s" % (reply.status, show(got))]


def row_06():
    # Odd spacing and key order on purpose: the bytes must arrive as sent.
    raw = (b'{ "input" :  "raw bytes",\n\t"dimensions": 1024 ,'
           b'"model":"text-embedding-3-small",  "zz_unknown": {"b":2,"a":1} }')
    reply = send(EMBED, raw)
    rec = reply.rec or {}
    path = "%s %s" % (rec.get("method"), rec.get("path"))
    equal = reply.got_raw == raw
    key = dig(rec, "headers", "authorization") == AUTH
    ok = reply.status == 200 and path == "POST /v1/embeddings" and equal and key
    return ok, [
        "no upstream_url: status=%s stub got %s; bytes equal: %s; key added by Kong: %s" % (
            reply.status, path if reply.rec else "nothing", yes(equal), yes(key))]


def sized(body, pad_into, size):
    """A valid JSON body of exactly `size` bytes; pad_into(body, text) places the padding."""
    pad_into(body, "")
    text = "a" * (size - len(json.dumps(body)))
    pad_into(body, text)
    data = json.dumps(body).encode()
    assert len(data) == size
    return data, text


def chat_sized(size, model=CHAT_MODEL):
    body = {"model": model, "messages": [{"role": "user", "content": ""}]}
    return sized(body, lambda b, t: b["messages"][0].update(content=t), size)


def try_chat_size(size, chunked=False):
    data, text = chat_sized(size)
    reply = send(CHAT, data, chunked=chunked)
    whole = dig(reply.got, "messages", 0, "content") == text
    passed = reply.status == 200 and reply.rec is not None and whole
    line = "status=%s stub_received=%s whole=%s" % (
        reply.status, yes(reply.rec is not None), yes(whole))
    if reply.status != 200:
        line += " message=%s" % json.dumps(error_of(reply))
    return passed, "%d bytes%s: %s" % (size, " chunked" if chunked else "", line)


def raw_post(data, headers_first):
    """POST on one socket, headers and body in one write or the headers first; the status."""
    head = (
        "POST %s HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\n"
        "Content-Length: %d\r\nConnection: close\r\n\r\n" % (CHAT, PROXY, len(data))
    ).encode()
    host, port = PROXY.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=90) as sock:
        if headers_first:
            sock.sendall(head)
            time.sleep(0.2)
            sock.sendall(data)
        else:
            sock.sendall(head + data)
        response = http.client.HTTPResponse(sock, method="POST")
        response.begin()
        response.read()
        return response.status


def large_embed(model):
    body = {"model": model, "input": ""}
    data, _ = sized(body, lambda b, t: b.update(input=t), LARGE)
    return send(EMBED, data)


def seen_model(reply):
    return show(dig(reply.got, "model")) if reply.rec else "stub not called"


def row_07():
    at_limit, line = try_chat_size(MIB)
    details = list(SAVED.get("row7", ["defaults not measured"]))
    details.append("with 1 MB limit and 1 MB buffer, " + line)
    for size, chunked in ((MIB + 1, False), (1310000, False), (1330000, False), (LARGE, False),
                          (MIB + 1, True)):
        details.append("with 1 MB limit and 1 MB buffer, " + try_chat_size(size, chunked)[1])
    reply = large_embed(EMBED_MODEL)
    got = len(reply.got_raw) if reply.got_raw is not None else 0
    details.append("preserve %d bytes: status=%s stub_received=%s (%d bytes)" % (
        LARGE, reply.status, yes(reply.rec is not None), got))
    return SAVED.get("small_ok") is True and at_limit, details


def kong_log():
    done = subprocess.run(["docker", "logs", KONG], capture_output=True, check=True)
    return (done.stdout + done.stderr).decode(errors="replace")


def logged_stream(route, headers=None):
    """One streamed answer call: the reply, the usage lines s-k1-hello added, and the last one."""
    time.sleep(1)  # let the lines of earlier streams arrive
    before = len(USAGE_LOG.findall(kong_log()))
    reply = send(route, answer_body(), headers)
    for _ in range(10):
        time.sleep(0.5)
        if len(USAGE_LOG.findall(kong_log())) > before:
            break
    time.sleep(0.5)
    found = USAGE_LOG.findall(kong_log())
    return reply, len(found) - before, found[-1] if found else "none"


def row_08(sse_ok):
    ok, details = sse_ok, []
    for name, headers in SPLITS:
        reply, new, last = logged_stream(CHAT, headers)
        ok = ok and reply.status == 200 and reply.rec is not None and new == 1
        details.append("%s: Kong log lines for this one stream: %d (%s)" % (name, new, last))
    errors = [x for x in kong_log().splitlines() if "s-k1-hello" in x and "[error]" in x]
    details.append("plugin [error] lines: %d; row 1 on the same route with the plugin on: %s" % (
        len(errors), "PASS" if sse_ok else "FAIL"))
    return ok, details


def wrong_limits(reply):
    return [
        "%s=%s" % (header, reply.headers.get(header, "missing"))
        for header, value in RATE_LIMITS.items()
        if reply.headers.get(header) != value
    ]


def row_09():
    ok, details = True, []
    for name, body in (("streamed", answer_body()), ("non-streamed", plain_body())):
        reply = send(CHAT, body)
        wrong = wrong_limits(reply)
        ok = ok and reply.status == 200 and reply.rec is not None and not wrong
        details.append("%s: status=%s %d of 6 headers as sent%s" % (
            name, reply.status, 6 - len(wrong), "; " + ", ".join(wrong) if wrong else ""))
    return ok, details


def row_10():
    reply = send(CHAT, answer_body())
    options = dig(reply.got, "prompt_cache_options")
    content = dig(reply.got, "messages", 0, "content")
    mark = dig(content, -1, "prompt_cache_breakpoint")
    parts = len(content) if isinstance(content, list) else 0
    explicit = {"mode": "explicit"}
    ok = reply.status == 200 and options == explicit and mark == explicit and parts >= 2
    return ok, [
        "status=%s prompt_cache_options=%s" % (reply.status, show(options)),
        "prompt_cache_breakpoint on the last of %d system content parts=%s" % (parts, show(mark)),
    ]


def row_11():
    stream = send(CHAT, answer_body())
    usage = usage_events(stream)
    streamed = dig(usage, 0, *CACHE_PATH)
    plain = send(CHAT, plain_body())
    single = dig(as_json(plain.raw), *CACHE_PATH)
    model = plain.headers.get("X-Kong-LLM-Model")
    ok = (stream.status == 200 and plain.status == 200 and plain.rec is not None
          and streamed == CACHE_WRITE_STREAM and single == CACHE_WRITE_JSON and model is not None)
    return ok, [
        "streamed: status=%s cache_write_tokens=%s (stub %d)" % (
            stream.status, show(streamed), CACHE_WRITE_STREAM),
        "non-streamed: status=%s cache_write_tokens=%s (stub %d); X-Kong-LLM-Model=%s" % (
            plain.status, show(single), CACHE_WRITE_JSON, model),
    ]


def row_12():
    ok, details = True, []
    for route, body, want in ((CHAT, answer_body(), "/v1/chat/completions"),
                              (EMBED, EMBED_BODY, "/v1/embeddings")):
        reply = send(route, body)
        got = reply.rec["path"] if reply.rec else "nothing"
        ok = ok and reply.status == 200 and got == want
        details.append("%s: status=%s stub got %s" % (route, reply.status, got))
    return ok, details


def row_13():
    ok, details = True, []
    for route, body in ((CHAT, answer_body()), (EMBED, EMBED_BODY)):
        reply = send(route, body)
        key = dig(reply.rec, "headers", "authorization") == AUTH
        ok = ok and reply.status == 200 and key
        details.append("%s: status=%s stub saw the run's vault value: %s" % (
            route, reply.status, yes(key)))
    for name, file in (("kong.yml", MAIN_CONFIG), ("defaults variant", TMP + "/defaults.yml")):
        with open(file, encoding="utf-8") as handle:
            text = handle.read()
        reference = VAULT_REF in text
        leaked = AUTH.split()[-1] in text
        ok = ok and reference and not leaked
        details.append("%s: holds the vault reference: %s; holds the value: %s" % (
            name, yes(reference), yes(leaked)))
    return ok, details


def row_14():
    ok, details = True, []
    chat = {"messages": [{"role": "user", "content": "hi"}]}
    embed = {"input": "hi"}
    # route, case, body, expected status, expected model at the stub, expected error message
    cases = (
        (CHAT, "absent", chat, 200, CHAT_MODEL, None),
        (CHAT, "different", dict(chat, model="gpt-6-luna"), 400, None, CHAT_MODEL),
        (EMBED, "absent", embed, 200, MISSING, None),
        (EMBED, "different", dict(embed, model="text-embedding-3-large"), 400, None, EMBED_MODEL),
    )
    for route, case, body, status, model, configured in cases:
        reply = send(route, body)
        seen = dig(reply.got, "model") if reply.rec else None
        if configured:
            want = "cannot use own model - must be: " + configured
            good = reply.status == status and reply.rec is None and want in str(error_of(reply))
        else:
            good = reply.status == status and reply.rec is not None and seen == model
        ok = ok and good
        route_type = "chat" if route == CHAT else "preserve"
        details.append("%s, model %s: status=%s stub model=%s body=%s" % (
            route_type, case, reply.status,
            show(seen) if reply.rec else "stub not called",
            reply.raw[:160].decode(errors="replace").strip()))
    reply = large_embed("text-embedding-3-large")
    details.append("preserve, model different, %d bytes: status=%s stub model=%s" % (
        LARGE, reply.status, seen_model(reply)))
    return ok, details


def routes_loaded(*routes):
    for route in routes:
        reply = send(route, {"probe": 1})
        if reply.status == 404 and b"no Route matched" in reply.raw:
            sys.exit("Kong has no route %s" % route)


def defaults_phase():
    # Without upstream_url Kong calls api.openai.com:OPENAI_TEST_PORT, which is the stub here.
    routes_loaded(CHAT, EMBED)
    reached = send(EMBED, EMBED_BODY).rec or send(CHAT, answer_body()).rec
    if not reached:
        sys.exit("no call reached the stub as api.openai.com: the test hook did not work")
    grep = subprocess.run(
        ["docker", "exec", KONG, "grep", "-A4", "max_request_body_size",
         "/usr/local/share/lua/5.1/kong/plugins/ai-proxy/schema.lua"],
        capture_output=True, text=True, check=False)
    schema = " ".join(grep.stdout.split()) or "not found"
    row7 = ["schema default in the container: " + schema]
    results = []
    for size in SIZES:
        passed, line = try_chat_size(size)
        results.append(passed)
        row7.append("no setting, " + line)
    for size in EDGE_SIZES:
        data, _ = chat_sized(size)
        seen = []
        for headers_first in (False, True):
            count = Counter(raw_post(data, headers_first) for _ in range(EDGE_TRIES))
            seen.append(", ".join("%s x%d" % pair for pair in sorted(count.items())))
        row7.append("no setting, %d bytes, %d tries each: headers and body in one write: status "
                    "%s; headers first: status %s" % (size, EDGE_TRIES, *seen))
    saved = {
        "row1": sse_check()[1],
        "row6": row_06(),
        "row7": row7,
        "small_ok": results[0],
    }
    with open(TMP + "/defaults.json", "w", encoding="utf-8") as handle:
        json.dump(saved, handle)


QUESTIONS = [
    "`ai-proxy` chat SSE is not buffered",
    "`response_format` passes through",
    "`reasoning_effort` passes through",
    "`stream_options` passes through, and the `usage` chunk comes back",
    "`store: false` passes through",
    "`route_type: preserve` with `upstream_path: /v1/embeddings` works",
    "`ai-proxy` body size default",
    "The custom plugin loads (`KONG_PLUGINS=bundled,s-k1-hello`) and reads `usage` "
    "from a stream in `body_filter`",
    "`x-ratelimit-*` response headers (requests and tokens) come back to the caller",
    "`prompt_cache_options` and `prompt_cache_breakpoint` pass through",
    "`cache_write_tokens` comes back in `usage`",
    "`upstream_url` (the `OPENAI_UPSTREAM_URL` test stub) redirects the `openai` provider, "
    "chat and `preserve`",
    "The provider auth header can come from an env vault reference "
    "(`{vault://env/...}` holding `Bearer <key>`)",
    "What `ai-proxy` does when the body's `model` is absent or differs, per route type",
]


def main_phase():
    routes_loaded(CHAT, EMBED)
    first = row_01()
    results = [
        first, row_02(), row_03(), row_04(), row_05(),
        SAVED.get("row6", (False, ["not measured"])),
        row_07(), row_08(first[0]), row_09(), row_10(), row_11(), row_12(), row_13(), row_14(),
    ]
    for question, (ok, details) in zip(QUESTIONS, results):
        print("%s %s" % ("PASS" if ok else "FAIL", question))
        for line in details:
            print("  detail: " + line)


def fallback_lines(route, key_storage):
    """One chat fallback of the third start. Detail only: no row depends on it."""
    stream, used, _ = logged_stream(route)
    _, used_split, _ = logged_stream(route, SPLITS[1][1])
    plain = send(route, plain_body())
    large_data, _ = sized(answer_body(), lambda b, t: b["messages"][1].update(content=t), LARGE)
    large = send(route, large_data)
    sent = stream.rec["sent"] if stream.rec else []
    usage = usage_events(stream)
    keyed = all(dig(r.rec, "headers", "authorization") == AUTH for r in (stream, plain))
    lines = [
        "status: streamed %s, non-streamed %s" % (stream.status, plain.status),
        "raw body bytes equal at the stub: streamed %s, non-streamed %s" % (
            yes(stream.got_raw == json.dumps(answer_body()).encode()),
            yes(plain.got_raw == json.dumps(plain_body()).encode())),
        "SSE first_to_last=%.2fs needed>=%.2fs unbuffered: %s" % (
            spread(stream), NEED_S, yes(spread(stream) >= NEED_S)),
        "streamed %d byte body: status=%s data_lines=%d SSE first_to_last=%.2fs unbuffered: %s; "
        "raw body bytes equal at the stub: %s" % (
            LARGE, large.status, len(large.events), spread(large), yes(spread(large) >= NEED_S),
            yes(large.got_raw == large_data)),
        "data payloads equal the stub's: %s (%d of %d); usage chunk back once: %s" % (
            yes(bool(sent) and stream.payloads == sent), len(stream.payloads), len(sent),
            yes(len(usage) == 1 and dig(usage[0], "choices") == [])),
        "s-k1-hello usage log lines per stream: %d with the whole usage line, %d with it cut in "
        "two by the stub" % (used, used_split),
        "x-ratelimit headers as sent: streamed %d of 6, non-streamed %d of 6" % (
            6 - len(wrong_limits(stream)), 6 - len(wrong_limits(plain))),
        "cache_write_tokens: streamed %s (stub %d), non-streamed %s (stub %d)" % (
            show(dig(usage, 0, *CACHE_PATH)), CACHE_WRITE_STREAM,
            show(dig(as_json(plain.raw), *CACHE_PATH)), CACHE_WRITE_JSON),
        "the stub got the run's key in place of the caller's header: %s; %s" % (
            yes(keyed), key_storage),
    ]
    hi = {"messages": [{"role": "user", "content": "hi"}]}
    for case, body in (
        ("no model", hi),
        ("model gpt-6-luna", dict(hi, model="gpt-6-luna")),
        ("model gpt-6-luna, %d bytes" % LARGE, chat_sized(LARGE, "gpt-6-luna")[0]),
    ):
        reply = send(route, body)
        line = "%s: status=%s stub model=%s" % (case, reply.status, seen_model(reply))
        if reply.status != 200:
            line += " message=%s" % json.dumps(error_of(reply))
        lines.append(line)
    return lines


def fallback_phase():
    routes_loaded(D4_CHAT, PRESERVE_CHAT)
    rendered = subprocess.run(
        ["docker", "exec", KONG, "cat", "/tmp/kong.yml"], capture_output=True, text=True, check=True
    ).stdout
    template_file = os.path.join(os.path.dirname(MAIN_CONFIG), "kong-fallback.yml")
    with open(template_file, encoding="utf-8") as handle:
        template = handle.read()
    value = AUTH.split()[-1]
    fallbacks = (
        ("(a)", D4_CHAT, "the config file in git holds the value: %s; the rendered /tmp/kong.yml "
         "in the container holds it in clear text: %s" % (
             yes(value in template), yes(value in rendered))),
        ("(b)", PRESERVE_CHAT, "header_value in the rendered config is the vault reference, not "
         "the value: %s" % yes(re.findall(r'header_value: "(.*)"', rendered) == [VAULT_REF])),
    )
    print("chat route fallbacks, third Kong start (detail only, they decide no row):")
    print("  detail: (a) is D4, a plain service with request-transformer on %s; (b) is ai-proxy "
          "with route_type preserve and the vault key on %s" % (D4_CHAT, PRESERVE_CHAT))
    for tag, route, key_storage in fallbacks:
        for line in fallback_lines(route, key_storage):
            print("  detail: %s %s" % (tag, line))


SAVED = {}
if PHASE == "defaults":
    defaults_phase()
elif PHASE == "fallback":
    fallback_phase()
else:
    with open(TMP + "/defaults.json", encoding="utf-8") as saved_file:
        SAVED = json.load(saved_file)
    main_phase()
PY

run_checks() {
  python3 -I "$TMP/checks.py" "$1" "$PROXY_ADDR" "$STUB_ADDR" "$KONG" "$TMP" "$HERE/kong.yml" ||
    could_not_run "the $1 checks did not finish"
}

echo "image: $IMAGE $(docker image inspect --format '{{join .RepoDigests " "}}' "$IMAGE")"

start_kong "$TMP/defaults.yml" -e OPENAI_TEST_PORT=8080
run_checks defaults
docker rm -f "$KONG" >/dev/null

start_kong "$HERE/kong.yml" -e KONG_NGINX_HTTP_CLIENT_BODY_BUFFER_SIZE=1m
run_checks main
docker rm -f "$KONG" >/dev/null

# The chat route fallbacks. request-transformer cannot read the vault, so the container writes the
# key into its own copy of the config at start (D4).
# shellcheck disable=SC2016  # the variable expands in the container
CONTAINER_CMD='sed "s|__S_K1_AUTH_HEADER__|$S_K1_AUTH_HEADER|" /opt/kong.yml >/tmp/kong.yml &&
  KONG_DECLARATIVE_CONFIG=/tmp/kong.yml exec /docker-entrypoint.sh kong docker-start'
start_kong "$HERE/kong-fallback.yml" -e KONG_NGINX_HTTP_CLIENT_BODY_BUFFER_SIZE=1m
run_checks fallback

COMPLETED=1
