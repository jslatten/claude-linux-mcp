"""Noticing that the user has stepped in, and staying paused until they say so.

While this server drives the pointer or keyboard, any real use of the mouse or
keyboard by the user stops it: held buttons and keys are released, the rest of
the call is dropped, and further input is refused until the 'resume' tool is
called. Asking the user first is the model's job - the server cannot tell.

Two ways to notice, best first:

* Devices. Every input device has its own stream under /dev/input, so a
  physical mouse cannot be confused with the virtual one this server types
  through. Needs read access, which most users do not have.
* Timing. GNOME says how long ago the last input was. Right after a step the
  server notes when GNOME registered its last event; anything registered
  later was someone else's. Used only when no physical mouse or keyboard can
  be read: it looks between steps, not during them. (Comparing with when the
  event was sent does not work: GNOME is sometimes 30 ms or more behind.)

The streams are open only while a call that sends input is running. Which key
was pressed is never kept: an event is reduced to "a key", "a button", "the
wheel" or a distance moved as it is read.
"""

from __future__ import annotations

import fcntl
import glob
import os
import struct
import threading
import time

from backends import gnome_helper
from mcp_server import ToolError

EV_KEY, EV_REL = 0x01, 0x02
_EVENT = struct.Struct("llHHi")
#: Key codes in this range are mouse, pen and touchpad buttons.
_BUTTONS = range(0x100, 0x160)
_WHEELS = (0x06, 0x08, 0x0B, 0x0C)
_KEY_A = 30
_BTN_TOUCH = 0x14A

#: Mouse counts within MOVE_WINDOW seconds that make a movement deliberate.
#: Less is a bumped desk.
MOVE_COUNTS = 40
MOVE_WINDOW = 0.5
#: GNOME's times are whole milliseconds and are read a moment after they are
#: asked for; two readings of the same event differ by less than this.
SAME_EVENT = 0.005
#: How long to wait for GNOME to register the server's own last event.
REGISTER_TIMEOUT = 0.2

#: Off with LCU_PAUSE_ON_USER=false; set by main.
enabled = True


class UserTookOver(ToolError):
    """The user used their mouse or keyboard while the server was using it."""

    def __init__(self, what: str):
        self.what = what
        super().__init__(
            f"PAUSED - {what}. This action may be partly done; held keys and "
            f"buttons were released. {ASK}")


ASK = ("Stop here: ask the user whether to continue, and wait for their answer. "
       "Input is refused until 'resume' is called, which you may do only after "
       "they say yes. Looking at the screen still works.")


# ----------------------------------------------------------------- devices


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _has_bit(mask: str, bit: int) -> bool:
    """Whether a sysfs capability mask (hex words, highest first) has bit."""
    words = mask.split()
    index = bit // 64
    return index < len(words) and bool(int(words[-1 - index], 16) >> (bit % 64) & 1)


def is_users(event: str, sys_root: str = "/sys/class/input") -> bool:
    """Is this event node a physical mouse, touchpad or keyboard?"""
    base = os.path.realpath(f"{sys_root}/{event}/device")
    #: Devices made through uinput - this server's, ydotool's - sit here.
    #: Bluetooth LE mice are under virtual/misc/uhid and are the user's.
    if "/devices/virtual/input/" in base:
        return False
    caps = f"{base}/capabilities"
    rel = _read(f"{caps}/rel")
    key = _read(f"{caps}/key")
    return (_has_bit(rel, 0) and _has_bit(rel, 1)) or _has_bit(key, _KEY_A) \
        or _has_bit(key, _BTN_TOUCH)


class Devices:
    """The user's input devices, open for the length of one call."""

    def __init__(self):
        self._fds: list[int] = []
        self._moved: list[tuple[float, int]] = []
        for path in glob.glob("/dev/input/event*"):
            if not is_users(os.path.basename(path)):
                continue
            try:
                self._fds.append(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC))
            except OSError:
                continue

    def __bool__(self) -> bool:
        return bool(self._fds)

    def activity(self) -> str | None:
        """What the user has done since the last look, or None."""
        found = None
        for fd in list(self._fds):
            while True:
                try:
                    data = os.read(fd, _EVENT.size * 64)
                except BlockingIOError:
                    break
                except OSError:  # unplugged
                    os.close(fd)
                    self._fds.remove(fd)
                    break
                found = self.interpret(data) or found
                if len(data) < _EVENT.size * 64:
                    break
        return found

    def interpret(self, data: bytes) -> str | None:
        found = None
        for sec, usec, etype, code, value in _EVENT.iter_unpack(data):
            if etype == EV_KEY and value:
                found = ("the user pressed a mouse button" if code in _BUTTONS
                         else "the user pressed a key")
            elif etype == EV_REL and code in _WHEELS:
                found = "the user turned the mouse wheel"
            elif etype == EV_REL and code in (0, 1):
                at = sec + usec / 1e6
                self._moved.append((at, abs(value)))
                self._moved = [m for m in self._moved if at - m[0] <= MOVE_WINDOW]
                if sum(m[1] for m in self._moved) >= MOVE_COUNTS:
                    found = found or "the user moved the mouse"
        return found

    def close(self) -> None:
        """Stop listening. The kernel takes tens of milliseconds to close an
        input device, which the result of a call need not wait for."""
        fds, self._fds = self._fds, []
        if fds:
            threading.Thread(target=lambda: [os.close(fd) for fd in fds]).start()


# ------------------------------------------------------------------ timing


def _last_input() -> float | None:
    """When GNOME last saw input from anyone, on the monotonic clock."""
    if not gnome_helper.have_gi():
        return None
    try:
        from gi.repository import Gio
        now = time.monotonic()
        idle = Gio.bus_get_sync(Gio.BusType.SESSION, None).call_sync(
            "org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core",
            "org.gnome.Mutter.IdleMonitor", "GetIdletime", None, None,
            Gio.DBusCallFlags.NONE, 500, None).unpack()[0]
        return now - idle / 1000.0
    except Exception:  # noqa: BLE001 - not GNOME; detection is best effort
        return None


# ------------------------------------------------------------------- state

_state: dict = {"devices": None, "seen": None, "sent": None, "registered": None,
                "paused": None, "timing": True}


def paused() -> str | None:
    """Why input is paused, or None."""
    return _state["paused"]


def require() -> None:
    """Refuse while paused."""
    if _state["paused"]:
        raise ToolError(f"Refused - input is PAUSED because {_state['paused']}. {ASK}")


def begin() -> None:
    """A call that may send input is running: start watching (once per call)."""
    if enabled and _state["devices"] is None:
        _state["devices"] = Devices()
        _state["seen"] = _state["sent"] = _state["registered"] = None


def end() -> None:
    """The call is over: stop watching. A pause stays."""
    if _state["devices"] is not None:
        _state["devices"].close()
        _state["devices"] = None


def sent() -> None:
    """The server has just sent an event of its own."""
    _state["sent"] = time.monotonic()
    _state["registered"] = None


def pause(what: str) -> UserTookOver:
    """Pause, and return the exception that says so."""
    _state["paused"] = what
    return UserTookOver(what)


def resume() -> str | None:
    """Lift the pause; returns what it was for."""
    was, _state["paused"] = _state["paused"], None
    return was


def _look() -> str | None:
    """What the user has done since this call began, or None."""
    if _state["devices"] is not None:
        _state["seen"] = _state["devices"].activity() or _state["seen"]
    return _state["seen"]


def check() -> None:
    """Before one of the server's own events: raise if the user stepped in."""
    seen = _look()
    if seen:
        raise pause(seen)


def check_step() -> None:
    """Before a step that uses the real devices. Slower and more thorough."""
    check()
    if not _by_timing() or _state["registered"] is None:
        return
    last = _last_input()
    if last is not None and last - _state["registered"] > SAME_EVENT:
        raise pause("the user used the mouse or keyboard")


def _by_timing() -> bool:
    """Whether timing is what this call has to go on."""
    return (_state["devices"] is not None and not _state["devices"]
            and _state["timing"])


def finish_step() -> None:
    """After a step that used the real devices: note when GNOME registered it."""
    if not _by_timing() or _state["sent"] is None:
        return
    deadline = time.monotonic() + REGISTER_TIMEOUT
    while True:
        last = _last_input()
        if last is None:
            _state["timing"] = False
            return
        if last >= _state["sent"] - SAME_EVENT / 2:
            _state["registered"] = last
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.002)


def check_background(in_use) -> None:
    """Before a step that leaves the devices alone. The user may carry on in
    another window; in_use() says whether they are in the one being worked on."""
    seen = _look()
    if seen and in_use():
        raise pause(f"{seen} in the window being worked on")


def method() -> str:
    """How the user would be noticed, for get_desktop_info."""
    if not enabled:
        return "off"
    found = Devices()
    try:
        if found:
            return "devices"
    finally:
        found.close()
    return "timing" if _last_input() is not None else "pointer position only"
