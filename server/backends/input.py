"""Pointer and keyboard injection.

Backends, in preference order:

1. ``uinput``  - a virtual absolute-positioning device created directly by this
   process. Works identically on Wayland and X11, on any compositor, and is
   immune to pointer acceleration so absolute moves land exactly.
2. ``ydotool`` - same idea via the ydotoold daemon. Its absolute mode is
   acceleration-sensitive, so it is used only as a fallback.
3. ``xdotool`` - X11 only, but exact and dependency-light there.
"""

from __future__ import annotations

import os
import threading
import time

import geometry
from platform_detect import WAYLAND, has, run, session_type, uinput_writable, ydotool_socket

from . import keymap
from .uinput_driver import (
    BTN_EXTRA, BTN_LEFT, BTN_MIDDLE, BTN_RIGHT, BTN_SIDE,
    UinputDevice, UinputError,
)

BUTTONS = {
    "left": BTN_LEFT,
    "right": BTN_RIGHT,
    "middle": BTN_MIDDLE,
    "back": BTN_SIDE,
    "forward": BTN_EXTRA,
}

_XDOTOOL_BUTTONS = {"left": 1, "middle": 2, "right": 3, "back": 8, "forward": 9}


class InputError(RuntimeError):
    pass


class InputBackend:
    name = "none"

    def move(self, x: int, y: int) -> None: ...
    def button(self, name: str, pressed: bool) -> None: ...
    def scroll(self, dx: int, dy: int) -> None: ...
    def key_down(self, code: int) -> None: ...
    def key_up(self, code: int) -> None: ...
    def close(self) -> None: ...


# ------------------------------------------------------------------- uinput


class UinputBackend(InputBackend):
    name = "uinput"

    def __init__(self):
        self._device = UinputDevice()
        self._lock = threading.Lock()

    def move(self, x: int, y: int) -> None:
        fx, fy = geometry.to_fraction(x, y)
        with self._lock:
            self._device.move_abs(fx, fy)

    def button(self, name: str, pressed: bool) -> None:
        code = BUTTONS.get(name)
        if code is None:
            raise InputError(f"Unknown mouse button: {name}")
        with self._lock:
            self._device.button(code, pressed)

    def scroll(self, dx: int, dy: int) -> None:
        with self._lock:
            self._device.scroll(dx, dy)

    def key_down(self, code: int) -> None:
        with self._lock:
            self._device.key(code, True)

    def key_up(self, code: int) -> None:
        with self._lock:
            self._device.key(code, False)

    def close(self) -> None:
        self._device.close()


# ------------------------------------------------------------------ ydotool


class YdotoolBackend(InputBackend):
    name = "ydotool"

    def __init__(self):
        socket = ydotool_socket()
        if not socket:
            raise InputError("ydotoold is not running")
        self._env = dict(os.environ, YDOTOOL_SOCKET=socket)

    def _run(self, *args: str) -> None:
        import subprocess

        proc = subprocess.run(
            ["ydotool", *args], capture_output=True, env=self._env, timeout=15
        )
        if proc.returncode != 0:
            raise InputError(
                f"ydotool {' '.join(args)} failed: "
                f"{proc.stderr.decode('utf-8', 'replace').strip()}"
            )

    def move(self, x: int, y: int) -> None:
        self._run("mousemove", "--absolute", "-x", str(x), "-y", str(y))

    def button(self, name: str, pressed: bool) -> None:
        index = {"left": 0x00, "right": 0x01, "middle": 0x02}.get(name)
        if index is None:
            raise InputError(f"ydotool cannot press button: {name}")
        flag = 0x40 if pressed else 0x80
        self._run("click", f"0x{index | flag:02X}")

    def scroll(self, dx: int, dy: int) -> None:
        self._run("mousemove", "--wheel", "-x", str(dx), "-y", str(dy))

    def key_down(self, code: int) -> None:
        self._run("key", f"{code}:1")

    def key_up(self, code: int) -> None:
        self._run("key", f"{code}:0")


# ------------------------------------------------------------------ xdotool


class XdotoolBackend(InputBackend):
    name = "xdotool"

    def _run(self, *args: str) -> None:
        proc = run(["xdotool", *args], timeout=15)
        if proc.returncode != 0:
            raise InputError(
                f"xdotool {' '.join(args)} failed: "
                f"{proc.stderr.decode('utf-8', 'replace').strip()}"
            )

    def move(self, x: int, y: int) -> None:
        self._run("mousemove", "--sync", str(x), str(y))

    def button(self, name: str, pressed: bool) -> None:
        index = _XDOTOOL_BUTTONS.get(name)
        if index is None:
            raise InputError(f"Unknown mouse button: {name}")
        self._run("mousedown" if pressed else "mouseup", str(index))

    def scroll(self, dx: int, dy: int) -> None:
        for _ in range(abs(dy)):
            self._run("click", "4" if dy > 0 else "5")
        for _ in range(abs(dx)):
            self._run("click", "7" if dx > 0 else "6")

    # xdotool speaks X keysyms, not evdev codes; map back through our table.
    _CODE_TO_KEYSYM = {
        29: "ctrl", 97: "ctrl", 42: "shift", 54: "shift",
        56: "alt", 100: "alt", 125: "super", 126: "super",
        28: "Return", 15: "Tab", 14: "BackSpace", 1: "Escape",
        57: "space", 111: "Delete", 102: "Home", 107: "End",
        103: "Up", 108: "Down", 105: "Left", 106: "Right",
        104: "Prior", 109: "Next",
    }

    def _keysym(self, code: int) -> str:
        if code in self._CODE_TO_KEYSYM:
            return self._CODE_TO_KEYSYM[code]
        for name, value in keymap.KEY.items():
            if value == code and len(name) == 1:
                return name
            if value == code and name.startswith("f") and name[1:].isdigit():
                return name.upper()
        raise InputError(f"No X keysym mapping for evdev code {code}")

    def key_down(self, code: int) -> None:
        self._run("keydown", self._keysym(code))

    def key_up(self, code: int) -> None:
        self._run("keyup", self._keysym(code))


# -------------------------------------------------------------- backend choice


_backend: InputBackend | None = None
_backend_error: str | None = None
_backend_lock = threading.Lock()
_preference = "auto"


def set_preference(name: str | None) -> None:
    """Set the backend every later get_backend() call will honour."""
    global _preference
    with _backend_lock:
        _preference = (name or "auto").strip().lower() or "auto"


def get_backend(preferred: str | None = None) -> InputBackend:
    global _backend, _backend_error
    with _backend_lock:
        preferred = preferred or _preference
        if _backend is not None:
            return _backend
        if _backend_error is not None:
            raise InputError(_backend_error)

        attempts: list[tuple[str, callable]] = []
        if preferred in ("auto", "uinput") and uinput_writable():
            attempts.append(("uinput", UinputBackend))
        if preferred in ("auto", "ydotool") and has("ydotool"):
            attempts.append(("ydotool", YdotoolBackend))
        if preferred in ("auto", "xdotool") and has("xdotool") and session_type() != WAYLAND:
            attempts.append(("xdotool", XdotoolBackend))

        errors = []
        for name, factory in attempts:
            try:
                _backend = factory()
                return _backend
            except (InputError, UinputError, OSError) as exc:
                errors.append(f"{name}: {exc}")

        _backend_error = _no_backend_message(errors)
        raise InputError(_backend_error)


def _no_backend_message(errors: list[str]) -> str:
    lines = ["No usable input backend."]
    if _preference not in ("auto", "uinput", "ydotool", "xdotool"):
        lines.append(
            f"The configured input backend {_preference!r} is not recognised; "
            "use 'auto', 'uinput', 'ydotool', or 'xdotool'."
        )
    elif _preference != "auto":
        lines.append(
            f"Only the {_preference!r} backend was tried because it is pinned "
            "in settings. Set the input backend to 'auto' to try the others."
        )
    if errors:
        lines.append("Tried:")
        lines.extend(f"  - {e}" for e in errors)
    lines.append("")
    lines.append("To enable input control, do one of:")
    lines.append("  1. Grant access to /dev/uinput (recommended, no daemon needed):")
    lines.append("     sudo scripts/install-uinput-rule.sh")
    lines.append("  2. Install and start ydotoold:")
    lines.append("     sudo apt install ydotool && systemctl --user enable --now ydotoold")
    if session_type() == WAYLAND:
        lines.append("")
        lines.append("Note: xdotool cannot inject input into Wayland compositors.")
    return "\n".join(lines)


def reset_backend() -> None:
    """Drop the cached backend, e.g. after permissions change."""
    global _backend, _backend_error
    with _backend_lock:
        if _backend is not None:
            _backend.close()
        _backend = None
        _backend_error = None


# --------------------------------------------------------------- high level ops


def move(x: int, y: int) -> None:
    get_backend().move(x, y)


def click(x: int | None = None, y: int | None = None, button: str = "left",
          count: int = 1, delay: float = 0.06) -> None:
    backend = get_backend()
    if x is not None and y is not None:
        backend.move(x, y)
        time.sleep(0.05)
    for i in range(count):
        if i:
            time.sleep(delay)
        backend.button(button, True)
        time.sleep(0.02)
        backend.button(button, False)


def drag(from_x: int, from_y: int, to_x: int, to_y: int,
         button: str = "left", steps: int = 24) -> None:
    """Press, move in increments, release.

    Intermediate steps matter: many toolkits start a drag only after seeing
    motion while the button is held, and ignore a single teleporting jump.
    """
    backend = get_backend()
    backend.move(from_x, from_y)
    time.sleep(0.08)
    backend.button(button, True)
    time.sleep(0.08)
    for i in range(1, steps + 1):
        t = i / steps
        backend.move(
            round(from_x + (to_x - from_x) * t),
            round(from_y + (to_y - from_y) * t),
        )
        time.sleep(0.012)
    time.sleep(0.08)
    backend.button(button, False)


def scroll(x: int | None = None, y: int | None = None,
           direction: str = "down", amount: int = 3) -> None:
    backend = get_backend()
    if x is not None and y is not None:
        backend.move(x, y)
        time.sleep(0.05)
    dx = dy = 0
    if direction == "up":
        dy = amount
    elif direction == "down":
        dy = -amount
    elif direction == "right":
        dx = amount
    elif direction == "left":
        dx = -amount
    else:
        raise InputError(f"Unknown scroll direction: {direction}")
    backend.scroll(dx, dy)


def press_combo(combo: str, hold: float = 0.03) -> None:
    modifiers, code = keymap.parse_combo(combo)
    backend = get_backend()
    for mod in modifiers:
        backend.key_down(mod)
        time.sleep(0.012)
    backend.key_down(code)
    time.sleep(hold)
    backend.key_up(code)
    for mod in reversed(modifiers):
        time.sleep(0.008)
        backend.key_up(mod)


def press_sequence(spec: str, gap: float = 0.06) -> None:
    for i, (modifiers, code) in enumerate(keymap.parse_sequence(spec)):
        if i:
            time.sleep(gap)
        backend = get_backend()
        for mod in modifiers:
            backend.key_down(mod)
            time.sleep(0.012)
        backend.key_down(code)
        time.sleep(0.03)
        backend.key_up(code)
        for mod in reversed(modifiers):
            time.sleep(0.008)
            backend.key_up(mod)


def hold_keys(combo: str, duration: float) -> None:
    modifiers, code = keymap.parse_combo(combo)
    backend = get_backend()
    for mod in modifiers:
        backend.key_down(mod)
    backend.key_down(code)
    time.sleep(duration)
    backend.key_up(code)
    for mod in reversed(modifiers):
        backend.key_up(mod)


def type_text(text: str, delay: float = 0.012) -> str:
    """Type text as keystrokes, falling back to a clipboard paste.

    Returns a short note describing which method was used.
    """
    backend = get_backend()

    if not keymap.is_typeable(text):
        return _type_via_clipboard(text)

    for ch in text:
        stroke = keymap.char_to_keystroke(ch)
        assert stroke is not None
        code, needs_shift = stroke
        if needs_shift:
            backend.key_down(keymap.KEY_LEFTSHIFT)
            time.sleep(0.006)
        backend.key_down(code)
        time.sleep(0.008)
        backend.key_up(code)
        if needs_shift:
            time.sleep(0.006)
            backend.key_up(keymap.KEY_LEFTSHIFT)
        time.sleep(delay)
    return "typed as keystrokes"


def _type_via_clipboard(text: str) -> str:
    """Paste non-ASCII text, restoring the previous clipboard afterwards."""
    from . import clipboard

    try:
        previous = clipboard.read()
    except Exception:  # noqa: BLE001
        previous = None

    clipboard.write(text)
    time.sleep(0.12)
    press_combo("ctrl+v")
    time.sleep(0.25)

    if previous is not None:
        try:
            clipboard.write(previous)
        except Exception:  # noqa: BLE001
            pass
    return (
        "text contained characters outside the US-layout keymap, so it was "
        "pasted via the clipboard (Ctrl+V). In a terminal, Ctrl+Shift+V may be "
        "required instead."
    )
