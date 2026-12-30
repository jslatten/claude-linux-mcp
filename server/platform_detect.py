"""Detect session type, desktop environment, and available helper tools."""

from __future__ import annotations

import functools
import os
import shutil
import subprocess

X11 = "x11"
WAYLAND = "wayland"

GNOME = "gnome"
KDE = "kde"
WLROOTS = "wlroots"  # sway, Hyprland, river, Wayfire
OTHER = "other"

#: Where scripts/setup.sh puts any helper it provisions itself. Outside the
#: bundle, so reinstalling the extension does not discard it. Nothing needs to
#: live here for a default install; it exists for optional extras.
PRIVATE_BIN = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
    "linux-computer-use", "bin",
)


def _extend_path() -> None:
    """Put user-level bin directories on PATH before anything probes for tools.

    Claude Desktop starts the server with a minimal PATH that omits
    ~/.local/bin, so a helper the user installed without root would otherwise
    be invisible to both shutil.which and subprocess.
    """
    current = os.environ.get("PATH", "")
    entries = current.split(os.pathsep) if current else []
    for candidate in (PRIVATE_BIN, os.path.expanduser("~/.local/bin"),
                      "/usr/local/bin"):
        if candidate not in entries and os.path.isdir(candidate):
            entries.insert(0, candidate)
    os.environ["PATH"] = os.pathsep.join(entries)


_extend_path()

#: Helper binaries the backends probe for.
KNOWN_TOOLS = (
    "grim", "slurp", "gnome-screenshot", "spectacle", "scrot", "maim",
    "import", "magick", "convert", "ffmpeg", "xwd",
    "ydotool", "wtype", "dotool", "xdotool", "kdotool", "wmctrl", "xprop",
    "xrandr", "wl-copy", "wl-paste", "xclip", "xsel", "notify-send",
    "gdbus", "qdbus", "qdbus6", "busctl", "gio", "gtk-launch", "xdg-open",
    "gsettings", "gnome-extensions", "kreadconfig5", "kreadconfig6",
)


def run(cmd: list[str], timeout: float = 10.0, check: bool = False,
        input_data: bytes | None = None) -> subprocess.CompletedProcess:
    """Run a command, never raising on non-zero unless asked."""
    return subprocess.run(
        cmd,
        capture_output=True,
        timeout=timeout,
        check=check,
        input=input_data,
    )


@functools.lru_cache(maxsize=1)
def session_type() -> str:
    st = (os.environ.get("XDG_SESSION_TYPE") or "").lower()
    if st in (X11, WAYLAND):
        return st
    if os.environ.get("WAYLAND_DISPLAY"):
        return WAYLAND
    if os.environ.get("DISPLAY"):
        return X11
    return OTHER


@functools.lru_cache(maxsize=1)
def desktop() -> str:
    raw = " ".join(
        os.environ.get(k, "")
        for k in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION")
    ).lower()
    if "gnome" in raw or "unity" in raw or "cinnamon" in raw:
        return GNOME
    if "kde" in raw or "plasma" in raw:
        return KDE
    if any(k in raw for k in ("sway", "hyprland", "river", "wayfire", "wlroots", "niri")):
        return WLROOTS
    # Fall back to sniffing what is actually on the bus / in the process list.
    if os.environ.get("SWAYSOCK") or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return WLROOTS
    return OTHER


@functools.lru_cache(maxsize=1)
def available_tools() -> dict[str, str]:
    return {t: p for t in KNOWN_TOOLS if (p := shutil.which(t))}


def has(tool: str) -> bool:
    return tool in available_tools()


@functools.lru_cache(maxsize=1)
def uinput_writable() -> bool:
    try:
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return False
    os.close(fd)
    return True


@functools.lru_cache(maxsize=1)
def ydotool_socket() -> str | None:
    """Locate a running ydotoold socket, if any."""
    candidates = [
        os.environ.get("YDOTOOL_SOCKET"),
        f"/run/user/{os.getuid()}/.ydotool_socket",
        "/tmp/.ydotool_socket",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


@functools.lru_cache(maxsize=1)
def gnome_shell_version() -> str | None:
    if desktop() != GNOME or not has("gdbus"):
        return None
    proc = run([
        "gdbus", "call", "--session", "--dest", "org.gnome.Shell",
        "--object-path", "/org/gnome/Shell",
        "--method", "org.freedesktop.DBus.Properties.Get",
        "org.gnome.Shell", "ShellVersion",
    ])
    if proc.returncode != 0:
        return None
    out = proc.stdout.decode("utf-8", "replace")
    # Format: (<'50.1'>,)
    start, end = out.find("'"), out.rfind("'")
    return out[start + 1:end] if 0 <= start < end else None


@functools.lru_cache(maxsize=1)
def gnome_helper_available() -> bool:
    """True if the bundled GNOME Shell extension is installed and responding."""
    if not has("gdbus"):
        return False
    proc = run([
        "gdbus", "introspect", "--session", "--dest", "org.gnome.Shell",
        "--object-path", "/io/github/jslatten/LinuxComputerUse",
    ], timeout=6)
    return proc.returncode == 0 and b"ListWindows" in proc.stdout


@functools.lru_cache(maxsize=1)
def gnome_helper_screenshot() -> bool:
    """True if the installed GNOME helper is new enough to take screenshots.

    Version 3 of the extension added the method; an older copy keeps working
    for windows, and capture simply stays on the portal until it is updated.
    """
    if not gnome_helper_available():
        return False
    proc = run([
        "gdbus", "introspect", "--session", "--dest", "org.gnome.Shell",
        "--object-path", "/io/github/jslatten/LinuxComputerUse",
    ], timeout=6)
    return proc.returncode == 0 and b"Screenshot" in proc.stdout


@functools.lru_cache(maxsize=1)
def focus_policy() -> str | None:
    """How the window manager hands out keyboard focus, if we can tell.

    Worth one line in the diagnostics because "the text went to the wrong
    window" looks the same whether the cause is focus-follows-mouse, focus
    stealing prevention, or a click that simply missed - and only the first
    is visible from here.
    """
    de = desktop()
    if de == KDE:
        for tool in ("kreadconfig6", "kreadconfig5"):
            if not has(tool):
                continue
            proc = run([tool, "--file", "kwinrc", "--group", "Windows",
                        "--key", "FocusPolicy"], timeout=5)
            if proc.returncode == 0:
                #: An unset key means KWin's compiled-in default rather than
                #: "unknown", so report the default rather than nothing.
                return proc.stdout.decode("utf-8", "replace").strip() or "ClickToFocus"
        return None
    if de == GNOME and has("gsettings"):
        proc = run(["gsettings", "get", "org.gnome.desktop.wm.preferences",
                    "focus-mode"], timeout=5)
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", "replace").strip().strip("'") or None
    return None


def invalidate() -> None:
    """Drop cached detection, e.g. after the session environment is refreshed."""
    for fn in (session_type, desktop, available_tools, uinput_writable,
               ydotool_socket, gnome_shell_version, gnome_helper_available,
               gnome_helper_screenshot,
               focus_policy):
        fn.cache_clear()


def summary() -> dict:
    return {
        "session_type": session_type(),
        "desktop": desktop(),
        "focus_policy": focus_policy(),
        "gnome_shell_version": gnome_shell_version(),
        "gnome_helper_extension": gnome_helper_available(),
        "gnome_helper_screenshot": gnome_helper_screenshot(),
        "uinput_writable": uinput_writable(),
        "ydotool_socket": ydotool_socket(),
        "tools": sorted(available_tools()),
    }
