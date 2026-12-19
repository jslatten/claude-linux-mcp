"""Screen capture across Wayland and X11.

Backend order is chosen per session type. On modern GNOME/KDE Wayland the only
sanctioned path is the XDG desktop portal, because compositors now refuse the
older private D-Bus screenshot interfaces to unprivileged callers.
"""

from __future__ import annotations

import base64
import os
import shutil
import struct
import subprocess
import tempfile
import uuid

from . import gnome_helper
from platform_detect import (
    GNOME, KDE, WAYLAND, WLROOTS, X11,
    desktop, gnome_helper_screenshot, has, run, session_type,
)

try:  # Pillow is optional; ImageMagick/ffmpeg cover the same ground.
    from PIL import Image  # type: ignore
    _HAS_PIL = True
except ImportError:  # pragma: no cover
    _HAS_PIL = False


class CaptureError(RuntimeError):
    pass


# --------------------------------------------------------------------- helpers


def _tmp_png() -> str:
    return os.path.join(
        tempfile.gettempdir(), f"claude-capture-{uuid.uuid4().hex}.png"
    )


def png_size(path: str) -> tuple[int, int]:
    """Read width/height from a PNG IHDR chunk without decoding the image."""
    with open(path, "rb") as fh:
        header = fh.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        raise CaptureError(f"Not a PNG file: {path}")
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def image_size(path: str) -> tuple[int, int]:
    if path.lower().endswith(".png"):
        try:
            return png_size(path)
        except CaptureError:
            pass
    if _HAS_PIL:
        with Image.open(path) as img:
            return img.size
    if has("magick") or has("convert"):
        binary = "magick" if has("magick") else "convert"
        args = [binary, "identify", "-format", "%w %h", path] if binary == "magick" \
            else ["identify", "-format", "%w %h", path]
        proc = run(args)
        if proc.returncode == 0:
            w, h = proc.stdout.decode().split()[:2]
            return int(w), int(h)
    raise CaptureError(f"Could not determine image size for {path}")


# --------------------------------------------------------------- portal (XDG)


def _portal_capture_gi(dest: str, timeout: float) -> str:
    """Portal screenshot via GLib, which handles the Request/Response dance."""
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    token = f"claude_{uuid.uuid4().hex[:12]}"
    request_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

    loop = GLib.MainLoop()
    outcome: dict = {}

    def on_response(_c, _s, _p, _i, _sig, params):
        outcome["code"] = params[0]
        outcome["results"] = dict(params[1] or {})
        loop.quit()

    bus.signal_subscribe(
        "org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request",
        "Response", request_path, None, Gio.DBusSignalFlags.NONE, on_response,
    )

    options = {
        "handle_token": GLib.Variant("s", token),
        "interactive": GLib.Variant("b", False),
        "modal": GLib.Variant("b", False),
    }
    bus.call_sync(
        "org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Screenshot", "Screenshot",
        GLib.Variant("(sa{sv})", ("", options)),
        None, Gio.DBusCallFlags.NONE, -1, None,
    )

    def on_timeout():
        outcome["code"] = "timeout"
        loop.quit()
        return False

    GLib.timeout_add_seconds(int(timeout), on_timeout)
    loop.run()

    code = outcome.get("code")
    if code == "timeout":
        raise CaptureError(
            "The desktop portal did not respond in time. If a permission dialog "
            "appeared, approve it and retry."
        )
    if code != 0:
        raise CaptureError(
            "The desktop portal denied the screenshot request "
            f"(response code {code}). Grant screenshot permission to this app."
        )

    uri = outcome.get("results", {}).get("uri")
    if not uri:
        raise CaptureError("Portal returned no image URI.")
    return _claim_portal_file(uri, dest)


def _portal_capture_gdbus(dest: str, timeout: float) -> str:
    """Portal screenshot using only gdbus, for systems without PyGObject.

    The monitor is started before the call so the Response signal cannot be
    missed in the gap between request and subscription.
    """
    if not has("gdbus"):
        raise CaptureError("Neither PyGObject nor gdbus is available for portal access.")

    # gdbus derives the sender name per-connection, so we cannot predict the
    # request path here; monitor the whole portal instead and filter.
    monitor = subprocess.Popen(
        ["gdbus", "monitor", "--session", "--dest", "org.freedesktop.portal.Desktop"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        token = f"claude_{uuid.uuid4().hex[:12]}"
        call = run([
            "gdbus", "call", "--session",
            "--dest", "org.freedesktop.portal.Desktop",
            "--object-path", "/org/freedesktop/portal/desktop",
            "--method", "org.freedesktop.portal.Screenshot.Screenshot",
            "", f"{{'handle_token': <'{token}'>, 'interactive': <false>}}",
        ], timeout=timeout)
        if call.returncode != 0:
            raise CaptureError(
                "Portal Screenshot call failed: "
                + call.stderr.decode("utf-8", "replace").strip()
            )

        import time as _time
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            line = monitor.stdout.readline()
            if not line:
                break
            if "Response" in line and "uri" in line:
                start = line.find("file://")
                if start == -1:
                    continue
                end = line.find("'", start)
                uri = line[start:end if end != -1 else None]
                return _claim_portal_file(uri, dest)
        raise CaptureError("Timed out waiting for the portal Response signal.")
    finally:
        monitor.terminate()
        try:
            monitor.wait(timeout=2)
        except subprocess.TimeoutExpired:
            monitor.kill()


def _claim_portal_file(uri: str, dest: str) -> str:
    """Move the portal's output file into our temp path.

    The portal writes into the user's Pictures directory; leaving those behind
    would litter the desktop with a file per capture.
    """
    from urllib.parse import unquote, urlparse

    parsed = urlparse(uri)
    src = unquote(parsed.path)
    if not os.path.exists(src):
        raise CaptureError(f"Portal reported {uri} but the file does not exist.")
    try:
        shutil.move(src, dest)
    except OSError:
        shutil.copy2(src, dest)
        try:
            os.unlink(src)
        except OSError:
            pass
    return dest


def _portal_capture(dest: str, timeout: float) -> str:
    try:
        import gi  # noqa: F401
    except ImportError:
        return _portal_capture_gdbus(dest, timeout)
    return _portal_capture_gi(dest, timeout)


# ------------------------------------------------------- GNOME helper (fast)

def _helper_call_screenshot(box, timeout: float) -> str:
    x, y, w, h = box if box else (0, 0, 0, 0)
    try:
        (path,) = gnome_helper.call(
            "Screenshot", "(iiiib)", (int(x), int(y), int(w), int(h), False),
            "(s)", timeout)
    except gnome_helper.HelperError as exc:
        raise CaptureError(str(exc)) from exc
    return path


_scaled_state: dict = {}


def invalidate() -> None:
    _scaled_state.clear()


def scaled_available(desktop_size: tuple[int, int]) -> bool:
    """Can the helper hand back an already-downscaled capture?

    Two conditions beyond the helper having the method. The area is given to
    the Shell in stage coordinates, which equal framebuffer pixels only when
    nothing is fractionally scaled - otherwise the image would not line up with
    the pixel grid everything else here uses. And a failure once is taken as a
    failure for good: retrying a broken path on every screenshot would just add
    its latency to the fallback.
    """
    if "ok" in _scaled_state:
        return _scaled_state["ok"]
    ok = False
    try:
        order = backend_order()
        if (order and order[0][0] == "gnome-helper" and gnome_helper.have_gi()
                and gnome_helper.supports("ScreenshotScaled")):
            mons = gnome_helper.call_json("GetMonitors") or []
            width = max((m["x"] + m["width"] for m in mons), default=0)
            height = max((m["y"] + m["height"] for m in mons), default=0)
            ok = (bool(mons) and all(m.get("scale", 1) == 1 for m in mons)
                  and (width, height) == tuple(desktop_size))
    except Exception:  # noqa: BLE001 - any doubt means the proven path
        ok = False
    _scaled_state["ok"] = ok
    return ok


def capture_scaled(box: tuple[int, int, int, int] | None, out_width: int,
                   desktop_size: tuple[int, int],
                   timeout: float = 30.0) -> tuple[str, int, int] | None:
    """Capture box shrunk to out_width pixels wide, or None to use capture().

    Returns (path, image_width, image_height). The Shell shrinks the area
    before reading it back, so only the pixels that will be sent are ever
    read or encoded.
    """
    if not scaled_available(desktop_size):
        return None
    x, y, w, h = box if box else (0, 0, 0, 0)
    try:
        path, iw, ih = gnome_helper.call(
            "ScreenshotScaled", "(iiiii)",
            (int(x), int(y), int(w), int(h), int(out_width)), "(sii)", timeout)
    except gnome_helper.HelperError:
        _scaled_state["ok"] = False
        return None
    if not os.path.exists(path):
        _scaled_state["ok"] = False
        return None
    dest = _tmp_png()
    try:
        shutil.move(path, dest)
    except OSError:
        shutil.copy2(path, dest)
        try:
            os.unlink(path)
        except OSError:
            pass
    return dest, iw, ih


def _gnome_helper_capture(dest: str, timeout: float, box=None) -> str:
    """Capture inside GNOME Shell through the bundled helper extension.

    No portal request, no file in ~/Pictures, and with a box the Shell encodes
    only that area instead of the whole desktop.
    """
    src = _helper_call_screenshot(box, timeout)
    if not os.path.exists(src):
        raise CaptureError(f"GNOME helper reported {src} but the file does not exist.")
    try:
        shutil.move(src, dest)
    except OSError:
        shutil.copy2(src, dest)
        try:
            os.unlink(src)
        except OSError:
            pass
    return dest


# ------------------------------------------------------------ other backends


def _grim_capture(dest: str, timeout: float) -> str:
    proc = run(["grim", dest], timeout=timeout)
    if proc.returncode != 0:
        raise CaptureError(proc.stderr.decode("utf-8", "replace").strip() or "grim failed")
    return dest


def _gnome_shell_capture(dest: str, timeout: float) -> str:
    proc = run([
        "gdbus", "call", "--session", "--dest", "org.gnome.Shell",
        "--object-path", "/org/gnome/Shell/Screenshot",
        "--method", "org.gnome.Shell.Screenshot.Screenshot",
        "false", "false", dest,
    ], timeout=timeout)
    err = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0 or "true" not in proc.stdout.decode("utf-8", "replace"):
        raise CaptureError(err.strip() or "GNOME Shell refused the screenshot request")
    return dest


def _spectacle_capture(dest: str, timeout: float) -> str:
    proc = run(["spectacle", "-b", "-n", "-o", dest], timeout=timeout)
    if not os.path.exists(dest):
        raise CaptureError(
            proc.stderr.decode("utf-8", "replace").strip() or "spectacle failed"
        )
    return dest


def _x11_capture(dest: str, timeout: float) -> str:
    attempts: list[list[str]] = []
    if has("maim"):
        attempts.append(["maim", "-u", dest])
    if has("scrot"):
        attempts.append(["scrot", "-o", dest])
    if has("import"):
        attempts.append(["import", "-window", "root", "-silent", dest])
    if has("ffmpeg"):
        display = os.environ.get("DISPLAY", ":0")
        attempts.append([
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "x11grab", "-i", display, "-frames:v", "1", dest,
        ])

    errors = []
    for cmd in attempts:
        try:
            proc = run(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            errors.append(f"{cmd[0]}: timed out")
            continue
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            return dest
        errors.append(f"{cmd[0]}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    raise CaptureError("No X11 capture backend succeeded. " + "; ".join(errors))


# ------------------------------------------------------------------ public API


def backend_order() -> list[tuple[str, callable]]:
    """Capture backends to try, best first, for the current session."""
    st, de = session_type(), desktop()
    order: list[tuple[str, callable]] = []

    if st == WAYLAND:
        if de == WLROOTS and has("grim"):
            order.append(("grim", _grim_capture))
        if de == GNOME and gnome_helper_screenshot():
            order.append(("gnome-helper", _gnome_helper_capture))
        order.append(("portal", _portal_capture))
        if de == GNOME and has("gdbus"):
            order.append(("gnome-shell", _gnome_shell_capture))
        if de == KDE and has("spectacle"):
            order.append(("spectacle", _spectacle_capture))
        if has("grim"):
            order.append(("grim", _grim_capture))
    else:
        order.append(("x11", _x11_capture))
        order.append(("portal", _portal_capture))

    # Deduplicate while preserving order.
    seen, unique = set(), []
    for name, fn in order:
        if name not in seen:
            seen.add(name)
            unique.append((name, fn))
    return unique


def capture_full(timeout: float = 30.0) -> tuple[str, str]:
    """Capture the whole desktop. Returns (path, backend_name)."""
    dest = _tmp_png()
    errors = []
    for name, fn in backend_order():
        try:
            path = fn(dest, timeout)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
            continue
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path, name
        errors.append(f"{name}: produced no output")
    raise CaptureError(
        "All screen capture backends failed:\n  " + "\n  ".join(errors)
    )


def capture(box: tuple[int, int, int, int] | None = None,
            timeout: float = 30.0) -> tuple[str, str, bool]:
    """Capture the desktop, or just box when the backend can do that natively.

    Returns (path, backend_name, cropped). cropped is False when the image is
    the whole desktop and the caller still has to cut box out of it.
    """
    if box is not None:
        order = backend_order()
        if order and order[0][0] == "gnome-helper":
            dest = _tmp_png()
            try:
                _gnome_helper_capture(dest, timeout, box)
                if os.path.exists(dest) and os.path.getsize(dest) > 0:
                    return dest, "gnome-helper", True
            except Exception:  # noqa: BLE001 - fall back to full capture
                cleanup(dest)
    path, name = capture_full(timeout)
    return path, name, False


def crop(path: str, box: tuple[int, int, int, int]) -> str:
    """Crop to (x, y, width, height), returning a new file path."""
    x, y, w, h = box
    if w <= 0 or h <= 0:
        raise CaptureError(f"Invalid crop size {w}x{h}")
    dest = _tmp_png()

    if _HAS_PIL:
        with Image.open(path) as img:
            img.crop((x, y, x + w, y + h)).save(dest)
        return dest

    if has("magick") or has("convert"):
        binary = "magick" if has("magick") else "convert"
        cmd = [binary] + ([] if binary == "convert" else []) + [
            path, "-crop", f"{w}x{h}+{x}+{y}", "+repage", dest
        ]
        proc = run(cmd, timeout=30)
        if proc.returncode == 0 and os.path.exists(dest):
            return dest
        raise CaptureError(
            "ImageMagick crop failed: " + proc.stderr.decode("utf-8", "replace")
        )

    raise CaptureError(
        "Cropping needs Pillow or ImageMagick. Install one: "
        "'sudo apt install python3-pil' or 'sudo apt install imagemagick'."
    )


def resize_to_max(path: str, max_dim: int) -> tuple[str, float]:
    """Downscale so the longest side is <= max_dim. Returns (path, scale)."""
    width, height = image_size(path)
    longest = max(width, height)
    if longest <= max_dim:
        return path, 1.0

    scale = max_dim / longest
    new_w, new_h = max(1, round(width * scale)), max(1, round(height * scale))
    dest = _tmp_png()

    if _HAS_PIL:
        with Image.open(path) as img:
            #: Bilinear is half the cost of Lanczos at these ratios and text stays
            #: readable; PNG level 1 is ~35% faster to write for a ~15% bigger file.
            img.convert("RGB").resize((new_w, new_h), Image.BILINEAR).save(
                dest, format="PNG", compress_level=1)
        return dest, scale

    if has("magick") or has("convert"):
        binary = "magick" if has("magick") else "convert"
        proc = run([binary, path, "-resize", f"{new_w}x{new_h}!", dest], timeout=30)
        if proc.returncode == 0 and os.path.exists(dest):
            return dest, scale

    if has("ffmpeg"):
        proc = run([
            "ffmpeg", "-y", "-loglevel", "error", "-i", path,
            "-vf", f"scale={new_w}:{new_h}", dest,
        ], timeout=30)
        if proc.returncode == 0 and os.path.exists(dest):
            return dest, scale

    # Downscaling is an optimisation, not a requirement.
    return path, 1.0


def encode_base64(path: str) -> str:
    with open(path, "rb") as fh:
        return base64.b64encode(fh.read()).decode("ascii")


def cleanup(*paths: str) -> None:
    for path in paths:
        if not path:
            continue
        try:
            if path.startswith(tempfile.gettempdir()) and os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass
