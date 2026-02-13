from __future__ import annotations

import json
import os
import socket
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable


@dataclass
class SocketConfig:
    path: str = "/run/km-mitm.sock"


class SocketServer:
    def __init__(self, cfg: SocketConfig, handler: Callable[[dict], dict]) -> None:
        self.cfg = cfg
        self.handler = handler
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        os.makedirs(os.path.dirname(self.cfg.path), exist_ok=True)
        if os.path.exists(self.cfg.path):
            os.unlink(self.cfg.path)

        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.cfg.path)
        self._sock.listen(8)
        self._sock.settimeout(1.0)

        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self._sock:
            self._sock.close()
        if os.path.exists(self.cfg.path):
            os.unlink(self.cfg.path)

    def _run(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                raw = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
                    if b"\n" in chunk:
                        break
                if not raw:
                    continue
                try:
                    req = json.loads(raw.decode("utf-8").strip())
                    resp = self.handler(req)
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))


def send_command(path: str, payload: dict, timeout_sec: float = 2.0) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout_sec)
    with s:
        s.connect(path)
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
            if b"\n" in chunk:
                break
    if not data:
        raise RuntimeError("No response from bridge")
    return json.loads(data.decode("utf-8").strip())


def _normalize_base_url(base_url: str) -> str:
    s = base_url.strip().rstrip("/")
    if not s.startswith(("http://", "https://")):
        s = "http://" + s
    return s


def send_command_http(
    base_url: str,
    payload: dict,
    timeout_sec: float = 3.0,
    api_key: str | None = None,
) -> dict:
    url = _normalize_base_url(base_url) + "/api/command"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url=url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("X-API-Key", api_key)

    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"HTTP connection failed: {exc}") from exc

    return json.loads(body)


def get_status_http(base_url: str, timeout_sec: float = 3.0, api_key: str | None = None) -> dict:
    url = _normalize_base_url(base_url) + "/api/status"
    req = urllib.request.Request(url=url, method="GET")
    if api_key:
        req.add_header("X-API-Key", api_key)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"HTTP connection failed: {exc}") from exc
    return json.loads(body)
