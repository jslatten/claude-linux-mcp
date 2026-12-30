#!/usr/bin/env bash
# Install the GNOME Shell helper extension that enables window management.
set -euo pipefail

UUID="linux-computer-use@jslatten.github.io"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../gnome-extension" && pwd)"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$UUID"

if ! command -v gnome-shell >/dev/null 2>&1; then
    echo "gnome-shell was not found. This helper is only needed on GNOME." >&2
    exit 1
fi

SHELL_MAJOR="$(gnome-shell --version | sed -E 's/[^0-9]*([0-9]+).*/\1/')"
if [ "$SHELL_MAJOR" -lt 45 ]; then
    echo "This extension requires GNOME Shell 45 or newer (found $SHELL_MAJOR)." >&2
    echo "On older GNOME, window management falls back to X11 tools only." >&2
    exit 1
fi

echo "Installing $UUID to $DEST"
mkdir -p "$DEST"
cp "$SRC/metadata.json" "$SRC/extension.js" "$DEST/"
bash "$(dirname "${BASH_SOURCE[0]}")/remove-old-gnome-extension.sh"

echo "Files installed."
echo

if gnome-extensions enable "$UUID" 2>/dev/null; then
    echo "Extension enabled and active."
    exit 0
fi

# A freshly installed extension is invisible to the running Shell until it
# rescans, which on Wayland only happens on login. This is expected, not a
# failure.
if [ "${XDG_SESSION_TYPE:-}" = "wayland" ]; then
    cat <<EOF
GNOME Shell only scans for new extensions at login, and cannot be restarted
in place on Wayland. Log out and log back in, then run:

    gnome-extensions enable $UUID
    gnome-extensions info $UUID

The second command should report State: ACTIVE. Window management tools will
start working at that point; everything else already works.
EOF
else
    cat <<EOF
Restart GNOME Shell with Alt+F2, then 'r', then Enter. Then run:

    gnome-extensions enable $UUID
EOF
fi
