#!/usr/bin/env python3
"""Verify the foreign-toplevel backend against a fake compositor.

KDE exposes no foreign-toplevel protocol and GNOME only the list-only ext
variant, so on those desktops the wayland_toplevel backend cannot be exercised
in full against the real session. This
stands up a socket that speaks the actual Wayland wire protocol - registry,
bind, sync, toplevel events - and drives the backend through it.

Run it anywhere:  python3 scripts/test-wayland-toplevel.py
"""

import importlib
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

WLR = "zwlr_foreign_toplevel_manager_v1"
EXT = "ext_foreign_toplevel_list_v1"


def pad4(n):
    return -n % 4


def enc_str(s):
    raw = s.encode() + b"\0"
    return struct.pack("<I", len(raw)) + raw + b"\0" * pad4(len(raw))


def dec_str(body, off):
    n = struct.unpack_from("<I", body, off)[0]
    return body[off + 4:off + 4 + n - 1].decode(), off + 4 + n + pad4(n)


class FakeCompositor(threading.Thread):
    def __init__(self, path, protocol="wlr", version=3, with_seat=True, windows=None):
        super().__init__(daemon=True)
        self.path = path
        self.protocol = protocol
        self.version = version
        self.with_seat = with_seat
        self.windows = windows or []
        self.requests = []          # (object_id, opcode, body) from the client
        self.handle_ids = []
        self.registry_id = None
        self.manager_id = None
        self.seat_id = None
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if os.path.exists(path):
            os.unlink(path)
        self._srv.bind(path)
        self._srv.listen(1)
        self._conn = None
        self._buf = b""
        self._next_server_id = 0xFF000000
        self.stop_flag = False

    def send(self, obj, opcode, body=b""):
        self._conn.sendall(struct.pack("<IHH", obj, opcode, 8 + len(body)) + body)

    def _alloc(self):
        self._next_server_id += 1
        return self._next_server_id - 1

    def _emit_globals(self):
        iface = {"wlr": WLR, "ext": EXT}.get(self.protocol)
        if iface:
            self.send(self.registry_id, 0,
                      struct.pack("<I", 1) + enc_str(iface) + struct.pack("<I", self.version))
        if self.with_seat:
            self.send(self.registry_id, 0,
                      struct.pack("<I", 2) + enc_str("wl_seat") + struct.pack("<I", 7))
        # A couple of unrelated globals, as any real compositor would have.
        self.send(self.registry_id, 0,
                  struct.pack("<I", 3) + enc_str("wl_compositor") + struct.pack("<I", 6))

    def _emit_toplevels(self):
        for win in self.windows:
            handle = self._alloc()
            self.handle_ids.append(handle)
            self.send(self.manager_id, 0, struct.pack("<I", handle))
            if self.protocol == "wlr":
                self.send(handle, 0, enc_str(win["title"]))     # title
                self.send(handle, 1, enc_str(win["app"]))       # app_id
                states = win.get("states", [])
                self.send(handle, 4,                            # state
                          struct.pack("<I", 4 * len(states))
                          + b"".join(struct.pack("<I", s) for s in states))
                self.send(handle, 5)                            # done
            else:
                self.send(handle, 2, enc_str(win["title"]))     # title
                self.send(handle, 3, enc_str(win["app"]))       # app_id
                self.send(handle, 4, enc_str(win.get("identifier", "id-%d" % handle)))
                self.send(handle, 1)                            # done

    def run(self):
        self._conn, _ = self._srv.accept()
        self._conn.settimeout(10)
        while not self.stop_flag:
            try:
                msg = self._read()
            except (OSError, ValueError):
                return
            if msg is None:
                return
            obj, opcode, body = msg

            if obj == 1 and opcode == 1:            # wl_display.get_registry
                self.registry_id = struct.unpack_from("<I", body, 0)[0]
                self._emit_globals()
            elif obj == 1 and opcode == 0:          # wl_display.sync
                cb = struct.unpack_from("<I", body, 0)[0]
                self.send(cb, 0, struct.pack("<I", 0))
            elif obj == self.registry_id and opcode == 0:   # wl_registry.bind
                _name = struct.unpack_from("<I", body, 0)[0]
                iface, off = dec_str(body, 4)
                _ver, new_id = struct.unpack_from("<II", body, off)
                if iface in (WLR, EXT):
                    self.manager_id = new_id
                    self._emit_toplevels()
                elif iface == "wl_seat":
                    self.seat_id = new_id
            else:
                self.requests.append((obj, opcode, body))

    def _read(self):
        while True:
            if len(self._buf) >= 8:
                obj, word = struct.unpack("<II", self._buf[:8])
                opcode, size = word & 0xFFFF, word >> 16
                if len(self._buf) >= size:
                    body = self._buf[8:size]
                    self._buf = self._buf[size:]
                    return obj, opcode, body
            chunk = self._conn.recv(65536)
            if not chunk:
                return None
            self._buf += chunk

    def shutdown(self):
        self.stop_flag = True
        try:
            self._srv.close()
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except OSError:
            pass


# --------------------------------------------------------------------- tests

WINDOWS = [
    {"title": "Firefox — Mozilla", "app": "firefox", "states": [0]},   # maximized
    {"title": "~/src — foot", "app": "foot", "states": [2]},           # activated
    {"title": "mpv", "app": "mpv", "states": [1, 3]},                  # min+fullscreen
]

FAILURES = []


def check(label, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + label + (("  " + str(extra)) if extra else ""))
    if not cond:
        FAILURES.append(label)


def start(run_dir, name, protocol="wlr", version=3, with_seat=True, windows=None):
    fc = FakeCompositor(os.path.join(run_dir, name), protocol, version, with_seat,
                        WINDOWS if windows is None else windows)
    fc.start()
    os.environ["XDG_RUNTIME_DIR"] = run_dir
    os.environ["WAYLAND_DISPLAY"] = name
    from backends import wayland_toplevel as wt
    importlib.reload(wt)
    return fc, wt


def main():
    # AF_UNIX paths are capped near 108 bytes, so keep the directory short.
    run_dir = tempfile.mkdtemp(prefix="lcu", dir="/tmp")
    try:
        print("=== zwlr_foreign_toplevel_management_v1 v3, with seat ===")
        fc, wt = start(run_dir, "wl0")
        check("available()", wt.available())
        check("protocol detected", wt.protocol_name() == "wlr", wt.protocol_name())
        check("controllable()", wt.controllable())
        wins = sorted(wt.list_windows(), key=lambda w: w["app"])
        check("lists every toplevel", len(wins) == 3, len(wins))
        check("titles decode as UTF-8",
              [w["title"] for w in wins] == ["Firefox — Mozilla", "~/src — foot", "mpv"])
        f, o, m = (next(w for w in wins if w["app"] == a) for a in ("firefox", "foot", "mpv"))
        check("state maximized", f["maximized"] and not f["focused"])
        check("state activated maps to focused", o["focused"])
        check("state minimized + fullscreen", m["minimized"] and m["fullscreen"])

        wt.activate(o["id"])
        wt.close(f["id"])
        for state in ("maximize", "unminimize", "fullscreen"):
            wt.set_state(m["id"], state)
        time.sleep(0.4)
        seen = [(ob, op) for ob, op, _ in fc.requests]
        ids = {int(o["id"]): "foot", int(f["id"]): "firefox", int(m["id"]): "mpv"}
        got = [(ids.get(ob, ob), op) for ob, op in seen]
        for label, want in (("activate", ("foot", 4)), ("close", ("firefox", 5)),
                            ("set_maximized", ("mpv", 0)), ("unset_minimized", ("mpv", 3)),
                            ("set_fullscreen", ("mpv", 8))):
            check(f"{label} sends the right opcode", want in got, got if want not in got else "")
        act = next(b for _, op, b in fc.requests if op == 4)
        check("activate carries the seat", struct.unpack("<I", act)[0] == fc.seat_id)
        fs = next(b for _, op, b in fc.requests if op == 8)
        check("set_fullscreen passes a null output", struct.unpack("<I", fs)[0] == 0)
        fc.shutdown()
        wt.invalidate()

        print("\n=== ext_foreign_toplevel_list_v1 (list only) ===")
        fc, wt = start(run_dir, "wl1", protocol="ext", version=1)
        check("protocol detected", wt.protocol_name() == "ext", wt.protocol_name())
        check("reports itself uncontrollable", not wt.controllable())
        listed = wt.list_windows()
        check("still lists windows", len(listed) == 3, len(listed))
        check("captures the stable identifier", all("identifier" in w for w in listed))
        try:
            wt.close(listed[0]["id"])
            check("control is refused", False)
        except wt.ToplevelError as exc:
            check("control is refused with a reason", "not control" in str(exc))
        fc.shutdown()
        wt.invalidate()

        print("\n=== version 1, and no wl_seat ===")
        fc, wt = start(run_dir, "wl2", version=1, with_seat=False)
        wid = wt.list_windows()[0]["id"]
        try:
            wt.set_state(wid, "fullscreen")
            check("v1 refuses fullscreen", False)
        except wt.ToplevelError as exc:
            check("v1 refuses fullscreen", "fullscreen" in str(exc))
        try:
            wt.activate(wid)
            check("refuses activate with no seat", False)
        except wt.ToplevelError as exc:
            check("refuses activate with no seat", "seat" in str(exc))
        wt.set_state(wid, "maximize")
        check("maximize still works on v1", True)
        fc.shutdown()
        wt.invalidate()

        print("\n=== compositor without the protocol ===")
        fc, wt = start(run_dir, "wl3", protocol="none", windows=[])
        check("available() is False", not wt.available())
        fc.shutdown()
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {', '.join(FAILURES)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
