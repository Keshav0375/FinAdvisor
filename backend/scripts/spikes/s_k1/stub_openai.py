"""Stand-in for the OpenAI API, for spike S-K1 (E2-T1). Stdlib only.

Env: STUB_PORT (8080), STUB_CHUNK_GAP_S (0.5). GET /__requests returns what came in,
DELETE /__requests clears it. Every number is made up and unique, so a check can tell them apart.
"""

from __future__ import annotations

import base64
import json
import os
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

RECORDS: list[dict[str, Any]] = []


def _usage(details: dict[str, int]) -> dict[str, Any]:
    return {
        "prompt_tokens": PROMPT_TOKENS,
        "completion_tokens": COMPLETION_TOKENS,
        "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
        "prompt_tokens_details": details,
    }


def _completion(body: dict[str, Any], kind: str, **fields: Any) -> dict[str, Any]:
    return {"id": "chatcmpl-stub", "object": kind, "model": body.get("model"), **fields}


def chat_stream_events(body: dict[str, Any]) -> list[str]:
    """The `data:` payloads of one streamed answer; usage only when the request asks for it."""
    kind = "chat.completion.chunk"
    events = []
    for number in range(1, CONTENT_EVENTS + 1):
        choice = {
            "index": 0,
            "delta": {"content": f"part{number} "},
            "finish_reason": "stop" if number == CONTENT_EVENTS else None,
        }
        events.append(_completion(body, kind, choices=[choice]))
    options = body.get("stream_options")
    if isinstance(options, dict) and options.get("include_usage") is True:
        usage = _usage({"cached_tokens": 0, "cache_write_tokens": CACHE_WRITE_STREAM})
        events.append(_completion(body, kind, choices=[], usage=usage))
    return [json.dumps(event, separators=(",", ":")) for event in events] + ["[DONE]"]


def chat_reply(body: dict[str, Any]) -> dict[str, Any]:
    details: dict[str, int] = {"cached_tokens": 0}
    details["cache_write_tokens"] = CACHE_WRITE_JSON
    message = {"role": "assistant", "content": "stub answer"}
    choices = [{"index": 0, "message": message, "finish_reason": "stop"}]
    return _completion(body, "chat.completion", choices=choices, usage=_usage(details))


def embeddings_reply(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "list",
        "model": body.get("model"),
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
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
        path = urlsplit(self.path).path
        if path == "/v1/chat/completions" and body.get("stream") is True:
            self._stream(chat_stream_events(body), record["sent"])
        elif path == "/v1/chat/completions":
            self._json(200, chat_reply(body), RATE_LIMIT_HEADERS)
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
    ThreadingHTTPServer(("0.0.0.0", PORT), StubHandler).serve_forever()


if __name__ == "__main__":
    main()
