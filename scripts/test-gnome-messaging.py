#!/usr/bin/env python3
"""Check what a session is told when it can list windows but not control them.

Mutter answers ext_foreign_toplevel_list_v1, which enumerates windows and
carries no requests. So GNOME resolves to the foreign-toplevel backend instead
of falling through to _unsupported_message(), and the install instructions
stopped reaching the people who need them: every GNOME user is in that state
between running setup.sh and logging back in.

None of this reproduces on KDE or X11, so the desktop is stubbed out and the
four control entry points are driven directly.

Run it anywhere:  python3 scripts/test-gnome-messaging.py
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

from backends import windows as w  # noqa: E402

FAILURES = []

CONTROL = (
    ("activate", lambda: w.activate("Firefox")),
    ("close", lambda: w.close("Firefox")),
    ("set_state", lambda: w.set_state("Firefox", "minimize")),
    ("move_resize", lambda: w.move_resize("Firefox", 0, 0, 800, 600)),
)


def check(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + (("  " + str(extra)) if extra else ""))
    if not cond:
        FAILURES.append(label)


def stub(desktop, helper, controllable, backend="foreign-toplevel"):
    w.desktop = lambda: desktop
    w.session_type = lambda: "wayland"
    w.gnome_helper_available = lambda: helper
    w.wlt.controllable = lambda: controllable
    w._backend = lambda: backend
    w.list_windows = lambda: [{"id": "1", "title": "Firefox", "app": "firefox"}]


def errors():
    """Message from each control entry point, or None if it was not refused."""
    out = {}
    for name, fn in CONTROL:
        try:
            fn()
            out[name] = None
        except w.WindowError as exc:
            out[name] = str(exc)
        except Exception as exc:  # noqa: BLE001
            # Reached the backend and failed there: not a refusal by the guard.
            out[name] = None
    return out


def main() -> int:
    print("GNOME messaging - control refused without the helper extension")

    print("\nGNOME Wayland, helper not running")
    stub("gnome", helper=False, controllable=False)
    msgs = errors()
    refused = [n for n, m in msgs.items() if m]
    check("all four control tools refuse", len(refused) == 4, sorted(refused))
    sample = msgs["activate"] or ""
    check("names the install script", "install-gnome-extension.sh" in sample)
    check("mentions logging back in", "log out and back in" in sample)
    check("does not leak the protocol name", "ext_foreign_toplevel_list_v1" not in sample)
    check("every tool gives the same guidance",
          len({m for m in msgs.values() if m}) == 1)

    print("\nList-only compositor that is not GNOME")
    stub("other", helper=False, controllable=False)
    sample = errors()["activate"] or ""
    check("explains the protocol limit", "ext_foreign_toplevel_list_v1" in sample)
    check("does not offer a GNOME extension",
          "install-gnome-extension.sh" not in sample)

    print("\nControl-capable sessions are not blocked")
    stub("other", helper=False, controllable=True)
    check("wlr compositor passes the guard",
          all(m is None or "list windows but not control" not in m
              for m in errors().values()))
    stub("gnome", helper=True, controllable=False, backend="gnome")
    check("GNOME with the helper passes the guard",
          all(m is None or "install-gnome-extension.sh" not in m
              for m in errors().values()))

    print("\nNo window protocol at all")
    stub("gnome", helper=False, controllable=False, backend="none")
    msg = w._unsupported_message()
    check("still gives install instructions", "install-gnome-extension.sh" in msg)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {', '.join(FAILURES)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
