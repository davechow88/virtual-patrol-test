"""Tiny "camera" service for lab mode: serves the still pictures over HTTP (standard library only).

    python -m vpatrol.lab.camera_feed [--dir lab/stills] [--port 8090]

It is a separate container so that stopping it makes the cameras go offline in the console.
Only GET /<camera>.jpg and /health, nothing is written, and it is not published outside the lab network.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MAX_CONNECTIONS = 64


class BoundedServer(ThreadingHTTPServer):
    """Threaded server that refuses connections beyond MAX_CONNECTIONS instead of growing without limit."""
    daemon_threads = True

    def __init__(self, *a: Any, **kw: Any):
        super().__init__(*a, **kw)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


NAME = re.compile(r"^/(cam[A-Za-z0-9_]{1,16})\.jpg$")


def make_server(directory: str | Path, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    pics: dict[str, tuple[bytes, str]] = {}
    for p in sorted(Path(directory).glob("*.jpg")):
        data = p.read_bytes()
        pics[p.stem] = (data, '"' + hashlib.sha256(data).hexdigest()[:16] + '"')

    class Handler(BaseHTTPRequestHandler):
        timeout = 10   # drop clients that stall mid-request instead of holding a thread forever

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send(200, b"ok", "text/plain")
                return
            m = NAME.match(self.path)
            if not m or m.group(1) not in pics:
                self._send(404, b"not found", "text/plain")
                return
            data, etag = pics[m.group(1)]
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return
            self._send(200, data, "image/jpeg", etag)

        def _send(self, code: int, body: bytes, ctype: str, etag: str | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if etag:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:  # quiet: no per-request noise
            pass

    return BoundedServer((host, port), Handler)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="lab/stills")
    ap.add_argument("--port", type=int, default=8090)
    a = ap.parse_args()
    srv = make_server(a.dir, a.port)
    print(f"camera feed on :{a.port} ({a.dir})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
