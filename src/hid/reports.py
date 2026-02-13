from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Iterable, List

MAX_BOOT_KEYS = 6


MOD_USAGE_TO_BIT = {
    0xE0: 0x01,  # LeftCtrl
    0xE1: 0x02,  # LeftShift
    0xE2: 0x04,  # LeftAlt
    0xE3: 0x08,  # LeftMeta
    0xE4: 0x10,  # RightCtrl
    0xE5: 0x20,  # RightShift
    0xE6: 0x40,  # RightAlt
    0xE7: 0x80,  # RightMeta
}


@dataclass
class KeyboardReportState:
    """Boot keyboard state: modifiers + up to 6 non-modifier key usages."""

    rollover_policy: str = "drop_new"
    _mods: int = 0
    _keys: List[int] = field(default_factory=list)

    def press_usage(self, usage: int) -> bool:
        if usage in MOD_USAGE_TO_BIT:
            self._mods |= MOD_USAGE_TO_BIT[usage]
            return True

        if usage in self._keys:
            return True

        if len(self._keys) < MAX_BOOT_KEYS:
            self._keys.append(usage)
            return True

        if self.rollover_policy == "drop_oldest":
            self._keys.pop(0)
            self._keys.append(usage)
            return True

        # drop_new (default)
        return False

    def release_usage(self, usage: int) -> None:
        if usage in MOD_USAGE_TO_BIT:
            self._mods &= ~MOD_USAGE_TO_BIT[usage]
            return
        if usage in self._keys:
            self._keys.remove(usage)

    def set_mod_bit(self, bitmask: int, pressed: bool) -> None:
        if pressed:
            self._mods |= bitmask
        else:
            self._mods &= ~bitmask

    def clear(self) -> None:
        self._mods = 0
        self._keys.clear()

    def snapshot(self) -> tuple[int, list[int]]:
        return self._mods, list(self._keys)

    def set_snapshot(self, mods: int, keys: Iterable[int]) -> None:
        self._mods = mods & 0xFF
        unique: list[int] = []
        for k in keys:
            if k not in unique:
                unique.append(k)
        self._keys = unique[:MAX_BOOT_KEYS]

    def to_report(self) -> bytes:
        buf = [0] * 8
        buf[0] = self._mods & 0xFF
        for i, k in enumerate(self._keys[:MAX_BOOT_KEYS]):
            buf[2 + i] = k & 0xFF
        return bytes(buf)


@dataclass
class MouseReportState:
    """Boot mouse state: buttons, relative x/y/wheel deltas."""

    buttons: int = 0

    def set_button(self, mask: int, pressed: bool) -> None:
        if pressed:
            self.buttons |= mask
        else:
            self.buttons &= ~mask

    def clear_buttons(self) -> None:
        self.buttons = 0

    def make_report(self, dx: int = 0, dy: int = 0, wheel: int = 0) -> bytes:
        return bytes([
            self.buttons & 0x07,
            _clamp_i8(dx),
            _clamp_i8(dy),
            _clamp_i8(wheel),
        ])


def _clamp_i8(val: int) -> int:
    if val < -127:
        val = -127
    elif val > 127:
        val = 127
    return val & 0xFF


def split_i8_chunks(value: int) -> list[int]:
    """Split a signed integer into steps within [-127, 127]."""
    out: list[int] = []
    rem = value
    while rem > 127:
        out.append(127)
        rem -= 127
    while rem < -127:
        out.append(-127)
        rem += 127
    if rem != 0 or not out:
        out.append(rem)
    return out


def split_mouse_motion(dx: int, dy: int, wheel: int = 0) -> list[tuple[int, int, int]]:
    """Split motion into boot-mouse compliant packets."""
    xs = split_i8_chunks(dx)
    ys = split_i8_chunks(dy)
    ws = split_i8_chunks(wheel)
    n = max(len(xs), len(ys), len(ws))

    def pad(values: list[int]) -> list[int]:
        return values + [0] * (n - len(values))

    px, py, pw = pad(xs), pad(ys), pad(ws)
    return [(px[i], py[i], pw[i]) for i in range(n)]


def plan_smooth_relative_motion(
    dx: int,
    dy: int,
    speed_x: float = 1200.0,
    speed_y: float = 1200.0,
    interval_ms: int = 8,
) -> list[tuple[int, int]]:
    """
    Plan a smooth relative motion path.

    - dx/dy: target relative displacement.
    - speed_x/speed_y: units per second (relative mouse counts/s).
    - interval_ms: interval between packets.

    Returns per-tick (step_dx, step_dy), summing exactly to (dx, dy).
    """
    if dx == 0 and dy == 0:
        return [(0, 0)]
    if interval_ms <= 0:
        raise ValueError("interval_ms must be > 0")
    if speed_x <= 0 or speed_y <= 0:
        raise ValueError("speed_x and speed_y must be > 0")

    tick_s = interval_ms / 1000.0
    x_per_tick = max(speed_x * tick_s, 1e-6)
    y_per_tick = max(speed_y * tick_s, 1e-6)

    steps_x = math.ceil(abs(dx) / x_per_tick) if dx != 0 else 1
    steps_y = math.ceil(abs(dy) / y_per_tick) if dy != 0 else 1
    steps = max(1, steps_x, steps_y)

    path: list[tuple[int, int]] = []
    prev_x = 0
    prev_y = 0
    for i in range(1, steps + 1):
        cur_x = round(dx * i / steps)
        cur_y = round(dy * i / steps)
        step_dx = cur_x - prev_x
        step_dy = cur_y - prev_y
        path.append((step_dx, step_dy))
        prev_x = cur_x
        prev_y = cur_y

    return path


def plan_human_relative_motion(
    dx: int,
    dy: int,
    duration_s: float = 1.2,
    interval_ms: int = 8,
    jitter: float = 0.12,
    seed: int | None = None,
) -> list[tuple[int, int]]:
    """
    Plan a human-like relative motion in second-level mode.

    - duration_s: total movement duration in seconds.
    - interval_ms: report interval in ms.
    - jitter: normalized random perturbation magnitude [0.0, 0.5].
    """
    if dx == 0 and dy == 0:
        return [(0, 0)]
    if duration_s <= 0:
        raise ValueError("duration_s must be > 0")
    if interval_ms <= 0:
        raise ValueError("interval_ms must be > 0")
    if jitter < 0:
        raise ValueError("jitter must be >= 0")

    ticks = max(1, int(round(duration_s * 1000.0 / interval_ms)))
    rng = random.Random(seed)

    # Minimum-jerk profile: smooth accelerate then decelerate.
    base: list[float] = []
    for i in range(1, ticks + 1):
        t = i / ticks
        s = 10 * (t ** 3) - 15 * (t ** 4) + 6 * (t ** 5)
        if jitter > 0:
            s += (rng.uniform(-jitter, jitter) * (1.0 / ticks))
        base.append(s)

    # Clamp and enforce monotonic increasing cumulative ratio.
    cum: list[float] = []
    prev = 0.0
    for s in base:
        s = min(max(s, prev), 1.0)
        cum.append(s)
        prev = s
    cum[-1] = 1.0

    path: list[tuple[int, int]] = []
    prev_x = 0
    prev_y = 0
    for s in cum:
        cur_x = round(dx * s)
        cur_y = round(dy * s)
        step_dx = cur_x - prev_x
        step_dy = cur_y - prev_y
        path.append((step_dx, step_dy))
        prev_x = cur_x
        prev_y = cur_y

    return path


def release_all_keyboard_report() -> bytes:
    return b"\x00\x00\x00\x00\x00\x00\x00\x00"


def release_all_mouse_report() -> bytes:
    return b"\x00\x00\x00\x00"
