#!/usr/bin/env bash
# Install the GNOME helper extension from this checkout and load it into the
# running GNOME Shell without logging out.
#
#   scripts/reload-gnome-extension.sh            install, then reload
#   scripts/reload-gnome-extension.sh --no-install   reload what is installed
#
# The helper (version 6 or newer) reloads itself through its own D-Bus method:
# it imports its installed extension.js again and swaps the new code in, the
# way an extension developer does by hand in Looking Glass. An older helper
# cannot, so the first time the script copies a one-line Looking Glass command
# to the clipboard and tells you where to paste it; every run after that is
# hands-off.
set -euo pipefail

UUID="linux-computer-use@jslatten.github.io"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$UUID"
DBUS=(--session --dest org.gnome.Shell --object-path /io/github/jslatten/LinuxComputerUse)
IFACE=io.github.jslatten.LinuxComputerUse

if [ "${1:-}" != "--no-install" ]; then
    mkdir -p "$DEST"
    cp "$ROOT/gnome-extension/metadata.json" "$ROOT/gnome-extension/extension.js" "$DEST/"
    bash "$ROOT/scripts/remove-old-gnome-extension.sh"
    echo "Installed version $(grep -o '"version": *[0-9]*' "$DEST/metadata.json" | grep -o '[0-9]*$') to $DEST"
fi
WANT="$(grep -o '"version": *[0-9]*' "$DEST/metadata.json" | grep -o '[0-9]*$')"

info() {
    gdbus call "${DBUS[@]}" --method "$IFACE.HelperInfo" 2>/dev/null \
        | sed -E "s/^\('(.*)',\)$/\1/"
}

methods="$(gdbus introspect "${DBUS[@]}" 2>/dev/null || true)"
if [ -z "$methods" ] || ! grep -q "ListWindows" <<<"$methods"; then
    echo "The helper is not running in this session (not enabled, or installed" >&2
    echo "for the first time). Enable it and log out and back in once:" >&2
    echo "    gnome-extensions enable $UUID" >&2
    exit 1
fi

if grep -q "Reload(" <<<"$methods"; then
    before="$(info)"
    gdbus call "${DBUS[@]}" --method "$IFACE.Reload" >/dev/null
    for _ in $(seq 50); do
        sleep 0.1
        now="$(info || true)"
        if [ -n "$now" ] && [ "$now" != "$before" ]; then
            echo "Reloaded: $now"
            exit 0
        fi
    done
    echo "The reload did not take effect. GNOME Shell's log says:" >&2
    journalctl --user -b --since "-1 min" --no-pager 2>/dev/null \
        | grep "claude-cu-reload" | tail -3 >&2 || true
    exit 1
fi

# An older helper: one manual step through Looking Glass.
PAYLOAD="$ROOT/scripts/lg-reload.js"
copied=no
if command -v wl-copy >/dev/null 2>&1 && [ "${XDG_SESSION_TYPE:-}" = "wayland" ]; then
    wl-copy < "$PAYLOAD" 2>/dev/null && copied=yes
elif command -v xclip >/dev/null 2>&1; then
    xclip -selection clipboard < "$PAYLOAD" 2>/dev/null && copied=yes
fi
cat <<MSG
The running helper is too old to reload itself, so this one time it has to be
done in Looking Glass (after this, the script does it on its own):

  1. Press Alt+F2, type  lg  and press Enter.
  2. In the Evaluator tab, paste with Ctrl+V and press Enter.
     ("r(N) = undefined" is normal - the reload runs right after.)
  3. Press Escape to close Looking Glass.
MSG
if [ "$copied" = yes ]; then
    echo "The command is already on your clipboard."
else
    echo "Paste the contents of $PAYLOAD (it is one line)."
fi
echo
echo "Then check with:  $0 --no-install   (it should report version $WANT)"
