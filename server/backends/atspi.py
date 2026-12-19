"""Interactive elements of a window, read from the accessibility tree.

A screenshot is shrunk before the model sees it, and every pixel coordinate it
reads off that image is an estimate. Toolkits that implement AT-SPI (GTK, Qt,
and Chromium/Firefox when accessibility is on) publish each button, field and
menu item with its name and exact bounds, so the position to click can be
looked up instead of guessed.

On Wayland an application has no idea where its window sits on the desktop, so
AT-SPI cannot give desktop coordinates. It gives coordinates relative to the
window, and the window manager (see windows.py) knows where the window is; the
two are added here. That is only valid when both measure the same box, so the
frame sizes are compared and a mismatch is reported instead of trusted.

PyGObject and the Atspi typelib are optional. Without them the tools say so and
the caller falls back to coordinates.
"""

from __future__ import annotations

import threading
import time

try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi, Gio, GLib  # type: ignore
    _IMPORT_ERROR = None
except Exception as exc:  # noqa: BLE001 - any failure means "unavailable"
    Atspi = Gio = GLib = None  # type: ignore
    _IMPORT_ERROR = exc


class AtspiError(RuntimeError):
    pass


#: Stop walking after this many nodes or seconds. A browser's tree has tens of
#: thousands of nodes; the visible, interactive ones are what matter.
MAX_NODES = 4000
BUDGET_SECONDS = 2.5

_lock = threading.Lock()
_inited = [False]


def available() -> bool:
    return Atspi is not None


def unavailable_reason() -> str:
    return (
        "Accessibility-tree access needs PyGObject and the AT-SPI typelib "
        "(Debian/Ubuntu: sudo apt install python3-gi gir1.2-atspi-2.0). "
        f"({_IMPORT_ERROR})"
    )


def _init() -> None:
    if not available():
        raise AtspiError(unavailable_reason())
    with _lock:
        if not _inited[0]:
            Atspi.init()
            # Be patient with a busy application, but never hang the server on
            # one that has stopped answering.
            Atspi.set_timeout(2000, 4000)
            _inited[0] = True


def enable_accessibility() -> bool:
    """Ask applications to publish their accessibility trees.

    GTK applications do so regardless. Qt, Chromium and Firefox stay silent
    until the session's accessibility flag is on. Setting org.a11y.Status
    IsEnabled changes nothing on disk - it lasts until the accessibility bus
    restarts - and is the same switch a screen reader flips. Returns whether it
    had to be switched on.
    """
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    args = ("org.a11y.Status", "IsEnabled")
    reply = bus.call_sync("org.a11y.Bus", "/org/a11y/bus",
                          "org.freedesktop.DBus.Properties", "Get",
                          GLib.Variant("(ss)", args), None, Gio.DBusCallFlags.NONE,
                          3000, None)
    if reply.unpack()[0]:
        return False
    bus.call_sync("org.a11y.Bus", "/org/a11y/bus",
                  "org.freedesktop.DBus.Properties", "Set",
                  GLib.Variant("(ssv)", (*args, GLib.Variant("b", True))),
                  None, Gio.DBusCallFlags.NONE, 3000, None)
    return True


# --------------------------------------------------------------------- roles


def _roles() -> frozenset:
    r = Atspi.Role
    names = ("PUSH_BUTTON", "TOGGLE_BUTTON", "CHECK_BOX", "RADIO_BUTTON",
             "MENU_ITEM", "CHECK_MENU_ITEM", "RADIO_MENU_ITEM", "LINK", "ENTRY",
             "PASSWORD_TEXT", "COMBO_BOX", "SPIN_BUTTON", "SLIDER", "PAGE_TAB",
             "LIST_ITEM", "TREE_ITEM", "SWITCH", "MENU", "TEXT", "TABLE_CELL",
             "TREE_TABLE", "ICON", "TOOL_BAR", "DOCUMENT_WEB", "TABLE_ROW")
    return frozenset(getattr(r, n) for n in names if hasattr(r, n))


#: Roles listed only when something else marks them interactive (an action,
#: or being editable): containers and prose that happen to share a role with
#: controls.
_CONDITIONAL = ("TEXT", "TABLE_CELL", "TREE_TABLE", "ICON", "TOOL_BAR",
                "DOCUMENT_WEB", "TABLE_ROW", "MENU", "LIST_ITEM", "TREE_ITEM")


def _conditional_roles() -> frozenset:
    return frozenset(getattr(Atspi.Role, n) for n in _CONDITIONAL
                     if hasattr(Atspi.Role, n))


# ------------------------------------------------------------------- lookup


def _applications():
    desktop = Atspi.get_desktop(0)
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
        except GLib.Error:
            continue
        if app is not None:
            yield app


def find_frame(pid: int | None, title: str):
    """The accessible top-level (frame/dialog) for a window, by pid and title.

    Returns (frame, note). Several windows of one application are told apart
    by title; when titles collide the first is used and the note says so.
    """
    _init()
    frames = []
    for app in _applications():
        try:
            if pid and app.get_process_id() != pid:
                continue
            for i in range(app.get_child_count()):
                child = app.get_child_at_index(i)
                if child is not None:
                    frames.append(child)
        except GLib.Error:
            continue
    if not frames:
        return None, ""
    exact = [f for f in frames if (f.get_name() or "") == title]
    if len(exact) == 1:
        return exact[0], ""
    if len(exact) > 1:
        return exact[0], (f"{len(exact)} windows of this application share the "
                          "title; the first was used.")
    # Titles drift (a document marker, a page loading), so with one frame it
    # can only be the one.
    if len(frames) == 1:
        return frames[0], ""
    loose = [f for f in frames
             if title and (title.lower() in (f.get_name() or "").lower()
                           or (f.get_name() or "").lower() in title.lower())]
    if loose:
        return loose[0], ""
    return None, f"{len(frames)} windows of this application, none titled like this one."


# ------------------------------------------------------------------ walking


def _state_names(states) -> list[str]:
    out = []
    pairs = (("FOCUSED", "focused"), ("CHECKED", "checked"), ("SELECTED", "selected"),
             ("EXPANDED", "expanded"), ("PRESSED", "pressed"), ("EDITABLE", "editable"))
    for attr, label in pairs:
        state = getattr(Atspi.StateType, attr, None)
        if state is not None and states.contains(state):
            out.append(label)
    if not states.contains(Atspi.StateType.SENSITIVE):
        out.append("disabled")
    return out


#: Actions every selectable label or text view carries (copy, select all, the
#: context menu) and the window-level actions GTK hangs on its frame. They say
#: nothing about whether something is a control, so they must not make one.
_NOISE_ACTIONS = ("clipboard.", "selection.", "text.", "menu.", "win.", "window.",
                  "default.", "app.", "link.")


#: Action names that mean "do the thing this control is for", by toolkit:
#: GTK says click, Qt says Press, browsers say click or jump.
_PRIMARY_ACTIONS = ("click", "press", "activate", "jump", "toggle", "check",
                    "uncheck", "select", "open", "invoke")


def _actions(node) -> list[tuple[int, str]]:
    """(index, name) of each action that says something about the control."""
    try:
        iface = node.get_action_iface()
        if iface is None:
            return []
        names = [(i, iface.get_action_name(i) or "") for i in range(iface.get_n_actions())]
    except GLib.Error:
        return []
    return [(i, n) for i, n in names if not n.startswith(_NOISE_ACTIONS)]


def _primary(actions: list[tuple[int, str]]) -> int | None:
    for index, name in actions:
        if name.lower().startswith(_PRIMARY_ACTIONS):
            return index
    return None


def _value(node, role) -> str | None:
    if role not in (Atspi.Role.ENTRY, Atspi.Role.TEXT, Atspi.Role.PASSWORD_TEXT):
        return None
    if role == Atspi.Role.PASSWORD_TEXT:
        return None
    try:
        if node.get_text_iface() is None:
            return None
        count = Atspi.Text.get_character_count(node)
        return Atspi.Text.get_text(node, 0, min(count, 80)) + ("…" if count > 80 else "")
    except GLib.Error:
        return None


def collect(frame, origin: tuple[int, int], frame_size: tuple[int, int] | None = None,
            ) -> tuple[list[dict], dict]:
    """Interactive, visible elements under a frame, in desktop coordinates.

    origin is the window's top-left on the desktop. Returns (elements, info)
    where info reports truncation and whether the frame measured the same size
    the window manager says the window is.
    """
    _init()
    interactive = _roles()
    conditional = _conditional_roles()
    start = time.monotonic()
    ox, oy = origin
    found: list[dict] = []
    visited = [0]
    info: dict = {"truncated": False}

    try:
        comp = frame.get_component_iface()
        ext = comp.get_extents(Atspi.CoordType.WINDOW) if comp else None
    except GLib.Error:
        ext = None
    if ext is not None and frame_size is not None:
        dw, dh = abs(ext.width - frame_size[0]), abs(ext.height - frame_size[1])
        if dw > 2 or dh > 2:
            info["offset_warning"] = (
                f"The application reports a {ext.width}x{ext.height} window but the "
                f"window manager says {frame_size[0]}x{frame_size[1]}; element "
                "positions may be off by the difference (client-side shadows).")

    def walk(node, depth: int, path: tuple = ()) -> None:
        if info["truncated"]:
            return
        visited[0] += 1
        if visited[0] > MAX_NODES or time.monotonic() - start > BUDGET_SECONDS:
            info["truncated"] = True
            return
        try:
            states = node.get_state_set()
            role = node.get_role()
            # An invisible node hides its whole subtree; skipping it is what
            # keeps a tabbed or paged interface from listing every page.
            if not (states.contains(Atspi.StateType.SHOWING)
                    and states.contains(Atspi.StateType.VISIBLE)) and depth > 0:
                return
            name = node.get_name() or ""
            actions = _actions(node)
            wanted = role in interactive
            if role in conditional and not (
                    actions or states.contains(Atspi.StateType.EDITABLE)):
                wanted = False
            if not wanted and actions and name:
                wanted = True
            if wanted:
                comp = node.get_component_iface()
                box = comp.get_extents(Atspi.CoordType.WINDOW) if comp else None
                if box is not None and box.width > 0 and box.height > 0:
                    x, y = ox + box.x, oy + box.y
                    item = {
                        "role": node.get_role_name(),
                        "name": name,
                        "x": x, "y": y, "width": box.width, "height": box.height,
                        "center": [x + box.width // 2, y + box.height // 2],
                        #: Child indexes from the frame, to find the node again
                        #: for do_default_action. Not part of the output.
                        "_path": path,
                    }
                    flags = _state_names(states)
                    if flags:
                        item["states"] = flags
                    value = _value(node, role)
                    if value:
                        item["value"] = value
                    if actions:
                        item["actions"] = [n for _i, n in actions]
                    primary = _primary(actions)
                    if primary is not None:
                        item["_action"] = primary
                    found.append(item)
            for i in range(node.get_child_count()):
                child = node.get_child_at_index(i)
                if child is not None:
                    walk(child, depth + 1, path + (i,))
        except GLib.Error:
            return

    walk(frame, 0)
    info["visited"] = visited[0]
    return found, info


def do_action(frame, path: tuple, action: int) -> bool:
    """Run one of an element's AT-SPI actions instead of clicking it.

    Needs no pointer and no coordinates, so it is immune to where a toolkit
    thinks a widget is, and works on a covered window. Not every widget
    implements one. Returns whether the action was run.
    """
    _init()
    try:
        node = frame
        for index in path:
            node = node.get_child_at_index(index)
            if node is None:
                return False
        iface = node.get_action_iface()
        return bool(iface and iface.do_action(action))
    except GLib.Error:
        return False


#: Labels toolkits use on their own to say "modified": GNOME Text Editor shows
#: a lone bullet in the header bar while a document has unsaved changes.
_MARKERS = ("•", "●", "∙", "*")
#: Only the top of the window is searched. A bullet further down is far more
#: likely the first character of a list item in a document than a status flag.
_HEADER_HEIGHT = 90


def unsaved_marker(frame, budget: float = 0.15) -> bool:
    """True if the window shows a 'modified' marker in its header.

    GNOME Text Editor keeps the marker out of the window title (the title the
    compositor reports reads the same before and after an edit) and out of the
    accessible name of the tab, but publishes it as its own label, visible
    only while there are unsaved changes. The search is bounded because this
    runs alongside actions: a browser's tree is far too large to read here,
    and "not found in time" simply reports nothing.
    """
    _init()
    start = time.monotonic()
    seen = [0]

    def walk(node) -> bool:
        seen[0] += 1
        if seen[0] > 1500 or time.monotonic() - start > budget:
            return False
        try:
            if node.get_role() == Atspi.Role.LABEL and (
                    (node.get_name() or "").strip() in _MARKERS):
                states = node.get_state_set()
                if states.contains(Atspi.StateType.SHOWING):
                    comp = node.get_component_iface()
                    box = comp.get_extents(Atspi.CoordType.WINDOW) if comp else None
                    if box is not None and 0 <= box.y < _HEADER_HEIGHT:
                        return True
            for i in range(node.get_child_count()):
                child = node.get_child_at_index(i)
                if child is not None and walk(child):
                    return True
        except GLib.Error:
            return False
        return False

    return walk(frame)
