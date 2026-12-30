"""Stand-in for Langfuse, for tests/kong/check_langfuse_tracer.sh. Stdlib only.

Port 8090 takes the export: every accepted connection is counted and every POST is recorded before
it is answered. Port 8091 is the control, so control traffic is not counted: GET /__requests,
DELETE /__requests, PUT /__mode/<ok|500|401|hang>.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MODES = ("ok", "500", "401", "hang")
HANG_S = 30
RECORDS: list[dict[str, Any]] = []
STATE = {"mode": "ok", "connections": 0}


class Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def reply(self, status: int, payload: Any) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Export(Quiet):
    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        record = {
            name: self.headers.get(name, "")
            for name in (
                "authorization",
                "content-type",
                "content-encoding",
                "x-langfuse-ingestion-version",
            )
        }
        RECORDS.append(
            {**record, "path": self.path, "body_b64": base64.b64encode(raw).decode()}
        )
        mode = str(STATE["mode"])
        if mode == "hang":
            time.sleep(HANG_S)
        self.reply(200 if mode in ("ok", "hang") else int(mode), {})


class Control(Quiet):
    def do_GET(self) -> None:
        self.reply(200, {"connections": STATE["connections"], "requests": RECORDS})

    def do_DELETE(self) -> None:
        RECORDS.clear()
        STATE["connections"] = 0
        self.reply(200, {})

    def do_PUT(self) -> None:
        mode = self.path.removeprefix("/__mode/")
        if mode not in MODES:
            self.reply(404, {})
            return
        STATE["mode"] = mode
        self.reply(200, {})


class CountingServer(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self) -> Any:
        accepted = super().get_request()
        STATE["connections"] += 1  # only the accept loop writes it, DELETE resets it
        return accepted


def main() -> None:
    control = ThreadingHTTPServer(("0.0.0.0", 8091), Control)
    threading.Thread(target=control.serve_forever, daemon=True).start()
    CountingServer(("0.0.0.0", 8090), Export).serve_forever()


if __name__ == "__main__":
    main()
