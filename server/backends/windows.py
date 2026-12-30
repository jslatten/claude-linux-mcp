"""Window listing and manipulation.

Wayland deliberately denies clients any view of other windows, so there is no
portable path. Each compositor family gets its own backend:

* X11            - wmctrl / xdotool
* GNOME Wayland  - the bundled GNOME Shell extension (see gnome-extension/).
                   Without it Mutter still answers ext_foreign_toplevel_list_v1,
                   so windows can be listed but not controlled.
* KDE            - KWin's own scripting engine, driven over D-Bus (kwin.py)
* sway/Hyprland  - their native IPC clients
* other Wayland  - the foreign-toplevel protocols, spoken directly
                   (wayland_toplevel.py); no move/resize in that protocol
"""

from __future__ import annotations

import json
import shutil

import windowstate
from . import gnome_helper
from . import kwin
from . import wayland_toplevel as wlt
from platform_detect import (
    GNOME, KDE, OTHER, WAYLAND, WLROOTS, X11,
    desktop, gnome_helper_available, has, run, session_type,
)


class WindowError(RuntimeError):
    pass


# --------------------------------------------------------------- GNOME Wayland


def _gnome_call(method: str, *args: str) -> None:
    """Invoke a helper method that takes string arguments and returns nothing."""
    try:
        gnome_helper.call(method, f"({'s' * len(args)})" if args else None,
                          tuple(args), "()")
    except gnome_helper.HelperError as exc:
        raise WindowError(str(exc)) from exc


def _gnome_list() -> list[dict]:
    try:
        return gnome_helper.call_json("ListWindows") or []
    except gnome_helper.HelperError as exc:
        raise WindowError(str(exc)) from exc


# -------------------------------------------------------------------- X11


def _x11_list() -> list[dict]:
    if not has("wmctrl"):
        raise WindowError("wmctrl is required for X11 window management "
                          "(sudo apt install wmctrl).")
    proc = run(["wmctrl", "-l", "-G", "-p", "-x"], timeout=10)
    if proc.returncode != 0:
        raise WindowError(proc.stderr.decode("utf-8", "replace").strip())

    active = _x11_active_id()
    stacking = _x11_stacking()
    windows = []
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 8)
        if len(parts) < 9:
            continue
        wid, desk, pid, x, y, w, h, wm_class, rest = parts
        host, _, title = rest.partition(" ")
        windows.append({
            "id": wid,
            "title": title or rest,
            "app": wm_class.split(".")[-1],
            "wm_class": wm_class,
            "pid": int(pid) if pid.isdigit() else None,
            "workspace": int(desk) if desk.lstrip("-").isdigit() else None,
            "x": int(x), "y": int(y), "width": int(w), "height": int(h),
            "focused": wid.lower() == (active or "").lower(),
            "stack_index": stacking.get(_x11_key(wid), -1),
        })
    return windows


def _x11_key(wid: str) -> int:
    try:
        return int(wid, 16)
    except ValueError:
        return -1


def _x11_stacking() -> dict[int, int]:
    """{window id: position}, bottom of the stack first, from the EWMH list."""
    if not has("xprop"):
        return {}
    proc = run(["xprop", "-root", "_NET_CLIENT_LIST_STACKING"], timeout=5)
    if proc.returncode != 0:
        return {}
    ids = [_x11_key(tok) for tok in
           proc.stdout.decode("utf-8", "replace").partition("#")[2].replace(",", " ").split()]
    return {wid: i for i, wid in enumerate(ids) if wid >= 0}


def _x11_active_id() -> str | None:
    if not has("xdotool"):
        return None
    proc = run(["xdotool", "getactivewindow"], timeout=8)
    if proc.returncode != 0:
        return None
    try:
        return f"0x{int(proc.stdout.decode().strip()):08x}"
    except ValueError:
        return None


# --------------------------------------------------------------- sway/Hyprland


def _sway_list() -> list[dict]:
    proc = run(["swaymsg", "-t", "get_tree"], timeout=10)
    if proc.returncode != 0:
        raise WindowError(proc.stderr.decode("utf-8", "replace").strip())
    tree = json.loads(proc.stdout.decode("utf-8", "replace"))

    windows: list[dict] = []

    def walk(node: dict) -> None:
        if node.get("pid") and node.get("name") is not None:
            rect = node.get("rect", {})
            windows.append({
                "id": str(node.get("id")),
                "title": node.get("name") or "",
                "app": node.get("app_id") or (node.get("window_properties") or {}).get("class") or "",
                "pid": node.get("pid"),
                "x": rect.get("x", 0), "y": rect.get("y", 0),
                "width": rect.get("width", 0), "height": rect.get("height", 0),
                "focused": bool(node.get("focused")),
            })
        for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
            walk(child)

    walk(tree)
    return windows


def _hypr_list() -> list[dict]:
    proc = run(["hyprctl", "-j", "clients"], timeout=10)
    if proc.returncode != 0:
        raise WindowError(proc.stderr.decode("utf-8", "replace").strip())
    active = ""
    active_proc = run(["hyprctl", "-j", "activewindow"], timeout=10)
    if active_proc.returncode == 0:
        try:
            active = json.loads(active_proc.stdout.decode()).get("address", "")
        except (ValueError, AttributeError):
            active = ""

    windows = []
    for client in json.loads(proc.stdout.decode("utf-8", "replace")):
        at = client.get("at") or [0, 0]
        size = client.get("size") or [0, 0]
        windows.append({
            "id": client.get("address", ""),
            "title": client.get("title", ""),
            "app": client.get("class", ""),
            "pid": client.get("pid"),
            "x": at[0], "y": at[1], "width": size[0], "height": size[1],
            "focused": client.get("address") == active,
        })
    return windows


# ------------------------------------------------------------------ kdotool


def _kdotool_list() -> list[dict]:
    proc = run(["kdotool", "search", ""], timeout=15)
    if proc.returncode != 0:
        raise WindowError(proc.stderr.decode("utf-8", "replace").strip())
    windows = []
    for wid in proc.stdout.decode("utf-8", "replace").split():
        title_proc = run(["kdotool", "getwindowname", wid], timeout=8)
        title = title_proc.stdout.decode("utf-8", "replace").strip()
        windows.append({"id": wid, "title": title, "app": "", "focused": False})
    active = run(["kdotool", "getactivewindow"], timeout=8)
    if active.returncode == 0:
        active_id = active.stdout.decode().strip()
        for win in windows:
            win["focused"] = win["id"] == active_id
    return windows


# -------------------------------------------------------------- backend choice


def _backend() -> str:
    st, de = session_type(), desktop()
    if st == X11 and has("wmctrl"):
        return "x11"
    if de == GNOME and gnome_helper_available():
        return "gnome"
    if de == WLROOTS or has("swaymsg") or has("hyprctl"):
        if has("swaymsg"):
            return "sway"
        if has("hyprctl"):
            return "hyprland"
    if de == KDE:
        # Driving KWin's own scripting engine needs no external binary and
        # supports move/resize and every window state, none of which kdotool
        # exposes. available() runs a real script, so falling through here
        # means scripting is genuinely unusable - only then is an external
        # kdotool, if the user happens to have one, worth trying.
        if kwin.available():
            return "kwin"
        if has("kdotool"):
            return "kdotool"
    if st == X11:
        return "x11"
    # Anything else on Wayland that implements a foreign-toplevel protocol:
    # river, Wayfire, labwc, niri, COSMIC, and sway/Hyprland when their own
    # CLI is absent. Modern Mutter lands here too - it answers the list-only
    # ext protocol - so a GNOME session with no helper extension gets working
    # window listing and is refused control by _require_control below.
    if st == WAYLAND and wlt.available():
        return "foreign-toplevel"
    # Last resort: KWin with no desktop hint at all - a bare KWin session, or a
    # scrubbed environment that lost XDG_CURRENT_DESKTOP. Only a guess, so it
    # comes after any positive protocol evidence above, and never overrides a
    # desktop we did identify.
    if st == WAYLAND and de == OTHER and kwin.available():
        return "kwin"
    return "none"


def invalidate() -> None:
    """Drop cached backend probes, e.g. after the session environment changes."""
    kwin.invalidate()
    wlt.invalidate()


#: How to get the GNOME helper running. Shared because two different failures
#: need it: no window support at all, and listing-without-control.
GNOME_INSTALL_STEPS = [
    "Install the bundled helper extension:",
    "    ./scripts/install-gnome-extension.sh",
    "If it is already installed, log out and back in - GNOME Shell only loads",
    "new extensions at login and cannot restart in place on Wayland. Confirm",
    "it is running with:",
    "    gnome-extensions info linux-computer-use@jslatten.github.io",
]


def _gnome_helper_hint() -> str | None:
    """Install guidance for a GNOME session that can list but not control.

    Mutter implements ext_foreign_toplevel_list_v1, which enumerates windows
    but carries no requests, so GNOME now resolves to the foreign-toplevel
    backend rather than falling through to _unsupported_message(). That took
    the install instructions off the path that needs them most: every GNOME
    user is in exactly this state between running setup.sh and logging back
    in, and the bare protocol error names a Wayland interface without ever
    mentioning that an extension is what is missing.
    """
    if desktop() != GNOME or gnome_helper_available():
        return None
    return "\n".join([
        "GNOME can list windows on its own, but controlling them needs the",
        "helper extension.",
        "",
        *GNOME_INSTALL_STEPS,
    ])


def _require_control(backend: str) -> None:
    """Refuse a control request the active backend cannot serve.

    Only ext_foreign_toplevel_list_v1 is affected: it lists windows and stops
    there. Checking up front keeps the refusal accurate, since the messages
    further down assume the wlr protocol's activate/close/state requests.
    """
    if backend != "foreign-toplevel" or wlt.controllable():
        return
    raise WindowError(_gnome_helper_hint() or (
        "This compositor only offers ext_foreign_toplevel_list_v1, which can "
        "list windows but not control them."
    ))


def _unsupported_message() -> str:
    de, st = desktop(), session_type()
    lines = [f"Window management is not available on {de} / {st}."]
    if de == GNOME and st == WAYLAND:
        lines += [
            "",
            "GNOME on Wayland exposes no window API to applications.",
            *GNOME_INSTALL_STEPS,
        ]
    elif de == KDE and st == WAYLAND:
        lines += [
            "",
            "KWin is not answering on the session bus. Check that the",
            "org.kde.KWin service is running:",
            "    gdbus introspect --session --dest org.kde.KWin --object-path /Scripting",
        ]
    elif st == X11:
        lines += ["", "Install wmctrl: sudo apt install wmctrl xdotool"]
    return "\n".join(lines)


# ------------------------------------------------------------------ public API


def list_windows() -> list[dict]:
    """Open windows. Each carries stack_index, higher meaning nearer the top
    (-1 when the backend cannot say) - the one fact needed to know which of
    several overlapping windows a click reaches."""
    backend = _backend()
    if backend == "x11":
        found = _x11_list()
    elif backend == "gnome":
        found = _gnome_list()
    elif backend == "sway":
        found = _sway_list()
    elif backend == "hyprland":
        found = _hypr_list()
    elif backend == "kwin":
        found = _kwin_call(kwin.list_windows)
    elif backend == "foreign-toplevel":
        found = _wlt_call(wlt.list_windows)
    elif backend == "kdotool":
        found = _kdotool_list()
    else:
        raise WindowError(_unsupported_message())
    return [windowstate.annotate(win) for win in found]


def find_window(query: str) -> dict:
    """Resolve a window by id, exact title, or substring."""
    windows = list_windows()
    lowered = query.lower()
    for win in windows:
        if str(win.get("id", "")).lower() == lowered:
            return win
    for win in windows:
        if win.get("title", "").lower() == lowered:
            return win
    matches = [
        w for w in windows
        if lowered in w.get("title", "").lower() or lowered in w.get("app", "").lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise WindowError(
            f"No window matching {query!r}. Use list_windows to see open windows."
        )
    titles = ", ".join(f"{m['title']!r}" for m in matches[:8])
    raise WindowError(f"{query!r} matches multiple windows: {titles}")


def activate_window(win: dict) -> None:
    """Focus and raise a window already resolved from list_windows."""
    backend = _backend()
    _require_control(backend)
    wid = str(win["id"])

    if backend == "x11":
        _require_ok(run(["wmctrl", "-i", "-a", wid], timeout=10), "wmctrl activate")
    elif backend == "gnome":
        _gnome_call("ActivateWindow", wid)
    elif backend == "sway":
        _require_ok(run(["swaymsg", f'[con_id={wid}]', "focus"], timeout=10), "swaymsg focus")
    elif backend == "hyprland":
        _require_ok(run(["hyprctl", "dispatch", "focuswindow", f"address:{wid}"],
                        timeout=10), "hyprctl focus")
    elif backend == "kwin":
        _kwin_call(kwin.activate, wid)
    elif backend == "foreign-toplevel":
        _wlt_call(wlt.activate, wid)
    elif backend == "kdotool":
        _require_ok(run(["kdotool", "windowactivate", wid], timeout=10), "kdotool activate")
    else:
        raise WindowError(_unsupported_message())


def activate(query: str) -> str:
    win = find_window(query)
    activate_window(win)
    return f"Activated window: {win.get('title') or win['id']}"


def fast_listing() -> bool:
    """True when listing windows is cheap enough to do around every click.

    On GNOME it is one call over a connection that stays open; every other
    backend starts a process or runs a compositor script per listing.
    """
    return _backend() == "gnome"


def close(query: str) -> str:
    win = find_window(query)
    backend = _backend()
    _require_control(backend)
    wid = str(win["id"])

    if backend == "x11":
        _require_ok(run(["wmctrl", "-i", "-c", wid], timeout=10), "wmctrl close")
    elif backend == "gnome":
        _gnome_call("CloseWindow", wid)
    elif backend == "sway":
        _require_ok(run(["swaymsg", f'[con_id={wid}]', "kill"], timeout=10), "swaymsg kill")
    elif backend == "hyprland":
        _require_ok(run(["hyprctl", "dispatch", "closewindow", f"address:{wid}"],
                        timeout=10), "hyprctl close")
    elif backend == "kwin":
        _kwin_call(kwin.close, wid)
    elif backend == "foreign-toplevel":
        _wlt_call(wlt.close, wid)
    elif backend == "kdotool":
        _require_ok(run(["kdotool", "windowclose", wid], timeout=10), "kdotool close")
    else:
        raise WindowError(_unsupported_message())
    return f"Closed window: {win.get('title') or wid}"


def set_state(query: str, state: str) -> str:
    valid = {"minimize", "maximize", "unmaximize", "fullscreen", "unfullscreen"}
    if state not in valid:
        raise WindowError(f"state must be one of: {', '.join(sorted(valid))}")

    win = find_window(query)
    backend = _backend()
    _require_control(backend)
    wid = str(win["id"])

    if backend == "gnome":
        _gnome_call("SetWindowState", wid, state)
    elif backend == "kwin":
        _kwin_call(kwin.set_state, wid, state)
    elif backend == "foreign-toplevel":
        _wlt_call(wlt.set_state, wid, state)
    elif backend == "x11":
        actions = {
            "minimize": ["-b", "add,hidden"],
            "maximize": ["-b", "add,maximized_vert,maximized_horz"],
            "unmaximize": ["-b", "remove,maximized_vert,maximized_horz"],
            "fullscreen": ["-b", "add,fullscreen"],
            "unfullscreen": ["-b", "remove,fullscreen"],
        }[state]
        _require_ok(run(["wmctrl", "-i", "-r", wid, *actions], timeout=10), "wmctrl state")
    elif backend == "sway":
        cmd = {
            "minimize": "move scratchpad", "maximize": "fullscreen enable",
            "unmaximize": "fullscreen disable", "fullscreen": "fullscreen enable",
            "unfullscreen": "fullscreen disable",
        }[state]
        _require_ok(run(["swaymsg", f"[con_id={wid}]", *cmd.split()], timeout=10),
                    "swaymsg state")
    elif backend == "hyprland":
        cmd = {
            "minimize": ["movetoworkspacesilent", "special"],
            "maximize": ["fullscreen", "1"], "unmaximize": ["fullscreen", "0"],
            "fullscreen": ["fullscreen", "0"], "unfullscreen": ["fullscreen", "0"],
        }[state]
        _require_ok(run(["hyprctl", "dispatch", *cmd], timeout=10), "hyprctl state")
    else:
        raise WindowError(
            f"Setting window state is not supported by the {backend} backend."
        )
    return f"Set {win.get('title') or wid} to {state}"


def move_resize(query: str, x: int, y: int, width: int, height: int) -> str:
    win = find_window(query)
    backend = _backend()
    _require_control(backend)
    wid = str(win["id"])

    if backend == "gnome":
        try:
            gnome_helper.call("MoveResizeWindow", "(siiii)",
                              (wid, int(x), int(y), int(width), int(height)), "()")
        except gnome_helper.HelperError as exc:
            raise WindowError(str(exc)) from exc
    elif backend == "kwin":
        _kwin_call(kwin.move_resize, wid, x, y, width, height)
    elif backend == "x11":
        _require_ok(
            run(["wmctrl", "-i", "-r", wid, "-e", f"0,{x},{y},{width},{height}"],
                timeout=10),
            "wmctrl move/resize",
        )
    elif backend == "sway":
        run(["swaymsg", f"[con_id={wid}]", "floating", "enable"], timeout=10)
        _require_ok(
            run(["swaymsg", f"[con_id={wid}]", "move", "absolute", "position",
                 str(x), str(y)], timeout=10), "swaymsg move")
        _require_ok(
            run(["swaymsg", f"[con_id={wid}]", "resize", "set", str(width),
                 str(height)], timeout=10), "swaymsg resize")
    elif backend == "hyprland":
        _require_ok(run(["hyprctl", "dispatch", "movewindowpixel",
                         f"exact {x} {y},address:{wid}"], timeout=10), "hyprctl move")
        _require_ok(run(["hyprctl", "dispatch", "resizewindowpixel",
                         f"exact {width} {height},address:{wid}"], timeout=10),
                    "hyprctl resize")
    elif backend == "foreign-toplevel":
        raise WindowError(
            "This compositor is driven through the foreign-toplevel protocol, "
            "which has no move or resize request. Focus, close, minimise, "
            "maximise, and fullscreen all work."
        )
    else:
        raise WindowError(
            f"Moving windows is not supported by the {backend} backend."
        )
    return f"Moved {win.get('title') or wid} to {x},{y} at {width}x{height}"


def focused_window() -> dict | None:
    try:
        for win in list_windows():
            if win.get("focused"):
                return win
    except WindowError:
        return None
    return None


def _wlt_call(fn, *args):
    try:
        return fn(*args)
    except wlt.ToplevelError as exc:
        raise WindowError(str(exc)) from exc


def _kwin_call(fn, *args):
    try:
        return fn(*args)
    except kwin.KWinError as exc:
        raise WindowError(str(exc)) from exc


def _require_ok(proc, label: str) -> None:
    if proc.returncode != 0:
        raise WindowError(
            f"{label} failed: {proc.stderr.decode('utf-8', 'replace').strip()}"
        )


def backend_name() -> str:
    return _backend()


def available() -> bool:
    return _backend() != "none"
