"""Deciding when the screen has stopped changing.

Two ways to know, fastest first:

* Repaint tracking. The GNOME helper extension can report when the compositor
  has drawn nothing for an application for N ms. No pixels are read, so it
  costs nothing per poll, and a program elsewhere on screen - a ticking
  timer, the panel clock - cannot keep resetting it.

* Pixel comparison. Grab the area, shrink it to about 1/8 in grayscale, and
  count how many pixels moved. Shrinking is what makes it both cheap and
  tolerant: a blinking caret or a one-pixel shimmer averages away, a loading
  page or a dialog opening does not.

Pixel comparison is also what serves an explicit region, and every desktop
without the helper.
"""

from __future__ import annotations

import hashlib
import time

import geometry
import windowstate
from backends import gnome_helper, screenshot

try:
    from PIL import Image, ImageChops  # type: ignore
    HAVE_PIL = True
except ImportError:  # pragma: no cover
    HAVE_PIL = False

#: Shrink factor for comparison frames.
REDUCE = 8
#: A pixel counts as different when its gray level moved by more than this.
PIXEL_DELTA = 24
#: Fraction of pixels that must differ for the screen to count as "still
#: changing" (settling) and as "changed" (detecting a reaction), respectively.
#: Settling is the looser of the two: it must ignore the shimmer that detecting
#: a reaction should still notice.
SETTLE_FRACTION = 0.002
CHANGE_FRACTION = 0.0002

MIN_QUIET_MS, MAX_QUIET_MS = 150, 2000
POLL = 0.04


def clamp_quiet(quiet_ms) -> int:
    return max(MIN_QUIET_MS, min(MAX_QUIET_MS, int(quiet_ms)))


# ------------------------------------------------------------------- area


def clip(box: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """Intersect a box with the desktop; None when nothing is left."""
    try:
        desk = geometry.get_desktop()
        right, bottom = desk.width, desk.height
    except Exception:  # noqa: BLE001 - an unclipped box is still usable
        right = bottom = 1 << 30
    x, y, w, h = box
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(right, x + w), min(bottom, y + h)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return None
    return (x0, y0, x1 - x0, y1 - y0)


def app_box(wins: list[dict], win: dict) -> tuple[int, int, int, int] | None:
    """The union of a window and any other windows of its application."""
    pid = win.get("pid")
    group = [w for w in wins if windowstate.visible(w)
             and (w.get("id") == win.get("id") or (pid and w.get("pid") == pid))]
    x0 = min(w["x"] for w in group)
    y0 = min(w["y"] for w in group)
    x1 = max(w["x"] + w["width"] for w in group)
    y1 = max(w["y"] + w["height"] for w in group)
    return clip((x0, y0, x1 - x0, y1 - y0))


# ----------------------------------------------------------------- frames


def frame(box: tuple[int, int, int, int] | None):
    """A comparison frame of box (the whole desktop when None).

    Where the compositor can shrink before reading back, a quarter-size capture
    costs a few milliseconds whatever the screen holds, and is shrunk the rest
    of the way here; otherwise the full capture is shrunk eighth-size.
    """
    desk = geometry.get_desktop()
    width = box[2] if box else desk.width
    quarter = screenshot.capture_scaled(box, max(16, width // 4),
                                        (desk.width, desk.height))
    if quarter is not None:
        path, _w, _h = quarter
        factor, cropped = REDUCE // 4, True
    else:
        path, _backend, cropped = screenshot.capture(box)
        factor = REDUCE
    try:
        if HAVE_PIL:
            with Image.open(path) as img:
                if box and not cropped:
                    x, y, w, h = box
                    img = img.crop((x, y, x + w, y + h))
                return img.reduce(factor).convert("L")
        with open(path, "rb") as fh:
            return hashlib.sha1(fh.read()).hexdigest()
    finally:
        screenshot.cleanup(path)


def differs(a, b, fraction: float) -> bool:
    """True when more than `fraction` of the pixels of two frames moved."""
    if isinstance(a, str) or isinstance(b, str):
        return a != b
    if a.size != b.size:
        return True
    hist = ImageChops.difference(a, b).histogram()
    moved = sum(hist[PIXEL_DELTA + 1:])
    return moved > fraction * a.size[0] * a.size[1]


# ----------------------------------------------------------------- waiting


def _damage_wait(window_id: str, quiet_ms: int, budget: float) -> bool | None:
    """Ask the compositor. True/False = stable/not within budget, None = cannot."""
    if not (gnome_helper.have_gi() and gnome_helper.supports("WaitStable")):
        return None
    try:
        stable, _ms = gnome_helper.call(
            "WaitStable", "(sii)", (window_id, quiet_ms, int(budget * 1000)),
            "(bi)", timeout=budget + 5)
    except gnome_helper.HelperError:
        return None
    return bool(stable)


def wait_stable(quiet_ms: int, timeout: float, box=None,
                window: dict | None = None, wins: list[dict] | None = None,
                screen: bool = False) -> tuple[bool, float, str]:
    """Wait until the target has not visibly changed for quiet_ms.

    The target is, in order: an explicit pixel box; the given window's
    application; the focused application; or the whole screen (when screen is
    true or nothing has focus). Returns (stable, seconds_waited, method).
    """
    quiet_ms = clamp_quiet(quiet_ms)
    start = time.monotonic()
    deadline = start + timeout

    if box is None and not screen:
        window = window or windowstate.focused_of(wins)
    else:
        window = window if box is None else None

    # A region can only be judged by pixels. A window or the screen can also be
    # judged by the compositor's repaint signals, which cost nothing to listen
    # to - but they cannot tell a page that is still loading from a spinner or
    # clock that repaints a few pixels forever (the terminal this runs in does
    # exactly that), and then the whole budget is spent before the pixel check
    # even starts. Where a capture costs about as little as listening does
    # (the compositor shrinks it before reading it back) the pixel check goes
    # first; the repaint signal is for desktops where each capture is slow, and
    # gets only a short budget there for the same reason.
    if box is None:
        desk = geometry.get_desktop()
        if not screenshot.scaled_available((desk.width, desk.height)):
            budget = min(timeout, max(quiet_ms * 2 / 1000.0, 0.8))
            if _damage_wait("" if window is None else str(window["id"]),
                            quiet_ms, budget):
                return True, time.monotonic() - start, "repaint"
        if window is not None and wins is not None:
            box = app_box(wins, window)

    return _pixel_wait(quiet_ms, deadline, box, start)


def _pixel_wait(quiet_ms: int, deadline: float, box, start: float):
    prev = frame(box)
    stable_since = time.monotonic()
    while True:
        now = time.monotonic()
        if (now - stable_since) * 1000 >= quiet_ms:
            return True, now - start, "pixels"
        if now >= deadline:
            return False, now - start, "pixels"
        time.sleep(POLL)
        cur = frame(box)
        if differs(prev, cur, SETTLE_FRACTION):
            stable_since = time.monotonic()
            prev = cur
