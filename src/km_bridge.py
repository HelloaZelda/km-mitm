from __future__ import annotations

import argparse
import errno
import logging
import math
import os
import glob
import re
import signal
import subprocess
import tempfile
import threading
import time
import random
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import yaml
from evdev import InputDevice, ecodes, list_devices

from .control.socket_api import SocketConfig, SocketServer
from .control.web_api import WebConfig, WebControlServer
from .hid.keymap import (
    MOUSE_BUTTON_MAP,
    char_to_hid,
    evdev_key_to_hid_usage,
    parse_key_name_to_usage,
)
from .hid.reports import (
    KeyboardReportState,
    MouseReportState,
    plan_human_relative_motion,
    plan_smooth_relative_motion,
    split_mouse_motion,
)
from .util.device_select import select_devices
from .util.log import setup_logging

LOG = logging.getLogger("km_bridge")
TRANSIENT_HID_ERRNOS = {
    errno.EPIPE,      # broken pipe
    errno.ENOTCONN,   # transport endpoint not connected
    errno.ESHUTDOWN,  # cannot send after transport endpoint shutdown
    errno.ENODEV,     # no such device
}

USB_GADGET_ENV_FILE = "/etc/km-mitm-usb-gadget.env"
USB_GADGET_ENV_FALLBACK_FILE = "/var/lib/km-mitm/km-mitm-usb-gadget.env"
USB_GADGET_APPLY_SCRIPT = "/opt/km-mitm/scripts/gadget_km.sh"

MOD_NAME_TO_USAGE = {
    "CTRL": 0xE0,
    "LCTRL": 0xE0,
    "RCTRL": 0xE4,
    "SHIFT": 0xE1,
    "LSHIFT": 0xE1,
    "RSHIFT": 0xE5,
    "ALT": 0xE2,
    "LALT": 0xE2,
    "RALT": 0xE6,
    "META": 0xE3,
    "LGUI": 0xE3,
    "RGUI": 0xE7,
    "WIN": 0xE3,
}


@dataclass
class BridgeConfig:
    keyboard_hidg: str
    mouse_hidg: str
    enable_unix_socket: bool
    socket_path: str
    enable_http_control: bool
    control_host: str
    control_port: int
    control_api_key: str | None
    control_stream_interval_ms: int
    grab_devices: bool
    keyboard_by_id: str | None
    mouse_by_id: str | None
    require_physical_devices: bool
    default_mode: str
    auto_block_keyboard: bool
    auto_block_mouse: bool
    hotkey: list[str]
    emergency_esc_interval_ms: int
    inject_key_delay_ms: int
    click_hold_ms: int
    smooth_speed_x: float
    smooth_speed_y: float
    smooth_interval_ms: int
    smooth_policy: str
    raw_policy: str
    human_duration_s: float
    human_interval_ms: int
    human_jitter: float
    phys_mouse_scale_x: float
    phys_mouse_scale_y: float
    phys_mouse_accel_gain: float
    phys_mouse_accel_ref: float
    phys_mouse_accel_cap: float
    default_mouse_profile: str
    game_mouse_scale_x: float
    game_mouse_scale_y: float
    game_mouse_accel_gain: float
    game_mouse_accel_ref: float
    game_mouse_accel_cap: float
    log_level: str
    log_file: str | None
    rollover_policy: str


@dataclass
class LatestMoveTarget:
    kind: str  # smooth | human
    dx: int
    dy: int
    # smooth params
    speed_x: float
    speed_y: float
    interval_ms: int
    # human params
    duration_s: float
    jitter: float
    seq: int
    updated_ts: float


class RawCommandQueue:
    """A tiny bounded queue with drop-oldest policy (kmNet-like)."""

    def __init__(self, maxsize: int) -> None:
        self._maxsize = max(1, int(maxsize))
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)
        self._q: deque[dict[str, Any]] = deque()

    def qsize(self) -> int:
        with self._lock:
            return len(self._q)

    def clear(self) -> None:
        with self._lock:
            self._q.clear()
            self._not_empty.notify_all()

    def put_drop_oldest(self, item: dict[str, Any]) -> bool:
        """Returns True if an old item was dropped."""
        dropped = False
        with self._lock:
            if len(self._q) >= self._maxsize:
                self._q.popleft()
                dropped = True
            self._q.append(item)
            self._not_empty.notify()
        return dropped

    def get(self, timeout: float) -> dict[str, Any] | None:
        end = time.monotonic() + max(0.0, timeout)
        with self._lock:
            while not self._q:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return None
                self._not_empty.wait(timeout=remaining)
            return self._q.popleft()

    def get_nowait(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._q:
                return None
            return self._q.popleft()


class HidWriter:
    def __init__(self, path: str) -> None:
        self.path = path
        self.fd = os.open(path, os.O_WRONLY | getattr(os, "O_CLOEXEC", 0))
        self._last_reopen_ts = 0.0
        self._last_warn_ts = 0.0

    def _reopen(self) -> None:
        now = time.monotonic()
        # Avoid tight reopen loops if host is genuinely disconnected.
        if now - self._last_reopen_ts < 0.25:
            return
        self._last_reopen_ts = now
        try:
            if self.fd >= 0:
                os.close(self.fd)
        except Exception:
            pass
        self.fd = os.open(self.path, os.O_WRONLY | getattr(os, "O_CLOEXEC", 0))

    def write_report(self, report: bytes) -> None:
        def _write_all() -> None:
            total = 0
            while total < len(report):
                n = os.write(self.fd, report[total:])
                if n <= 0:
                    raise OSError(f"short write to {self.path}")
                total += n

        try:
            _write_all()
            return
        except OSError as exc:
            # Try one reopen+retry on transient gadget endpoint errors.
            if exc.errno in TRANSIENT_HID_ERRNOS:
                self._reopen()
                _write_all()
                return
            raise

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class OutputArbiter:
    """Serialize all HID outputs and merge physical + injected states."""

    def __init__(self, kbd_writer: HidWriter, mouse_writer: HidWriter, rollover_policy: str) -> None:
        self._kbd_writer = kbd_writer
        self._mouse_writer = mouse_writer
        self._lock = threading.Lock()

        self._kbd_phys = KeyboardReportState(rollover_policy=rollover_policy)
        self._kbd_inj = KeyboardReportState(rollover_policy=rollover_policy)

        self._mouse_phys = MouseReportState()
        self._mouse_inj = MouseReportState()

    def _merge_keyboard(self) -> bytes:
        mods_p, keys_p = self._kbd_phys.snapshot()
        mods_i, keys_i = self._kbd_inj.snapshot()

        merged_mods = (mods_p | mods_i) & 0xFF
        merged_keys: list[int] = []
        for usage in keys_i + keys_p:
            if usage not in merged_keys:
                merged_keys.append(usage)
            if len(merged_keys) == 6:
                break

        merged = KeyboardReportState()
        merged.set_snapshot(merged_mods, merged_keys)
        return merged.to_report()

    def _merged_mouse_buttons(self) -> int:
        return (self._mouse_phys.buttons | self._mouse_inj.buttons) & 0x07

    def _write_kbd_locked(self) -> None:
        self._kbd_writer.write_report(self._merge_keyboard())

    def _write_mouse_locked(self, dx: int = 0, dy: int = 0, wheel: int = 0) -> None:
        btn = self._merged_mouse_buttons()
        rpt = bytes([btn & 0x07, dx & 0xFF, dy & 0xFF, wheel & 0xFF])
        self._mouse_writer.write_report(rpt)

    def phys_key(self, usage: int, pressed: bool) -> None:
        with self._lock:
            if pressed:
                self._kbd_phys.press_usage(usage)
            else:
                self._kbd_phys.release_usage(usage)
            self._write_kbd_locked()

    def inj_key(self, usage: int, pressed: bool) -> None:
        with self._lock:
            if pressed:
                self._kbd_inj.press_usage(usage)
            else:
                self._kbd_inj.release_usage(usage)
            self._write_kbd_locked()

    def phys_mouse_button(self, mask: int, pressed: bool) -> None:
        with self._lock:
            self._mouse_phys.set_button(mask, pressed)
            self._write_mouse_locked(0, 0, 0)

    def inj_mouse_button(self, mask: int, pressed: bool) -> None:
        with self._lock:
            self._mouse_inj.set_button(mask, pressed)
            self._write_mouse_locked(0, 0, 0)

    def phys_mouse_move(self, dx: int, dy: int, wheel: int) -> None:
        with self._lock:
            for sx, sy, sw in split_mouse_motion(dx, dy, wheel):
                self._write_mouse_locked(sx, sy, sw)

    def inj_mouse_move(self, dx: int, dy: int, wheel: int) -> None:
        with self._lock:
            for sx, sy, sw in split_mouse_motion(dx, dy, wheel):
                self._write_mouse_locked(sx, sy, sw)

    def clear_injection_state(self) -> None:
        with self._lock:
            self._kbd_inj.clear()
            self._mouse_inj.clear_buttons()
            self._write_kbd_locked()
            self._write_mouse_locked(0, 0, 0)

    def release_all(self) -> None:
        with self._lock:
            self._kbd_inj.clear()
            self._kbd_phys.clear()
            self._mouse_inj.clear_buttons()
            self._mouse_phys.clear_buttons()
            # Best-effort; if OTG is detached, writes may fail transiently.
            try:
                self._kbd_writer.write_report(b"\x00\x00\x00\x00\x00\x00\x00\x00")
            except Exception:
                pass
            try:
                self._mouse_writer.write_report(b"\x00\x00\x00\x00")
            except Exception:
                pass


class Bridge:
    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        # Single-mode build: always run in "fusion" (passthrough + injection).
        # Mode switching and auto-block are intentionally disabled.
        self.mode = "fusion"
        self._auto_block_keyboard = False
        self._auto_block_mouse = False

        self.kbd_writer = HidWriter(cfg.keyboard_hidg)
        self.mouse_writer = HidWriter(cfg.mouse_hidg)
        self.arbiter = OutputArbiter(self.kbd_writer, self.mouse_writer, cfg.rollover_policy)

        self.stop_event = threading.Event()
        self.inject_abort_event = threading.Event()
        # kmNet-like command channel:
        # - raw_queue: small bounded queue for discrete commands (click/text/key/raw move)
        # - latest_target: overwrite slot for smooth/human continuous move
        self.raw_queue = RawCommandQueue(maxsize=16)
        self._status_lock = threading.Lock()
        self._throttle: dict[str, float] = {}

        self._pressed_phys_usages: set[int] = set()
        self._last_esc_press_ts = 0.0
        self._keyboard_path: str | None = None
        self._mouse_path: str | None = None
        self._keyboard_grabbed = False
        self._mouse_grabbed = False
        self._recent_errors: deque[str] = deque(maxlen=32)
        self._recent_events: deque[str] = deque(maxlen=64)
        self._last_rtt_ms: float | None = None
        self._last_connected_input_paths: set[str] = set()
        self._udc_warn_active = False
        self._hid_write_ready = True
        self._hid_backoff_until = 0.0
        self._last_error: str | None = None
        self._last_inject_ts: str | None = None
        # Manual selectors (by-id basename or /dev/input/eventX). Prefer by-id so replug keeps working.
        self._override_keyboard: str | None = None
        self._override_mouse: str | None = None
        # Single-profile build: keep only "game" feel.
        self.mouse_profile = "game"
        self._mouse_profiles = {
            "raw": {
                "scale_x": 1.0,
                "scale_y": 1.0,
                "accel_gain": 0.0,
                "accel_ref": 1.0,
                "accel_cap": 1.0,
            },
            "normal": {
                "scale_x": cfg.phys_mouse_scale_x,
                "scale_y": cfg.phys_mouse_scale_y,
                "accel_gain": cfg.phys_mouse_accel_gain,
                "accel_ref": cfg.phys_mouse_accel_ref,
                "accel_cap": cfg.phys_mouse_accel_cap,
            },
            "game": {
                "scale_x": cfg.game_mouse_scale_x,
                "scale_y": cfg.game_mouse_scale_y,
                "accel_gain": cfg.game_mouse_accel_gain,
                "accel_ref": cfg.game_mouse_accel_ref,
                "accel_cap": cfg.game_mouse_accel_cap,
            },
        }

        self._socket_server: SocketServer | None = None
        if cfg.enable_unix_socket:
            self._socket_server = SocketServer(SocketConfig(cfg.socket_path), self._handle_control)

        static_dir = os.path.join(os.path.dirname(__file__), "control", "static")
        self._web_server: WebControlServer | None = None
        if cfg.enable_http_control:
            self._web_server = WebControlServer(
                WebConfig(
                    host=cfg.control_host,
                    port=cfg.control_port,
                    api_key=cfg.control_api_key,
                    static_dir=static_dir,
                    stream_interval_ms=cfg.control_stream_interval_ms,
                ),
                command_handler=self._handle_control,
                status_getter=self._status_snapshot,
            )
        self._threads: list[threading.Thread] = []

        # Disable mode hotkey in single-mode build.
        self._hotkey_usages = set()
        self._apply_mouse_profile("game")

        # Latest-target overwrite slot for smooth/human move.
        self._latest_lock = threading.Lock()
        self._latest_target: LatestMoveTarget | None = None
        self._latest_seq = 0
        self._wakeup = threading.Event()
        self._rng = random.Random()

        # Raw relative move overwrite slot (for ultra-low-latency tracking).
        self._raw_move_lock = threading.Lock()
        self._raw_move: dict[str, int] | None = None  # {"dx":..,"dy":..,"wheel":..,"seq":..}
        self._raw_move_seq = 0

    def _parse_hotkey(self, names: list[str]) -> set[int]:
        usages: set[int] = set()
        for n in names:
            usage = parse_key_name_to_usage(n)
            if usage is None:
                raise ValueError(f"Invalid hotkey key name: {n}")
            usages.add(usage)
        # Empty hotkey is allowed (disables mode toggle).
        return usages

    def _throttled(self, key: str, every_s: float) -> bool:
        now = time.monotonic()
        last = self._throttle.get(key, 0.0)
        if now - last >= every_s:
            self._throttle[key] = now
            return True
        return False

    def run(self) -> None:
        devices = None
        try:
            devices = select_devices(self.cfg.keyboard_by_id, self.cfg.mouse_by_id)
            with self._status_lock:
                self._keyboard_path = devices.keyboard
                self._mouse_path = devices.mouse
        except Exception as exc:
            if self.cfg.require_physical_devices:
                raise
            LOG.warning("No physical keyboard/mouse selected; starting injection-only mode: %s", exc)
            self._record_error(f"device_select: {exc}")

        if self._socket_server:
            self._socket_server.start()
            LOG.info("Control socket ready: %s", self.cfg.socket_path)
        if self._web_server:
            self._web_server.start()
            LOG.info("Control HTTP ready: http://%s:%s", self.cfg.control_host, self.cfg.control_port)

        t_inject = threading.Thread(target=self._inject_loop, name="inject", daemon=True)
        self._threads.append(t_inject)
        t_watch = threading.Thread(target=self._device_watch_loop, name="device_watch", daemon=True)
        self._threads.append(t_watch)
        kbd_path = devices.keyboard if devices is not None else None
        mouse_path = devices.mouse if devices is not None else None
        t_kbd = threading.Thread(target=self._keyboard_loop, args=(kbd_path,), name="kbd", daemon=True)
        t_mouse = threading.Thread(target=self._mouse_loop, args=(mouse_path,), name="mouse", daemon=True)
        self._threads.extend([t_kbd, t_mouse])

        for t in self._threads:
            t.start()

        while not self.stop_event.is_set():
            for t in self._threads:
                if not t.is_alive():
                    raise RuntimeError(f"worker thread exited unexpectedly: {t.name}")
            time.sleep(0.2)

    def shutdown(self) -> None:
        self.stop_event.set()
        self.inject_abort_event.set()
        try:
            self.arbiter.release_all()
        except Exception:
            LOG.exception("release_all during shutdown failed")

        if self._socket_server:
            self._socket_server.stop()
        if self._web_server:
            self._web_server.stop()
        for t in self._threads:
            t.join(timeout=1.5)

        self.kbd_writer.close()
        self.mouse_writer.close()

    def _fatal(self, where: str, exc: Exception) -> None:
        self._record_error(f"{where}: {exc}")
        LOG.exception("Fatal in %s: %s", where, exc)
        try:
            self.arbiter.release_all()
        except Exception:
            LOG.exception("release_all after fatal failed")
        self.stop_event.set()

    def _is_transient_hid_error(self, exc: Exception) -> bool:
        return isinstance(exc, OSError) and exc.errno in TRANSIENT_HID_ERRNOS

    def _record_error(self, msg: str) -> None:
        with self._status_lock:
            self._last_error = _trim_error_text(msg)
            self._recent_errors.appendleft(
                f"{datetime.now(timezone.utc).isoformat()} {_trim_error_text(msg)}"
            )

    def _record_event(self, msg: str) -> None:
        with self._status_lock:
            self._recent_events.appendleft(
                f"{datetime.now(timezone.utc).isoformat()} {_trim_error_text(msg)}"
            )

    def _set_rtt(self, seconds: float) -> None:
        with self._status_lock:
            self._last_rtt_ms = round(max(0.0, seconds) * 1000.0, 3)

    def _note_inject(self) -> None:
        # UTC timestamp for observability.
        with self._status_lock:
            self._last_inject_ts = datetime.now(timezone.utc).isoformat()

    def _should_forward_keyboard(self) -> bool:
        # Always forward in single-mode build.
        return True

    def _should_forward_mouse(self) -> bool:
        return True

    def _can_write_hid(self) -> bool:
        with self._status_lock:
            if not self._hid_write_ready:
                return False
            return time.monotonic() >= self._hid_backoff_until

    def _mark_hid_unavailable(self, seconds: float = 0.6) -> None:
        # When gadget endpoints reset, transient E108 spam can happen even if UDC state is configured.
        # Back off briefly to reduce drops/log spam and let endpoints settle.
        with self._status_lock:
            self._hid_backoff_until = max(self._hid_backoff_until, time.monotonic() + max(0.05, seconds))

    def _toggle_mode(self) -> None:
        # Mode switching disabled.
        return

    def _check_emergency_esc(self) -> None:
        now = time.monotonic()
        window = self.cfg.emergency_esc_interval_ms / 1000.0
        if now - self._last_esc_press_ts <= window:
            LOG.warning("Emergency stop triggered by ESC x2")
            self._emergency_stop()
            self._last_esc_press_ts = 0.0
        else:
            self._last_esc_press_ts = now

    def _emergency_stop(self) -> None:
        self.inject_abort_event.set()
        self._drain_injection_queue()
        self.arbiter.clear_injection_state()
        # Also clear physical states to prevent stuck keys/buttons.
        self.arbiter.release_all()
        self._pressed_phys_usages.clear()
        time.sleep(0.01)
        self.inject_abort_event.clear()

    def _drain_injection_queue(self) -> None:
        self.raw_queue.clear()
        with self._latest_lock:
            self._latest_target = None
        with self._raw_move_lock:
            self._raw_move = None
        self._wakeup.set()

    def _handle_control(self, req: dict) -> dict:
        t0 = time.perf_counter()
        cmd = str(req.get("cmd", "")).strip()
        if not cmd:
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": False, "error": "missing cmd"}

        if cmd == "set_mode":
            # Single-mode build: always fusion.
            requested = str(req.get("mode", "")).strip().lower()
            if requested and requested != "fusion":
                return {"ok": False, "error": "mode switching disabled; only 'fusion' is supported"}
            self.mode = "fusion"
            self._auto_block_keyboard = False
            self._auto_block_mouse = False
            LOG.info("Mode request ignored (single-mode): %s -> %s", requested or "-", self.mode)
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": True, "mode": self.mode}

        if cmd == "set_auto_block":
            return {"ok": False, "error": "auto_block disabled in single-mode build"}

        if cmd == "stop":
            self._emergency_stop()
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": True, "stopped": True}

        if cmd == "set_mouse_profile":
            profile = str(req.get("profile", "")).strip().lower() or "game"
            if profile != "game":
                return {"ok": False, "error": "mouse profile locked to 'game' in this build"}
            self._apply_mouse_profile("game")
            LOG.info("Mouse profile request ignored (single-profile): %s -> game", profile)
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": True, "mouse_profile": self.mouse_profile}

        if cmd == "get_usb_gadget_env":
            env, used_path = self._read_usb_gadget_env_with_path()
            effective = self._read_effective_usb_gadget()
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": True, "path": used_path, "env": env, "effective": effective}

        if cmd == "set_usb_gadget_env":
            # For safety, only allow setting obvious string fields (no VID/PID impersonation).
            manufacturer = req.get("manufacturer")
            product = req.get("product")
            serial = req.get("serial")
            apply_now = bool(req.get("apply", False))
            if manufacturer is None and product is None and serial is None:
                return {"ok": False, "error": "provide manufacturer and/or product and/or serial"}

            env = self._read_usb_gadget_env()
            if manufacturer is not None:
                env["USB_MANUFACTURER"] = self._validate_usb_text("USB_MANUFACTURER", str(manufacturer), 64)
            if product is not None:
                env["USB_PRODUCT"] = self._validate_usb_text("USB_PRODUCT", str(product), 64)
            if serial is not None:
                env["USB_SERIAL"] = self._validate_usb_serial(str(serial))

            saved_path = self._write_usb_gadget_env(env)
            result: dict[str, Any] = {"ok": True, "saved": True, "path": saved_path, "env": env}
            if apply_now:
                applied = self._apply_usb_gadget()
                result["applied"] = applied
            result["effective"] = self._read_effective_usb_gadget()
            self._set_rtt(time.perf_counter() - t0)
            return result

        if cmd == "set_input_device":
            kind = str(req.get("kind", "")).strip().lower()
            value = str(req.get("value", "")).strip()
            if kind not in {"keyboard", "mouse"}:
                return {"ok": False, "error": "kind must be keyboard or mouse"}
            if not value:
                return {"ok": False, "error": "value required (by-id name or /dev/input/eventX or /dev/input/by-id/...)"}  # noqa: E501
            resolved = self._resolve_input_selector(value)
            if not resolved:
                return {"ok": False, "error": f"cannot resolve input selector: {value}"}
            if kind == "keyboard":
                self._override_keyboard = value
            else:
                self._override_mouse = value
            self._record_event(f"manual select: {kind}={value} -> {resolved}")
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": True, "kind": kind, "value": value, "resolved": resolved}

        if cmd == "clear_input_device":
            kind = str(req.get("kind", "")).strip().lower()
            if kind not in {"keyboard", "mouse"}:
                return {"ok": False, "error": "kind must be keyboard or mouse"}
            if kind == "keyboard":
                self._override_keyboard = None
            else:
                self._override_mouse = None
            self._record_event(f"manual select cleared: {kind}")
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": True, "kind": kind}

        if cmd in {
            "inject_key",
            "inject_text",
            "mouse_move",
            "mouse_rel",
            "mouse_move_smooth",
            "mouse_move_human",
            "mouse_click",
        }:
            if cmd == "mouse_rel":
                # A unified relative-move command:
                # mode=raw|smooth|human
                mode = str(req.get("mode", "smooth")).strip().lower()
                if mode not in {"raw", "smooth", "human"}:
                    return {"ok": False, "error": "mode must be raw, smooth or human"}
                dx = int(req.get("dx", 0))
                dy = int(req.get("dy", 0))
                # HID relative mouse semantics: +Y is down. If caller uses math coords (+Y up),
                # they can set y_up=true to invert dy.
                if bool(req.get("y_up", False)):
                    dy = -dy

                # kmNet-style: smooth/human overwrite target (do not backlog).
                if mode == "raw":
                    wheel = int(req.get("wheel", 0))
                    pol = (self.cfg.raw_policy or "overwrite").strip().lower()
                    if pol not in {"overwrite", "queue"}:
                        pol = "overwrite"
                    if pol == "overwrite":
                        with self._raw_move_lock:
                            self._raw_move_seq += 1
                            self._raw_move = {"dx": dx, "dy": dy, "wheel": wheel, "seq": self._raw_move_seq}
                        self._wakeup.set()
                    else:
                        dropped = self.raw_queue.put_drop_oldest({"cmd": "mouse_move", "dx": dx, "dy": dy, "wheel": wheel})
                        if dropped and self._throttled("raw_drop", 1.0):
                            self._record_event("warning: raw queue full, dropped oldest")
                        self._wakeup.set()
                else:
                    if mode == "smooth":
                        self._set_latest_target(
                            kind="smooth",
                            dx=dx,
                            dy=dy,
                            speed_x=float(req.get("speed_x", self.cfg.smooth_speed_x)),
                            speed_y=float(req.get("speed_y", self.cfg.smooth_speed_y)),
                            interval_ms=int(req.get("interval_ms", self.cfg.smooth_interval_ms)),
                            duration_s=float(self.cfg.human_duration_s),
                            jitter=float(self.cfg.human_jitter),
                        )
                    else:
                        self._set_latest_target(
                            kind="human",
                            dx=dx,
                            dy=dy,
                            speed_x=float(self.cfg.smooth_speed_x),
                            speed_y=float(self.cfg.smooth_speed_y),
                            interval_ms=int(req.get("interval_ms", self.cfg.human_interval_ms)),
                            duration_s=float(req.get("duration_s", self.cfg.human_duration_s)),
                            jitter=float(req.get("jitter", self.cfg.human_jitter)),
                        )
                self._set_rtt(time.perf_counter() - t0)
                return {"ok": True, "queued": True, "cmd": "mouse_rel", "mode": mode, "dx": dx, "dy": dy}
            if cmd == "mouse_move":
                dropped = self.raw_queue.put_drop_oldest(
                    {"cmd": "mouse_move", "dx": int(req.get("dx", 0)), "dy": int(req.get("dy", 0)), "wheel": int(req.get("wheel", 0))}
                )
                if dropped and self._throttled("raw_drop", 1.0):
                    self._record_event("warning: raw queue full, dropped oldest")
                self._wakeup.set()
            elif cmd == "mouse_move_smooth":
                self._set_latest_target(
                    kind="smooth",
                    dx=int(req.get("dx", 0)),
                    dy=int(req.get("dy", 0)),
                    speed_x=float(req.get("speed_x", self.cfg.smooth_speed_x)),
                    speed_y=float(req.get("speed_y", self.cfg.smooth_speed_y)),
                    interval_ms=int(req.get("interval_ms", self.cfg.smooth_interval_ms)),
                    duration_s=float(self.cfg.human_duration_s),
                    jitter=float(self.cfg.human_jitter),
                )
            elif cmd == "mouse_move_human":
                self._set_latest_target(
                    kind="human",
                    dx=int(req.get("dx", 0)),
                    dy=int(req.get("dy", 0)),
                    speed_x=float(self.cfg.smooth_speed_x),
                    speed_y=float(self.cfg.smooth_speed_y),
                    interval_ms=int(req.get("interval_ms", self.cfg.human_interval_ms)),
                    duration_s=float(req.get("duration_s", self.cfg.human_duration_s)),
                    jitter=float(req.get("jitter", self.cfg.human_jitter)),
                )
            else:
                dropped = self.raw_queue.put_drop_oldest(req)
                if dropped and self._throttled("raw_drop", 1.0):
                    self._record_event("warning: raw queue full, dropped oldest")
                self._wakeup.set()
            self._set_rtt(time.perf_counter() - t0)
            return {"ok": True, "queued": True}

        self._set_rtt(time.perf_counter() - t0)
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    def _status_snapshot(self) -> dict:
        with self._status_lock:
            keyboard_path = self._keyboard_path
            mouse_path = self._mouse_path
            keyboard_grabbed = self._keyboard_grabbed
            mouse_grabbed = self._mouse_grabbed
            errors = list(self._recent_errors)
            events = list(self._recent_events)
            rtt_ms = self._last_rtt_ms
            last_error = self._last_error
            last_inject_ts = self._last_inject_ts

        udc_available = sorted(os.listdir("/sys/class/udc")) if os.path.isdir("/sys/class/udc") else []
        udc_bound = ""
        udc_state = "unknown"
        udc_file = "/sys/kernel/config/usb_gadget/km_mitm/UDC"
        if os.path.exists(udc_file):
            try:
                with open(udc_file, "r", encoding="utf-8") as f:
                    udc_bound = f.read().strip()
            except Exception:
                udc_bound = ""
        if udc_bound:
            state_file = f"/sys/class/udc/{udc_bound}/state"
            if os.path.exists(state_file):
                try:
                    with open(state_file, "r", encoding="utf-8") as f:
                        udc_state = f.read().strip()
                except Exception:
                    udc_state = "unknown"

        connected = self._scan_connected_devices()
        selected_keyboard_info = self._find_device_info_by_path(connected.get("keyboards", []), keyboard_path)
        selected_mouse_info = self._find_device_info_by_path(connected.get("mice", []), mouse_path)
        hid_detail = self._read_hid_function_detail()
        inject_ready = (
            bool(udc_bound)
            and udc_state in {"configured", "addressed"}
            and os.path.exists(self.cfg.keyboard_hidg)
            and os.path.exists(self.cfg.mouse_hidg)
            and self._can_write_hid()
        )
        with self._latest_lock:
            lt = self._latest_target
            latest = {
                "pending": bool(lt),
                "kind": str(lt.kind) if lt else "",
                "dx": int(lt.dx) if lt else 0,
                "dy": int(lt.dy) if lt else 0,
                "interval_ms": int(lt.interval_ms) if lt else int(self.cfg.smooth_interval_ms),
                "policy": str(self.cfg.smooth_policy),
                "seq": int(lt.seq) if lt else 0,
            }
        # Backward-compatible alias (older UIs used "smooth" object).
        smooth = {
            "pending": bool(lt),
            "dx": int(lt.dx) if lt else 0,
            "dy": int(lt.dy) if lt else 0,
            "interval_ms": int(lt.interval_ms) if lt else int(self.cfg.smooth_interval_ms),
            "policy": str(self.cfg.smooth_policy),
            "seq": int(lt.seq) if lt else 0,
            "kind": str(lt.kind) if lt else "",
        }

        return {
            "mode": self.mode,
            "mouse_profile": self.mouse_profile,
            "passthrough": {
                "keyboard_forward": self._should_forward_keyboard(),
                "mouse_forward": self._should_forward_mouse(),
            },
            "policy": {
                "auto_block_keyboard": self._auto_block_keyboard,
                "auto_block_mouse": self._auto_block_mouse,
            },
            "queue_depth": self.raw_queue.qsize(),  # backward-compatible name
            "queue_len": self.raw_queue.qsize(),
            "inject_ready": inject_ready,
            "latest": latest,
            "smooth": smooth,
            "raw_policy": str(self.cfg.raw_policy),
            "raw_latest": self._raw_latest_snapshot(),
            "stopping": self.stop_event.is_set(),
            "grab": {
                "configured": self.cfg.grab_devices,
                "keyboard": keyboard_grabbed,
                "mouse": mouse_grabbed,
            },
            "require_physical_devices": self.cfg.require_physical_devices,
            "udc": {
                "available": udc_available,
                "bound": udc_bound,
                "state": udc_state,
            },
            "hid": {
                "keyboard_path": self.cfg.keyboard_hidg,
                "keyboard_ready": os.path.exists(self.cfg.keyboard_hidg),
                "mouse_path": self.cfg.mouse_hidg,
                "mouse_ready": os.path.exists(self.cfg.mouse_hidg),
                "detail": hid_detail,
            },
            "devices": {
                "keyboard": keyboard_path,
                "keyboard_exists": bool(keyboard_path and os.path.exists(keyboard_path)),
                "mouse": mouse_path,
                "mouse_exists": bool(mouse_path and os.path.exists(mouse_path)),
                "keyboard_info": selected_keyboard_info,
                "mouse_info": selected_mouse_info,
                "overrides": {
                    "keyboard": self._override_keyboard,
                    "mouse": self._override_mouse,
                },
            },
            "connected_devices": connected,
            "errors": errors,
            "events": events,
            "rtt": {"last_command_ms": rtt_ms},
            "last_error": last_error,
            "last_inject_ts": last_inject_ts,
            "last_update": datetime.now(timezone.utc).isoformat(),
        }

    def _raw_latest_snapshot(self) -> dict[str, int | bool]:
        with self._raw_move_lock:
            rm = self._raw_move
            if not rm:
                return {"pending": False, "dx": 0, "dy": 0, "wheel": 0, "seq": 0}
            return {
                "pending": True,
                "dx": int(rm.get("dx", 0)),
                "dy": int(rm.get("dy", 0)),
                "wheel": int(rm.get("wheel", 0)),
                "seq": int(rm.get("seq", 0)),
            }

    def _set_latest_target(
        self,
        kind: str,
        dx: int,
        dy: int,
        speed_x: float,
        speed_y: float,
        interval_ms: int,
        duration_s: float,
        jitter: float,
    ) -> None:
        # Policy:
        # - overwrite: always keep only latest (kmNet-like "latest wins")
        # - merge: accumulate deltas
        pol = (self.cfg.smooth_policy or "overwrite").strip().lower()
        with self._latest_lock:
            if pol == "merge" and self._latest_target is not None and self._latest_target.kind == kind:
                ndx = self._latest_target.dx + dx
                ndy = self._latest_target.dy + dy
            else:
                ndx, ndy = dx, dy
            self._latest_seq += 1
            self._latest_target = LatestMoveTarget(
                kind=kind,
                dx=int(ndx),
                dy=int(ndy),
                speed_x=float(speed_x),
                speed_y=float(speed_y),
                interval_ms=max(1, int(interval_ms)),
                duration_s=max(0.01, float(duration_s)),
                jitter=max(0.0, float(jitter)),
                seq=self._latest_seq,
                updated_ts=time.monotonic(),
            )
        self._wakeup.set()

    def _resolve_input_selector(self, selector: str) -> str | None:
        # Accept:
        # - by-id basename: usb-XXX-event-kbd / usb-XXX-event-mouse
        # - absolute by-id path: /dev/input/by-id/usb-...
        # - event path: /dev/input/eventX
        s = selector.strip()
        if not s:
            return None
        if s.startswith("/dev/input/event") and os.path.exists(s):
            return s
        if s.startswith("/dev/input/by-id/"):
            if os.path.exists(s):
                return os.path.realpath(s)
            return None
        if "/" not in s:
            p = os.path.join("/dev/input/by-id", s)
            if os.path.exists(p):
                return os.path.realpath(p)
        return None

    def _by_id_reverse_map(self) -> dict[str, list[str]]:
        # event_path -> [by-id basenames]
        m: dict[str, list[str]] = {}
        for p in glob.glob("/dev/input/by-id/*"):
            try:
                if not os.path.islink(p):
                    continue
                real = os.path.realpath(p)
                if not real.startswith("/dev/input/event"):
                    continue
                base = os.path.basename(p)
                m.setdefault(real, []).append(base)
            except Exception:
                continue
        for k in m:
            m[k].sort()
        return m

    def _read_usb_gadget_env_with_path(self) -> tuple[dict[str, str], str]:
        # Prefer the canonical location, but fall back if /etc is read-only.
        used = USB_GADGET_ENV_FILE
        for p in (USB_GADGET_ENV_FILE, USB_GADGET_ENV_FALLBACK_FILE):
            if os.path.exists(p):
                used = p
                break

        env: dict[str, str] = {}
        if not os.path.exists(used):
            return env, used
        try:
            with open(used, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                    if not k:
                        continue
                    # unquote basic shell strings
                    if (len(v) >= 2) and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                        v = v[1:-1]
                    env[k] = v
        except Exception:
            return env, used
        # Only return the safe keys we manage.
        out: dict[str, str] = {}
        for k in ("USB_MANUFACTURER", "USB_PRODUCT", "USB_SERIAL"):
            if k in env:
                out[k] = env[k]
        return out, used

    def _read_usb_gadget_env(self) -> dict[str, str]:
        env, _ = self._read_usb_gadget_env_with_path()
        return env

    def _write_usb_gadget_env(self, env: dict[str, str]) -> str:
        # Canonicalize
        manufacturer = env.get("USB_MANUFACTURER", "OrangePi")
        product = env.get("USB_PRODUCT", "KM MITM HID Bridge")
        serial = env.get("USB_SERIAL", "")
        lines = [
            "# Managed by km-mitm web UI",
            f'USB_MANUFACTURER="{self._escape_shell(manufacturer)}"',
            f'USB_PRODUCT="{self._escape_shell(product)}"',
        ]
        if serial:
            lines.append(f'USB_SERIAL="{self._escape_shell(serial)}"')
        lines.append("")

        data = "\n".join(lines)
        for target in (USB_GADGET_ENV_FILE, USB_GADGET_ENV_FALLBACK_FILE):
            d = os.path.dirname(target)
            try:
                os.makedirs(d, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    "w",
                    encoding="utf-8",
                    delete=False,
                    dir=d,
                    prefix=".km-mitm.",
                    suffix=".tmp",
                ) as tf:
                    tf.write(data)
                    tmp = tf.name
                os.replace(tmp, target)
                return target
            except OSError as exc:
                # Many appliances mount /etc read-only; fall back to /var/lib.
                if target == USB_GADGET_ENV_FILE and exc.errno in {errno.EROFS, errno.EACCES}:
                    continue
                raise
        return USB_GADGET_ENV_FALLBACK_FILE

    def _apply_usb_gadget(self) -> dict[str, Any]:
        if not os.path.exists(USB_GADGET_APPLY_SCRIPT):
            raise RuntimeError(f"apply script not found: {USB_GADGET_APPLY_SCRIPT}")
        # Run script directly; it is idempotent and binds UDC.
        cp = subprocess.run(
            ["/bin/bash", USB_GADGET_APPLY_SCRIPT],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return {
            "returncode": cp.returncode,
            "stdout": (cp.stdout or "")[-4000:],
            "stderr": (cp.stderr or "")[-4000:],
        }

    def _read_effective_usb_gadget(self) -> dict[str, str]:
        base = "/sys/kernel/config/usb_gadget/km_mitm"
        out: dict[str, str] = {}
        def _read(p: str) -> str:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return f.read().strip()
            except Exception:
                return ""
        if os.path.isdir(base):
            out["idVendor"] = _read(os.path.join(base, "idVendor"))
            out["idProduct"] = _read(os.path.join(base, "idProduct"))
            s = os.path.join(base, "strings/0x409")
            out["serialnumber"] = _read(os.path.join(s, "serialnumber"))
            out["manufacturer"] = _read(os.path.join(s, "manufacturer"))
            out["product"] = _read(os.path.join(s, "product"))
        return out

    def _validate_usb_text(self, key: str, value: str, max_len: int) -> str:
        v = value.strip()
        if not v:
            raise ValueError(f"{key} cannot be empty")
        if len(v) > max_len:
            raise ValueError(f"{key} too long (>{max_len})")
        if any(ch in v for ch in ("\n", "\r", "\0")):
            raise ValueError(f"{key} contains invalid control characters")
        return v

    def _validate_usb_serial(self, value: str) -> str:
        v = value.strip()
        if not v:
            return ""
        if len(v) > 32:
            raise ValueError("USB_SERIAL too long (>32)")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", v):
            raise ValueError("USB_SERIAL must match [A-Za-z0-9._-]+")
        return v

    def _escape_shell(self, s: str) -> str:
        # Minimal for double-quoted strings.
        return s.replace("\\", "\\\\").replace('"', '\\"')

    def _apply_mouse_profile(self, name: str) -> None:
        profile = self._mouse_profiles.get(name, self._mouse_profiles["normal"])
        self.mouse_profile = name if name in self._mouse_profiles else "normal"
        self.cfg.phys_mouse_scale_x = float(profile["scale_x"])
        self.cfg.phys_mouse_scale_y = float(profile["scale_y"])
        self.cfg.phys_mouse_accel_gain = float(profile["accel_gain"])
        self.cfg.phys_mouse_accel_ref = float(profile["accel_ref"])
        self.cfg.phys_mouse_accel_cap = float(profile["accel_cap"])

    def _device_watch_loop(self) -> None:
        while not self.stop_event.is_set():
            connected = self._scan_connected_devices()
            current_paths: set[str] = set()
            for item in connected.get("keyboards", []):
                p = item.get("path")
                if p:
                    current_paths.add(p)
            for item in connected.get("mice", []):
                p = item.get("path")
                if p:
                    current_paths.add(p)

            added = current_paths - self._last_connected_input_paths
            removed = self._last_connected_input_paths - current_paths
            self._last_connected_input_paths = current_paths

            for path in sorted(added):
                self._record_event(f"input connected: {path}")
            for path in sorted(removed):
                self._record_event(f"input removed: {path}")

            udc_state = "unknown"
            udc_bound = ""
            try:
                with open("/sys/kernel/config/usb_gadget/km_mitm/UDC", "r", encoding="utf-8") as f:
                    udc_bound = f.read().strip()
            except Exception:
                udc_bound = ""
            if udc_bound:
                st = f"/sys/class/udc/{udc_bound}/state"
                if os.path.exists(st):
                    try:
                        with open(st, "r", encoding="utf-8") as f:
                            udc_state = f.read().strip()
                    except Exception:
                        udc_state = "unknown"
            with self._status_lock:
                self._hid_write_ready = bool(udc_bound) and udc_state != "not attached"
            if udc_state == "not attached":
                if not self._udc_warn_active:
                    self._record_event("warning: OTG UDC not attached (target host disconnected)")
                    self._udc_warn_active = True
            else:
                if self._udc_warn_active:
                    self._record_event(f"info: OTG UDC state recovered ({udc_state})")
                self._udc_warn_active = False

            time.sleep(1.0)

    def _scan_connected_devices(self) -> dict[str, Any]:
        keyboards: list[dict[str, str]] = []
        mice: list[dict[str, str]] = []
        others: list[dict[str, str]] = []
        by_id = self._by_id_reverse_map()

        for path in list_devices():
            try:
                dev = InputDevice(path)

                info = {
                    "path": path,
                    "name": dev.name or "unknown",
                    "phys": dev.phys or "",
                    "uniq": dev.uniq or "",
                    "bustype": f"0x{dev.info.bustype:04x}",
                    "vendor": f"0x{dev.info.vendor:04x}",
                    "product": f"0x{dev.info.product:04x}",
                    "version": f"0x{dev.info.version:04x}",
                    "by_id": by_id.get(path, []),
                }
                tags = info["by_id"]
                if any(t.endswith("event-kbd") for t in tags):
                    keyboards.append(info)
                elif any(t.endswith("event-mouse") for t in tags):
                    mice.append(info)
                elif self._is_keyboard_device(dev):
                    keyboards.append(info)
                elif self._is_mouse_device(dev):
                    mice.append(info)
                else:
                    others.append(info)
            except Exception:
                continue

        return {
            "keyboards": keyboards,
            "mice": mice,
            "others": others,
        }

    def _find_device_info_by_path(self, items: list[dict[str, str]], path: str | None) -> dict[str, str] | None:
        if not path:
            return None
        for item in items:
            if item.get("path") == path:
                return item
        return None

    def _read_hid_function_detail(self) -> dict[str, Any]:
        base = "/sys/kernel/config/usb_gadget/km_mitm/functions"
        result: dict[str, Any] = {
            "keyboard": {"ready": False},
            "mouse": {"ready": False},
        }
        if not os.path.isdir(base):
            return result

        hid_dirs = sorted(
            os.path.join(base, name)
            for name in os.listdir(base)
            if name.startswith("hid.") and os.path.isdir(os.path.join(base, name))
        )

        def _read_field(fn_dir: str, field: str) -> str:
            fp = os.path.join(fn_dir, field)
            if not os.path.exists(fp):
                return ""
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    return f.read().strip()
            except Exception:
                return ""

        for fn_dir in hid_dirs:
            fn_name = os.path.basename(fn_dir)
            item: dict[str, Any] = {"ready": True}
            for field in ("protocol", "subclass", "report_length"):
                item[field] = _read_field(fn_dir, field)
            rep_desc = os.path.join(fn_dir, "report_desc")
            if os.path.exists(rep_desc):
                try:
                    item["report_desc_size"] = os.path.getsize(rep_desc)
                except Exception:
                    item["report_desc_size"] = 0
            item["function"] = fn_name

            length = item.get("report_length", "")
            if length == "8" and not result["keyboard"].get("ready"):
                result["keyboard"] = item
            elif length == "4" and not result["mouse"].get("ready"):
                result["mouse"] = item
            elif not result["keyboard"].get("ready"):
                result["keyboard"] = item
            elif not result["mouse"].get("ready"):
                result["mouse"] = item
        return result

    def _is_keyboard_device(self, dev: InputDevice) -> bool:
        caps = dev.capabilities(verbose=False)
        keys = set(caps.get(ecodes.EV_KEY, []))
        return ecodes.KEY_ENTER in keys and (ecodes.KEY_A in keys or ecodes.KEY_SPACE in keys)

    def _is_mouse_device(self, dev: InputDevice) -> bool:
        caps = dev.capabilities(verbose=False)
        keys = set(caps.get(ecodes.EV_KEY, []))
        rels = set(caps.get(ecodes.EV_REL, []))
        return (
            ecodes.BTN_LEFT in keys
            and ecodes.BTN_RIGHT in keys
            and ecodes.REL_X in rels
            and ecodes.REL_Y in rels
        )

    def _select_device_path(self, kind: str, preferred_path: str | None) -> str | None:
        override = self._override_keyboard if kind == "keyboard" else self._override_mouse
        if override:
            resolved = self._resolve_input_selector(override)
            if resolved and os.path.exists(resolved):
                return resolved
            if kind == "keyboard":
                self._override_keyboard = None
            else:
                self._override_mouse = None
            self._record_event(f"warning: manual select lost ({kind}={override})")

        if preferred_path and os.path.exists(preferred_path):
            return preferred_path

        try:
            selected = select_devices(self.cfg.keyboard_by_id, self.cfg.mouse_by_id)
            return selected.keyboard if kind == "keyboard" else selected.mouse
        except Exception:
            pass

        for path in sorted(list_devices()):
            try:
                dev = InputDevice(path)
                if kind == "keyboard" and self._is_keyboard_device(dev):
                    return path
                if kind == "mouse" and self._is_mouse_device(dev):
                    return path
            except Exception:
                continue
        return None

    def _keyboard_loop(self, initial_path: str | None) -> None:
        preferred = initial_path
        while not self.stop_event.is_set():
            path = self._select_device_path("keyboard", preferred)
            if not path:
                with self._status_lock:
                    self._keyboard_path = None
                    self._keyboard_grabbed = False
                time.sleep(1.0)
                continue

            dev = InputDevice(path)
            LOG.info("Keyboard input: %s (%s)", path, dev.name)
            with self._status_lock:
                self._keyboard_path = path
            preferred = path

            grabbed = False
            try:
                if self.cfg.grab_devices:
                    dev.grab()
                    grabbed = True
                    LOG.info("Keyboard grabbed")
                    with self._status_lock:
                        self._keyboard_grabbed = True

                for ev in dev.read_loop():
                    if self.stop_event.is_set():
                        return
                    if ev.type != ecodes.EV_KEY:
                        continue
                    if ev.value not in (0, 1, 2):
                        continue

                    usage = evdev_key_to_hid_usage(ev.code)
                    if usage is None:
                        continue

                    pressed = ev.value in (1, 2)
                    if ev.value == 2:
                        # Auto-repeat does not change boot report state.
                        continue

                    if pressed:
                        self._pressed_phys_usages.add(usage)
                        if usage == 0x29:  # ESC
                            self._check_emergency_esc()
                        if self._hotkey_usages and self._hotkey_usages.issubset(self._pressed_phys_usages):
                            self._toggle_mode()
                    else:
                        self._pressed_phys_usages.discard(usage)

                    if self._should_forward_keyboard() and self._can_write_hid():
                        try:
                            self.arbiter.phys_key(usage, pressed)
                        except Exception as exc:
                            if self._is_transient_hid_error(exc):
                                self._record_event(f"warning: keyboard HID write dropped ({exc})")
                                LOG.warning("Keyboard HID write dropped: %s", exc)
                                self._mark_hid_unavailable()
                                continue
                            raise
            except Exception as exc:
                disconnected = isinstance(exc, OSError) and exc.errno in (errno.ENODEV, errno.ENOENT)
                if disconnected:
                    self._record_event(f"keyboard disconnected: {path}")
                    LOG.warning("Keyboard disconnected: %s", path)
                    with self._status_lock:
                        self._keyboard_path = None
                elif self._is_transient_hid_error(exc):
                    # OTG peer may detach/re-enumerate; keep process alive and retry.
                    self._record_event(f"warning: keyboard HID write unavailable ({exc})")
                    LOG.warning("Keyboard HID temporarily unavailable: %s", exc)
                    time.sleep(0.2)
                else:
                    self._fatal("keyboard_loop", exc)
                    return
            finally:
                try:
                    if grabbed:
                        dev.ungrab()
                except Exception:
                    pass
                with self._status_lock:
                    self._keyboard_grabbed = False
            time.sleep(0.2)

    def _mouse_loop(self, initial_path: str | None) -> None:
        preferred = initial_path
        while not self.stop_event.is_set():
            path = self._select_device_path("mouse", preferred)
            if not path:
                with self._status_lock:
                    self._mouse_path = None
                    self._mouse_grabbed = False
                time.sleep(1.0)
                continue

            dev = InputDevice(path)
            LOG.info("Mouse input: %s (%s)", path, dev.name)
            with self._status_lock:
                self._mouse_path = path
            preferred = path

            grabbed = False
            try:
                if self.cfg.grab_devices:
                    dev.grab()
                    grabbed = True
                    LOG.info("Mouse grabbed")
                    with self._status_lock:
                        self._mouse_grabbed = True

                acc_dx = 0
                acc_dy = 0
                acc_wheel = 0
                for ev in dev.read_loop():
                    if self.stop_event.is_set():
                        return

                    if ev.type == ecodes.EV_KEY and ev.code in MOUSE_BUTTON_MAP:
                        if self._should_forward_mouse() and self._can_write_hid():
                            try:
                                self.arbiter.phys_mouse_button(MOUSE_BUTTON_MAP[ev.code], ev.value != 0)
                            except Exception as exc:
                                if self._is_transient_hid_error(exc):
                                    self._record_event(f"warning: mouse HID button write dropped ({exc})")
                                    LOG.warning("Mouse HID button write dropped: %s", exc)
                                    self._mark_hid_unavailable()
                                    continue
                                raise
                        continue

                    if ev.type == ecodes.EV_REL:
                        if ev.code == ecodes.REL_X:
                            acc_dx += int(ev.value)
                        elif ev.code == ecodes.REL_Y:
                            acc_dy += int(ev.value)
                        elif ev.code == ecodes.REL_WHEEL:
                            acc_wheel += int(ev.value)
                        else:
                            continue
                        continue

                    if ev.type == ecodes.EV_SYN and ev.code == ecodes.SYN_REPORT:
                        if not self._should_forward_mouse() or not self._can_write_hid():
                            acc_dx = acc_dy = acc_wheel = 0
                            continue
                        if acc_dx != 0 or acc_dy != 0 or acc_wheel != 0:
                            tx, ty = self._transform_phys_mouse_delta(acc_dx, acc_dy)
                            try:
                                self.arbiter.phys_mouse_move(tx, ty, acc_wheel)
                            except Exception as exc:
                                if self._is_transient_hid_error(exc):
                                    self._record_event(f"warning: mouse HID move dropped ({exc})")
                                    LOG.warning("Mouse HID move dropped: %s", exc)
                                    self._mark_hid_unavailable()
                                else:
                                    raise
                        acc_dx = acc_dy = acc_wheel = 0
            except Exception as exc:
                disconnected = isinstance(exc, OSError) and exc.errno in (errno.ENODEV, errno.ENOENT)
                if disconnected:
                    self._record_event(f"mouse disconnected: {path}")
                    LOG.warning("Mouse disconnected: %s", path)
                    with self._status_lock:
                        self._mouse_path = None
                elif self._is_transient_hid_error(exc):
                    # OTG peer may detach/re-enumerate; keep process alive and retry.
                    self._record_event(f"warning: mouse HID write unavailable ({exc})")
                    LOG.warning("Mouse HID temporarily unavailable: %s", exc)
                    time.sleep(0.2)
                else:
                    self._fatal("mouse_loop", exc)
                    return
            finally:
                try:
                    if grabbed:
                        dev.ungrab()
                except Exception:
                    pass
                with self._status_lock:
                    self._mouse_grabbed = False
            time.sleep(0.2)

    def _inject_loop(self) -> None:
        # Single worker that executes:
        # 1) raw queue items (bounded, drop-oldest)
        # 2) latest smooth/human target (overwrite policy, "latest wins")
        cur_seq = 0
        cur_kind = ""

        # smooth state
        rem_dx = 0
        rem_dy = 0
        speed_x = float(self.cfg.smooth_speed_x)
        speed_y = float(self.cfg.smooth_speed_y)
        interval_ms = int(self.cfg.smooth_interval_ms)
        next_step_at = time.monotonic()

        # human state
        total_dx = 0
        total_dy = 0
        human_start = 0.0
        human_duration = float(self.cfg.human_duration_s)
        human_prev_x = 0
        human_prev_y = 0
        human_jitter = float(self.cfg.human_jitter)

        while not self.stop_event.is_set():
            # Ultra-low-latency raw latest slot (if enabled).
            try:
                with self._raw_move_lock:
                    rm = self._raw_move
                    # Clear immediately; a newer command will set it again.
                    self._raw_move = None
                if rm:
                    if not self._can_write_hid():
                        if self._throttled("raw_latest_hid_unavail", 1.0):
                            self._record_event("warning: raw_latest dropped (HID not ready)")
                        time.sleep(0.005)
                    else:
                        self._inject_mouse_move(int(rm.get("dx", 0)), int(rm.get("dy", 0)), int(rm.get("wheel", 0)))
                    continue
            except Exception as exc:
                if self._is_transient_hid_error(exc):
                    if self._throttled("raw_latest_drop", 1.0):
                        self._record_event(f"warning: raw_latest dropped due to HID unavailable ({exc})")
                        LOG.warning("Raw latest dropped: HID temporarily unavailable: %s", exc)
                    self._mark_hid_unavailable()
                    continue
                self._fatal("inject_loop_raw_latest", exc)
                return

            # Always prefer raw commands if present (O(1) pop).
            cmd = self.raw_queue.get_nowait()
            if cmd is not None:
                try:
                    self._run_inject_command(cmd)
                except Exception as exc:
                    if self._is_transient_hid_error(exc):
                        if self._throttled("raw_inject_drop", 1.0):
                            self._record_event(f"warning: raw inject dropped due to HID unavailable ({exc})")
                            LOG.warning("Raw injection dropped: HID temporarily unavailable: %s", exc)
                        self._mark_hid_unavailable()
                        continue
                    self._fatal("inject_loop_raw", exc)
                    return
                continue

            # No raw command: chase latest target (smooth/human).
            with self._latest_lock:
                tgt = self._latest_target

            if tgt is None:
                # Idle: wait for new commands/targets.
                self._wakeup.wait(timeout=0.2)
                self._wakeup.clear()
                continue

            # If updated, switch immediately.
            if tgt.seq != cur_seq or tgt.kind != cur_kind:
                cur_seq = tgt.seq
                cur_kind = tgt.kind
                interval_ms = max(1, int(tgt.interval_ms))
                next_step_at = time.monotonic()
                if tgt.kind == "smooth":
                    rem_dx = int(tgt.dx)
                    rem_dy = int(tgt.dy)
                    speed_x = float(tgt.speed_x)
                    speed_y = float(tgt.speed_y)
                else:
                    total_dx = int(tgt.dx)
                    total_dy = int(tgt.dy)
                    human_start = time.monotonic()
                    human_duration = max(0.01, float(tgt.duration_s))
                    human_prev_x = 0
                    human_prev_y = 0
                    human_jitter = max(0.0, float(tgt.jitter))

            # Sleep until next tick, but wake early on new target/command.
            now = time.monotonic()
            if now < next_step_at:
                self._wakeup.wait(timeout=min(0.2, next_step_at - now))
                self._wakeup.clear()
                continue

            if not self._can_write_hid():
                if self._throttled("latest_hid_unavail", 1.0):
                    self._record_event("warning: latest move paused (HID not ready)")
                time.sleep(0.02)
                next_step_at = time.monotonic() + 0.02
                continue

            try:
                if cur_kind == "smooth":
                    if rem_dx == 0 and rem_dy == 0:
                        with self._latest_lock:
                            if self._latest_target and self._latest_target.seq == cur_seq:
                                self._latest_target = None
                        self._wakeup.clear()
                        continue

                    dt = interval_ms / 1000.0
                    max_x = max(1, int(round(abs(speed_x) * dt)))
                    max_y = max(1, int(round(abs(speed_y) * dt)))
                    step_x = 0
                    step_y = 0
                    if rem_dx:
                        step_x = int(math.copysign(min(abs(rem_dx), max_x, 127), rem_dx))
                    if rem_dy:
                        step_y = int(math.copysign(min(abs(rem_dy), max_y, 127), rem_dy))
                    if step_x or step_y:
                        self.arbiter.inj_mouse_move(step_x, step_y, 0)
                        self._note_inject()
                        rem_dx -= step_x
                        rem_dy -= step_y
                else:
                    # Human: time-based easing, interruptible on new target.
                    elapsed = time.monotonic() - human_start
                    p = 1.0 if human_duration <= 0 else min(1.0, max(0.0, elapsed / human_duration))
                    eased = p * p * (3.0 - 2.0 * p)  # smoothstep
                    desired_x = int(round(total_dx * eased))
                    desired_y = int(round(total_dy * eased))
                    step_x = desired_x - human_prev_x
                    step_y = desired_y - human_prev_y

                    # Optional jitter; keep last frame exact.
                    if human_jitter > 0.0 and p < 0.999:
                        base = max(1, abs(step_x) + abs(step_y))
                        jx = int(round(self._rng.uniform(-1.0, 1.0) * human_jitter * base * 0.35))
                        jy = int(round(self._rng.uniform(-1.0, 1.0) * human_jitter * base * 0.35))
                        # Clamp jittered step to remaining toward target.
                        remx = total_dx - human_prev_x
                        remy = total_dy - human_prev_y
                        step_x = max(-abs(remx), min(abs(remx), step_x + jx)) if remx else 0
                        step_y = max(-abs(remy), min(abs(remy), step_y + jy)) if remy else 0

                    if step_x or step_y:
                        self.arbiter.inj_mouse_move(int(step_x), int(step_y), 0)
                        self._note_inject()
                        human_prev_x += int(step_x)
                        human_prev_y += int(step_y)

                    if p >= 0.999:
                        # Force exact remainder, then clear.
                        rx = total_dx - human_prev_x
                        ry = total_dy - human_prev_y
                        if rx or ry:
                            self.arbiter.inj_mouse_move(int(rx), int(ry), 0)
                            self._note_inject()
                        with self._latest_lock:
                            if self._latest_target and self._latest_target.seq == cur_seq:
                                self._latest_target = None
                        self._wakeup.clear()
                        continue

            except Exception as exc:
                if self._is_transient_hid_error(exc):
                    if self._throttled("latest_hid_drop", 1.0):
                        self._record_event(f"warning: latest HID write dropped ({exc})")
                        LOG.warning("Latest HID write dropped: %s", exc)
                    self._mark_hid_unavailable()
                    time.sleep(0.02)
                    next_step_at = time.monotonic() + 0.02
                    continue
                self._fatal("inject_loop_latest", exc)
                return

            next_step_at = time.monotonic() + (interval_ms / 1000.0)

    def _run_inject_command(self, cmd: dict[str, Any]) -> None:
        c = cmd.get("cmd")
        if c == "inject_text":
            self._inject_text(str(cmd.get("text", "")))
            return
        if c == "inject_key":
            mods = [str(x).upper() for x in cmd.get("mods", [])]
            keys = [str(x).upper() for x in cmd.get("keys", [])]
            hold_ms = int(cmd.get("hold_ms", 40))
            self._inject_key(mods, keys, hold_ms)
            return
        if c == "mouse_move":
            self._inject_mouse_move(int(cmd.get("dx", 0)), int(cmd.get("dy", 0)), int(cmd.get("wheel", 0)))
            return
        if c == "mouse_click":
            self._inject_mouse_click(str(cmd.get("button", "left")), int(cmd.get("count", 1)))
            return

    def _sleep_ms(self, ms: int) -> None:
        time.sleep(max(0, ms) / 1000.0)

    def _transform_phys_mouse_delta(self, dx: int, dy: int) -> tuple[int, int]:
        if self.mouse_profile == "raw":
            return dx, dy
        if dx == 0 and dy == 0:
            return 0, 0

        vx = float(dx) * self.cfg.phys_mouse_scale_x
        vy = float(dy) * self.cfg.phys_mouse_scale_y

        mag = math.hypot(vx, vy)
        if self.cfg.phys_mouse_accel_gain > 0.0 and mag > 0.0:
            ref = max(1e-6, self.cfg.phys_mouse_accel_ref)
            cap = max(0.0, self.cfg.phys_mouse_accel_cap)
            ratio = min(cap, mag / ref)
            factor = 1.0 + self.cfg.phys_mouse_accel_gain * ratio
            vx *= factor
            vy *= factor

        out_x = int(round(vx))
        out_y = int(round(vy))
        if out_x == 0 and dx != 0:
            out_x = 1 if dx > 0 else -1
        if out_y == 0 and dy != 0:
            out_y = 1 if dy > 0 else -1
        return out_x, out_y

    def _assert_not_aborted(self) -> None:
        if self.inject_abort_event.is_set() or self.stop_event.is_set():
            raise RuntimeError("Injection aborted")

    def _inject_key(self, mods: list[str], keys: list[str], hold_ms: int) -> None:
        mod_usages: list[int] = []
        key_usages: list[int] = []

        for m in mods:
            usage = MOD_NAME_TO_USAGE.get(m)
            if usage is None:
                usage = parse_key_name_to_usage(m)
            if usage is None:
                raise ValueError(f"Unknown modifier: {m}")
            mod_usages.append(usage)

        for k in keys:
            usage = parse_key_name_to_usage(k)
            if usage is None:
                raise ValueError(f"Unknown key: {k}")
            key_usages.append(usage)

        self._assert_not_aborted()
        for u in mod_usages:
            self.arbiter.inj_key(u, True)
        for u in key_usages:
            self.arbiter.inj_key(u, True)
        self._note_inject()

        self._sleep_ms(hold_ms)

        for u in reversed(key_usages):
            self.arbiter.inj_key(u, False)
        for u in reversed(mod_usages):
            self.arbiter.inj_key(u, False)
        self._note_inject()

        self._sleep_ms(self.cfg.inject_key_delay_ms)

    def _inject_text(self, text: str) -> None:
        for ch in text:
            self._assert_not_aborted()
            mapped = char_to_hid(ch)
            if not mapped:
                LOG.warning("Skipping unsupported char: %r", ch)
                continue
            usage, need_shift = mapped
            if need_shift:
                self.arbiter.inj_key(0xE1, True)
            self.arbiter.inj_key(usage, True)
            self._sleep_ms(8)
            self.arbiter.inj_key(usage, False)
            if need_shift:
                self.arbiter.inj_key(0xE1, False)
            self._note_inject()
            self._sleep_ms(self.cfg.inject_key_delay_ms)

    def _inject_mouse_move(self, dx: int, dy: int, wheel: int) -> None:
        self._assert_not_aborted()
        self.arbiter.inj_mouse_move(dx, dy, wheel)
        if dx or dy or wheel:
            self._note_inject()

    def _inject_mouse_move_smooth(
        self,
        dx: int,
        dy: int,
        speed_x: float,
        speed_y: float,
        interval_ms: int,
    ) -> None:
        self._assert_not_aborted()
        path = plan_smooth_relative_motion(
            dx=dx,
            dy=dy,
            speed_x=speed_x,
            speed_y=speed_y,
            interval_ms=interval_ms,
        )
        for step_dx, step_dy in path:
            self._assert_not_aborted()
            if step_dx != 0 or step_dy != 0:
                self.arbiter.inj_mouse_move(step_dx, step_dy, 0)
            self._sleep_ms(interval_ms)

    def _inject_mouse_move_human(
        self,
        dx: int,
        dy: int,
        duration_s: float,
        interval_ms: int,
        jitter: float,
    ) -> None:
        self._assert_not_aborted()
        path = plan_human_relative_motion(
            dx=dx,
            dy=dy,
            duration_s=duration_s,
            interval_ms=interval_ms,
            jitter=jitter,
        )
        for step_dx, step_dy in path:
            self._assert_not_aborted()
            if step_dx != 0 or step_dy != 0:
                self.arbiter.inj_mouse_move(step_dx, step_dy, 0)
            self._sleep_ms(interval_ms)

    def _inject_mouse_click(self, button: str, count: int) -> None:
        button = button.lower()
        mask = {"left": 0x01, "right": 0x02, "middle": 0x04}.get(button)
        if mask is None:
            raise ValueError(f"Unknown mouse button: {button}")
        for _ in range(max(1, count)):
            self._assert_not_aborted()
            self.arbiter.inj_mouse_button(mask, True)
            self._note_inject()
            self._sleep_ms(self.cfg.click_hold_ms)
            self.arbiter.inj_mouse_button(mask, False)
            self._note_inject()
            self._sleep_ms(self.cfg.inject_key_delay_ms)


def load_config(path: str) -> BridgeConfig:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    devices = raw.get("devices", {})
    control = raw.get("control", {})
    mode = raw.get("mode", {})
    inject = raw.get("inject", {})
    profiles = raw.get("profiles", {})
    game = profiles.get("game", {})
    log = raw.get("log", {})
    hid = raw.get("hid", {})

    return BridgeConfig(
        keyboard_hidg=str(hid.get("keyboard_path", "/dev/hidg0")),
        mouse_hidg=str(hid.get("mouse_path", "/dev/hidg1")),
        enable_unix_socket=bool(control.get("enable_unix_socket", False)),
        socket_path=str(control.get("socket_path", "/run/km-mitm.sock")),
        enable_http_control=bool(control.get("enable_http_control", True)),
        control_host=str(control.get("listen_host", "0.0.0.0")),
        control_port=int(control.get("listen_port", 8787)),
        control_api_key=control.get("api_key"),
        control_stream_interval_ms=int(control.get("stream_interval_ms", 1000)),
        grab_devices=bool(devices.get("grab_devices", True)),
        keyboard_by_id=devices.get("keyboard_by_id"),
        mouse_by_id=devices.get("mouse_by_id"),
        require_physical_devices=bool(devices.get("require_physical_devices", False)),
        default_mode=str(mode.get("default", "passthrough")),
        auto_block_keyboard=bool(mode.get("auto_block_keyboard", True)),
        auto_block_mouse=bool(mode.get("auto_block_mouse", True)),
        hotkey=list(mode.get("toggle_hotkey", ["KEY_RIGHTCTRL", "KEY_RIGHTSHIFT"])),
        emergency_esc_interval_ms=int(mode.get("emergency_esc_interval_ms", 700)),
        inject_key_delay_ms=int(inject.get("key_delay_ms", 12)),
        click_hold_ms=int(inject.get("click_hold_ms", 20)),
        smooth_speed_x=float(inject.get("smooth_speed_x", 1200.0)),
        smooth_speed_y=float(inject.get("smooth_speed_y", 1200.0)),
        smooth_interval_ms=int(inject.get("smooth_interval_ms", 8)),
        smooth_policy=str(inject.get("smooth_policy", "overwrite")),
        raw_policy=str(inject.get("raw_policy", "overwrite")),
        human_duration_s=float(inject.get("human_duration_s", 1.2)),
        human_interval_ms=int(inject.get("human_interval_ms", 8)),
        human_jitter=float(inject.get("human_jitter", 0.12)),
        phys_mouse_scale_x=float(inject.get("phys_mouse_scale_x", 1.0)),
        phys_mouse_scale_y=float(inject.get("phys_mouse_scale_y", 1.0)),
        phys_mouse_accel_gain=float(inject.get("phys_mouse_accel_gain", 0.2)),
        phys_mouse_accel_ref=float(inject.get("phys_mouse_accel_ref", 8.0)),
        phys_mouse_accel_cap=float(inject.get("phys_mouse_accel_cap", 2.5)),
        default_mouse_profile=str(profiles.get("default_mouse_profile", "normal")),
        game_mouse_scale_x=float(game.get("phys_mouse_scale_x", 1.25)),
        game_mouse_scale_y=float(game.get("phys_mouse_scale_y", 1.25)),
        game_mouse_accel_gain=float(game.get("phys_mouse_accel_gain", 0.6)),
        game_mouse_accel_ref=float(game.get("phys_mouse_accel_ref", 6.0)),
        game_mouse_accel_cap=float(game.get("phys_mouse_accel_cap", 3.5)),
        log_level=str(log.get("level", "INFO")),
        log_file=log.get("file"),
        rollover_policy=str(mode.get("rollover_policy", "drop_new")),
    )


def _trim_error_text(text: str, limit: int = 180) -> str:
    clean = text.replace("\n", " ").strip()
    return clean if len(clean) <= limit else clean[: limit - 3] + "..."


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Keyboard/Mouse USB HID MITM bridge")
    p.add_argument("--config", default="config/default.yaml")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config(args.config)
    setup_logging(cfg.log_level, cfg.log_file)

    bridge = Bridge(cfg)

    def _sig_handler(_signum: int, _frame: Optional[Any]) -> None:
        bridge.stop_event.set()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        bridge.run()
    except Exception as exc:
        LOG.exception("Bridge exited due to error: %s", exc)
        try:
            bridge.arbiter.release_all()
        except Exception:
            pass
        raise
    finally:
        bridge.shutdown()


if __name__ == "__main__":
    main()
