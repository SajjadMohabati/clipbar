"""Application controller and tray manager matching App.swift."""

from __future__ import annotations
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

from clipbar.clipboard import Clipboard
from clipbar.clip_view import ClipView
from clipbar.draft_watcher import DraftWatcher
from clipbar.editor_view import EditorView
from clipbar.hotkey import HotKey
from clipbar import main_thread
from clipbar.qt import (
    QApplication, QSystemTrayIcon, QMenu, QIcon, QTimer,
    QCursor, QPoint, Qt
)
from clipbar.screenshot_watcher import ScreenshotWatcher
from clipbar.settings import Settings
from clipbar.settings_view import SettingsView
from clipbar.store import ClipItem, ClipStore
from clipbar.styles import get_icon
from clipbar.updater import ReleaseInfo, Updater


class ClipBarApp:
    """Main application controller managing Tray, Panel, Editor, and Settings."""

    def __init__(self, qapp: QApplication) -> None:
        self.qapp = qapp
        self.store = ClipStore()
        self.settings = Settings.shared()

        self.panel: Optional[ClipView] = None
        self.editor_window: Optional[EditorView] = None
        self.settings_window: Optional[SettingsView] = None

        self.draft_watcher = DraftWatcher(self.store)
        self.screenshot_watcher = ScreenshotWatcher(self._on_screenshot_captured)

        self._asked_for_paste_perm = False
        self._last_img_cache_key = None
        # Track when the panel was auto-hidden on focus loss so a simultaneous
        # tray icon click closes it cleanly instead of immediately reopening it.
        self._last_auto_hide_ts: float = 0.0

    def launch(self) -> None:
        main_thread.install()
        self.store.load()

        self._setup_tray()
        self._setup_panel()

        # Global HotKey
        HotKey.shared().install(self.toggle_panel)
        HotKey.shared().register(self.settings.shortcut)

        # Watchers
        if self.settings.drafts_enabled:
            self.draft_watcher.start()
        if self.settings.capture_screenshots:
            self.screenshot_watcher.start()

        # Listen for setting changes
        self.settings.add_listener(self._on_setting_changed)

        # Clipboard monitoring: event-driven via QClipboard.dataChanged
        cb = self.qapp.clipboard()
        if cb:
            try:
                cb.dataChanged.connect(self._on_clipboard_data_changed)
            except Exception:
                pass

        # Low-frequency fallback timer (2.5s) for toolkits that don't emit dataChanged reliably
        self.clipboard_timer = QTimer()
        self.clipboard_timer.timeout.connect(self._poll_clipboard)
        self.clipboard_timer.start(2500)

        # Periodic GitHub release checker (every 4 hours)
        Updater.shared().start(
            on_update_found=self._on_update_found,
            on_restart_requested=self.quit,
        )

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.qapp)
        icon = get_icon("clipboard", "#ffffff")
        if icon:
            self.tray.setIcon(icon)
        app_icon = Path(__file__).resolve().parent.parent / "resources" / "clipbar.png"
        if app_icon.exists():
            self.qapp.setWindowIcon(QIcon(str(app_icon)))
        self.tray.setToolTip("ClipBar — Clipboard Manager")

        # Tray Menu
        self.tray_menu = QMenu()
        self.act_toggle = self.tray_menu.addAction("Open ClipBar")
        self.act_toggle.triggered.connect(self.toggle_panel)

        self.act_pause = self.tray_menu.addAction("Pause Capturing")
        self.act_pause.triggered.connect(self._toggle_pause)

        self.tray_menu.addSeparator()

        self.act_settings = self.tray_menu.addAction("Settings…")
        self.act_settings.triggered.connect(self.open_settings)

        self.act_update = self.tray_menu.addAction("Check for Updates…")
        self.act_update.triggered.connect(self._on_tray_update_clicked)

        self.tray_menu.addSeparator()

        self.act_quit = self.tray_menu.addAction("Quit ClipBar")
        self.act_quit.triggered.connect(self.quit)

        # Do NOT call setContextMenu here so left-click arrives as ActivationReason.Trigger
        # and opens the panel directly; right-click arrives as Context and pops tray_menu.
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.messageClicked.connect(self.open_settings)

        # On Ubuntu/GNOME, our native Shell extension provides instant single-click
        # without AppIndicator's double-click requirement or loading-spinner cursor.
        # Hide the duplicate QSystemTrayIcon when that extension is active.
        if not self._gnome_extension_active():
            self.tray.show()

    @staticmethod
    def _gnome_extension_active() -> bool:
        if "gnome" not in os.environ.get("XDG_CURRENT_DESKTOP", "").lower():
            return False
        if not shutil.which("gnome-extensions"):
            return False
        try:
            res = subprocess.run(
                ["gnome-extensions", "list", "--enabled"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
                check=False,
            )
            return "clipbar@sajjadmohabati.github.io" in (res.stdout or "")
        except Exception:
            return False

    def _setup_panel(self) -> None:
        self.panel = ClipView(
            store=self.store,
            on_paste=self.paste,
            on_edit=self.show_editor,
            on_open_settings=self.open_settings,
            on_close=self.hide_panel,
            on_auto_close=self._auto_hide_panel,
        )

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_panel(from_tray=True)
        elif reason == QSystemTrayIcon.ActivationReason.Context:
            self.tray_menu.popup(QCursor.pos())

    def toggle_panel(self, from_tray: bool = False) -> None:
        if not self.panel:
            return
        if self.panel.isVisible():
            self.hide_panel()
            return
        # If the panel was just closed by clicking the tray icon (ActivationChange
        # fires right before tray.activated), don't immediately bounce it back open.
        if from_tray and (time.monotonic() - self._last_auto_hide_ts) < 0.30:
            return
        self.show_panel()

    def show_panel(self) -> None:
        if not self.panel:
            return
        # prepare_for_display() refreshes the store and notifies ClipView once.
        self.store.prepare_for_display()
        self._position_panel()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()
        self.panel.focus_search()

    def _auto_hide_panel(self) -> None:
        self._last_auto_hide_ts = time.monotonic()
        self.hide_panel()

    def hide_panel(self) -> None:
        if self.panel and self.panel.isVisible():
            self.panel.hide()

    def _position_panel(self) -> None:
        """Always opens at the user's last dragged position, or consistent default top-right."""
        if not self.panel:
            return
        p_w = self.panel.width()
        p_h = self.panel.height()
        margin = self.panel.MARGIN
        gap = 6

        saved_pos = self.settings.panel_pos
        if saved_pos is not None:
            sx, sy = saved_pos
            center = QPoint(sx + p_w // 2, sy + p_h // 2)
            screen = self.qapp.screenAt(center) or self.qapp.primaryScreen()
            if not screen:
                self.panel.move(sx, sy)
                return
            screen_geo = screen.availableGeometry()
            x, y = sx, sy
        else:
            screen = self.qapp.primaryScreen()
            if not screen:
                return
            screen_geo = screen.availableGeometry()
            x = screen_geo.right() - p_w + margin - gap
            y = screen_geo.top() + gap - margin

        # Keep the visible card inside availableGeometry so it can never get lost off-screen
        min_x = screen_geo.left() + gap - margin
        max_x = screen_geo.right() - p_w + margin - gap
        min_y = screen_geo.top() + gap - margin
        max_y = screen_geo.bottom() - p_h + margin - gap

        x = max(min_x, min(x, max_x))
        y = max(min_y, min(y, max_y))
        self.panel.move(int(x), int(y))

    def paste(self, item: ClipItem, direct: bool = True) -> None:
        """Copies item and, if allowed, pastes directly into the target app."""
        self.hide_panel()
        # The password prompt and the clipboard both belong to the GUI thread.
        ready = self.store.unlocked(item)
        if not ready:
            return
        self.store.copy(ready)

        if not direct or not self.settings.auto_paste or not Clipboard.can_paste():
            return

        # Unregister the hotkey so the synthetic Ctrl+V can't trigger it, and give the
        # previous window a moment to take focus back; timers keep the UI responsive.
        HotKey.shared().unregister()

        def press():
            Clipboard.press_paste()
            QTimer.singleShot(150, lambda: HotKey.shared().register(self.settings.shortcut))

        QTimer.singleShot(80, press)

    def show_editor(self, item: ClipItem) -> None:
        self.hide_panel()
        ready = self.store.unlocked(item)
        if not ready:
            return

        def _on_editor_close():
            if self.editor_window:
                self.editor_window.close()
                self.editor_window = None

        self.editor_window = EditorView(
            store=self.store,
            item=ready,
            on_paste=lambda it: self.paste(it, direct=True),
            on_close=_on_editor_close,
        )
        self.editor_window.show()
        self.editor_window.raise_()
        self.editor_window.activateWindow()

    def open_settings(self) -> None:
        self.hide_panel()
        if not self.settings_window:
            self.settings_window = SettingsView(self.store)
        self.settings_window.show()
        self.settings_window.raise_()
        self.settings_window.activateWindow()

    def _toggle_pause(self) -> None:
        self.store.paused = not self.store.paused
        self.act_pause.setText("Resume Capturing" if self.store.paused else "Pause Capturing")
        if self.panel and self.panel.isVisible():
            self.panel.on_store_updated()

    def _on_screenshot_captured(self, path) -> None:
        main_thread.run_on_main(
            lambda: self.store.add_screenshot(path, copy_to_clipboard=self.settings.copy_screenshots)
        )

    def _on_clipboard_data_changed(self) -> None:
        self._poll_clipboard()

    def _poll_clipboard(self) -> None:
        if self.store.paused:
            return
        cb = self.qapp.clipboard()
        if not cb:
            return
        mime_data = cb.mimeData()
        if not mime_data:
            return

        formats = list(mime_data.formats()) if hasattr(mime_data, "formats") else []
        if not formats:
            return

        files = None
        if mime_data.hasUrls():
            files = [u.toLocalFile() for u in mime_data.urls() if u.isLocalFile()] or None

        text = mime_data.text() if (not files and mime_data.hasText()) else None

        img_data = None
        if not files and not text and mime_data.hasImage():
            img = cb.image()
            if not img.isNull():
                img_key = getattr(img, "cacheKey", lambda: None)()
                if img_key is None or img_key != self._last_img_cache_key:
                    from clipbar.qt import QByteArray, QBuffer
                    ba = QByteArray()
                    buf = QBuffer(ba)
                    buf.open(QBuffer.OpenModeFlag.WriteOnly)
                    img.save(buf, "PNG")
                    img_data = bytes(ba.data())
                    self._last_img_cache_key = img_key
            else:
                self._last_img_cache_key = None
        else:
            self._last_img_cache_key = None

        self.store.poll_clipboard(
            text=text,
            files=files,
            image_data=img_data,
            source=None,
            mime_types=formats,
        )

    def _on_setting_changed(self, key: str, value) -> None:
        if key == "draftsEnabled":
            if value:
                self.draft_watcher.start()
            else:
                self.draft_watcher.stop()
        elif key == "captureScreenshots":
            if value:
                self.screenshot_watcher.start()
            else:
                self.screenshot_watcher.stop()
        elif key == "shortcut":
            HotKey.shared().register(value)
        elif key in ("keepDays", "maxItems", "cleanPinned", "draftHours", "draftCount"):
            self.store.apply_limits()
            if self.panel and self.panel.isVisible():
                self.panel.on_store_updated()

    def _on_update_found(self, release: ReleaseInfo) -> None:
        self.act_update.setText(f"Update to v{release.version}…")
        try:
            self.tray.showMessage(
                "ClipBar Update Available",
                f"Version {release.version} is ready. Click here or open ClipBar to update.",
                QSystemTrayIcon.MessageIcon.Information,
                6000,
            )
        except Exception:
            pass

    def _on_tray_update_clicked(self) -> None:
        updater = Updater.shared()
        if updater.available:
            updater.install_update()
        else:
            self.open_settings()
            updater.check_now(manual=True)

    def quit(self) -> None:
        Updater.shared().stop()
        self.store.save(immediate=True)
        self.draft_watcher.stop()
        self.screenshot_watcher.stop()
        HotKey.shared().unregister()
        self.qapp.quit()
