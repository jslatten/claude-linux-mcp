/* Claude Computer Use Helper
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

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js';

const DBUS_PATH = '/com/anthropic/ClaudeComputerUse';

const DBUS_INTERFACE = `
<node>
  <interface name="com.anthropic.ClaudeComputerUse">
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
    <method name="Screenshot">
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="i" direction="in" name="width"/>
      <arg type="i" direction="in" name="height"/>
      <arg type="b" direction="in" name="include_cursor"/>
      <arg type="s" direction="out" name="path"/>
    </method>
  </interface>
</node>`;

export default class ClaudeComputerUseExtension extends Extension {
    enable() {
        this._dbus = Gio.DBusExportedObject.wrapJSObject(DBUS_INTERFACE, this);
        this._dbus.export(Gio.DBus.session, DBUS_PATH);
    }

    disable() {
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

    _find(id) {
        const numeric = Number(id);
        const win = this._windows().find(w => w.get_id() === numeric);
        if (!win)
            throw new Error(`No window with id ${id}`);
        return win;
    }

    _describe(win) {
        const rect = win.get_frame_rect();
        let workspace = -1;
        try {
            workspace = win.get_workspace()?.index() ?? -1;
        } catch (_e) {
            workspace = -1;
        }
        return {
            id: String(win.get_id()),
            title: win.get_title() ?? '',
            app: win.get_wm_class() ?? '',
            wm_class: win.get_wm_class_instance() ?? '',
            pid: win.get_pid(),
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
        };
    }

    // --------------------------------------------------------------- methods

    ListWindows() {
        const windows = this._windows()
            .filter(win => win.get_window_type() === Meta.WindowType.NORMAL)
            .map(win => this._describe(win));
        return JSON.stringify(windows);
    }

    GetFocusedWindow() {
        const win = this._windows().find(w => w.has_focus());
        return JSON.stringify(win ? this._describe(win) : null);
    }

    ActivateWindow(id) {
        const win = this._find(id);
        const time = global.get_current_time();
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
                [GLib.get_user_runtime_dir(), 'claude-computer-use']);
            GLib.mkdir_with_parents(dir, 0o700);
            path = GLib.build_filenamev(
                [dir, `capture-${GLib.uuid_string_random()}.png`]);
            stream = Gio.File.new_for_path(path).replace(
                null, false, Gio.FileCreateFlags.PRIVATE, null);
        } catch (e) {
            invocation.return_dbus_error(
                'com.anthropic.ClaudeComputerUse.Error', String(e));
            return;
        }

        const shooter = new Shell.Screenshot();
        // Explicit callbacks rather than promises: the Shell promisifies these
        // methods itself, and a passed callback goes straight to the original.
        const done = (obj, res, finish) => {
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
                    'com.anthropic.ClaudeComputerUse.Error', String(e));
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
