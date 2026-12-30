"""Stand-in for the OpenAI API, for the Kong checks (tests/kong/check_kong.sh). Stdlib only.

A copy of backend/scripts/spikes/s_k1/stub_openai.py plus: gzip when asked, `"fail": true` answers
500, and a TLS listener on 8443 when STUB_TLS_CERT is set.
Env: STUB_PORT (8080), STUB_CHUNK_GAP_S (0.5), STUB_TLS_CERT, STUB_TLS_KEY. GET /__requests returns
what came in, DELETE /__requests clears it.
Request headers: X-Stub-Split, X-Stub-Reply `<a>,<b>` (reply text, also the 500 message), X-Stub-Cached.
"""

from __future__ import annotations

import base64
import gzip
import http.client
import json
import os
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, override
from urllib.parse import urlsplit

PORT = int(os.environ.get("STUB_PORT", "8080"))
CHUNK_GAP_S = float(os.environ.get("STUB_CHUNK_GAP_S", "0.5"))
CONTENT_EVENTS = 4

RATE_LIMIT_HEADERS: dict[str, str] = {
    "x-ratelimit-limit-requests": "5003",
    "x-ratelimit-limit-tokens": "800009",
    "x-ratelimit-remaining-requests": "4997",
    "x-ratelimit-remaining-tokens": "799993",
    "x-ratelimit-reset-requests": "13ms",
    "x-ratelimit-reset-tokens": "7s",
}
PROMPT_TOKENS = 7351
COMPLETION_TOKENS = 2467
CACHE_WRITE_STREAM = 5813
CACHE_WRITE_JSON = 6199
CITED_ANSWER = json.dumps(
    {
        "sufficient": True,
        "sentences": [
            {"text": "Stub answer.", "citations": [{"source": "S1", "quote": "stub quote"}]}
        ],
    },
    separators=(",", ":"),
)

RECORDS: list[dict[str, Any]] = []

# The tracer check sends more than 100 headers.
http.client._MAXHEADERS = 1000  # type: ignore[attr-defined]


def _usage(
    details: dict[str, int], prompt: int = PROMPT_TOKENS, completion: int = COMPLETION_TOKENS
) -> dict[str, Any]:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": details,
    }


def _schema_name(body: dict[str, Any]) -> str | None:
    response_format = body.get("response_format")
    if not isinstance(response_format, dict):
        return None
    schema = response_format.get("json_schema")
    return schema.get("name") if isinstance(schema, dict) else None


def _candidate_ids(body: dict[str, Any]) -> list[Any]:
    """The ids of a rerank call, read from its last message; none found gives an empty list."""
    try:
        candidates = json.loads(body["messages"][-1]["content"])["candidates"]
        return [candidate["id"] for candidate in candidates]
    except (KeyError, IndexError, TypeError, ValueError):
        return []


def _content_pieces(body: dict[str, Any]) -> list[str]:
    if _schema_name(body) != "cited_answer":
        return [f"part{number} " for number in range(1, CONTENT_EVENTS + 1)]
    size = len(CITED_ANSWER) // CONTENT_EVENTS
    cuts = [size * number for number in range(CONTENT_EVENTS)] + [len(CITED_ANSWER)]
    return [CITED_ANSWER[start:end] for start, end in zip(cuts, cuts[1:], strict=False)]


def _completion(body: dict[str, Any], kind: str, **fields: Any) -> dict[str, Any]:
    return {"id": "chatcmpl-stub", "object": kind, "model": body.get("model"), **fields}


def chat_stream_events(
    body: dict[str, Any], reply: list[str] | None = None, cached: int = 0
) -> list[str]:
    """The `data:` payloads of one streamed answer; usage only when the request asks for it."""
    kind = "chat.completion.chunk"
    events = []
    pieces = _content_pieces(body)
    if reply:
        pieces[: len(reply)] = reply
    for number, piece in enumerate(pieces, 1):
        choice = {
            "index": 0,
            "delta": {"content": piece},
            "finish_reason": "stop" if number == CONTENT_EVENTS else None,
        }
        events.append(_completion(body, kind, choices=[choice]))
    options = body.get("stream_options")
    if isinstance(options, dict) and options.get("include_usage") is True:
        usage = _usage({"cached_tokens": cached, "cache_write_tokens": CACHE_WRITE_STREAM})
        events.append(_completion(body, kind, choices=[], usage=usage))
    return [json.dumps(event, separators=(",", ":")) for event in events] + ["[DONE]"]


def chat_reply(
    body: dict[str, Any], reply: list[str] | None = None, cached: int = 0
) -> dict[str, Any]:
    name = _schema_name(body)
    content = CITED_ANSWER if name == "cited_answer" else "stub answer"
    if reply:
        content = "".join(reply)
    usage = _usage({"cached_tokens": cached, "cache_write_tokens": CACHE_WRITE_JSON})
    if name == "rerank_scores":
        ids = _candidate_ids(body)
        scores = [{"id": i, "score": max(0, 100 - 3 * place)} for place, i in enumerate(ids)]
        content = json.dumps({"scores": scores})
        # Sized from the request: with the fixed numbers 2,000 calls would pass the S-E1 budget.
        usage = _usage(
            {"cached_tokens": 0, "cache_write_tokens": 0},
            prompt=len(json.dumps(body)) // 4,
            completion=10 * len(ids),
        )
    message = {"role": "assistant", "content": content}
    choices = [{"index": 0, "message": message, "finish_reason": "stop"}]
    return _completion(body, "chat.completion", choices=choices, usage=usage)


def embeddings_reply(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "list",
        "model": body.get("model"),
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1] * 1024}],
        "usage": {"prompt_tokens": PROMPT_TOKENS, "total_tokens": PROMPT_TOKENS},
    }


class StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @override
    def do_GET(self) -> None:
        if self.path == "/__requests":
            self._json(200, RECORDS)
        else:
            self._json(404, {"error": {"message": "unknown path"}})

    @override
    def do_DELETE(self) -> None:
        if self.path == "/__requests":
            RECORDS.clear()
            self._json(200, [])
        else:
            self._json(404, {"error": {"message": "unknown path"}})

    @override
    def do_POST(self) -> None:
        raw = self._read_body()
        record: dict[str, Any] = {
            "method": self.command,
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body_b64": base64.b64encode(raw).decode("ascii"),
            "sent": [],
        }
        RECORDS.append(record)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self._json(400, {"error": {"message": "body is not a JSON object"}})
            return
        marked = self.headers.get("X-Stub-Reply")
        reply = marked.split(",") if marked else None
        cached = int(self.headers.get("X-Stub-Cached", "0"))
        if body.get("fail"):
            message = "".join(reply) if reply else "stub 500"
            self._json(500, {"error": {"message": message}})
            return
        path = urlsplit(self.path).path
        if path == "/v1/chat/completions" and body.get("stream") is True:
            self._stream(chat_stream_events(body, reply, cached), record["sent"])
        elif path == "/v1/chat/completions":
            self._json(200, chat_reply(body, reply, cached), RATE_LIMIT_HEADERS)
        elif path == "/v1/embeddings":
            self._json(200, embeddings_reply(body), RATE_LIMIT_HEADERS)
        else:
            self._json(404, {"error": {"message": "unknown path"}})

    @override
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _read_body(self) -> bytes:
        if "chunked" not in self.headers.get("Transfer-Encoding", "").lower():
            return self.rfile.read(int(self.headers.get("Content-Length", "0")))
        parts = []
        while True:
            size = int(self.rfile.readline().split(b";")[0], 16)
            if size == 0:
                while self.rfile.readline().strip():  # trailers
                    pass
                return b"".join(parts)
            parts.append(self.rfile.read(size))
            self.rfile.readline()

    def _json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            data = gzip.compress(data)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, events: list[str], sent: list[str]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        for name, value in RATE_LIMIT_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        for number, payload in enumerate(events):
            if 0 < number < CONTENT_EVENTS:
                time.sleep(CHUNK_GAP_S)
            data = f"data: {payload}\n\n".encode()
            if self.headers.get("X-Stub-Split") == "1" and '"usage"' in payload:
                half = len(data) // 2
                self._chunk(data[:half])
                time.sleep(0.1)
                data = data[half:]
            self._chunk(data)
            sent.append(payload)
        self.wfile.write(b"0\r\n\r\n")

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()


def main() -> None:
    cert = os.environ.get("STUB_TLS_CERT")
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, os.environ["STUB_TLS_KEY"])
        server = ThreadingHTTPServer(("0.0.0.0", 8443), StubHandler)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), StubHandler).serve_forever()


if __name__ == "__main__":
    main()
