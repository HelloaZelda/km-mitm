from __future__ import annotations

from typing import Dict, Optional, Tuple

try:
    from evdev import ecodes
except Exception as exc:  # pragma: no cover
    raise RuntimeError("python-evdev is required for key mapping") from exc

# HID modifier usages (0xE0..0xE7)
MODIFIER_KEYCODES: dict[int, int] = {
    ecodes.KEY_LEFTCTRL: 0xE0,
    ecodes.KEY_LEFTSHIFT: 0xE1,
    ecodes.KEY_LEFTALT: 0xE2,
    ecodes.KEY_LEFTMETA: 0xE3,
    ecodes.KEY_RIGHTCTRL: 0xE4,
    ecodes.KEY_RIGHTSHIFT: 0xE5,
    ecodes.KEY_RIGHTALT: 0xE6,
    ecodes.KEY_RIGHTMETA: 0xE7,
}

# Mouse button bit masks for boot mouse report.
MOUSE_BUTTON_MAP: dict[int, int] = {
    ecodes.BTN_LEFT: 0x01,
    ecodes.BTN_RIGHT: 0x02,
    ecodes.BTN_MIDDLE: 0x04,
}


def _pairs() -> list[tuple[str, int]]:
    return [
        ("KEY_A", 0x04), ("KEY_B", 0x05), ("KEY_C", 0x06), ("KEY_D", 0x07),
        ("KEY_E", 0x08), ("KEY_F", 0x09), ("KEY_G", 0x0A), ("KEY_H", 0x0B),
        ("KEY_I", 0x0C), ("KEY_J", 0x0D), ("KEY_K", 0x0E), ("KEY_L", 0x0F),
        ("KEY_M", 0x10), ("KEY_N", 0x11), ("KEY_O", 0x12), ("KEY_P", 0x13),
        ("KEY_Q", 0x14), ("KEY_R", 0x15), ("KEY_S", 0x16), ("KEY_T", 0x17),
        ("KEY_U", 0x18), ("KEY_V", 0x19), ("KEY_W", 0x1A), ("KEY_X", 0x1B),
        ("KEY_Y", 0x1C), ("KEY_Z", 0x1D),
        ("KEY_1", 0x1E), ("KEY_2", 0x1F), ("KEY_3", 0x20), ("KEY_4", 0x21),
        ("KEY_5", 0x22), ("KEY_6", 0x23), ("KEY_7", 0x24), ("KEY_8", 0x25),
        ("KEY_9", 0x26), ("KEY_0", 0x27),
        ("KEY_ENTER", 0x28), ("KEY_ESC", 0x29), ("KEY_BACKSPACE", 0x2A),
        ("KEY_TAB", 0x2B), ("KEY_SPACE", 0x2C), ("KEY_MINUS", 0x2D),
        ("KEY_EQUAL", 0x2E), ("KEY_LEFTBRACE", 0x2F), ("KEY_RIGHTBRACE", 0x30),
        ("KEY_BACKSLASH", 0x31), ("KEY_HASHTILDE", 0x32), ("KEY_SEMICOLON", 0x33),
        ("KEY_APOSTROPHE", 0x34), ("KEY_GRAVE", 0x35), ("KEY_COMMA", 0x36),
        ("KEY_DOT", 0x37), ("KEY_SLASH", 0x38), ("KEY_CAPSLOCK", 0x39),
        ("KEY_F1", 0x3A), ("KEY_F2", 0x3B), ("KEY_F3", 0x3C), ("KEY_F4", 0x3D),
        ("KEY_F5", 0x3E), ("KEY_F6", 0x3F), ("KEY_F7", 0x40), ("KEY_F8", 0x41),
        ("KEY_F9", 0x42), ("KEY_F10", 0x43), ("KEY_F11", 0x44), ("KEY_F12", 0x45),
        ("KEY_SYSRQ", 0x46), ("KEY_SCROLLLOCK", 0x47), ("KEY_PAUSE", 0x48),
        ("KEY_INSERT", 0x49), ("KEY_HOME", 0x4A), ("KEY_PAGEUP", 0x4B),
        ("KEY_DELETE", 0x4C), ("KEY_END", 0x4D), ("KEY_PAGEDOWN", 0x4E),
        ("KEY_RIGHT", 0x4F), ("KEY_LEFT", 0x50), ("KEY_DOWN", 0x51), ("KEY_UP", 0x52),
        ("KEY_NUMLOCK", 0x53), ("KEY_KPSLASH", 0x54), ("KEY_KPASTERISK", 0x55),
        ("KEY_KPMINUS", 0x56), ("KEY_KPPLUS", 0x57), ("KEY_KPENTER", 0x58),
        ("KEY_KP1", 0x59), ("KEY_KP2", 0x5A), ("KEY_KP3", 0x5B), ("KEY_KP4", 0x5C),
        ("KEY_KP5", 0x5D), ("KEY_KP6", 0x5E), ("KEY_KP7", 0x5F), ("KEY_KP8", 0x60),
        ("KEY_KP9", 0x61), ("KEY_KP0", 0x62), ("KEY_KPDOT", 0x63),
        ("KEY_102ND", 0x64), ("KEY_COMPOSE", 0x65),
        ("KEY_F13", 0x68), ("KEY_F14", 0x69), ("KEY_F15", 0x6A), ("KEY_F16", 0x6B),
        ("KEY_F17", 0x6C), ("KEY_F18", 0x6D), ("KEY_F19", 0x6E), ("KEY_F20", 0x6F),
        ("KEY_F21", 0x70), ("KEY_F22", 0x71), ("KEY_F23", 0x72), ("KEY_F24", 0x73),
        ("KEY_OPEN", 0x74), ("KEY_HELP", 0x75), ("KEY_PROPS", 0x76), ("KEY_FRONT", 0x77),
        ("KEY_STOP", 0x78), ("KEY_AGAIN", 0x79), ("KEY_UNDO", 0x7A), ("KEY_CUT", 0x7B),
        ("KEY_COPY", 0x7C), ("KEY_PASTE", 0x7D), ("KEY_FIND", 0x7E), ("KEY_MUTE", 0x7F),
        ("KEY_VOLUMEUP", 0x80), ("KEY_VOLUMEDOWN", 0x81),
        ("KEY_KPCOMMA", 0x85), ("KEY_RO", 0x87), ("KEY_KATAKANAHIRAGANA", 0x88),
        ("KEY_YEN", 0x89), ("KEY_HENKAN", 0x8A), ("KEY_MUHENKAN", 0x8B),
        ("KEY_KPJPCOMMA", 0x8C), ("KEY_HANGEUL", 0x90), ("KEY_HANJA", 0x91),
        ("KEY_KATAKANA", 0x92), ("KEY_HIRAGANA", 0x93), ("KEY_ZENKAKUHANKAKU", 0x94),
        ("KEY_KPLEFTPAREN", 0xB6), ("KEY_KPRIGHTPAREN", 0xB7),
        ("KEY_LEFTCTRL", 0xE0), ("KEY_LEFTSHIFT", 0xE1), ("KEY_LEFTALT", 0xE2),
        ("KEY_LEFTMETA", 0xE3), ("KEY_RIGHTCTRL", 0xE4), ("KEY_RIGHTSHIFT", 0xE5),
        ("KEY_RIGHTALT", 0xE6), ("KEY_RIGHTMETA", 0xE7),
        ("KEY_PLAYPAUSE", 0xE8), ("KEY_STOPCD", 0xE9), ("KEY_PREVIOUSSONG", 0xEA),
        ("KEY_NEXTSONG", 0xEB), ("KEY_EJECTCD", 0xEC), ("KEY_VOLUMEUP", 0xED),
        ("KEY_VOLUMEDOWN", 0xEE), ("KEY_MUTE", 0xEF),
    ]


def _build_map() -> Dict[int, int]:
    out: Dict[int, int] = {}
    for name, usage in _pairs():
        if hasattr(ecodes, name):
            out[getattr(ecodes, name)] = usage
    return out


KEYCODE_TO_USAGE: Dict[int, int] = _build_map()

# Text injection helper map: ASCII char -> (usage, needs_shift)
CHAR_TO_HID: dict[str, tuple[int, bool]] = {
    "a": (0x04, False), "b": (0x05, False), "c": (0x06, False), "d": (0x07, False),
    "e": (0x08, False), "f": (0x09, False), "g": (0x0A, False), "h": (0x0B, False),
    "i": (0x0C, False), "j": (0x0D, False), "k": (0x0E, False), "l": (0x0F, False),
    "m": (0x10, False), "n": (0x11, False), "o": (0x12, False), "p": (0x13, False),
    "q": (0x14, False), "r": (0x15, False), "s": (0x16, False), "t": (0x17, False),
    "u": (0x18, False), "v": (0x19, False), "w": (0x1A, False), "x": (0x1B, False),
    "y": (0x1C, False), "z": (0x1D, False),
    "1": (0x1E, False), "2": (0x1F, False), "3": (0x20, False), "4": (0x21, False),
    "5": (0x22, False), "6": (0x23, False), "7": (0x24, False), "8": (0x25, False),
    "9": (0x26, False), "0": (0x27, False),
    "\n": (0x28, False), "\t": (0x2B, False), " ": (0x2C, False), "-": (0x2D, False),
    "=": (0x2E, False), "[": (0x2F, False), "]": (0x30, False), "\\": (0x31, False),
    ";": (0x33, False), "'": (0x34, False), "`": (0x35, False), ",": (0x36, False),
    ".": (0x37, False), "/": (0x38, False),
    "!": (0x1E, True), "@": (0x1F, True), "#": (0x20, True), "$": (0x21, True),
    "%": (0x22, True), "^": (0x23, True), "&": (0x24, True), "*": (0x25, True),
    "(": (0x26, True), ")": (0x27, True), "_": (0x2D, True), "+": (0x2E, True),
    "{": (0x2F, True), "}": (0x30, True), "|": (0x31, True), ":": (0x33, True),
    '"': (0x34, True), "~": (0x35, True), "<": (0x36, True), ">": (0x37, True),
    "?": (0x38, True),
}


def evdev_key_to_hid_usage(code: int) -> Optional[int]:
    return KEYCODE_TO_USAGE.get(code)


def char_to_hid(char: str) -> Optional[Tuple[int, bool]]:
    if len(char) != 1:
        return None
    if "A" <= char <= "Z":
        lower = char.lower()
        if lower in CHAR_TO_HID:
            usage, _ = CHAR_TO_HID[lower]
            return usage, True
    return CHAR_TO_HID.get(char)


def parse_key_name_to_usage(name: str) -> Optional[int]:
    """Accept names like A, ENTER, KEY_ENTER, LEFTCTRL, RIGHTSHIFT."""
    normalized = name.strip().upper()
    if len(normalized) == 1 and "A" <= normalized <= "Z":
        normalized = f"KEY_{normalized}"
    elif normalized in {str(i) for i in range(10)}:
        normalized = f"KEY_{normalized}"
    elif not normalized.startswith("KEY_"):
        normalized = f"KEY_{normalized}"

    if hasattr(ecodes, normalized):
        return KEYCODE_TO_USAGE.get(getattr(ecodes, normalized))
    return None
