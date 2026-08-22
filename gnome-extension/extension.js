/* Claude Computer Use Helper
 *
 * GNOME on Wayland exposes no window-management API to applications, and the
 * Shell's own Eval endpoint is disabled for security. This extension exports a
 * narrow, explicit D-Bus interface on the Shell's connection so the Linux
 * Computer Use MCP server can enumerate and manipulate windows.
 */

import Gio from 'gi://Gio';
import Meta from 'gi://Meta';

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
