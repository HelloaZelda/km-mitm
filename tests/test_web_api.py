from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

import pytest

from src.control.web_api import WebConfig, WebControlServer


def _http_json(url: str, method: str = "GET", headers: dict[str, str] | None = None, body: bytes | None = None):
    req = urllib.request.Request(url, method=method, data=body, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {"_raw": raw.decode("utf-8", errors="replace")}
        return e.code, payload


def _start_server(api_key: str | None):
    status = {"mode": "passthrough", "udc": {"available": True}}

    def command_handler(payload: dict) -> dict:
        cmd = payload.get("cmd")
        if not cmd:
            return {"ok": False, "error": "missing cmd"}
        if cmd == "set_mode":
            status["mode"] = payload.get("mode", status["mode"])
            return {"ok": True, "mode": status["mode"]}
        if cmd == "stop":
            return {"ok": True}
        return {"ok": False, "error": "unknown cmd"}

    def status_getter() -> dict:
        return status

    srv = WebControlServer(
        WebConfig(host="127.0.0.1", port=0, api_key=api_key, static_dir=None, stream_interval_ms=200),
        command_handler=command_handler,
        status_getter=status_getter,
    )
    srv.start()
    assert srv._httpd is not None  # test-only: introspect bound port
    host, port = srv._httpd.server_address[0], srv._httpd.server_address[1]

    # Wait a moment for thread to start accepting.
    deadline = time.time() + 2
    while True:
        try:
            _http_json(f"http://{host}:{port}/api/status")
            break
        except Exception:
            if time.time() > deadline:
                raise
            time.sleep(0.02)

    return srv, f"http://{host}:{port}"


def test_status_no_auth_ok() -> None:
    srv, base = _start_server(api_key=None)
    try:
        code, payload = _http_json(f"{base}/api/status")
        assert code == 200
        assert payload["ok"] is True
        assert payload["status"]["mode"] == "passthrough"
    finally:
        srv.stop()


def test_status_auth_required_401_and_header_ok() -> None:
    srv, base = _start_server(api_key="k")
    try:
        code, payload = _http_json(f"{base}/api/status")
        assert code == 401
        assert payload["ok"] is False

        code, payload = _http_json(f"{base}/api/status", headers={"X-API-Key": "k"})
        assert code == 200
        assert payload["ok"] is True
    finally:
        srv.stop()


def test_command_invalid_json_400() -> None:
    srv, base = _start_server(api_key=None)
    try:
        code, payload = _http_json(
            f"{base}/api/command",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=b"{not json",
        )
        assert code == 400
        assert payload["ok"] is False
        assert "invalid json" in payload["error"]
    finally:
        srv.stop()


def test_command_set_mode_roundtrip() -> None:
    srv, base = _start_server(api_key=None)
    try:
        code, payload = _http_json(
            f"{base}/api/command",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"cmd": "set_mode", "mode": "auto"}).encode("utf-8"),
        )
        assert code == 200
        assert payload["ok"] is True
        assert payload["mode"] == "auto"

        code, payload = _http_json(f"{base}/api/status")
        assert code == 200
        assert payload["status"]["mode"] == "auto"
    finally:
        srv.stop()


def test_not_found_is_json_404() -> None:
    srv, base = _start_server(api_key=None)
    try:
        code, payload = _http_json(f"{base}/nope")
        assert code == 404
        assert payload["ok"] is False
    finally:
        srv.stop()

