"""What is on screen, what is on top, and what changed.

Pure functions over the window dicts that backends/windows.py returns, so the
rules for "which window does a click at (x, y) reach" and "did that action
open a dialog" can be tested without a desktop.

Window dicts carry (at least) id, title, app, x, y, width, height, focused.
Where the backend can say, they also carry minimized, stack_index (higher is
nearer the top), transient_for, window_type, and on_active_workspace.
"""

from __future__ import annotations

import re
import time

#: GNOME/Mutter window types for dialogs (Meta.WindowType.DIALOG, MODAL_DIALOG).
_DIALOG_TYPES = (3, 4)
_MODAL_TYPE = 4


class GuardError(Exception):
    """A window precondition was not met; nothing was clicked or typed."""


# ----------------------------------------------------------------- describing


def short(win: dict, limit: int = 48) -> str:
    #: Browser tab titles run past 100 characters; the point here is to
    #: identify the window, not to reproduce its caption.
    title = str(win.get("title", "?"))
    return title if len(title) <= limit else title[:limit - 1] + "…"


def label(win: dict) -> str:
    """'"Title" (app, id N)' - enough to identify and to address a window."""
    parts = [str(win.get("app") or "?")]
    if win.get("id") is not None:
        parts.append(f"id {win['id']}")
    return f'"{short(win)}" ({", ".join(parts)})'


def is_dialog(win: dict) -> bool:
    return win.get("window_type") in _DIALOG_TYPES


def is_modal(win: dict) -> bool:
    return win.get("window_type") == _MODAL_TYPE


def unsaved_hint(title: str) -> bool:
    """True when a title carries the 'modified document' marker editors use.

    GNOME Text Editor puts a bullet in front of the name of a document with
    unsaved changes; gedit and many others use a leading or trailing asterisk.
    Only the ends of the title are inspected: a bullet in the middle is far
    more likely a separator in a web page's caption than a modified flag.
    """
    t = title.strip()
    return bool(t) and (t[0] in "•●*" or t[-1] in "•●*")


def stale_title(title: str, shown: str) -> bool:
    """Whether a header showing `shown` means the window title is out of date.

    Editors title a window "<document> - <App>" and show the document name in
    the header. A header showing only the application's name while the title
    still names a document means the document is gone and the application
    did not update its title (GNOME Text Editor does this after a draft is
    discarded). Any other difference - a settings page, a folder name - is
    just a header that shows something else.
    """
    parts = re.split(r"\s+[-\u2013\u2014]\s+", title.strip())
    def norm(text: str) -> str:
        return "".join(ch for ch in text.lower() if ch.isalnum())
    return len(parts) >= 2 and bool(norm(shown)) and norm(shown) == norm(parts[-1])


def annotate(win: dict) -> dict:
    """Add derived fields every backend can share."""
    if "stack" in win and "stack_index" not in win:
        win["stack_index"] = win.pop("stack")
    win.setdefault("stack_index", -1)
    if unsaved_hint(str(win.get("title", ""))):
        win["unsaved"] = True
    return win


# ------------------------------------------------------------------ matching


def matches(win: dict, query: str) -> bool:
    needle = query.lower()
    return (str(win.get("id", "")).lower() == needle
            or needle in str(win.get("title", "")).lower()
            or needle in str(win.get("shown_title", "")).lower()
            or needle in str(win.get("app", "")).lower())


def resolve(wins: list[dict], query: str) -> dict:
    """Pick one window by id, exact title, or unique substring."""
    lowered = query.lower()
    for win in wins:
        if str(win.get("id", "")).lower() == lowered:
            return win
    for win in wins:
        if str(win.get("title", "")).lower() == lowered:
            return win
    found = [w for w in wins if matches(w, query)]
    if len(found) == 1:
        return found[0]
    if not found:
        raise GuardError(f"No window matching {query!r}. Use list_windows to see "
                         "what is open.")
    #: When several windows match, the topmost is nearly always what was meant
    #: (a second Text Editor window, a dialog of the same app). Refusing here
    #: would make every multi-window app unaddressable by name.
    ranked = sorted(found, key=lambda w: w.get("stack_index", -1), reverse=True)
    if ranked[0].get("stack_index", -1) >= 0 and (
            len(ranked) < 2 or ranked[0]["stack_index"] != ranked[1]["stack_index"]):
        return ranked[0]
    names = ", ".join(f"{label(w)}" for w in found[:6])
    raise GuardError(f"{query!r} matches several windows: {names}. Use an id.")


# --------------------------------------------------------------------- stacking


def contains(win: dict, x: int, y: int) -> bool:
    return (win.get("x", 0) <= x < win.get("x", 0) + win.get("width", 0)
            and win.get("y", 0) <= y < win.get("y", 0) + win.get("height", 0))


def visible(win: dict) -> bool:
    return not win.get("minimized") and win.get("on_active_workspace", True) is not False


def under_point(wins: list[dict], x: int, y: int) -> list[dict]:
    return [w for w in wins if visible(w) and contains(w, x, y)]


def topmost_at(wins: list[dict], x: int, y: int) -> tuple[dict | None, list[dict]]:
    """The window a click at (x, y) reaches.

    Returns (window, candidates). window is None when nothing is there, or
    when several windows overlap and the backend cannot say which is on top -
    naming one arbitrarily would report a guess as a fact.
    """
    under = under_point(wins, x, y)
    if not under:
        return None, []
    if len(under) == 1:
        return under[0], under
    if all(w.get("stack_index", -1) >= 0 for w in under):
        return max(under, key=lambda w: w["stack_index"]), under
    return None, under


def modal_child(wins: list[dict], win: dict) -> dict | None:
    """A modal dialog that blocks input to win, if one is open."""
    for other in wins:
        if (is_modal(other) and other.get("transient_for") == win.get("id")
                and visible(other)):
            return other
    return None


def click_context(wins: list[dict], x: int, y: int, hit: dict | None = None) -> str:
    """Describe what a click at (x, y) lands on, from the state BEFORE it.

    Clicking a background window raises it, so asking afterwards names the
    window that came to the front, not the one that was hit.

    hit is what the compositor picked at the point, when it can be asked: a
    window dict, {"shell": name} for Shell chrome, or {} for nothing. Without
    it the stacking order in wins decides.
    """
    focused = next((w for w in wins if w.get("focused")), None)
    if hit is None:
        hit, under = topmost_at(wins, x, y)
        if not under:
            return " - landed on empty desktop, no window at that point"
        if hit is None:
            names = ", ".join(f'"{short(w)}"' for w in under[:3])
            return (f" - {len(under)} windows overlap that point ({names}); this "
                    "backend does not report stacking order, so which got the click is unknown")
    else:
        if not hit:
            return " - landed on empty desktop, no window at that point"
        if hit.get("shell"):
            return f" - landed on GNOME Shell ({hit['shell']}), not on a window"
        listed = next((w for w in wins if str(w.get("id")) == str(hit.get("id"))), None)
        if listed is None and hit.get("window_type") in _POPUP_TYPES:
            parent = next((w for w in wins
                           if str(w.get("id")) == str(hit.get("transient_for"))
                           or (hit.get("pid") and w.get("pid") == hit.get("pid"))), None)
            owner = f'"{short(parent)}" ' if parent else ""
            return f' - on a menu/popup of {owner}({hit.get("app", "?")})'
        hit = listed or hit
        under = under_point(wins, x, y)
    desc = f' - on "{short(hit)}" ({hit.get("app", "?")})'
    others = [w for w in under if str(w.get("id")) != str(hit.get("id"))]
    if others:
        covered = ", ".join(f'"{short(w)}"' for w in others)[:120]
        desc += f" (above {covered})"
    blocker = modal_child(wins, hit)
    if blocker is not None:
        desc += f'; BLOCKED by modal dialog "{short(blocker)}" - answer that first'
    if focused is not None and str(focused.get("id")) != str(hit.get("id")):
        desc += f'; keyboard focus is on "{short(focused)}"'
    return desc


#: Mutter window types for menus, popovers, tooltips and combo lists: surfaces
#: an application opens over its own window, that are not listed as windows.
_POPUP_TYPES = (6, 9, 10, 11, 13, 15)


def part_of(hit, target: dict) -> bool:
    """Whether a picked surface is a popup (menu, popover) of target's app.

    A click on an open menu of the target application is a click on that
    application, not on something covering it. A dialog is not a popup: it
    takes the click instead of the window under it.
    """
    if not isinstance(hit, dict) or not hit.get("id"):
        return False
    same_app = (hit.get("pid") and hit.get("pid") == target.get("pid")) or (
        str(hit.get("transient_for")) == str(target.get("id")))
    return bool(same_app) and hit.get("window_type") in _POPUP_TYPES


def covered_text(target: dict | None, hit, wins: list[dict] | None,
                 x: int, y: int) -> str:
    """Why a click at (x, y) would not reach target, given what was picked."""
    where = f"({x}, {y})"
    name = label(target) if target else "the window"
    if not hit:
        return f"nothing is at {where}; {name} is not there"
    if hit.get("shell"):
        return (f"{name} is covered at {where} by GNOME Shell ({hit['shell']}) - "
                "the overview, a panel menu or a notification")
    full = next((w for w in wins or [] if str(w.get("id")) == str(hit.get("id"))), hit)
    if target is not None and str(full.get("transient_for")) == str(target.get("id")):
        return (f"{name} is covered at {where} by its own dialog {label(full)}; "
                "answer that first")
    return f"{name} is covered at {where} by {label(full)}"


# ---------------------------------------------------------------------- guards


def _wrong_top(target: dict, hit: dict | None, under: list[dict],
               x: int, y: int) -> str:
    where = f"({x}, {y})"
    if not contains(target, x, y):
        return (f"{where} is outside {label(target)}, which spans "
                f"x {target['x']}..{target['x'] + target['width']}, "
                f"y {target['y']}..{target['y'] + target['height']}")
    if hit is None and under:
        return (f"cannot tell whether {label(target)} is on top at {where}: "
                f"{len(under)} windows overlap there and this backend does not "
                "report stacking order")
    if hit is None:
        return f"nothing is at {where}"
    return f"at {where} the topmost window is {label(hit)}, not {label(target)}"


def check_pointer(wins: list[dict], target: dict, x: int, y: int) -> None:
    """Raise unless target is the window a click at (x, y) would reach."""
    hit, under = topmost_at(wins, x, y)
    if hit is not None and hit.get("id") == target.get("id"):
        blocker = modal_child(wins, target)
        if blocker is not None:
            raise GuardError(
                f"{label(target)} is blocked by modal dialog {label(blocker)}; "
                "clicks on it are ignored until that is answered.")
        return
    #: A backend that reports no stacking cannot confirm anything, but when the
    #: target is the only window there, or has just been raised and focused,
    #: refusing would make the guard unusable on those backends.
    if hit is None and under and target in under and target.get("focused") \
            and all(w.get("stack_index", -1) < 0 for w in under):
        return
    raise GuardError(_wrong_top(target, hit, under, x, y))


def check_focus(wins: list[dict], target: dict) -> None:
    """Raise unless target is where typed keys would go."""
    focused = next((w for w in wins if w.get("focused")), None)
    if focused is not None and focused.get("id") == target.get("id"):
        blocker = modal_child(wins, target)
        if blocker is not None:
            raise GuardError(
                f"{label(target)} has focus but is blocked by modal dialog "
                f"{label(blocker)}.")
        return
    if focused is None:
        raise GuardError(f"No window has keyboard focus; expected {label(target)}.")
    raise GuardError(f"Keyboard focus is on {label(focused)}, not {label(target)}.")


# ---------------------------------------------------------------- state report


def focused_of(wins: list[dict] | None) -> dict | None:
    return next((w for w in wins or [] if w.get("focused")), None)


def diff(before: list[dict] | None, after: list[dict] | None) -> dict:
    """What changed between two snapshots of the window list."""
    if before is None or after is None:
        return {}
    b_ids = {w["id"] for w in before}
    a_ids = {w["id"] for w in after}
    f_before, f_after = focused_of(before), focused_of(after)
    titles = {w["id"]: w.get("title") for w in before}
    return {
        "focused": f_after,
        "focus_changed": (f_before or {}).get("id") != (f_after or {}).get("id"),
        "previous_focus": f_before,
        "opened": [w for w in after if w["id"] not in b_ids],
        "closed": [w for w in before if w["id"] not in a_ids],
        "retitled": [w for w in after
                     if w["id"] in b_ids and titles.get(w["id"]) != w.get("title")
                     and f_after is not None and w["id"] == f_after["id"]],
    }


def _kind(win: dict) -> str:
    if is_modal(win):
        return "modal dialog"
    if is_dialog(win):
        return "dialog"
    return "window"


def state_text(before: list[dict] | None, after: list[dict] | None) -> str:
    """A few lines that let the caller confirm an action from text alone."""
    if after is None:
        return ""
    d = diff(before, after) if before is not None else {}
    focused = d.get("focused") if d else focused_of(after)
    lines = []
    if focused is None:
        lines.append("Focus: no window has keyboard focus")
    else:
        line = f"Focus: {label(focused)}"
        if focused.get("title_stale"):
            line += (f' [its header now reads "{focused["shown_title"][:80]}"'
                     " - the window title above is stale]")
        if focused.get("unsaved"):
            line += " [unsaved changes]"
        if d.get("focus_changed"):
            prev = d.get("previous_focus")
            line += (f" - CHANGED from {label(prev)}" if prev
                     else " - CHANGED (nothing was focused before)")
        elif d:
            line += " - unchanged"
        lines.append(line)
    for win in d.get("opened", []):
        parent = next((w for w in after if w["id"] == win.get("transient_for")), None)
        extra = f" over {label(parent)}" if parent else ""
        lines.append(f"New {_kind(win)}: {label(win)}{extra}")
    for win in d.get("closed", []):
        lines.append(f"Closed: {label(win)}")
    for win in d.get("retitled", []):
        lines.append(f'Title is now "{short(win, 80)}"')
    return "\n".join(lines)


# ------------------------------------------------------------------- stability


def wait_until(predicate, timeout: float, interval: float = 0.05) -> bool:
    """Poll predicate until it is truthy or the timeout passes."""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)
