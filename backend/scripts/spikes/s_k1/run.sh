#!/usr/bin/env bash
# Spike S-K1 (E2-T1): can Kong OSS 3.9.5 without a licence carry every model call?
# Starts Kong and a stub OpenAI upstream and prints one PASS or FAIL line per question.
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
trap 'exit 2' INT TERM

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

# start_kong <config file> [docker run args]; sets PROXY_ADDR.
start_kong() {
  local config="$1" status=""
  shift
  docker run -d --name "$KONG" --label fa.spike=s-k1 --network "$NET" \
    -p 127.0.0.1::8000 -p 127.0.0.1::8100 \
    -v "$HERE/plugins:/opt/s-k1:ro" -v "$config:/opt/kong.yml:ro" \
    -e KONG_DATABASE=off -e KONG_DECLARATIVE_CONFIG=/opt/kong.yml \
    -e KONG_PLUGINS=bundled,s-k1-hello -e 'KONG_LUA_PACKAGE_PATH=/opt/s-k1/?.lua;;' \
    -e KONG_STATUS_LISTEN=0.0.0.0:8100 -e KONG_PROXY_ERROR_LOG=/dev/stderr \
    -e S_K1_AUTH_HEADER "$@" "$IMAGE" >/dev/null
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
import subprocess
import sys
import time

PHASE, PROXY, STUB, KONG, TMP, MAIN_CONFIG = sys.argv[1:7]
AUTH = os.environ["S_K1_AUTH_HEADER"]
CLIENT_AUTH = "Bearer " + "not-the-key"  # what the caller sends; Kong must replace it
CHAT = "/llm/answer"
EMBED = "/llm/embeddings"
CHAT_MODEL = "gpt-6.1-terra"
EMBED_MODEL = "text-embedding-3-small"
EMBED_BODY = {"model": EMBED_MODEL, "input": "one passage", "dimensions": 1024}
# Expected values are written here, not read from the stub file.
ROW1_EVENTS = 4
GAP_S = 0.5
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
MIB = 1048576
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


def sse_check():
    reply = send(CHAT, answer_body())
    spread = reply.events[-1][0] - reply.events[0][0] if reply.events else 0.0
    need = 0.8 * (ROW1_EVENTS - 1) * GAP_S
    ok = (
        reply.status == 200
        and reply.rec is not None
        and len(reply.events) >= ROW1_EVENTS
        and spread >= need
    )
    detail = "status=%s data_lines=%d first_to_last=%.2fs needed>=%.2fs stream_bytes=%d" % (
        reply.status, len(reply.events), spread, need, len(reply.raw))
    return ok, detail


def row_01():
    ok, detail = sse_check()
    saved = SAVED.get("row1", "not measured")
    return ok, ["response_buffering false: " + detail, "default response_buffering: " + saved]


def row_02():
    body = answer_body()
    reply = send(CHAT, body)
    field = same(dig(reply.got, "response_format"), body["response_format"])
    whole = same(reply.got, body)
    got = reply.got if isinstance(reply.got, dict) else {}
    differ = sorted(
        key for key in set(got) | set(body) if not same(dig(got, key), body.get(key, MISSING))
    )
    control = send(CHAT, dict(answer_body(), top_k=5))
    dropped = isinstance(control.got, dict) and "top_k" not in control.got
    ok = reply.status == 200 and field and whole and dropped
    return ok, [
        "status=%s response_format equal: %s; whole body equal: %s; keys that differ: %s" % (
            reply.status, yes(field), yes(whole), ", ".join(differ) or "none"),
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
    for name, headers in (("whole usage line", None), ("split usage line", {"X-Stub-Split": "1"})):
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


def try_chat_size(size, chunked=False):
    body = {"model": CHAT_MODEL, "messages": [{"role": "user", "content": ""}]}
    data, text = sized(body, lambda b, t: b["messages"][0].update(content=t), size)
    reply = send(CHAT, data, chunked=chunked)
    whole = dig(reply.got, "messages", 0, "content") == text
    passed = reply.status == 200 and reply.rec is not None and whole
    line = "status=%s stub_received=%s whole=%s" % (
        reply.status, yes(reply.rec is not None), yes(whole))
    if reply.status != 200:
        line += " message=%s" % json.dumps(error_of(reply))
    return passed, "%d bytes%s: %s" % (size, " chunked" if chunked else "", line)


def preserve_over_limit():
    body = {"model": EMBED_MODEL, "input": ""}
    data, _ = sized(body, lambda b, t: b.update(input=t), 1500000)
    reply = send(EMBED, data)
    got = len(reply.got_raw) if reply.got_raw is not None else 0
    return "preserve 1500000 bytes: status=%s stub_received=%s (%d bytes)" % (
        reply.status, yes(reply.rec is not None), got)


def row_07():
    at_limit, line = try_chat_size(MIB)
    details = list(SAVED.get("row7", ["defaults not measured"]))
    details.append("with 1 MB limit and 1 MB buffer, " + line)
    for size, chunked in ((MIB + 1, False), (1500000, False), (MIB + 1, True)):
        details.append("with 1 MB limit and 1 MB buffer, " + try_chat_size(size, chunked)[1])
    details.append(preserve_over_limit())
    return SAVED.get("small_ok") is True and at_limit, details


def kong_log():
    done = subprocess.run(["docker", "logs", KONG], capture_output=True, check=True)
    return (done.stdout + done.stderr).decode(errors="replace")


def row_08(sse_ok):
    time.sleep(1)  # let the lines of earlier streams arrive
    before = len(USAGE_LOG.findall(kong_log()))
    reply = send(CHAT, answer_body())
    for _ in range(10):
        time.sleep(0.5)
        if len(USAGE_LOG.findall(kong_log())) > before:
            break
    time.sleep(0.5)
    log = kong_log()
    found = USAGE_LOG.findall(log)
    new = len(found) - before
    errors = [x for x in log.splitlines() if "s-k1-hello" in x and "[error]" in x]
    ok = reply.status == 200 and reply.rec is not None and new == 1 and sse_ok
    return ok, [
        "Kong log lines for this one stream: %d (%s)" % (new, found[-1] if found else "none"),
        "plugin [error] lines: %d; row 1 on the same route with the plugin on: %s" % (
            len(errors), "PASS" if sse_ok else "FAIL"),
    ]


def row_09():
    ok, details = True, []
    for name, body in (("streamed", answer_body()), ("non-streamed", plain_body())):
        reply = send(CHAT, body)
        wrong = [
            "%s=%s" % (header, reply.headers.get(header, "missing"))
            for header, value in RATE_LIMITS.items()
            if reply.headers.get(header) != value
        ]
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
    path = ("usage", "prompt_tokens_details", "cache_write_tokens")
    stream = send(CHAT, answer_body())
    usage = usage_events(stream)
    streamed = dig(usage, 0, *path)
    plain = send(CHAT, plain_body())
    single = dig(as_json(plain.raw), *path)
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
        reference = "{vault://env/s-k1-auth-header}" in text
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
    return ok, details


def routes_loaded():
    for route in (CHAT, EMBED):
        reply = send(route, {"probe": 1})
        if reply.status == 404 and b"no Route matched" in reply.raw:
            sys.exit("Kong has no route %s" % route)


def defaults_phase():
    # Without upstream_url Kong calls api.openai.com:OPENAI_TEST_PORT, which is the stub here.
    routes_loaded()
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
        results.append((size, passed))
        row7.append("no setting, " + line)
    first_fail = next((size for size, passed in results if not passed), None)
    largest = max(
        (size for size, passed in results
         if passed and (first_fail is None or size < first_fail)), default=None)
    row7.append("no setting, observed edge: largest that passes=%s first that fails=%s" % (
        largest, first_fail))
    saved = {
        "row1": sse_check()[1],
        "row6": row_06(),
        "row7": row7,
        "small_ok": results[0] == (SIZES[0], True),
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
    routes_loaded()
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


SAVED = {}
if PHASE == "defaults":
    defaults_phase()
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

COMPLETED=1
