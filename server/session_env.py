"""Recover the graphical session environment.

MCP hosts spawn their servers with a deliberately minimal environment. Claude
Desktop passes only HOME, USER, LOGNAME, SHELL, PATH and whatever the manifest
declares, so none of DISPLAY, WAYLAND_DISPLAY, XAUTHORITY, XDG_RUNTIME_DIR or
DBUS_SESSION_BUS_ADDRESS survive. Every backend here talks to the compositor,
the session bus or the X server, so all of them fail at once: session detection
reports "other/other", capture falls through to the X11 path and dies with
"unable to open X server ''", and launched applications have no display to open
on. Only /dev/uinput keeps working, because the kernel does not care about the
environment.

The session is still running; only the pointers to it are missing. This module
reconstructs them from three sources, preferring whichever one validates:

1. the user's systemd manager, which GNOME and KDE populate through
   `systemctl --user import-environment`;
2. the environment of a process that belongs to the graphical session, read
   out of /proc;
3. well-known filesystem locations - /run/user/<uid>/bus, the Wayland socket,
   the display manager's X cookie.

Every imported value is validated before it is used, because a stale value is
worse than a missing one. A previous login leaves behind both processes and
Xauthority files whose cookies the current X server rejects; copying one of
those in produces "Authorization required, but no authorization protocol
specified", which looks like a permissions problem and is really a staleness
problem. X cookies are therefore checked against the running server with a
real (if minimal) X11 connection handshake rather than trusted on sight.
"""

from __future__ import annotations

import glob
import os
import socket
import struct
import subprocess

#: Variables worth importing. Anything outside this list is left alone, so a
#: donor process cannot smuggle in a PATH or a locale.
IMPORTABLE = (
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_DESKTOP",
    "DESKTOP_SESSION",
    "XDG_SESSION_CLASS",
    "XDG_DATA_DIRS",
    "XDG_CONFIG_DIRS",
    "XDG_MENU_PREFIX",
    "XDG_SEAT",
    "XDG_VTNR",
    "KDE_FULL_SESSION",
    "KDE_SESSION_VERSION",
    "SWAYSOCK",
    "HYPRLAND_INSTANCE_SIGNATURE",
    "I3SOCK",
    "NIRI_SOCKET",
    # Resolved last, and only after DISPLAY is known.
    "XAUTHORITY",
)

#: Donor processes in descending order of trustworthiness. Compositors and
#: session leaders define the session; the services below them are started by
#: it and inherit from it. Matching is by prefix because /proc/<pid>/comm is
#: truncated to 15 characters.
PREFERRED_DONORS = (
    "gnome-shell", "kwin_wayland", "kwin_x11", "plasmashell", "mutter",
    "sway", "Hyprland", "river", "wayfire", "niri", "labwc", "weston",
    "gnome-session-binary", "xfce4-session", "mate-session",
    "cinnamon-session", "lxqt-session", "budgie-daemon", "i3", "openbox",
    "Xwayland", "Xorg",
    "xdg-desktop-portal", "gsd-media-keys", "gsd-xsettings", "ibus-daemon",
    "dconf-service", "gvfsd", "pipewire", "wireplumber", "gnome-keyring-d",
)

_report: dict | None = None


# ------------------------------------------------------------------ validation


def _valid_runtime_dir(value: str, _env: dict) -> bool:
    return os.path.isdir(value)


def _valid_dbus(value: str, _env: dict) -> bool:
    if value.startswith("unix:path="):
        path = value[len("unix:path="):].split(",", 1)[0]
        return os.path.exists(path)
    # Abstract sockets and TCP addresses cannot be stat'd; take them on trust.
    return bool(value)


def _valid_wayland(value: str, env: dict) -> bool:
    if os.path.isabs(value):
        return os.path.exists(value)
    runtime = env.get("XDG_RUNTIME_DIR")
    return bool(runtime) and os.path.exists(os.path.join(runtime, value))


def _display_socket(value: str) -> str | None:
    """The Unix socket for a local DISPLAY, or None if it is remote."""
    host, sep, number = value.rpartition(":")
    if not sep or (host and host != "unix"):
        return None  # a TCP display; nothing local to check
    return f"/tmp/.X11-unix/X{number.split('.', 1)[0]}"


def _valid_display(value: str, _env: dict) -> bool:
    path = _display_socket(value)
    if path is None:
        return bool(value)
    return os.path.exists(path) or _x_connect(value) is not None


def _valid_nonempty(value: str, _env: dict) -> bool:
    return bool(value.strip())


VALIDATORS = {
    "XDG_RUNTIME_DIR": _valid_runtime_dir,
    "DBUS_SESSION_BUS_ADDRESS": _valid_dbus,
    "WAYLAND_DISPLAY": _valid_wayland,
    "DISPLAY": _valid_display,
}


# ------------------------------------------------------------- X11 cookie test


def _x_connect(display: str) -> socket.socket | None:
    """Open a socket to a local X server, trying the abstract name too."""
    path = _display_socket(display)
    if path is None:
        return None
    for name in (path, "\0" + path):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(3)
        try:
            sock.connect(name)
            return sock
        except OSError:
            sock.close()
    return None


def _xauth_entries(path: str) -> list[tuple[bytes, bytes]]:
    """Parse an Xauthority file into (auth name, auth data) pairs."""
    try:
        with open(path, "rb") as fh:
            blob = fh.read()
    except OSError:
        return []

    entries, offset = [], 0
    while offset + 2 <= len(blob):
        offset += 2  # family
        fields = []
        for _ in range(4):  # address, display number, auth name, auth data
            if offset + 2 > len(blob):
                return entries
            length = struct.unpack_from(">H", blob, offset)[0]
            offset += 2
            fields.append(blob[offset:offset + length])
            offset += length
        entries.append((fields[2], fields[3]))
    return entries


def _x_server_accepts(display: str, name: bytes, data: bytes) -> bool:
    """Perform an X11 connection setup and report whether it was accepted.

    This is the only way to tell a live cookie from a stale one: both are
    well-formed files of the right shape, and only the server knows which one
    it currently honours.
    """
    sock = _x_connect(display)
    if sock is None:
        return False
    try:
        pad = lambda blob: blob + b"\0" * (-len(blob) % 4)  # noqa: E731
        request = (
            struct.pack("<BBHHHH", 0x6C, 0, 11, 0, len(name), len(data))
            + b"\0\0" + pad(name) + pad(data)
        )
        sock.sendall(request)
        reply = sock.recv(8)
    except OSError:
        return False
    finally:
        sock.close()
    return len(reply) >= 1 and reply[0] == 1  # 1 = Success, 0 = Failed


def _xauthority_works(path: str, display: str) -> bool:
    if not path or not os.path.exists(path):
        return False
    return any(
        _x_server_accepts(display, name, data)
        for name, data in _xauth_entries(path)
    )


def _cookie_candidates(runtime_dir: str | None, home: str) -> list[str]:
    """Well-known cookie locations, newest first within each pattern."""
    patterns = []
    if runtime_dir:
        patterns += [
            os.path.join(runtime_dir, ".mutter-Xwaylandauth.*"),  # GNOME
            os.path.join(runtime_dir, "xauth_*"),                 # SDDM
            os.path.join(runtime_dir, "gdm", "Xauthority"),       # GDM
            os.path.join(runtime_dir, "*Xwaylandauth*"),          # other
        ]
    patterns += [
        os.path.join(home, ".Xauthority"),
        "/var/lib/lightdm/.Xauthority",
    ]

    found: list[str] = []
    for pattern in patterns:
        matches = [p for p in glob.glob(pattern) if os.path.isfile(p)]
        matches.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        found += [p for p in matches if p not in found]
    return found


# ----------------------------------------------------------------- env sources


def _parse_environ(raw: bytes) -> dict:
    env = {}
    for chunk in raw.split(b"\0"):
        key, sep, value = chunk.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _donor_rank(comm: str) -> int:
    for index, name in enumerate(PREFERRED_DONORS):
        if name.startswith(comm) or comm.startswith(name):
            return index
    return len(PREFERRED_DONORS)


def _start_time(pid_dir: str) -> int:
    """Process start time in clock ticks, used to prefer the newest session."""
    try:
        with open(f"{pid_dir}/stat") as fh:
            stat = fh.read()
        return int(stat[stat.rfind(")") + 2:].split()[19])
    except (OSError, IndexError, ValueError):
        return 0


def _proc_sources(uid: int, self_pid: int) -> list[tuple[str, dict]]:
    """This user's processes that know about a display, best donor first."""
    candidates = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []

    for entry in entries:
        if not entry.isdigit() or int(entry) == self_pid:
            continue
        pid_dir = f"/proc/{entry}"
        try:
            if os.stat(pid_dir).st_uid != uid:
                continue
            with open(f"{pid_dir}/comm") as fh:
                comm = fh.read().strip()
            with open(f"{pid_dir}/environ", "rb") as fh:
                env = _parse_environ(fh.read())
        except (OSError, ValueError):
            continue  # exited mid-scan, or not ours to read

        if not any(env.get(k) for k in ("WAYLAND_DISPLAY", "DISPLAY")):
            continue
        candidates.append((_donor_rank(comm), -_start_time(pid_dir), comm, entry, env))

    candidates.sort(key=lambda c: c[:2])
    return [(f"{comm}[{pid}]", env) for _, _, comm, pid, env in candidates]


def _systemd_source() -> tuple[str, dict] | None:
    """The user manager's environment block, which GNOME and KDE import into."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None

    env = {}
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        key, sep, value = line.partition("=")
        if not sep or not key.isidentifier():
            continue  # a continuation line from a multi-line value
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        env[key] = value
    return ("systemd --user", env) if env else None


# ------------------------------------------------------------------- bootstrap


def _resolve_xauthority(display: str, sources: list[tuple[str, dict]],
                        runtime_dir: str | None, home: str) -> tuple[str, str] | None:
    """Find a cookie file the running X server actually accepts."""
    tried: list[str] = []

    current = os.environ.get("XAUTHORITY")
    ordered: list[tuple[str, str]] = []
    if current:
        ordered.append(("inherited", current))
    ordered += [
        (label, env["XAUTHORITY"])
        for label, env in sources if env.get("XAUTHORITY")
    ]
    ordered += [("well-known", p) for p in _cookie_candidates(runtime_dir, home)]

    for label, path in ordered:
        if path in tried:
            continue
        tried.append(path)
        if _xauthority_works(path, display):
            return path, label
    return None


def bootstrap(force: bool = False) -> dict:
    """Fill in missing session variables. Safe to call more than once."""
    global _report
    if _report is not None and not force:
        return _report

    # A forced re-run sees its own earlier work already in os.environ. Carry
    # the previous attribution forward, or a refresh would report everything
    # as inherited from the host and hide what this module actually supplied.
    previous = (_report or {}).get("imported", {})
    report: dict = {"imported": {}, "kept": [], "warnings": []}
    _report = report

    def note_valid(name: str) -> None:
        prior = previous.get(name)
        if prior and prior[0] == os.environ.get(name):
            report["imported"][name] = prior
        elif name not in report["imported"]:
            report["kept"].append(name)

    if os.environ.get("LCU_NO_ENV_BOOTSTRAP", "").strip().lower() in ("1", "true", "yes"):
        report["skipped"] = "disabled by LCU_NO_ENV_BOOTSTRAP"
        return report

    try:
        uid, self_pid = os.getuid(), os.getpid()
        home = os.environ.get("HOME") or os.path.expanduser("~")

        # Seed the two variables that have a canonical location, so that the
        # systemd probe below has a bus to talk to.
        if not _valid_runtime_dir(os.environ.get("XDG_RUNTIME_DIR", ""), os.environ):
            default = f"/run/user/{uid}"
            if os.path.isdir(default):
                os.environ["XDG_RUNTIME_DIR"] = default
                report["imported"]["XDG_RUNTIME_DIR"] = (default, "default path")
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")

        if not _valid_dbus(os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""), os.environ):
            bus = os.path.join(runtime_dir or f"/run/user/{uid}", "bus")
            if os.path.exists(bus):
                address = f"unix:path={bus}"
                os.environ["DBUS_SESSION_BUS_ADDRESS"] = address
                report["imported"]["DBUS_SESSION_BUS_ADDRESS"] = (address, "default path")

        sources: list[tuple[str, dict]] = []
        systemd = _systemd_source()
        if systemd:
            sources.append(systemd)
        sources += _proc_sources(uid, self_pid)
        report["sources"] = [label for label, _ in sources][:8]

        for name in IMPORTABLE:
            if name == "XAUTHORITY":
                continue  # needs a resolved DISPLAY; handled below
            validate = VALIDATORS.get(name, _valid_nonempty)
            current = os.environ.get(name, "")
            if current and validate(current, os.environ):
                note_valid(name)
                continue
            for label, env in sources:
                value = env.get(name, "")
                if value and validate(value, os.environ):
                    os.environ[name] = value
                    report["imported"][name] = (value, label)
                    break

        display = os.environ.get("DISPLAY", "")
        if display:
            resolved = _resolve_xauthority(display, sources, runtime_dir, home)
            if resolved:
                path, label = resolved
                if os.environ.get("XAUTHORITY") != path:
                    os.environ["XAUTHORITY"] = path
                    report["imported"]["XAUTHORITY"] = (path, label)
                else:
                    note_valid("XAUTHORITY")
            else:
                # Wayland sessions do not need X at all, so this is only worth
                # warning about when X is the way in.
                if os.environ.get("XDG_SESSION_TYPE") != "wayland":
                    report["warnings"].append(
                        f"No X cookie was accepted by {display}; X11 backends "
                        "will fail authorization."
                    )
                os.environ.pop("XAUTHORITY", None)

        if not os.environ.get("WAYLAND_DISPLAY") and not display:
            report["warnings"].append(
                "No display was found. Is a graphical session running as this user?"
            )
    except Exception as exc:  # noqa: BLE001 - never block startup
        report["warnings"].append(f"{type(exc).__name__}: {exc}")

    return report


def summary() -> dict:
    """A compact account of what the bootstrap did, for get_desktop_info."""
    report = bootstrap()
    return {
        "imported": {k: v[1] for k, v in report.get("imported", {}).items()},
        "inherited": sorted(report.get("kept", [])),
        "warnings": report.get("warnings", []),
        "display": os.environ.get("DISPLAY") or None,
        "wayland_display": os.environ.get("WAYLAND_DISPLAY") or None,
        "xauthority": os.environ.get("XAUTHORITY") or None,
    }
