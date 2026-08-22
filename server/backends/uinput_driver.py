"""Pure-stdlib Linux uinput driver.

Creates a virtual absolute-positioning pointer plus a keyboard on /dev/uinput.
This is the most reliable input path on Wayland: unlike tools that emulate
absolute movement with relative deltas (ydotool), a true ABS_X/ABS_Y device is
immune to pointer acceleration, so requested coordinates land exactly.

Requires write access to /dev/uinput. See scripts/install-uinput-rule.sh.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import struct
import time

# ---------------------------------------------------------------- ioctl codes

_IOC_NRBITS, _IOC_TYPEBITS, _IOC_SIZEBITS = 8, 8, 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_WRITE = 1


def _IOC(direction: int, typ: int, nr: int, size: int) -> int:
    return (
        (direction << _IOC_DIRSHIFT)
        | (typ << _IOC_TYPESHIFT)
        | (nr << _IOC_NRSHIFT)
        | (size << _IOC_SIZESHIFT)
    )


def _IOW(typ: int, nr: int, size: int) -> int:
    return _IOC(_IOC_WRITE, typ, nr, size)


def _IO(typ: int, nr: int) -> int:
    return _IOC(0, typ, nr, 0)


UINPUT_IOCTL_BASE = ord("U")

UI_DEV_CREATE = _IO(UINPUT_IOCTL_BASE, 1)
UI_DEV_DESTROY = _IO(UINPUT_IOCTL_BASE, 2)
UI_DEV_SETUP = _IOW(UINPUT_IOCTL_BASE, 3, 92)  # sizeof(struct uinput_setup)
UI_ABS_SETUP = _IOW(UINPUT_IOCTL_BASE, 4, 28)  # sizeof(struct uinput_abs_setup)
UI_SET_EVBIT = _IOW(UINPUT_IOCTL_BASE, 100, ctypes.sizeof(ctypes.c_int))
UI_SET_KEYBIT = _IOW(UINPUT_IOCTL_BASE, 101, ctypes.sizeof(ctypes.c_int))
UI_SET_RELBIT = _IOW(UINPUT_IOCTL_BASE, 102, ctypes.sizeof(ctypes.c_int))
UI_SET_ABSBIT = _IOW(UINPUT_IOCTL_BASE, 103, ctypes.sizeof(ctypes.c_int))
UI_SET_PROPBIT = _IOW(UINPUT_IOCTL_BASE, 110, ctypes.sizeof(ctypes.c_int))

# ---------------------------------------------------------------- event codes

EV_SYN, EV_KEY, EV_REL, EV_ABS = 0x00, 0x01, 0x02, 0x03
SYN_REPORT = 0

REL_X, REL_Y = 0x00, 0x01
REL_HWHEEL, REL_WHEEL = 0x06, 0x08
REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 0x0B, 0x0C

ABS_X, ABS_Y = 0x00, 0x01

BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
BTN_SIDE, BTN_EXTRA = 0x113, 0x114

INPUT_PROP_POINTER = 0x00

#: Virtual absolute axis resolution. The pointer span is reported in this
#: logical range and scaled to the desktop geometry, so the device does not
#: need recreating when displays change.
ABS_MAX = 65535

_EVENT_FMT = "llHHi"  # struct input_event on 64-bit: timeval + type + code + value
_EVENT_SIZE = struct.calcsize(_EVENT_FMT)


class UinputError(RuntimeError):
    pass


class UinputDevice:
    """A virtual pointer + keyboard exposed through /dev/uinput."""

    def __init__(self, name: str = "claude-linux-computer-use", settle: float = 0.35):
        self.name = name
        self._fd: int | None = None
        self._open(settle)

    # ------------------------------------------------------------- lifecycle

    def _open(self, settle: float) -> None:
        try:
            fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except FileNotFoundError as exc:
            raise UinputError(
                "/dev/uinput does not exist. Load the module with "
                "'sudo modprobe uinput'."
            ) from exc
        except PermissionError as exc:
            raise UinputError(
                "No write permission on /dev/uinput. Run "
                "scripts/install-uinput-rule.sh, then log out and back in."
            ) from exc

        self._fd = fd
        try:
            self._configure()
            self._create(settle)
        except Exception:
            self.close()
            raise

    def _configure(self) -> None:
        fd = self._fd
        assert fd is not None

        for ev in (EV_KEY, EV_REL, EV_ABS, EV_SYN):
            fcntl.ioctl(fd, UI_SET_EVBIT, ev)

        # Mouse buttons plus the full keyboard keycode range.
        for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA):
            fcntl.ioctl(fd, UI_SET_KEYBIT, btn)
        for key in range(1, 0x100):  # KEY_ESC .. KEY_MICMUTE range
            fcntl.ioctl(fd, UI_SET_KEYBIT, key)

        for rel in (REL_X, REL_Y, REL_WHEEL, REL_HWHEEL,
                    REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES):
            fcntl.ioctl(fd, UI_SET_RELBIT, rel)

        for axis in (ABS_X, ABS_Y):
            fcntl.ioctl(fd, UI_SET_ABSBIT, axis)

        # Mark it a pointer (not a touchscreen) so libinput maps the absolute
        # axes across the whole desktop rather than to a single output.
        fcntl.ioctl(fd, UI_SET_PROPBIT, INPUT_PROP_POINTER)

        for axis in (ABS_X, ABS_Y):
            # struct uinput_abs_setup { __u16 code; struct input_absinfo absinfo; }
            # input_absinfo = value, minimum, maximum, fuzz, flat, resolution
            payload = struct.pack("HHiiiiii", axis, 0, 0, 0, ABS_MAX, 0, 0, 0)
            fcntl.ioctl(fd, UI_ABS_SETUP, payload)

    def _create(self, settle: float) -> None:
        fd = self._fd
        assert fd is not None
        # struct uinput_setup { struct input_id id; char name[80]; __u32 ff_effects_max; }
        # struct input_id { __u16 bustype, vendor, product, version; }
        setup = struct.pack(
            "HHHH80sI",
            0x06,  # BUS_VIRTUAL
            0x1D6B,  # vendor: Linux Foundation
            0x0104,  # product
            1,  # version
            self.name.encode("utf-8")[:79],
            0,
        )
        fcntl.ioctl(fd, UI_DEV_SETUP, setup)
        fcntl.ioctl(fd, UI_DEV_CREATE)
        # Give the compositor time to notice the new device before the first
        # event; without this the opening events are silently dropped.
        time.sleep(settle)

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.ioctl(self._fd, UI_DEV_DESTROY)
        except OSError:
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None

    def __enter__(self) -> "UinputDevice":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ---------------------------------------------------------------- events

    def _emit(self, etype: int, code: int, value: int) -> None:
        if self._fd is None:
            raise UinputError("uinput device is closed")
        os.write(self._fd, struct.pack(_EVENT_FMT, 0, 0, etype, code, value))

    def sync(self) -> None:
        self._emit(EV_SYN, SYN_REPORT, 0)

    def move_abs(self, x_frac: float, y_frac: float) -> None:
        """Move to a position given as fractions (0.0-1.0) of the desktop."""
        x = max(0, min(ABS_MAX, round(x_frac * ABS_MAX)))
        y = max(0, min(ABS_MAX, round(y_frac * ABS_MAX)))
        self._emit(EV_ABS, ABS_X, x)
        self._emit(EV_ABS, ABS_Y, y)
        self.sync()

    def move_rel(self, dx: int, dy: int) -> None:
        if dx:
            self._emit(EV_REL, REL_X, int(dx))
        if dy:
            self._emit(EV_REL, REL_Y, int(dy))
        self.sync()

    def button(self, code: int, pressed: bool) -> None:
        self._emit(EV_KEY, code, 1 if pressed else 0)
        self.sync()

    def click(self, code: int = BTN_LEFT, hold: float = 0.02) -> None:
        self.button(code, True)
        time.sleep(hold)
        self.button(code, False)

    def scroll(self, dx: int = 0, dy: int = 0) -> None:
        """Scroll by notches; positive dy scrolls up, positive dx scrolls right."""
        if dy:
            self._emit(EV_REL, REL_WHEEL, int(dy))
            self._emit(EV_REL, REL_WHEEL_HI_RES, int(dy) * 120)
        if dx:
            self._emit(EV_REL, REL_HWHEEL, int(dx))
            self._emit(EV_REL, REL_HWHEEL_HI_RES, int(dx) * 120)
        self.sync()

    def key(self, keycode: int, pressed: bool) -> None:
        self._emit(EV_KEY, keycode, 1 if pressed else 0)
        self.sync()

    def tap(self, keycode: int, hold: float = 0.012) -> None:
        self.key(keycode, True)
        time.sleep(hold)
        self.key(keycode, False)
