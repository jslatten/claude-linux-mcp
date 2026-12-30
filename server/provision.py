"""Report and repair the extension's own installation.

A .mcpb bundle has no post-install hook, so the pieces that cannot ship inside
it - distro packages, /dev/uinput access, and the GNOME Shell helper - have to
be provisioned separately. Window management on KDE and wlroots is built in and
needs nothing. This module lets the running server inspect that state and, on
request, run scripts/setup.sh to fix it.

Steps that need root go through pkexec, which asks the desktop's own polkit
agent. That is the only route to root from here: this process has no terminal,
and its stdin carries the JSON-RPC stream rather than a password. A polkit
dialog that appears with no explanation looks like malware, so apply() posts a
desktop notification before starting, and a tool that trips over a missing
dependency tells the model to warn the user before calling it.

What is left over is always something a person must do themselves: authorise a
prompt they declined, or log out and back in.
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
import time

import platform_detect
from platform_detect import GNOME, KDE, WAYLAND, X11, has, run

#: Root of the installed bundle, i.e. the directory holding server/ and scripts/.
BUNDLE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETUP_SCRIPT = os.path.join(BUNDLE_ROOT, "scripts", "setup.sh")

GNOME_UUID = "linux-computer-use@jslatten.github.io"

#: What each component gives the user, phrased for a sentence addressed to
#: them rather than for a diagnostic table.
CAPABILITY = {
    "input": "mouse and keyboard control",
    "screenshot": "screen capture",
    "clipboard": "clipboard access",
    "window_management": "window management",
}

#: status() runs a handful of subprocesses, and a preflight check now happens
#: on every tool call that has a dependency. Detection inside platform_detect
#: is cached for the life of the process; this covers the rest.
_STATUS_TTL = 30.0
_status_cache: tuple[float, dict] | None = None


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


def _component(name: str, ok: bool, detail: str, fix: str | None = None,
               needs_root: bool = False, relogin: bool = False,
               automatic: bool = True) -> dict:
    """One line of the setup report.

    Beyond ok/detail, two facts decide what the user is told before anything
    runs: whether fixing it raises a polkit password dialog (needs_root), and
    whether the fix only takes effect at the next login (relogin). automatic
    is False for the handful of states no script can repair - a compositor
    with no window protocol, a desktop nobody has logged into yet.
    """
    entry = {"component": name, "ok": ok, "detail": detail}
    if not ok:
        if fix:
            entry["fix"] = fix
        entry["needs_root"] = needs_root
        entry["relogin"] = relogin
        entry["automatic"] = automatic
    return entry


def status(refresh: bool = False) -> dict:
    """Describe every component the extension depends on, and how to fix it.

    Cached briefly: this is now on the path of every tool call that has a
    dependency, and re-running gdbus and gsettings before each click would
    cost more than the click. Callers get a copy, because both apply() and
    the setup tool add to what they are handed.
    """
    global _status_cache
    if not refresh and _status_cache is not None:
        stamp, cached = _status_cache
        if time.monotonic() - stamp < _STATUS_TTL:
            return copy.deepcopy(cached)
    fresh = _compute_status()
    _status_cache = (time.monotonic(), fresh)
    return copy.deepcopy(fresh)


def invalidate() -> None:
    """Forget the cached status, e.g. after something has just been installed."""
    global _status_cache
    _status_cache = None


def _compute_status() -> dict:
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
            needs_root=True, relogin=True,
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
            needs_root=True,
        ))

    # -- clipboard --------------------------------------------------------
    clip = [t for t in ("wl-copy", "xclip", "xsel") if has(t)]
    components.append(_component(
        "clipboard", bool(clip),
        ", ".join(clip) if clip else "no clipboard tool found",
        "install wl-clipboard (Wayland) or xclip (X11)",
        needs_root=True,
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
                relogin=True, automatic=False,
            )
        if installed:
            return _component(
                "window_management", False,
                "GNOME helper is installed but not marked enabled",
                f"{SETUP_SCRIPT}   (then log out and back in)",
                relogin=True,
            )
        return _component(
            "window_management", False,
            "GNOME on Wayland exposes no window API; the helper extension is not installed",
            f"{SETUP_SCRIPT}   (then log out and back in)",
            relogin=True,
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
            automatic=False,
        )

    if st == X11:
        if has("wmctrl"):
            return _component("window_management", True, "wmctrl")
        return _component("window_management", False, "wmctrl is not installed",
                          "install wmctrl and xdotool", needs_root=True)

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
                      f"no window backend for {de} / {st}", automatic=False)


#: Set false by the extension's settings to forbid automatic installation
#: entirely; the server then only ever reports what is missing.
ALLOW_INSTALL = True


def root_helper() -> str | None:
    """How this process can reach root, if it can.

    sudo is deliberately not considered: with no controlling terminal it can
    only read a password from stdin, which here is the JSON-RPC stream. pkexec
    hands the prompt to the session's polkit agent instead, which is a dialog
    the user can actually answer.
    """
    if os.geteuid() == 0:
        return "root"
    if not shutil.which("pkexec"):
        return None
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        return None  # no session for the agent to draw a dialog on
    return "pkexec"


def plan(state: dict | None = None) -> dict:
    """What apply() would do right now, without doing any of it.

    Everything a person is told before the installation starts comes from
    here, so that the warning and the run cannot drift apart.
    """
    state = state or status()
    broken = [c for c in state["components"] if not c["ok"]]
    helper = root_helper() if ALLOW_INSTALL else None

    fixable = [c for c in broken if c.get("automatic")]
    root_needed = [c for c in fixable if c.get("needs_root")]
    blocked = [c for c in broken if not c.get("automatic")]

    will_prompt = bool(root_needed) and helper == "pkexec"
    can_fix = bool(fixable) and (not root_needed or helper is not None)

    return {
        "missing": [c["component"] for c in broken],
        "installable": [c["component"] for c in fixable],
        "needs_root": [c["component"] for c in root_needed],
        "not_automatic": [c["component"] for c in blocked],
        "relogin_after": [c["component"] for c in broken if c.get("relogin")],
        "root_helper": helper,
        "will_prompt_for_password": will_prompt,
        "can_install": can_fix,
        "install_allowed": ALLOW_INSTALL,
    }


def _warn_desktop(steps: dict) -> None:
    """Put the coming password dialog on screen before it appears.

    The model is asked to say the same thing in chat, but chat is not
    necessarily where the user is looking, and an unexplained polkit prompt
    raised by a background process is exactly what malware looks like.
    """
    try:
        from backends import notify

        body = "Installing missing desktop dependencies"
        if steps["will_prompt_for_password"]:
            body += ". Your desktop will ask for your password"
        notify.send("Claude: Linux Computer Use setup", body + ".", urgency="normal")
    except Exception:  # noqa: BLE001 - a missing notifier must not stop setup
        pass


def apply(timeout: float = 900.0, allow_root: bool | None = None) -> dict:
    """Run scripts/setup.sh to install whatever is missing.

    Root steps - distro packages and the /dev/uinput udev rule - go through
    pkexec, which raises a dialog on the desktop. When there is no way to
    reach root, or the user has turned installation off, those steps are
    reported back as commands to run by hand instead of being attempted.
    """
    if not os.path.exists(SETUP_SCRIPT):
        raise ProvisionError(
            f"setup script not found at {SETUP_SCRIPT}. Run it from a checkout of "
            "the extension instead."
        )

    steps = plan()
    use_root = ALLOW_INSTALL if allow_root is None else (allow_root and ALLOW_INSTALL)
    helper = steps["root_helper"] if use_root else None

    cmd = ["bash", SETUP_SCRIPT, "--yes"]
    if helper == "pkexec":
        cmd.append("--gui-sudo")
    elif helper is None:
        cmd.append("--no-sudo")

    if steps["missing"]:
        _warn_desktop(dict(steps, will_prompt_for_password=(
            steps["will_prompt_for_password"] and helper == "pkexec")))

    env = dict(os.environ, NO_COLOR="1")
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=timeout, env=env, cwd=BUNDLE_ROOT,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProvisionError(
            f"setup timed out after {timeout:g}s. If a password dialog is "
            f"waiting on screen, answer it and try again, or run {SETUP_SCRIPT} "
            "in a terminal to see where it is stuck."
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
    invalidate()

    after = status(refresh=True)
    after["setup_output"] = output
    after["attempted"] = {
        "root_steps": helper is not None,
        "root_helper": helper,
        "password_prompt_shown": bool(steps["will_prompt_for_password"]) and helper == "pkexec",
    }

    # setup.sh records anything it could not do itself - a declined password
    # prompt, a re-login. Those belong in manual_steps even when the current
    # desktop is already fully working, because they matter on the user's
    # other desktop.
    for step in _script_pending():
        if step not in after["manual_steps"]:
            after["manual_steps"].append(step)
    return after


# --------------------------------------------------------------- preflight


def unmet(component: str) -> dict | None:
    """The failing report entry for one component, or None if it works.

    Never raises: a tool must not be blocked because a diagnostic could not
    run. An unknown component is treated as satisfied for the same reason.
    """
    try:
        for entry in status()["components"]:
            if entry["component"] == component:
                return None if entry["ok"] else entry
    except Exception:  # noqa: BLE001
        return None
    return None


def requirement_message(component: str, entry: dict | None = None) -> str:
    """Explain a missing dependency, and what the model should do about it.

    Addressed to the model rather than to the user, because the model is the
    one that has to warn them before a password dialog appears on screen. The
    warning is built from this component's own flags rather than from the
    whole plan, so it promises a prompt only when this fix actually raises one.
    """
    entry = entry or unmet(component) or {}
    what = CAPABILITY.get(component, component)
    fix = entry.get("fix", "run scripts/setup.sh")
    lines = [f"{what} is not available on this desktop yet: "
             f"{entry.get('detail', 'not available')}."]

    def manual(reason: str) -> str:
        return "\n".join(lines + ["", reason,
                                  f"    {fix}"])

    if not entry.get("automatic", True):
        return manual("This cannot be installed automatically. Tell the user "
                      "what is missing and relay this step verbatim:")
    if not ALLOW_INSTALL:
        return manual(
            "Automatic installation is turned off in this extension's settings "
            "('Install missing dependencies automatically'). Tell the user, and "
            "relay this step verbatim:")

    helper = root_helper()
    if entry.get("needs_root") and helper is None:
        return manual("Installing it needs root, and this session offers no way "
                      "to ask for it (no pkexec, or no graphical session). Tell "
                      "the user and relay this step verbatim:")

    warning = f"{what} is not set up on this machine yet. I will install what is missing"
    if entry.get("needs_root") and helper == "pkexec":
        warning += (" - your desktop will ask for your password, and that prompt "
                    "is this installation")
    lines += [
        "",
        "The extension can install this itself. Before calling anything, tell "
        "the user, in your own words:",
        f"    {warning}.",
        "",
        "Then call the setup tool with apply=true, and relay everything it "
        "returns in manual_steps verbatim - those are steps only the user can do.",
    ]
    if entry.get("relogin"):
        lines.append(
            "This component only starts working after the user logs out and "
            "back in, so say so rather than retrying in a loop.")
    return "\n".join(lines)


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
