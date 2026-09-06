#!/usr/bin/env bash
# Install the runtime helper packages, as root.
#
# Split out of setup.sh so that the whole set costs exactly one privilege
# prompt. setup.sh can be driven by pkexec when it is run from the MCP server,
# and pkexec raises a separate password dialog for every command it is handed -
# so installing five packages one at a time would mean five dialogs.
#
# Usage: install-packages.sh <package-family> <package>...
#
# Individual failures are tolerated: a package name that does not exist on a
# given release must not take the rest of the list down with it.
set -uo pipefail

FAMILY="${1:-unknown}"
shift || true
PKGS=("$@")

[ ${#PKGS[@]} -eq 0 ] && exit 0

if [ "$(id -u)" -ne 0 ]; then
    echo "install-packages.sh must run as root" >&2
    exit 1
fi

refresh() {
    case "$FAMILY" in
        debian) apt-get update -qq ;;
        suse)   zypper --non-interactive refresh ;;
        alpine) apk update ;;
        *)      return 0 ;;
    esac
}

install() {
    case "$FAMILY" in
        debian) DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$@" ;;
        fedora) if command -v dnf >/dev/null 2>&1; then dnf install -y "$@"; else yum install -y "$@"; fi ;;
        arch)   pacman -S --needed --noconfirm "$@" ;;
        suse)   zypper --non-interactive install -y "$@" ;;
        alpine) apk add "$@" ;;
        *)      echo "unknown package family: $FAMILY" >&2; return 1 ;;
    esac
}

case "$FAMILY" in
    debian|fedora|arch|suse|alpine) ;;
    *) echo "unknown package family: $FAMILY" >&2; exit 2 ;;
esac

refresh || echo "warning: could not refresh the package index" >&2

if install "${PKGS[@]}"; then
    echo "installed: ${PKGS[*]}"
    exit 0
fi

# The batch failed. Retry one at a time so a single unavailable name cannot
# block everything else, and report what did not make it.
FAILED=()
for p in "${PKGS[@]}"; do
    if install "$p" >/dev/null 2>&1; then
        echo "installed: $p"
    else
        echo "not available here: $p" >&2
        FAILED+=("$p")
    fi
done

[ ${#FAILED[@]} -eq ${#PKGS[@]} ] && exit 3
exit 0
