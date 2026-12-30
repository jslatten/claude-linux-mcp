# Linux Computer Use

An MCP extension that lets Claude see and control a Linux desktop — screenshots,
mouse, keyboard, windows, clipboard, and applications. It closes the gap left by
the existing Windows, macOS, and Android computer-use integrations.

Packaged as a `.mcpb` bundle, and equally usable as a plain stdio MCP server.

## Install as a plugin

In Claude Code, including local sessions in the desktop app's Code tab:

```bash
claude plugin marketplace add jslatten/claude-linux-mcp
claude plugin install linux-computer-use@jslatten
```

Auto-update is off by default for marketplaces like this one. To turn it on,
run `/plugin`, open **Marketplaces**, and select `jslatten`. Updates arrive
when the version number changes.

For the desktop app's Chat tab, install the `.mcpb` from the
[latest release](https://github.com/jslatten/claude-linux-mcp/releases/latest)
instead. Use one or the other, not both.

## What works where

| Capability | GNOME Wayland | KDE Wayland | wlroots (sway/Hyprland) | X11 |
|---|---|---|---|---|
| Screenshots | XDG portal | XDG portal / Spectacle | grim | maim / scrot / import / ffmpeg |
| Mouse & keyboard | uinput | uinput | uinput | uinput / xdotool |
| Window management | listing built in, control needs the helper extension | KWin scripting (built in) | swaymsg / hyprctl, else foreign-toplevel (built in) | wmctrl + xdotool |
| Clipboard | wl-clipboard | wl-clipboard | wl-clipboard | xclip / xsel |
| Apps, notifications | XDG desktop entries, libnotify | same | same | same |

### Why uinput

Input is injected through a virtual **absolute-positioning** device created
directly on `/dev/uinput`. This matters more than it sounds:

- It is compositor-independent — the kernel presents a real input device, so
  Wayland compositors accept it where they reject `xdotool` entirely.
- Absolute axes are immune to pointer acceleration. Tools that emulate absolute
  movement with relative deltas (including `ydotool`'s `--absolute` mode, whose
  own help text warns you to disable acceleration) drift; this does not.

On a 4480×1440 dual-monitor setup the bundled self-test measures a **1px**
positioning spread across the full desktop.

`ydotool` and `xdotool` remain available as fallbacks.

## Requirements

- Python 3.9+ (no third-party packages required)
- Write access to `/dev/uinput` for input control
- A handful of small helper tools, most of which are already installed on a
  typical desktop. `scripts/setup.sh` installs whatever is missing, for Debian,
  Fedora, Arch, openSUSE, and Alpine families. By hand:

```bash
# Ubuntu / Debian
sudo apt install wl-clipboard libnotify-bin

# X11 sessions additionally want:
sudo apt install wmctrl xdotool maim
```

Pillow and ImageMagick are both optional; either one enables cropping and
higher-quality downscaling, and the extension degrades gracefully without them.

## Install

```bash
scripts/setup.sh
```

That is the whole thing. It detects your distro, architecture, session, and
which desktops are installed, then provisions everything for **all** of them —
a machine with both GNOME and KDE gets both, so window management works
whichever one you log into.

Specifically it: installs missing helper packages through your package manager,
configures `/dev/uinput` access, and installs the GNOME Shell helper extension.
KDE needs nothing installed. It is idempotent, so re-running it is the fastest
way to check your setup.

Anything it cannot do for you — typing a sudo password, logging out and back in —
is collected into a numbered list at the end rather than aborting the run:

```
Setup finished, with 2 steps left for you:

  1. sudo /path/to/scripts/install-uinput-rule.sh
  2. log out and back in - the GNOME helper then activates by itself
```

Useful flags: `--dry-run` to see the plan, `-y` for unattended, `--no-sudo` to
never escalate, `--offline`, and `--force`. `--help` lists them all.

### Other Wayland compositors need nothing either

river, Wayfire, labwc, niri and COSMIC — and sway or Hyprland without their CLI
installed — are driven through `zwlr_foreign_toplevel_management_v1`, spoken
directly on the compositor socket in pure Python
(`server/backends/wayland_toplevel.py`). Listing, focus, close, minimise,
maximise and fullscreen all work. That protocol has no move or resize request,
so `move_resize` reports plainly that it is unavailable rather than failing
silently; where `swaymsg` or `hyprctl` is present those are preferred, since
they can move windows.

Compositors offering only the newer `ext_foreign_toplevel_list_v1` (which is
list-only by design) get window listing, and control reports why it cannot work.

### KDE needs nothing installed

Window management on KDE runs through KWin's own scripting engine, driven over
D-Bus from pure Python (`server/backends/kwin.py` and `dbus_lite.py`). There is
no binary to install, so x86_64 and aarch64 behave identically.

This replaces `kdotool`, which does the same thing in Rust. Upstream publishes
an x86_64 build only, so every other architecture had to compile it — pulling in
a Rust toolchain, `libdbus-1` headers, and a `rustup` fallback for distros whose
Rust predates edition 2024. None of that is needed any more, and `setup.sh` no
longer carries it. If a `kdotool` binary happens to be on `PATH`, the server
still falls back to it should KWin's scripting engine ever be unavailable.

Why scripting rather than a Wayland protocol: KWin advertises neither
`zwlr_foreign_toplevel_manager_v1` nor `ext_foreign_toplevel_list_v1` to
unprivileged clients — on Plasma 6.6 not one of the 65 globals it exposes offers
a window list. Its scripting engine is the only route an ordinary application
has. A KWin script cannot return a value, so it calls D-Bus back into the
server, which is why the server is a real D-Bus peer rather than a `gdbus`
caller.

Under fractional scaling KWin reports geometry in *logical* coordinates while
every coordinate the model uses is a framebuffer pixel. The backend converts
using one desktop-wide ratio, deliberately not each output's
`devicePixelRatio` — a Wayland desktop capture is composited at a single uniform
scale, so per-output conversion would place windows on the wrong monitor.

Everything the script provisions lives in
`~/.local/share/linux-computer-use/`, outside the bundle, so upgrading or
reinstalling the `.mcpb` does not discard it. The server adds that directory to
its own `PATH` at startup, because Claude Desktop launches the server with a
minimal environment in which `~/.local/bin` is not searched.

### Finishing setup from inside Claude

The `.mcpb` format has no post-install hook, so an extension cannot provision
itself at install time. The next best thing is built in: after installing the
bundle, ask Claude to **"check your setup"**. The `setup` tool reports every
component and, with `apply: true`, runs `scripts/setup.sh` — helper packages,
`/dev/uinput` access, and the GNOME Shell helper extension — then hands back
whatever is left for you to do.

You do not have to ask, either. Every tool that depends on one of those
components checks, when it fails, whether a missing dependency is the reason.
If it is, the failure comes back as an explanation instead: what is missing,
that Claude is about to install it, and — when the fix needs root — that a
password dialog is about to appear on your screen. Claude tells you before
running anything, and a desktop notification says the same thing, so an
unexpected polkit prompt is never the first you hear of it.

Root steps go through `pkexec` rather than `sudo`: the server has no terminal,
so `sudo` has nowhere to ask for a password, while `pkexec` hands the prompt to
your desktop's own authentication agent. Everything the whole run needs is
requested in a single prompt. Declining is a normal outcome — the commands come
back in `manual_steps` for you to run yourself. Turning off **Install missing
dependencies automatically** in the extension settings makes that the only
behaviour: Claude will report and explain, never install.

The GNOME helper extension needs no password, but GNOME Shell only loads new
extensions at login, so window management there starts working after you log
out and back in. Nothing to type afterwards.

Steps 1 and 2 below are what `setup.sh` automates; they are documented here for
anyone who would rather do it by hand.

### 1. Grant input access

```bash
sudo scripts/install-uinput-rule.sh
```

This loads the `uinput` module at boot, adds you to the `input` group, and
installs a udev rule. **Log out and back in** afterwards if it added you to a
new group.

Verify:

```bash
python3 -c "import os; os.close(os.open('/dev/uinput', os.O_WRONLY)); print('ok')"
```

### 2. Enable window management (GNOME Wayland only)

Mutter implements `ext_foreign_toplevel_list_v1`, so listing windows works out
of the box. That protocol carries no requests, though, and every other route is
closed: the Shell's `Eval` endpoint has been disabled since GNOME 41, and
`org.gnome.Shell.Introspect.GetWindows` is restricted to an allowlist of XDG
portals. Focusing, closing, changing state, and moving windows therefore need
the bundled helper extension, which provides a narrow D-Bus interface for
exactly those operations:

```bash
scripts/install-gnome-extension.sh
```

GNOME Shell only scans for new extensions at login and cannot restart in place
on Wayland, so **log out and back in**. Nothing needs to be run afterwards:
`setup.sh` has already added the helper to `org.gnome.shell enabled-extensions`,
so the Shell loads it by itself. To confirm:

```bash
gnome-extensions info linux-computer-use@jslatten.github.io   # should say State: ACTIVE
```

Everything except window management works without this step.

`setup.sh` writes that GSettings key directly instead of running
`gnome-extensions enable`, because that command behaves differently depending on
whether the Shell is running. With no Shell it writes the same key (and validates
nothing — it will happily enable a UUID that does not exist). Inside a live GNOME
session it goes over D-Bus to a Shell that has not rescanned since the files were
copied, and can fail there, leaving the extension installed but never enabled.
Writing the key works identically in both cases, and appends to the list rather
than replacing it, so your other extensions are untouched. An entry in
`disabled-extensions` overrides `enabled-extensions`, so that is cleared too.

**Upgrading from 1.7.0 or earlier:** the helper's ID changed from
`claude-computer-use@anthropic.com` to `linux-computer-use@jslatten.github.io`.
Run setup again (it removes the old copy), then log out and back in. Window
management is unavailable in between.

Upgrading the helper needs the same log out and back in. GNOME Shell caches
extension modules for the life of the session, `disable`/`enable` re-runs the
old code, and the `ReloadExtension` D-Bus method was removed upstream, so
replacing the files alone changes nothing until the next login.

KDE needs no equivalent step: window management is built in. sway and Hyprland
need nothing extra either.

### 3. Build and install the extension

```bash
scripts/build.sh
```

This produces `dist/linux-computer-use-<version>.mcpb`. Install it by dragging the
file onto Claude Desktop's **Settings → Extensions** pane.

To use it with Claude Code instead:

```bash
claude mcp add linux-computer-use -- python3 /path/to/server/main.py
```

> **Note on Claude Desktop for Linux:** Anthropic ships Claude Desktop for macOS
> and Windows. If you are running one of the community Linux builds, `.mcpb`
> installation works the same way. The server is a standard stdio MCP server, so
> it also runs under Claude Code or any other MCP client on Linux today.

## Verify the install

```bash
python3 scripts/selftest.py
```

This opens a test window, drives the real input stack against it, and checks
that clicks land on the right pixels and typed text arrives intact:

```
  PASS  input backend available - uinput
  PASS  capture full desktop - 4480x1440 via portal in 0.52s
  PASS  geometry matches capture - 4480x1440
  PASS  clicks land on target - 4/5 landed in-window, implied origin (1920, -1), spread 1px
  PASS  typed text arrives intact - 20 chars
```

Pass `--no-interactive` to skip the window and test only capture and detection.

The foreign-toplevel backend cannot be exercised on KDE, which offers no such
protocol, nor in its controllable form on GNOME, where Mutter answers only the
list-only `ext` variant. It has its own harness that stands up a socket speaking
the real Wayland wire protocol and drives the backend through it, so it runs
anywhere:

```bash
python3 scripts/test-wayland-toplevel.py
```

The messages a GNOME session gets when it can list windows but not control them
are likewise unreachable from KDE or X11. They have their own harness, which
stubs the desktop out and drives the four control tools directly:

```bash
python3 scripts/test-gnome-messaging.py
```

## Tools

| Tool | Purpose |
|---|---|
| `screenshot` | Capture the desktop, one monitor, or a region |
| `click` | Click at desktop coordinates, single/double/triple, any button; names the window it hit |
| `move_mouse` | Move the pointer without clicking |
| `drag` | Press, drag, and release between two points (`duration_ms`, `steps`; 120 ms by default) |
| `scroll` | Scroll in any direction, optionally over a target |
| `type_text` | Type literal text |
| `press_keys` | Key combinations like `ctrl+s`, `alt+Tab`, `ctrl+a Delete` |
| `get_desktop_info` | Geometry, monitors, session type, active backends |
| `setup` | Report install state and finish the parts that need no root |
| `list_windows` | Open windows with titles, apps, positions; filterable by `query` |
| `control_window` | Focus, close, move, resize, minimize, maximize, fullscreen |
| `clipboard` | Read and write the system clipboard |
| `list_applications` | Installed desktop applications, filterable by `query` |
| `launch_application` | Start an app, or open a file or URL |
| `notify` | Show a desktop notification |
| `wait` | Pause for a fixed time |
| `wait_for` | Wait on the machine until an element, dialog or text appears or goes, a window appears, disappears, or gains focus, or the screen settles or changes |
| `batch` | Run several actions in one call, with one screenshot at the end |
| `resume` | Continue after a pause caused by the user stepping in |
| `list_elements` | A window's controls from its accessibility tree, one line each |
| `click_element` | Press a control by name, in the background where it has an accessibility action |
| `type_element` | Put text into a field or editor without the keyboard (background) |
| `read_element_text` | Read a field, editor or label without a screenshot |
| `menu_select` | Run a menu command by path (`File > Save As`) in one call, in the background |
| `find_text` | Locate text on screen by OCR (for apps without an accessibility tree) |
| `read_screen_text` | Read the text of a window or region by OCR |

### Fewer round trips

Most of the time in a computer-use loop is spent waiting on the model, not
on the desktop. The server tries to make each call carry as much as it can:

- **State comes back with every action.** Input tools report which window has
  focus, whether that changed, any dialog or window that appeared or closed,
  and the focused element (`Focused element: entry "Name" = "value"`) -
  enough to confirm an action from text. The report is read once the
  application has settled: the wait ends as soon as a window opens or closes,
  or once the application has drawn nothing for 120 ms (the helper's
  compositor signal), so a dialog that opens 150 ms after a key is reported
  and a background press that the toolkit handles later is finished.
  `watch: {window?, name?, role?}` adds an element's text before and after
  (`Watched text: "98÷7" -> "14"`).
- **Images show what changed.** `screenshot_after` is `changed` (default for
  actions that name their window): the areas of that application that
  changed, cropped at 1:1 with their desktop offsets - separate areas for,
  say, a stroke on a canvas and a number in the status bar - or the text
  `No visible change`; the whole window when most of it changed. Also
  `window` (default otherwise), `region` (`screenshot_region`), `monitor`,
  `desktop`, `none`. A covered window is said to be covered instead of
  capturing whatever is on top of it.
- **Clicks cannot silently land on the wrong window.** `list_windows` reports a
  real `stack_index` (front first). With the v5 helper the compositor is asked
  which window a click at the point reaches (`WindowAt`, a stage pick - the
  same decision that routes the button press), right after raising and again
  just before the click; the stacking list is only the fallback. Click results
  name the window that was actually under the pointer (and what it covers),
  warn if focus then went somewhere else, and every
  click/move/drag/scroll/type/keys takes `window` (raise it first, refuse if it
  still is not on top) or `expect_window` (refuse unless it already is). A
  modal dialog over the target is called out. Refusals say nothing was clicked.
- **`batch`** runs a list of steps (`click`, `move`, `drag`, `path`,
  `pointer_down`, `pointer_up`, `scroll`, `type`, `keys`, `wait`, `wait_for`,
  `focus_window`, `click_element`, `type_element`, `read_element_text`,
  `menu_select`, `find_text`, `assert`, `if_window`) and stops at the first
  failure, reporting per-step time. `path {points, smooth?}` draws a line,
  curve or freehand stroke in one step (a spline through the points with
  `smooth`). `origin`, `origin_window` or `origin_element` (e.g. a canvas)
  makes every coordinate in the batch relative to that point. `assert
  {focused | window_exists | window_gone | dialog}` fails fast; `if_window
  {value, condition, then, else}` branches on a window being there. Repeated
  details (the window a click landed on, the window an element is in) are
  said once per batch.
- **`menu_select {window, path}`** runs `Image > Resize / Scale` through the
  accessibility tree with no pointer - Qt runs a closed menu's items
  directly; GTK 4 popover menus, whose items publish no names, are read by
  OCR within each item's bounds and then run through their action.
- **`wait_for`** has accessibility conditions that hold the moment the UI
  does: `element_exists` / `element_gone {window, name?, role?}`, `dialog
  {value?, window?}`, `text_equals` / `text_contains {window, name?, value}`.
- **`list_elements` / `click_element`** use the accessibility tree (AT-SPI) to
  list controls (one compact line each: `12 button "3" 3180,958 64x44`, with
  GTK's duplicate entries merged; `verbose` for JSON) and to activate one by
  name. A listing returns a token; `since: "<token>"` lists only what was
  added, removed or changed. Positions are corrected for a title bar the
  application draws above its own coordinates (Qt on GNOME: 38 px), so
  KolourPaint's palette cells are clicked where they are. In a table or
  list, where the accessibility action only selects a cell, `click_element`
  clicks it instead. Needs `python3-gi` and the AT-SPI bus; unsupported apps
  fall back to `find_text` (OCR, needs `tesseract`) or coordinates.
- **Dialogs inside windows are reported.** libadwaita draws "Save Changes?"
  inside the parent window, where the window list cannot see it; after each
  action the focused window's accessibility tree is checked and a result says
  `New dialog in <window>: "Save Changes?" - buttons: Cancel, Discard, Save`.
  The same look catches stale titles (GNOME Text Editor keeps a discarded
  draft's title; the header shows what is really there).
- **Short outputs.** `get_desktop_info` and `list_windows` return the fields
  that matter (about 70 and 200 tokens on one monitor); `verbose: true`
  returns everything. JSON is sent as raw UTF-8.
- **`wait_for screen_stable`** waits for a quiet period (`quiet_ms`, 150-2000,
  default 300), optionally scoped to a `window` or `region`. With the v4 helper
  it listens to the compositor's repaint signals instead of comparing
  screenshots, so `[3 moves, wait_for stable]` takes about 0.4 s.
- **`launch_application`** waits for a window and says what opened: which window
  is in front, whether it is a blank document or an existing file, and with
  `new_document: true` sends Ctrl+N if it was not blank.
- Unsaved changes show up as `unsaved: true` in `list_windows` (and
  `check_unsaved` looks inside the window for the editor's modified marker).
- Every screenshot reports how long capture and encoding took.

### Working without the user's mouse and keyboard

The agent can operate background windows while the user keeps working:

- `click_element` presses a control through its accessibility action without
  raising the window or touching focus; only `method: "mouse"` (or a control
  with no action) uses the real pointer.
- `type_element` inserts, appends or replaces text through AT-SPI
  EditableText - no keyboard focus needed - and fails with a clear message
  (rather than silently using the keyboard) when an element does not support
  it. `read_element_text` reads it back.
- Every result ends with `Input: ...`: `action (background)`,
  `editable-text (background)`, `pointer` or `keyboard`.

When the real pointer or keyboard is used, the helper shows a thin accent
border around that monitor, with a small "Claude is using the mouse and
keyboard" tab, until about 300 ms after the last event (no flicker between
steps or back-to-back calls; it takes itself down after 10 s if the server
goes away). After 2 s without input it goes up 50 ms before the first event.
Up to helper v6 the border was a monitor-sized blurred shadow that stalled
GNOME Shell - and every click's compositor checks behind it - for 250-550 ms
each time it appeared; v7 draws four plain strips and keeps them between
uses. It never takes input and is
hidden for every capture, so it never appears in screenshots.

### Stepping in

Use your own mouse or keyboard while the server is using them and it stops at
once, even in the middle of a drag or a sentence: held buttons and keys are
released, the remaining steps are dropped, and the result says `PAUSED at step
N`. Input is then refused until the agent calls `resume`, which it is told to
do only after asking you. `resume` returns the desktop as it is then, so it
plans again instead of replaying old coordinates.

- Background steps (`click_element`, `type_element`, `menu_select`) in a batch
  do not pause while you work in another window, only if you use the window
  they are working on.
- Nothing is watched between calls, so typing your answer does not pause it.
- The server cannot check that you were asked; that is up to the agent.
- A drag that is interrupted is dropped where it was.

`get_desktop_info` with `verbose` says how you are noticed (`pause_on_user`):

- `devices`: reads the physical mouse and keyboard under `/dev/input`, which
  the server's own virtual device cannot be mistaken for. Needs read access
  (on most distributions, the `input` group). Only the kind of event is used;
  which key was pressed is discarded, and nothing is read between calls.
- `timing`: on GNOME, when they cannot be read, input that came after the
  server's own last event is taken to be yours. Checked between batch steps.
- `pointer position only`: a moved pointer is noticed between batch steps
  (GNOME helper needed), typing is not.

Input that comes through remote control rather than a physical device is
noticed only by the last two. `python3 scripts/test-takeover.py` checks
detection on your machine.

### Updating the GNOME helper without logging out

`scripts/reload-gnome-extension.sh` installs the helper from this checkout and
swaps it into the running GNOME Shell (Wayland cannot restart the Shell, and
it normally reads extension code only at login). From helper version 6 the
extension does this itself through its `Reload` D-Bus method: it re-imports its
own installed `extension.js` and swaps the new code in, keeping the old version
if the new file fails to load. With an older helper the script instead copies
a one-line command (`scripts/lg-reload.js`) to the clipboard and explains how to
paste it into Looking Glass (Alt+F2, `lg`) - needed once; every later run is
hands-off. `--no-install` reloads what is already installed. Restart the MCP
server afterwards so it sees the new methods.

### Faster capture on GNOME

Version 4 of the helper extension shrinks the capture on the GPU inside the
Shell before reading it back, so cost follows the size of the image sent
rather than of the desktop. On a two-monitor rig (4480x1440) a full-desktop
screenshot went from ~890 ms to ~65 ms and a monitor from ~360-650 ms to
80-100 ms. Used only when no monitor is fractionally scaled; otherwise (or on
an older helper) the previous path runs unchanged. Reinstall with
`scripts/install-gnome-extension.sh` and log out and back in to pick it up.
`get_desktop_info` reports `helper_up_to_date` (and, with `verbose`,
`helper_methods` and `scaled_capture`).

### Tests and benchmarks

`python3 -m unittest discover -s tests -t .` runs the desktop-free unit tests.
`python3 scripts/benchmark.py` times captures on the live desktop (read-only);
`--input` adds batch timings and moves the real mouse. `--tasks all` (or
`calc,editor,menu,draw,covered,interference`) runs the task suite: each task
opens its own windows, makes the calls an agent would, discards what it
made, and reports calls (= round trips), tool time and approximate tokens.
On GNOME 50 with helper v7:

| Task | Calls | Tool time | Tokens |
|---|---|---|---|
| calc (98÷7, 12×34 by name, background, read by `watch`) | 2 | 2.0 s | ~310 |
| editor (insert, replace, read back, close and discard) | 2 | 1.6 s | ~470 |
| menu (Image > Resize / Scale, 600x400, OK, quit and discard) | 3 | 3.9 s | ~600 |
| draw (canvas resize, the cat in one batch of 22 paths, quit) | 4 | 4.3 s | ~1600 |
| covered (real click on a covered calculator, then cleanup) | 2 | 3.9 s | ~290 |
| interference (user moves the mouse mid-batch: the batch stops) | 1 | 0.9 s | ~170 |

Most of the time left is the applications' own: GNOME Calculator works
through queued presses at ~50 ms each, and a Qt menu command that opens a
dialog never replies (the server waits 300 ms for it). Raising a covered
window costs ~50 ms.

Setting `LCU_RECORD` (the "Record actions to file" setting) appends one JSON
line per tool call - arguments, time, result text and image sizes - for
building benchmarks from real sessions.

### Coordinates

All coordinates are **desktop pixels**, with `(0,0)` at the top-left of the full
multi-monitor desktop. Screenshots are downscaled for transmission, but the
coordinates you pass are always in full-resolution desktop space — the
`screenshot` tool says so in its response, and `get_desktop_info` reports the
authoritative dimensions.

Desktop size is measured from an actual screenshot rather than a display API, so
the pixel grid Claude reasons about is exactly the grid the pointer moves in,
even under fractional scaling where logical and framebuffer geometry disagree.

When you capture a single monitor or a region, the response also states where
that crop starts in desktop space and gives the conversion back, because a crop
of a right-hand monitor begins at a non-zero `x` and coordinates read straight
off the image would otherwise be wrong by that offset.

Screenshots obey two caps: a longest-side limit and a total-pixel limit. The
second exists because clamping only the long side makes cost depend on shape —
on a 4768x1440 desktop the whole thing fits in 1400x423, while one 2560x1440
monitor became 1400x788, so cropping to a single screen cost nearly twice as
much as capturing both.

## Settings

Configurable in Claude Desktop's extension settings, or by environment variable
when running the server directly:

| Setting | Variable | Default | Effect |
|---|---|---|---|
| Allow mouse and keyboard control | `LCU_ALLOW_INPUT` | `true` | Off gives a read-only, screenshot-only setup |
| Allow window management | `LCU_ALLOW_WINDOW_CONTROL` | `true` | |
| Allow launching applications | `LCU_ALLOW_APP_LAUNCH` | `true` | |
| Install missing dependencies automatically | `LCU_ALLOW_INSTALL` | `true` | Off reports what is missing and the commands to fix it, and installs nothing |
| Pause when I use the mouse or keyboard | `LCU_PAUSE_ON_USER` | `true` | See [Stepping in](#stepping-in) |
| Maximum screenshot dimension | `LCU_MAX_IMAGE_DIM` | `1400` | Lower costs fewer tokens; higher keeps small text legible |
| Maximum screenshot pixels | `LCU_MAX_IMAGE_PIXELS` | `800000` | Second cap, applied with the dimension limit; keeps cost independent of aspect ratio |
| Input backend | `LCU_INPUT_BACKEND` | `auto` | `auto`, `uinput`, `ydotool`, or `xdotool` |
| Settle time before an action's screenshot | `LCU_SETTLE_MS` | `250` | Environment variable only |
| Quiet time that counts as a settled screen | `LCU_STABLE_MS` | `400` | Environment variable only |

## Troubleshooting

Start with `get_desktop_info` — it reports the detected session, the chosen
backends, and why anything unavailable is unavailable.

**Everything but input fails, and `get_desktop_info` reports session `other` /
desktop `other`** — the host started the server without the graphical session's
environment. Claude Desktop passes only `HOME`, `USER`, `LOGNAME`, `SHELL` and
`PATH`, so `DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`, `XDG_RUNTIME_DIR` and
`DBUS_SESSION_BUS_ADDRESS` are all absent. The symptoms are distinctive:
`import: unable to open X server ''`, `ffmpeg ... Authorization required, but no
authorization protocol specified`, and applications that "launch" successfully
without ever appearing. Input keeps working throughout, because `/dev/uinput`
goes through the kernel and needs no environment at all.

`server/session_env.py` recovers those variables at startup from the user's
systemd manager, from a process belonging to the graphical session, and from
well-known socket paths, validating each one before use — including testing X
cookies against the running server, since a previous login leaves behind
plausible-looking cookies that the current server rejects. `get_desktop_info`
reports what it recovered under `session_env`. Set `LCU_NO_ENV_BOOTSTRAP=1` to
disable the recovery and supply the variables yourself.

**"No usable input backend"** — `/dev/uinput` is not writable. Run
`sudo scripts/install-uinput-rule.sh` and log out and back in. Note that
`xdotool` cannot inject input into Wayland compositors at all.

**Screenshots fail on GNOME Wayland** — modern GNOME refuses the private
`org.gnome.Shell.Screenshot` interface to unprivileged callers, and
`gnome-screenshot` fails with it. The portal path is used instead; if a
permission dialog appears, approve it once.

**Clicks land in the wrong place** — run `python3 scripts/selftest.py`. A large
spread points at a stale cached geometry; call `get_desktop_info` with
`refresh: true` after changing monitor layout.

**Typed text comes out garbled** — the ASCII keystroke table assumes a US-style
XKB layout. Text it cannot express is pasted via the clipboard automatically,
and the previous clipboard contents are restored. In terminals, paste is
`Ctrl+Shift+V`, so typing may need `delay_ms` raised instead.

**Window tools report "not available"** — run `scripts/setup.sh`, or ask
Claude to check its setup.

**On GNOME, listing windows works but focusing or closing them does not** —
the helper extension is not running. Almost always it is installed and the
session has simply not been restarted since; log out and back in. Listing
comes from Mutter directly, which is why it keeps working without the
extension and control does not.

## Security

This extension gives Claude direct control of the desktop session: it can see
everything on screen, including anything visible in a password manager or
terminal, and can click and type anywhere. Treat it as you would remote desktop
access.

The three permission toggles are enforced server-side, so turning off input
control genuinely disables those tools rather than merely hiding them. The GNOME
helper extension performs no network access and only responds to session-bus
calls.

## License

MIT
