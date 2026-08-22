"""Window management over the Wayland wire protocol, with no client library.

Speaks zwlr_foreign_toplevel_management_v1 (list plus control) and falls back
to ext_foreign_toplevel_list_v1 (list only) directly on the compositor's Unix
socket. That covers sway, river, Wayfire, labwc, niri, Hyprland and COSMIC
without swaymsg, hyprctl, wlrctl, or any third-party Python package.

Not GNOME or KDE: Mutter implements neither protocol, and KWin does not offer
either to unprivileged clients. Those have their own backends.

The connection is kept open for the life of the process. Toplevel object ids
are only meaningful within one connection, and holding it open is also what
keeps titles and focus state current without re-enumerating.

Wire format, for reference while reading the opcode tables below: each message
is a 4-byte object id, then a 4-byte word holding (length << 16 | opcode),
then the arguments. Strings are a 4-byte length including the NUL, the bytes,
the NUL, then padding to the next multiple of 4.
"""

from __future__ import annotations

import os
import select
import socket
import struct
import threading

# wl_display, always object 1.
_DISPLAY = 1
_DISPLAY_SYNC = 0
_DISPLAY_GET_REGISTRY = 1
_DISPLAY_ERROR = 0
_DISPLAY_DELETE_ID = 1

_REGISTRY_BIND = 0
_REGISTRY_GLOBAL = 0
_REGISTRY_GLOBAL_REMOVE = 1

_CALLBACK_DONE = 0

WLR_MANAGER = "zwlr_foreign_toplevel_manager_v1"
EXT_LIST = "ext_foreign_toplevel_list_v1"

# zwlr_foreign_toplevel_manager_v1 events
_WLR_MGR_TOPLEVEL = 0
_WLR_MGR_FINISHED = 1

# zwlr_foreign_toplevel_handle_v1 events
_WLR_TITLE = 0
_WLR_APP_ID = 1
_WLR_OUTPUT_ENTER = 2
_WLR_OUTPUT_LEAVE = 3
_WLR_STATE = 4
_WLR_DONE = 5
_WLR_CLOSED = 6
_WLR_PARENT = 7

# zwlr_foreign_toplevel_handle_v1 requests
_WLR_SET_MAXIMIZED = 0
_WLR_UNSET_MAXIMIZED = 1
_WLR_SET_MINIMIZED = 2
_WLR_UNSET_MINIMIZED = 3
_WLR_ACTIVATE = 4
_WLR_CLOSE = 5
_WLR_SET_RECTANGLE = 6
_WLR_DESTROY = 7
_WLR_SET_FULLSCREEN = 8      # since version 2
_WLR_UNSET_FULLSCREEN = 9    # since version 2

# zwlr_foreign_toplevel_handle_v1 state enum
_STATE_MAXIMIZED = 0
_STATE_MINIMIZED = 1
_STATE_ACTIVATED = 2
_STATE_FULLSCREEN = 3

# ext_foreign_toplevel_list_v1 / handle events
_EXT_LIST_TOPLEVEL = 0
_EXT_HANDLE_CLOSED = 0
_EXT_HANDLE_DONE = 1
_EXT_HANDLE_TITLE = 2
_EXT_HANDLE_APP_ID = 3
_EXT_HANDLE_IDENTIFIER = 4

_lock = threading.Lock()


class ToplevelError(Exception):
    pass


def _socket_path() -> str | None:
    display = os.environ.get("WAYLAND_DISPLAY")
    if not display:
        return None
    if display.startswith("/"):
        return display
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    return os.path.join(runtime, display)


def _pad4(n: int) -> int:
    return -n % 4


class _Client:
    """One live Wayland connection with the toplevel manager bound."""

    def __init__(self, timeout: float = 5.0):
        path = _socket_path()
        if not path:
            raise ToplevelError("WAYLAND_DISPLAY is not set")
        self.timeout = timeout
        self._buf = b""
        self._next = 2
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.connect(path)
        except OSError as exc:
            raise ToplevelError(f"cannot connect to {path}: {exc}") from exc

        self.globals: dict[str, tuple[int, int]] = {}
        self.toplevels: dict[int, dict] = {}
        self.protocol: str | None = None
        self.manager_id: int | None = None
        self.manager_version = 0
        self.seat_id: int | None = None
        self.error: str | None = None

        self.registry_id = self._alloc()
        self._send(_DISPLAY, _DISPLAY_GET_REGISTRY, struct.pack("<I", self.registry_id))
        self.roundtrip()

        self._bind_manager()
        self.roundtrip()

    # -- object ids and framing ----------------------------------------

    def _alloc(self) -> int:
        self._next += 1
        return self._next - 1

    def _send(self, obj: int, opcode: int, body: bytes = b"") -> None:
        header = struct.pack("<IHH", obj, opcode, 8 + len(body))
        try:
            self.sock.sendall(header + body)
        except OSError as exc:
            raise ToplevelError(f"the compositor closed the connection: {exc}") from exc

    @staticmethod
    def _str_arg(value: str) -> bytes:
        raw = value.encode("utf-8") + b"\0"
        return struct.pack("<I", len(raw)) + raw + b"\0" * _pad4(len(raw))

    # -- registry -------------------------------------------------------

    def _bind_manager(self) -> None:
        if WLR_MANAGER in self.globals:
            name, version = self.globals[WLR_MANAGER]
            self.manager_version = min(version, 3)
            self.manager_id = self._bind(name, WLR_MANAGER, self.manager_version)
            self.protocol = "wlr"
        elif EXT_LIST in self.globals:
            name, version = self.globals[EXT_LIST]
            self.manager_version = min(version, 1)
            self.manager_id = self._bind(name, EXT_LIST, self.manager_version)
            self.protocol = "ext"
        else:
            raise ToplevelError(
                "this compositor exposes no foreign-toplevel protocol "
                f"({WLR_MANAGER} / {EXT_LIST})"
            )

        # activate() needs a seat; without one, focusing is unavailable but
        # everything else still works.
        if "wl_seat" in self.globals:
            name, version = self.globals["wl_seat"]
            self.seat_id = self._bind(name, "wl_seat", min(version, 5))

    def _bind(self, name: int, interface: str, version: int) -> int:
        new_id = self._alloc()
        body = (struct.pack("<I", name) + self._str_arg(interface)
                + struct.pack("<II", version, new_id))
        self._send(self.registry_id, _REGISTRY_BIND, body)
        return new_id

    # -- event loop -----------------------------------------------------

    def roundtrip(self) -> None:
        """Send wl_display.sync and read until the compositor answers it.

        Wayland guarantees ordering, so once the callback fires every event
        the compositor had queued before it has already been handled.
        """
        import time

        callback = self._alloc()
        self._send(_DISPLAY, _DISPLAY_SYNC, struct.pack("<I", callback))
        deadline = time.monotonic() + self.timeout
        while True:
            obj, opcode, body = self._read_message(deadline)
            self._dispatch(obj, opcode, body)
            if obj == callback and opcode == _CALLBACK_DONE:
                return
            if self.error:
                raise ToplevelError(self.error)

    def _read_message(self, deadline: float) -> tuple[int, int, bytes]:
        import time

        while True:
            if len(self._buf) >= 8:
                obj, word = struct.unpack("<II", self._buf[:8])
                opcode, size = word & 0xFFFF, word >> 16
                if size < 8:
                    raise ToplevelError("malformed Wayland message")
                if len(self._buf) >= size:
                    body = self._buf[8:size]
                    self._buf = self._buf[size:]
                    return obj, opcode, body
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.sock], [], [], remaining)[0]:
                raise ToplevelError("timed out reading from the compositor")
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ToplevelError("the compositor closed the connection")
            self._buf += chunk

    def _dispatch(self, obj: int, opcode: int, body: bytes) -> None:
        if obj == _DISPLAY:
            if opcode == _DISPLAY_ERROR:
                _oid, _code = struct.unpack_from("<II", body, 0)
                self.error = _read_string(body, 8)[0]
            return

        if obj == self.registry_id:
            if opcode == _REGISTRY_GLOBAL:
                name = struct.unpack_from("<I", body, 0)[0]
                interface, offset = _read_string(body, 4)
                version = struct.unpack_from("<I", body, offset)[0]
                self.globals[interface] = (name, version)
            elif opcode == _REGISTRY_GLOBAL_REMOVE:
                pass
            return

        if obj == self.manager_id:
            if opcode == _WLR_MGR_TOPLEVEL:  # also _EXT_LIST_TOPLEVEL
                handle = struct.unpack_from("<I", body, 0)[0]
                self.toplevels[handle] = {
                    "id": str(handle), "title": "", "app": "",
                    "focused": False, "minimized": False,
                    "maximized": False, "fullscreen": False,
                }
            return

        entry = self.toplevels.get(obj)
        if entry is None:
            return

        if self.protocol == "wlr":
            if opcode == _WLR_TITLE:
                entry["title"] = _read_string(body, 0)[0]
            elif opcode == _WLR_APP_ID:
                entry["app"] = _read_string(body, 0)[0]
            elif opcode == _WLR_STATE:
                states = _read_uint_array(body, 0)
                entry["focused"] = _STATE_ACTIVATED in states
                entry["minimized"] = _STATE_MINIMIZED in states
                entry["maximized"] = _STATE_MAXIMIZED in states
                entry["fullscreen"] = _STATE_FULLSCREEN in states
            elif opcode == _WLR_CLOSED:
                self.toplevels.pop(obj, None)
        else:
            if opcode == _EXT_HANDLE_TITLE:
                entry["title"] = _read_string(body, 0)[0]
            elif opcode == _EXT_HANDLE_APP_ID:
                entry["app"] = _read_string(body, 0)[0]
            elif opcode == _EXT_HANDLE_IDENTIFIER:
                # Stable across connections, unlike the object id.
                entry["identifier"] = _read_string(body, 0)[0]
            elif opcode == _EXT_HANDLE_CLOSED:
                self.toplevels.pop(obj, None)

    # -- operations -----------------------------------------------------

    def refresh(self) -> list[dict]:
        self.roundtrip()
        return [dict(v) for v in self.toplevels.values()]

    def _handle(self, window_id: str) -> int:
        try:
            obj = int(window_id)
        except (TypeError, ValueError):
            obj = -1
        if obj not in self.toplevels:
            raise ToplevelError("that window no longer exists")
        return obj

    def request(self, window_id: str, opcode: int, body: bytes = b"") -> None:
        if self.protocol != "wlr":
            raise ToplevelError(
                "this compositor only supports ext_foreign_toplevel_list_v1, "
                "which can list windows but not control them"
            )
        obj = self._handle(window_id)
        self._send(obj, opcode, body)
        self.roundtrip()

    def activate(self, window_id: str) -> None:
        if self.seat_id is None:
            raise ToplevelError("no wl_seat is available, so focus cannot be changed")
        self.request(window_id, _WLR_ACTIVATE, struct.pack("<I", self.seat_id))

    def close(self, window_id: str) -> None:
        self.request(window_id, _WLR_CLOSE)

    def set_state(self, window_id: str, state: str) -> None:
        if state in ("fullscreen", "unfullscreen") and self.manager_version < 2:
            raise ToplevelError(
                "this compositor's foreign-toplevel version does not support "
                "fullscreen control"
            )
        opcodes = {
            "maximize": _WLR_SET_MAXIMIZED,
            "unmaximize": _WLR_UNSET_MAXIMIZED,
            "minimize": _WLR_SET_MINIMIZED,
            "unminimize": _WLR_UNSET_MINIMIZED,
            "fullscreen": _WLR_SET_FULLSCREEN,
            "unfullscreen": _WLR_UNSET_FULLSCREEN,
        }
        if state not in opcodes:
            raise ToplevelError(f"unsupported window state {state!r}")
        # set_fullscreen takes an optional output; null means "wherever it is".
        body = struct.pack("<I", 0) if state == "fullscreen" else b""
        self.request(window_id, opcodes[state], body)

    def close_connection(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _read_string(body: bytes, offset: int) -> tuple[str, int]:
    length = struct.unpack_from("<I", body, offset)[0]
    start = offset + 4
    text = body[start:start + length - 1].decode("utf-8", "replace") if length else ""
    return text, start + length + _pad4(length)


def _read_uint_array(body: bytes, offset: int) -> list[int]:
    length = struct.unpack_from("<I", body, offset)[0]
    start = offset + 4
    count = length // 4
    return list(struct.unpack_from("<%dI" % count, body, start)) if count else []


# ------------------------------------------------------------------ public API

_client: _Client | None = None
_probe_cache: bool | None = None


def _get(reconnect: bool = True) -> _Client:
    global _client
    if _client is None:
        _client = _Client()
        return _client
    try:
        _client.roundtrip()
        return _client
    except ToplevelError:
        _client.close_connection()
        _client = None
        if not reconnect:
            raise
        _client = _Client()
        return _client


def available() -> bool:
    """True if this compositor offers a foreign-toplevel protocol."""
    global _probe_cache
    if _probe_cache is None:
        with _lock:
            try:
                _get()
                _probe_cache = True
            except ToplevelError:
                _probe_cache = False
    return _probe_cache


def invalidate() -> None:
    global _client, _probe_cache
    with _lock:
        if _client is not None:
            _client.close_connection()
        _client = None
        _probe_cache = None


def protocol_name() -> str | None:
    with _lock:
        try:
            return _get().protocol
        except ToplevelError:
            return None


def controllable() -> bool:
    """ext_foreign_toplevel_list_v1 can enumerate but not act."""
    return protocol_name() == "wlr"


def list_windows() -> list[dict]:
    with _lock:
        return _get().refresh()


def activate(window_id: str) -> None:
    with _lock:
        _get().activate(window_id)


def close(window_id: str) -> None:
    with _lock:
        _get().close(window_id)


def set_state(window_id: str, state: str) -> None:
    with _lock:
        _get().set_state(window_id, state)
