"""In-process OTLP/HTTP receiver for tracing tests (moved from the deleted E0-T1 spike script)."""

from __future__ import annotations

import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any

BIND_HOST = "127.0.0.1"
BIND_PORT = 0  # 0 = the OS picks a free port, so two runs never clash
POLL_INTERVAL_S = 0.05  # how fast the receiver notices its shutdown request
OTLP_TRACES_PATH = "/api/public/otel/v1/traces"


class OtlpSink:
    """Keeps the raw body of every trace export it receives."""

    def __init__(self, bind_host: str = BIND_HOST, port: int = BIND_PORT) -> None:
        self.bodies: list[bytes] = []
        self._lock = threading.Lock()
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (http.server API)
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                if self.path == OTLP_TRACES_PATH:
                    sink.record(raw)
                    content_type, reply = "application/x-protobuf", b""
                else:
                    content_type, reply = "application/json", b"{}"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = ThreadingHTTPServer((bind_host, port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": POLL_INTERVAL_S},
            daemon=True,
        )

    def record(self, body: bytes) -> None:
        with self._lock:
            self.bodies.append(body)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host!s}:{port}"

    def __enter__(self) -> OtlpSink:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


def spans_from_bodies(bodies: list[bytes]) -> list[dict[str, Any]]:
    """Decode OTLP export requests into {name, attributes} dicts (string attributes only)."""
    from google.protobuf.message import DecodeError
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    spans: list[dict[str, Any]] = []
    for body in bodies:
        request = ExportTraceServiceRequest()
        try:
            request.ParseFromString(body)
        except DecodeError as exc:
            raise ValueError("captured export is not a valid OTLP request") from exc
        for resource_spans in request.resource_spans:
            for scope_spans in resource_spans.scope_spans:
                for span in scope_spans.spans:
                    attributes = {
                        kv.key: kv.value.string_value
                        for kv in span.attributes
                        if kv.value.HasField("string_value")
                    }
                    spans.append({"name": span.name, "attributes": attributes})
    return spans
