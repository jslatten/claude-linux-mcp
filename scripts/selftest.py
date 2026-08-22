#!/usr/bin/env python3
"""End-to-end verification of capture and input.

Opens a test window, drives the real input backend against it, and checks that
clicks land on the right coordinates and that typed text arrives intact. Run
this after installing, or whenever input stops behaving.

    python3 scripts/selftest.py
"""

from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib  # noqa: E402

import session_env  # noqa: E402

# Match the server: recover the session environment before anything probes it.
_ENV_REPORT = session_env.bootstrap()

import geometry  # noqa: E402
import platform_detect  # noqa: E402
from backends import input as input_backend  # noqa: E402
from backends import screenshot  # noqa: E402

TYPE_SAMPLE = "Hello Claude 123 !@#"

results: list[tuple[str, bool, str]] = []
state: dict = {"clicks": [], "typed": "", "origin": (0, 0), "size": (0, 0)}


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" - {detail}" if detail else ""))


# --------------------------------------------------------------- headless tests


def test_environment() -> None:
    print("\nEnvironment")
    info = platform_detect.summary()
    print(f"  session : {info['session_type']} / {info['desktop']}")
    print(f"  uinput  : {'writable' if info['uinput_writable'] else 'NOT writable'}")
    print(f"  ydotool : {info['ydotool_socket'] or 'not running'}")

    env = session_env.summary()
    print(f"  display : {env['wayland_display'] or env['display'] or 'NONE'}"
          f" (xauth: {env['xauthority'] or 'none'})")
    if env["imported"]:
        print("  recovered: " + ", ".join(
            f"{k} from {src}" for k, src in env["imported"].items()))
    for warning in env["warnings"]:
        print(f"  WARNING : {warning}")
    reachable = bool(env["wayland_display"] or env["display"])
    record("display reachable", reachable,
           "" if reachable else "no DISPLAY or WAYLAND_DISPLAY could be found")

    try:
        backend = input_backend.get_backend()
        record("input backend available", True, backend.name)
    except input_backend.InputError as exc:
        record("input backend available", False, str(exc).splitlines()[0])


def test_capture() -> None:
    print("\nScreen capture")
    try:
        start = time.monotonic()
        path, backend = screenshot.capture_full()
        elapsed = time.monotonic() - start
        width, height = screenshot.image_size(path)
        screenshot.cleanup(path)
        record("capture full desktop", True, f"{width}x{height} via {backend} in {elapsed:.2f}s")
    except Exception as exc:  # noqa: BLE001
        record("capture full desktop", False, str(exc).splitlines()[0])
        return

    try:
        desk = geometry.get_desktop()
        ok = desk.width == width and desk.height == height
        record("geometry matches capture", ok, f"{desk.width}x{desk.height}")
    except Exception as exc:  # noqa: BLE001
        record("geometry matches capture", False, str(exc))


# ------------------------------------------------------------ interactive tests


def on_pressed(gesture, n_press, x, y):
    # Surface-local coordinates; the desktop origin is derived from them below.
    state["clicks"].append((round(x), round(y), n_press))


def on_key(controller, keyval, keycode, modifier):
    ch = chr(Gdk.keyval_to_unicode(keyval))
    if ch and ch.isprintable():
        state["typed"] += ch
    return False


def drive(window):
    """Run the input sequence on a worker thread, then close the window.

    Targets are spread across the whole desktop rather than a single monitor:
    the compositor decides which output a fullscreen window lands on, and it
    does not reliably tell the client which one that was. Clicks that fall
    outside the window are simply not reported, and the ones that do land are
    enough to verify the coordinate mapping.
    """
    desk = geometry.get_desktop()
    targets = [
        (round(desk.width * fx), round(desk.height * fy))
        for fx, fy in ((0.30, 0.30), (0.50, 0.55), (0.70, 0.40),
                       (0.85, 0.70), (0.60, 0.25))
    ]

    time.sleep(0.6)
    pairs = []
    for tx, ty in targets:
        before = len(state["clicks"])
        try:
            input_backend.click(tx, ty)
        except Exception as exc:  # noqa: BLE001
            state["click_error"] = str(exc)
            break
        time.sleep(0.35)
        # Only pair up a target if this click actually reached the window;
        # targets on another monitor are silently dropped, and blind zipping
        # would misalign every pair after the first miss.
        if len(state["clicks"]) > before:
            pairs.append(((tx, ty), state["clicks"][before]))

    state["pairs"] = pairs
    state["targets_sent"] = len(targets)

    time.sleep(0.3)
    try:
        input_backend.type_text(TYPE_SAMPLE, delay=0.02)
    except Exception as exc:  # noqa: BLE001
        state["type_error"] = str(exc)
    time.sleep(0.6)

    GLib.idle_add(window.close)


def test_interactive() -> None:
    print("\nInput injection (a test window will open briefly)")

    app = Gtk.Application(application_id="com.anthropic.claude.selftest")

    def activate(a):
        win = Gtk.ApplicationWindow(application=a, title="Claude self-test")
        win.set_default_size(900, 600)
        label = Gtk.Label(
            label="Self-test in progress.\nDo not touch the mouse or keyboard."
        )
        win.set_child(label)

        gesture = Gtk.GestureClick()
        gesture.connect("pressed", on_pressed)
        win.add_controller(gesture)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", on_key)
        win.add_controller(keys)

        def on_realize(_w):
            win.fullscreen()
            threading.Thread(target=drive, args=(win,), daemon=True).start()

        win.connect("realize", on_realize)
        win.present()

    app.connect("activate", activate)
    app.run([])

    if "click_error" in state:
        record("clicks land on target", False, state["click_error"].splitlines()[0])
    else:
        _check_clicks()

    if "type_error" in state:
        record("typed text arrives intact", False, state["type_error"].splitlines()[0])
    else:
        got = state["typed"]
        record("typed text arrives intact", got == TYPE_SAMPLE,
               f"got {got!r}" if got != TYPE_SAMPLE else f"{len(got)} chars")


def _check_clicks() -> None:
    """Verify the pointer mapping is exact and linear.

    Each landed click implies a window origin of (target - surface_local). If
    the mapping is correct, every implied origin is identical; any spread is
    the positioning error.
    """
    pairs = state.get("pairs", [])
    if not pairs:
        record("clicks land on target", False,
               "no clicks reached the test window - input is not reaching the compositor")
        return

    origins = [(tx - lx, ty - ly) for (tx, ty), (lx, ly, _n) in pairs]

    xs = [o[0] for o in origins]
    ys = [o[1] for o in origins]
    spread = max(max(xs) - min(xs), max(ys) - min(ys))

    record(
        "clicks land on target",
        spread <= 2,
        f"{len(pairs)}/{state.get('targets_sent', 0)} landed in-window, "
        f"implied origin {origins[0]}, spread {spread}px",
    )


def main() -> int:
    print("Linux Computer Use - self-test")
    test_environment()
    test_capture()

    if "--no-interactive" not in sys.argv:
        try:
            test_interactive()
        except Exception as exc:  # noqa: BLE001
            record("interactive tests", False, str(exc))
    else:
        print("\nSkipping interactive tests (--no-interactive)")

    input_backend.reset_backend()

    passed = sum(1 for _n, ok, _d in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
