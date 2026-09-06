#!/usr/bin/env bash
# Grant a user access to /dev/uinput so the extension can inject input without
# a helper daemon. Run with sudo, or with pkexec when there is no terminal.
#
# Usage: install-uinput-rule.sh [user]
set -euo pipefail

RULE=/etc/udev/rules.d/60-claude-computer-use-uinput.rules

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo $0" >&2
    exit 1
fi

# Who to grant access to. Under sudo that is SUDO_USER; under pkexec there is
# no such variable and USER has already been changed to root, so the caller's
# uid is read from PKEXEC_UID instead. Getting this wrong silently adds root
# to the input group and leaves the real user without access.
TARGET_USER="${1:-}"
if [ -z "$TARGET_USER" ]; then
    TARGET_USER="${SUDO_USER:-}"
fi
if [ -z "$TARGET_USER" ] && [ -n "${PKEXEC_UID:-}" ]; then
    TARGET_USER="$(getent passwd "$PKEXEC_UID" | cut -d: -f1)"
fi
if [ -z "$TARGET_USER" ]; then
    TARGET_USER="${USER:-$(id -un)}"
fi

if [ "$TARGET_USER" = root ]; then
    echo "Refusing to configure /dev/uinput access for root." >&2
    echo "Pass the desktop user: $0 <user>" >&2
    exit 1
fi

if ! id "$TARGET_USER" >/dev/null 2>&1; then
    echo "No such user: $TARGET_USER" >&2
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
