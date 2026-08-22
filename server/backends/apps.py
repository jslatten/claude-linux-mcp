"""Desktop application discovery and launching via XDG desktop entries."""

from __future__ import annotations

import configparser
import functools
import os
import re
import shlex
import subprocess

from platform_detect import has


class AppError(RuntimeError):
    pass


def _data_dirs() -> list[str]:
    home = os.path.expanduser("~")
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    raw = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    dirs = [data_home, *raw.split(":")]
    # Flatpak and Snap install outside the classic search path on some distros.
    dirs += [
        "/var/lib/flatpak/exports/share",
        os.path.join(data_home, "flatpak", "exports", "share"),
        "/var/lib/snapd/desktop",
    ]
    seen, result = set(), []
    for d in dirs:
        path = os.path.join(d, "applications")
        if path not in seen and os.path.isdir(path):
            seen.add(path)
            result.append(path)
    return result


@functools.lru_cache(maxsize=1)
def _scan() -> list[dict]:
    apps: dict[str, dict] = {}
    for directory in _data_dirs():
        for root, _dirs, files in os.walk(directory):
            for filename in files:
                if not filename.endswith(".desktop"):
                    continue
                path = os.path.join(root, filename)
                entry = _parse(path)
                # Earlier directories win: user overrides beat system entries.
                if entry and entry["id"] not in apps:
                    apps[entry["id"]] = entry
    return sorted(apps.values(), key=lambda a: a["name"].lower())


def _parse(path: str) -> dict | None:
    parser = configparser.RawConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error):
        return None
    if not parser.has_section("Desktop Entry"):
        return None

    section = parser["Desktop Entry"]
    if section.get("Type", "Application") != "Application":
        return None
    if section.get("NoDisplay", "false").lower() == "true":
        return None
    if section.get("Hidden", "false").lower() == "true":
        return None

    name = section.get("Name")
    if not name:
        return None

    return {
        "id": os.path.basename(path)[: -len(".desktop")],
        "name": name,
        "comment": section.get("Comment", ""),
        "exec": section.get("Exec", ""),
        "categories": [c for c in section.get("Categories", "").split(";") if c],
        "terminal": section.get("Terminal", "false").lower() == "true",
        "path": path,
    }


def list_apps(query: str | None = None, limit: int = 100) -> list[dict]:
    apps = _scan()
    if query:
        needle = query.lower()
        scored = []
        for app in apps:
            haystack = f"{app['name']} {app['id']} {app['comment']}".lower()
            if needle not in haystack:
                continue
            # Rank exact and prefix name matches above incidental mentions.
            if app["name"].lower() == needle:
                rank = 0
            elif app["name"].lower().startswith(needle):
                rank = 1
            elif needle in app["name"].lower():
                rank = 2
            else:
                rank = 3
            scored.append((rank, app["name"].lower(), app))
        apps = [a for _r, _n, a in sorted(scored, key=lambda t: (t[0], t[1]))]
    return [
        {k: v for k, v in app.items() if k != "path"}
        for app in apps[:limit]
    ]


def _binary(app: dict) -> str:
    """The executable name from a desktop entry's Exec line."""
    exec_line = app.get("exec", "")
    if not exec_line:
        return ""
    try:
        parts = shlex.split(exec_line)
    except ValueError:
        parts = exec_line.split()
    for part in parts:
        # Some entries wrap the real command: `env VAR=1 /usr/bin/app`.
        if part == "env" or "=" in part:
            continue
        return os.path.basename(part)
    return ""


def resolve(identifier: str) -> dict:
    """Find an app by desktop id, name, or executable, preferring exact matches."""
    apps = _scan()
    lowered = identifier.lower()
    for app in apps:
        if app["id"].lower() == lowered:
            return app
    for app in apps:
        if app["name"].lower() == lowered:
            return app
    # The command name is what a caller is most likely to already know, and it
    # matches neither the id nor the display name for most GNOME/KDE apps
    # (gnome-calculator vs org.gnome.Calculator vs "Calculator").
    binary_matches = [a for a in apps if _binary(a).lower() == lowered]
    if binary_matches:
        return binary_matches[0]
    matches = [
        a for a in apps
        if lowered in a["name"].lower() or lowered in a["id"].lower()
        or lowered in _binary(a).lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise AppError(
            f"No application matching {identifier!r}. "
            "Use list_applications to see what is installed."
        )
    names = ", ".join(f"{m['name']} ({m['id']})" for m in matches[:8])
    raise AppError(f"{identifier!r} is ambiguous. Candidates: {names}")


def launch(identifier: str, args: list[str] | None = None) -> str:
    app = resolve(identifier)
    args = args or []

    # gtk-launch and `gio launch` hand off to the session so the app is not a
    # child of this server and survives the extension restarting.
    if has("gtk-launch"):
        cmd = ["gtk-launch", app["id"], *args]
    elif has("gio"):
        cmd = ["gio", "launch", app["path"], *args]
    else:
        cmd = _exec_command(app, args)

    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise AppError(f"Failed to launch {app['name']}: {exc}") from exc
    return f"Launched {app['name']} ({app['id']})"


def _exec_command(app: dict, args: list[str]) -> list[str]:
    """Expand a desktop entry Exec line into an argv list."""
    exec_line = app.get("exec", "")
    if not exec_line:
        raise AppError(f"{app['name']} has no Exec line to run.")
    # Strip XDG field codes; %f/%u are replaced by caller-supplied args.
    exec_line = re.sub(r"%[fFuU]", " ".join(shlex.quote(a) for a in args), exec_line)
    exec_line = re.sub(r"%[a-zA-Z]", "", exec_line)
    try:
        return shlex.split(exec_line)
    except ValueError as exc:
        raise AppError(f"Malformed Exec line for {app['name']}: {exc}") from exc


def open_uri(uri: str) -> str:
    """Open a URL or file path with the user's default handler."""
    if has("xdg-open"):
        cmd = ["xdg-open", uri]
    elif has("gio"):
        cmd = ["gio", "open", uri]
    else:
        raise AppError("Neither xdg-open nor gio is available.")
    subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    return f"Opened {uri}"


def refresh() -> None:
    _scan.cache_clear()
