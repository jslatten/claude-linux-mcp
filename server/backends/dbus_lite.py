"""A very small D-Bus client, implemented directly on the session bus socket.

Only what this extension needs: connect, authenticate, call methods, and
receive method calls other peers make back to us. That last part is the reason
this exists at all - KWin scripts cannot return a value, so the only way to get
data out of one is to have it call D-Bus *into* us, which means being a
D-Bus peer rather than shelling out to gdbus.

Python ships no D-Bus binding, and the alternative was a compiled dependency
(kdotool) that upstream publishes for x86_64 only. See kwin.py for the caller.

Reference: https://dbus.freedesktop.org/doc/dbus-specification.html
"""

from __future__ import annotations

import os
import select
import socket
import struct

# Message types.
METHOD_CALL = 1
METHOD_RETURN = 2
ERROR = 3
SIGNAL = 4

# Header field codes.
_PATH = 1
_INTERFACE = 2
_MEMBER = 3
_ERROR_NAME = 4
_REPLY_SERIAL = 5
_DESTINATION = 6
_SENDER = 7
_SIGNATURE = 8

_LITTLE = ord("l")
_BIG = ord("B")

#: Alignment in bytes for each basic type code.
_ALIGN = {
    "y": 1, "b": 4, "n": 2, "q": 2, "i": 4, "u": 4, "x": 8, "t": 8,
    "d": 8, "s": 4, "o": 4, "g": 1, "a": 4, "(": 8, "{": 8, "v": 1, "h": 4,
}


class DBusError(Exception):
    """A transport failure, or an ERROR message returned by a peer."""


# --------------------------------------------------------------- signatures


def _split_signature(sig: str) -> list[str]:
    """Split a signature into its complete top-level type strings."""
    out, i = [], 0
    while i < len(sig):
        start, code = i, sig[i]
        if code == "a":
            # Skip any number of nested array markers, then one complete type.
            while i < len(sig) and sig[i] == "a":
                i += 1
            i = _end_of_type(sig, i)
        elif code in "({":
            i = _end_of_type(sig, i)
        else:
            i += 1
        out.append(sig[start:i])
    return out


def _end_of_type(sig: str, i: int) -> int:
    """Index just past the complete type starting at i."""
    code = sig[i]
    if code == "a":
        i += 1
        return _end_of_type(sig, i)
    if code in "({":
        closing = ")" if code == "(" else "}"
        depth, i = 0, i
        while i < len(sig):
            if sig[i] in "({":
                depth += 1
            elif sig[i] in ")}":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        raise DBusError(f"unterminated container in signature {sig!r}")
    return i + 1


# --------------------------------------------------------------- marshalling


class _Writer:
    """Appends values to a buffer, honouring D-Bus alignment.

    Alignment is relative to the start of the message, so the buffer must
    always be the whole message under construction.
    """

    def __init__(self, endian: str = "<") -> None:
        self.buf = bytearray()
        self.e = endian

    def pad(self, n: int) -> None:
        self.buf += b"\0" * (-len(self.buf) % n)

    def basic(self, code: str, value) -> None:
        self.pad(_ALIGN[code])
        if code == "y":
            self.buf += struct.pack("B", value & 0xFF)
        elif code == "b":
            self.buf += struct.pack(self.e + "I", 1 if value else 0)
        elif code == "n":
            self.buf += struct.pack(self.e + "h", value)
        elif code == "q":
            self.buf += struct.pack(self.e + "H", value)
        elif code == "i":
            self.buf += struct.pack(self.e + "i", value)
        elif code in ("u", "h"):
            self.buf += struct.pack(self.e + "I", value)
        elif code == "x":
            self.buf += struct.pack(self.e + "q", value)
        elif code == "t":
            self.buf += struct.pack(self.e + "Q", value)
        elif code == "d":
            self.buf += struct.pack(self.e + "d", value)
        elif code in ("s", "o"):
            raw = str(value).encode("utf-8")
            self.buf += struct.pack(self.e + "I", len(raw)) + raw + b"\0"
        elif code == "g":
            raw = str(value).encode("ascii")
            self.buf += struct.pack("B", len(raw)) + raw + b"\0"
        else:
            raise DBusError(f"cannot marshal type {code!r}")

    def write(self, sig: str, value) -> None:
        code = sig[0]
        if code in "ybnqiuxtdsogh":
            self.basic(code, value)
        elif code == "v":
            # A variant carries its own signature. (signature, value) pairs
            # keep this explicit rather than guessing from Python types.
            vsig, vval = value
            self.basic("g", vsig)
            self.write(vsig, vval)
        elif code == "a":
            self._array(sig[1:], value)
        elif code == "(":
            self.pad(8)
            for part, item in zip(_split_signature(sig[1:-1]), value):
                self.write(part, item)
        elif code == "{":
            self.pad(8)
            parts = _split_signature(sig[1:-1])
            for part, item in zip(parts, value):
                self.write(part, item)
        else:
            raise DBusError(f"cannot marshal signature {sig!r}")

    def _array(self, elem_sig: str, items) -> None:
        self.pad(4)
        length_at = len(self.buf)
        self.buf += b"\0\0\0\0"
        self.pad(_ALIGN[elem_sig[0]])
        start = len(self.buf)
        for item in items:
            self.write(elem_sig, item)
        size = len(self.buf) - start
        self.buf[length_at:length_at + 4] = struct.pack(self.e + "I", size)


class _Reader:
    def __init__(self, data: bytes, endian: str = "<", base: int = 0) -> None:
        self.d = data
        self.i = 0
        self.e = endian
        self.base = base  # offset of data[0] within the whole message

    def pad(self, n: int) -> None:
        self.i += -(self.base + self.i) % n

    def read(self, sig: str):
        code = sig[0]
        if code == "y":
            self.pad(1)
            v = self.d[self.i]
            self.i += 1
            return v
        if code in "bniuxtdqh":
            fmt = {"b": "I", "n": "h", "q": "H", "i": "i", "u": "I",
                   "h": "I", "x": "q", "t": "Q", "d": "d"}[code]
            self.pad(_ALIGN[code])
            size = struct.calcsize(fmt)
            v = struct.unpack_from(self.e + fmt, self.d, self.i)[0]
            self.i += size
            return bool(v) if code == "b" else v
        if code in ("s", "o"):
            self.pad(4)
            n = struct.unpack_from(self.e + "I", self.d, self.i)[0]
            self.i += 4
            v = self.d[self.i:self.i + n].decode("utf-8", "replace")
            self.i += n + 1
            return v
        if code == "g":
            n = self.d[self.i]
            self.i += 1
            v = self.d[self.i:self.i + n].decode("ascii", "replace")
            self.i += n + 1
            return v
        if code == "v":
            vsig = self.read("g")
            return self.read(vsig)
        if code == "a":
            self.pad(4)
            size = struct.unpack_from(self.e + "I", self.d, self.i)[0]
            self.i += 4
            elem = sig[1:]
            self.pad(_ALIGN[elem[0]])
            end = self.i + size
            items = []
            while self.i < end:
                items.append(self.read(elem))
            return items
        if code in "({":
            self.pad(8)
            return [self.read(p) for p in _split_signature(sig[1:-1])]
        raise DBusError(f"cannot unmarshal signature {sig!r}")


class Message:
    __slots__ = ("type", "flags", "serial", "path", "interface", "member",
                 "error_name", "reply_serial", "destination", "sender",
                 "signature", "body")

    def __init__(self) -> None:
        self.type = 0
        self.flags = 0
        self.serial = 0
        self.path = self.interface = self.member = None
        self.error_name = self.destination = self.sender = None
        self.reply_serial = None
        self.signature = ""
        self.body = []

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (f"<Message type={self.type} member={self.member!r} "
                f"sig={self.signature!r} body={self.body!r}>")


# ---------------------------------------------------------------- connection


class Bus:
    """A session-bus connection."""

    def __init__(self, address: str | None = None, timeout: float = 10.0):
        self.timeout = timeout
        self._serial = 0
        self.unique_name: str | None = None
        self._buf = b""
        self._pending: list[Message] = []
        self.sock = self._connect(address or _session_address())
        self._authenticate()
        self.unique_name = self.call(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "Hello",
        )[0]

    # -- setup ----------------------------------------------------------

    @staticmethod
    def _connect(address: str) -> socket.socket:
        # An address is a semicolon-separated list of candidates.
        last = None
        for candidate in address.split(";"):
            candidate = candidate.strip()
            if not candidate.startswith("unix:"):
                continue
            path = None
            for part in candidate[len("unix:"):].split(","):
                key, _, value = part.partition("=")
                if key == "path":
                    path = value
                elif key == "abstract":
                    path = "\0" + value
            if not path:
                continue
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(path)
                return sock
            except OSError as exc:
                last = exc
                sock.close()
        raise DBusError(f"could not connect to the session bus at {address!r}: {last}")

    def _authenticate(self) -> None:
        # EXTERNAL: the kernel already told the bus our uid over the socket,
        # so the "credential" is just our uid in hex.
        uid = str(os.getuid()).encode("ascii").hex().upper()
        self.sock.sendall(b"\0AUTH EXTERNAL " + uid.encode("ascii") + b"\r\n")
        reply = self._read_line()
        if not reply.startswith("OK"):
            # Some buses want an empty EXTERNAL credential instead.
            self.sock.sendall(b"AUTH EXTERNAL\r\n")
            reply = self._read_line()
            if not reply.startswith("OK"):
                raise DBusError(f"authentication was refused: {reply!r}")
        self.sock.sendall(b"BEGIN\r\n")

    def _read_line(self) -> str:
        line = b""
        while not line.endswith(b"\r\n"):
            chunk = self.sock.recv(1)
            if not chunk:
                raise DBusError("the bus closed the connection during authentication")
            line += chunk
        return line[:-2].decode("utf-8", "replace")

    # -- sending --------------------------------------------------------

    def _next_serial(self) -> int:
        self._serial += 1
        return self._serial

    def send(self, msg: Message) -> int:
        serial = msg.serial or self._next_serial()
        w = _Writer("<")
        w.buf += struct.pack("<BBBB", _LITTLE, msg.type, msg.flags, 1)
        body_len_at = len(w.buf)
        w.buf += struct.pack("<II", 0, serial)

        fields = []
        if msg.path is not None:
            fields.append([_PATH, ("o", msg.path)])
        if msg.interface is not None:
            fields.append([_INTERFACE, ("s", msg.interface)])
        if msg.member is not None:
            fields.append([_MEMBER, ("s", msg.member)])
        if msg.error_name is not None:
            fields.append([_ERROR_NAME, ("s", msg.error_name)])
        if msg.reply_serial is not None:
            fields.append([_REPLY_SERIAL, ("u", msg.reply_serial)])
        if msg.destination is not None:
            fields.append([_DESTINATION, ("s", msg.destination)])
        if msg.signature:
            fields.append([_SIGNATURE, ("g", msg.signature)])
        w.write("a(yv)", fields)

        w.pad(8)
        body_start = len(w.buf)
        for part, value in zip(_split_signature(msg.signature), msg.body):
            w.write(part, value)
        body_len = len(w.buf) - body_start
        w.buf[body_len_at:body_len_at + 4] = struct.pack("<I", body_len)

        self.sock.sendall(bytes(w.buf))
        return serial

    # -- receiving ------------------------------------------------------

    def _fill(self, deadline: float) -> None:
        import time
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DBusError("timed out waiting for a D-Bus reply")
        if not select.select([self.sock], [], [], remaining)[0]:
            raise DBusError("timed out waiting for a D-Bus reply")
        chunk = self.sock.recv(65536)
        if not chunk:
            raise DBusError("the bus closed the connection")
        self._buf += chunk

    def _parse_one(self) -> Message | None:
        if len(self._buf) < 16:
            return None
        endian = "<" if self._buf[0] == _LITTLE else ">"
        _, mtype, flags, _ = struct.unpack_from(endian + "BBBB", self._buf, 0)
        body_len, serial, fields_len = struct.unpack_from(endian + "III", self._buf, 4)
        fields_end = 16 + fields_len
        body_start = fields_end + (-fields_end % 8)
        total = body_start + body_len
        if len(self._buf) < total:
            return None

        raw, self._buf = self._buf[:total], self._buf[total:]

        msg = Message()
        msg.type, msg.flags, msg.serial = mtype, flags, serial

        reader = _Reader(raw[16:fields_end], endian, base=16)
        while reader.i < len(reader.d):
            reader.pad(8)
            if reader.i >= len(reader.d):
                break
            code = reader.read("y")
            value = reader.read("v")
            if code == _PATH:
                msg.path = value
            elif code == _INTERFACE:
                msg.interface = value
            elif code == _MEMBER:
                msg.member = value
            elif code == _ERROR_NAME:
                msg.error_name = value
            elif code == _REPLY_SERIAL:
                msg.reply_serial = value
            elif code == _DESTINATION:
                msg.destination = value
            elif code == _SENDER:
                msg.sender = value
            elif code == _SIGNATURE:
                msg.signature = value

        if msg.signature:
            body_reader = _Reader(raw[body_start:], endian, base=0)
            msg.body = [body_reader.read(p)
                        for p in _split_signature(msg.signature)]
        return msg

    def receive(self, deadline: float) -> Message:
        """Read the next message, blocking until deadline."""
        while True:
            msg = self._parse_one()
            if msg is not None:
                return msg
            self._fill(deadline)

    def call(self, destination: str, path: str, interface: str, member: str,
             signature: str = "", body: list | None = None,
             timeout: float | None = None) -> list:
        """Make a method call and return the reply body."""
        import time

        msg = Message()
        msg.type = METHOD_CALL
        msg.destination = destination
        msg.path = path
        msg.interface = interface or None
        msg.member = member
        msg.signature = signature
        msg.body = body or []
        serial = self.send(msg)

        deadline = time.monotonic() + (timeout if timeout is not None else self.timeout)
        while True:
            reply = self.receive(deadline)
            if reply.reply_serial != serial:
                # Anything else - a signal, or a call aimed at us - is kept
                # for the caller to drain later.
                self._pending.append(reply)
                continue
            if reply.type == ERROR:
                detail = reply.body[0] if reply.body else ""
                raise DBusError(f"{reply.error_name}: {detail}")
            return reply.body

    def take_pending(self) -> list[Message]:
        """Messages received while waiting for replies to our own calls."""
        out, self._pending = self._pending, []
        return out

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def _session_address() -> str:
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if address:
        return address
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return f"unix:path={os.path.join(runtime, 'bus')}"
    raise DBusError(
        "DBUS_SESSION_BUS_ADDRESS is not set and XDG_RUNTIME_DIR is unknown"
    )
