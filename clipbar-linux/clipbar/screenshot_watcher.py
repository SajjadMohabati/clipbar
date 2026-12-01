"""Watches system screenshot directory matching ScreenshotWatcher.swift."""

from __future__ import annotations
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Set


class ScreenshotWatcher:
    """Detects new screenshots on Linux (GNOME/Ubuntu, KDE, XFCE) using QFileSystemWatcher."""

    _IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
    _cached_pictures_dir: Optional[Path] = None

    def __init__(self, on_screenshot: Callable[[Path], None]) -> None:
        self.on_screenshot = on_screenshot
        self._running = False
        self._watcher = None
        self._thread: Optional[threading.Thread] = None
        self._seen: Set[str] = set()
        self._start_time: float = time.time()
        self._current_folder: Optional[Path] = None

    @classmethod
    def _get_pictures_dir(cls) -> Path:
        """Resolves XDG PICTURES dir once and caches it (never spawns subprocess in a loop)."""
        if cls._cached_pictures_dir is not None:
            return cls._cached_pictures_dir
        pictures_dir = Path.home() / "Pictures"
        try:
            res = subprocess.run(
                ["xdg-user-dir", "PICTURES"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                pictures_dir = Path(res.stdout.strip())
        except Exception:
            pass
        cls._cached_pictures_dir = pictures_dir
        return pictures_dir

    @classmethod
    def get_screenshot_folder(cls) -> Path:
        """Determines screenshot folder for GNOME, KDE, or generic XDG."""
        pictures_dir = cls._get_pictures_dir()
        gnome_screenshots = pictures_dir / "Screenshots"
        if gnome_screenshots.exists():
            return gnome_screenshots
        if pictures_dir.exists():
            return pictures_dir
        return Path.home()

    def _seed_folder(self, folder: Path) -> None:
        if not folder.exists():
            return
        try:
            for f in folder.iterdir():
                if f.is_file() and f.suffix.lower() in self._IMAGE_EXTS:
                    self._seen.add(str(f.resolve()))
        except Exception:
            pass

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._start_time = time.time()
        self._current_folder = self.get_screenshot_folder()
        self._seed_folder(self._current_folder)

        # Prefer event-driven QFileSystemWatcher (0% idle CPU) when Qt is active.
        try:
            from clipbar.qt import QApplication, QtCore
            if QApplication.instance() is not None and QtCore is not None:
                self._watcher = QtCore.QFileSystemWatcher()
                paths = []
                if self._current_folder.exists():
                    paths.append(str(self._current_folder))
                pictures_dir = self._get_pictures_dir()
                if pictures_dir.exists() and str(pictures_dir) not in paths:
                    paths.append(str(pictures_dir))
                if paths:
                    self._watcher.addPaths(paths)
                self._watcher.directoryChanged.connect(self._on_directory_changed)
                return
        except Exception:
            self._watcher = None

        # Headless fallback (rare) with low-frequency polling and no subprocesses.
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._watcher is not None:
            try:
                self._watcher.directoryChanged.disconnect(self._on_directory_changed)
            except Exception:
                pass
            self._watcher.deleteLater()
            self._watcher = None
        self._thread = None

    def _on_directory_changed(self, _changed_path: str) -> None:
        if not self._running:
            return
        latest = self.get_screenshot_folder()
        if latest != self._current_folder:
            self._current_folder = latest
            if self._watcher is not None and latest.exists():
                self._watcher.addPath(str(latest))
        self._scan_current_folder()

    def _scan_current_folder(self) -> None:
        if not self._current_folder or not self._current_folder.exists():
            return
        try:
            for f in self._current_folder.iterdir():
                if not self._running:
                    break
                if f.is_file() and f.suffix.lower() in self._IMAGE_EXTS:
                    abs_p = str(f.resolve())
                    if abs_p not in self._seen:
                        self._seen.add(abs_p)
                        try:
                            mtime = f.stat().st_mtime
                            if mtime >= self._start_time - 5:
                                self.on_screenshot(f)
                        except Exception:
                            pass
        except Exception:
            pass

    def _run_loop(self) -> None:
        while self._running:
            time.sleep(3.0)
            if not self._running:
                break
            latest = self.get_screenshot_folder()
            if latest != self._current_folder:
                self._current_folder = latest
            self._scan_current_folder()
