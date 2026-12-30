#!/usr/bin/env bash
# One-command setup for Linux Computer Use.
#
# Provisions everything the MCP server needs on GNOME and KDE Plasma, on x86_64
# and aarch64: helper packages, /dev/uinput access, and the GNOME Shell helper
# extension. KDE needs nothing installed - the server drives KWin's scripting
# engine over D-Bus. Safe to re-run; each step is idempotent and skipped when
# already satisfied.
#
# Anything that cannot be completed non-interactively (a sudo password, a log
# out and back in) is collected and printed as a short list at the end rather
# than failing the run.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

UUID="linux-computer-use@jslatten.github.io"

# Everything this script provisions lives here, outside the bundle, so that
# reinstalling or upgrading the .mcpb does not discard it.
STATE_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/linux-computer-use"
PRIVATE_BIN="$STATE_DIR/bin"

# ------------------------------------------------------------------- options

ASSUME_YES=0
USE_SUDO=1
GUI_SUDO=0
DRY_RUN=0
FORCE=0
DO_PACKAGES=1
DO_UINPUT=1
DO_GNOME=1
DO_KDE=1

usage() {
    cat <<EOF
Usage: scripts/setup.sh [options]

  -y, --yes             Never prompt; assume yes.
      --no-sudo         Never ask for root. Steps needing root are printed
                        as commands for you to run instead.
      --gui-sudo        Obtain root through pkexec, which asks the desktop's
                        polkit agent for a password. Used when the MCP server
                        runs this script: it has no terminal, so sudo could
                        never prompt.
      --dry-run         Show what would happen and change nothing.
      --force           Reinstall components that already look fine.
      --skip-packages   Do not touch the distro package manager.
      --skip-uinput     Do not configure /dev/uinput access.
      --skip-gnome      Do not install the GNOME Shell helper extension.
      --skip-kde        Skip the KDE step entirely.
  -h, --help            This message.

EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        -y|--yes)          ASSUME_YES=1 ;;
        --no-sudo)         USE_SUDO=0 ;;
        --gui-sudo)        GUI_SUDO=1 ;;
        --dry-run)         DRY_RUN=1 ;;
        --force)           FORCE=1 ;;
        --skip-packages)   DO_PACKAGES=0 ;;
        --skip-uinput)     DO_UINPUT=0 ;;
        --skip-gnome)      DO_GNOME=0 ;;
        --skip-kde)        DO_KDE=0 ;;
        -h|--help)         usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

# ------------------------------------------------------------------- output

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    B=$'\033[1m'; DIM=$'\033[2m'; GRN=$'\033[32m'; YEL=$'\033[33m'
    RED=$'\033[31m'; RST=$'\033[0m'
else
    B=""; DIM=""; GRN=""; YEL=""; RED=""; RST=""
fi

#: Collected manual follow-ups, printed as the final summary.
PENDING=()
CHANGED=0

step() { printf '\n%s==>%s %s%s%s\n' "$B" "$RST" "$B" "$1" "$RST"; }
info() { printf '    %s\n' "$1"; }
ok()   { printf '    %sok%s   %s\n' "$GRN" "$RST" "$1"; }
skip() { printf '    %s--%s   %s\n' "$DIM" "$RST" "$1"; }
warn() { printf '    %swarn%s %s\n' "$YEL" "$RST" "$1"; }
fail() { printf '    %sfail%s %s\n' "$RED" "$RST" "$1"; }
die()  { printf '\n%serror:%s %s\n' "$RED" "$RST" "$1" >&2; exit 1; }
pend() { PENDING+=("$1"); }
note_change() { CHANGED=1; }

confirm() {
    [ "$ASSUME_YES" = 1 ] && return 0
    [ -t 0 ] || return 1
    local reply
    read -r -p "    $1 [Y/n] " reply </dev/tty || return 1
    [[ -z "$reply" || "$reply" =~ ^[Yy] ]]
}

run() {
    if [ "$DRY_RUN" = 1 ]; then
        printf '    %swould run:%s %s\n' "$DIM" "$RST" "$*"
        return 0
    fi
    "$@"
}

have() { command -v "$1" >/dev/null 2>&1; }

# ------------------------------------------------------------------ detection

ARCH="$(uname -m)"
case "$ARCH" in
    amd64)  ARCH="x86_64" ;;
    arm64)  ARCH="aarch64" ;;
esac

DISTRO_ID=""; DISTRO_LIKE=""; DISTRO_NAME="$(uname -s)"
if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    DISTRO_ID="${ID:-}"; DISTRO_LIKE="${ID_LIKE:-}"; DISTRO_NAME="${PRETTY_NAME:-$ID}"
fi

# Package-manager family, which is what actually determines package names.
FAMILY="unknown"
case " $DISTRO_ID $DISTRO_LIKE " in
    *" debian "*|*" ubuntu "*)              FAMILY="debian" ;;
    *" fedora "*|*" rhel "*|*" centos "*)   FAMILY="fedora" ;;
    *" arch "*|*" archlinux "*)             FAMILY="arch" ;;
    *" suse "*|*" opensuse "*)              FAMILY="suse" ;;
    *" alpine "*)                           FAMILY="alpine" ;;
esac
if [ "$FAMILY" = unknown ]; then
    # ID_LIKE is frequently missing on derivatives; fall back to what is installed.
    if   have apt-get; then FAMILY="debian"
    elif have dnf || have yum; then FAMILY="fedora"
    elif have pacman; then FAMILY="arch"
    elif have zypper; then FAMILY="suse"
    elif have apk;    then FAMILY="alpine"
    fi
fi

SESSION_TYPE="${XDG_SESSION_TYPE:-}"
if [ -z "$SESSION_TYPE" ]; then
    if   [ -n "${WAYLAND_DISPLAY:-}" ]; then SESSION_TYPE="wayland"
    elif [ -n "${DISPLAY:-}" ];         then SESSION_TYPE="x11"
    else SESSION_TYPE="unknown"
    fi
fi

# Which desktops to provision for. A machine can have both installed, and the
# session running right now is not necessarily the only one the user logs into,
# so provision for every desktop that is present rather than only the current
# one. The server picks the right backend at runtime.
HAS_GNOME=0
HAS_KDE=0
have gnome-shell && HAS_GNOME=1
{ have kwin_wayland || have kwin_x11 || have plasmashell; } && HAS_KDE=1

CURRENT_DE="other"
case "$(printf '%s %s %s' "${XDG_CURRENT_DESKTOP:-}" "${XDG_SESSION_DESKTOP:-}" "${DESKTOP_SESSION:-}" | tr '[:upper:]' '[:lower:]')" in
    *gnome*|*unity*|*cinnamon*) CURRENT_DE="gnome" ;;
    *kde*|*plasma*)             CURRENT_DE="kde" ;;
    *sway*|*hyprland*|*river*|*wayfire*|*niri*) CURRENT_DE="wlroots" ;;
esac

step "Detected system"
info "distro     $DISTRO_NAME  (package family: $FAMILY)"
info "arch       $ARCH"
info "session    $CURRENT_DE / $SESSION_TYPE"
info "desktops   $( [ "$HAS_GNOME" = 1 ] && printf 'GNOME '; [ "$HAS_KDE" = 1 ] && printf 'KDE '; [ "$HAS_GNOME$HAS_KDE" = 00 ] && printf 'neither GNOME nor KDE detected')"
info "state dir  $STATE_DIR"

[ "$DRY_RUN" = 1 ] && info "${DIM}dry run: nothing will be changed${RST}"

# ---------------------------------------------------------------------- sudo

# How to become root. pkexec is preferred under --gui-sudo because it puts the
# password prompt on the desktop; sudo can only read one from a terminal, and
# the MCP server that drives this script has none.
SUDO=""
if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
elif [ "$USE_SUDO" = 1 ]; then
    if [ "$GUI_SUDO" = 1 ] && have pkexec; then
        SUDO="pkexec"
    elif have sudo && { [ "$GUI_SUDO" != 1 ] || [ -t 0 ]; }; then
        # Under --gui-sudo, sudo is only useful if there is a terminal to read
        # a password from; otherwise it would hang or fail on every step.
        SUDO="sudo"
    elif have pkexec; then
        SUDO="pkexec"
    fi
fi

if [ "$SUDO" = "pkexec" ] && [ -z "${WAYLAND_DISPLAY:-}${DISPLAY:-}" ]; then
    # With no session there is nothing for the polkit agent to draw on, and
    # pkexec would fail after a long wait rather than immediately.
    SUDO=""
fi

#: Run a command as root, or record it for the user when we cannot.
#:
#: A refused password dialog is not an error to abort on - it is a decision,
#: and the command belongs in the summary so the user can run it later.
as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        run "$@"
    elif [ -n "$SUDO" ]; then
        if run "$SUDO" "$@"; then
            return 0
        fi
        warn "$SUDO failed or was declined: $*"
        pend "run as root: $*"
        return 1
    else
        pend "run as root: $*"
        warn "needs root, deferred: $*"
        return 1
    fi
}

# ------------------------------------------------------------------ packages

# Installing goes through scripts/install-packages.sh, which runs as root and
# handles the per-family command, the index refresh, and tolerating a package
# name that does not exist on this release. Keeping it in one root command
# matters under pkexec, where every separate command is another password
# dialog.
pkg_install_all() {
    local script="$ROOT/scripts/install-packages.sh"
    if [ ! -f "$script" ]; then
        warn "scripts/install-packages.sh is missing"
        pend "install packages: $*"
        return 1
    fi
    [ -x "$script" ] || chmod +x "$script" 2>/dev/null || true
    as_root "$script" "$FAMILY" "$@"
}

#: Map a logical dependency to this distro's package name. Empty means the
#: dependency is already covered by the base system here.
pkg_name() {
    local want="$1"
    case "$FAMILY:$want" in
        debian:clipboard) echo wl-clipboard ;;   fedora:clipboard) echo wl-clipboard ;;
        arch:clipboard)   echo wl-clipboard ;;   suse:clipboard)   echo wl-clipboard ;;
        alpine:clipboard) echo wl-clipboard ;;

        debian:notify) echo libnotify-bin ;;     fedora:notify) echo libnotify ;;
        arch:notify)   echo libnotify ;;         suse:notify)   echo libnotify-tools ;;
        alpine:notify) echo libnotify ;;

        debian:gdbus) echo libglib2.0-bin ;;     fedora:gdbus) echo glib2 ;;
        arch:gdbus)   echo glib2 ;;              suse:gdbus)   echo glib2-tools ;;
        alpine:gdbus) echo glib ;;

        debian:portal) echo xdg-desktop-portal ;; fedora:portal) echo xdg-desktop-portal ;;
        arch:portal)   echo xdg-desktop-portal ;; suse:portal)   echo xdg-desktop-portal ;;
        alpine:portal) echo xdg-desktop-portal ;;

        debian:portal-gnome) echo xdg-desktop-portal-gnome ;;
        fedora:portal-gnome) echo xdg-desktop-portal-gnome ;;
        arch:portal-gnome)   echo xdg-desktop-portal-gnome ;;
        suse:portal-gnome)   echo xdg-desktop-portal-gnome ;;
        alpine:portal-gnome) echo xdg-desktop-portal-gnome ;;

        debian:portal-kde) echo xdg-desktop-portal-kde ;;
        fedora:portal-kde) echo xdg-desktop-portal-kde ;;
        arch:portal-kde)   echo xdg-desktop-portal-kde ;;
        suse:portal-kde)   echo xdg-desktop-portal-kde ;;
        alpine:portal-kde) echo xdg-desktop-portal-kde ;;

        debian:pillow) echo python3-pil ;;       fedora:pillow) echo python3-pillow ;;
        arch:pillow)   echo python-pillow ;;     suse:pillow)   echo python3-Pillow ;;
        alpine:pillow) echo py3-pillow ;;

        debian:magick) echo imagemagick ;;       fedora:magick) echo ImageMagick ;;
        arch:magick)   echo imagemagick ;;       suse:magick)   echo ImageMagick ;;
        alpine:magick) echo imagemagick ;;

        # X11-only helpers
        debian:x11) echo "wmctrl xdotool maim x11-utils x11-xserver-utils" ;;
        fedora:x11) echo "wmctrl xdotool maim xprop xrandr" ;;
        arch:x11)   echo "wmctrl xdotool maim xorg-xprop xorg-xrandr" ;;
        suse:x11)   echo "wmctrl xdotool maim xprop xrandr" ;;
        alpine:x11) echo "wmctrl xdotool xprop xrandr" ;;
        *) echo "" ;;
    esac
}

#: A portal backend registers a .portal file; that marker is the same on every
#: distro, unlike the libexec path, which varies.
portal_backend_present() {
    local name="$1" dir
    for dir in /usr/share/xdg-desktop-portal/portals \
               /usr/local/share/xdg-desktop-portal/portals \
               "${XDG_DATA_HOME:-$HOME/.local/share}/xdg-desktop-portal/portals"; do
        [ -f "$dir/$name.portal" ] && return 0
    done
    return 1
}

portal_frontend_present() {
    local p
    for p in /usr/libexec/xdg-desktop-portal /usr/lib/xdg-desktop-portal \
             /usr/lib/*/libexec/xdg-desktop-portal; do
        [ -x "$p" ] && return 0
    done
    return 1
}

install_runtime_packages() {
    step "Runtime dependencies"

    if [ "$DO_PACKAGES" != 1 ]; then
        skip "package installation skipped (--skip-packages)"
        return 0
    fi
    if [ "$FAMILY" = unknown ]; then
        warn "unrecognised package manager; install these yourself if missing:"
        info "  wl-clipboard, libnotify (notify-send), glib2 (gdbus), xdg-desktop-portal"
        return 0
    fi

    # Only ask for what is actually missing, so a fully provisioned machine
    # needs no root at all.
    local wanted=() n
    have wl-copy      || wanted+=("$(pkg_name clipboard)")
    have notify-send  || wanted+=("$(pkg_name notify)")
    have gdbus        || wanted+=("$(pkg_name gdbus)")

    # Portals provide screen capture on Wayland; the DE-specific backend is the
    # part that actually matters.
    if [ "$SESSION_TYPE" = wayland ]; then
        portal_frontend_present || wanted+=("$(pkg_name portal)")
        if [ "$HAS_GNOME" = 1 ] && ! portal_backend_present gnome; then
            wanted+=("$(pkg_name portal-gnome)")
        fi
        if [ "$HAS_KDE" = 1 ] && ! portal_backend_present kde; then
            wanted+=("$(pkg_name portal-kde)")
        fi
    fi

    if [ "$SESSION_TYPE" = x11 ] || [ -n "${DISPLAY:-}" ]; then
        have wmctrl || wanted+=($(pkg_name x11))
    fi

    # Optional, for higher-quality screenshot cropping and downscaling.
    if ! python3 -c 'import PIL' >/dev/null 2>&1 && ! have magick && ! have convert; then
        wanted+=("$(pkg_name pillow)")
    fi

    local pkgs=()
    for n in "${wanted[@]}"; do [ -n "$n" ] && pkgs+=("$n"); done
    if [ ${#pkgs[@]} -eq 0 ]; then
        ok "all runtime helpers already present"
        return 0
    fi

    info "missing: ${pkgs[*]}"
    if [ "$SUDO" = "pkexec" ]; then
        info "a password dialog will appear - that prompt is this installation"
    fi
    if [ -z "$SUDO" ] && [ "$(id -u)" -ne 0 ]; then
        pend "install packages: ${pkgs[*]}"
        warn "no way to obtain root here; listed in the summary below"
        return 0
    fi
    if ! confirm "Install these with the system package manager?"; then
        pend "install packages: ${pkgs[*]}"
        skip "declined; listed in the summary below"
        return 0
    fi

    if pkg_install_all "${pkgs[@]}"; then
        note_change
        ok "runtime dependencies handled"
    else
        warn "some packages could not be installed; see the summary below"
    fi
}

# -------------------------------------------------------------------- uinput

setup_uinput() {
    step "Input access (/dev/uinput)"

    if [ "$DO_UINPUT" != 1 ]; then
        skip "skipped (--skip-uinput)"
        return 0
    fi

    if python3 -c "import os; os.close(os.open('/dev/uinput', os.O_WRONLY))" 2>/dev/null; then
        ok "/dev/uinput is already writable"
        [ "$FORCE" = 1 ] || return 0
    fi

    local rule_script="$ROOT/scripts/install-uinput-rule.sh"
    [ -x "$rule_script" ] || chmod +x "$rule_script" 2>/dev/null || true

    if [ -z "$SUDO" ] && [ "$(id -u)" -ne 0 ]; then
        pend "sudo $rule_script $(id -un)      # grant /dev/uinput access, then log out and back in"
        warn "needs root; listed in the summary below"
        return 0
    fi
    if ! confirm "Configure /dev/uinput access (udev rule + 'input' group)?"; then
        pend "sudo $rule_script $(id -un)"
        skip "declined; listed in the summary below"
        return 0
    fi

    # Name the user explicitly: pkexec runs the script as root with no record
    # of who asked, and the rule is useless if it lands on the wrong account.
    if as_root "$rule_script" "$(id -un)"; then
        note_change
        if ! python3 -c "import os; os.close(os.open('/dev/uinput', os.O_WRONLY))" 2>/dev/null; then
            pend "log out and back in - you were added to the 'input' group"
        fi
        ok "uinput configured"
    fi
}

# ----------------------------------------------------------- GNOME extension

#: Mark the helper as enabled so GNOME Shell loads it by itself at next login,
#: with no command for the user to remember afterwards.
#:
#: This edits org.gnome.shell enabled-extensions directly rather than calling
#: `gnome-extensions enable`. That command behaves differently depending on
#: whether the Shell is running: with no Shell it writes this same key, but
#: inside a live session it goes over D-Bus to a Shell that has not rescanned
#: since the files were copied, and can fail - leaving the extension installed
#: and never enabled. Writing the key works identically in both cases, and a
#: running Shell watches the key, so it also activates live where possible.
gnome_mark_enabled() {
    if ! have gsettings; then
        pend "add $UUID to 'gsettings get org.gnome.shell enabled-extensions'"
        warn "gsettings not found; cannot pre-enable the helper"
        return 0
    fi

    # Global kill switch, which overrides per-extension settings entirely.
    if [ "$(gsettings get org.gnome.shell disable-user-extensions 2>/dev/null)" = "true" ]; then
        warn "user extensions are disabled globally on this system"
        pend "enable GNOME user extensions: gsettings set org.gnome.shell disable-user-extensions false"
    fi

    # Append to the list rather than replacing it - this key holds every
    # extension the user has enabled, and clobbering it would silently turn
    # all the others off. An explicit entry in disabled-extensions also wins
    # over enabled-extensions, so it has to be cleared too.
    local result
    result="$(GS_UUID="$UUID" python3 - <<'PY' 2>/dev/null || true
import ast
import os
import subprocess

uuid = os.environ["GS_UUID"]
SCHEMA = "org.gnome.shell"


def read(key):
    out = subprocess.run(["gsettings", "get", SCHEMA, key],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return None
    raw = out.stdout.strip()
    if raw.startswith("@as "):      # typed empty array: @as []
        raw = raw[4:].strip()
    try:
        value = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return None
    return list(value) if isinstance(value, (list, tuple)) else None


def write(key, items):
    literal = "[" + ", ".join("'%s'" % i.replace("'", r"\'") for i in items) + "]"
    return subprocess.run(["gsettings", "set", SCHEMA, key, literal],
                          capture_output=True).returncode == 0


enabled = read("enabled-extensions")
if enabled is None:
    print("unreadable")
    raise SystemExit(0)

changed = []

if uuid not in enabled:
    if write("enabled-extensions", enabled + [uuid]):
        changed.append("enabled")
    else:
        print("failed")
        raise SystemExit(0)

disabled = read("disabled-extensions")
if disabled and uuid in disabled:
    if write("disabled-extensions", [i for i in disabled if i != uuid]):
        changed.append("undisabled")

print(",".join(changed) if changed else "already")
PY
)"

    case "$result" in
        *unreadable*|"")
            pend "after logging into GNOME, run: gnome-extensions enable $UUID"
            warn "could not read enabled-extensions; enable the helper by hand"
            ;;
        *failed*)
            pend "after logging into GNOME, run: gnome-extensions enable $UUID"
            warn "could not update enabled-extensions"
            ;;
        already)
            info "already marked enabled; it loads automatically at login"
            ;;
        *)
            note_change
            info "marked enabled; GNOME Shell loads it automatically at next login"
            ;;
    esac
}

setup_gnome() {
    step "GNOME Shell helper extension"

    if [ "$DO_GNOME" != 1 ]; then
        skip "skipped (--skip-gnome)"
        return 0
    fi
    if [ "$HAS_GNOME" != 1 ]; then
        skip "GNOME Shell is not installed; nothing to do"
        return 0
    fi

    local src="$ROOT/gnome-extension"
    if [ ! -f "$src/metadata.json" ]; then
        fail "gnome-extension/ is missing from $ROOT"
        return 0
    fi

    local major
    major="$(gnome-shell --version 2>/dev/null | sed -E 's/[^0-9]*([0-9]+).*/\1/')"
    if [ -n "$major" ] && [ "$major" -lt 45 ] 2>/dev/null; then
        warn "GNOME Shell $major is older than 45; the helper needs 45+."
        info "Window management will fall back to X11 tools on this desktop."
        return 0
    fi

    local dest="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$UUID"

    # An already-installed copy at the same version needs no work, but a stale
    # one must be replaced or the Shell keeps running the old code.
    local installed_ver="" bundled_ver=""
    bundled_ver="$(python3 -c 'import json;print(json.load(open("'"$src"'/metadata.json")).get("version",""))' 2>/dev/null || true)"
    if [ -f "$dest/metadata.json" ]; then
        installed_ver="$(python3 -c 'import json;print(json.load(open("'"$dest"'/metadata.json")).get("version",""))' 2>/dev/null || true)"
    fi

    if [ -n "$installed_ver" ] && [ "$installed_ver" = "$bundled_ver" ] && [ "$FORCE" != 1 ]; then
        ok "helper v$installed_ver already installed"
    else
        run mkdir -p "$dest"
        run cp "$src/metadata.json" "$src/extension.js" "$dest/"
        note_change
        if [ -n "$installed_ver" ]; then
            ok "helper upgraded v$installed_ver -> v$bundled_ver in $dest"
        else
            ok "helper v$bundled_ver installed to $dest"
        fi
    fi

    run bash "$ROOT/scripts/remove-old-gnome-extension.sh"

    if [ "$DRY_RUN" = 1 ]; then
        info "would add $UUID to org.gnome.shell enabled-extensions"
        return 0
    fi

    gnome_mark_enabled

    # Ask the running Shell whether the helper is actually answering. This is
    # the only check that distinguishes "files copied" from "working".
    local live=0
    if have gdbus && gdbus introspect --session --dest org.gnome.Shell \
            --object-path /io/github/jslatten/LinuxComputerUse >/dev/null 2>&1; then
        live=1
    fi

    if [ "$live" = 1 ] && [ "$installed_ver" = "$bundled_ver" ]; then
        ok "helper is loaded and responding on the session bus"
        return 0
    fi

    # GNOME Shell scans for extensions only at login and cannot restart in place
    # on Wayland, so a fresh install or an upgrade always waits for a re-login.
    # The helper is already marked enabled, so the only thing still missing is
    # a Shell that has scanned for it. Nothing to type after logging back in.
    if [ "$CURRENT_DE" != gnome ]; then
        info "it activates by itself the next time you log into a GNOME session"
    elif [ "$SESSION_TYPE" = x11 ]; then
        pend "restart GNOME Shell to load the helper: Alt+F2, type 'r', press Enter"
        info "on X11 you can restart the Shell in place instead of logging out"
    else
        pend "log out and back in - the GNOME helper then activates by itself"
        info "everything except window management works before that"
    fi
}







setup_kde() {
    step "KDE window control"

    if [ "$DO_KDE" != 1 ]; then
        skip "skipped (--skip-kde)"
        return 0
    fi
    if [ "$HAS_KDE" != 1 ]; then
        skip "KWin/Plasma is not installed; nothing to do"
        return 0
    fi

    # The server drives KWin's own scripting engine over D-Bus. No binary, no
    # compiler, and identical behaviour on every architecture.
    ok "built in - the server scripts KWin directly over D-Bus"
    info "nothing to install, on any architecture"
}


# --------------------------------------------------------------------- verify

verify() {
    step "Verification"

    if [ "$DRY_RUN" = 1 ]; then
        skip "skipped in dry-run mode"
        return 0
    fi

    if python3 -c "import os; os.close(os.open('/dev/uinput', os.O_WRONLY))" 2>/dev/null; then
        ok "input:     /dev/uinput is writable"
    else
        warn "input:     /dev/uinput is not writable yet"
    fi

    if have wl-copy || have xclip || have xsel; then
        ok "clipboard: available"
    else
        warn "clipboard: no wl-clipboard/xclip/xsel found"
    fi

    if [ "$HAS_GNOME" = 1 ]; then
        if have gdbus && gdbus introspect --session --dest org.gnome.Shell \
                --object-path /io/github/jslatten/LinuxComputerUse >/dev/null 2>&1; then
            ok "gnome:     helper extension is live"
        elif [ -f "${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$UUID/metadata.json" ]; then
            warn "gnome:     helper installed, waiting for a re-login"
        else
            warn "gnome:     helper not installed"
        fi
    fi

    if [ "$HAS_KDE" = 1 ]; then
        if [ "$CURRENT_DE" = kde ] && have gdbus \
           && gdbus call --session --dest org.freedesktop.DBus \
                --object-path /org/freedesktop/DBus \
                --method org.freedesktop.DBus.GetNameOwner org.kde.KWin \
                >/dev/null 2>&1; then
            ok "kde:       KWin is on the session bus (built-in backend)"
        else
            info "kde:       built-in KWin backend, verified when you log into Plasma"
        fi
    fi

    # Compositors that are neither GNOME nor KDE need nothing installed: the
    # server speaks the foreign-toplevel protocols itself.
    if [ "$SESSION_TYPE" = wayland ] && [ "$CURRENT_DE" != gnome ] \
       && [ "$CURRENT_DE" != kde ]; then
        ok "windows:   built-in foreign-toplevel support, nothing to install"
    fi

    # The real end-to-end check, when the server is present.
    if [ -f "$ROOT/scripts/selftest.py" ]; then
        info ""
        info "Run the full self-test when convenient:"
        info "    python3 $ROOT/scripts/selftest.py"
    fi
}

#: Record what is left over where the server can read it back, so the 'setup'
#: MCP tool can relay the same list without scraping this script's output.
write_pending_file() {
    [ "$DRY_RUN" = 1 ] && return 0
    mkdir -p "$STATE_DIR" 2>/dev/null || return 0
    local out="$STATE_DIR/pending.json"
    {
        printf '['
        local i=0 item
        for item in ${PENDING[@]+"${PENDING[@]}"}; do
            [ "$i" -gt 0 ] && printf ','
            # Escape for JSON: backslash, quote, and control characters.
            printf '"%s"' "$(printf '%s' "$item" | sed 's/\\/\\\\/g; s/"/\\"/g')"
            i=$((i + 1))
        done
        printf ']\n'
    } > "$out" 2>/dev/null || true
}

summary() {
    write_pending_file
    printf '\n%s%s%s\n' "$B" "────────────────────────────────────────────────────────" "$RST"
    if [ ${#PENDING[@]} -eq 0 ]; then
        printf '%s%sSetup complete.%s ' "$B" "$GRN" "$RST"
        if [ "$CHANGED" = 1 ]; then
            printf 'Nothing left to do by hand.\n'
        else
            printf 'Everything was already in place.\n'
        fi
        printf '\nInstall the extension with:  %sscripts/build.sh%s\n' "$B" "$RST"
        printf 'then drag dist/*.mcpb onto Claude Desktop.\n'
        return 0
    fi

    local plural="steps"
    [ "${#PENDING[@]}" -eq 1 ] && plural="step"
    printf '%s%sSetup finished, with %d %s left for you:%s\n\n' \
        "$B" "$YEL" "${#PENDING[@]}" "$plural" "$RST"
    local i=1 item
    for item in "${PENDING[@]}"; do
        printf '  %d. %s\n' "$i" "$item"
        i=$((i + 1))
    done
    printf '\nRe-run %sscripts/setup.sh%s afterwards to confirm.\n' "$B" "$RST"
}

# ----------------------------------------------------------------------- main

if [ "$HAS_GNOME" = 0 ] && [ "$HAS_KDE" = 0 ] && [ "$CURRENT_DE" = other ]; then
    warn "Neither GNOME nor KDE was detected. Runtime dependencies and input"
    warn "access will still be configured; sway and Hyprland need nothing else."
fi

install_runtime_packages
setup_uinput
setup_gnome
setup_kde
verify
summary
