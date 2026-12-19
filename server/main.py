#!/usr/bin/env python3
"""Linux Computer Use - MCP server for controlling a Linux desktop.

Supports Wayland and X11 across GNOME, KDE, and wlroots compositors.
"""

from __future__ import annotations

import functools
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import session_env  # noqa: E402

# The host starts this server with a scrubbed environment, so the graphical
# session has to be located before anything probes for it. This runs ahead of
# the backend imports because their detection results are cached on first use.
_ENV_REPORT = session_env.bootstrap()

import devices  # noqa: E402
import geometry  # noqa: E402
import platform_detect  # noqa: E402
import provision  # noqa: E402
import stability  # noqa: E402
import windowstate  # noqa: E402
from backends import gnome_helper, apps, atspi, clipboard, input as input_backend, notify, screenshot, windows  # noqa: E402
from backends import keymap  # noqa: E402
from mcp_server import MCPServer, ToolError, dumps, log  # noqa: E402

VERSION = "1.5.1"

# ------------------------------------------------------------------- settings


def _env_flag(name: str, default: bool) -> bool:
    """Read a boolean setting, falling back to the default when unset.

    An absent value and an *empty* one both mean "not configured". The host
    substitutes ${user_config.x} into the environment, and a user who has
    never opened the extension's settings leaves those unresolved - arriving
    here as an empty string, or occasionally as the literal placeholder.
    Treating either as false silently disabled input, window control, and app
    launching on a fresh install, which looked exactly like a broken
    extension.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if not value or value.startswith("${"):
        return default
    return value in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    """Read a numeric setting. Unset, empty, and unresolved all mean default."""
    raw = (os.environ.get(name) or "").strip()
    if not raw or raw.startswith("${"):
        return default
    try:
        return int(raw)
    except ValueError:
        return default


#: User-configurable via the extension's settings (see manifest.json).
ALLOW_INPUT = _env_flag("LCU_ALLOW_INPUT", True)
ALLOW_WINDOW_CONTROL = _env_flag("LCU_ALLOW_WINDOW_CONTROL", True)
ALLOW_APP_LAUNCH = _env_flag("LCU_ALLOW_APP_LAUNCH", True)
ALLOW_INSTALL = _env_flag("LCU_ALLOW_INSTALL", True)
MAX_IMAGE_DIM = _env_int("LCU_MAX_IMAGE_DIM", 1400)
MAX_IMAGE_PIXELS = _env_int("LCU_MAX_IMAGE_PIXELS", 800_000)
INPUT_BACKEND = os.environ.get("LCU_INPUT_BACKEND", "auto").strip().lower() or "auto"
ACTION_PAUSE = float(os.environ.get("LCU_ACTION_PAUSE", "0.15") or 0.15)
#: Delay before the screenshot an action returns, so the UI can repaint.
SETTLE_MS = _env_int("LCU_SETTLE_MS", 250)

INSTRUCTIONS = """\
Controls the user's Linux desktop: screenshots, mouse, keyboard, windows, \
clipboard, and applications.

Every input tool returns a screenshot of the affected monitor after it acts, \
plus a short text report of window state: which window has focus, whether \
that changed, and any dialog or window that opened or closed - so a result \
can usually be confirmed from the text alone. Do not call screenshot \
separately to confirm a result; take one only when you have no recent view of \
the screen. To do several things in a row, send them as one 'batch' call, and \
use 'wait_for' (or a wait_for step inside a batch) instead of sleeping and \
re-checking while something loads. Guard batches with the 'window' or \
'expect_window' field on a step (or an 'assert' step) so a window that is \
covered or has lost focus stops the batch instead of receiving the clicks and \
keystrokes. Set screenshot_after to 'none' on steps whose result you do not \
need to see, or 'window' for just the focused window. \
Where you can, use the accessibility tools, which work on background windows \
without touching the user's mouse or keyboard: click_element presses a \
control by name, type_element puts text into a field or editor, and \
read_element_text reads it back. Every result names the input method it used; \
'pointer' or 'keyboard' means the user's own devices were driven (a border is \
shown on their screen meanwhile), and a batch stops if the user moves the \
mouse while it runs. \
Coordinates are in desktop pixels with \
(0,0) at the top-left of the full multi-monitor desktop; screenshots are \
downscaled for transmission but the coordinates you pass are always in the \
full-resolution desktop space reported by get_desktop_info.

Parts of this depend on components that are not installed by default. If a \
tool fails because one is missing, its error says so and tells you what to \
say to the user before the 'setup' tool installs it - installing can raise a \
password dialog on their screen, so warn them first rather than surprising \
them with it.
"""

server = MCPServer("linux-computer-use", VERSION, INSTRUCTIONS)
#: However a call ends, the "Claude is using your mouse" border goes away.
server.after_call = devices.release

#: Added to every action tool's schema. Returning the screenshot from the
#: action itself saves the model a full round trip per step, which is where
#: most of the time in a computer-use loop goes.
SHOT_PROPS = {
    "screenshot_after": {
        "type": "string", "enum": ["monitor", "window", "desktop", "none"],
        "default": "monitor",
        "description": "Return a screenshot after acting, so no separate "
                       "screenshot call is needed. 'monitor' captures the "
                       "monitor the action happened on; 'window' just the "
                       "focused window (smaller and easier to read); 'none' "
                       "skips it - the text report of focus and window "
                       "changes is still returned.",
    },
    "settle_ms": {
        "type": "integer", "minimum": 0, "maximum": 5000,
        "description": "Wait this long before that screenshot so the UI can "
                       "repaint. Defaults to the configured settle time (250).",
    },
}

#: Added to every tool that clicks or types. Without them an action goes to
#: whatever happens to be under the pointer or focused, which is how seven
#: clicks meant for a calculator landed on the maximised window covering it.
GUARD_PROPS = {
    "window": {
        "type": "string",
        "description": "Window (title substring, app name, or id) this action "
                       "is meant for. It is focused and raised first, and the "
                       "action is refused - with nothing clicked or typed - if "
                       "it is still not the window the action would reach "
                       "(covered by another, blocked by a modal dialog, or the "
                       "point is outside it).",
    },
    "expect_window": {
        "type": "string",
        "description": "Like 'window' but without moving anything: refuse the "
                       "action unless the topmost window at the point (the "
                       "focused window, for typing and keys) matches this "
                       "title substring, app name, or id.",
    },
}

#: provision consults this before it runs anything that changes the system.
provision.ALLOW_INSTALL = ALLOW_INSTALL


def _needs(component: str):
    """Turn a failure into setup guidance when a dependency is what is missing.

    The check runs after the attempt, not before it. The setup report is
    deliberately conservative - it calls input unavailable whenever
    /dev/uinput is not writable, even on an X11 session where xdotool would
    have served perfectly well - so refusing up front on that basis would
    break working desktops. Reacting to a failure that actually happened
    cannot, and it is the same moment the user needs to be told.
    """
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except TypeError:
                # The dispatcher reports these as bad arguments from the
                # model; a setup hint on top of that only misleads.
                raise
            except Exception as exc:  # noqa: BLE001 - re-raised below
                gap = provision.unmet(component)
                if gap is None:
                    raise
                original = (str(exc) if isinstance(exc, ToolError)
                            else f"{type(exc).__name__}: {exc}")
                raise ToolError(
                    f"{original}\n\n{provision.requirement_message(component, gap)}"
                ) from exc
        return wrapper
    return decorate


def _require_input() -> None:
    if not ALLOW_INPUT:
        raise ToolError(
            "Input control is disabled in this extension's settings. "
            "Enable 'Allow mouse and keyboard control' to use this tool."
        )


def _fit_scale(width: int, height: int) -> float:
    """Scale that satisfies both the longest-side and total-pixel caps.

    The pixel cap matters because clamping only the longest side makes cost
    depend on aspect ratio. On a 4768x1440 desktop the whole thing fits in
    1400x423, but a single 2560x1440 monitor becomes 1400x788 - so cropping
    to one screen produced an image with 1.9x more pixels than capturing
    both, which is the opposite of what cropping is for.
    """
    by_dim = MAX_IMAGE_DIM / max(width, height, 1)
    by_area = math.sqrt(MAX_IMAGE_PIXELS / max(width * height, 1))
    return min(1.0, by_dim, by_area)


def _image_content(path: str, origin: tuple[int, int] = (0, 0),
                   src: tuple[int, int] | None = None) -> list[dict]:
    """Downscale (if needed), encode, and clean up a capture.

    origin is this image's top-left in desktop coordinates. It is not
    cosmetic: a crop of the right-hand monitor starts at desktop x=2208, and
    a note that omits the offset leaves every coordinate read off the image
    wrong by that much, in a way that looks like a mis-aimed click rather
    than a bad conversion.

    src is the size, in desktop pixels, of the area the image shows, passed
    when the capture was already shrunk by the compositor; the image is then
    sent as it is.
    """
    if src is None:
        src_w, src_h = screenshot.image_size(path)
        target_dim = max(1, round(max(src_w, src_h) * _fit_scale(src_w, src_h)))
        scaled, factor = screenshot.resize_to_max(path, target_dim)
    else:
        src_w, src_h = src
        scaled = path
        factor = screenshot.image_size(path)[0] / max(1, src_w)
        if factor > 0.995:
            factor = 1.0
    data = screenshot.encode_base64(scaled)
    width, height = screenshot.image_size(scaled)
    desk = geometry.get_desktop()
    ox, oy = origin

    note = f"Screenshot {width}x{height}"
    if factor < 1.0:
        note += f", downscaled {factor:.3f}x from {src_w}x{src_h}"
    #: With no downscaling the division is just noise, so drop it - but the
    #: crop offset still has to be stated or the coordinates come out wrong.
    div = "" if factor >= 1.0 else f"/{factor:.3f}"
    if (ox, oy) != (0, 0) or (src_w, src_h) != (desk.width, desk.height):
        note += (f", cropped from desktop ({ox}, {oy}). Desktop coords: "
                 f"x = {ox} + ix{div}, y = {oy} + iy{div}")
    elif factor < 1.0:
        note += f". Desktop coords: x = ix{div}, y = iy{div}"
    note += (f". Click using desktop coordinates in the "
             f"{desk.width}x{desk.height} desktop space.")

    screenshot.cleanup(path)
    if scaled != path:
        screenshot.cleanup(scaled)

    return [
        {"type": "image", "data": data, "mimeType": "image/png"},
        {"type": "text", "text": note},
    ]


# --------------------------------------------------------------------- tools


@server.tool(
    "screenshot",
    "Capture the desktop and return it as an image. Use this before and after "
    "every interaction to see the current state. Optionally capture a single "
    "monitor or a rectangular region.",
    {
        "type": "object",
        "properties": {
            "monitor": {
                "type": "string",
                "description": "Monitor name (e.g. 'DP-3') to capture just that "
                               "display. Omit to capture the whole desktop.",
            },
            "region": {
                "type": "object",
                "description": "Rectangular region in desktop pixels.",
                "properties": {
                    "x": {"type": "integer"}, "y": {"type": "integer"},
                    "width": {"type": "integer"}, "height": {"type": "integer"},
                },
                "required": ["x", "y", "width", "height"],
            },
        },
    },
    annotations={"readOnlyHint": True, "title": "Take screenshot"},
)
@_needs("screenshot")
def tool_screenshot(monitor: str | None = None, region: dict | None = None):
    box = None
    if region:
        box = (int(region["x"]), int(region["y"]),
               int(region["width"]), int(region["height"]))
    elif monitor:
        match = next(
            (m for m in geometry.get_desktop().monitors
             if m.name.lower() == monitor.lower()), None
        )
        if match is None:
            names = ", ".join(m.name for m in geometry.get_desktop().monitors) or "none detected"
            raise ToolError(f"Unknown monitor {monitor!r}. Available: {names}")
        box = (match.x, match.y, match.width, match.height)

    t0 = time.monotonic()
    desk = geometry.get_desktop()
    if box:
        clipped = stability.clip(box)
        if clipped is None:
            raise ToolError(f"The area {box} is outside the {desk.width}x"
                            f"{desk.height} desktop (or under 8 pixels across).")
        box = clipped
    area = box or (0, 0, desk.width, desk.height)
    origin = (area[0], area[1]) if box else (0, 0)

    #: Preferred: the compositor shrinks the area before reading it back, so
    #: the cost follows the size of the image sent, not of the screen.
    fast = screenshot.capture_scaled(
        box, round(area[2] * _fit_scale(area[2], area[3])),
        (desk.width, desk.height))
    if fast is not None:
        path, _iw, _ih = fast
        backend, cropped = "gnome-helper (scaled)", True
        t_capture = time.monotonic() - t0
        t1 = time.monotonic()
        content = _image_content(path, origin, src=(area[2], area[3]))
    else:
        path, backend, cropped = screenshot.capture(box)
        t_capture = time.monotonic() - t0
        if box and not cropped:
            try:
                crop_path = screenshot.crop(path, box)
            except Exception as exc:  # noqa: BLE001
                screenshot.cleanup(path)
                raise ToolError(str(exc)) from exc
            screenshot.cleanup(path)
            path = crop_path
        t1 = time.monotonic()
        content = _image_content(path, origin)
    t_process = time.monotonic() - t1
    timing = (f"capture {t_capture * 1000:.0f} ms via {backend}, "
              f"scale/encode {t_process * 1000:.0f} ms")
    log(f"screenshot: {timing}")
    content[-1]["text"] += f" [timing: {timing}]"
    return content


@server.tool(
    "click",
    "Move the pointer to a position and click. Coordinates are desktop pixels "
    "with (0,0) at the top-left of the whole desktop. The result names the "
    "window that received the click. Pass 'window' to focus a window first and "
    "refuse the click if something else is on top of it.",
    {
        "type": "object",
        "properties": {
            "x": {"type": "integer", "description": "X coordinate in desktop pixels"},
            "y": {"type": "integer", "description": "Y coordinate in desktop pixels"},
            "button": {
                "type": "string",
                "enum": ["left", "right", "middle", "back", "forward"],
                "default": "left",
            },
            "count": {
                "type": "integer",
                "description": "1 for a single click, 2 to double-click, 3 to triple-click.",
                "default": 1, "minimum": 1, "maximum": 3,
            },
            **GUARD_PROPS,
            **SHOT_PROPS,
        },
        "required": ["x", "y"],
    },
    annotations={"title": "Click"},
)
@_needs("input")
def tool_click(x: int, y: int, button: str = "left", count: int = 1,
               screenshot_after: str = "monitor", settle_ms: int | None = None,
               window: str | None = None, expect_window: str | None = None):
    _require_input()
    act = Action(window, expect_window, point=(int(x), int(y)))
    #: What the click lands on is read from before it: clicking a background
    #: window raises it, so afterwards the topmost window is a different one.
    landed = _click(act, (int(x), int(y)), button, int(count))
    time.sleep(ACTION_PAUSE)
    label = {1: "Clicked", 2: "Double-clicked", 3: "Triple-clicked"}.get(count, "Clicked")
    return _with_shot(f"{label} {button} button at ({x}, {y}){landed}",
                      screenshot_after, (int(x), int(y)), settle_ms, act)


@server.tool(
    "move_mouse",
    "Move the pointer without clicking. Useful for triggering hover states.",
    {
        "type": "object",
        "properties": {
            "x": {"type": "integer"}, "y": {"type": "integer"},
            **GUARD_PROPS,
            **SHOT_PROPS,
        },
        "required": ["x", "y"],
    },
    annotations={"title": "Move pointer"},
)
@_needs("input")
def tool_move_mouse(x: int, y: int, screenshot_after: str = "monitor",
                    settle_ms: int | None = None, window: str | None = None,
                    expect_window: str | None = None):
    _require_input()
    act = Action(window, expect_window, point=(int(x), int(y)))
    devices.engage(devices.POINTER, (int(x), int(y)))
    input_backend.move(int(x), int(y))
    devices.placed((int(x), int(y)))
    time.sleep(ACTION_PAUSE)
    return _with_shot(f"Moved pointer to ({x}, {y})", screenshot_after,
                      (int(x), int(y)), settle_ms, act)


@server.tool(
    "drag",
    "Press the mouse button at one point, drag to another, and release. Use for "
    "selecting text, moving items, and resizing.",
    {
        "type": "object",
        "properties": {
            "from_x": {"type": "integer"}, "from_y": {"type": "integer"},
            "to_x": {"type": "integer"}, "to_y": {"type": "integer"},
            "button": {
                "type": "string",
                "enum": ["left", "right", "middle"], "default": "left",
            },
            **GUARD_PROPS,
            **SHOT_PROPS,
        },
        "required": ["from_x", "from_y", "to_x", "to_y"],
    },
    annotations={"title": "Drag"},
)
@_needs("input")
def tool_drag(from_x: int, from_y: int, to_x: int, to_y: int, button: str = "left",
              screenshot_after: str = "monitor", settle_ms: int | None = None,
              window: str | None = None, expect_window: str | None = None):
    _require_input()
    act = Action(window, expect_window, point=(int(from_x), int(from_y)))
    _confirm_point(act, (int(from_x), int(from_y)))
    devices.engage(devices.POINTER, (int(from_x), int(from_y)))
    input_backend.drag(int(from_x), int(from_y), int(to_x), int(to_y), button=button)
    devices.placed((int(to_x), int(to_y)))
    time.sleep(ACTION_PAUSE)
    return _with_shot(f"Dragged from ({from_x}, {from_y}) to ({to_x}, {to_y})",
                      screenshot_after, (int(to_x), int(to_y)), settle_ms, act)


@server.tool(
    "scroll",
    "Scroll the wheel, optionally after moving the pointer over a target.",
    {
        "type": "object",
        "properties": {
            "direction": {
                "type": "string", "enum": ["up", "down", "left", "right"],
                "default": "down",
            },
            "amount": {
                "type": "integer",
                "description": "Number of wheel notches.",
                "default": 3, "minimum": 1, "maximum": 50,
            },
            "x": {"type": "integer", "description": "Optional pointer X before scrolling"},
            "y": {"type": "integer", "description": "Optional pointer Y before scrolling"},
            **GUARD_PROPS,
            **SHOT_PROPS,
        },
    },
    annotations={"title": "Scroll"},
)
@_needs("input")
def tool_scroll(direction: str = "down", amount: int = 3,
                x: int | None = None, y: int | None = None,
                screenshot_after: str = "monitor", settle_ms: int | None = None,
                window: str | None = None, expect_window: str | None = None):
    _require_input()
    point = (int(x), int(y)) if x is not None and y is not None else None
    act = Action(window, expect_window, point=point)
    devices.engage(devices.POINTER, point)
    input_backend.scroll(
        int(x) if x is not None else None,
        int(y) if y is not None else None,
        direction=direction, amount=int(amount),
    )
    devices.placed(point)
    time.sleep(ACTION_PAUSE)
    return _with_shot(f"Scrolled {direction} by {amount}", screenshot_after,
                      point, settle_ms, act)


@server.tool(
    "type_text",
    "Type literal text at the current keyboard focus. Non-ASCII text is pasted "
    "via the clipboard automatically.",
    {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "The text to type"},
            "delay_ms": {
                "type": "integer",
                "description": "Delay between keystrokes; raise it for apps that "
                               "drop fast input.",
                "default": 12, "minimum": 0, "maximum": 500,
            },
            **GUARD_PROPS,
            **SHOT_PROPS,
        },
        "required": ["text"],
    },
    annotations={"title": "Type text"},
)
@_needs("input")
def tool_type_text(text: str, delay_ms: int = 12, screenshot_after: str = "monitor",
                   settle_ms: int | None = None, window: str | None = None,
                   expect_window: str | None = None):
    _require_input()
    act = Action(window, expect_window, typed=True)
    devices.engage(devices.KEYBOARD)
    note = input_backend.type_text(text, delay=int(delay_ms) / 1000.0)
    time.sleep(ACTION_PAUSE)
    return _with_shot(f"Typed {len(text)} characters ({note})",
                      screenshot_after, None, settle_ms, act)


@server.tool(
    "press_keys",
    "Press a key or key combination, e.g. 'ctrl+s', 'alt+Tab', 'super', "
    "'ctrl+shift+t'. Pass several combinations separated by spaces to send them "
    "in sequence, e.g. 'ctrl+a Delete'.",
    {
        "type": "object",
        "properties": {
            "keys": {
                "type": "string",
                "description": "Key combination(s). Modifiers: ctrl, shift, alt, "
                               "super. Named keys include enter, tab, escape, "
                               "space, backspace, delete, home, end, pageup, "
                               "pagedown, up/down/left/right, f1-f24.",
            },
            "hold_seconds": {
                "type": "number",
                "description": "Hold the combination for this long instead of "
                               "tapping it (single combination only).",
                "minimum": 0, "maximum": 10,
            },
            **GUARD_PROPS,
            **SHOT_PROPS,
        },
        "required": ["keys"],
    },
    annotations={"title": "Press keys"},
)
@_needs("input")
def tool_press_keys(keys: str, hold_seconds: float | None = None,
                    screenshot_after: str = "monitor", settle_ms: int | None = None,
                    window: str | None = None, expect_window: str | None = None):
    _require_input()
    act = Action(window, expect_window, typed=True)
    devices.engage(devices.KEYBOARD)
    try:
        if hold_seconds:
            input_backend.hold_keys(keys, float(hold_seconds))
        else:
            input_backend.press_sequence(keys)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    time.sleep(ACTION_PAUSE)
    return _with_shot(f"Pressed {keys}", screenshot_after, None, settle_ms, act)


#: Methods of the current GNOME helper extension (version 6).
HELPER_METHODS = ("WaitStable", "ScreenshotScaled", "WindowAt", "ShowIndicator",
                  "Reload")


@server.tool(
    "get_desktop_info",
    "Report the desktop geometry, monitor layout, session type (Wayland/X11), "
    "desktop environment, and which backends are active. Call this first when "
    "something is not working.",
    {
        "type": "object",
        "properties": {
            "refresh": {
                "type": "boolean",
                "description": "Re-detect geometry instead of using the cached value.",
                "default": False,
            },
            "verbose": {
                "type": "boolean", "default": False,
                "description": "Also list available tools, recovered session "
                               "environment, helper methods and settings.",
            },
        },
    },
    annotations={"readOnlyHint": True, "title": "Desktop info"},
)
def tool_desktop_info(refresh: bool = False, verbose: bool = False):
    if refresh:
        geometry.invalidate()
        session_env.bootstrap(force=True)
        platform_detect.invalidate()
        windows.invalidate()
        screenshot.invalidate()
        gnome_helper.reset()

    info = platform_detect.summary()
    info["session_env"] = session_env.summary()
    try:
        desk = geometry.get_desktop()
        info["desktop_geometry"] = desk.as_dict()
    except Exception as exc:  # noqa: BLE001
        info["desktop_geometry"] = {"error": str(exc)}

    try:
        info["input_backend"] = input_backend.get_backend().name
    except Exception as exc:  # noqa: BLE001
        info["input_backend"] = f"unavailable: {exc}"

    info["window_backend"] = windows.backend_name()
    try:
        feats = sorted(gnome_helper.features()) if platform_detect.gnome_helper_available() else []
    except Exception:  # noqa: BLE001
        feats = []
    info["helper_methods"] = feats
    info["helper_up_to_date"] = all(
        m in feats for m in HELPER_METHODS) if feats else None
    if feats and not info["helper_up_to_date"]:
        info["helper_note"] = ("The installed GNOME helper extension is older than "
                               "this server: run scripts/reload-gnome-extension.sh "
                               "(or install it and log out and in) for compositor-checked "
                               "clicks, the on-screen indicator, compositor-based "
                               "wait_for and fast screenshots. Everything else "
                               "works without it.")
    info["scaled_capture"] = screenshot.scaled_available(
        (desk.width, desk.height)) if "desk" in locals() else False
    info["accessibility"] = (True if atspi.available()
                             else atspi.unavailable_reason())
    info["capture_backends"] = [name for name, _ in screenshot.backend_order()]
    info["settings"] = {
        "allow_input": ALLOW_INPUT,
        "allow_window_control": ALLOW_WINDOW_CONTROL,
        "allow_app_launch": ALLOW_APP_LAUNCH,
        "max_image_dimension": MAX_IMAGE_DIM,
    }
    return info if verbose else _compact_info(info)


def _compact_info(info: dict) -> dict:
    """What an agent needs to start: about a quarter of the verbose report."""
    geo = info.get("desktop_geometry", {})
    out = {k: info[k] for k in ("session_type", "desktop", "gnome_shell_version")
           if info.get(k)}
    if "monitors" in geo:
        out["size"] = f'{geo["width"]}x{geo["height"]}'
        out["monitors"] = [
            f'{m["name"]} {m["width"]}x{m["height"]}+{m["x"]}+{m["y"]}'
            + (" primary" if m.get("primary") else "")
            + (f' scale {m["scale"]:g}' if m.get("scale", 1) != 1 else "")
            for m in geo["monitors"]]
    else:
        out["desktop_geometry"] = geo
    capture = info.get("capture_backends") or []
    out["backends"] = {
        "input": info.get("input_backend"),
        "windows": info.get("window_backend"),
        "capture": "gnome-helper (scaled)" if info.get("scaled_capture")
                   else (capture[0] if capture else None),
    }
    for key in ("helper_up_to_date", "helper_note", "accessibility"):
        if key in info and info[key] is not None:
            out[key] = info[key]
    return out


@server.tool(
    "setup",
    "Set up, install, configure, repair, or diagnose this Linux desktop control "
    "extension and its dependencies. Use this whenever the user asks to 'set up' "
    "or 'install' computer use, asks why it is not working, or reports that a "
    "tool is unavailable or a permission is missing - and right after the "
    "extension is first installed. Reports every component (input access, screen "
    "capture, clipboard, window management) and, with apply=true, installs what "
    "is missing: distro packages, /dev/uinput access, and the GNOME Shell helper "
    "extension. Installing anything that needs root raises a password dialog on "
    "the user's screen, so tell them it is coming before calling with apply=true. "
    "Whatever is left over is returned in manual_steps for the user to do.",
    {
        "type": "object",
        "properties": {
            "apply": {
                "type": "boolean",
                "description": "Install what is missing. Leave false to only "
                               "report the current state, including whether "
                               "installing would ask for a password.",
                "default": False,
            },
            "allow_root": {
                "type": "boolean",
                "description": "Attempt the steps that need root (distro "
                               "packages, the /dev/uinput udev rule) via a "
                               "desktop password prompt. Set false to install "
                               "only what needs no privileges and report the "
                               "rest as manual steps.",
                "default": True,
            },
        },
    },
    annotations={"title": "Check setup"},
)
def tool_setup(apply: bool = False, allow_root: bool = True):
    try:
        result = (provision.apply(allow_root=allow_root) if apply
                  else provision.status(refresh=True))
    except provision.ProvisionError as exc:
        raise ToolError(str(exc)) from exc

    steps = provision.plan(result)
    result["plan"] = steps

    if result["ready"] and result["manual_steps"]:
        result["summary"] = (
            "Working on this desktop. Some steps are still outstanding for "
            "another desktop or a later login - relay manual_steps verbatim."
        )
    elif result["ready"]:
        result["summary"] = "Everything is installed and working."
    elif apply:
        broken = ", ".join(steps["missing"])
        result["summary"] = (
            f"Setup ran; still missing: {broken}. "
            + ("Relay manual_steps verbatim - those are the parts only the user "
               "can do." if result["manual_steps"] else
               "Nothing further can be done from here.")
        )
        if steps["relogin_after"]:
            result["summary"] += (
                " Tell the user plainly that logging out and back in is what "
                "finishes this; nothing here can substitute for it."
            )
    else:
        broken = ", ".join(steps["missing"])
        result["summary"] = (
            f"Not fully set up: {broken}. "
            + ("Steps left for the user are listed in manual_steps; relay them "
               "verbatim." if not steps["can_install"] else
               "Tell the user what is missing and that you are about to install "
               "it" + (", and that their desktop will ask for a password"
                       if steps["will_prompt_for_password"] else "")
               + ", then call this tool again with apply=true.")
        )
    return result


@server.tool(
    "list_windows",
    "List open windows front to back, with titles, applications, positions, "
    "sizes, and 'stack_index' (higher is nearer the top, so of two windows "
    "covering a point the larger one receives a click there). Dialogs are "
    "included, with 'transient_for' naming the window they belong to. Pass a "
    "query to list only the windows you care about.",
    {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Case-insensitive substring matched against the "
                               "window title and application name.",
            },
            "limit": {
                "type": "integer", "default": 20, "minimum": 1, "maximum": 200,
            },
            "check_unsaved": {
                "type": "boolean", "default": False,
                "description": "Also look inside each listed window for a "
                               "'modified' marker and set unsaved=true on those "
                               "that have unsaved changes (slower; use it to "
                               "avoid typing into a real document by accident). "
                               "The focused window is always checked.",
            },
            "verbose": {
                "type": "boolean", "default": False,
                "description": "Return every field (pid, wm_class, workspace, "
                               "window_type, false flags) instead of the short form.",
            },
        },
    },
    annotations={"readOnlyHint": True, "title": "List windows"},
)
@_needs("window_management")
def tool_list_windows(query: str | None = None, limit: int = 20,
                      check_unsaved: bool = False, verbose: bool = False):
    try:
        found = windows.list_windows()
    except windows.WindowError as exc:
        raise ToolError(str(exc)) from exc

    #: Front to back. Which window is on top is the question every click
    #: depends on, so the list reads in that order where the backend knows it.
    found.sort(key=lambda w: w.get("stack_index", -1), reverse=True)

    total = len(found)
    if query:
        needle = query.lower()
        found = [
            w for w in found
            if needle in str(w.get("title", "")).lower()
            or needle in str(w.get("app", "")).lower()
        ]
    matched = len(found)
    found = found[:max(1, int(limit))]
    for win in found:
        if check_unsaved or win.get("focused"):
            _inspect(win)

    result = {"windows": found if verbose else [_compact_window(w) for w in found],
              "count": len(found)}
    #: Only mention the wider totals when they differ, so the common case
    #: does not pay for numbers that add nothing.
    if matched != total:
        result["matched"] = matched
        result["total_open"] = total
    elif len(found) != total:
        result["total_open"] = total
    if found and all(w.get("stack_index", -1) < 0 for w in found):
        result["note"] = ("This desktop does not report stacking order, so "
                          "which window is on top is unknown.")
    return result


#: Kept in the short form of list_windows; true flags are kept as well.
_WINDOW_FIELDS = ("id", "title", "shown_title", "app", "x", "y", "width", "height",
                  "stack_index")
_WINDOW_FLAGS = ("focused", "minimized", "maximized", "fullscreen", "unsaved",
                 "title_stale")


def _compact_window(win: dict) -> dict:
    """A window without the fields that rarely matter: about half the tokens."""
    out = {k: win[k] for k in _WINDOW_FIELDS if win.get(k) not in (None, "")}
    for flag in _WINDOW_FLAGS:
        if win.get(flag):
            out[flag] = True
    if windowstate.is_dialog(win):
        out["dialog"] = True
    if win.get("transient_for") is not None:
        out["transient_for"] = win["transient_for"]
    if win.get("on_active_workspace") is False:
        out["other_workspace"] = True
    if win.get("dialogs"):
        out["dialogs"] = [_dialog_text(d) for d in win["dialogs"]]
    return out


def _activate_and_verify(query: str) -> str:
    """Activate a window and say whether it really took focus.

    Compositors can refuse to hand focus over (focus-stealing prevention), and
    reporting "Activated" regardless sent the next keystrokes to whatever
    still had focus.
    """
    target = windows.find_window(query)
    message = windows.activate(query)
    deadline = time.monotonic() + 0.6
    focused = None
    while time.monotonic() < deadline:
        focused = windowstate.focused_of(_snapshot())
        if focused is not None and str(focused["id"]) == str(target["id"]):
            return f"{message} - it now has keyboard focus"
        time.sleep(0.05)
    now = windowstate.label(focused) if focused else "no window"
    return (f"{message}, but it did NOT receive keyboard focus within 0.6 s: "
            f"{now} still has it. Typing now would go there.")


@server.tool(
    "control_window",
    "Focus, close, move, resize, minimize, maximize, or fullscreen a window. "
    "Identify the window by title substring, application name, or id from "
    "list_windows.",
    {
        "type": "object",
        "properties": {
            "window": {
                "type": "string",
                "description": "Window title substring, app name, or id.",
            },
            "action": {
                "type": "string",
                "enum": ["activate", "close", "minimize", "maximize",
                         "unmaximize", "fullscreen", "unfullscreen", "move_resize"],
            },
            "x": {"type": "integer", "description": "For move_resize"},
            "y": {"type": "integer", "description": "For move_resize"},
            "width": {"type": "integer", "description": "For move_resize"},
            "height": {"type": "integer", "description": "For move_resize"},
        },
        "required": ["window", "action"],
    },
    annotations={"title": "Control window", "destructiveHint": True},
)
@_needs("window_management")
def tool_control_window(window: str, action: str, x: int | None = None,
                        y: int | None = None, width: int | None = None,
                        height: int | None = None):
    if not ALLOW_WINDOW_CONTROL:
        raise ToolError("Window control is disabled in this extension's settings.")
    try:
        if action == "activate":
            return _activate_and_verify(window)
        if action == "close":
            return windows.close(window)
        if action == "move_resize":
            if None in (x, y, width, height):
                raise ToolError("move_resize requires x, y, width, and height.")
            return windows.move_resize(window, int(x), int(y), int(width), int(height))
        return windows.set_state(window, action)
    except windows.WindowError as exc:
        raise ToolError(str(exc)) from exc


@server.tool(
    "clipboard",
    "Read or write the system clipboard.",
    {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["read", "write"]},
            "text": {"type": "string", "description": "Text to write (for action=write)"},
        },
        "required": ["action"],
    },
    annotations={"title": "Clipboard"},
)
@_needs("clipboard")
def tool_clipboard(action: str, text: str | None = None):
    try:
        if action == "read":
            content = clipboard.read()
            return {"text": content, "length": len(content)}
        if action == "write":
            if text is None:
                raise ToolError("action=write requires 'text'.")
            clipboard.write(text)
            return f"Copied {len(text)} characters to the clipboard"
    except clipboard.ClipboardError as exc:
        raise ToolError(str(exc)) from exc
    raise ToolError("action must be 'read' or 'write'")


@server.tool(
    "list_applications",
    "List installed desktop applications, optionally filtered by a search term. "
    "Pass a query whenever you can - an unfiltered list is long.",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Filter by name or description"},
            "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 500},
            "detail": {
                "type": "string", "enum": ["summary", "full"], "default": "summary",
                "description": "summary gives id, name, and description - enough to "
                               "launch anything. full adds exec and categories.",
            },
        },
    },
    annotations={"readOnlyHint": True, "title": "List applications"},
)
def tool_list_applications(query: str | None = None, limit: int = 25,
                           detail: str = "summary"):
    found = apps.list_apps(query, int(limit))
    if detail != "full":
        #: exec and categories are roughly two thirds of the payload and are
        #: never needed to launch something - launch_application takes a name
        #: or a desktop id, both of which survive here.
        found = [
            {k: v for k, v in app.items() if k in ("id", "name", "comment")}
            for app in found
        ]
    result = {"count": len(found), "applications": found}
    if len(found) >= int(limit):
        result["note"] = "List truncated at limit; narrow with 'query'."
    return result


_NEW_DOC = ("untitled", "new document", "(draft)", "unnamed", "new file",
            "sans titre", "unbenannt")


def _document_kind(win: dict) -> str:
    """Guess whether a window shows a blank document or an existing file.

    Only a guess from the title: editors say 'Untitled' or 'New Document' for
    a blank one and put the file name, often with its folder, for a real one.
    """
    title = str(win.get("title", "")).lower()
    if any(marker in title for marker in _NEW_DOC):
        return "new"
    if " (~/" in title or " (/" in title or "/" in title:
        return "existing file"
    return "unknown"


def _same_app(win: dict, app: dict | None) -> bool:
    """Whether a window plausibly belongs to a launched application."""
    if app is None:
        return True
    ident = str(app.get("id", "")).lower().removesuffix(".desktop")
    wanted = {ident, str(app.get("name", "")).lower()}
    wanted.discard("")
    have = {str(win.get("app", "")).lower(), str(win.get("wm_class", "")).lower(),
            str(win.get("title", "")).lower()}
    return any(w and (w in h or h and h in w) for w in wanted for h in have if h)


def _wait_for_launch(before: list[dict] | None, app: dict | None,
                     wait: float) -> list[dict] | None:
    """Poll until the launched application has a new or focused window."""
    if before is None:
        time.sleep(min(wait, 1.0))
        return _snapshot()
    known = {w["id"]: w.get("title") for w in before}
    #: An application that is already running either shows something new
    #: almost at once or, as a single-instance app handing the request to its
    #: existing window, shows nothing at all. Waiting the full time for the
    #: second case would make every relaunch of a running app look hung.
    running = any(_same_app(w, app) for w in before)
    deadline = time.monotonic() + (min(wait, 1.2) if running else wait)
    wins = before
    while time.monotonic() < deadline:
        time.sleep(0.1)
        wins = _snapshot() or wins
        fresh = [w for w in wins if w["id"] not in known and _same_app(w, app)]
        focus = windowstate.focused_of(wins)
        focus_before = windowstate.focused_of(before)
        retitled = [w for w in wins if w["id"] in known
                    and known[w["id"]] != w.get("title") and _same_app(w, app)]
        refocused = (focus is not None and _same_app(focus, app)
                     and (focus_before is None or focus["id"] != focus_before["id"]))
        if fresh or retitled or refocused:
            #: Let a window that has just appeared finish setting its title; the
            #: first title an application reports is often a placeholder.
            time.sleep(0.25)
            return _snapshot() or wins
    return wins


@server.tool(
    "launch_application",
    "Launch a desktop application by name or desktop id, or open a file or URL "
    "with its default handler. Waits for the application to show a window and "
    "reports what actually opened: the focused window, and whether it is a "
    "blank document or an existing file - applications often restore their "
    "last session instead of starting empty, and typing into that edits the "
    "old file. Pass new_document to start a blank one (sends Ctrl+N when the "
    "window that opened is not already blank).",
    {
        "type": "object",
        "properties": {
            "application": {
                "type": "string",
                "description": "Application name or desktop id (e.g. 'Firefox', "
                               "'org.gnome.Nautilus').",
            },
            "uri": {
                "type": "string",
                "description": "A URL or file path to open with the default "
                               "handler. Use instead of 'application'.",
            },
            "args": {
                "type": "array", "items": {"type": "string"},
                "description": "Arguments passed to the application.",
            },
            "new_document": {
                "type": "boolean", "default": False,
                "description": "For editors and similar: make sure a blank "
                               "document is in front, sending Ctrl+N if the "
                               "window that opened shows an existing file.",
            },
            "wait_seconds": {
                "type": "number", "default": 4, "minimum": 0, "maximum": 30,
                "description": "How long to wait for a window to appear.",
            },
            **{k: ({**v, "default": "none"} if k == "screenshot_after" else v)
               for k, v in SHOT_PROPS.items()},
        },
    },
    annotations={"title": "Launch application"},
)
def tool_launch_application(application: str | None = None, uri: str | None = None,
                            args: list[str] | None = None, new_document: bool = False,
                            wait_seconds: float = 4.0, screenshot_after: str = "none",
                            settle_ms: int | None = None):
    if not ALLOW_APP_LAUNCH:
        raise ToolError("Application launching is disabled in this extension's settings.")
    if not (uri or application):
        raise ToolError("Provide either 'application' or 'uri'.")
    before = _snapshot()
    app = None
    try:
        if uri:
            text = apps.open_uri(uri)
        else:
            app = apps.resolve(application)
            text = apps.launch(application, args)
    except apps.AppError as exc:
        raise ToolError(str(exc)) from exc

    wins = _wait_for_launch(before, app, max(0.0, float(wait_seconds)))
    lines = [text]
    if wins is None:
        lines.append("Window listing is not available here, so what opened "
                     "cannot be reported. Take a screenshot.")
        return _with_shot("\n".join(lines), screenshot_after, None, settle_ms)

    focus = windowstate.focused_of(wins)
    mine = focus if focus is not None and _same_app(focus, app) else None
    if mine is None and new_document and ALLOW_WINDOW_CONTROL and ALLOW_INPUT:
        #: A relaunched single-instance app usually does not take focus on its
        #: own, and Ctrl+N goes to whatever does have it. Bring its window up.
        own = [w for w in wins if _same_app(w, app) and windowstate.visible(w)]
        own.sort(key=lambda w: w.get("stack_index", -1), reverse=True)
        if own:
            try:
                windows.activate_window(own[0])
                time.sleep(0.4)
                wins = _snapshot() or wins
                focus = windowstate.focused_of(wins)
                if focus is not None and _same_app(focus, app):
                    mine = focus
                    lines.append("Brought its existing window to the front.")
            except windows.WindowError:
                pass
    if mine is not None:
        _inspect(mine)
        kind = _document_kind(mine)
        if new_document and kind != "new":
            if not ALLOW_INPUT:
                lines.append("new_document was skipped: input control is disabled.")
            else:
                devices.begin_call()
                devices.engage(devices.KEYBOARD)
                input_backend.press_sequence("ctrl+n")
                devices.release()
                wins = _wait_for_launch(wins, app, 2.0) or wins
                focus = windowstate.focused_of(wins)
                mine = focus if focus is not None and _same_app(focus, app) else mine
                kind = _document_kind(mine) if mine else "unknown"
                lines.append("Sent Ctrl+N to start a new document.")
        note = {
            "new": " - a blank/new document, safe to type into",
            "existing file": " - an EXISTING FILE, not a blank document: typing "
                             "here edits it. Pass new_document=true to start a "
                             "blank one",
            "unknown": "",
        }[kind]
        lines.append(f"In front: {windowstate.label(mine)}{note}.")
        if mine.get("unsaved"):
            lines.append("It already has unsaved changes.")
    else:
        lines.append("No window of this application has focus yet - it may "
                     "still be starting, or an existing window kept focus.")
        if focus is not None:
            lines.append(f"Focus is on {windowstate.label(focus)}.")
    for win in windowstate.diff(before, wins).get("opened", []):
        lines.append(f"New {windowstate._kind(win)}: {windowstate.label(win)}")
    return _with_shot("\n".join(lines), screenshot_after, None, settle_ms)


@server.tool(
    "notify",
    "Show a desktop notification to the user.",
    {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "Notification title"},
            "body": {"type": "string", "description": "Notification body text"},
            "urgency": {
                "type": "string", "enum": ["low", "normal", "critical"],
                "default": "normal",
            },
        },
        "required": ["summary"],
    },
    annotations={"title": "Notify"},
)
def tool_notify(summary: str, body: str = "", urgency: str = "normal"):
    try:
        return notify.send(summary, body, urgency)
    except notify.NotifyError as exc:
        raise ToolError(str(exc)) from exc


@server.tool(
    "wait",
    "Pause before the next action, e.g. while an application starts or a page "
    "loads. Take a screenshot afterwards to check the result.",
    {
        "type": "object",
        "properties": {
            "seconds": {"type": "number", "minimum": 0.1, "maximum": 60, "default": 1},
        },
    },
    annotations={"readOnlyHint": True, "title": "Wait"},
)
def tool_wait(seconds: float = 1.0):
    duration = max(0.1, min(60.0, float(seconds)))
    time.sleep(duration)
    return f"Waited {duration:g} seconds"


# ------------------------------------------------------------- speed helpers
#
# The slow part of a computer-use loop is the model round trip, not the
# desktop. Everything below exists to need fewer of them: actions return
# their own screenshot and a text report of what changed, several actions
# travel in one call, and waiting for the UI happens here, on the machine,
# instead of in screenshot-and-check turns.

#: Where the last action happened, so a keystroke or a wait without a
#: position of its own is still captured on the monitor in use.
_last_point: list = [None]

#: How long the target must stay unchanged to count as settled.
STABLE_MS = _env_int("LCU_STABLE_MS", 300)

#: How long a guarded action waits for its window to come to the front.
RAISE_TIMEOUT = 0.8


def _snapshot() -> list[dict] | None:
    """The window list, or None when this desktop cannot provide one.

    Window state is an enhancement to every action, never a precondition: a
    desktop with no window backend must still click and type.
    """
    try:
        return windows.list_windows()
    except Exception:  # noqa: BLE001 - see docstring
        return None


def _monitor_at(x: int, y: int):
    for mon in geometry.get_desktop().monitors:
        if mon.x <= x < mon.x + mon.width and mon.y <= y < mon.y + mon.height:
            return mon
    return None


# ---------------------------------------------------------------- guards
#
# Which window a click reaches is decided by the compositor picking its stage
# at that point. The stacking list agrees with that most of the time, but not
# always: a window that was just raised can be first in the list a moment
# before it is on top of the stage, and a raise the compositor refused (focus
# stealing prevention) can still leave the list looking right. So where the
# GNOME helper can pick, the pick is what a guard checks and what a result
# names, and the list is the fallback.

#: _window_at's answer when this desktop cannot pick.
NO_PICK = object()


def _window_at(x: int, y: int):
    """The window (or Shell chrome) a click at (x, y) reaches right now.

    Returns a window dict, {"shell": name}, None for empty stage, or NO_PICK
    when the compositor cannot be asked.
    """
    try:
        if not (platform_detect.gnome_helper_available()
                and gnome_helper.supports("WindowAt")):
            return NO_PICK
        return gnome_helper.call_json("WindowAt", "(ii)", (int(x), int(y)), timeout=2.0)
    except Exception:  # noqa: BLE001 - fall back to the stacking list
        return NO_PICK


def _check_pick(target: dict, wins: list[dict] | None, point) -> None:
    """Raise GuardError unless the compositor puts target at point."""
    hit = _window_at(*point)
    if hit is NO_PICK:
        return
    if isinstance(hit, dict) and str(hit.get("id")) == str(target["id"]):
        return
    if windowstate.part_of(hit, target):
        return
    raise windowstate.GuardError(windowstate.covered_text(target, hit, wins, *point))


def _confirm_point(act: "Action", point) -> None:
    """Last check before a pointer event aimed at a guarded window.

    Runs immediately before the event, after everything else, so nothing
    can come between it and the click.
    """
    if act.target is None or point is None:
        return
    try:
        _check_pick(act.target, act.wins, point)
    except windowstate.GuardError as exc:
        raise ToolError(f"Refused - nothing was clicked. {exc}") from exc


def _click(act: "Action", point: tuple[int, int], button: str, count: int) -> str:
    """Click at point and describe what it landed on, as seen just before."""
    _confirm_point(act, point)
    devices.check_pointer()
    devices.engage(devices.POINTER, point)
    hit = _window_at(*point)
    if hit is NO_PICK:
        landed = windowstate.click_context(act.wins, *point) if act.wins else ""
        top, _under = windowstate.topmost_at(act.wins, *point) if act.wins else (None, [])
        act.claimed = top
    else:
        landed = windowstate.click_context(act.wins or [], *point, hit=hit or {})
        act.claimed = hit if isinstance(hit, dict) and hit.get("id") else None
    input_backend.click(point[0], point[1], button=button, count=count)
    devices.placed(point)
    return landed


def _guard_window(wins: list[dict], query: str, point):
    """Raise the named window and prove it is what the action will reach."""
    target = windowstate.resolve(wins, query)

    def check(current: list[dict]) -> dict:
        found = next((w for w in current if w["id"] == target["id"]), None)
        if found is None:
            raise windowstate.GuardError(f"{windowstate.label(target)} is gone.")
        if point is not None:
            windowstate.check_pointer(current, found, *point)
            _check_pick(found, current, point)
        else:
            windowstate.check_focus(current, found)
        return found

    if point is not None and not windowstate.contains(target, *point):
        raise windowstate.GuardError(
            f"({point[0]}, {point[1]}) is outside {windowstate.label(target)}, "
            f"which spans x {target['x']}..{target['x'] + target['width']}, "
            f"y {target['y']}..{target['y'] + target['height']}")
    try:
        return wins, check(wins)
    except windowstate.GuardError as first:
        last = first
    if not ALLOW_WINDOW_CONTROL:
        raise windowstate.GuardError(
            f"{last} Window control is disabled in this extension's settings, "
            "so it cannot be raised.")
    try:
        windows.activate_window(target)
    except windows.WindowError as exc:
        raise windowstate.GuardError(f"{last} Raising it failed: {exc}") from exc
    deadline = time.monotonic() + RAISE_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(0.04)
        wins = _snapshot() or wins
        try:
            return wins, check(wins)
        except windowstate.GuardError as exc:
            last = exc
    raise last


def _guard_expect(wins: list[dict], expected: str, point) -> dict:
    """Prove the window at the point (or with focus) is the expected one."""
    if point is not None:
        hit, under = windowstate.topmost_at(wins, *point)
        picked = _window_at(*point)
        if picked is not NO_PICK:
            if not (isinstance(picked, dict) and picked.get("id")):
                raise windowstate.GuardError(
                    f"expected a window matching {expected!r} at {point}, but "
                    + windowstate.covered_text(None, picked, wins, *point))
            hit = next((w for w in wins if str(w["id"]) == str(picked["id"])), picked)
        if hit is None:
            raise windowstate.GuardError(
                f"expected a window matching {expected!r} at {point}, but "
                + ("nothing is there" if not under else
                   f"{len(under)} windows overlap and this backend cannot say "
                   "which is on top"))
        got, where = hit, f"the topmost window at {point}"
    else:
        got = windowstate.focused_of(wins)
        if got is None:
            raise windowstate.GuardError(
                f"expected {expected!r} to have keyboard focus, but nothing does")
        where = "the focused window"
    if not windowstate.matches(got, expected):
        raise windowstate.GuardError(
            f"expected {where} to match {expected!r}, but it is "
            f"{windowstate.label(got)}")
    blocker = windowstate.modal_child(wins, got)
    if blocker is not None:
        raise windowstate.GuardError(
            f"{windowstate.label(got)} is blocked by modal dialog "
            f"{windowstate.label(blocker)}.")
    return got


def _guard(wins, window: str | None, expect: str | None, point):
    """Run whichever precondition was asked for. Returns (snapshot, target)."""
    if not (window or expect):
        return wins, None
    if wins is None:
        raise ToolError(
            "'window' and 'expect_window' need window listing, which is not "
            "available on this desktop. Call get_desktop_info to see why.")
    try:
        if window:
            return _guard_window(wins, window, point)
        return wins, _guard_expect(wins, expect, point)
    except windowstate.GuardError as exc:
        raise ToolError(f"Refused - nothing was clicked or typed. {exc}") from exc


class Action:
    """Window state around one action.

    Holds the snapshot from before it - what the click is judged against, and
    what the report of changes is relative to - and the guard check that
    decides whether the action may happen at all.
    """

    def __init__(self, window: str | None = None, expect_window: str | None = None,
                 point: tuple[int, int] | None = None, typed: bool = False):
        devices.begin_call()
        #: The window the result says a click reached, to check afterwards
        #: that focus did not go somewhere else instead.
        self.claimed: dict | None = None
        self.before = _snapshot()
        #: Whether this action puts text into something, which is when "did I
        #: just modify a real document?" is worth a look.
        self.typed = typed
        self.wins, self.target = _guard(self.before, window, expect_window, point)


#: How long the look inside the focused window after an action may take.
INSPECT_BUDGET = 0.15

#: Dialogs named in the previous result, as (window id, title), so a dialog
#: that is still open is not announced as new on every call.
_last_dialogs: set = set()


def _inspect(win: dict | None, budget: float = INSPECT_BUDGET) -> list[dict]:
    """Add to win what only its accessibility tree shows; return its dialogs.

    Sets 'unsaved' (a modified marker in the header - GNOME Text Editor keeps
    it out of the title), 'shown_title' (the header's title, when the window
    title the application reports is stale) and 'dialogs' (dialogs drawn
    inside the window, which the window list cannot see). Best effort and
    time-boxed: this runs after every action, and finding nothing is normal.
    """
    if win is None or not atspi.available():
        return []
    try:
        frame, _note = atspi.find_frame(win.get("pid"), str(win.get("title", "")))
        if frame is None:
            return []
        found = atspi.inspect_window(frame, budget)
    except Exception:  # noqa: BLE001 - a hint must never break an action
        return []
    if found["unsaved"]:
        win["unsaved"] = True
    shown = found.get("header_title")
    title = str(win.get("title", ""))
    if shown and _norm(shown) and _norm(shown) != _norm(title):
        if windowstate.stale_title(title, shown):
            win["shown_title"] = shown
            win["title_stale"] = True
        elif _norm(shown) not in _norm(title):
            win["shown_title"] = shown
    if found["dialogs"]:
        win["dialogs"] = found["dialogs"]
    return found["dialogs"]


def _dialog_text(dialog: dict) -> str:
    text = f'"{dialog.get("title") or "(untitled)"}"'
    if dialog.get("message"):
        text += f' ({dialog["message"]})'
    if dialog.get("buttons"):
        text += " - buttons: " + ", ".join(dialog["buttons"])
    return text


def _dialog_lines(win: dict | None, dialogs: list[dict]) -> list[str]:
    """'New dialog in ...' lines, and remember them for the next call."""
    global _last_dialogs
    current = set()
    lines = []
    for dialog in dialogs:
        key = (str(win["id"]) if win else "", dialog.get("title", ""))
        current.add(key)
        if dialog.get("whole_window"):
            lines.append(f"Dialog {_dialog_text(dialog)}")
            continue
        where = windowstate.label(win) if win else "the focused window"
        prefix = "Dialog still open" if key in _last_dialogs else "New dialog"
        lines.append(f"{prefix} in {where}: {_dialog_text(dialog)}")
    _last_dialogs = current
    return lines


def _claim_note(act: "Action", after: list[dict] | None) -> str:
    """Warn when focus went to a window other than the one a click named.

    A click on a window focuses it, so focus moving anywhere else means the
    click reached something other than what the result said.
    """
    claimed = act.claimed
    if not claimed or after is None:
        return ""
    focus = windowstate.focused_of(after)
    before = windowstate.focused_of(act.before)
    if focus is None or str(focus["id"]) == str(claimed.get("id")):
        return ""
    if before is not None and str(before["id"]) == str(focus["id"]):
        return ""
    if str(focus.get("transient_for")) == str(claimed.get("id")) or (
            claimed.get("pid") and focus.get("pid") == claimed.get("pid")):
        return ""
    return (f"WARNING: keyboard focus went to {windowstate.label(focus)}, not to "
            f"the window named above - the click may have reached it instead.")


# --------------------------------------------------------------- capture


def _focused_point(wins: list[dict] | None) -> tuple[int, int] | None:
    win = windowstate.focused_of(wins)
    if win is None:
        return None
    return (int(win.get("x", 0)) + int(win.get("width", 0)) // 2,
            int(win.get("y", 0)) + int(win.get("height", 0)) // 2)


def _capture_scope(scope: str, point: tuple[int, int] | None = None,
                   wins: list[dict] | None = None,
                   act: "Action | None" = None) -> list[dict]:
    if scope == "desktop":
        return tool_screenshot()
    if scope == "window":
        win = None
        if act is not None and act.target is not None:
            win = next((w for w in wins or [] if w["id"] == act.target["id"]), None)
        win = win or windowstate.focused_of(wins)
        if win is not None:
            box = stability.clip((win["x"], win["y"], win["width"], win["height"]))
            if box is not None:
                return tool_screenshot(region=dict(zip(("x", "y", "width", "height"), box)))
    where = point or _last_point[0] or _focused_point(wins)
    mon = _monitor_at(*where) if where else None
    if mon is None or len(geometry.get_desktop().monitors) < 2:
        return tool_screenshot()
    return tool_screenshot(monitor=mon.name)


def _with_shot(text: str, scope: str = "monitor",
               point: tuple[int, int] | None = None,
               settle_ms: int | None = None, act: "Action | None" = None):
    """Finish an action's result: wait for the UI, report state, attach a shot.

    The window report is read after the settle delay, so a dialog the action
    opened is already there. With scope "none" there is no delay unless one is
    asked for - that is the fast path for steps whose outcome is not needed.

    A failed capture must not turn a successful action into a failed tool
    call - the model would retry an action that already happened.
    """
    #: Input is over; the indicator can start to go while the UI settles.
    devices.release()
    if point is not None:
        _last_point[0] = point
    if settle_ms is None:
        delay = 0 if scope == "none" else SETTLE_MS
    else:
        delay = max(0, int(settle_ms))
    if delay:
        time.sleep(delay / 1000.0)

    after = _snapshot() if act is not None and act.before is not None else None
    if act is not None:
        focus = windowstate.focused_of(after)
        dialogs = _inspect(focus)
        #: A dialog that was open before this input and still shows is often
        #: just animating closed (libadwaita fades it out); look again briefly
        #: rather than report an answered dialog as still waiting.
        deadline = time.monotonic() + 0.4
        while (devices.used() and focus is not None and time.monotonic() < deadline
               and any((str(focus["id"]), d.get("title", "")) in _last_dialogs
                       for d in dialogs)):
            time.sleep(0.1)
            after = _snapshot() or after
            focus = windowstate.focused_of(after)
            dialogs = _inspect(focus)
        lines = [windowstate.state_text(act.before, after)]
        lines += _dialog_lines(focus, dialogs)
        lines.append(_claim_note(act, after))
        used = devices.used()
        if used:
            lines.append("Input: " + ", ".join(used))
        report = "\n".join(line for line in lines if line)
        if report:
            text = f"{text}\n{report}"
    if scope == "none":
        return text
    try:
        shot = _capture_scope(scope, point, after, act)
    except Exception as exc:  # noqa: BLE001 - see docstring
        return f"{text}\n(The action succeeded, but the screenshot after it failed: {exc})"
    return [{"type": "text", "text": text}] + shot


# ------------------------------------------------------------------ waiting


WAIT_CONDITIONS = ["screen_stable", "screen_changed", "window_exists",
                   "window_gone", "window_focused"]

#: Fields shared by the wait_for tool and the wait_for batch step.
WAIT_PROPS = {
    "quiet_ms": {
        "type": "integer", "minimum": stability.MIN_QUIET_MS,
        "maximum": stability.MAX_QUIET_MS, "default": STABLE_MS,
        "description": "For screen_stable: how long nothing may change.",
    },
    "window": {
        "type": "string",
        "description": "Watch only this window's application (title substring, "
                       "app name, or id). Without it the focused application "
                       "is watched, so activity elsewhere on screen - a ticking "
                       "timer, the clock - does not hold things up.",
    },
    "region": {
        "type": "object",
        "description": "Watch only this rectangle of the desktop, in pixels.",
        "properties": {
            "x": {"type": "integer"}, "y": {"type": "integer"},
            "width": {"type": "integer"}, "height": {"type": "integer"},
        },
        "required": ["x", "y", "width", "height"],
    },
    "scope": {
        "type": "string", "enum": ["app", "screen"], "default": "app",
        "description": "'screen' watches everything on screen instead of the "
                       "focused application.",
    },
}


def _wait_target(window, region, scope, wins):
    """Resolve wait_for's scoping fields to (window, pixel box, whole screen)."""
    box = None
    if region:
        box = stability.clip((int(region["x"]), int(region["y"]),
                              int(region["width"]), int(region["height"])))
        if box is None:
            raise ToolError("region is outside the desktop or smaller than 8x8 pixels.")
    win = None
    if window:
        if wins is None:
            raise ToolError("'window' needs window listing, which is not "
                            "available on this desktop.")
        try:
            win = windowstate.resolve(wins, window)
        except windowstate.GuardError as exc:
            raise ToolError(str(exc)) from exc
    return win, box, scope == "screen"


def _pixel_box(win, box, screen, wins):
    """The area to compare pixels over for a wait target."""
    if box is not None or screen:
        return box
    win = win or windowstate.focused_of(wins)
    return stability.app_box(wins, win) if win is not None and wins else None


def _change_baseline(window=None, region=None, scope="app"):
    """A frame to compare screen_changed against, taken before an action."""
    wins = _snapshot()
    win, box, screen = _wait_target(window, region, scope, wins)
    return stability.frame(_pixel_box(win, box, screen, wins))


def _wait_for(condition: str, value: str | None = None, timeout: float = 10.0,
              baseline=None, quiet_ms: int | None = None, window: str | None = None,
              region: dict | None = None, scope: str = "app") -> tuple[bool, float, str]:
    """Wait for a condition. Returns (met, seconds_waited, how).

    baseline is a frame taken before the action being waited on; without it,
    screen_changed compares against the screen as it is now.
    """
    if condition not in WAIT_CONDITIONS:
        raise ToolError(f"Unknown condition {condition!r}. "
                        f"Use one of: {', '.join(WAIT_CONDITIONS)}")
    timeout = max(0.1, min(60.0, float(timeout)))
    start = time.monotonic()
    deadline = start + timeout

    if condition.startswith("window_"):
        if not value:
            raise ToolError(f"{condition} needs 'value': a title or app substring.")
        while True:
            try:
                wins = windows.list_windows()
            except windows.WindowError as exc:
                raise ToolError(str(exc)) from exc
            hits = [w for w in wins if windowstate.matches(w, value)]
            if condition == "window_exists" and hits:
                return True, time.monotonic() - start, "window list"
            if condition == "window_gone" and not hits:
                return True, time.monotonic() - start, "window list"
            if condition == "window_focused" and any(w.get("focused") for w in hits):
                return True, time.monotonic() - start, "window list"
            if time.monotonic() >= deadline:
                return False, time.monotonic() - start, "window list"
            time.sleep(0.1)

    wins = _snapshot()
    win, box, screen = _wait_target(window, region, scope, wins)
    quiet = STABLE_MS if quiet_ms is None else quiet_ms

    if condition == "screen_stable":
        return stability.wait_stable(quiet, timeout, box=box, window=win,
                                     wins=wins, screen=screen)

    # screen_changed
    area = _pixel_box(win, box, screen, wins)
    prev = baseline if baseline is not None else stability.frame(area)
    if baseline is not None and stability.differs(
            prev, stability.frame(area), stability.CHANGE_FRACTION):
        # The change may already have happened between the action and now.
        return True, time.monotonic() - start, "pixels"
    while time.monotonic() < deadline:
        time.sleep(stability.POLL)
        if stability.differs(prev, stability.frame(area), stability.CHANGE_FRACTION):
            return True, time.monotonic() - start, "pixels"
    return False, time.monotonic() - start, "pixels"


def _describe_wait(condition: str, value: str | None, met: bool, took: float,
                   timeout: float, how: str = "") -> str:
    what = condition + (f" {value!r}" if value else "")
    if met:
        return f"{what}: met after {took:.1f} s" + (f" (by {how})" if how else "")
    return f"{what}: NOT met - timed out after {timeout:g} s"


@server.tool(
    "wait_for",
    "Wait on this machine until something happens, instead of sleeping and "
    "taking screenshots to check. Conditions: screen_stable (nothing has "
    "repainted for quiet_ms - a page or dialog finished loading; typically "
    "returns in about 0.3 s), screen_changed (anything changed), "
    "window_exists / window_gone / window_focused (a window whose title or "
    "app contains 'value'). By default the focused application is watched; "
    "narrow it with 'window' or 'region', or widen it with scope 'screen'.",
    {
        "type": "object",
        "properties": {
            "condition": {"type": "string", "enum": WAIT_CONDITIONS},
            "value": {
                "type": "string",
                "description": "Title or app substring, for the window_ conditions.",
            },
            "timeout_seconds": {
                "type": "number", "minimum": 0.1, "maximum": 60, "default": 10,
            },
            **WAIT_PROPS,
            **SHOT_PROPS,
        },
        "required": ["condition"],
    },
    annotations={"readOnlyHint": True, "title": "Wait for"},
)
def tool_wait_for(condition: str, value: str | None = None,
                  timeout_seconds: float = 10.0, screenshot_after: str = "monitor",
                  settle_ms: int | None = None, quiet_ms: int | None = None,
                  window: str | None = None, region: dict | None = None,
                  scope: str = "app"):
    act = Action()
    met, took, how = _wait_for(condition, value, timeout_seconds, None, quiet_ms,
                               window, region, scope)
    text = _describe_wait(condition, value, met, took, timeout_seconds, how)
    #: The wait itself established that the screen is settled; another
    #: settle delay before the screenshot would only add latency.
    return _with_shot(text, screenshot_after, None,
                      0 if settle_ms is None else settle_ms, act)


# ------------------------------------------------------- accessibility tree
#
# Reading a button's position off a downscaled screenshot is the main source
# of misclicks. Where the toolkit publishes an accessibility tree, the exact
# bounds are looked up instead.


def _norm(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _window_elements(query: str):
    """Resolve a window and read its interactive elements.

    Returns (window, frame, elements, info, notes).
    """
    win, frame, notes = _window_frame(query)
    try:
        elements, info = atspi.collect(
            frame, (int(win["x"]), int(win["y"])),
            (int(win["width"]), int(win["height"])))
    except atspi.AtspiError as exc:
        raise ToolError(str(exc)) from exc
    if info.get("offset_warning"):
        notes.append(info["offset_warning"])
    if info.get("truncated"):
        notes.append("The tree was too large to read completely; results are partial.")
    return win, frame, _dedupe(elements), info, notes


def _dedupe(elements: list[dict]) -> list[dict]:
    """Drop the second of two elements with the same name and bounds.

    GTK publishes some controls twice - a toggle button and the button inside
    it, both named "Basic" over the same pixels - and listing both doubles the
    output and makes every name lookup ambiguous. The one that can be pressed
    is kept.
    """
    kept: dict[tuple, int] = {}
    out: list[dict] = []
    for el in elements:
        key = (el["name"], el["x"], el["y"], el["width"], el["height"])
        if not el["name"] or key not in kept:
            kept[key] = len(out)
            out.append(el)
        elif "_action" in el and "_action" not in out[kept[key]]:
            out[kept[key]] = el
    return out


def _window_frame(query: str, retried: bool = False):
    """Resolve a window to its accessible frame. Returns (window, frame, notes)."""
    if not atspi.available():
        raise ToolError(atspi.unavailable_reason())
    wins = _snapshot()
    if wins is None:
        raise ToolError("Window listing is not available on this desktop, and "
                        "the accessibility tree is read per window.")
    try:
        win = windowstate.resolve(wins, query)
    except windowstate.GuardError as exc:
        raise ToolError(str(exc)) from exc
    notes = []
    try:
        frame, note = atspi.find_frame(win.get("pid"), str(win.get("title", "")))
        if frame is None and not retried:
            # Qt, Chromium and Firefox publish nothing until accessibility is
            # on for the session; GTK always does. Switch it on once and look
            # again - it lasts only until the accessibility bus restarts.
            if atspi.enable_accessibility():
                time.sleep(0.6)
                win, frame, more = _window_frame(query, retried=True)
                return win, frame, [
                    "Accessibility was switched on for this session (it resets "
                    "at logout). Applications started before that may need "
                    "restarting to publish their controls."] + more
        if note:
            notes.append(note)
        if frame is None:
            raise ToolError(
                f"{windowstate.label(win)} publishes no accessibility tree. "
                "Fall back to screenshot coordinates.")
    except atspi.AtspiError as exc:
        raise ToolError(str(exc)) from exc
    return win, frame, notes


def _filter_elements(elements: list[dict], name: str | None, role: str | None,
                     include_disabled: bool = True) -> list[dict]:
    out = []
    for el in elements:
        if name and name.lower() not in el["name"].lower():
            continue
        if role and _norm(role) not in _norm(el["role"]):
            continue
        if not include_disabled and "disabled" in el.get("states", ()):
            continue
        out.append(el)
    return out


def _public(element: dict, index: int) -> dict:
    return {"index": index, **{k: v for k, v in element.items() if not k.startswith("_")}}


@server.tool(
    "list_elements",
    "List the interactive elements of a window - buttons, fields, menu items, "
    "tabs, links - with their role, name, state, and exact bounds in desktop "
    "pixels, read from the application's accessibility tree. Prefer this to "
    "estimating coordinates from a screenshot, and click the result with "
    "click_element (most reliable) or at its 'center'. Bounds come from the "
    "toolkit and can be a few pixels off for some widgets, so check them "
    "against a screenshot before clicking small targets by coordinates. Works "
    "for GTK and Qt applications and for browsers with accessibility on; an "
    "application that publishes nothing reports so, and you fall back to "
    "screenshots.",
    {
        "type": "object",
        "properties": {
            "window": {"type": "string",
                       "description": "Window title substring, app name, or id."},
            "name": {"type": "string",
                     "description": "Only elements whose name contains this."},
            "role": {"type": "string",
                     "description": "Only this kind of element, e.g. 'button', "
                                    "'entry', 'menu item', 'check box'."},
            "include_disabled": {"type": "boolean", "default": True},
            "limit": {"type": "integer", "default": 80, "minimum": 1, "maximum": 500},
            "verbose": {"type": "boolean", "default": False,
                        "description": "JSON with every field instead of one "
                                       "line per element."},
        },
        "required": ["window"],
    },
    annotations={"readOnlyHint": True, "title": "List elements"},
)
def tool_list_elements(window: str, name: str | None = None, role: str | None = None,
                       include_disabled: bool = True, limit: int = 80,
                       verbose: bool = False):
    win, _frame, elements, _info, notes = _window_elements(window)
    matched = _filter_elements(elements, name, role, include_disabled)
    shown = matched[:max(1, int(limit))]
    if not verbose:
        lines = [f"{windowstate.label(win)}: {len(shown)} elements "
                 "(index role \"name\" x,y wxh; click_element takes name/role/index)"]
        lines += [_element_line(el, i) for i, el in enumerate(shown)]
        if len(matched) > len(shown):
            lines.append(f"... {len(matched) - len(shown)} more; narrow with name or role.")
        lines += [f"Note: {n}" for n in notes]
        return "\n".join(lines)
    result = {
        "window": windowstate.label(win),
        "count": len(shown),
        "elements": [_public(el, i) for i, el in enumerate(shown)],
    }
    if len(matched) > len(shown):
        result["matched"] = len(matched)
        result["note"] = "List truncated at limit; narrow with name or role."
    if notes:
        result["notes"] = notes
    return result


#: Actions that mean "press it"; listing them on every button says nothing.
_PLAIN_ACTIONS = {"click", "press", "activate", "toggle"}


def _element_line(el: dict, index: int) -> str:
    """'12 button "3" 3180,958 64x44' plus whatever is unusual about it."""
    line = (f'{index} {el["role"]} "{el["name"][:60]}" {el["x"]},{el["y"]} '
            f'{el["width"]}x{el["height"]}')
    states = [s for s in el.get("states", ()) if s != "focused"] + (
        ["focused"] if "focused" in el.get("states", ()) else [])
    if states:
        line += f" [{', '.join(states)}]"
    actions = el.get("actions") or []
    if not actions:
        line += " [no action]"
    elif any(a.lower() not in _PLAIN_ACTIONS for a in actions):
        line += f" actions: {', '.join(actions)}"
    if el.get("value"):
        line += f' = "{el["value"]}"'
    return line


def _pick_element(matches: list[dict], name: str | None, role: str | None,
                  index: int | None, win: dict) -> dict:
    where = windowstate.label(win)
    if not matches:
        raise ToolError(f"No element in {where} matches "
                        f"name={name!r} role={role!r}. Use list_elements to see "
                        "what it exposes.")
    if index is not None:
        if not 0 <= int(index) < len(matches):
            raise ToolError(f"index {index} is out of range: {len(matches)} elements match.")
        return matches[int(index)]
    if len(matches) == 1:
        return matches[0]
    if name:
        exact = [m for m in matches if m["name"].lower() == name.lower()]
        if len(exact) == 1:
            return exact[0]
    options = "; ".join(f'[{i}] {m["role"]} "{m["name"][:40]}" at {tuple(m["center"])}'
                        for i, m in enumerate(matches[:8]))
    raise ToolError(f"{len(matches)} elements in {where} match - pass 'index' to "
                    f"choose one: {options}")


ELEMENT_METHODS = ["auto", "action", "mouse"]


def _click_element(window: str, name: str | None, role: str | None,
                   index: int | None, button: str, count: int,
                   method: str, act: "Action | None" = None) -> tuple[str, tuple[int, int]]:
    """Find an element and click (or activate) it. Returns (text, point).

    A control's own accessibility action is more dependable than a mouse
    click: it needs no coordinates, and toolkit-reported bounds are sometimes
    off (GTK4 can offset a widget by its margin). So 'auto' uses the action for
    an ordinary left click when the control has one, and the mouse otherwise.
    """
    if not (name or role):
        raise ToolError("click_element needs a 'name' or a 'role'.")
    if method not in ELEMENT_METHODS:
        raise ToolError(f"method must be one of: {', '.join(ELEMENT_METHODS)}")
    win, frame, elements, _info, notes = _window_elements(window)
    matches = _filter_elements(elements, name, role, include_disabled=False)
    el = _pick_element(matches, name, role, index, win)
    what = f'{el["role"]} "{el["name"]}"'
    point = (int(el["center"][0]), int(el["center"][1]))
    extra = f" Note: {' '.join(notes)}" if notes else ""

    plain_left = button == "left" and int(count) == 1
    if method == "action" or (method == "auto" and plain_left and "_action" in el):
        if "_action" not in el:
            raise ToolError(f"{what} exposes no action; use method 'mouse'.")
        #: The action needs neither the pointer nor focus, so the window is
        #: left where it is: raising it would take focus from whatever the
        #: user is working in.
        if atspi.do_action(frame, el["_path"], el["_action"]):
            devices.note(devices.ACTION)
            return (f"Pressed {what} in {windowstate.label(win)} via its "
                    f"accessibility action, in the background (window not "
                    f"raised, focus untouched).{extra}"), point
        if method == "action":
            raise ToolError(f"{what} did not accept its action; use method 'mouse'.")

    _require_input()
    if act is None:
        act = Action()
    act.wins, act.target = _guard(_snapshot(), str(win["id"]), None, point)
    landed = _click(act, point, button, int(count))
    return f"Clicked {what} at {point}{landed}.{extra}", point


@server.tool(
    "click_element",
    "Click a control by name or role instead of by coordinates, using the "
    "window's accessibility tree. By default a plain left click runs the "
    "control's own accessibility action when it has one: exact, and done in "
    "the background - the window is not raised and the user's pointer, "
    "keyboard and focus are untouched, so it works on a covered window. "
    "Otherwise (or with method 'mouse') the window is raised and the real "
    "pointer clicks, refused if something still covers the control. If "
    "several elements match, the error lists them with indexes - pass "
    "'index' to pick one.",
    {
        "type": "object",
        "properties": {
            "window": {"type": "string",
                       "description": "Window title substring, app name, or id."},
            "name": {"type": "string",
                     "description": "The control's name (case-insensitive substring)."},
            "role": {"type": "string",
                     "description": "Control type, e.g. 'button', 'menu item', 'entry'."},
            "index": {"type": "integer", "minimum": 0,
                      "description": "Which match to use when several fit."},
            "button": {"type": "string", "enum": ["left", "right", "middle"],
                       "default": "left"},
            "count": {"type": "integer", "default": 1, "minimum": 1, "maximum": 3},
            "method": {"type": "string", "enum": ELEMENT_METHODS, "default": "auto"},
            **SHOT_PROPS,
        },
        "required": ["window"],
    },
    annotations={"title": "Click element"},
)
def tool_click_element(window: str, name: str | None = None, role: str | None = None,
                       index: int | None = None, button: str = "left", count: int = 1,
                       method: str = "auto", screenshot_after: str = "monitor",
                       settle_ms: int | None = None):
    act = Action()
    text, point = _click_element(window, name, role, index, button, count, method, act)
    time.sleep(ACTION_PAUSE)
    return _with_shot(text, screenshot_after, point, settle_ms, act)


# ------------------------------------------------------- text, no keyboard


TEXT_MODES = ["insert", "replace", "append"]


def _text_target(window: str, name: str | None, role: str | None,
                 index: int | None, editable: bool, several: bool = False):
    """Find a text element. Returns (window, frame, element, notes).

    With several=True, element is a list of every match when more than one
    fits and no index was given, instead of an error.

    With neither name nor role, the window's focused editable element is
    used, or its only one.
    """
    if not atspi.available():
        raise ToolError(atspi.unavailable_reason())
    win, frame, notes = _window_frame(window)
    try:
        nodes, complete = atspi.text_nodes(
            frame, (int(win["x"]), int(win["y"])), editable_only=editable)
    except atspi.AtspiError as exc:
        raise ToolError(str(exc)) from exc
    if not complete:
        notes.append("The tree was too large to read completely.")
    matches = _filter_elements(nodes, name, role)
    if not (name or role) and len(matches) > 1 and index is None:
        focused = [n for n in matches if n["focused"]]
        if len(focused) == 1:
            matches = focused
        else:
            #: The text area of an editor is far bigger than any field.
            matches.sort(key=lambda n: -n["width"] * n["height"])
            if matches[0]["width"] * matches[0]["height"] > \
                    4 * matches[1]["width"] * matches[1]["height"]:
                matches = matches[:1]
    if not matches:
        what = "editable text" if editable else "text"
        raise ToolError(
            f"No {what} element in {windowstate.label(win)} matches name={name!r} "
            f"role={role!r}."
            + (" type_element needs one that accepts text through the "
               "accessibility interface; otherwise focus the field and use "
               "type_text (which takes the keyboard)." if editable else ""))
    if several and index is None and len(matches) > 1:
        return win, frame, matches[:8], notes
    el = _pick_element(matches, name, role, index, win)
    return win, frame, el, notes


def _type_element(window: str, text: str, name: str | None = None,
                  role: str | None = None, index: int | None = None,
                  mode: str = "insert") -> str:
    if mode not in TEXT_MODES:
        raise ToolError(f"mode must be one of: {', '.join(TEXT_MODES)}")
    win, frame, el, notes = _text_target(window, name, role, index, editable=True)
    what = f'{el["role"]} "{el["name"][:40]}"' if el["name"] else el["role"]
    if not el["_editable_iface"]:
        raise ToolError(
            f"{what} in {windowstate.label(win)} is editable but does not accept "
            "text through the accessibility interface. Focus it and use "
            "type_text instead (that takes the keyboard).")
    try:
        offset, total = atspi.edit_text(frame, el["_path"], str(text), mode)
    except atspi.AtspiError as exc:
        raise ToolError(f"{exc} Focus the field and use type_text instead "
                        "(that takes the keyboard).") from exc
    devices.note(devices.EDITABLE_TEXT)
    done = {"replace": "Replaced the text of",
            "append": "Appended to", "insert": f"Inserted at offset {offset} of"}[mode]
    extra = f" Note: {' '.join(notes)}" if notes else ""
    return (f"{done} {what} in {windowstate.label(win)}: {len(text)} characters, "
            f"in the background (no keyboard, focus untouched). It now holds "
            f"{total} characters.{extra}")


def _read_element_text(window: str, name: str | None = None, role: str | None = None,
                       index: int | None = None, max_chars: int = 2000) -> str:
    win, frame, el, notes = _text_target(window, name, role, index, editable=False,
                                         several=True)
    if isinstance(el, list):
        #: Several fit: show each briefly rather than make the caller guess
        #: an index and come back.
        parts = [f"{len(el)} elements in {windowstate.label(win)} match; pass "
                 "index to read one in full:"]
        for i, item in enumerate(el):
            try:
                text, total = atspi.read_text(frame, item["_path"], 200)
            except atspi.AtspiError as exc:
                text, total = f"(unreadable: {exc})", 0
            what = f'{item["role"]} "{item["name"][:40]}"' if item["name"] else item["role"]
            more = f" (+{total - len(text)} more)" if total > len(text) else ""
            parts.append(f"[{i}] {what} at {tuple(item['center'])}: {text!r}{more}")
        return "\n".join(parts)
    try:
        text, total = atspi.read_text(frame, el["_path"], max(1, int(max_chars)))
    except atspi.AtspiError as exc:
        raise ToolError(str(exc)) from exc
    what = f'{el["role"]} "{el["name"][:40]}"' if el["name"] else el["role"]
    head = f"{what} in {windowstate.label(win)}, {total} characters"
    if total > len(text):
        head += f" (first {len(text)} shown)"
    if notes:
        head += f". Note: {' '.join(notes)}"
    return f"{head}:\n{text}"


ELEMENT_LOOKUP = {
    "window": {"type": "string",
               "description": "Window title substring, app name, or id."},
    "name": {"type": "string",
             "description": "The element's accessible name (case-insensitive "
                            "substring). Omit name and role for the window's "
                            "focused or main text area."},
    "role": {"type": "string",
             "description": "Element type, e.g. 'text', 'entry'."},
    "index": {"type": "integer", "minimum": 0,
              "description": "Which match to use when several fit."},
}


@server.tool(
    "type_element",
    "Put text into a text field or editor through the accessibility interface, "
    "without the keyboard: the window does not need focus and is not raised, so "
    "the user can keep working. mode 'insert' (at the caret), 'append' (at the "
    "end) or 'replace' (all of it). Fails with an explanation if the element "
    "does not accept text this way - then focus it and use type_text.",
    {
        "type": "object",
        "properties": {
            **ELEMENT_LOOKUP,
            "text": {"type": "string"},
            "mode": {"type": "string", "enum": TEXT_MODES, "default": "insert"},
        },
        "required": ["window", "text"],
    },
    annotations={"title": "Type into element"},
)
def tool_type_element(window: str, text: str, name: str | None = None,
                      role: str | None = None, index: int | None = None,
                      mode: str = "insert"):
    act = Action(typed=True)
    result = _type_element(window, text, name, role, index, mode)
    return _with_shot(result, "none", None, None, act)


@server.tool(
    "read_element_text",
    "Read the text of a field, editor, or label through the accessibility "
    "interface - to check what a field or document contains without a "
    "screenshot. Works on background windows.",
    {
        "type": "object",
        "properties": {
            **ELEMENT_LOOKUP,
            "max_chars": {"type": "integer", "default": 2000, "minimum": 1,
                          "maximum": 100000},
        },
        "required": ["window"],
    },
    annotations={"readOnlyHint": True, "title": "Read element text"},
)
def tool_read_element_text(window: str, name: str | None = None, role: str | None = None,
                           index: int | None = None, max_chars: int = 2000):
    return _read_element_text(window, name, role, index, max_chars)


# ---------------------------------------------------------------------- batch

BATCH_ACTIONS = ["click", "move", "drag", "scroll", "type", "keys", "wait",
                 "wait_for", "focus_window", "assert", "if_window", "click_element",
                 "type_element", "read_element_text"]
MAX_BATCH_STEPS = 50
MAX_BATCH_DEPTH = 3
_POINTER_ACTIONS = ("click", "move", "drag", "scroll")
_INPUT_ACTIONS = _POINTER_ACTIONS + ("type", "keys")


def _step_point(step: dict) -> tuple[int, int] | None:
    if "to_x" in step and "to_y" in step:
        return int(step["to_x"]), int(step["to_y"])
    if "x" in step and "y" in step:
        return int(step["x"]), int(step["y"])
    return None


def _guard_point(step: dict):
    """Where a step's pointer lands first - the point its guard is judged at."""
    if step.get("action") == "drag":
        return int(step["from_x"]), int(step["from_y"])
    return _step_point(step) if step.get("action") in _POINTER_ACTIONS else None


def _batch_types(steps: list) -> bool:
    """Whether any step, however nested, enters text or presses keys."""
    for step in steps:
        if not isinstance(step, dict):
            continue
        if step.get("action") in ("type", "keys"):
            return True
        for branch in ("then", "else"):
            if isinstance(step.get(branch), list) and _batch_types(step[branch]):
                return True
    return False


def _duration(seconds: float) -> str:
    return f"{seconds * 1000:.0f} ms" if seconds < 1 else f"{seconds:.1f} s"


def _check_assertion(kind: str, value: str, wins: list[dict]) -> str | None:
    """None when the assertion holds, otherwise why it does not."""
    if kind == "focused":
        focus = windowstate.focused_of(wins)
        if focus is None:
            return f"expected focus on {value!r}, but no window has focus"
        if not windowstate.matches(focus, value):
            return (f"expected focus on {value!r}, but "
                    f"{windowstate.label(focus)} has it")
        return None
    if kind == "dialog":
        return _check_dialog(value, wins)
    hits = [w for w in wins if windowstate.matches(w, value)]
    if kind == "window_exists" and not hits:
        open_ = ", ".join(f'"{windowstate.short(w, 30)}"' for w in wins[:6])
        return f"no window matches {value!r} (open: {open_ or 'none'})"
    if kind == "window_gone" and hits:
        return f"{windowstate.label(hits[0])} is still open"
    return None


def _check_dialog(value: str, wins: list[dict]) -> str | None:
    """None if a dialog matching value is open: a dialog window, or one drawn
    inside the focused window."""
    needle = value.lower()
    for win in wins:
        if windowstate.is_dialog(win) and windowstate.visible(win) \
                and windowstate.matches(win, value):
            return None
    focus = windowstate.focused_of(wins)
    inner = _inspect(focus)
    for dialog in inner:
        if needle in f'{dialog.get("title", "")} {dialog.get("message", "")}'.lower():
            return None
    seen = [f'"{d.get("title", "")}"' for d in inner] + [
        f'"{windowstate.short(w, 30)}"' for w in wins if windowstate.is_dialog(w)]
    return (f"no dialog matching {value!r} is open"
            + (f" (open: {', '.join(seen)})" if seen else ""))


ASSERT_KINDS = ("focused", "window_exists", "window_gone", "dialog")


def _run_assert(step: dict) -> str:
    checks = [(k, str(step[k])) for k in ASSERT_KINDS if k in step]
    if not checks:
        raise ToolError(f"assert needs one of: {', '.join(ASSERT_KINDS)}")
    deadline = time.monotonic() + max(0.0, min(30.0, float(step.get("timeout_seconds", 0.5))))
    while True:
        try:
            wins = windows.list_windows()
        except windows.WindowError as exc:
            raise ToolError(str(exc)) from exc
        problems = [p for k, v in checks if (p := _check_assertion(k, v, wins))]
        if not problems:
            return "assert " + ", ".join(f"{k}={v!r}" for k, v in checks) + ": ok"
        if time.monotonic() >= deadline:
            raise ToolError("assert failed: " + "; ".join(problems))
        time.sleep(0.1)


def _run_step(step: dict, ctx: dict) -> str:
    """Run one step and describe it. Raises ToolError (or KeyError) on failure."""
    action = step.get("action")
    act = ctx.get("act")
    if act is None and action in _INPUT_ACTIONS + ("click_element",):
        act = ctx["act"] = Action()
    if action in _INPUT_ACTIONS:
        _require_input()
        if action in _POINTER_ACTIONS:
            #: The user may have taken the mouse back since the last step;
            #: clicking now would land wherever they left it.
            try:
                devices.check_pointer()
            except devices.UserMoved as exc:
                raise _BatchStop(f"step {ctx['num']}: {exc}") from exc
        window, expect = step.get("window"), step.get("expect_window")
        act.wins, act.target = None, None
        if window or expect:
            act.wins, act.target = _guard(_snapshot(), window, expect, _guard_point(step))
        elif action == "click" and windows.fast_listing():
            act.wins = _snapshot()

    if action == "click":
        button = step.get("button", "left")
        count = int(step.get("count", 1))
        x, y = int(step["x"]), int(step["y"])
        landed = _click(act, (x, y), button, count)
        return f"click {button} x{count} at ({x}, {y}){landed}"
    if action == "move":
        point = (int(step["x"]), int(step["y"]))
        devices.engage(devices.POINTER, point)
        input_backend.move(*point)
        devices.placed(point)
        return f"move to ({step['x']}, {step['y']})"
    if action == "drag":
        start = (int(step["from_x"]), int(step["from_y"]))
        end = (int(step["to_x"]), int(step["to_y"]))
        _confirm_point(act, start)
        devices.engage(devices.POINTER, start)
        input_backend.drag(*start, *end, button=step.get("button", "left"))
        devices.placed(end)
        return f"drag ({step['from_x']}, {step['from_y']}) -> ({step['to_x']}, {step['to_y']})"
    if action == "scroll":
        x, y = step.get("x"), step.get("y")
        point = (int(x), int(y)) if x is not None and y is not None else None
        direction = step.get("direction", "down")
        amount = int(step.get("amount", 3))
        devices.engage(devices.POINTER, point)
        input_backend.scroll(int(x) if x is not None else None,
                             int(y) if y is not None else None,
                             direction=direction, amount=amount)
        devices.placed(point)
        return f"scroll {direction} {amount}"
    if action == "type":
        text = str(step["text"])
        devices.engage(devices.KEYBOARD)
        note = input_backend.type_text(text, delay=int(step.get("delay_ms", 12)) / 1000.0)
        return f"type {len(text)} chars ({note})"
    if action == "keys":
        devices.engage(devices.KEYBOARD)
        try:
            input_backend.press_sequence(str(step["keys"]))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return f"keys {step['keys']}"
    if action == "wait":
        seconds = max(0.0, min(30.0, float(step.get("seconds", 0.5))))
        time.sleep(seconds)
        return f"wait {seconds:g} s"
    if action == "wait_for":
        condition = step.get("condition", "screen_stable")
        timeout = float(step.get("timeout_seconds", 10))
        met, took, how = _wait_for(
            condition, step.get("value"), timeout, ctx.pop("baseline", None),
            step.get("quiet_ms"), step.get("window"), step.get("region"),
            step.get("scope", "app"))
        desc = "wait_for " + _describe_wait(condition, step.get("value"), met,
                                            took, timeout, how)
        if not met:
            raise ToolError(desc)
        return desc
    if action == "focus_window":
        if not ALLOW_WINDOW_CONTROL:
            raise ToolError("Window control is disabled in this extension's settings.")
        try:
            return f"focus_window: {windows.activate(str(step['window']))}"
        except windows.WindowError as exc:
            raise ToolError(str(exc)) from exc
    if action == "click_element":
        if step.get("method") == "mouse" or step.get("button", "left") != "left" \
                or int(step.get("count", 1)) != 1:
            try:
                devices.check_pointer()
            except devices.UserMoved as exc:
                raise _BatchStop(f"step {ctx['num']}: {exc}") from exc
        text, point = _click_element(
            str(step["window"]), step.get("name"), step.get("role"),
            step.get("index"), step.get("button", "left"),
            int(step.get("count", 1)), step.get("method", "auto"), act)
        ctx["point"] = point
        return text
    if action == "type_element":
        return _type_element(str(step["window"]), str(step["text"]), step.get("name"),
                             step.get("role"), step.get("index"),
                             step.get("mode", "insert"))
    if action == "read_element_text":
        return _read_element_text(str(step["window"]), step.get("name"),
                                  step.get("role"), step.get("index"),
                                  int(step.get("max_chars", 500)))
    if action == "assert":
        return _run_assert(step)
    if action == "if_window":
        return _run_if_window(step, ctx)
    raise ToolError(f"Unknown action {action!r}. Use one of: {', '.join(BATCH_ACTIONS)}")


def _run_if_window(step: dict, ctx: dict) -> str:
    value = str(step["value"])
    condition = step.get("condition", "exists")
    if condition not in ("exists", "focused", "gone"):
        raise ToolError("if_window condition must be exists, focused, or gone.")
    try:
        wins = windows.list_windows()
    except windows.WindowError as exc:
        raise ToolError(str(exc)) from exc
    hits = [w for w in wins if windowstate.matches(w, value)]
    holds = {"exists": bool(hits), "gone": not hits,
             "focused": any(w.get("focused") for w in hits)}[condition]
    branch = "then" if holds else "else"
    chosen = step.get(branch) or []
    if not isinstance(chosen, list):
        raise ToolError(f"if_window '{branch}' must be a list of steps.")
    ctx["depth"] = ctx.get("depth", 0) + 1
    if ctx["depth"] > MAX_BATCH_DEPTH:
        raise ToolError(f"if_window nests deeper than {MAX_BATCH_DEPTH} levels.")
    num, indent = ctx["num"], ctx["indent"]
    ctx["lines"].append(f"{indent}{num}. if_window {value!r} {condition}: "
                        f"{holds} -> {branch} ({len(chosen)} steps)")
    ctx["indent"] = indent + "  "
    try:
        _run_steps(chosen, ctx, label=f"{num}.")
    finally:
        ctx["indent"] = indent
        ctx["num"] = num
        ctx["depth"] -= 1
    return ""


def _run_steps(steps: list, ctx: dict, label: str = "") -> None:
    """Run steps in order, appending one line each to ctx['lines'].

    Raises _BatchStop at the first failure; ctx['lines'] holds what ran.
    """
    for i, step in enumerate(steps):
        num = f"{label}{i + 1}"
        if not isinstance(step, dict):
            raise _BatchStop(f"step {num}: not an object")
        if ctx["ran"] >= MAX_BATCH_STEPS:
            raise _BatchStop(f"more than {MAX_BATCH_STEPS} steps ran")
        nxt = steps[i + 1] if i + 1 < len(steps) else None
        action = step.get("action")
        ctx["num"] = num
        #: screen_changed after an action must compare against the screen
        #: before it, or a change that lands quickly is never seen.
        if (isinstance(nxt, dict) and nxt.get("action") == "wait_for"
                and nxt.get("condition") == "screen_changed"):
            try:
                ctx["baseline"] = _change_baseline(
                    nxt.get("window"), nxt.get("region"), nxt.get("scope", "app"))
            except Exception:  # noqa: BLE001 - fall back to no baseline
                ctx.pop("baseline", None)
        started = time.monotonic()
        try:
            desc = _run_step(step, ctx)
        except KeyError as exc:
            raise _BatchStop(f"step {num} ({action}): missing field {exc}") from exc
        except _BatchStop:
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the model
            raise _BatchStop(f"step {num} ({action}) failed: {exc}") from exc
        took = time.monotonic() - started
        ctx["ran"] += 1
        if desc:
            ctx["lines"].append(f"{ctx['indent']}{num}. {desc} - {_duration(took)}")
        point = _step_point(step)
        if point:
            ctx["point"] = point
        ctx["last"] = step
        if action in _INPUT_ACTIONS:
            #: Give the app a moment to take one input before the next. None is
            #: needed when what follows is a wait or a check - that is already
            #: a wait - or when nothing follows.
            following = nxt.get("action") if isinstance(nxt, dict) else None
            if following not in (None, "wait", "wait_for", "assert", "if_window"):
                time.sleep(0.03 if action == "move" else min(ACTION_PAUSE, 0.08))


class _BatchStop(Exception):
    pass


@server.tool(
    "batch",
    "Run a sequence of actions in one call and get a single screenshot at the "
    "end, plus a report of focus and window changes. Use it whenever you "
    "already know the next few steps - e.g. click a field, type, press enter, "
    "wait for the page. Stops at the first step that fails and reports which "
    "one, with the screenshot of where it stopped. Each step is an object with "
    "'action' plus that action's fields: click {x, y, button?, count?}, move "
    "{x, y}, drag {from_x, from_y, to_x, to_y, button?}, scroll {direction?, "
    "amount?, x?, y?}, type {text, delay_ms?}, keys {keys}, wait {seconds}, "
    "wait_for {condition, value?, timeout_seconds?, quiet_ms?, window?, "
    "region?, scope?} (same as the wait_for tool; a wait_for screen_changed "
    "right after an action compares against the screen from before that "
    "action), focus_window {window}, assert {focused?, window_exists?, "
    "window_gone?, timeout_seconds?} (stops the batch unless every given "
    "condition holds - a title or app substring each), if_window {value, "
    "condition? exists|focused|gone, then: [steps], else: [steps]}, "
    "click_element {window, name?, role?, index?, button?, count?, "
    "method?} (press a control by accessibility name, in the background by "
    "default), type_element {window, text, name?, role?, index?, mode?} and "
    "read_element_text {window, name?, role?, index?, max_chars?} (same as "
    "those tools; the text read is included in the report). assert also takes "
    "dialog: a title or message substring of an open dialog, including one "
    "drawn inside a window. Any click/move/drag/scroll/type/keys step may "
    "carry 'window' (raise that window first, refuse if it is still not the "
    "one the step would reach) or 'expect_window' (refuse unless it already "
    "is). Put one of those, or an assert, ahead of clicks aimed at a window "
    "that might be covered. A batch that uses the real pointer stops if the "
    "user moves the mouse between its steps.",
    {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array", "minItems": 1, "maxItems": MAX_BATCH_STEPS,
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": BATCH_ACTIONS},
                        "window": GUARD_PROPS["window"],
                        "expect_window": GUARD_PROPS["expect_window"],
                        **{k: {"type": "integer"} for k in (
                            "x", "y", "from_x", "from_y", "to_x", "to_y",
                            "count", "amount", "index", "quiet_ms", "max_chars")},
                        **{k: {"type": "string"} for k in (
                            "button", "direction", "text", "keys", "condition",
                            "value", "name", "role", "method", "scope",
                            "focused", "window_exists", "window_gone", "dialog")},
                        "mode": {"type": "string", "enum": TEXT_MODES},
                        "seconds": {"type": "number"},
                        "timeout_seconds": {"type": "number"},
                        "then": {"type": "array", "items": {"type": "object"}},
                        "else": {"type": "array", "items": {"type": "object"}},
                    },
                    "required": ["action"],
                },
            },
            **SHOT_PROPS,
        },
        "required": ["steps"],
    },
    annotations={"title": "Batch actions"},
)
@_needs("input")
def tool_batch(steps: list, screenshot_after: str = "monitor",
               settle_ms: int | None = None):
    if not isinstance(steps, list) or not steps:
        raise ToolError("steps must be a non-empty list.")
    if len(steps) > MAX_BATCH_STEPS:
        raise ToolError(f"At most {MAX_BATCH_STEPS} steps per batch.")

    t0 = time.monotonic()
    act = Action(typed=_batch_types(steps))
    ctx: dict = {"lines": [], "ran": 0, "num": "", "indent": "", "point": None,
                 "act": act}
    failure = None
    try:
        _run_steps(steps, ctx)
    except _BatchStop as exc:
        failure = str(exc)

    elapsed = time.monotonic() - t0
    lines = ctx["lines"]
    if failure:
        lines.append(f"STOPPED - {failure}. Steps after it were not run.")
    lines.append(f"({ctx['ran']} steps in {elapsed:.1f} s)")
    text = "\n".join(lines)

    settle = settle_ms
    last = ctx.get("last")
    if settle is None and isinstance(last, dict) and last.get("action") in (
            "wait_for", "assert"):
        settle = 0
    result = _with_shot(text, screenshot_after, ctx["point"], settle, act)
    if failure and isinstance(result, list):
        result = {"content": result, "isError": True}
    elif failure:
        result = {"content": [{"type": "text", "text": result}], "isError": True}
    return result


# ---------------------------------------------------------------------- entry


def _announce_incomplete(broken: str) -> None:
    """Tell the user on their desktop, at startup, that something is missing.

    The host's log is the only other place this appears, and nobody reads it.
    One notification per server start is the difference between "computer use
    is broken" and a sentence naming what to ask for; it stops appearing as
    soon as setup is complete.
    """
    try:
        notify.send(
            "Claude: Linux Computer Use is not fully set up",
            f"Unavailable: {broken}. Ask Claude to set up computer use.",
            urgency="low",
        )
    except Exception:  # noqa: BLE001 - notifications are never load-bearing
        pass


def main() -> None:
    log(f"starting v{VERSION} on {platform_detect.desktop()}/{platform_detect.session_type()}")

    imported = _ENV_REPORT.get("imported", {})
    if imported:
        log("recovered session environment: "
            + ", ".join(f"{k}<-{src}" for k, (_, src) in imported.items()))
    for warning in _ENV_REPORT.get("warnings", []):
        log(f"warning: {warning}")

    # Surface an incomplete install in the host's log rather than leaving the
    # user to discover it when a tool fails mid-task.
    try:
        state = provision.status(refresh=True)
        if not state["ready"]:
            broken = ", ".join(c["component"] for c in state["components"] if not c["ok"])
            log(f"setup incomplete ({broken}) - call the 'setup' tool for details")
            _announce_incomplete(broken)
    except Exception as exc:  # noqa: BLE001
        log(f"warning: could not check setup state: {exc}")

    input_backend.set_preference(INPUT_BACKEND)
    if INPUT_BACKEND != "auto":
        log(f"input backend pinned to {INPUT_BACKEND}")
    if not ALLOW_INPUT:
        log("input control disabled by configuration")
    if not ALLOW_INSTALL:
        log("automatic dependency installation disabled by configuration")

    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        input_backend.reset_backend()


if __name__ == "__main__":
    main()
