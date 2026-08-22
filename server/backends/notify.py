"""Desktop notifications via the freedesktop notification spec."""

from __future__ import annotations

from platform_detect import has, run

URGENCIES = ("low", "normal", "critical")


class NotifyError(RuntimeError):
    pass


def send(summary: str, body: str = "", urgency: str = "normal",
         icon: str = "", timeout_ms: int = 5000) -> str:
    if urgency not in URGENCIES:
        raise NotifyError(f"urgency must be one of: {', '.join(URGENCIES)}")

    if has("notify-send"):
        cmd = ["notify-send", "-u", urgency, "-t", str(timeout_ms), "-a", "Claude"]
        if icon:
            cmd += ["-i", icon]
        cmd += [summary, body]
        proc = run(cmd, timeout=10)
        if proc.returncode == 0:
            return f"Notification sent: {summary}"

    if has("gdbus"):
        proc = run([
            "gdbus", "call", "--session",
            "--dest", "org.freedesktop.Notifications",
            "--object-path", "/org/freedesktop/Notifications",
            "--method", "org.freedesktop.Notifications.Notify",
            "Claude", "0", icon, summary, body, "[]", "{}", str(timeout_ms),
        ], timeout=10)
        if proc.returncode == 0:
            return f"Notification sent: {summary}"
        raise NotifyError(proc.stderr.decode("utf-8", "replace").strip())

    raise NotifyError(
        "No notification backend found. Install libnotify-bin: "
        "sudo apt install libnotify-bin"
    )
