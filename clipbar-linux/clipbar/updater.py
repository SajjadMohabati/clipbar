"""GitHub Releases version manager and fast one-click updater for ClipBar Linux."""

from __future__ import annotations
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from clipbar import __version__
from clipbar.main_thread import run_on_main

REPO = "SajjadMohabati/clipbar"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases?per_page=20"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
TAG_PREFIX = "linux-v"
USER_AGENT = f"ClipBar-Linux/{__version__}"


def parse_version(text: str) -> Tuple[int, ...]:
    """Parses 'linux-v1.2.3', 'v1.2', or '1.2.3' into a comparable int tuple."""
    cleaned = text.strip()
    if cleaned.startswith(TAG_PREFIX):
        cleaned = cleaned[len(TAG_PREFIX):]
    elif cleaned.startswith("v") or cleaned.startswith("V"):
        cleaned = cleaned[1:]
    nums = [int(p) for p in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_newer(remote_version: str, current_version: str = __version__) -> bool:
    """Returns True if remote_version is strictly newer than current_version."""
    r = list(parse_version(remote_version))
    c = list(parse_version(current_version))
    max_len = max(len(r), len(c))
    r.extend([0] * (max_len - len(r)))
    c.extend([0] * (max_len - len(c)))
    return tuple(r) > tuple(c)


@dataclass
class ReleaseInfo:
    version: str
    tag: str
    name: str
    notes: str
    html_url: str
    tarball_url: str
    deb_url: Optional[str] = None


def pick_latest_linux_release(releases: List[dict]) -> Optional[ReleaseInfo]:
    """Selects the highest-version non-draft, non-prerelease Linux release from GitHub API JSON."""
    best: Optional[ReleaseInfo] = None
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if not tag.startswith(TAG_PREFIX):
            continue
        ver = tag[len(TAG_PREFIX):]
        if not re.search(r"\d", ver):
            continue

        deb_url = None
        for asset in rel.get("assets") or []:
            name = str(asset.get("name") or "").lower()
            if name.endswith(".deb"):
                deb_url = asset.get("browser_download_url")
                break

        info = ReleaseInfo(
            version=ver,
            tag=tag,
            name=str(rel.get("name") or tag),
            notes=str(rel.get("body") or "").strip(),
            html_url=str(rel.get("html_url") or RELEASES_PAGE),
            tarball_url=str(rel.get("tarball_url") or ""),
            deb_url=deb_url,
        )
        if best is None or is_newer(info.version, best.version):
            best = info
    return best


class Updater:
    """Manages periodic GitHub release checks and fast one-click updates on Linux."""

    CHECK_INTERVAL_MS = 4 * 60 * 60 * 1000  # 4 hours
    INITIAL_DELAY_MS = 15 * 1000  # 15 seconds after launch

    _instance: Optional[Updater] = None

    @classmethod
    def shared(cls) -> Updater:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self.current_version: str = __version__
        self.available: Optional[ReleaseInfo] = None
        self.status: str = ""  # Human-readable status for Settings UI
        self.state: str = "idle"  # idle | checking | available | up_to_date | updating | error
        self._etag: Optional[str] = None
        self._listeners: List[Callable[[], None]] = []
        self._on_update_found: Optional[Callable[[ReleaseInfo], None]] = None
        self._on_restart_requested: Optional[Callable[[], None]] = None
        self._notified_tag: Optional[str] = None
        self._timer = None
        self._initial_timer = None
        self._lock = threading.Lock()

    def add_listener(self, cb: Callable[[], None]) -> None:
        if cb not in self._listeners:
            self._listeners.append(cb)

    def remove_listener(self, cb: Callable[[], None]) -> None:
        if cb in self._listeners:
            self._listeners.remove(cb)

    def _notify(self) -> None:
        def _fire():
            for cb in list(self._listeners):
                try:
                    cb()
                except Exception:
                    pass
        run_on_main(_fire)

    def start(
        self,
        on_update_found: Optional[Callable[[ReleaseInfo], None]] = None,
        on_restart_requested: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_update_found = on_update_found
        self._on_restart_requested = on_restart_requested

        from clipbar.qt import QTimer
        if self._timer is None:
            self._timer = QTimer()
            self._timer.timeout.connect(self._scheduled_check)
            self._timer.start(self.CHECK_INTERVAL_MS)

        if self._initial_timer is None:
            self._initial_timer = QTimer()
            self._initial_timer.setSingleShot(True)
            self._initial_timer.timeout.connect(self._scheduled_check)
            self._initial_timer.start(self.INITIAL_DELAY_MS)

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if self._initial_timer is not None:
            self._initial_timer.stop()
            self._initial_timer = None

    def _scheduled_check(self) -> None:
        from clipbar.settings import Settings
        if Settings.shared().auto_check_updates:
            self.check_now(manual=False)

    def check_now(self, manual: bool = True) -> None:
        with self._lock:
            if self.state in ("checking", "updating"):
                return
            self.state = "checking"
            self.status = "Checking for updates…"
        self._notify()

        def worker():
            try:
                headers = {
                    "Accept": "application/vnd.github+json",
                    "User-Agent": USER_AGENT,
                }
                if self._etag and not manual:
                    headers["If-None-Match"] = self._etag

                req = urllib.request.Request(RELEASES_API, headers=headers)
                with urllib.request.urlopen(req, timeout=12) as resp:
                    etag = resp.headers.get("ETag")
                    if etag:
                        self._etag = etag
                    payload = json.loads(resp.read().decode("utf-8"))

                latest = pick_latest_linux_release(payload if isinstance(payload, list) else [])
                if latest and is_newer(latest.version, self.current_version):
                    self.available = latest
                    self.state = "available"
                    self.status = f"Update available: v{latest.version}"
                    self._notify()
                    if self._on_update_found and (manual or self._notified_tag != latest.tag):
                        self._notified_tag = latest.tag
                        run_on_main(lambda: self._on_update_found(latest))
                else:
                    self.available = None
                    self.state = "up_to_date"
                    self.status = f"ClipBar v{self.current_version} is up to date."
                    self._notify()
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    # Not modified since last check
                    if self.available:
                        self.state = "available"
                        self.status = f"Update available: v{self.available.version}"
                    else:
                        self.state = "up_to_date"
                        self.status = f"ClipBar v{self.current_version} is up to date."
                else:
                    self.state = "error"
                    self.status = f"Couldn't check for updates (HTTP {e.code})."
                self._notify()
            except Exception:
                self.state = "error"
                self.status = "Couldn't reach GitHub. Check your internet connection."
                self._notify()

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _is_local_install() -> bool:
        """True if ClipBar is installed in ~/.local/lib/clipbar (fast no-sudo update)."""
        local_lib = (Path.home() / ".local" / "lib" / "clipbar").resolve()
        current_pkg = Path(__file__).resolve().parent
        try:
            current_pkg.relative_to(local_lib)
            return True
        except ValueError:
            return local_lib.exists()

    def install_update(self) -> None:
        """Downloads and installs the available release, then restarts ClipBar."""
        rel = self.available
        if not rel:
            self.check_now(manual=True)
            return

        with self._lock:
            if self.state == "updating":
                return
            self.state = "updating"
            self.status = f"Downloading v{rel.version}…"
        self._notify()

        def worker():
            try:
                if self._is_local_install() and rel.tarball_url:
                    self._install_from_tarball(rel)
                elif rel.deb_url and shutil.which("pkexec") and shutil.which("apt"):
                    self._install_from_deb(rel)
                else:
                    # Fallback: open release page in browser
                    subprocess.Popen(["xdg-open", rel.html_url])
                    self.state = "available"
                    self.status = f"Opened v{rel.version} download page."
                    self._notify()
                    return

                self.state = "up_to_date"
                self.status = f"Updated to v{rel.version}! Restarting…"
                self._notify()
                run_on_main(self._relaunch)
            except Exception as exc:
                self.state = "error"
                self.status = f"Update failed: {exc}"
                self._notify()

        threading.Thread(target=worker, daemon=True).start()

    def _download(self, url: str, dest: Path) -> None:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=45) as resp, open(dest, "wb") as out:
            shutil.copyfileobj(resp, out)

    def _install_from_tarball(self, rel: ReleaseInfo) -> None:
        with tempfile.TemporaryDirectory(prefix="clipbar-update-") as tmp:
            tmp_path = Path(tmp)
            tar_file = tmp_path / "release.tar.gz"
            self._download(rel.tarball_url, tar_file)

            self.status = f"Installing v{rel.version}…"
            self._notify()

            extract_dir = tmp_path / "src"
            extract_dir.mkdir()
            with tarfile.open(tar_file, "r:gz") as tf:
                if sys.version_info >= (3, 12):
                    tf.extractall(extract_dir, filter="data")
                else:
                    tf.extractall(extract_dir)

            # Locate clipbar-linux inside the extracted GitHub tarball root
            roots = [p for p in extract_dir.iterdir() if p.is_dir()]
            if not roots:
                raise RuntimeError("Invalid release archive.")
            linux_root = roots[0] / "clipbar-linux"
            if not (linux_root / "clipbar").is_dir():
                raise RuntimeError("Linux package not found in release archive.")

            lib_dir = Path.home() / ".local" / "lib" / "clipbar"
            bin_dir = Path.home() / ".local" / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            lib_dir.parent.mkdir(parents=True, exist_ok=True)

            staging = lib_dir.with_name("clipbar.new")
            backup = lib_dir.with_name("clipbar.old")
            if staging.exists():
                shutil.rmtree(staging)
            if backup.exists():
                shutil.rmtree(backup)

            staging.mkdir(parents=True)
            shutil.copytree(linux_root / "clipbar", staging / "clipbar")
            if (linux_root / "resources").is_dir():
                shutil.copytree(linux_root / "resources", staging / "resources")

            # Atomic swap with rollback on failure
            try:
                if lib_dir.exists():
                    lib_dir.rename(backup)
                staging.rename(lib_dir)
                if backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)
            except Exception:
                if backup.exists() and not lib_dir.exists():
                    backup.rename(lib_dir)
                raise

            # Refresh launcher script
            launcher = bin_dir / "clipbar"
            launcher.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                f'sys.path.insert(0, "{lib_dir}")\n'
                "from clipbar.main import main\n"
                "sys.exit(main())\n",
                encoding="utf-8",
            )
            launcher.chmod(0o755)

            # Refresh icon if included
            svg_src = linux_root / "resources" / "clipbar.svg"
            if svg_src.exists():
                icon_dir = Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps"
                icon_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(svg_src, icon_dir / "clipbar.svg")

            # Refresh GNOME Shell extension if installed
            ext_uuid = "clipbar@sajjadmohabati.github.io"
            ext_src = linux_root / "gnome-extension" / ext_uuid
            ext_dst = Path.home() / ".local" / "share" / "gnome-shell" / "extensions" / ext_uuid
            if ext_src.is_dir() and ext_dst.is_dir():
                for fname in ("extension.js", "metadata.json"):
                    src_f = ext_src / fname
                    if src_f.exists():
                        shutil.copyfile(src_f, ext_dst / fname)
                tray_svg = linux_root / "resources" / "clipbar-tray.svg"
                if tray_svg.exists():
                    shutil.copyfile(tray_svg, ext_dst / "clipbar-tray.svg")

    def _install_from_deb(self, rel: ReleaseInfo) -> None:
        deb_path = Path(tempfile.gettempdir()) / f"clipbar-{rel.version}.deb"
        self._download(rel.deb_url, deb_path)
        self.status = f"Installing v{rel.version} (.deb)…"
        self._notify()
        res = subprocess.run(["pkexec", "apt", "install", "-y", str(deb_path)], check=False)
        try:
            deb_path.unlink(missing_ok=True)
        except Exception:
            pass
        if res.returncode != 0:
            raise RuntimeError("Package installation was cancelled or failed.")

    def _relaunch(self) -> None:
        """Spawns the updated ClipBar after a short delay and quits the current instance."""
        exe = str(Path.home() / ".local" / "bin" / "clipbar")
        if not Path(exe).exists():
            exe = shutil.which("clipbar") or sys.executable
        cmd = f'sleep 0.6 && "{exe}" >/dev/null 2>&1 &'
        subprocess.Popen(["/bin/sh", "-c", cmd], start_new_session=True)
        if self._on_restart_requested:
            self._on_restart_requested()
