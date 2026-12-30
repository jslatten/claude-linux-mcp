/* Linux Computer Use Helper
 *
 * GNOME on Wayland exposes no window-management API to applications, and the
 * Shell's own Eval endpoint is disabled for security. This extension exports a
 * narrow, explicit D-Bus interface on the Shell's connection so the Linux
 * Computer Use MCP server can enumerate and manipulate windows, and capture
 * the screen without the portal's round trips.
 */

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import Clutter from 'gi://Clutter';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js';

// Mtk arrived in GNOME 46; older Shells use Meta.Rectangle. Loaded dynamically
// so one file still loads on 45.
let Mtk = null;
try {
    Mtk = (await import('gi://Mtk')).default;
} catch (_e) {
    Mtk = null;
}

const DBUS_PATH = '/io/github/jslatten/LinuxComputerUse';

// Changes every time this file is evaluated, so a caller can tell that a
// Reload really put new code in place.
const LOADED_AT = `${Date.now()}-${GLib.uuid_string_random().slice(0, 8)}`;

const DBUS_INTERFACE = `
<node>
  <interface name="io.github.jslatten.LinuxComputerUse">
    <method name="ListWindows">
      <arg type="s" direction="out" name="windows_json"/>
    </method>
    <method name="GetFocusedWindow">
      <arg type="s" direction="out" name="window_json"/>
    </method>
    <method name="ActivateWindow">
      <arg type="s" direction="in" name="id"/>
    </method>
    <method name="CloseWindow">
      <arg type="s" direction="in" name="id"/>
    </method>
    <method name="SetWindowState">
      <arg type="s" direction="in" name="id"/>
      <arg type="s" direction="in" name="state"/>
    </method>
    <method name="MoveResizeWindow">
      <arg type="s" direction="in" name="id"/>
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="i" direction="in" name="width"/>
      <arg type="i" direction="in" name="height"/>
    </method>
    <method name="GetPointer">
      <arg type="i" direction="out" name="x"/>
      <arg type="i" direction="out" name="y"/>
    </method>
    <method name="GetMonitors">
      <arg type="s" direction="out" name="monitors_json"/>
    </method>
    <method name="ScreenshotScaled">
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="i" direction="in" name="width"/>
      <arg type="i" direction="in" name="height"/>
      <arg type="i" direction="in" name="out_width"/>
      <arg type="s" direction="out" name="path"/>
      <arg type="i" direction="out" name="image_width"/>
      <arg type="i" direction="out" name="image_height"/>
    </method>
    <method name="WaitStable">
      <arg type="s" direction="in" name="window_id"/>
      <arg type="i" direction="in" name="quiet_ms"/>
      <arg type="i" direction="in" name="timeout_ms"/>
      <arg type="b" direction="out" name="stable"/>
      <arg type="i" direction="out" name="elapsed_ms"/>
    </method>
    <method name="Screenshot">
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="i" direction="in" name="width"/>
      <arg type="i" direction="in" name="height"/>
      <arg type="b" direction="in" name="include_cursor"/>
      <arg type="s" direction="out" name="path"/>
    </method>
    <method name="WindowAt">
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="s" direction="out" name="hit_json"/>
    </method>
    <method name="ShowIndicator">
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="i" direction="in" name="max_ms"/>
    </method>
    <method name="HideIndicator">
      <arg type="i" direction="in" name="delay_ms"/>
    </method>
    <method name="HelperInfo">
      <arg type="s" direction="out" name="info_json"/>
    </method>
    <method name="Reload">
      <arg type="s" direction="out" name="status"/>
    </method>
  </interface>
</node>`;

// GNOME 47+ accent colours (org.gnome.desktop.interface accent-color), so the
// indicator matches the rest of the desktop. Blue is GNOME's default.
const ACCENTS = {
    blue: '53,132,228', teal: '33,144,164', green: '58,148,74',
    yellow: '200,136,0', orange: '237,91,0', red: '230,45,66',
    pink: '213,97,153', purple: '145,65,172', slate: '111,131,150',
};

export default class LinuxComputerUseExtension extends Extension {
    enable() {
        this._waits = new Set();
        this._indicator = null;
        this._indicatorHide = 0;
        this._indicatorFailsafe = 0;
        this._dbus = Gio.DBusExportedObject.wrapJSObject(DBUS_INTERFACE, this);
        this._dbus.export(Gio.DBus.session, DBUS_PATH);
    }

    disable() {
        // Abandon any wait still running so no signal handler or timer
        // outlives the extension.
        for (const cancel of [...(this._waits ?? [])])
            cancel();
        this._waits = null;
        this._destroyIndicator();
        this._dbus?.unexport();
        this._dbus = null;
    }

    // ------------------------------------------------------------- internals

    _windowActors() {
        // global.get_window_actors() was moved to the compositor object in
        // GNOME 46; support both so one build covers 45 through 50.
        if (global.compositor?.get_window_actors)
            return global.compositor.get_window_actors();
        return global.get_window_actors();
    }

    _windows() {
        return this._windowActors()
            .map(actor => actor.meta_window)
            .filter(win => win !== null && win !== undefined);
    }

    // GNOME 48 removed Meta.Window.get_maximized() and dropped the
    // MetaMaximizeFlags argument from maximize()/unmaximize(). The per-axis
    // properties below predate that change and survived it, so they are the
    // one reading that works across 45 through 50.
    _isMaximized(win) {
        return Boolean(win.maximized_horizontally && win.maximized_vertically);
    }

    _setMaximized(win, maximized) {
        const method = maximized ? 'maximize' : 'unmaximize';
        try {
            win[method]();
        } catch (_e) {
            // GJS rejects an argument-count mismatch before the call reaches
            // Mutter, so retrying with the pre-48 signature is safe.
            win[method](Meta.MaximizeFlags.BOTH);
        }
    }

    // Windows a user could see and click: ordinary windows plus dialogs. Menus,
    // tooltips, docks and the like are left out - they are transient chrome, not
    // something an agent addresses by name.
    _isListed(win) {
        const type = win.get_window_type();
        return type === Meta.WindowType.NORMAL ||
            type === Meta.WindowType.DIALOG ||
            type === Meta.WindowType.MODAL_DIALOG;
    }

    // Stacking order, bottom to top, as {window id -> index}. Mutter keeps the
    // compositor's window list in stacking order, which is the fallback when
    // the display call is not available in this Shell version.
    _stackIndexes() {
        const all = this._windows();
        let ordered = null;
        try {
            ordered = global.display.sort_windows_by_stacking(all);
        } catch (_e) {
            ordered = null;
        }
        if (!ordered)
            ordered = all;
        const index = new Map();
        ordered.forEach((win, i) => index.set(win.get_id(), i));
        return index;
    }

    _find(id) {
        const numeric = Number(id);
        const win = this._windows().find(w => w.get_id() === numeric);
        if (!win)
            throw new Error(`No window with id ${id}`);
        return win;
    }

    _describe(win, stack = null) {
        const rect = win.get_frame_rect();
        let workspace = -1;
        try {
            workspace = win.get_workspace()?.index() ?? -1;
        } catch (_e) {
            workspace = -1;
        }
        let parent = null;
        try {
            parent = win.get_transient_for();
        } catch (_e) {
            parent = null;
        }
        let here = true;
        try {
            const active = global.workspace_manager.get_active_workspace();
            here = win.located_on_workspace(active);
        } catch (_e) {
            here = true;
        }
        // Where the application's own content starts. For an X11 client the
        // window manager draws the title bar, and the application (and its
        // accessibility tree) measures from below it; the frame rect above
        // includes it. Reported only when the two differ.
        let client = null;
        try {
            const c = win.frame_rect_to_client_rect(rect);
            if (c && (c.x !== rect.x || c.y !== rect.y ||
                      c.width !== rect.width || c.height !== rect.height))
                client = {x: c.x, y: c.y, width: c.width, height: c.height};
        } catch (_e) {
            client = null;
        }
        let clientType = null;
        try {
            clientType = win.get_client_type() === Meta.WindowClientType.X11 ? 'x11' : 'wayland';
        } catch (_e) {
            clientType = null;
        }
        return {
            id: String(win.get_id()),
            title: win.get_title() ?? '',
            app: win.get_wm_class() ?? '',
            wm_class: win.get_wm_class_instance() ?? '',
            pid: win.get_pid(),
            client,
            client_type: clientType,
            workspace,
            x: rect.x,
            y: rect.y,
            width: rect.width,
            height: rect.height,
            focused: win.has_focus(),
            minimized: win.minimized,
            maximized: this._isMaximized(win),
            fullscreen: win.is_fullscreen(),
            window_type: win.get_window_type(),
            // Higher is nearer the top of the stack, so of two windows that
            // both contain a point, the larger index is the one a click reaches.
            stack_index: stack ? (stack.get(win.get_id()) ?? -1) : -1,
            transient_for: parent ? String(parent.get_id()) : null,
            on_active_workspace: here,
        };
    }

    // --------------------------------------------------------------- methods

    ListWindows() {
        const stack = this._stackIndexes();
        const windows = this._windows()
            .filter(win => this._isListed(win))
            .map(win => this._describe(win, stack));
        return JSON.stringify(windows);
    }

    GetFocusedWindow() {
        const win = this._windows().find(w => w.has_focus());
        return JSON.stringify(
            win ? this._describe(win, this._stackIndexes()) : null);
    }

    ActivateWindow(id) {
        const win = this._find(id);
        // A D-Bus call has no input event behind it, so get_current_time()
        // is 0 or stale here, and Mutter's focus-stealing prevention can then
        // refuse to raise the window (it only marks it urgent). A fresh
        // server timestamp is newer than the user's last input, so the raise
        // goes through.
        const time = global.display.get_current_time_roundtrip?.() ||
            global.get_current_time();
        // Bring the window's workspace forward first, or activation on another
        // workspace silently does nothing.
        win.get_workspace()?.activate(time);
        if (win.minimized)
            win.unminimize();
        win.activate(time);
    }

    CloseWindow(id) {
        this._find(id).delete(global.get_current_time());
    }

    SetWindowState(id, state) {
        const win = this._find(id);
        switch (state) {
        case 'minimize':
            win.minimize();
            break;
        case 'maximize':
            this._setMaximized(win, true);
            break;
        case 'unmaximize':
            this._setMaximized(win, false);
            break;
        case 'fullscreen':
            win.make_fullscreen();
            break;
        case 'unfullscreen':
            win.unmake_fullscreen();
            break;
        default:
            throw new Error(`Unknown window state: ${state}`);
        }
    }

    MoveResizeWindow(id, x, y, width, height) {
        const win = this._find(id);
        if (this._isMaximized(win))
            this._setMaximized(win, false);
        win.move_resize_frame(true, x, y, width, height);
    }

    GetPointer() {
        const [x, y] = global.get_pointer();
        return [x, y];
    }

    // Capture inside the Shell. The public org.gnome.Shell.Screenshot API is
    // limited to allowlisted callers, and the portal route costs a D-Bus
    // request/response round trip plus a file written to ~/Pictures. Here the
    // compositor reads its own framebuffer and writes the PNG straight to a
    // private directory under XDG_RUNTIME_DIR (a tmpfs), and a width or
    // height of 0 means the whole desktop. The caller moves the file away.
    ScreenshotAsync(params, invocation) {
        const [x, y, width, height, includeCursor] = params;
        let stream = null;
        let path = null;
        try {
            const dir = GLib.build_filenamev(
                [GLib.get_user_runtime_dir(), 'linux-computer-use']);
            GLib.mkdir_with_parents(dir, 0o700);
            path = GLib.build_filenamev(
                [dir, `capture-${GLib.uuid_string_random()}.png`]);
            stream = Gio.File.new_for_path(path).replace(
                null, false, Gio.FileCreateFlags.PRIVATE, null);
        } catch (e) {
            invocation.return_dbus_error(
                'io.github.jslatten.LinuxComputerUse.Error', String(e));
            return;
        }

        const shooter = new Shell.Screenshot();
        // This path reads the next presented frame, so the indicator is off
        // screen for that frame.
        const restore = this._hideForCapture();
        // Explicit callbacks rather than promises: the Shell promisifies these
        // methods itself, and a passed callback goes straight to the original.
        const done = (obj, res, finish) => {
            restore();
            try {
                obj[finish](res);
                stream.close(null);
                invocation.return_value(new GLib.Variant('(s)', [path]));
            } catch (e) {
                try {
                    stream.close(null);
                    Gio.File.new_for_path(path).delete(null);
                } catch (_e) {
                    // Nothing more to clean up.
                }
                invocation.return_dbus_error(
                    'io.github.jslatten.LinuxComputerUse.Error', String(e));
            }
        };

        if (width > 0 && height > 0) {
            shooter.screenshot_area(x, y, width, height, stream,
                (obj, res) => done(obj, res, 'screenshot_area_finish'));
        } else {
            shooter.screenshot(includeCursor, stream,
                (obj, res) => done(obj, res, 'screenshot_finish'));
        }
    }

    // Block until the compositor has seen no repaint of the target for
    // quiet_ms, or timeout_ms passes. No pixels are read, so unlike diffing
    // screenshots this costs nothing per poll and cannot be fooled by how
    // small a change is - only by whether anything was drawn.
    //
    // With a window id the target is that window's whole application (every
    // window sharing its pid, including dialogs that appear while waiting),
    // so a ticking clock in some other program cannot keep resetting it. An
    // empty id watches every paint of the stage.
    //
    // Returns (stable, elapsed_ms).
    WaitStableAsync(params, invocation) {
        const [windowId, quietMs, timeoutMs] = params;
        const quiet = Math.max(20, quietMs) * 1000;
        const timeout = Math.max(quietMs, timeoutMs) * 1000;
        const start = GLib.get_monotonic_time();
        let last = start;
        let source = 0;
        const handlers = [];

        const touch = () => {
            last = GLib.get_monotonic_time();
        };
        const watch = (obj, signal) => {
            handlers.push([obj, obj.connect(signal, touch)]);
        };
        const cancel = () => {
            if (source) {
                GLib.source_remove(source);
                source = 0;
            }
            for (const [obj, id] of handlers.splice(0)) {
                try {
                    obj.disconnect(id);
                } catch (_e) {
                    // The object was destroyed along with its handlers.
                }
            }
            this._waits?.delete(cancel);
        };
        this._waits?.add(cancel);

        try {
            if (windowId) {
                const win = this._find(windowId);
                const pid = win.get_pid();
                const sameApp = w => w && (pid > 0 ? w.get_pid() === pid : w === win);
                this._windowActors()
                    .filter(actor => sameApp(actor.meta_window))
                    .forEach(actor => watch(actor, 'damaged'));
                // A window of the same app appearing or going away is activity
                // even before it has painted anything.
                const wm = global.window_manager;
                handlers.push([wm, wm.connect('map', (_wm, actor) => {
                    if (!sameApp(actor.meta_window))
                        return;
                    touch();
                    watch(actor, 'damaged');
                })]);
                handlers.push([wm, wm.connect('destroy', (_wm, actor) => {
                    if (sameApp(actor.meta_window))
                        touch();
                })]);
            } else {
                watch(global.stage, 'after-paint');
            }
        } catch (e) {
            cancel();
            invocation.return_dbus_error(
                'io.github.jslatten.LinuxComputerUse.Error', String(e));
            return;
        }

        source = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 15, () => {
            const now = GLib.get_monotonic_time();
            const stable = now - last >= quiet;
            if (!stable && now - start < timeout)
                return GLib.SOURCE_CONTINUE;
            source = 0;
            cancel();
            invocation.return_value(new GLib.Variant('(bi)',
                [stable, Math.round((now - start) / 1000)]));
            return GLib.SOURCE_REMOVE;
        });
    }

    // Capture, shrunk on the GPU before it is ever read back.
    //
    // ScreenshotAsync above reads the framebuffer at full resolution and
    // PNG-encodes every pixel, and the server then throws most of them away to
    // fit the image into the model's size limits. Encoding is the expensive part
    // and it scales with how busy the picture is, not with its size: on a
    // two-monitor desktop it was the difference between 90 ms for a quiet
    // monitor and 450 ms for the same pixels with a terminal on them. Here the
    // compositor paints the area into an offscreen texture already at the
    // target size, so only that many pixels are read and encoded.
    //
    // out_width is the width of the image wanted; it is never enlarged, and 0
    // means full size. width and height of 0 mean the whole desktop. The caller
    // must only use this where stage coordinates are framebuffer pixels (no
    // fractional scaling), because the area is given in stage coordinates.
    ScreenshotScaledAsync(params, invocation) {
        const [x, y, width, height, outWidth] = params;
        const fail = e => invocation.return_dbus_error(
            'io.github.jslatten.LinuxComputerUse.Error', String(e));

        let stream = null;
        let path = null;
        try {
            const stage = global.stage;
            const w = width > 0 ? width : stage.width;
            const h = height > 0 ? height : stage.height;
            const scale = outWidth > 0 ? Math.min(1, outWidth / w) : 1;

            const rect = Mtk ? new Mtk.Rectangle({x, y, width: w, height: h})
                : new Meta.Rectangle({x, y, width: w, height: h});
            let content;
            const restore = this._hideForCapture();
            try {
                // GNOME 49 added a colour-state argument.
                content = stage.paint_to_content(
                    rect, scale, stage.get_color_state(),
                    Clutter.PaintFlag.NO_CURSORS);
            } catch (e) {
                if (!(e instanceof TypeError))
                    throw e;
                content = stage.paint_to_content(
                    rect, scale, Clutter.PaintFlag.NO_CURSORS);
            } finally {
                restore();
            }
            const texture = content.get_texture();
            const imageWidth = texture.get_width();
            const imageHeight = texture.get_height();

            const dir = GLib.build_filenamev(
                [GLib.get_user_runtime_dir(), 'linux-computer-use']);
            GLib.mkdir_with_parents(dir, 0o700);
            path = GLib.build_filenamev(
                [dir, `capture-${GLib.uuid_string_random()}.png`]);
            stream = Gio.File.new_for_path(path).replace(
                null, false, Gio.FileCreateFlags.PRIVATE, null);

            // Encodes the texture to PNG into the stream, off the main thread.
            Shell.Screenshot.composite_to_stream(
                texture, 0, 0, imageWidth, imageHeight, 1.0, null, 0, 0, 1.0,
                stream, (_obj, res) => {
                    try {
                        Shell.Screenshot.composite_to_stream_finish(res);
                        stream.close(null);
                        invocation.return_value(new GLib.Variant(
                            '(sii)', [path, imageWidth, imageHeight]));
                    } catch (e) {
                        try {
                            stream.close(null);
                            Gio.File.new_for_path(path).delete(null);
                        } catch (_e) {
                            // Nothing more to clean up.
                        }
                        fail(e);
                    }
                });
        } catch (e) {
            try {
                stream?.close(null);
                if (path)
                    Gio.File.new_for_path(path).delete(null);
            } catch (_e) {
                // Nothing more to clean up.
            }
            fail(e);
        }
    }

    // What a click at (x, y) would reach right now, decided the way the
    // compositor decides it: by picking the stage, not by comparing window
    // rectangles against a stacking list. A window that has just been raised
    // is on top in the stacking list before it is on top of the stage, and
    // only the stage decides which client gets the button press.
    //
    // Returns {id, title, app, wm_class, pid, transient_for} for a window, or
    // {shell: "<actor>"} when the point is over Shell chrome (the top bar, the
    // overview, a notification), or null over empty stage.
    WindowAt(x, y) {
        const actor = global.stage.get_actor_at_pos(Clutter.PickMode.REACTIVE, x, y);
        let node = actor;
        while (node && !(node instanceof Meta.WindowActor))
            node = node.get_parent();
        if (node) {
            const win = node.get_meta_window ? node.get_meta_window() : node.meta_window;
            if (win) {
                let parent = null;
                try {
                    parent = win.get_transient_for();
                } catch (_e) {
                    parent = null;
                }
                return JSON.stringify({
                    id: String(win.get_id()),
                    title: win.get_title() ?? '',
                    app: win.get_wm_class() ?? '',
                    wm_class: win.get_wm_class_instance() ?? '',
                    pid: win.get_pid(),
                    window_type: win.get_window_type(),
                    transient_for: parent ? String(parent.get_id()) : null,
                });
            }
        }
        if (!actor || actor === global.stage)
            return JSON.stringify(null);
        const name = actor.get_name?.() || actor.constructor?.name || 'shell';
        return JSON.stringify({shell: String(name)});
    }

    // ------------------------------------------------------------ indicator
    //
    // A thin border around the monitor the MCP server is driving, shown while
    // it is using the real pointer and keyboard so the user knows to let go.
    // It never takes input (reactive: false, so the stage pick passes through
    // it), never animates (a pulsing border would count as activity for
    // WaitStable), and is hidden for the instant of every capture so the
    // agent never sees it.

    _accent() {
        try {
            const settings = new Gio.Settings({schema_id: 'org.gnome.desktop.interface'});
            if (settings.settings_schema.has_key('accent-color'))
                return ACCENTS[settings.get_string('accent-color')] ?? ACCENTS.blue;
        } catch (_e) {
            // Older GNOME: no accent colours.
        }
        return ACCENTS.blue;
    }

    _monitorFor(x, y) {
        const display = global.display;
        let index = -1;
        if (x >= 0 && y >= 0) {
            const rect = Mtk ? new Mtk.Rectangle({x, y, width: 1, height: 1})
                : new Meta.Rectangle({x, y, width: 1, height: 1});
            index = display.get_monitor_index_for_rect(rect);
        }
        if (index < 0)
            index = display.focus_window ? display.focus_window.get_monitor() : -1;
        if (index < 0)
            index = Main.layoutManager.primaryIndex;
        return Main.layoutManager.monitors[index] ?? Main.layoutManager.primaryMonitor;
    }

    // Four solid strips and a badge, built once and then only moved, shown
    // and hidden. An earlier version drew one monitor-sized widget with an
    // inset box-shadow and destroyed it on every hide: St renders a shadow
    // with a CPU blur over the whole area, so each show stalled the Shell's
    // main loop - and every D-Bus call behind it, the clicks' own WindowAt and
    // GetPointer included - for 250-550 ms.
    _buildIndicator() {
        const rgb = this._accent();
        const frame = new St.Widget({
            name: 'linux-computer-use-indicator',
            reactive: false,
            can_focus: false,
            track_hover: false,
        });
        const edges = [0, 1, 2, 3].map(() => new St.Widget({
            reactive: false,
            style: `background-color: rgba(${rgb},0.95);`,
        }));
        edges.forEach(edge => frame.add_child(edge));
        const layoutEdges = () => {
            const w = frame.width, h = frame.height, t = 4;
            edges[0].set_position(0, 0);
            edges[0].set_size(w, t);
            edges[1].set_position(0, h - t);
            edges[1].set_size(w, t);
            edges[2].set_position(0, 0);
            edges[2].set_size(t, h);
            edges[3].set_position(w - t, 0);
            edges[3].set_size(t, h);
        };
        frame.connect('notify::width', layoutEdges);
        frame.connect('notify::height', layoutEdges);
        const badge = new St.Label({
            text: 'Claude is using the mouse and keyboard',
            reactive: false,
            style: `background-color: rgba(${rgb},0.95); color: white;` +
                'font-size: 10pt; font-weight: bold; padding: 3px 12px;' +
                'border-radius: 0 0 9px 9px;',
        });
        frame.add_child(badge);
        frame.connect('notify::width', () => {
            badge.set_position(Math.round((frame.width - badge.width) / 2), 0);
        });
        badge.connect('notify::width', () => {
            badge.set_position(Math.round((frame.width - badge.width) / 2), 0);
        });
        Main.layoutManager.uiGroup.add_child(frame);
        return frame;
    }

    _clearIndicatorTimer(name) {
        if (this[name]) {
            GLib.source_remove(this[name]);
            this[name] = 0;
        }
    }

    _destroyIndicator() {
        this._clearIndicatorTimer('_indicatorHide');
        this._clearIndicatorTimer('_indicatorFailsafe');
        this._indicator?.destroy();
        this._indicator = null;
    }

    ShowIndicator(x, y, maxMs) {
        this._clearIndicatorTimer('_indicatorHide');
        if (!this._indicator)
            this._indicator = this._buildIndicator();
        const mon = this._monitorFor(x, y);
        const ind = this._indicator;
        // Nothing to relayout or repaint when it is already up where it
        // belongs, which is every pointer step after the first.
        if (!(ind.visible && ind.x === mon.x && ind.y === mon.y &&
              ind.width === mon.width && ind.height === mon.height)) {
            ind.set_position(mon.x, mon.y);
            ind.set_size(mon.width, mon.height);
            // Keep it above anything raised into uiGroup since it was added.
            Main.layoutManager.uiGroup.set_child_above_sibling(ind, null);
            ind.show();
        }
        // A server that dies mid-action must not leave the border up forever.
        this._clearIndicatorTimer('_indicatorFailsafe');
        this._indicatorFailsafe = GLib.timeout_add(GLib.PRIORITY_DEFAULT,
            Math.max(500, Math.min(maxMs > 0 ? maxMs : 10000, 120000)), () => {
                this._indicatorFailsafe = 0;
                this._indicator?.hide();
                return GLib.SOURCE_REMOVE;
            });
    }

    HideIndicator(delayMs) {
        this._clearIndicatorTimer('_indicatorHide');
        if (!this._indicator)
            return;
        if (delayMs <= 0) {
            this._clearIndicatorTimer('_indicatorFailsafe');
            this._indicator.hide();
            return;
        }
        // Delayed, so back-to-back steps and calls do not make it flicker;
        // a ShowIndicator in the meantime cancels this. Hidden, not
        // destroyed: the next show then costs nothing to build.
        this._indicatorHide = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._indicatorHide = 0;
            this._clearIndicatorTimer('_indicatorFailsafe');
            this._indicator?.hide();
            return GLib.SOURCE_REMOVE;
        });
    }

    // Hide the indicator for a capture. Returns the function that puts it
    // back. Painting offscreen happens synchronously, so for that path the
    // indicator is never off screen for even one frame.
    _hideForCapture() {
        const ind = this._indicator;
        if (!ind || !ind.visible)
            return () => {};
        ind.hide();
        return () => {
            if (this._indicator === ind)
                ind.show();
        };
    }

    // ---------------------------------------------------------------- reload

    HelperInfo() {
        return JSON.stringify({
            version: this.metadata?.version ?? null,
            loaded_at: LOADED_AT,
        });
    }

    // Replace this extension's running code with the extension.js installed
    // in its own directory, without logging out. GNOME Shell on Wayland
    // cannot restart in place and only reads extension code at login; this
    // does what an extension developer does by hand in Looking Glass: import
    // the file again under a new URL (so the module cache misses), build a new
    // extension object, and swap it in through the extension manager's
    // disable/enable path. Only the extension's own installed files are ever
    // loaded - nothing a caller passes in - so this gives a session-bus
    // client no more than writing those files already does at next login.
    //
    // The reply goes out first and the swap runs afterwards, because
    // disabling this object unexports the interface the call came in on.
    // A file that fails to load leaves the running version untouched; a
    // failure during the swap puts the previous object back. The outcome is
    // logged to the journal with the prefix [claude-cu-reload], and
    // HelperInfo's loaded_at changes once the new code is running.
    Reload() {
        const uuid = this.uuid;
        const dir = this.dir;
        GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
            reloadExtension(uuid, dir).then(
                msg => console.log(`[claude-cu-reload] ${msg}`),
                e => console.log(`[claude-cu-reload] ERROR before any change: ${e}`));
            return GLib.SOURCE_REMOVE;
        });
        return 'scheduled';
    }

    GetMonitors() {
        const monitors = Main.layoutManager.monitors.map(mon => ({
            index: mon.index,
            x: mon.x,
            y: mon.y,
            width: mon.width,
            height: mon.height,
            scale: mon.geometry_scale ?? 1,
            primary: mon.index === Main.layoutManager.primaryIndex,
        }));
        return JSON.stringify(monitors);
    }
}

async function reloadExtension(uuid, dir) {
    const {ExtensionState} = await import('resource:///org/gnome/shell/misc/extensionUtils.js');
    const manager = Main.extensionManager;
    const ext = manager.lookup(uuid);
    if (!ext || ext.state !== ExtensionState.ACTIVE)
        throw new Error('the extension is not active');

    const [, bytes] = dir.get_child('metadata.json').load_contents(null);
    const metadata = JSON.parse(new TextDecoder().decode(bytes));
    const file = dir.get_child('extension.js');
    const module = await import(`${file.get_uri()}?reload=${GLib.uuid_string_random()}`);
    const next = new module.default({...metadata, dir: ext.dir, path: ext.path});

    const prev = ext.stateObj;
    const prevMetadata = ext.metadata;
    const order = [...manager._extensionOrder];
    const index = order.indexOf(uuid);
    try {
        await manager._callExtensionDisable(uuid);
        if (ext.state !== ExtensionState.INACTIVE)
            throw new Error('disable did not finish');
        ext.stateObj = next;
        ext.metadata = {...prevMetadata, ...metadata};
        await manager._callExtensionEnable(uuid);
        if (ext.state !== ExtensionState.ACTIVE || ext.stateObj !== next)
            throw new Error('the new version did not become active');
        const now = manager._extensionOrder.indexOf(uuid);
        if (now >= 0)
            manager._extensionOrder.splice(now, 1);
        manager._extensionOrder.splice(index, 0, uuid);
        return `OK: version ${metadata.version} active`;
    } catch (e) {
        ext.stateObj = prev;
        ext.metadata = prevMetadata;
        if (ext.state !== ExtensionState.INACTIVE)
            manager._changeExtensionState(ext, ExtensionState.INACTIVE);
        await manager._callExtensionEnable(uuid);
        return `FAILED, previous version restored: ${e}`;
    }
}
