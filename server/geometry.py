"""Desktop geometry: total size and per-monitor layout.

The *total* size is taken from an actual screenshot rather than from a display
API. That guarantees the pixel grid the model reasons about is exactly the grid
pointer coordinates are expressed in, even under fractional scaling where the
compositor's logical geometry and the framebuffer disagree.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field

from platform_detect import GNOME, KDE, has, run, session_type, X11


@dataclass
class Monitor:
    name: str
    x: int
    y: int
    width: int
    height: int
    primary: bool = False
    scale: float = 1.0

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "primary": self.primary,
            "scale": self.scale,
        }


@dataclass
class Desktop:
    width: int
    height: int
    monitors: list[Monitor] = field(default_factory=list)
    source: str = "unknown"

    def as_dict(self) -> dict:
        return {
            "width": self.width,
            "height": self.height,
            "source": self.source,
            "monitors": [m.as_dict() for m in self.monitors],
        }


_cache: Desktop | None = None
_lock = threading.Lock()


# ------------------------------------------------------------- monitor layout


def _monitors_xrandr() -> list[Monitor]:
    if not has("xrandr"):
        return []
    proc = run(["xrandr", "--listmonitors"], timeout=8)
    if proc.returncode != 0:
        return []
    monitors = []
    # " 0: +*DP-3 2560/600x1440/340+1920+0  DP-3"
    pattern = re.compile(
        r"^\s*\d+:\s+\+(?P<primary>\*?)(?P<name>\S+)\s+"
        r"(?P<w>\d+)/\d+x(?P<h>\d+)/\d+\+(?P<x>\d+)\+(?P<y>\d+)"
    )
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        m = pattern.match(line)
        if not m:
            continue
        monitors.append(Monitor(
            name=m.group("name"),
            x=int(m.group("x")), y=int(m.group("y")),
            width=int(m.group("w")), height=int(m.group("h")),
            primary=bool(m.group("primary")),
        ))
    return monitors


def _monitors_mutter() -> list[Monitor]:
    """Query GNOME's Mutter, which works under Wayland where xrandr does not."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio
    except (ImportError, ValueError):
        return []

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = bus.call_sync(
            "org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
            "org.gnome.Mutter.DisplayConfig", "GetCurrentState",
            None, None, Gio.DBusCallFlags.NONE, 5000, None,
        )
    except Exception:  # noqa: BLE001
        return []

    # (serial, monitors, logical_monitors, properties)
    _, _physical, logical, _props = reply.unpack()
    monitors = []
    for entry in logical:
        x, y, scale, _transform, primary, mons, _p = entry
        name = mons[0][0] if mons and mons[0] else "unknown"
        # Logical monitors report scaled sizes; recover device pixels.
        width = height = 0
        for phys in _physical:
            (connector, _vendor, _product, _serial), modes, _pprops = phys
            if connector != name:
                continue
            for mode in modes:
                mode_props = mode[6] if len(mode) > 6 else {}
                if mode_props.get("is-current"):
                    width, height = int(mode[1]), int(mode[2])
                    break
        monitors.append(Monitor(
            name=name, x=int(x), y=int(y),
            width=width, height=height,
            primary=bool(primary), scale=float(scale),
        ))
    return monitors


def _monitors_kscreen() -> list[Monitor]:
    """Query KDE's KScreen via its D-Bus/CLI helper."""
    for binary in ("kscreen-doctor",):
        if not has(binary):
            continue
        proc = run([binary, "-o"], timeout=8)
        if proc.returncode != 0:
            continue
        monitors = []
        text = proc.stdout.decode("utf-8", "replace")
        # Output blocks: "Output: 1 DP-1 ... Geometry: 1920,0 2560x1440"
        current = {}
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("Output:"):
                if current.get("name") and "geom" in current:
                    monitors.append(current["monitor"])
                parts = line.split()
                current = {"name": parts[2] if len(parts) > 2 else "unknown"}
            elif line.startswith("Geometry:") and current.get("name"):
                m = re.search(r"(\d+),(\d+)\s+(\d+)x(\d+)", line)
                if m:
                    current["geom"] = True
                    current["monitor"] = Monitor(
                        name=current["name"],
                        x=int(m.group(1)), y=int(m.group(2)),
                        width=int(m.group(3)), height=int(m.group(4)),
                    )
        if current.get("name") and "geom" in current:
            monitors.append(current["monitor"])
        if monitors:
            return monitors
    return []


def _monitors_wlr() -> list[Monitor]:
    if not has("wlr-randr"):
        return []
    proc = run(["wlr-randr"], timeout=8)
    if proc.returncode != 0:
        return []
    monitors, name, pos, size = [], None, None, None
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        if not line.startswith((" ", "\t")) and line.strip():
            if name and size:
                x, y = pos or (0, 0)
                monitors.append(Monitor(name, x, y, size[0], size[1]))
            name, pos, size = line.split()[0], None, None
        elif "current" in line:
            m = re.search(r"(\d+)x(\d+)", line)
            if m:
                size = (int(m.group(1)), int(m.group(2)))
        elif "Position:" in line:
            m = re.search(r"(\d+),(\d+)", line)
            if m:
                pos = (int(m.group(1)), int(m.group(2)))
    if name and size:
        x, y = pos or (0, 0)
        monitors.append(Monitor(name, x, y, size[0], size[1]))
    return monitors


def detect_monitors() -> list[Monitor]:
    from platform_detect import desktop

    de = desktop()
    strategies = []
    if session_type() == X11:
        strategies = [_monitors_xrandr, _monitors_mutter, _monitors_kscreen]
    elif de == GNOME:
        strategies = [_monitors_mutter, _monitors_wlr, _monitors_xrandr]
    elif de == KDE:
        strategies = [_monitors_kscreen, _monitors_wlr, _monitors_xrandr]
    else:
        strategies = [_monitors_wlr, _monitors_mutter, _monitors_xrandr]

    for strategy in strategies:
        try:
            monitors = strategy()
        except Exception:  # noqa: BLE001
            continue
        if monitors:
            return monitors
    return []


# ------------------------------------------------------------------ total size


def get_desktop(refresh: bool = False) -> Desktop:
    global _cache
    with _lock:
        if _cache is not None and not refresh:
            return _cache

        from backends import screenshot

        monitors = detect_monitors()

        # Authoritative: the framebuffer we actually hand to the model.
        try:
            path, _backend = screenshot.capture_full()
            width, height = screenshot.image_size(path)
            screenshot.cleanup(path)
            source = "screenshot"
        except Exception:  # noqa: BLE001
            if not monitors:
                raise
            width = max(m.x + m.width for m in monitors)
            height = max(m.y + m.height for m in monitors)
            source = "display-api"

        _cache = Desktop(width=width, height=height, monitors=monitors, source=source)
        return _cache


def invalidate() -> None:
    global _cache
    with _lock:
        _cache = None


def to_fraction(x: int, y: int) -> tuple[float, float]:
    """Convert desktop pixel coordinates to 0.0-1.0 fractions."""
    desk = get_desktop()
    fx = min(max(x, 0), desk.width - 1) / max(desk.width - 1, 1)
    fy = min(max(y, 0), desk.height - 1) / max(desk.height - 1, 1)
    return fx, fy


def monitor_at(x: int, y: int) -> Monitor | None:
    for mon in get_desktop().monitors:
        if mon.x <= x < mon.x + mon.width and mon.y <= y < mon.y + mon.height:
            return mon
    return None
