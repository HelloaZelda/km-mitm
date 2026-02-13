from __future__ import annotations

import glob
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from evdev import InputDevice, ecodes

LOG = logging.getLogger(__name__)


@dataclass
class DeviceChoice:
    keyboard: str
    mouse: str


def _is_keyboard(dev: InputDevice) -> bool:
    caps = dev.capabilities(verbose=False)
    keys = set(caps.get(ecodes.EV_KEY, []))
    has_letters = ecodes.KEY_A in keys and ecodes.KEY_Z in keys
    has_enter = ecodes.KEY_ENTER in keys
    return has_letters and has_enter


def _is_mouse(dev: InputDevice) -> bool:
    caps = dev.capabilities(verbose=False)
    keys = set(caps.get(ecodes.EV_KEY, []))
    rels = set(caps.get(ecodes.EV_REL, []))
    return (
        ecodes.BTN_LEFT in keys
        and ecodes.BTN_RIGHT in keys
        and ecodes.REL_X in rels
        and ecodes.REL_Y in rels
    )


def _resolve_by_id(s: str) -> Optional[str]:
    p = Path("/dev/input/by-id") / s
    if p.exists():
        return os.path.realpath(str(p))
    return None


def _scan_events() -> list[str]:
    return sorted(glob.glob("/dev/input/event*"))


def _by_id_candidates(suffix: str) -> list[str]:
    base = Path("/dev/input/by-id")
    if not base.exists():
        return []
    items: list[str] = []
    for p in base.iterdir():
        name = p.name
        if name.endswith(suffix):
            items.append(name)
    return sorted(items)


def _kbd_rank(name: str) -> tuple[int, int, str]:
    # Prefer plain *-event-kbd, then if01, then other interfaces.
    m = re.search(r"-if(\d+)-event-kbd$", name)
    if m:
        idx = int(m.group(1))
        return (1 if idx == 1 else 2, idx, name)
    return (0, 0, name)


def _mouse_rank(name: str) -> tuple[int, int, str]:
    # Prefer plain *-event-mouse, then low interface index.
    m = re.search(r"-if(\d+)-event-mouse$", name)
    if m:
        idx = int(m.group(1))
        return (1, idx, name)
    return (0, 0, name)


def _pick_by_id_keyboard() -> Optional[str]:
    cands = _by_id_candidates("-event-kbd")
    if not cands:
        return None
    best = sorted(cands, key=_kbd_rank)[0]
    return _resolve_by_id(best)


def _pick_by_id_mouse() -> Optional[str]:
    cands = _by_id_candidates("-event-mouse")
    if not cands:
        return None
    best = sorted(cands, key=_mouse_rank)[0]
    return _resolve_by_id(best)


def select_devices(
    keyboard_by_id: str | None,
    mouse_by_id: str | None,
) -> DeviceChoice:
    kbd: Optional[str] = None
    mouse: Optional[str] = None

    if keyboard_by_id:
        kbd = _resolve_by_id(keyboard_by_id)
        if not kbd:
            LOG.warning("Configured keyboard_by_id not found: %s", keyboard_by_id)

    if mouse_by_id:
        mouse = _resolve_by_id(mouse_by_id)
        if not mouse:
            LOG.warning("Configured mouse_by_id not found: %s", mouse_by_id)

    if not kbd:
        kbd = _pick_by_id_keyboard()
        if kbd:
            LOG.info("Auto-selected keyboard by-id: %s", kbd)

    if not mouse:
        mouse = _pick_by_id_mouse()
        if mouse:
            LOG.info("Auto-selected mouse by-id: %s", mouse)

    if kbd and mouse:
        return DeviceChoice(kbd, mouse)

    for path in _scan_events():
        try:
            dev = InputDevice(path)
            if not kbd and _is_keyboard(dev):
                kbd = path
            if not mouse and _is_mouse(dev):
                mouse = path
        except Exception:
            continue

    if not kbd or not mouse:
        raise RuntimeError(f"Failed to select input devices. keyboard={kbd} mouse={mouse}")

    LOG.info("Selected keyboard=%s mouse=%s", kbd, mouse)
    return DeviceChoice(kbd, mouse)
