"""Window management on KDE Plasma, by running scripts inside KWin.

KWin exposes no Wayland protocol that lets an unprivileged client enumerate
windows - it advertises neither zwlr_foreign_toplevel_manager_v1 nor
ext_foreign_toplevel_list_v1 - but it will run a JavaScript snippet inside
itself on request, and that snippet has the full workspace API.

A KWin script cannot return a value, so it hands its result back by calling
D-Bus into us. That is why this needs a real D-Bus peer (dbus_lite) rather
than a gdbus subprocess.

This replaces kdotool, which does the same thing in Rust. Upstream publishes
an x86_64 binary only, so on any other architecture kdotool has to be compiled
- pulling in a Rust toolchain and libdbus headers. Doing it here keeps the
extension pure Python and identical on every architecture.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time

from . import dbus_lite

KWIN_SERVICE = "org.kde.KWin"
SCRIPTING_PATH = "/Scripting"
SCRIPTING_IFACE = "org.kde.kwin.Scripting"
SCRIPT_IFACE = "org.kde.kwin.Script"
PLUGIN_NAME = "claude-linux-computer-use"

_lock = threading.Lock()


class KWinError(Exception):
    pass


#: Wrapper around every snippet. Normalises the KWin 5 / KWin 6 API split and
#: guarantees exactly one reply, so the caller never waits on a silent failure.
_PRELUDE = """
function __emit(payload) {
    callDBus("%(bus)s", "/", "", "result", payload);
}
var __listWindows = function() {
    if (typeof workspace.windowList === "function") return workspace.windowList();
    if (typeof workspace.clientList === "function") return workspace.clientList();
    return [];
};
var __activeWindow = function() {
    return ("activeWindow" in workspace) ? workspace.activeWindow : workspace.activeClient;
};
var __setActiveWindow = function(w) {
    if ("activeWindow" in workspace) { workspace.activeWindow = w; }
    else { workspace.activeClient = w; }
};
var __find = function(id) {
    var all = __listWindows();
    for (var i = 0; i < all.length; i++) {
        if (String(all[i].internalId) === id) return all[i];
    }
    return null;
};
function __run() {
%(body)s
}
try {
    var __result = __run();
    __emit(JSON.stringify({ok: true, data: __result === undefined ? null : __result}));
} catch (e) {
    __emit(JSON.stringify({ok: false, error: String(e)}));
}
"""


def run_script(body: str, timeout: float = 15.0):
    """Run a JS snippet inside KWin and return whatever it returns.

    `body` is the inside of a function; use `return` to produce a value. It
    must be JSON-serialisable.
    """
    with _lock:
        return _run_script_locked(body, timeout)


def _run_script_locked(body: str, timeout: float):
    deadline = time.monotonic() + timeout

    try:
        bus = dbus_lite.Bus(timeout=timeout)
    except dbus_lite.DBusError as exc:
        raise KWinError(f"could not reach the session bus: {exc}") from exc

    source = _PRELUDE % {"bus": bus.unique_name, "body": body}

    # KWin reads the script back from disk, so it has to be a real file that
    # the compositor - same user, same machine - can open.
    directory = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    fd, path = tempfile.mkstemp(prefix="lcu-kwin-", suffix=".js", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(source)

        # A stale registration under this name would make loadScript a no-op.
        try:
            bus.call(KWIN_SERVICE, SCRIPTING_PATH, SCRIPTING_IFACE,
                     "unloadScript", "s", [PLUGIN_NAME])
        except dbus_lite.DBusError:
            pass

        try:
            script_id = bus.call(KWIN_SERVICE, SCRIPTING_PATH, SCRIPTING_IFACE,
                                 "loadScript", "ss", [path, PLUGIN_NAME])[0]
        except dbus_lite.DBusError as exc:
            raise KWinError(f"KWin refused to load the script: {exc}") from exc

        script_path = f"{SCRIPTING_PATH}/Script{script_id}"
        try:
            bus.call(KWIN_SERVICE, script_path, SCRIPT_IFACE, "run")
        except dbus_lite.DBusError as exc:
            raise KWinError(f"KWin failed to run the script: {exc}") from exc

        payload = _await_result(bus, deadline)

        try:
            reply = json.loads(payload)
        except ValueError as exc:
            raise KWinError(f"KWin returned unparseable output: {payload[:200]!r}") from exc

        if not reply.get("ok"):
            raise KWinError(f"script error: {reply.get('error', 'unknown')}")
        return reply.get("data")
    finally:
        try:
            bus.call(KWIN_SERVICE, SCRIPTING_PATH, SCRIPTING_IFACE,
                     "unloadScript", "s", [PLUGIN_NAME], timeout=3.0)
        except Exception:  # noqa: BLE001
            pass
        bus.close()
        try:
            os.unlink(path)
        except OSError:
            pass


def _await_result(bus: dbus_lite.Bus, deadline: float) -> str:
    """Wait for the script's callDBus to arrive."""

    def payload_of(msg) -> str | None:
        if msg.type == dbus_lite.METHOD_CALL and msg.member == "result" and msg.body:
            return msg.body[0]
        return None

    # The reply can land while we are still waiting on run()'s own return.
    for msg in bus.take_pending():
        found = payload_of(msg)
        if found is not None:
            return found

    while True:
        if time.monotonic() >= deadline:
            raise KWinError(
                "timed out waiting for KWin to report back. The script ran, but "
                "its D-Bus reply never arrived."
            )
        try:
            msg = bus.receive(deadline)
        except dbus_lite.DBusError as exc:
            raise KWinError(f"lost contact with the bus: {exc}") from exc
        found = payload_of(msg)
        if found is not None:
            return found


# ------------------------------------------------------------------ public API

#: A window the user would recognise. workspace.windowList() also returns the
#: desktop container and every panel; those set specialWindow or skipTaskbar,
#: which is the same hint a taskbar uses to leave them out.
_REAL_WINDOW = ("(w.normalWindow || w.dialog) && !w.specialWindow "
                "&& !w.deleted && !w.skipTaskbar")

#: workspace.stackingOrder runs bottom to top, so a window's index in it says
#: which of several overlapping windows a click at a point would actually
#: reach. windowList() is not ordered that way, so without this a point inside
#: five stacked windows resolves to whichever one the list happened to yield.
_LIST_BODY = """
var all = __listWindows();
var stack = ("stackingOrder" in workspace && workspace.stackingOrder)
    ? workspace.stackingOrder : [];
var __stackIndex = function(win) {
    for (var s = 0; s < stack.length; s++) { if (stack[s] === win) return s; }
    return -1;
};
var out = [];
for (var i = 0; i < all.length; i++) {
    var w = all[i];
    if (!(%s)) continue;
    out.push({
        id: String(w.internalId),
        title: String(w.caption || ""),
        app: String(w.resourceClass || ""),
        pid: w.pid,
        x: w.x, y: w.y, width: w.width, height: w.height,
        focused: !!w.active,
        minimized: !!w.minimized,
        maximized: w.maximizeMode === 3,
        fullscreen: !!w.fullScreen,
        stack: __stackIndex(w),
    });
}
return {windows: out, virtual: Object.assign({}, workspace.virtualScreenSize)};
""" % _REAL_WINDOW


def _scale() -> tuple[float, float]:
    """Framebuffer pixels per KWin logical pixel, as (x, y).

    KWin reports window geometry in logical coordinates, but every coordinate
    this extension exchanges with the model is a framebuffer pixel measured
    from an actual screenshot. Under fractional scaling the two disagree.

    The conversion is a single desktop-wide ratio, NOT each output's
    devicePixelRatio: a Wayland desktop capture is composited at one uniform
    scale. On this developer's dual-head setup the two outputs report
    devicePixelRatio 1 and 1.15 respectively, yet the whole 4146x1252 logical
    desktop lands in a 4768x1440 framebuffer - a uniform 1.15. Scaling
    per-output would place windows on the wrong monitor.
    """
    try:
        import geometry

        desk = geometry.get_desktop()
        virtual = _virtual_size()
        if not virtual:
            return 1.0, 1.0
        vw, vh = virtual.get("width") or 0, virtual.get("height") or 0
        if vw <= 0 or vh <= 0:
            return 1.0, 1.0
        return desk.width / vw, desk.height / vh
    except Exception:  # noqa: BLE001
        return 1.0, 1.0


_virtual_cache: dict | None = None


def _virtual_size() -> dict | None:
    return _virtual_cache


def _to_pixels(value: float, factor: float) -> int:
    return int(round(value * factor))


_available_cache: bool | None = None


def available(timeout: float = 4.0) -> bool:
    """True if KWin is on the session bus and will run scripts for us.

    Cached: this is consulted before every window operation, and the answer
    only changes when the session does.
    """
    global _available_cache
    if _available_cache is None:
        _available_cache = _probe(timeout)
    return _available_cache


def _probe(timeout: float) -> bool:
    """Check that KWin will actually run a script, not merely that it exists.

    Owning the bus name is not enough. If the name is there but scripting is
    unavailable - a sandboxed session, a Plasma build without the Scripting
    object - every window operation would fail with no fallback, because
    anything else that talks to KWin would fail for the same reason. Running a
    trivial script settles it, and the answer is cached.
    """
    try:
        bus = dbus_lite.Bus(timeout=timeout)
    except dbus_lite.DBusError:
        return False
    try:
        bus.call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                 "org.freedesktop.DBus", "GetNameOwner", "s",
                 [KWIN_SERVICE], timeout=timeout)
    except dbus_lite.DBusError:
        return False
    finally:
        bus.close()

    try:
        return run_script("return 1;", timeout=timeout) == 1
    except KWinError:
        return False


def invalidate() -> None:
    global _available_cache, _virtual_cache
    _available_cache = None
    _virtual_cache = None


def list_windows() -> list[dict]:
    global _virtual_cache

    result = run_script(_LIST_BODY) or {}
    _virtual_cache = result.get("virtual") or None
    sx, sy = _scale()

    windows = []
    for win in result.get("windows") or []:
        win["x"] = _to_pixels(win.get("x") or 0, sx)
        win["y"] = _to_pixels(win.get("y") or 0, sy)
        win["width"] = _to_pixels(win.get("width") or 0, sx)
        win["height"] = _to_pixels(win.get("height") or 0, sy)
        windows.append(win)
    return windows


def _act(window_id: str, action: str) -> None:
    """Run an action against one window, identified by its internalId."""
    body = """
var w = __find(%s);
if (!w) throw new Error("window no longer exists");
%s
return null;
""" % (json.dumps(str(window_id)), action)
    run_script(body)


def activate(window_id: str) -> None:
    _act(window_id, "__setActiveWindow(w);")


def close(window_id: str) -> None:
    _act(window_id, "w.closeWindow();")


#: KWin has no single "state" setter; each one is its own property, and
#: maximize is a two-axis call rather than a boolean.
_STATES = {
    "minimize": "w.minimized = true;",
    "unminimize": "w.minimized = false;",
    "maximize": "w.setMaximize(true, true);",
    "unmaximize": "w.setMaximize(false, false);",
    "fullscreen": "w.fullScreen = true;",
    "unfullscreen": "w.fullScreen = false;",
}


def set_state(window_id: str, state: str) -> None:
    try:
        action = _STATES[state]
    except KeyError:
        raise KWinError(
            f"unsupported window state {state!r}; expected one of "
            + ", ".join(sorted(_STATES))
        ) from None
    # Minimised windows ignore geometry and state changes, so lift them first.
    if state in ("maximize", "unmaximize", "fullscreen", "unfullscreen"):
        action = "if (w.minimized) { w.minimized = false; }\n" + action
    _act(window_id, action)


def move_resize(window_id: str, x: int, y: int, width: int, height: int) -> None:
    # The caller works in framebuffer pixels; KWin wants logical ones.
    if _virtual_cache is None:
        list_windows()
    sx, sy = _scale()
    lx, ly = x / (sx or 1.0), y / (sy or 1.0)
    lw, lh = width / (sx or 1.0), height / (sy or 1.0)

    # frameGeometry is a value type: mutating it in place does nothing, so it
    # has to be copied, edited, and assigned back. A window that is maximised
    # or fullscreen ignores geometry until that is cleared.
    action = """
if (w.minimized) { w.minimized = false; }
if (w.fullScreen) { w.fullScreen = false; }
if (w.maximizeMode !== 0) { w.setMaximize(false, false); }
var q = Object.assign({}, w.frameGeometry);
q.x = %.3f; q.y = %.3f; q.width = %.3f; q.height = %.3f;
w.frameGeometry = q;
""" % (lx, ly, lw, lh)
    _act(window_id, action)
