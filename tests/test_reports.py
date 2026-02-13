from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.hid.reports import (
    KeyboardReportState,
    MouseReportState,
    plan_human_relative_motion,
    plan_smooth_relative_motion,
    split_mouse_motion,
)


def test_keyboard_press_release_and_mods() -> None:
    st = KeyboardReportState()

    st.press_usage(0xE1)  # Left Shift modifier
    st.press_usage(0x04)  # A
    rpt = st.to_report()

    assert rpt[0] == 0x02
    assert rpt[2] == 0x04

    st.release_usage(0x04)
    st.release_usage(0xE1)
    assert st.to_report() == b"\x00\x00\x00\x00\x00\x00\x00\x00"


def test_keyboard_rollover_drop_new() -> None:
    st = KeyboardReportState(rollover_policy="drop_new")
    for u in [0x04, 0x05, 0x06, 0x07, 0x08, 0x09]:
        assert st.press_usage(u)
    assert not st.press_usage(0x0A)
    assert st.to_report()[2:8] == bytes([0x04, 0x05, 0x06, 0x07, 0x08, 0x09])


def test_release_all_like_behavior() -> None:
    st = KeyboardReportState()
    st.press_usage(0xE0)
    st.press_usage(0x04)
    st.clear()
    assert st.to_report() == b"\x00\x00\x00\x00\x00\x00\x00\x00"

    mouse = MouseReportState()
    mouse.set_button(0x01, True)
    mouse.clear_buttons()
    assert mouse.make_report(0, 0, 0) == b"\x00\x00\x00\x00"


def test_mouse_split_motion() -> None:
    packets = split_mouse_motion(300, -260, 0)
    assert packets[0] == (127, -127, 0)
    assert packets[1] == (127, -127, 0)
    assert packets[2] == (46, -6, 0)


def test_smooth_motion_preserves_total_delta() -> None:
    path = plan_smooth_relative_motion(321, -157, speed_x=1000.0, speed_y=700.0, interval_ms=10)
    total_x = sum(x for x, _ in path)
    total_y = sum(y for _, y in path)
    assert total_x == 321
    assert total_y == -157


def test_smooth_motion_speed_affects_steps() -> None:
    slow = plan_smooth_relative_motion(400, 0, speed_x=400.0, speed_y=400.0, interval_ms=10)
    fast = plan_smooth_relative_motion(400, 0, speed_x=2000.0, speed_y=2000.0, interval_ms=10)
    assert len(slow) > len(fast)


def test_human_motion_preserves_total_delta() -> None:
    path = plan_human_relative_motion(500, -220, duration_s=1.2, interval_ms=8, jitter=0.0, seed=7)
    assert sum(x for x, _ in path) == 500
    assert sum(y for _, y in path) == -220


def test_human_motion_duration_affects_steps() -> None:
    short_path = plan_human_relative_motion(300, 120, duration_s=0.6, interval_ms=8, jitter=0.0, seed=7)
    long_path = plan_human_relative_motion(300, 120, duration_s=2.0, interval_ms=8, jitter=0.0, seed=7)
    assert len(long_path) > len(short_path)
