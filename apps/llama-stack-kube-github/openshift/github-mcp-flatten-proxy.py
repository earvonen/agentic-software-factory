#!/usr/bin/env python3
"""Flatten GitHub MCP EmbeddedResource tool results into plain text for Llama Stack.

github-mcp-server's get_file_contents returns:
  [{"type":"text","text":"successfully downloaded..."},
   {"type":"resource","resource":{"text":"<file body>", ...}}]

Llama Stack's Responses MCP path only forwards type=text, so agents see the success
message without file contents. This reverse proxy rewrites tool results so resource
text/blob becomes type=text before the stack sees them.
"""

from __future__ import annotations

import base64
import json
import logging
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 8082
LISTEN_PORT = 8083

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s:%(message)s")
logger = logging.getLogger("mcp-flatten")

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "host",
}


def _resource_to_text(resource: dict[str, Any]) -> str | None:
    text = resource.get("text")
    if isinstance(text, str) and text:
        return text
    blob = resource.get("blob")
    if isinstance(blob, str) and blob.strip():
        try:
            return base64.b64decode(blob).decode("utf-8", errors="replace")
        except Exception:
            return blob
    return None


def flatten_tool_result_content(content: list[Any]) -> list[Any]:
    """Prefer EmbeddedResource bodies as text items; drop the download status line when redundant."""
    file_texts: list[str] = []
    other: list[Any] = []
    status_msgs: list[str] = []

    for item in content:
        if not isinstance(item, dict):
            other.append(item)
            continue
        kind = item.get("type")
        if kind == "resource":
            res = item.get("resource")
            if isinstance(res, dict):
                body = _resource_to_text(res)
                if body is not None:
                    file_texts.append(body)
                    continue
            other.append(item)
        elif kind == "text" and isinstance(item.get("text"), str):
            t = item["text"]
            if t.lower().startswith("successfully downloaded"):
                status_msgs.append(t)
            else:
                other.append(item)
        else:
            other.append(item)

    if not file_texts:
        return content

    out: list[Any] = [{"type": "text", "text": body} for body in file_texts]
    out.extend(other)
    # Keep status only if nothing else would remain (should not happen when file_texts set)
    if not out and status_msgs:
        out = [{"type": "text", "text": m} for m in status_msgs]
    return out


def flatten_jsonrpc_payload(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    result = payload.get("result")
    if not isinstance(result, dict):
        return payload
    content = result.get("content")
    if not isinstance(content, list):
        return payload
    flat = flatten_tool_result_content(content)
    if flat is content:
        return payload
    new_result = dict(result)
    new_result["content"] = flat
    out = dict(payload)
    out["result"] = new_result
    return out


def rewrite_body(raw: bytes, content_type: str) -> bytes:
    if not raw:
        return raw
    ct = (content_type or "").lower()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw

    # SSE streamable HTTP: event: message\ndata: {...}\n\n
    if "text/event-stream" in ct or text.lstrip().startswith("event:"):
        return _rewrite_sse(text).encode("utf-8")

    # Bare JSON-RPC
    if "application/json" in ct or text.lstrip()[:1] in "{[":
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return raw
        flat = flatten_jsonrpc_payload(payload)
        if flat is payload:
            return raw
        return json.dumps(flat, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    return raw


def _rewrite_sse(text: str) -> str:
    out_lines: list[str] = []
    data_buf: list[str] = []

    def flush_data() -> None:
        nonlocal data_buf
        if not data_buf:
            return
        joined = "\n".join(data_buf)
        data_buf = []
        try:
            payload = json.loads(joined)
            payload = flatten_jsonrpc_payload(payload)
            joined = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except json.JSONDecodeError:
            pass
        out_lines.append(f"data: {joined}")

    for line in text.splitlines():
        if line.startswith("data:"):
            data_buf.append(line[5:].lstrip())
        else:
            flush_data()
            out_lines.append(line)
    flush_data()

    # Preserve trailing newline if original had one
    rewritten = "\n".join(out_lines)
    if text.endswith("\n"):
        rewritten += "\n"
    return rewritten


class FlattenProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802
        self._proxy()

    def do_POST(self) -> None:  # noqa: N802
        self._proxy()

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy()

    def do_PUT(self) -> None:  # noqa: N802
        self._proxy()

    def do_PATCH(self) -> None:  # noqa: N802
        self._proxy()

    def do_HEAD(self) -> None:  # noqa: N802
        self._proxy()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._proxy()

    def _proxy(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""

        headers: dict[str, str] = {}
        for key, value in self.headers.items():
            if key.lower() in HOP_BY_HOP:
                continue
            headers[key] = value

        conn = HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=600)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            ct = resp.getheader("Content-Type") or ""
            rewritten = rewrite_body(raw, ct)

            self.send_response(resp.status, resp.reason)
            skip = {"transfer-encoding", "content-length", "connection"}
            for key, value in resp.getheaders():
                if key.lower() in skip:
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(rewritten)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(rewritten)
        except (OSError, TimeoutError) as e:
            logger.exception("Upstream error: %s", e)
            msg = json.dumps({"error": f"mcp flatten proxy upstream failure: {e}"}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
        finally:
            conn.close()


def main() -> None:
    # Upstream may start slightly later in the same pod; accept connections and 502 until ready.
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), FlattenProxyHandler)
    logger.info(
        "MCP resource flatten proxy listening on :%s → %s:%s",
        LISTEN_PORT,
        UPSTREAM_HOST,
        UPSTREAM_PORT,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
