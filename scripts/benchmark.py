#!/usr/bin/env python3
"""Time the server's capture path. Read-only unless --input is given.

    python3 scripts/benchmark.py            # screenshots only
    python3 scripts/benchmark.py --input    # also batch timings (moves the mouse!)
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

import main  # noqa: E402
from backends import screenshot  # noqa: E402


def bench(label, fn, n=7):
    times = []
    for _ in range(n):
        t = time.monotonic()
        fn()
        times.append(time.monotonic() - t)
    times.sort()
    print(f"{label:48s} median {times[n // 2] * 1000:6.0f} ms  "
          f"(min {times[0] * 1000:.0f}, max {times[-1] * 1000:.0f})")


def main_():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", action="store_true", help="also run input benchmarks")
    ap.add_argument("-n", type=int, default=7)
    args = ap.parse_args()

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
