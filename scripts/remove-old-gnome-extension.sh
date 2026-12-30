#!/usr/bin/env bash
# Remove the GNOME helper under the ID it had up to version 1.7.0. Safe to run
# again: it does nothing once the old copy is gone.
set -euo pipefail

OLD_UUID="claude-computer-use@anthropic.com"
OLD_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$OLD_UUID"

# Take the old ID out of both extension lists, leaving every other entry alone.
if command -v gsettings >/dev/null 2>&1; then
    for key in enabled-extensions disabled-extensions; do
        current="$(gsettings get org.gnome.shell "$key" 2>/dev/null)" || continue
        case "$current" in *"'$OLD_UUID'"*) ;; *) continue ;; esac
        updated="$(python3 -c '
import ast, sys
items = ast.literal_eval(sys.argv[1])
print([i for i in items if i != sys.argv[2]])
' "$current" "$OLD_UUID")"
        gsettings set org.gnome.shell "$key" "$updated"
    done
fi

if [ -d "$OLD_DIR" ]; then
    rm -rf -- "$OLD_DIR"
    echo "Removed the old helper, $OLD_UUID."
fi
