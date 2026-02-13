from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, urlparse


@dataclass
class WebConfig:
    host: str = "0.0.0.0"
    port: int = 8787
    api_key: str | None = None
    static_dir: str | None = None
    stream_interval_ms: int = 1000


class WebControlServer:
    def __init__(
        self,
        cfg: WebConfig,
        command_handler: Callable[[dict], dict],
        status_getter: Callable[[], dict],
    ) -> None:
        self.cfg = cfg
        self.command_handler = command_handler
        self.status_getter = status_getter

        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        handler_cls = self._make_handler()
        self._httpd = ThreadingHTTPServer((self.cfg.host, self.cfg.port), handler_cls)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread:
            self._thread.join(timeout=2)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "km-mitm/1.0"

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path

                if path in {"/api/ping", "/api/health"}:
                    if not self._authorized():
                        self._json(401, {"ok": False, "error": "unauthorized"})
                        return
                    st = parent.status_getter()
                    self._json(200, {"ok": True, "ready": bool(st.get("inject_ready", False)), "status": st})
                    return
                if path == "/api/status":
                    if not self._authorized():
                        self._json(401, {"ok": False, "error": "unauthorized"})
                        return
                    self._json(200, {"ok": True, "status": parent.status_getter()})
                    return
                if path == "/api/stream":
                    if not self._authorized():
                        self._json(401, {"ok": False, "error": "unauthorized"})
                        return
                    self._sse_stream()
                    return

                if path in {"/", "/index.html"}:
                    self._send_index()
                    return
                if path in {"/dashboard", "/dashboard.html"}:
                    self._send_dashboard()
                    return

                self._json(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path not in {"/api/command", "/api/mouse/rel"}:
                    self._json(404, {"ok": False, "error": "not found"})
                    return
                if not self._authorized():
                    self._json(401, {"ok": False, "error": "unauthorized"})
                    return

                payload = self._read_json_body()
                if payload is None:
                    self._json(400, {"ok": False, "error": "invalid json"})
                    return
                if path == "/api/mouse/rel":
                    # REST-ish shortcut for relative mouse movement.
                    # Body: {dx, dy, mode=raw|smooth|human, ...tuning...}
                    if not isinstance(payload, dict):
                        self._json(400, {"ok": False, "error": "invalid json"})
                        return
                    payload = {"cmd": "mouse_rel", **payload}

                try:
                    resp = parent.command_handler(payload)
                except Exception as exc:
                    self._json(500, {"ok": False, "error": str(exc)})
                    return
                self._json(200, resp)

            def log_message(self, _fmt: str, *_args: object) -> None:
                # Quiet HTTP access logs; bridge logger handles operational logs.
                return

            def _authorized(self) -> bool:
                if not parent.cfg.api_key:
                    return True
                header_key = self.headers.get("X-API-Key", "")
                if header_key == parent.cfg.api_key:
                    return True
                query = parse_qs(urlparse(self.path).query)
                query_key = (query.get("key") or [""])[0]
                return query_key == parent.cfg.api_key

            def _read_json_body(self) -> dict | None:
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    return None
                if n <= 0:
                    return {}
                raw = self.rfile.read(n)
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return None
                if not isinstance(obj, dict):
                    return None
                return obj

            def _json(self, code: int, obj: dict) -> None:
                data = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _send_index(self) -> None:
                content = _load_index_html(parent.cfg.static_dir)
                data = content.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _send_dashboard(self) -> None:
                content = _load_dashboard_html(parent.cfg.static_dir)
                data = content.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _sse_stream(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                interval_s = max(0.2, parent.cfg.stream_interval_ms / 1000.0)
                while True:
                    payload = {"ok": True, "status": parent.status_getter()}
                    blob = json.dumps(payload, ensure_ascii=False)
                    msg = f"event: status\\ndata: {blob}\\n\\n".encode("utf-8")
                    try:
                        self.wfile.write(msg)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    time.sleep(interval_s)

        return Handler


def _load_index_html(static_dir: str | None) -> str:
    if static_dir:
        path = os.path.join(static_dir, "index.html")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
    return """<!doctype html><html><body><h1>km-mitm web ui missing</h1></body></html>"""


def _load_dashboard_html(static_dir: str | None) -> str:
    if static_dir:
        path = os.path.join(static_dir, "dashboard.html")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
    return """<!doctype html><html><body><h1>km-mitm dashboard missing</h1></body></html>"""
