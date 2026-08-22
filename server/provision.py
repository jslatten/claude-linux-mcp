"""Report and repair the extension's own installation.

A .mcpb bundle has no post-install hook, so the pieces that cannot ship inside
it - /dev/uinput access and the GNOME Shell helper - have to be provisioned
separately. Window management everywhere else is built in and needs nothing. This module lets the running server inspect that state
and, on request, run scripts/setup.sh to fix whatever does not need root.

What is left over is always something a person must do themselves: type a sudo
password, or log out and back in.
"""

from __future__ import annotations

import os
import subprocess

import platform_detect
from platform_detect import GNOME, KDE, WAYLAND, X11, has, run

#: Root of the installed bundle, i.e. the directory holding server/ and scripts/.
BUNDLE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETUP_SCRIPT = os.path.join(BUNDLE_ROOT, "scripts", "setup.sh")

GNOME_UUID = "claude-computer-use@anthropic.com"


class ProvisionError(Exception):
    pass


def _gnome_extension_dir() -> str:
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(data_home, "gnome-shell", "extensions", GNOME_UUID)


def _gnome_marked_enabled() -> bool:
    """True if GNOME Shell will load the helper on its own at the next login."""
    if not has("gsettings"):
        return False
    proc = run(["gsettings", "get", "org.gnome.shell", "enabled-extensions"], timeout=6)
    if proc.returncode != 0:
        return False
    return GNOME_UUID in proc.stdout.decode("utf-8", "replace")


def _component(name: str, ok: bool, detail: str, fix: str | None = None) -> dict:
    entry = {"component": name, "ok": ok, "detail": detail}
    if not ok and fix:
        entry["fix"] = fix
    return entry


def status() -> dict:
    """Describe every component the extension depends on, and how to fix it."""
    de, st = platform_detect.desktop(), platform_detect.session_type()
    components: list[dict] = []

    # -- input ------------------------------------------------------------
    if platform_detect.uinput_writable():
        components.append(_component("input", True, "/dev/uinput is writable"))
    elif has("ydotool") and platform_detect.ydotool_socket():
        components.append(_component(
            "input", True, "using ydotoold; /dev/uinput is not writable"))
    else:
        components.append(_component(
            "input", False,
            "/dev/uinput is not writable, so mouse and keyboard control is unavailable",
            f"sudo {os.path.join(BUNDLE_ROOT, 'scripts', 'install-uinput-rule.sh')}"
            "   (then log out and back in)",
        ))

    # -- screen capture ---------------------------------------------------
    capture_tools = [t for t in ("grim", "spectacle", "maim", "scrot", "import",
                                 "ffmpeg", "gnome-screenshot") if has(t)]
    portal = _portal_available()
    if portal or capture_tools:
        detail = "XDG portal" if portal else ""
        if capture_tools:
            detail = ", ".join(filter(None, [detail, "fallbacks: " + " ".join(capture_tools)]))
        components.append(_component("screenshot", True, detail))
    else:
        components.append(_component(
            "screenshot", False, "no capture backend found",
            "install xdg-desktop-portal and its backend for your desktop",
        ))

    # -- clipboard --------------------------------------------------------
    clip = [t for t in ("wl-copy", "xclip", "xsel") if has(t)]
    components.append(_component(
        "clipboard", bool(clip),
        ", ".join(clip) if clip else "no clipboard tool found",
        "install wl-clipboard (Wayland) or xclip (X11)",
    ))

    # -- window management ------------------------------------------------
    components.append(_window_component(de, st))

    ready = all(c["ok"] for c in components)
    return {
        "ready": ready,
        "desktop": de,
        "session_type": st,
        "components": components,
        "manual_steps": [c["fix"] for c in components if not c["ok"] and c.get("fix")],
        "setup_script": SETUP_SCRIPT if os.path.exists(SETUP_SCRIPT) else None,
    }


def _portal_available() -> bool:
    if not has("gdbus"):
        return False
    proc = run([
        "gdbus", "call", "--session",
        "--dest", "org.freedesktop.portal.Desktop",
        "--object-path", "/org/freedesktop/portal/desktop",
        "--method", "org.freedesktop.DBus.Properties.Get",
        "org.freedesktop.portal.Screenshot", "version",
    ], timeout=6)
    return proc.returncode == 0


def _window_component(de: str, st: str) -> dict:
    backend_ok = True
    if de == GNOME and st == WAYLAND:
        if platform_detect.gnome_helper_available():
            return _component("window_management", True, "GNOME helper extension is live")
        installed = os.path.exists(os.path.join(_gnome_extension_dir(), "metadata.json"))
        if installed and _gnome_marked_enabled():
            return _component(
                "window_management", False,
                "GNOME helper is installed and enabled but not loaded - GNOME Shell "
                "only scans for extensions at login and cannot restart in place on "
                "Wayland",
                "log out and back in; the helper then activates by itself, with "
                "nothing to run afterwards",
            )
        if installed:
            return _component(
                "window_management", False,
                "GNOME helper is installed but not marked enabled",
                f"{SETUP_SCRIPT}   (then log out and back in)",
            )
        return _component(
            "window_management", False,
            "GNOME on Wayland exposes no window API; the helper extension is not installed",
            f"{SETUP_SCRIPT}   (then log out and back in)",
        )

    if de == KDE:
        from backends import kwin

        if kwin.available():
            return _component("window_management", True,
                              "KWin scripting over D-Bus (built in)")
        if has("kdotool"):
            return _component("window_management", True,
                              f"kdotool at {platform_detect.available_tools()['kdotool']}")
        return _component(
            "window_management", False,
            "KWin is not answering on the session bus",
            "check that Plasma is running and org.kde.KWin is on the session bus",
        )

    if st == X11:
        if has("wmctrl"):
            return _component("window_management", True, "wmctrl")
        return _component("window_management", False, "wmctrl is not installed",
                          "install wmctrl and xdotool")

    if has("swaymsg") or has("hyprctl"):
        return _component("window_management", True,
                          "swaymsg" if has("swaymsg") else "hyprctl")

    if st == WAYLAND:
        from backends import wayland_toplevel as wlt

        name = wlt.protocol_name()
        if name == "wlr":
            return _component("window_management", True,
                              "zwlr_foreign_toplevel_management_v1 (built in)")
        if name == "ext":
            return _component(
                "window_management", True,
                "ext_foreign_toplevel_list_v1 (built in) - listing only; this "
                "compositor exposes no protocol for controlling windows")

    backend_ok = False
    return _component("window_management", backend_ok,
                      f"no window backend for {de} / {st}")


def apply(timeout: float = 900.0) -> dict:
    """Run scripts/setup.sh for everything that does not need root.

    Root-only steps and anything requiring a re-login are reported back rather
    than attempted, since neither can be done from inside this process.
    """
    if not os.path.exists(SETUP_SCRIPT):
        raise ProvisionError(
            f"setup script not found at {SETUP_SCRIPT}. Run it from a checkout of "
            "the extension instead."
        )

    cmd = ["bash", SETUP_SCRIPT, "--yes", "--no-sudo"]
    env = dict(os.environ, NO_COLOR="1")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=timeout, env=env, cwd=BUNDLE_ROOT,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProvisionError(
            f"setup timed out after {timeout:g}s. Run {SETUP_SCRIPT} in a "
            "terminal to see where it is stuck."
        ) from exc

    output = proc.stdout.decode("utf-8", "replace")
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        raise ProvisionError(
            f"setup exited {proc.returncode}.\n{output}\n{stderr}".strip()
        )

    # Detection is cached for the life of the process, so anything installed
    # just now would otherwise stay invisible until the server restarts.
    platform_detect.invalidate()

    after = status()
    after["setup_output"] = output

    # setup.sh records anything it could not do itself - a sudo step, a
    # re-login. Those belong in manual_steps even when the current desktop is
    # already fully working, because they matter on the user's other desktop.
    for step in _script_pending():
        if step not in after["manual_steps"]:
            after["manual_steps"].append(step)
    return after


def _script_pending() -> list[str]:
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    path = os.path.join(data_home, "linux-computer-use", "pending.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            import json
            items = json.load(handle)
    except (OSError, ValueError):
        return []
    return [str(i) for i in items] if isinstance(items, list) else []
