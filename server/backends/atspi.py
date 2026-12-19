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


def content_offset(frame, win: dict) -> tuple[int, int, str | None]:
    """Where the application's coordinate origin sits inside the WM frame.

    AT-SPI reports positions relative to the area the application itself
    measures from, and the window manager reports the frame around it. They
    agree for most windows. A Qt application on GNOME draws its own title bar
    above the area it measures from (KolourPaint: frame 1920x1080, content
    1920x1042), so every element came out exactly the title bar's height too
    high; an X11 window's title bar is drawn by the window manager, which
    reports exactly where its content starts. Returns (dx, dy, note): the
    offset to add, and a note when it had to be inferred or could not be
    found.
    """
    box = _extents(frame)
    if box is None:
        return 0, 0, None
    fw, fh = int(win.get("width", 0)), int(win.get("height", 0))
    if abs(box.width - fw) <= 2 and abs(box.height - fh) <= 2:
        return 0, 0, None
    client = win.get("client")
    if client and abs(box.width - client["width"]) <= 2 \
            and abs(box.height - client["height"]) <= 2:
        return (int(client["x"]) - int(win["x"]), int(client["y"]) - int(win["y"]),
                None)
    extra_h = fh - box.height
    if abs(box.width - fw) <= 2 and 10 <= extra_h <= 80:
        return 0, extra_h, (f"positions were moved down {extra_h} px for the title "
                            "bar the application draws above its content")
    return 0, 0, (f"the application reports a {box.width}x{box.height} window but the "
                  f"window manager says {fw}x{fh}; element positions may be off by "
                  "the difference - check against a screenshot before clicking "
                  "small targets by coordinates")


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
                    if not name and role not in (Atspi.Role.TEXT, Atspi.Role.ENTRY):
                        #: GTK4 menu items and some buttons carry no name of
                        #: their own; the label inside them is what is shown.
                        name = _label_text(node, 80)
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
                        item["_action_name"] = dict(actions).get(primary, "")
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


#: How long an action may take to be acknowledged. Qt answers an action only
#: after the slot it triggers returns, and a slot that opens a modal dialog
#: (QDialog::exec) returns when the dialog closes - so a press that opens a
#: dialog gets no reply at all while the dialog is up. Waiting the general 2 s
#: timeout for that is pure loss; the window list says what happened.
ACTION_REPLY_MS = 300

#: Set by run_action: "ok", "refused", or "no_reply" (the application took
#: the action but did not answer - usually because it opened a modal dialog).
last_action: list = ["ok"]


def run_action(node, action: int) -> bool:
    """Run an action on a node. True if it ran or was taken without a reply."""
    _init()
    iface = node.get_action_iface()
    if iface is None:
        last_action[0] = "refused"
        return False
    Atspi.set_timeout(ACTION_REPLY_MS, ACTION_REPLY_MS)
    try:
        ok = bool(iface.do_action(action))
        last_action[0] = "ok" if ok else "refused"
        return ok
    except GLib.Error as exc:
        if "reply" in (exc.message or "").lower():
            last_action[0] = "no_reply"
            return True
        last_action[0] = "refused"
        return False
    finally:
        Atspi.set_timeout(2000, 4000)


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
        return run_action(node, action)
    except GLib.Error:
        return False


# --------------------------------------------------------------------- menus


def _menu_norm(text: str) -> str:
    """A menu label as typed by a person: no mnemonic marks, ellipsis, case,
    or shortcut text."""
    text = (text or "").split("\t")[0]
    text = text.replace("&", "").replace("_", "").replace("…", "").replace("...", "")
    return " ".join(text.lower().split()).rstrip(":").strip()


def app_roots(frame) -> list:
    """Every top-level of the application frame belongs to, frame first.

    Menus and popovers are often top-levels of their own (GTK popovers, Qt
    popups once shown), so a search for a menu item has to look beyond the
    window it was opened from.
    """
    roots = [frame]
    try:
        app = frame.get_parent()
        for i in range(app.get_child_count() if app else 0):
            child = app.get_child_at_index(i)
            if child is not None and child != frame:
                roots.append(child)
    except GLib.Error:
        pass
    return roots


_MENU_ROLE_NAMES = ("MENU", "MENU_ITEM", "CHECK_MENU_ITEM", "RADIO_MENU_ITEM",
                    "MENU_BAR", "POPUP_MENU")
_OPENER_ROLE_NAMES = ("PUSH_BUTTON", "TOGGLE_BUTTON", "MENU_BUTTON")


def find_menu_item(roots: list, label: str, under=None, openers: bool = False,
                   budget: float = 0.8):
    """The menu item called label: below `under` if given, else anywhere.

    Hidden menus are searched too - Qt keeps a closed menu's items in the
    tree and runs them without the menu being open - but a showing match is
    preferred over a hidden one. With openers, buttons count as well (a GTK
    application's "Main Menu" button). Returns the node or None.
    """
    _init()
    want = _menu_norm(label)
    menu_roles = _role_set(*_MENU_ROLE_NAMES)
    roles = menu_roles | (_role_set(*_OPENER_ROLE_NAMES) if openers else frozenset())
    deadline = time.monotonic() + budget
    hidden = None
    inert = None
    stack = list(reversed([under] if under is not None else roots))
    seen = 0
    while stack and time.monotonic() < deadline and seen < 6000:
        node = stack.pop()
        seen += 1
        try:
            role = node.get_role()
            if role in roles and node is not under:
                name = _menu_norm(node.get_name() or _label_text(node, 80))
                if name == want:
                    #: GTK publishes a menu button twice, the outer node
                    #: without an action; the one that can be pressed wins.
                    if not node_actions(node):
                        inert = inert or node
                    elif _showing(node):
                        return node
                    else:
                        hidden = hidden or node
            # Inside a menu the hidden items are what is wanted; elsewhere an
            # invisible subtree is a page or tab that is not shown.
            if node is not under and role not in menu_roles and not _showing(node) \
                    and node not in roots:
                continue
            kids = [node.get_child_at_index(i) for i in range(node.get_child_count())]
            stack.extend(reversed([k for k in kids if k is not None]))
        except GLib.Error:
            continue
    return hidden or inert


def nameless_menu_items(roots: list, budget: float = 0.4) -> list[tuple]:
    """Showing menu items that publish no name: (node, x, y, w, h) in window
    coordinates. GTK 4's popover menus (GNOME 50) publish every item of the
    main menu this way, so the only way to tell them apart is what they show.
    """
    _init()
    roles = _role_set("MENU_ITEM", "CHECK_MENU_ITEM", "RADIO_MENU_ITEM")
    out = []
    deadline = time.monotonic() + budget
    stack = list(roots)
    while stack and time.monotonic() < deadline:
        node = stack.pop()
        try:
            if node not in roots and not _showing(node):
                continue
            if node.get_role() in roles:
                if not (node.get_name() or _label_text(node, 40)):
                    box = _extents(node)
                    if box is not None and box.width > 0 and box.height > 0:
                        out.append((node, box.x, box.y, box.width, box.height))
                continue
            stack.extend(c for c in (node.get_child_at_index(i)
                                     for i in range(node.get_child_count())) if c)
        except GLib.Error:
            continue
    return out


def node_actions(node) -> list[str]:
    try:
        iface = node.get_action_iface()
        return [iface.get_action_name(i) or "" for i in range(iface.get_n_actions())] \
            if iface else []
    except GLib.Error:
        return []


def menu_action(node, final: bool) -> int | None:
    """Index of the action that opens (or, for the last item, runs) a menu node."""
    names = [n.lower() for n in node_actions(node)]
    order = (("press", "click", "activate", "toggle", "trigger", "check", "uncheck",
              "select", "showmenu", "open") if final else
             ("showmenu", "open", "expand", "click", "press", "activate", "toggle"))
    for wanted in order:
        for i, name in enumerate(names):
            if name.startswith(wanted):
                return i
    return 0 if names else None


def describe_node(node) -> str:
    try:
        return f'{node.get_role_name()} "{(node.get_name() or "")[:50]}"'
    except GLib.Error:
        return "element"


def menu_children(node, limit: int = 30) -> list[str]:
    """Names of the items in the menu under node, for an error message."""
    out: list[str] = []
    roles = _role_set("MENU_ITEM", "CHECK_MENU_ITEM", "RADIO_MENU_ITEM", "MENU")
    stack = [node]
    seen = 0
    while stack and len(out) < limit and seen < 400:
        cur = stack.pop(0)
        seen += 1
        try:
            if cur is not node and cur.get_role() in roles:
                name = (cur.get_name() or "").strip()
                if name:
                    out.append(name)
                if cur.get_role() != Atspi.Role.MENU:
                    continue
            stack.extend(c for c in (cur.get_child_at_index(i)
                                     for i in range(cur.get_child_count())) if c)
        except GLib.Error:
            continue
    return out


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


# ------------------------------------------------------------ window report


def _role_set(*names: str) -> frozenset:
    return frozenset(getattr(Atspi.Role, n) for n in names if hasattr(Atspi.Role, n))


def _showing(node) -> bool:
    try:
        return node.get_state_set().contains(Atspi.StateType.SHOWING)
    except GLib.Error:
        return False


def _extents(node):
    try:
        comp = node.get_component_iface()
        return comp.get_extents(Atspi.CoordType.WINDOW) if comp else None
    except GLib.Error:
        return None


def _label_text(node, limit: int = 120) -> str:
    """A node's name, or failing that the text of its first named label."""
    name = (node.get_name() or "").strip()
    if name:
        return name[:limit]
    stack = [node]
    seen = 0
    while stack and seen < 30:
        cur = stack.pop(0)
        seen += 1
        try:
            if cur is not node and cur.get_role() == Atspi.Role.LABEL:
                text = (cur.get_name() or "").strip()
                if text:
                    return text[:limit]
            stack.extend(c for c in (cur.get_child_at_index(i)
                                     for i in range(cur.get_child_count())) if c)
        except GLib.Error:
            continue
    return ""


def _dialog_info(node, deadline: float) -> dict:
    """Title, message and button names of a dialog node."""
    buttons_roles = _role_set("PUSH_BUTTON", "TOGGLE_BUTTON")
    title = (node.get_name() or "").strip()
    labels: list[str] = []
    buttons: list[str] = []
    stack = [node]
    seen = 0
    while stack and seen < 400 and time.monotonic() < deadline:
        cur = stack.pop()
        seen += 1
        try:
            if cur is not node and not _showing(cur):
                continue
            role = cur.get_role()
            if role in buttons_roles:
                text = _label_text(cur, 40)
                if text and text not in buttons:
                    buttons.append(text)
                continue
            if role == Atspi.Role.LABEL:
                text = (cur.get_name() or "").strip()
                if text:
                    labels.append(text)
            kids = [cur.get_child_at_index(i) for i in range(cur.get_child_count())]
            stack.extend(reversed([k for k in kids if k is not None]))
        except GLib.Error:
            continue
    if not title and labels:
        title = labels.pop(0)
    elif labels and labels[0] == title:
        labels.pop(0)
    info = {"role": node.get_role_name(), "title": title[:120], "buttons": buttons[:10]}
    if labels:
        message = labels[0]
        info["message"] = message if len(message) <= 120 else message[:119] + "…"
    return info


def _focus_info(node, role) -> dict:
    """Role, name and (for text) value of the element with keyboard focus."""
    info = {"role": node.get_role_name(), "name": (node.get_name() or "").strip()[:60]}
    if not info["name"] and role not in (Atspi.Role.TEXT, Atspi.Role.ENTRY):
        info["name"] = _label_text(node, 60)
    try:
        if role != Atspi.Role.PASSWORD_TEXT and node.get_text_iface() is not None:
            count = Atspi.Text.get_character_count(node)
            text = Atspi.Text.get_text(node, 0, min(count, 60))
            info["value"] = text + ("…" if count > 60 else "")
    except GLib.Error:
        pass
    return info


def inspect_window(frame, budget: float = 0.2) -> dict:
    """What a window shows that the compositor does not know about.

    One bounded walk of the window's tree, run after actions, finds:

    dialogs       dialogs drawn inside the window. GTK4/libadwaita (AdwDialog,
                  AdwAlertDialog) put "Save Changes?" inside the parent window
                  rather than in a window of its own, so the window list never
                  shows it.
    unsaved       a 'modified' marker in the header (see unsaved_marker).
    focus         role, name and value of the element with keyboard focus.
    header_title  the title shown in the header bar. Applications do not always
                  update their window title: GNOME Text Editor keeps the title
                  of a closed draft after the window has gone back to "Text
                  Editor", and that stale title is all the compositor has.
    complete      False if the budget ran out before the walk finished.
    """
    _init()
    start = time.monotonic()
    deadline = start + budget
    dialogs_roles = _role_set("ALERT", "DIALOG", "FILE_CHOOSER")
    #: A label inside one of these is the control's caption (Calculator's
    #: "Basic" mode switch sits where a title would), not a title.
    controls = _role_set("PUSH_BUTTON", "TOGGLE_BUTTON", "MENU", "MENU_ITEM",
                         "COMBO_BOX", "PAGE_TAB", "LIST_ITEM", "LINK")
    out: dict = {"dialogs": [], "unsaved": False, "header_title": None, "complete": True,
                 "focus": None}
    frame_box = _extents(frame)
    width = frame_box.width if frame_box is not None else 0
    header: list[tuple[int, str]] = []
    seen = [0]

    try:
        if frame.get_role() in dialogs_roles:
            out["dialogs"].append(_dialog_info(frame, deadline))
            out["dialogs"][-1]["whole_window"] = True
    except GLib.Error:
        pass

    def walk(node, depth: int, in_control: bool = False) -> None:
        if not out["complete"]:
            return
        seen[0] += 1
        if seen[0] > 2500 or time.monotonic() > deadline:
            out["complete"] = False
            return
        try:
            states = node.get_state_set()
            if depth > 0 and not states.contains(Atspi.StateType.SHOWING):
                return
            role = node.get_role()
            if depth > 0 and out["focus"] is None and states.contains(Atspi.StateType.FOCUSED):
                out["focus"] = _focus_info(node, role)
            if depth > 0 and role in dialogs_roles:
                out["dialogs"].append(_dialog_info(node, deadline + 0.1))
                return
            in_control = in_control or role in controls
            if role == Atspi.Role.LABEL:
                name = (node.get_name() or "").strip()
                if name:
                    box = _extents(node)
                    if box is not None and 0 <= box.y < 90:
                        if name in _MARKERS:
                            out["unsaved"] = True
                        elif (not in_control and len(name) > 1 and box.y < 60
                              and box.height < 40 and width
                              and abs(box.x + box.width / 2 - width / 2) < width * 0.12):
                            header.append((box.y, name))
            for i in range(node.get_child_count()):
                child = node.get_child_at_index(i)
                if child is not None:
                    walk(child, depth + 1, in_control)
        except GLib.Error:
            return

    walk(frame, 0)
    if header:
        out["header_title"] = min(header)[1]
    return out


# --------------------------------------------------------------- text access


_TEXT_ROLES_NAMES = ("TEXT", "ENTRY", "PASSWORD_TEXT", "PARAGRAPH", "DOCUMENT_TEXT",
                     "TERMINAL", "SPIN_BUTTON", "LABEL", "HEADING", "STATIC",
                     "DOCUMENT_FRAME", "COMBO_BOX", "EDITBAR")


def text_nodes(frame, origin: tuple[int, int], editable_only: bool = False,
               budget: float = 1.5) -> tuple[list[dict], bool]:
    """Visible nodes with text: (items, complete).

    Each item has role, name, bounds, editable, focused, chars and _path.
    """
    _init()
    roles = _role_set(*_TEXT_ROLES_NAMES)
    start = time.monotonic()
    ox, oy = origin
    found: list[dict] = []
    complete = [True]
    seen = [0]

    def walk(node, depth: int, path: tuple) -> None:
        if not complete[0]:
            return
        seen[0] += 1
        if seen[0] > MAX_NODES or time.monotonic() - start > budget:
            complete[0] = False
            return
        try:
            states = node.get_state_set()
            if depth > 0 and not (states.contains(Atspi.StateType.SHOWING)
                                  and states.contains(Atspi.StateType.VISIBLE)):
                return
            role = node.get_role()
            editable = states.contains(Atspi.StateType.EDITABLE)
            if role in roles and (editable or not editable_only) \
                    and node.get_text_iface() is not None:
                box = _extents(node)
                if box is not None and box.width > 0 and box.height > 0:
                    found.append({
                        "role": node.get_role_name(),
                        "name": node.get_name() or "",
                        "x": ox + box.x, "y": oy + box.y,
                        "width": box.width, "height": box.height,
                        "center": [ox + box.x + box.width // 2,
                                   oy + box.y + box.height // 2],
                        "editable": editable,
                        "focused": states.contains(Atspi.StateType.FOCUSED),
                        "chars": Atspi.Text.get_character_count(node),
                        "_editable_iface": node.get_editable_text_iface() is not None,
                        "_path": path,
                    })
            for i in range(node.get_child_count()):
                child = node.get_child_at_index(i)
                if child is not None:
                    walk(child, depth + 1, path + (i,))
        except GLib.Error:
            return

    walk(frame, 0, ())
    return found, complete[0]


def same_node(frame, path: tuple, role: str, name: str) -> bool:
    """Whether the node at path still has this role and name - a cheap check
    that an earlier reading of the tree is still good for it."""
    _init()
    try:
        node = frame
        for index in path:
            node = node.get_child_at_index(index)
            if node is None:
                return False
        return node.get_role_name() == role and (node.get_name() or "") == name \
            or (not node.get_name() and bool(name))  # names read from a label
    except GLib.Error:
        return False


def _resolve(frame, path: tuple):
    node = frame
    for index in path:
        node = node.get_child_at_index(index)
        if node is None:
            raise AtspiError("The element went away before it could be used.")
    return node


def read_text(frame, path: tuple, max_chars: int = 4000) -> tuple[str, int]:
    """(text, total characters) of a node, cut at max_chars."""
    _init()
    try:
        node = _resolve(frame, path)
        count = Atspi.Text.get_character_count(node)
        return Atspi.Text.get_text(node, 0, min(count, max_chars)), count
    except GLib.Error as exc:
        raise AtspiError(f"Reading the text failed: {exc.message}") from exc


def edit_text(frame, path: tuple, text: str, mode: str) -> tuple[int, int]:
    """Put text into an editable node without keyboard focus.

    mode: insert (at the caret), append (at the end) or replace (everything).
    Returns (offset the text went in at, character count afterwards).
    """
    _init()
    try:
        node = _resolve(frame, path)
        if node.get_editable_text_iface() is None:
            raise AtspiError("This element does not accept text through the "
                             "accessibility interface.")
        count = Atspi.Text.get_character_count(node)
        if mode == "replace":
            ok = Atspi.EditableText.set_text_contents(node, text)
            offset = 0
        else:
            offset = count
            if mode == "insert":
                caret = Atspi.Text.get_caret_offset(node)
                if 0 <= caret <= count:
                    offset = caret
            # GTK reads the length in bytes, as gtk_editable_insert_text does.
            ok = Atspi.EditableText.insert_text(node, offset, text, len(text.encode("utf-8")))
        if not ok:
            raise AtspiError("The application refused the edit.")
        return offset, Atspi.Text.get_character_count(node)
    except GLib.Error as exc:
        raise AtspiError(f"Editing the text failed: {exc.message}") from exc
