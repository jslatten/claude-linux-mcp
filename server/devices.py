"""Use of the user's own pointer and keyboard.

Clicking and typing go through the same pointer and keyboard the user has in
their hands, so whenever this server is about to use them it:

* shows an indicator (a border around the monitor, drawn by the GNOME helper
  extension) a moment before the first event, so the user knows to let go,
  and hides it shortly after the last one;
* remembers where it left the pointer, so a batch can notice the user moving
  the mouse between two of its steps and stop instead of clicking wherever
  the pointer now is;
* records which input method each call used, for the result text.

Accessibility actions and AT-SPI text editing need neither device; they are
recorded as background input and never show the indicator.
"""

from __future__ import annotations

import time

import platform_detect
from backends import gnome_helper

POINTER = "pointer"
KEYBOARD = "keyboard"
ACTION = "action (background)"
EDITABLE_TEXT = "editable-text (background)"

#: How long the indicator is up before the first event, so the user sees it
#: before anything moves. Paid only when the devices have been idle for
#: IDLE_SECONDS: in a run of steps the border is already up (or has only just
#: gone), so the user has already been told.
LEAD_SECONDS = 0.05
IDLE_SECONDS = 2.0
#: How long it stays after the last event. A following step or call inside
#: this window keeps it up without a flicker.
LINGER_MS = 300
#: The extension takes it down on its own after this long without a refresh,
#: so a server that dies mid-action cannot leave it on screen.
FAILSAFE_MS = 10_000
#: The uinput device positions to within a pixel; anything further off means
#: someone else moved the pointer.
TOLERANCE = 4


class UserMoved(Exception):
    """The pointer is not where this server left it."""


_state: dict = {"visible_until": 0.0, "expected": None, "used": [], "shown": False,
                "last_engaged": 0.0}


def begin_call() -> None:
    """Start a new tool call: forget the previous call's pointer and methods."""
    _state["expected"] = None
    _state["used"] = []
    _state["call"] = object()


def call_token() -> object:
    """Changes with every tool call, for caches that last one call."""
    return _state.setdefault("call", object())


def note(kind: str) -> None:
    if kind not in _state["used"]:
        _state["used"].append(kind)


def used() -> list[str]:
    return list(_state["used"])


def took_devices() -> bool:
    return any(k in (POINTER, KEYBOARD) for k in _state["used"])


def _helper_has(method: str) -> bool:
    try:
        return platform_detect.gnome_helper_available() and gnome_helper.supports(method)
    except Exception:  # noqa: BLE001 - the indicator is never load-bearing
        return False


def engage(kind: str, point: tuple[int, int] | None = None) -> None:
    """About to send real input: show the indicator (and give it a moment)."""
    note(kind)
    if not _helper_has("ShowIndicator"):
        return
    x, y = point if point is not None else (-1, -1)
    now = time.monotonic()
    newly = (now >= _state["visible_until"]
             and now - _state["last_engaged"] > IDLE_SECONDS)
    _state["last_engaged"] = now
    try:
        gnome_helper.call("ShowIndicator", "(iii)", (int(x), int(y), FAILSAFE_MS),
                          "()", timeout=2.0)
    except gnome_helper.HelperError:
        return
    _state["visible_until"] = float("inf")
    _state["shown"] = True
    if newly:
        time.sleep(LEAD_SECONDS)


def release() -> None:
    """Done with real input for now: let the indicator go after a moment."""
    if not _state["shown"]:
        return
    _state["shown"] = False
    _state["last_engaged"] = time.monotonic()
    _state["visible_until"] = time.monotonic() + LINGER_MS / 1000.0 - 0.05
    try:
        gnome_helper.call("HideIndicator", "(i)", (LINGER_MS,), "()", timeout=2.0)
    except gnome_helper.HelperError:
        pass


def pointer_position() -> tuple[int, int] | None:
    if not _helper_has("GetPointer"):
        return None
    try:
        x, y = gnome_helper.call("GetPointer", None, (), "(ii)", timeout=2.0)
    except (gnome_helper.HelperError, ValueError):
        return None
    return int(x), int(y)


def placed(point: tuple[int, int] | None) -> None:
    """Record where this server just put the pointer."""
    if point is not None:
        _state["expected"] = (int(point[0]), int(point[1]))


def check_pointer() -> None:
    """Raise UserMoved if the pointer is not where this call last left it."""
    expected = _state["expected"]
    if expected is None:
        return
    found = pointer_position()
    if found is None:
        return
    if abs(found[0] - expected[0]) > TOLERANCE or abs(found[1] - expected[1]) > TOLERANCE:
        raise UserMoved(f"the user moved the pointer (expected {expected[0]},{expected[1]}, "
                        f"found {found[0]},{found[1]})")
