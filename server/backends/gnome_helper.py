"""Calls into the bundled GNOME Shell helper extension.

Every GNOME-specific feature - window listing and control, capture, repaint
tracking - goes through the one D-Bus interface the extension exports, so the
transport lives here once.

PyGObject is preferred. It keeps a single session-bus connection open for the
life of the server (spawning gdbus costs tens of milliseconds a call, which a
poll loop pays on every iteration) and it hands strings back as the exact
UTF-8 the Shell sent. gdbus remains as the fallback for systems without
PyGObject; its text output is a GVariant literal, which is parsed as the
Python string literal it is rather than round-tripped through an encoding.
"""

from __future__ import annotations

import ast
import json
import threading

from platform_detect import has, run

BUS_NAME = "org.gnome.Shell"
OBJECT_PATH = "/io/github/jslatten/LinuxComputerUse"
INTERFACE = "io.github.jslatten.LinuxComputerUse"


class HelperError(RuntimeError):
    pass


_lock = threading.Lock()
_bus: list = []
_features: list = []


def reset() -> None:
    """Forget the connection and feature probe, e.g. after the session changed."""
    with _lock:
        _bus.clear()
        _features.clear()


def _gi():
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        return Gio, GLib
    except (ImportError, ValueError):
        return None


def have_gi() -> bool:
    return _gi() is not None


def _session_bus():
    with _lock:
        if not _bus:
            Gio, _ = _gi()
            _bus.append(Gio.bus_get_sync(Gio.BusType.SESSION, None))
        return _bus[0]


# ------------------------------------------------------------------- gdbus text


def _gvariant_arg(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{text}'"


def _parse_gdbus_reply(out: str, reply: str):
    out = out.strip()
    if reply == "()":
        return ()
    if reply != "(s)":
        raise HelperError(
            f"Reply type {reply} needs PyGObject, which is not installed.")
    try:
        value = ast.literal_eval(out)
    except (ValueError, SyntaxError) as exc:
        raise HelperError(f"Unreadable reply from GNOME helper: {out[:120]!r}") from exc
    return value if isinstance(value, tuple) else (value,)


# ------------------------------------------------------------------------ call


def call(method: str, fmt: str | None = None, args: tuple = (),
         reply: str = "(s)", timeout: float = 15.0) -> tuple:
    """Call a helper method and return its reply as a tuple of Python values.

    fmt is the GVariant type of the arguments, e.g. "(si)", and reply the type
    of the result; "()" for a method that returns nothing.
    """
    modules = _gi()
    if modules is not None:
        Gio, GLib = modules
        try:
            result = _session_bus().call_sync(
                BUS_NAME, OBJECT_PATH, INTERFACE, method,
                GLib.Variant(fmt, args) if fmt else None,
                GLib.VariantType.new(reply) if reply else None,
                Gio.DBusCallFlags.NONE, int(timeout * 1000), None,
            )
        except GLib.Error as exc:
            raise HelperError(f"GNOME helper extension call failed: {exc.message}") from exc
        return result.unpack() if result is not None else ()

    if not has("gdbus"):
        raise HelperError("Neither PyGObject nor gdbus is available to reach the "
                          "GNOME helper extension.")
    proc = run([
        "gdbus", "call", "--session", "--dest", BUS_NAME,
        "--object-path", OBJECT_PATH, "--method", f"{INTERFACE}.{method}",
        *[_gvariant_arg(a) for a in args],
    ], timeout=timeout)
    if proc.returncode != 0:
        raise HelperError("GNOME helper extension call failed: "
                          + proc.stderr.decode("utf-8", "replace").strip())
    return _parse_gdbus_reply(proc.stdout.decode("utf-8"), reply)


def call_json(method: str, fmt: str | None = None, args: tuple = (),
              timeout: float = 15.0):
    (text,) = call(method, fmt, args, "(s)", timeout)
    try:
        return json.loads(text or "null")
    except ValueError as exc:
        raise HelperError(f"{method} returned invalid JSON: {text[:120]!r}") from exc


# -------------------------------------------------------------------- features


def features() -> frozenset[str]:
    """Method names the running extension exports.

    The Shell keeps running the version of the extension it loaded at login, so
    after an update this reports the old interface until the user logs in
    again - which is exactly why callers ask rather than assume.
    """
    with _lock:
        if _features:
            return _features[0]
    proc = run(["gdbus", "introspect", "--session", "--dest", BUS_NAME,
                "--object-path", OBJECT_PATH, "--xml"], timeout=6) if has("gdbus") else None
    names: set[str] = set()
    if proc is not None and proc.returncode == 0:
        import re
        names = set(re.findall(r'<method name="(\w+)"',
                               proc.stdout.decode("utf-8", "replace")))
    found = frozenset(names)
    with _lock:
        _features.clear()
        _features.append(found)
    return found


def supports(method: str) -> bool:
    return method in features()
