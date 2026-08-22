#!/usr/bin/env bash
# Grant the current user access to /dev/uinput so the extension can inject
# input without a helper daemon. Run with sudo.
set -euo pipefail

RULE=/etc/udev/rules.d/60-claude-computer-use-uinput.rules
TARGET_USER="${SUDO_USER:-$USER}"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo $0" >&2
    exit 1
fi

echo "Configuring /dev/uinput access for user: $TARGET_USER"

# Ensure the module is present now and on every boot.
modprobe uinput || true
if [ ! -f /etc/modules-load.d/uinput.conf ]; then
    echo uinput > /etc/modules-load.d/uinput.conf
    echo "Enabled the uinput module at boot."
fi

if ! getent group input >/dev/null; then
    groupadd input
fi

if ! id -nG "$TARGET_USER" | tr ' ' '\n' | grep -qx input; then
    usermod -aG input "$TARGET_USER"
    echo "Added $TARGET_USER to the 'input' group."
    NEED_RELOGIN=1
fi

cat > "$RULE" <<'EOF'
# Allow members of the "input" group to create virtual input devices.
KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
EOF
echo "Wrote $RULE"

udevadm control --reload-rules
udevadm trigger --name-match=uinput || true

echo
if [ -n "${NEED_RELOGIN:-}" ]; then
    echo "Log out and back in for the new group membership to take effect."
else
    echo "Done. Verify with:"
    echo "    python3 -c \"import os; os.close(os.open('/dev/uinput', os.O_WRONLY)); print('ok')\""
fi
