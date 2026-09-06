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

import geometry  # noqa: E402
import platform_detect  # noqa: E402
import provision  # noqa: E402
from backends import apps, clipboard, input as input_backend, notify, screenshot, windows  # noqa: E402
from backends import keymap  # noqa: E402
from mcp_server import MCPServer, ToolError, log  # noqa: E402

VERSION = "1.2.0"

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

INSTRUCTIONS = """\
Controls the user's Linux desktop: screenshots, mouse, keyboard, windows, \
clipboard, and applications.

Always take a screenshot before acting so you can see the current state, and \
again afterwards to confirm the result. Coordinates are in desktop pixels with \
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


def _image_content(path: str, origin: tuple[int, int] = (0, 0)) -> list[dict]:
    """Downscale, encode, and clean up a capture.

    origin is this image's top-left in desktop coordinates. It is not
    cosmetic: a crop of the right-hand monitor starts at desktop x=2208, and
    a note that omits the offset leaves every coordinate read off the image
    wrong by that much, in a way that looks like a mis-aimed click rather
    than a bad conversion.
    """
    src_w, src_h = screenshot.image_size(path)
    target_dim = max(1, round(max(src_w, src_h) * _fit_scale(src_w, src_h)))
    scaled, factor = screenshot.resize_to_max(path, target_dim)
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
    path, backend = screenshot.capture_full()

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
            screenshot.cleanup(path)
            raise ToolError(f"Unknown monitor {monitor!r}. Available: {names}")
        box = (match.x, match.y, match.width, match.height)

    origin = (0, 0)
    if box:
        try:
            cropped = screenshot.crop(path, box)
        except Exception as exc:  # noqa: BLE001
            screenshot.cleanup(path)
            raise ToolError(str(exc)) from exc
        screenshot.cleanup(path)
        path = cropped
        origin = (box[0], box[1])

    log(f"screenshot via {backend}")
    return _image_content(path, origin)


def _click_context(x: int, y: int) -> str:
    """Describe what a click at (x, y) actually landed on.

    Reporting success unconditionally made a click on empty desktop, or on
    the wrong monitor, read identically to one that worked - the only way to
    tell them apart was another screenshot. Naming the window under the point
    and the window that ended up focused turns that into a text check.

    Diagnostics must never break the click itself, so every failure here is
    swallowed and simply produces no suffix.
    """
    def short(win: dict) -> str:
        #: Browser tab titles run past 100 characters; the point here is to
        #: identify the window, not to reproduce its caption.
        title = str(win.get("title", "?"))
        return title if len(title) <= 48 else title[:47] + "…"

    try:
        wins = windows.list_windows()
    except Exception:  # noqa: BLE001 - see docstring
        return ""

    under = [
        w for w in wins
        if not w.get("minimized")
        and w.get("x", 0) <= x < w.get("x", 0) + w.get("width", 0)
        and w.get("y", 0) <= y < w.get("y", 0) + w.get("height", 0)
    ]
    focused = next((w for w in wins if w.get("focused")), None)

    if not under:
        return " - landed on empty desktop, no window at that point"

    #: Several windows can contain the point. Only stacking order says which
    #: one a click reaches; picking the first match instead reported the
    #: bottom window of a five-deep stack as confidently as a real hit.
    ranked = sorted(under, key=lambda w: w.get("stack", -1), reverse=True)
    hit = ranked[0]
    if len(under) > 1 and hit.get("stack", -1) < 0:
        #: Backends other than KWin do not report stacking order, so say the
        #: point is ambiguous rather than name an arbitrary window.
        names = ", ".join(f'"{short(w)}"' for w in under[:3])
        return f" - {len(under)} windows overlap that point ({names}); cannot tell which is on top"

    desc = f' - on "{short(hit)}" ({hit.get("app", "?")})'
    if focused is not None and focused is not hit:
        desc += f'; keyboard focus is on "{short(focused)}"'
    return desc


@server.tool(
    "click",
    "Move the pointer to a position and click. Coordinates are desktop pixels "
    "with (0,0) at the top-left of the whole desktop.",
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
        },
        "required": ["x", "y"],
    },
    annotations={"title": "Click"},
)
@_needs("input")
def tool_click(x: int, y: int, button: str = "left", count: int = 1):
    _require_input()
    input_backend.click(int(x), int(y), button=button, count=int(count))
    time.sleep(ACTION_PAUSE)
    label = {1: "Clicked", 2: "Double-clicked", 3: "Triple-clicked"}.get(count, "Clicked")
    return f"{label} {button} button at ({x}, {y}){_click_context(int(x), int(y))}"


@server.tool(
    "move_mouse",
    "Move the pointer without clicking. Useful for triggering hover states.",
    {
        "type": "object",
        "properties": {
            "x": {"type": "integer"}, "y": {"type": "integer"},
        },
        "required": ["x", "y"],
    },
    annotations={"title": "Move pointer"},
)
@_needs("input")
def tool_move_mouse(x: int, y: int):
    _require_input()
    input_backend.move(int(x), int(y))
    time.sleep(ACTION_PAUSE)
    return f"Moved pointer to ({x}, {y})"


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
        },
        "required": ["from_x", "from_y", "to_x", "to_y"],
    },
    annotations={"title": "Drag"},
)
@_needs("input")
def tool_drag(from_x: int, from_y: int, to_x: int, to_y: int, button: str = "left"):
    _require_input()
    input_backend.drag(int(from_x), int(from_y), int(to_x), int(to_y), button=button)
    time.sleep(ACTION_PAUSE)
    return f"Dragged from ({from_x}, {from_y}) to ({to_x}, {to_y})"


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
        },
    },
    annotations={"title": "Scroll"},
)
@_needs("input")
def tool_scroll(direction: str = "down", amount: int = 3,
                x: int | None = None, y: int | None = None):
    _require_input()
    input_backend.scroll(
        int(x) if x is not None else None,
        int(y) if y is not None else None,
        direction=direction, amount=int(amount),
    )
    time.sleep(ACTION_PAUSE)
    return f"Scrolled {direction} by {amount}"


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
        },
        "required": ["text"],
    },
    annotations={"title": "Type text"},
)
@_needs("input")
def tool_type_text(text: str, delay_ms: int = 12):
    _require_input()
    note = input_backend.type_text(text, delay=int(delay_ms) / 1000.0)
    time.sleep(ACTION_PAUSE)
    return f"Typed {len(text)} characters ({note})"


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
        },
        "required": ["keys"],
    },
    annotations={"title": "Press keys"},
)
@_needs("input")
def tool_press_keys(keys: str, hold_seconds: float | None = None):
    _require_input()
    try:
        if hold_seconds:
            input_backend.hold_keys(keys, float(hold_seconds))
        else:
            input_backend.press_sequence(keys)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    time.sleep(ACTION_PAUSE)
    return f"Pressed {keys}"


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
        },
    },
    annotations={"readOnlyHint": True, "title": "Desktop info"},
)
def tool_desktop_info(refresh: bool = False):
    if refresh:
        geometry.invalidate()
        session_env.bootstrap(force=True)
        platform_detect.invalidate()
        windows.invalidate()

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
    info["capture_backends"] = [name for name, _ in screenshot.backend_order()]
    info["settings"] = {
        "allow_input": ALLOW_INPUT,
        "allow_window_control": ALLOW_WINDOW_CONTROL,
        "allow_app_launch": ALLOW_APP_LAUNCH,
        "max_image_dimension": MAX_IMAGE_DIM,
    }
    return info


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
    "List open windows with their titles, applications, positions, and sizes. "
    "Pass a query to list only the windows you care about.",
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
        },
    },
    annotations={"readOnlyHint": True, "title": "List windows"},
)
@_needs("window_management")
def tool_list_windows(query: str | None = None, limit: int = 20):
    try:
        found = windows.list_windows()
    except windows.WindowError as exc:
        raise ToolError(str(exc)) from exc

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

    result = {"windows": found, "count": len(found)}
    #: Only mention the wider totals when they differ, so the common case
    #: does not pay for numbers that add nothing.
    if matched != total:
        result["matched"] = matched
        result["total_open"] = total
    elif len(found) != total:
        result["total_open"] = total
    return result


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
            return windows.activate(window)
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


@server.tool(
    "launch_application",
    "Launch a desktop application by name or desktop id, or open a file or URL "
    "with its default handler.",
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
        },
    },
    annotations={"title": "Launch application"},
)
def tool_launch_application(application: str | None = None, uri: str | None = None,
                            args: list[str] | None = None):
    if not ALLOW_APP_LAUNCH:
        raise ToolError("Application launching is disabled in this extension's settings.")
    try:
        if uri:
            return apps.open_uri(uri)
        if application:
            return apps.launch(application, args)
    except apps.AppError as exc:
        raise ToolError(str(exc)) from exc
    raise ToolError("Provide either 'application' or 'uri'.")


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
