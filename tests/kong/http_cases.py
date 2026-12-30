"""HTTP cases against a running Kong, run by tests/kong/check_kong.sh inside the stub container.

`python /tests/http_cases.py <case> [args]`. Stdlib only. A failed expectation or any error exits
non-zero. All keys here are the demo values that check_kong.sh gives Kong.
"""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import sys
import time
from typing import Any

OPENAI_KEY = "demo-openai-api-key"
KEY = "demo-kong-llm-key"
NEXT_KEY = "demo-kong-llm-next-key"
CHAT = ("answer", "degrade", "aux", "offline")
ROUTES = CHAT + ("embeddings",)
CAP = 1048576


def check(ok: bool, message: str) -> None:
    if not ok:
        sys.exit(f"FAIL {' '.join(sys.argv[1:])}: {message}")


def post(
    route: str,
    body: bytes,
    key: str | None = KEY,
    headers: dict[str, str] | None = None,
    chunked: bool = False,
    query: str = "",
    path: str | None = None,
    stream: bool = False,
) -> tuple[int, Any, Any]:
    """Status, headers and the body; with `stream` the unread response instead of the body."""
    conn = http.client.HTTPConnection("kong", 8000, timeout=30)
    conn.putrequest("POST", (path or f"/llm/{route}") + query, skip_accept_encoding=True)
    sent = {"Content-Type": "application/json", **(headers or {})}
    if key is not None:
        sent["apikey"] = key
    if chunked:
        sent["Transfer-Encoding"] = "chunked"
    else:
        sent["Content-Length"] = str(len(body))
    for name, value in sent.items():
        conn.putheader(name, value)
    conn.endheaders()
    try:
        if chunked:
            for start in range(0, len(body), 65536):
                piece = body[start : start + 65536]
                conn.send(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            conn.send(b"0\r\n\r\n")
        else:
            conn.send(body)
    except OSError:
        pass  # Kong may answer 413 and close before the body is sent; the reply is still readable
    reply = conn.getresponse()
    return reply.status, reply.headers, reply if stream else reply.read()


def stub(method: str) -> list[dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=30)
    conn.request(method, "/__requests")
    reply = conn.getresponse()
    check(reply.status == 200, f"stub {method} /__requests gave {reply.status}")
    return json.loads(reply.read())


def body(size: int | None = None, **extra: Any) -> bytes:
    """One body shape for all routes (preserve checks the model), padded to `size` bytes."""
    values = {"model": "text-embedding-3-small", "input": "hi", **extra}
    data = json.dumps(values).encode()
    if size is not None:
        values["input"] += "a" * (size - len(data))
        data = json.dumps(values).encode()
        check(len(data) == size, f"built {len(data)} bytes, not {size}")
    return data


def status(route: str, want: int, data: bytes | None = None, **kwargs: Any) -> None:
    got, _, reply = post(route, body() if data is None else data, **kwargs)
    check(got == want, f"{route}: status {got}, not {want}: {reply[:200]!r}")


def one_record(route: str) -> dict[str, Any]:
    records = stub("GET")
    check(len(records) == 1, f"{route}: the stub got {len(records)} requests, not 1")
    want = "/v1/embeddings" if route == "embeddings" else "/v1/chat/completions"
    check(records[0]["path"] == want, f"{route}: the stub got path {records[0]['path']}")
    return records[0]


def no_record(what: str) -> None:
    records = stub("GET")
    check(records == [], f"{what}: the stub got {len(records)} requests, not 0")


def case_auth() -> None:
    stub("DELETE")
    for route in ROUTES:
        status(route, 401, key=None)
        status(route, 401, key="wrong-key")
    no_record("no or wrong apikey")
    for route in ROUTES:
        stub("DELETE")
        status(route, 200)
        one_record(route)
    stub("DELETE")
    for path in ("/v1/me", "/llm/answer/x"):
        status("answer", 404, path=path)
    no_record("unknown paths")


def case_next_key() -> None:
    for route in ROUTES:
        status(route, 200, key=KEY)
        status(route, 200, key=NEXT_KEY)


def case_no_next_key() -> None:
    # Runs with the offline route off.
    for route in ("answer", "degrade", "aux", "embeddings"):
        stub("DELETE")
        status(route, 401, key=NEXT_KEY)
        no_record(f"{route} with the next key")
        status(route, 200, key=KEY)


def case_offline_off() -> None:
    stub("DELETE")
    status("offline", 404)
    no_record("offline off")
    status("answer", 200)


def case_retries() -> None:
    for route in ROUTES:
        stub("DELETE")
        status(route, 500, body(fail=True))
        one_record(route)


def case_headers() -> None:
    caller = {"Authorization": "Bearer caller-value", "Accept-Encoding": "gzip"}
    for route in ROUTES:
        stub("DELETE")
        status(route, 200, headers=caller)
        seen = one_record(route)["headers"]
        check(seen.get("authorization") == f"Bearer {OPENAI_KEY}", f"{route}: wrong Authorization")
        check("apikey" not in seen, f"{route}: the stub saw the apikey header")
        check(not any(KEY in value for value in seen.values()), f"{route}: the consumer key leaked")
        accept = seen.get("accept-encoding", "")
        if route == "embeddings":
            check("gzip" in accept, f"{route}: Accept-Encoding {accept!r} has no gzip")
        else:
            check(accept == "identity", f"{route}: Accept-Encoding {accept!r}, not identity")


def case_sse() -> None:
    for route in CHAT:
        got, _, reply = post(route, body(stream=True), stream=True)
        check(got == 200, f"{route}: status {got}")
        times = []
        while line := reply.readline():
            if line.startswith(b"data:"):
                times.append(time.monotonic())
        check(len(times) >= 2, f"{route}: {len(times)} data lines")
        spread = times[-1] - times[0]
        check(spread >= 0.8, f"{route}: data lines came within {spread:.2f} s, so buffered")


def case_rate_limit() -> None:
    for route in ROUTES:
        codes = [post(route, body())[0] for _ in range(5)]
        check(codes[0] == 200 and 429 in codes, f"{route}: statuses {codes}")
        check(set(codes) <= {200, 429}, f"{route}: statuses {codes}")


def whole(route: str, data: bytes) -> None:
    stub("DELETE")
    status(route, 200, data)
    got = base64.b64decode(one_record(route)["body_b64"])
    check(got == data, f"{route}: the stub got {len(got)} bytes, sent {len(data)}")


def case_size_cap() -> None:
    for route in ROUTES:
        whole(route, body(CAP))
        for chunked in (False, True):
            stub("DELETE")
            status(route, 413, body(CAP + 1), chunked=chunked)
            no_record(f"{route} over the cap, chunked={chunked}")


def case_batch() -> None:
    text = ("The fund reported higher net income for the quarter. " * 60)[:2840]
    data = body(input=[f"{number:02d} {text}" for number in range(64)], dimensions=1024)
    check(180000 <= len(data) <= 190000, f"the batch body is {len(data)} bytes")
    for route in ROUTES:
        whole(route, data)


def case_gzip() -> None:
    # The control: the stub does gzip when asked, else a cut reply could not show.
    conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=30)
    conn.request("POST", "/v1/embeddings", body(), {"Accept-Encoding": "gzip"})
    direct = conn.getresponse()
    direct.read()
    check(direct.headers.get("Content-Encoding") == "gzip", "the stub does not gzip")
    for accept in (None, "identity", "gzip"):
        stub("DELETE")
        sent = {} if accept is None else {"Accept-Encoding": accept}
        got, headers, reply = post("embeddings", body(), headers=sent)
        check(got == 200, f"caller {accept}: status {got}")
        seen = one_record("embeddings")["headers"].get("accept-encoding", "")
        check("gzip" in seen, f"caller {accept}: the stub was not asked for gzip: {seen!r}")
        if headers.get("Content-Encoding") == "gzip":
            reply = gzip.decompress(reply)
        vector = json.loads(reply)["data"][0]["embedding"]
        check(len(vector) == 1024, f"caller {accept}: {len(vector)} numbers")


def case_ready() -> None:
    deadline = time.monotonic() + 60
    last = "no answer"
    while time.monotonic() < deadline:
        try:
            conn = http.client.HTTPConnection("kong", 8100, timeout=5)
            conn.request("GET", "/status/ready")
            got = conn.getresponse().status
            if got == 200:
                return
            last = f"status {got}"
        except (OSError, http.client.HTTPException) as exc:
            last = repr(exc)
        time.sleep(1)
    check(False, f"kong:8100/status/ready not 200 after 60 s: {last}")


def case_probe() -> None:
    query = "?probe=secret123"
    status("answer", 200, query=query)
    status("answer", 413, body(CAP + 1), query=query)
    status("answer", 413, body(CAP + 1), chunked=True)


def case_tls(want: str, count: str) -> None:
    stub("DELETE")
    for route in ROUTES:
        status(route, int(want))
    records = stub("GET")
    check(len(records) == int(count), f"the stub got {len(records)} requests, not {count}")


if __name__ == "__main__":
    cases = {name: value for name, value in globals().items() if name.startswith("case_")}
    if len(sys.argv) < 2 or sys.argv[1] not in cases:
        sys.exit(f"usage: http_cases.py <{'|'.join(cases)}> [args]")
    cases[sys.argv[1]](*sys.argv[2:])
    print("ok:", *sys.argv[1:])
