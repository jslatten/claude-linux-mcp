#!/usr/bin/env python3
"""Can the server tell the user's mouse and keyboard from its own?

The groundwork for pausing when the user steps in. While this script moves
the pointer and types into a window of its own, two detectors run side by side:

* device - reads /dev/input/event*. Every input device has its own stream, so
  the server's virtual device and a physical mouse cannot be confused. Needs
  read access (usually the 'input' group). Does not see remote-desktop input,
  which never passes through a kernel device.
* idle   - asks GNOME how long ago the last input was, just before each of the
  server's own events. Input later than the server's previous event was someone
  else's. Needs no permissions, but works on timing alone.

    python3 scripts/test-takeover.py --list       # how each device is classified
    python3 scripts/test-takeover.py --simulate   # a second virtual device plays
                                                  # the user, at known times
    python3 scripts/test-takeover.py              # you play the user, on cue

It never clicks, and types only while its own window has focus. Which key was
pressed is discarded as it is read: only the kind of event and its time are kept.
"""

from __future__ import annotations

import argparse
import fcntl
import glob
import math
import os
import random
import select
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

import session_env  # noqa: E402

session_env.bootstrap()

from backends.uinput_driver import (  # noqa: E402
    _EVENT_FMT, _EVENT_SIZE, _IOC, EV_ABS, EV_KEY, EV_REL, UinputDevice, UinputError,
)

OURS, PHYSICAL, VIRTUAL, IGNORED = "server", "physical", "other virtual", "ignored"

#: Report event times on the clock Python's time.monotonic() uses.
EVIOCSCLOCKID = _IOC(1, ord("E"), 0xA0, 4)
KEY_LEFTSHIFT = 42
LETTERS = (30, 31, 32, 33, 34, 35, 36, 37, 38)  # the home row
RESCAN_SECONDS = 1.0
#: How much later than the server's own event an input must look before the
#: idle detector blames someone else. The run prints what was really needed.
IDLE_MARGIN = 0.030
#: Time allowed after a cue changes for a person to react to it.
GRACE = 1.5


# ----------------------------------------------------------------- devices


def sysname(device: UinputDevice) -> str:
    """The kernel's name (inputNN) for a virtual device this process made."""
    buf = bytearray(64)
    fcntl.ioctl(device._fd, _IOC(2, ord("U"), 44, len(buf)), buf)
    return buf.split(b"\0", 1)[0].decode()


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def classify(event: str, ours: str | None = None, person: str | None = None):
    """(kind, name) for an event node such as 'event3'."""
    base = os.path.realpath(f"/sys/class/input/{event}/device")
    name = _read(f"{base}/name") or "?"
    node = os.path.basename(base)
    if ours and node == ours:
        return OURS, name
    if person and node == person:
        return PHYSICAL, name
    bits = int(_read(f"{base}/capabilities/ev") or "0", 16)
    if not bits & (1 << EV_KEY | 1 << EV_REL | 1 << EV_ABS):
        return IGNORED, name  # audio jacks and the like
    #: uinput devices sit directly under virtual/input. Bluetooth LE mice are
    #: under virtual/misc/uhid: "virtual" to the kernel, but a real person's.
    if base.startswith("/sys/devices/virtual/input/"):
        return VIRTUAL, name
    return PHYSICAL, name


def nodes() -> list[str]:
    return sorted((os.path.basename(p) for p in glob.glob("/dev/input/event*")),
                  key=lambda n: int(n[5:]))


def list_devices() -> int:
    unreadable = physical = 0
    for event in nodes():
        kind, name = classify(event)
        if kind == IGNORED:
            continue
        readable = os.access(f"/dev/input/{event}", os.R_OK)
        unreadable += not readable
        base = f"/sys/class/input/{event}/device/capabilities"
        #: A power button is physical too, but nobody types on it.
        pointer = int(_read(f"{base}/rel") or "0", 16) & 3 == 3 or \
            int((_read(f"{base}/abs") or "0").split()[-1], 16) & 3 == 3
        letters = int((_read(f"{base}/key") or "0").split()[-1], 16) >> 30 & 1
        what = "/".join(w for w, on in (("pointer", pointer), ("keyboard", letters)) if on)
        physical += kind == PHYSICAL and bool(what)
        print(f"  {event:8} {kind:14} {what or 'buttons only':17} {name}"
              + ("" if readable else "  (NOT readable)"))
    print(f"\n{physical} physical mouse/keyboard device(s) attached.")
    if unreadable:
        print(f"{unreadable} device(s) cannot be read by this user.")
    return 0


# --------------------------------------------------------------- detectors


class DeviceWatcher(threading.Thread):
    """Collects (time, kind of device, kind of event, delay until read)."""

    def __init__(self, ours: str, person: str | None):
        super().__init__(daemon=True)
        self.ours, self.person = ours, person
        self.seen: list[tuple[float, str, str, float]] = []
        self.denied: set[str] = set()
        self.kinds: dict[str, tuple[str, str]] = {}
        self._fds: dict[int, str] = {}
        self._stop_flag = threading.Event()
        self._scan()

    def _scan(self) -> None:
        opened = set(self._fds.values())
        for event in nodes():
            if event in opened:
                continue
            kind, name = classify(event, self.ours, self.person)
            if kind == IGNORED:
                continue
            try:
                fd = os.open(f"/dev/input/{event}", os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                if kind == PHYSICAL:
                    self.denied.add(event)
                continue
            fcntl.ioctl(fd, EVIOCSCLOCKID, struct.pack("i", time.CLOCK_MONOTONIC))
            self._fds[fd] = event
            self.kinds[event] = (kind, name)

    def run(self) -> None:
        rescan = time.monotonic() + RESCAN_SECONDS
        while not self._stop_flag.is_set():
            ready, _, _ = select.select(list(self._fds), [], [], 0.1)
            for fd in ready:
                self._drain(fd)
            if time.monotonic() >= rescan:  # a mouse plugged in meanwhile
                self._scan()
                rescan = time.monotonic() + RESCAN_SECONDS
        for fd in self._fds:
            os.close(fd)

    def _drain(self, fd: int) -> None:
        kind = self.kinds[self._fds[fd]][0]
        try:
            data = os.read(fd, _EVENT_SIZE * 64)
        except BlockingIOError:
            return
        except OSError:  # unplugged
            os.close(fd)
            del self._fds[fd]
            return
        now = time.monotonic()
        for sec, usec, etype, _code, value in struct.iter_unpack(_EVENT_FMT, data):
            if etype == EV_KEY and value:
                what = "key"
            elif etype in (EV_REL, EV_ABS):
                what = "motion"
            else:
                continue
            at = sec + usec / 1e6
            self.seen.append((at, kind, what, now - at))

    def stop(self) -> None:
        self._stop_flag.set()
        self.join(2)


class IdleProbe:
    """When GNOME last saw any input, from anyone."""

    def __init__(self):
        from gi.repository import Gio
        self._gio = Gio
        self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def last_input(self) -> float:
        before = time.monotonic()
        idle = self._bus.call_sync(
            "org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core",
            "org.gnome.Mutter.IdleMonitor", "GetIdletime", None, None,
            self._gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
        return before - idle / 1000.0


# --------------------------------------------------------------------- run


class Run:
    def __init__(self, simulate: bool, seconds: float, seed: int):
        self.simulate, self.seconds = simulate, seconds
        self.random = random.Random(seed)
        self.window_active = threading.Event()
        self.set_cue = lambda _text: None
        self.error: str | None = None
        self.sent = 0
        self.typed = 0
        #: (server's previous event, time of check, excess in seconds)
        self.checks: list[tuple[float, float, float]] = []
        self.person_at: list[tuple[float, str]] = []
        #: (start, end, cue) with cue one of "off", "mouse", "keyboard"
        self.phases: list[tuple[float, float, str]] = []
        self.idle_error: str | None = None

    def go(self) -> None:
        server = person = watcher = None
        try:
            server = UinputDevice()
            if self.simulate:
                person = UinputDevice(name="takeover-test-person")
            watcher = self.watcher = DeviceWatcher(
                sysname(server), sysname(person) if person else None)
            watcher.start()
            try:
                probe = IdleProbe()
                probe.last_input()
            except Exception as exc:  # noqa: BLE001 - not GNOME, or no PyGObject
                probe, self.idle_error = None, str(exc)
            time.sleep(1.0)
            cues = ["off", "sim", "off"] if self.simulate else \
                ["off", "mouse", "off", "keyboard", "off", "mouse", "keyboard", "off"]
            for cue in cues:
                self._phase(cue, server, person, probe)
            time.sleep(0.3)
        except (UinputError, OSError) as exc:
            self.error = str(exc)
        finally:
            if watcher:
                watcher.stop()
            for device in (server, person):
                if device:
                    device.close()

    TEXT = {"off": "Hands OFF the mouse and keyboard",
            "mouse": "Move your MOUSE now, in short nudges",
            "keyboard": "Press SHIFT now, a few times",
            "sim": "Simulated user input - hands off"}

    def _phase(self, cue: str, server, person, probe) -> None:
        self.set_cue(self.TEXT[cue])
        print(f"  {self.TEXT[cue]}", flush=True)
        start = time.monotonic()
        end = start + self.seconds
        angle = 0.0
        last = None
        while time.monotonic() < end:
            angle += 0.15
            if probe is not None and last is not None:
                now = time.monotonic()
                try:
                    self.checks.append((last, now, probe.last_input() - last))
                except Exception as exc:  # noqa: BLE001
                    probe, self.idle_error = None, str(exc)
            if self.sent % 3 == 2 and self.window_active.is_set():
                key = self.random.choice(LETTERS)
                server.key(key, True)
                time.sleep(0.005)
                server.key(key, False)
                self.typed += 1
            else:
                server.move_abs(0.5 + 0.02 * math.cos(angle), 0.5 + 0.02 * math.sin(angle))
            last = time.monotonic()
            self.sent += 1
            pause = self.random.uniform(0.05, 0.12)
            if cue == "sim" and self.random.random() < 0.4:
                #: From the same instant as the server's event to well clear.
                lag = self.random.choice((0.0, 0.002, 0.010, 0.040))
                time.sleep(lag)
                at = time.monotonic()
                if self.random.random() < 0.5:
                    person.move_rel(2, 0)
                    self.person_at.append((at, "motion"))
                else:
                    person.key(KEY_LEFTSHIFT, True)
                    person.key(KEY_LEFTSHIFT, False)
                    self.person_at.append((at, "key"))
                pause = max(0.03, pause - lag)
            time.sleep(pause)
        self.phases.append((start, time.monotonic(), cue))

    # ----------------------------------------------------------- report

    def report(self) -> int:
        if self.error:
            print(f"\nCould not run: {self.error}")
            return 2
        seen = self.watcher.seen
        physical = [e for e in seen if e[1] == PHYSICAL]
        ours = [e for e in seen if e[1] == OURS]
        print(f"\nServer sent {self.sent} actions ({self.typed} of them keys).")
        if not self.typed:
            print("  NOTE: the test window never had focus, so only motion was tested.")
        if self.watcher.denied:
            print(f"  NOTE: no read access to {', '.join(sorted(self.watcher.denied))}.")
        ok = self._simulated(physical) if self.simulate else self._guided(physical)
        delays = sorted(e[3] for e in physical + ours)
        if delays:
            print(f"\nDevice detector: event to noticed, median "
                  f"{delays[len(delays) // 2] * 1000:.2f} ms, worst {delays[-1] * 1000:.2f} ms")
        #: Only intervals nobody else touched say how late our own events look.
        touched = [e[0] for e in physical]
        quiet = [x for a, b, x in self.checks if self._cue(a) == self._cue(b) == "off"
                 and not any(a - 0.05 <= t <= b for t in touched)]
        if quiet:
            print(f"Idle detector: the server's own input looked up to "
                  f"{max(quiet) * 1000:.0f} ms late (margin is {IDLE_MARGIN * 1000:.0f} ms)")
        elif self.idle_error:
            print(f"Idle detector unavailable: {self.idle_error}")
        print(f"\n{'PASS' if ok else 'FAIL'}: device detector")
        return 0 if ok else 1

    def _cue(self, at: float) -> str | None:
        return next((c for a, b, c in self.phases if a <= at <= b), None)

    def _simulated(self, physical) -> bool:
        groups: dict[str, list[tuple[bool, bool | None]]] = {}
        matched = set()
        for at, what in self.person_at:
            hits = [i for i, e in enumerate(physical)
                    if e[2] == what and -0.001 <= e[0] - at <= 0.02]
            matched.update(hits)
            check = next((c for c in self.checks if c[0] <= at <= c[1]), None)
            if check is None:
                continue  # the phase ended before the next check
            lag = (at - check[0]) * 1000
            group = "under 5 ms" if lag < 5 else "5-30 ms" if lag < 30 else "over 30 ms"
            groups.setdefault(group, []).append((bool(hits), check[2] > IDLE_MARGIN))
        total = [r for rows in groups.values() for r in rows]
        print("\nSimulated user input noticed, by time since the server's own event:")
        print(f"  {'':12} {'device':>10} {'idle':>10}")
        for name in ("under 5 ms", "5-30 ms", "over 30 ms"):
            rows = groups.get(name, [])
            if rows:
                print(f"  {name:12} {sum(r[0] for r in rows):>5}/{len(rows):<4} "
                      f"{sum(r[1] for r in rows):>5}/{len(rows):<4}")
        false_device = len(physical) - len(matched)
        false_idle = sum(1 for a, b, x in self.checks if x > IDLE_MARGIN
                         and not any(a <= at <= b for at, _ in self.person_at))
        print(f"  False alarms: device {false_device}, "
              f"idle {false_idle} (of {len(self.checks)} checks)")
        return bool(total) and all(r[0] for r in total) and false_device == 0

    def _guided(self, physical) -> bool:
        print(f"\n  {'cue':10} {'server events':>14} {'your keys':>10} {'your motion':>12} "
              f"{'idle flags':>11}")
        ok = True
        stray = 0
        for start, end, cue in self.phases:
            #: People start late and stop late; judge only the middle.
            inside = [e for e in physical if start + GRACE <= e[0] <= end]
            flags = sum(1 for a, b, x in self.checks
                        if x > IDLE_MARGIN and a >= start + GRACE and b <= end)
            sent = sum(1 for e in self.watcher.seen
                       if e[1] == OURS and start + GRACE <= e[0] <= end)
            keys = sum(1 for e in inside if e[2] == "key")
            print(f"  {cue:10} {sent:>14} {keys:>10} {len(inside) - keys:>12} {flags:>11}")
            want = {"mouse": "motion", "keyboard": "key"}.get(cue)
            if want is not None:
                ok &= any(e[2] == want for e in inside)
            else:
                #: If the server's events leaked into the physical streams there
                #: would be about as many. A few are a late or accidental touch.
                stray += len(inside)
                ok &= len(inside) <= sent * 0.1
        if stray:
            print(f"\n  {stray} physical event(s) came while hands were meant to be off: a late\n"
                  "  or accidental touch, unless there are about as many as the server sent.")
        if not physical:
            print("\n  No physical input was seen at all. If you were using remote desktop,\n"
                  "  that is expected: only the idle column can notice you.")
        return ok


def with_window(run: Run) -> None:
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gtk

    app = Gtk.Application(application_id="io.github.jslatten.linuxcomputeruse.takeovertest")

    def activate(a):
        win = Gtk.ApplicationWindow(application=a, title="Takeover test")
        win.set_default_size(800, 400)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        cue = Gtk.Label(vexpand=True)
        text = Gtk.TextView(vexpand=True)
        box.append(cue)
        box.append(text)
        win.set_child(box)

        def active(*_):
            (run.window_active.set if win.is_active() else run.window_active.clear)()

        win.connect("notify::is-active", active)
        run.set_cue = lambda t: GLib.idle_add(
            cue.set_markup, f"<span size='xx-large' weight='bold'>{t}</span>")

        def work():
            try:
                time.sleep(1.0)
                run.go()
            except Exception as exc:  # noqa: BLE001 - report it, close the window
                run.error = f"{type(exc).__name__}: {exc}"
            finally:
                GLib.idle_add(win.close)

        win.present()
        text.grab_focus()
        #: Not a daemon: closing the window early must still destroy the devices.
        threading.Thread(target=work).start()

    app.connect("activate", activate)
    app.run([])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--list", action="store_true", help="show how devices are classified")
    parser.add_argument("--simulate", action="store_true",
                        help="a second virtual device plays the user")
    parser.add_argument("--seconds", type=float, default=6.0, help="length of each phase")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()
    if args.list:
        return list_devices()
    if args.seconds <= GRACE:
        parser.error(f"--seconds must be more than {GRACE}")
    run = Run(args.simulate, args.seconds, args.seed)
    with_window(run)
    for thread in threading.enumerate():
        if thread is not threading.current_thread() and not thread.daemon:
            thread.join()
    return run.report()


if __name__ == "__main__":
    sys.exit(main())
