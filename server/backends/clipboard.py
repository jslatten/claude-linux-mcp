"""Clipboard access across Wayland (wl-clipboard) and X11 (xclip/xsel)."""

from __future__ import annotations

import subprocess
import tempfile

from platform_detect import WAYLAND, has, session_type


class ClipboardError(RuntimeError):
    pass


def _readers() -> list[list[str]]:
    readers = []
    if session_type() == WAYLAND and has("wl-paste"):
        readers.append(["wl-paste", "--no-newline"])
    if has("xclip"):
        readers.append(["xclip", "-selection", "clipboard", "-o"])
    if has("xsel"):
        readers.append(["xsel", "--clipboard", "--output"])
    if has("wl-paste"):
        readers.append(["wl-paste", "--no-newline"])
    return readers


def _writers() -> list[list[str]]:
    writers = []
    if session_type() == WAYLAND and has("wl-copy"):
        writers.append(["wl-copy"])
    if has("xclip"):
        writers.append(["xclip", "-selection", "clipboard", "-i"])
    if has("xsel"):
        writers.append(["xsel", "--clipboard", "--input"])
    if has("wl-copy"):
        writers.append(["wl-copy"])
    return writers


def read() -> str:
    errors = []
    for cmd in _readers():
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{cmd[0]}: {exc}")
            continue
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", "replace")
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        # An empty clipboard is not an error worth escalating.
        if "Nothing is copied" in stderr or not stderr:
            return ""
        errors.append(f"{cmd[0]}: {stderr}")
    raise ClipboardError(_missing_tools_message(errors))


def write(text: str) -> None:
    errors = []
    for cmd in _writers():
        # wl-copy and xclip fork a daemon that owns the selection for as long
        # as it is offered, and that daemon inherits whatever we hand it. A
        # captured stderr is a pipe that therefore never reaches EOF, so
        # subprocess.run blocks until its own timeout even though the write
        # succeeded. A regular file has no such problem: run() only has to
        # wait for the parent to exit.
        with tempfile.TemporaryFile() as stderr:
            try:
                proc = subprocess.run(
                    cmd, input=text.encode("utf-8"),
                    stdout=subprocess.DEVNULL, stderr=stderr, timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"{cmd[0]}: {exc}")
                continue
            if proc.returncode == 0:
                return
            stderr.seek(0)
            detail = stderr.read().decode("utf-8", "replace").strip()
        errors.append(f"{cmd[0]}: {detail}")
    raise ClipboardError(_missing_tools_message(errors))


def _missing_tools_message(errors: list[str]) -> str:
    lines = ["Clipboard access failed."]
    if errors:
        lines.extend(f"  - {e}" for e in errors)
    else:
        lines.append("No clipboard tool is installed.")
    if session_type() == WAYLAND:
        lines.append("Install one with: sudo apt install wl-clipboard")
    else:
        lines.append("Install one with: sudo apt install xclip")
    return "\n".join(lines)
