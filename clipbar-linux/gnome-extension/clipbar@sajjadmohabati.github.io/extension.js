import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

function getSocketPath() {
    const uid = GLib.getenv('UID') || _detectUid();
    return `/tmp/clipbar-${uid}.sock`;
}

function _detectUid() {
    try {
        const [, out] = GLib.spawn_command_line_sync('id -u');
        return new TextDecoder().decode(out).trim();
    } catch {
        return '1000';
    }
}

function launchClipBar() {
    const home = GLib.get_home_dir();
    const localBin = `${home}/.local/bin/clipbar`;
    const exe = GLib.file_test(localBin, GLib.FileTest.IS_EXECUTABLE) ? localBin : 'clipbar';
    try {
        // Gio.Subprocess launches directly without startup-notification spinner cursor.
        Gio.Subprocess.new([exe], Gio.SubprocessFlags.NONE);
    } catch (e) {
        logError(e, 'ClipBar: failed to launch');
    }
}

function sendCommand(cmd) {
    const sockPath = getSocketPath();
    if (!GLib.file_test(sockPath, GLib.FileTest.EXISTS)) {
        if (cmd === 'toggle' || cmd === 'settings')
            launchClipBar();
        return;
    }

    try {
        const client = new Gio.SocketClient();
        const address = Gio.UnixSocketAddress.new(sockPath);
        client.connect_async(address, null, (c, res) => {
            try {
                const conn = c.connect_finish(res);
                const out = conn.get_output_stream();
                out.write_all(new TextEncoder().encode(cmd), null);
                conn.close(null);
            } catch {
                // Stale socket: launch fresh instance
                if (cmd === 'toggle' || cmd === 'settings')
                    launchClipBar();
            }
        });
    } catch {
        if (cmd === 'toggle' || cmd === 'settings')
            launchClipBar();
    }
}

const ClipBarIndicator = GObject.registerClass(
class ClipBarIndicator extends PanelMenu.Button {
    _init(extensionPath) {
        super._init(0.0, 'ClipBar');

        const svgPath = `${extensionPath}/clipbar-tray.svg`;
        let icon;
        if (GLib.file_test(svgPath, GLib.FileTest.EXISTS)) {
            const gicon = Gio.icon_new_for_string(svgPath);
            icon = new St.Icon({
                gicon,
                style_class: 'system-status-icon',
                icon_size: 16,
            });
        } else {
            icon = new St.Icon({
                icon_name: 'edit-paste-symbolic',
                style_class: 'system-status-icon',
            });
        }
        this.add_child(icon);

        // Right-click menu
        const openItem = new PopupMenu.PopupMenuItem('Open ClipBar');
        openItem.connect('activate', () => sendCommand('toggle'));
        this.menu.addMenuItem(openItem);

        const settingsItem = new PopupMenu.PopupMenuItem('Settings…');
        settingsItem.connect('activate', () => sendCommand('settings'));
        this.menu.addMenuItem(settingsItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const quitItem = new PopupMenu.PopupMenuItem('Quit ClipBar');
        quitItem.connect('activate', () => sendCommand('quit'));
        this.menu.addMenuItem(quitItem);
    }

    vfunc_event(event) {
        const type = event.type();
        if (type === Clutter.EventType.BUTTON_PRESS) {
            const btn = event.get_button();
            if (btn === Clutter.BUTTON_PRIMARY) {
                if (this.menu.isOpen)
                    this.menu.close();
                sendCommand('toggle');
                return Clutter.EVENT_STOP;
            }
            if (btn === Clutter.BUTTON_SECONDARY) {
                this.menu.toggle();
                return Clutter.EVENT_STOP;
            }
        }
        return Clutter.EVENT_PROPAGATE;
    }
});

export default class ClipBarExtension extends Extension {
    enable() {
        this._indicator = new ClipBarIndicator(this.path);
        Main.panel.addToStatusArea(this.uuid, this._indicator, 1, 'right');
    }

    disable() {
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }
}
