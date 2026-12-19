#!/usr/bin/env python3
"""Time the server on the live desktop.

    python3 scripts/benchmark.py                 # captures only (read-only)
    python3 scripts/benchmark.py --input         # also batch timings (moves the mouse!)
    python3 scripts/benchmark.py --tasks all     # the task suite (opens apps, uses the mouse)
    python3 scripts/benchmark.py --tasks calc,menu

The task suite is the scripted half of the benchmark plan: each task calls
the tools the way an agent would, with the calls an agent would make, and
reports per task the tool time, the number of calls (= model round trips),
and the approximate tokens of the results (text at ~3.5 characters a token,
images at width x height / 750). Model time is not included.

Tasks open their own windows (a new Calculator, a new Text Editor draft, a
new KolourPaint) and discard what they made; they never type into an
existing document. They drive the real pointer for the steps that need it.

  calc          98 / 7 and 12 x 34 by button name, in the background
  editor        insert 3 lines, replace one, read back, close and discard
  menu          KolourPaint Image > Resize / Scale, set 600x400, OK
  draw          the KolourPaint cat in one batch of paths
  covered       real click on a Calculator covered by another window
  interference  a "user" moves the mouse mid-batch; the batch must stop
"""
import argparse
import base64
import math
import os
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

import main  # noqa: E402
from backends import input as input_backend, screenshot, windows  # noqa: E402


def bench(label, fn, n=7):
    times = []
    for _ in range(n):
        t = time.monotonic()
        fn()
        times.append(time.monotonic() - t)
    times.sort()
    print(f"{label:48s} median {times[n // 2] * 1000:6.0f} ms  "
          f"(min {times[0] * 1000:.0f}, max {times[-1] * 1000:.0f})")


# ------------------------------------------------------------------- tasks


class Task:
    """Counts the calls, time and result size of one task."""

    def __init__(self, name):
        self.name, self.calls, self.seconds, self.tokens = name, 0, 0.0, 0.0
        self.notes = []

    def call(self, fn, *args, **kwargs):
        started = time.monotonic()
        try:
            result = fn(*args, **kwargs)
        except main.ToolError as exc:
            result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        self.seconds += time.monotonic() - started
        self.calls += 1
        content = result.get("content") if isinstance(result, dict) else result
        if isinstance(content, str) or content is None:
            content = [{"type": "text", "text": str(content)}]
        if not isinstance(content, list):
            content = [{"type": "text", "text": str(content)}]
        text = []
        for item in content:
            if item.get("type") == "image":
                head = base64.b64decode(item["data"][:44])
                w, h = struct.unpack(">II", head[16:24])
                self.tokens += w * h / 750
            else:
                text.append(item.get("text", ""))
                self.tokens += len(item.get("text", "")) / 3.5
        return "\n".join(text)

    def check(self, ok, what):
        self.notes.append(("PASS " if ok else "FAIL ") + what)

    def report(self):
        print(f"{self.name:13s} {self.calls:2d} calls  {self.seconds:5.2f} s tool  "
              f"~{self.tokens:5.0f} tokens")
        for note in self.notes:
            print(f"    {note}")


def _new_window(app_match, launch, wait=6.0):
    """Start a program and return its new window."""
    before = {w["id"] for w in windows.list_windows()}
    subprocess.Popen(["setsid", *launch], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        for w in windows.list_windows():
            if w["id"] not in before and app_match in (w["app"] + w["title"]).lower():
                time.sleep(0.8)
                return next(x for x in windows.list_windows() if x["id"] == w["id"])
        time.sleep(0.1)
    raise SystemExit(f"{launch[0]} did not open a window")


def task_calc():
    t = Task("calc")
    win = _new_window("calculator", ["gnome-calculator"])
    c = win["id"]

    def press(keys):
        return [{"action": "click_element", "window": c, "name": "C"}] + [
            {"action": "click_element", "window": c, "name": k} for k in keys]
    out = t.call(main.tool_batch, press(["9", "8", "÷", "7", "="]),
                 watch={"role": "text"}, screenshot_after="none")
    t.check('-> "14"' in out, "98 / 7 read back as 14")
    out = t.call(main.tool_batch, press(["1", "2", "×", "3", "4", "="]),
                 watch={"role": "text"}, screenshot_after="none")
    t.check('-> "408"' in out, "12 x 34 read back as 408")
    windows.close(c)
    return t


def task_editor():
    t = Task("editor")
    win = _new_window("text editor", ["gnome-text-editor", "--new-window"])
    e = win["id"]
    out = t.call(main.tool_batch, [
        {"action": "read_element_text", "window": e},
        {"action": "type_element", "window": e, "mode": "append",
         "text": "first line\nsecond line\nthird line\n"},
        {"action": "type_element", "window": e, "mode": "replace",
         "text": "first line\nSECOND LINE\nthird line\n"},
        {"action": "read_element_text", "window": e},
    ])
    t.check("0 characters" in out.split("\n")[0], "started from an empty draft")
    t.check("SECOND LINE" in out, "replaced line read back")
    out = t.call(main.tool_batch, [
        {"action": "click_element", "window": e, "name": "Close"},
        {"action": "wait_for", "condition": "dialog", "value": "Save", "window": e,
         "timeout_seconds": 3},
        {"action": "click_element", "window": e, "name": "Discard"},
        {"action": "wait_for", "condition": "window_gone", "value": e,
         "timeout_seconds": 3},
    ], screenshot_after="none")
    t.check("STOPPED" not in out, "closed and discarded through the dialog")
    return t


def _kolourpaint():
    win = _new_window("kolourpaint", ["kolourpaint"])
    windows.set_state(win["id"], "maximize")
    time.sleep(0.8)
    windows.activate_window(win)
    time.sleep(0.4)
    return next(w for w in windows.list_windows() if w["id"] == win["id"])


def _discard_kolourpaint(t, k):
    t.call(main.tool_batch, [
        {"action": "menu_select", "window": k, "path": "File > Quit"},
        {"action": "wait_for", "condition": "dialog", "window": k, "timeout_seconds": 3},
        {"action": "click_element", "window": "KolourPaint", "name": "Discard"},
        {"action": "wait_for", "condition": "window_gone", "value": k,
         "timeout_seconds": 3},
    ], screenshot_after="none")


def task_menu(k=None, keep=False):
    t = Task("menu")
    k = k or _kolourpaint()["id"]
    out = t.call(main.tool_menu_select, k, "Image > Resize / Scale",
                 screenshot_after="none")
    t.check("Resize / Scale" in out and "New modal dialog" in out,
            "the dialog opened and was reported")
    d = "Resize / Scale"
    out = t.call(main.tool_batch, [
        {"action": "click_element", "window": d, "name": "Keep aspect ratio"},
        {"action": "type_element", "window": d, "name": "New:", "text": "600",
         "mode": "replace"},
        {"action": "type_element", "window": d, "name": "Dimensions", "index": 1,
         "text": "400", "mode": "replace"},
        {"action": "click_element", "window": d, "name": "OK"},
        {"action": "wait_for", "condition": "window_gone", "value": d},
    ], screenshot_after="none")
    t.check("STOPPED" not in out, "size set and confirmed")
    if not keep:
        _discard_kolourpaint(t, k)
    return t


def _canvas(k):
    """Top-left of the white canvas in a KolourPaint window."""
    from PIL import Image
    win = next(w for w in windows.list_windows() if w["id"] == k)
    box = (win["x"], win["y"], win["width"], win["height"])
    path, _b, cropped = screenshot.capture(box)
    with Image.open(path) as img:
        img = img.convert("L")
        if not cropped:
            img = img.crop((box[0], box[1], box[0] + box[2], box[1] + box[3]))
        white = img.point(lambda v: 255 if v >= 250 else 0)
    screenshot.cleanup(path)
    x0, y0, _x1, _y1 = white.getbbox()
    return win["x"] + x0, win["y"] + y0


def _ellipse(cx, cy, rx, ry, n=20):
    return [[round(cx + rx * math.cos(2 * math.pi * i / n)),
             round(cy + ry * math.sin(2 * math.pi * i / n))] for i in range(n + 1)]


def _heart(cx, cy, s):
    pts = []
    for i in range(25):
        a = 2 * math.pi * i / 24
        x = 16 * math.sin(a) ** 3
        y = 13 * math.cos(a) - 5 * math.cos(2 * a) - 2 * math.cos(3 * a) - math.cos(4 * a)
        pts.append([round(cx + x * s), round(cy - y * s)])
    return pts


def task_draw():
    k = _kolourpaint()["id"]
    setup = task_menu(k, keep=True)
    t = Task("draw")
    t.calls, t.seconds, t.tokens = setup.calls, setup.seconds, setup.tokens

    def path(pts, **kw):
        return {"action": "path", "points": pts, **kw}

    def color(i):
        return {"action": "click_element", "window": k, "role": "table cell", "index": i}
    steps = [
        {"action": "click_element", "window": k, "name": "Brush"}, color(0),
        path(_ellipse(300, 225, 130, 110, 24)),
        path([[185, 165], [195, 55], [262, 128]]), path([[338, 128], [405, 55], [415, 165]]),
        path([[205, 145], [205, 85], [245, 125]]), path([[355, 125], [395, 85], [395, 145]]),
        path(_ellipse(250, 205, 16, 18, 12)), path(_ellipse(350, 205, 16, 18, 12)),
        path([[290, 248], [310, 248], [300, 260], [290, 248]]),
        path([[300, 260], [296, 272], [284, 276], [272, 270]], smooth=True),
        path([[300, 260], [304, 272], [316, 276], [328, 270]], smooth=True),
        path([[235, 250], [140, 232]]), path([[235, 258], [138, 262]]),
        path([[237, 266], [145, 292]]), path([[365, 250], [460, 232]]),
        path([[365, 258], [462, 262]]), path([[363, 266], [455, 292]]),
        color(2), path(_heart(520, 80, 2.2), smooth=True),
        color(9), path(_ellipse(225, 245, 12, 7, 10)), path(_ellipse(375, 245, 12, 7, 10)),
    ]
    windows.activate(k)
    time.sleep(0.4)
    ox, oy = _canvas(k)
    out = t.call(main.tool_batch, steps, origin={"x": ox, "y": oy})
    t.check("STOPPED" not in out, "every stroke drawn")
    t.check("Changed area" in out, "result image is the changed area, not the window")
    _discard_kolourpaint(t, k)
    return t


def task_covered():
    t = Task("covered")
    calc = _new_window("calculator", ["gnome-calculator"])
    cover = _kolourpaint()
    windows.move_resize(cover["id"], calc["x"] - 50, calc["y"] - 50,
                        calc["width"] + 100, calc["height"] + 100)
    windows.activate_window(cover)
    time.sleep(0.6)
    _win, _frame, elements, _info, _notes = main._window_elements(calc["id"])
    five = next(e for e in elements if e["name"] == "5")
    out = t.call(main.tool_click, five["center"][0], five["center"][1],
                 window=calc["id"], screenshot_after="none",
                 watch={"window": calc["id"], "role": "text"})
    t.check('"5"' in out.split("Watched", 1)[-1], "the click reached the covered calculator")
    windows.close(calc["id"])
    _discard_kolourpaint(t, cover["id"])
    return t


def task_interference():
    t = Task("interference")
    calc = _new_window("calculator", ["gnome-calculator"])

    def user():
        time.sleep(0.3)
        input_backend.get_backend().move(5, 5)
    threading.Thread(target=user, daemon=True).start()
    out = t.call(main.tool_batch, [
        {"action": "click_element", "window": calc["id"], "name": k, "method": "mouse"}
        for k in ["C", "1", "2", "3", "4", "5", "6", "7", "8", "9"]
    ], screenshot_after="none")
    t.check("the user moved the pointer" in out, "the batch stopped when the mouse moved")
    windows.close(calc["id"])
    return t


TASKS = {"calc": task_calc, "editor": task_editor, "menu": task_menu,
         "draw": task_draw, "covered": task_covered, "interference": task_interference}


def main_():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", action="store_true", help="also run input benchmarks")
    ap.add_argument("--tasks", help="comma-separated tasks, or 'all': " + ", ".join(TASKS))
    ap.add_argument("-n", type=int, default=7)
    args = ap.parse_args()

    if args.tasks:
        names = list(TASKS) if args.tasks == "all" else args.tasks.split(",")
        input_backend.get_backend()
        results = [TASKS[name.strip()]() for name in names]
        print()
        for result in results:
            result.report()
        return

    desk = main.geometry.get_desktop()
    print(f"desktop {desk.width}x{desk.height}, monitors: "
          + ", ".join(f"{m.name} {m.width}x{m.height}" for m in desk.monitors))
    print("scaled capture:", screenshot.scaled_available((desk.width, desk.height)))
    bench("full desktop screenshot", lambda: main.tool_screenshot(), args.n)
    for m in desk.monitors:
        bench(f"monitor {m.name} {m.width}x{m.height}",
              lambda m=m: main.tool_screenshot(monitor=m.name), args.n)
    if args.input:
        x, y = desk.monitors[0].x + 200, desk.monitors[0].y + 200
        steps = [{"action": "move", "x": x + i * 10, "y": y} for i in range(3)]
        steps.append({"action": "wait_for", "condition": "screen_stable"})
        bench("batch [3 moves, wait_for screen_stable]",
              lambda: main.tool_batch(steps, screenshot_after="none"), args.n)


if __name__ == "__main__":
    main_()
