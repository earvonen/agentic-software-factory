from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HandoffWork:
    kind: str
    number: int
    raw: dict[str, Any]


def _parse_handoff_body(raw: bytes) -> HandoffWork:
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"invalid JSON body: {e}") from e
    if not isinstance(payload, dict):
        raise ValueError("handoff body must be a JSON object")
    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in ("issue", "pull"):
        raise ValueError("kind must be 'issue' or 'pull'")
    number = payload.get("number")
    if isinstance(number, str) and number.strip().isdigit():
        number = int(number.strip())
    if not isinstance(number, int) or number < 1:
        raise ValueError("number must be a positive integer")
    return HandoffWork(kind=kind, number=number, raw=payload)


class HandoffQueue:
    """Thread-safe work queue fed by the HTTP handoff server."""

    def __init__(self) -> None:
        self._q: Queue[HandoffWork] = Queue()

    def put(self, work: HandoffWork) -> None:
        self._q.put(work)

    def get(self) -> HandoffWork:
        return self._q.get()


def start_handoff_server(host: str, port: int, work_queue: HandoffQueue) -> ThreadingHTTPServer:
    queue = work_queue

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("handoff-http: " + fmt, *args)

        def _send(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") in ("", "/health", "/handoff"):
                self._send(200, {"ok": True, "service": "developer-agent-handoff"})
                return
            self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/handoff":
                self._send(404, {"ok": False, "error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > 1_000_000:
                self._send(400, {"ok": False, "error": "invalid Content-Length"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            try:
                work = _parse_handoff_body(raw)
            except ValueError as e:
                self._send(400, {"ok": False, "error": str(e)})
                return
            queue.put(work)
            logger.info("Handoff enqueued kind=%s number=%s", work.kind, work.number)
            self._send(202, {"ok": True, "kind": work.kind, "number": work.number})

    server = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(
        target=server.serve_forever,
        name="developer-handoff-http",
        daemon=True,
    )
    thread.start()
    logger.info("Handoff HTTP server listening on %s:%s", host, port)
    return server
