"""Linux evdev keycodes, key-name parsing, and ASCII -> keystroke mapping.

Keycodes are layout-independent at the kernel level; what a keycode *produces*
depends on the compositor's active XKB layout. The ASCII table here assumes a
US-style layout, which is why type_text falls back to a clipboard paste for
anything it cannot express (see input.py).
"""

from __future__ import annotations

KEY: dict[str, int] = {
    "reserved": 0, "esc": 1, "escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6,
    "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "minus": 12, "equal": 13, "backspace": 14, "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21,
    "u": 22, "i": 23, "o": 24, "p": 25,
    "leftbrace": 26, "bracketleft": 26, "rightbrace": 27, "bracketright": 27,
    "enter": 28, "return": 28, "kpenter": 96,
    "leftctrl": 29, "ctrl": 29, "control": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35,
    "j": 36, "k": 37, "l": 38,
    "semicolon": 39, "apostrophe": 40, "quote": 40, "grave": 41, "backtick": 41,
    "leftshift": 42, "shift": 42,
    "backslash": 43,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    "comma": 51, "dot": 52, "period": 52, "slash": 53,
    "rightshift": 54, "kpasterisk": 55,
    "leftalt": 56, "alt": 56, "space": 57, "capslock": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68,
    "numlock": 69, "scrolllock": 70,
    "kp7": 71, "kp8": 72, "kp9": 73, "kpminus": 74,
    "kp4": 75, "kp5": 76, "kp6": 77, "kpplus": 78,
    "kp1": 79, "kp2": 80, "kp3": 81, "kp0": 82, "kpdot": 83,
    "f11": 87, "f12": 88,
    "rightctrl": 97, "kpslash": 98, "sysrq": 99, "printscreen": 99, "print": 99,
    "rightalt": 100, "altgr": 100,
    "home": 102, "up": 103, "pageup": 104, "pgup": 104,
    "left": 105, "right": 106, "end": 107,
    "down": 108, "pagedown": 109, "pgdn": 109,
    "insert": 110, "delete": 111, "del": 111,
    "mute": 113, "volumedown": 114, "volumeup": 115, "power": 116,
    "pause": 119,
    "leftmeta": 125, "meta": 125, "super": 125, "win": 125, "cmd": 125,
    "rightmeta": 126, "compose": 127, "menu": 127,
    "stop": 128, "again": 129, "undo": 131, "front": 132,
    "copy": 133, "open": 134, "paste": 135, "find": 136, "cut": 137,
    "help": 138,
    "f13": 183, "f14": 184, "f15": 185, "f16": 186, "f17": 187, "f18": 188,
    "f19": 189, "f20": 190, "f21": 191, "f22": 192, "f23": 193, "f24": 194,
    "playpause": 164, "nextsong": 163, "previoussong": 165, "stopcd": 166,
    "brightnessdown": 224, "brightnessup": 225,
}

#: Modifier aliases resolved when parsing a combination like "ctrl+shift+t".
MODIFIERS = {
    "ctrl": 29, "control": 29, "leftctrl": 29, "rightctrl": 97,
    "shift": 42, "leftshift": 42, "rightshift": 54,
    "alt": 56, "leftalt": 56, "rightalt": 100, "altgr": 100,
    "super": 125, "meta": 125, "win": 125, "cmd": 125,
    "leftmeta": 125, "rightmeta": 126,
}

KEY_LEFTSHIFT = 42

#: ASCII character -> (keycode, needs_shift), assuming a US layout.
_UNSHIFTED = {
    "a": "a", "b": "b", "c": "c", "d": "d", "e": "e", "f": "f", "g": "g",
    "h": "h", "i": "i", "j": "j", "k": "k", "l": "l", "m": "m", "n": "n",
    "o": "o", "p": "p", "q": "q", "r": "r", "s": "s", "t": "t", "u": "u",
    "v": "v", "w": "w", "x": "x", "y": "y", "z": "z",
    "1": "1", "2": "2", "3": "3", "4": "4", "5": "5",
    "6": "6", "7": "7", "8": "8", "9": "9", "0": "0",
    "-": "minus", "=": "equal", "[": "leftbrace", "]": "rightbrace",
    ";": "semicolon", "'": "apostrophe", "`": "grave", "\\": "backslash",
    ",": "comma", ".": "dot", "/": "slash", " ": "space",
    "\n": "enter", "\t": "tab",
}

_SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
    "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
    "_": "minus", "+": "equal", "{": "leftbrace", "}": "rightbrace",
    ":": "semicolon", '"': "apostrophe", "~": "grave", "|": "backslash",
    "<": "comma", ">": "dot", "?": "slash",
}


def char_to_keystroke(ch: str) -> tuple[int, bool] | None:
    """Map a character to (keycode, shift). Returns None if unmappable."""
    if ch in _UNSHIFTED:
        return KEY[_UNSHIFTED[ch]], False
    if ch in _SHIFTED:
        return KEY[_SHIFTED[ch]], True
    if ch.isupper() and ch.lower() in _UNSHIFTED:
        return KEY[_UNSHIFTED[ch.lower()]], True
    return None


def is_typeable(text: str) -> bool:
    return all(char_to_keystroke(c) is not None for c in text)


def parse_combo(combo: str) -> tuple[list[int], int]:
    """Parse 'ctrl+shift+t' into ([modifier codes], main keycode)."""
    parts = [p.strip().lower() for p in combo.replace("-", "+").split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Empty key combination: {combo!r}")

    # A trailing literal '+' (e.g. "ctrl++") collapses to an equal sign.
    if combo.rstrip().endswith("+") and len(parts) >= 1:
        parts.append("equal")

    *modifier_names, key_name = parts
    modifiers = []
    for name in modifier_names:
        if name not in MODIFIERS:
            raise ValueError(
                f"Unknown modifier {name!r} in {combo!r}. "
                f"Valid modifiers: {', '.join(sorted(set(MODIFIERS)))}"
            )
        modifiers.append(MODIFIERS[name])

    code = KEY.get(key_name)
    if code is None:
        # Allow single printable characters as the final key.
        stroke = char_to_keystroke(key_name) if len(key_name) == 1 else None
        if stroke is None:
            raise ValueError(
                f"Unknown key {key_name!r} in {combo!r}. "
                "Use names like 'enter', 'tab', 'f5', 'left', or a single character."
            )
        code, needs_shift = stroke
        if needs_shift and KEY_LEFTSHIFT not in modifiers:
            modifiers.append(KEY_LEFTSHIFT)
    return modifiers, code


def parse_sequence(spec: str) -> list[tuple[list[int], int]]:
    """Parse a space-separated sequence of combos, e.g. 'ctrl+a Delete'."""
    return [parse_combo(part) for part in spec.split() if part]


#: Names accepted for the key tool, surfaced in the tool description.
KEY_NAMES = sorted(set(KEY) | set(MODIFIERS))
