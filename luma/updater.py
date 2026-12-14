"""Auto-update for Luma Player: check GitHub Releases, download the installer inside the app,
install it silently and restart.

  UpdateCheckWorker      - asks GitHub for the latest release (the .exe installer asset included)
  UpdateDownloadWorker   - streams the installer into %TEMP% in 8 KB chunks, with progress
  UpdateNotificationBanner - the Liquid Glass strip at the top of the player:
                           available -> downloading (glass progress bar) -> ready to install
  UpdateDetailsDialog    - release notes, Skip / Remind me later / Update Now
  launch_installer()     - writes %TEMP%\\luma_updater.bat (waits for Luma to exit, runs the Inno
                           Setup installer silently, starts Luma again, deletes itself) and
                           starts it hidden

Nothing here ever opens a web browser.
"""

import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from PyQt5.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen
from PyQt5.QtWidgets import (
    QDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from .motion import Glide, Motion, clamp
from .util import DaemonWorker
from .widgets import PillButton

# ඔබේ GitHub repository එක (උදා: "hansaka/luma-video-player") මෙතැනට යොදන්න:
GITHUB_REPO = "hansaka11/luma-video-player"

# විකල්ප: ඔබේම server එකක version.json ගොනුවක් භාවිතා කරන්නේ නම් එහි URL එක මෙතැනට දෙන්න
# (GitHub Releases භාවිතා කරන්නේ නම් මෙය "" ලෙසම තබන්න)
CUSTOM_UPDATE_JSON_URL = ""

MAX_REPLY_BYTES = 2_000_000
CHUNK = 8192
MIN_INSTALLER_BYTES = 1024 * 1024      # anything smaller is an error page, not an installer
USER_AGENT = "LumaPlayer-AutoUpdater/1.1"
SCRIPT_NAME = "luma_updater.bat"
INSTALLER_ARGS = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS"


def _ssl_context():
    """Creates an SSL context that works reliably inside frozen PyInstaller builds on Windows."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def parse_version(ver_str):
    """'v1.2.0' හෝ '1.2.0-beta' වැනි version strings සංසන්දනය කළ හැකි tuple එකක් බවට පත් කරයි."""
    if not ver_str:
        return (0, 0, 0)
    cleaned = str(ver_str).strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", cleaned)]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums[:4])


def is_newer_version(latest_str, current_str):
    return parse_version(latest_str) > parse_version(current_str)


def _font(pixel_size, weight=QFont.Normal):
    font = QFont()
    font.setPixelSize(int(pixel_size))
    font.setWeight(weight)
    return font


def format_mb(n):
    return "%.1f" % (max(0, n) / (1024.0 * 1024.0))


def progress_text(done, total):
    """'Downloading update... 42% (18.4 / 43.8 MB)'."""
    if total > 0:
        pct = int(clamp(done / float(total)) * 100)
        return "Downloading update... %d%% (%s / %s MB)" % (pct, format_mb(done), format_mb(total))
    return "Downloading update... %s MB" % format_mb(done)


def pick_installer(assets):
    """The Windows setup .exe among a release's assets: (url, size, name), or None.

    A name with 'setup' or 'install' in it wins over any other .exe (e.g. a portable build)."""
    best, best_score = None, -1
    for asset in assets or []:
        name = str(asset.get("name", ""))
        url = asset.get("browser_download_url")
        if not url or not name.lower().endswith(".exe"):
            continue
        low = name.lower()
        score = 2 if ("setup" in low or "install" in low) else 1
        if score > best_score:
            best, best_score = (str(url), int(asset.get("size") or 0), name), score
    return best


def safe_file_name(name, fallback="LumaPlayer-Setup.exe"):
    name = os.path.basename(str(name or "")).strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    if not name.lower().endswith(".exe"):
        name = fallback
    return name or fallback


def installer_path(name):
    return os.path.join(tempfile.gettempdir(), safe_file_name(name))


def is_frozen():
    """True in the installed LumaPlayer.exe (PyInstaller / Nuitka / cx_Freeze), False for `python player.py`."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def current_exe():
    return os.path.abspath(sys.executable)


def looks_like_installer(path, expected_size=0):
    """Size above 1 MB (and equal to the release's size when known) and a Windows 'MZ' header."""
    try:
        size = os.path.getsize(path)
        if size <= MIN_INSTALLER_BYTES or (expected_size and size != expected_size):
            return False
        with open(path, "rb") as handle:
            return handle.read(2) == b"MZ"
    except OSError:
        return False


# ---------------------------------------------------------------- checking
class UpdateCheckWorker(DaemonWorker):
    """Looks for a newer version in the background so the window never waits for the network.

    It runs on a daemon thread: closing the player while a check is still in flight just drops it,
    instead of aborting with 'QThread: Destroyed while thread is still running'."""

    updateAvailable = pyqtSignal(dict)
    upToDate = pyqtSignal(str)
    checkFailed = pyqtSignal(str)

    def __init__(self, current_version, manual=False, parent=None):
        super().__init__(parent)
        self.current_version = str(current_version)
        self.manual = manual

    def run(self):
        try:
            if CUSTOM_UPDATE_JSON_URL:
                info = self._fetch_custom_json(CUSTOM_UPDATE_JSON_URL)
            else:
                if not GITHUB_REPO or "YOUR_USERNAME" in GITHUB_REPO:
                    if self.manual and not self._cancelled:
                        self.checkFailed.emit("Update repository URL is not configured yet.")
                    return
                info = self._fetch_github_release(GITHUB_REPO)
            if self._cancelled:
                return

            latest = info.get("version", "")
            if latest and is_newer_version(latest, self.current_version):
                self.updateAvailable.emit(info)
            else:
                self.upToDate.emit(self.current_version)
        except urllib.error.HTTPError as exc:
            if self.manual and not self._cancelled:
                if exc.code == 404:
                    self.checkFailed.emit("No published release was found yet.")
                else:
                    self.checkFailed.emit(f"The update server answered HTTP {exc.code}.")
        except Exception as exc:
            if self.manual and not self._cancelled:
                self.checkFailed.emit(str(exc))

    @staticmethod
    def release_info(data, repo=GITHUB_REPO):
        """GitHub's release JSON -> what the player needs (the installer asset included)."""
        tag = str(data.get("tag_name") or data.get("name") or "").strip()
        version = tag.lstrip("vV")
        html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases")
        notes = str(data.get("body") or "Bug fixes and performance improvements.").strip()
        installer = pick_installer(data.get("assets", []))
        url, size, name = installer if installer else ("", 0, "")
        return {
            "version": version,
            "tag": tag or f"v{version}",
            "download_url": url or html_url,
            "release_url": html_url,
            "notes": notes,
            "installer_url": url,
            "installer_size": size,
            "installer_name": name,
        }

    def _fetch_github_release(self, repo):
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=6, context=_ssl_context()) as resp:
            data = json.loads(resp.read(MAX_REPLY_BYTES).decode("utf-8"))
        return self.release_info(data, repo)

    def _fetch_custom_json(self, json_url):
        req = urllib.request.Request(json_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=6, context=_ssl_context()) as resp:
            data = json.loads(resp.read(MAX_REPLY_BYTES).decode("utf-8"))

        version = str(data.get("version", "")).strip().lstrip("vV")
        url = str(data.get("installer_url") or data.get("download_url") or data.get("url") or "")
        notes = str(data.get("notes") or data.get("changelog") or "").strip()
        is_exe = url.lower().split("?")[0].endswith(".exe")
        return {
            "version": version,
            "tag": f"v{version}",
            "download_url": url,
            "release_url": url,
            "notes": notes,
            "installer_url": url if is_exe else "",
            "installer_size": int(data.get("size") or data.get("installer_size") or 0),
            "installer_name": os.path.basename(url.split("?")[0]) if is_exe else "",
        }


# ---------------------------------------------------------------- downloading
class UpdateDownloadWorker(DaemonWorker):
    """Streams the installer to %TEMP%\\<name>.exe (via a .part file) in 8 KB chunks.

    A daemon thread, like the checker: quitting mid-download just drops it (a QThread still
    running at exit would abort the app). An installer already downloaded earlier and intact is
    used again without downloading."""

    progress = pyqtSignal(int, int)    # (bytes done, total bytes; 0 = unknown)
    finished = pyqtSignal(str)         # the installer's path
    failed = pyqtSignal(str)

    EMIT_EVERY = 0.08                  # seconds between progress signals

    def __init__(self, url, expected_size=0, dest="", parent=None):
        super().__init__(parent)
        self.url = url
        self.expected_size = int(expected_size or 0)
        self.dest = dest or installer_path(os.path.basename(url.split("?")[0]))

    def run(self):
        dest, part = self.dest, self.dest + ".part"
        if looks_like_installer(dest, self.expected_size):
            size = os.path.getsize(dest)
            self.progress.emit(size, size)
            self.finished.emit(dest)
            return
        try:
            req = urllib.request.Request(self.url, headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"})
            with urllib.request.urlopen(req, timeout=20, context=_ssl_context()) as resp:
                total = int(resp.headers.get("Content-Length") or 0) or self.expected_size
                done, last = 0, 0.0
                with open(part, "wb") as handle:
                    while True:
                        if self._cancelled:
                            raise _Cancelled()
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        handle.write(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if now - last >= self.EMIT_EVERY:
                            last = now
                            self.progress.emit(done, total)
            self.progress.emit(done, total or done)
            if total and done != total:
                raise IOError("the download stopped early (%s of %s MB)" % (format_mb(done), format_mb(total)))
            if not looks_like_installer(part, self.expected_size):
                raise IOError("the downloaded file is not a valid installer")
            os.replace(part, dest)
        except _Cancelled:
            _remove(part)
            return
        except Exception as exc:
            _remove(part)
            if not self._cancelled:
                self.failed.emit(str(exc) or exc.__class__.__name__)
            return
        if not self._cancelled:
            self.finished.emit(dest)


class _Cancelled(Exception):
    pass


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------- installing
def updater_script(pid, installer, app_exe):
    """The batch file that installs after Luma has closed. Paths are quoted; % is doubled so a
    folder name with % in it survives; chcp 65001 keeps non-English (e.g. Sinhala) user folders
    working. System tools are called by full path, so a Unix find.exe on PATH cannot interfere."""
    def esc(value):
        return str(value).replace("%", "%%")
    sysdir = r"%SystemRoot%\System32"
    return "\r\n".join([
        "@echo off",
        "chcp 65001 >nul",
        "setlocal EnableExtensions DisableDelayedExpansion",
        'set "PID=%d"' % int(pid),
        'set "INSTALLER=%s"' % esc(installer),
        'set "APP=%s"' % esc(app_exe),
        "set /a TRIES=0",
        ":wait",
        r'"%s\tasklist.exe" /FI "PID eq %%PID%%" /NH 2>nul | "%s\find.exe" "%%PID%%" >nul' % (sysdir, sysdir),
        "if errorlevel 1 goto install",
        "set /a TRIES+=1",
        "if %TRIES% GEQ 120 goto install",
        r'"%s\PING.EXE" -n 2 127.0.0.1 >nul' % sysdir,     # a 1 s sleep that needs no console
        "goto wait",
        ":install",
        'start "" /wait "%%INSTALLER%%" %s' % INSTALLER_ARGS,
        'if exist "%APP%" start "" "%APP%"',
        'del /f /q "%INSTALLER%" >nul 2>&1',
        '(goto) 2>nul & del /f /q "%~f0"',
        "",
    ])


def launch_installer(installer, pid=None, app_exe=None):
    """Write %TEMP%\\luma_updater.bat and start it hidden. Returns the script path.

    CREATE_NO_WINDOW (not DETACHED_PROCESS): a detached cmd.exe has no console at all, so every
    tool it runs (tasklist, find, ping) would pop up a console window of its own. A hidden
    console is shared by all of them, and the script still outlives Luma. It also tries to
    break away from a job object, so a launcher that kills its children cannot take it along."""
    pid = os.getpid() if pid is None else pid
    app_exe = app_exe or current_exe()
    script = os.path.join(tempfile.gettempdir(), SCRIPT_NAME)
    with open(script, "w", encoding="utf-8", newline="") as handle:
        handle.write(updater_script(pid, installer, app_exe))
    if not sys.platform.startswith("win"):
        raise OSError("installing updates needs Windows")
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0   # SW_HIDE
    args = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe"), "/d", "/c", script]
    for flags in (no_window | group | breakaway, no_window | group):
        try:
            subprocess.Popen(args, creationflags=flags, startupinfo=info, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             cwd=tempfile.gettempdir())
            return script
        except OSError:
            continue      # not allowed to leave the job: start it inside
    raise OSError("could not start the update helper")


# ---------------------------------------------------------------- the glass progress bar
class GlassProgressBar(QWidget):
    """A thin Liquid Glass track with an accent fill that glides to each new value."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(10)
        self.setMinimumWidth(140)
        self.accent = QColor("#FFB300")
        self.light = False
        self._value = Glide(0.0, self)
        self._value.changed.connect(lambda _v: self.update())

    def set_fraction(self, fraction, animate=True):
        fraction = clamp(fraction)
        if animate and Motion.enabled and self.isVisible():
            self._value.spring(fraction, 0.30, 1.0)
        else:
            self._value.set(fraction)
            self.update()

    def fraction(self):
        return self._value.value

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        track = QRectF(self.rect()).adjusted(0.5, 1.5, -0.5, -1.5)
        r = track.height() / 2.0
        # the glass groove
        p.setPen(QPen(QColor(0, 0, 0, 40) if self.light else QColor(255, 255, 255, 40), 1.0))
        p.setBrush(QColor(0, 0, 0, 22) if self.light else QColor(255, 255, 255, 20))
        p.drawRoundedRect(track, r, r)
        k = self._value.value
        if k <= 0.002:
            return
        fill = QRectF(track.left(), track.top(), max(track.height(), track.width() * k), track.height())
        grad = QLinearGradient(fill.topLeft(), fill.topRight())
        grad.setColorAt(0.0, self.accent.darker(115))
        grad.setColorAt(1.0, self.accent.lighter(118))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawRoundedRect(fill, r, r)
        # specular line along the top of the fill, and a soft bloom at its leading edge
        p.setPen(QPen(QColor(255, 255, 255, 120), 1.0))
        p.drawLine(QPointF(fill.left() + r, fill.top() + 1.2), QPointF(fill.right() - r, fill.top() + 1.2))
        glow = QColor(self.accent)
        glow.setAlpha(90)
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(fill.right() - r, fill.center().y()), r + 2.5, r + 2.5)


# ---------------------------------------------------------------- the banner
class UpdateNotificationBanner(QFrame):
    """Player එකේ ඉහළින් දිස්වන සිනිඳු Update Notification තීරුව - a Liquid Glass strip.

    States: "available" (What's New / Update Now), "downloading" (glass progress bar, Cancel),
    "ready" (Restart & Install Now / Install on Exit), "scheduled" (installs when Luma closes)
    and "source" (downloaded, but running from source: shows the installer instead).

    The bar grows out of the top edge and folds away the same way; with animations off it simply
    appears and disappears."""

    detailsClicked = pyqtSignal()
    downloadClicked = pyqtSignal()        # "Update Now"
    cancelClicked = pyqtSignal()
    restartClicked = pyqtSignal()         # "Restart & Install Now"
    installOnExitClicked = pyqtSignal()
    revealClicked = pyqtSignal()          # source mode: show the installer in Explorer
    dismissed = pyqtSignal()

    HEIGHT = 46
    INSET_X = 8
    INSET_Y = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self.accent_color = QColor("#FFB300")
        self._info = {}
        self._state = "hidden"
        self._fx = None
        self._open = Glide(0.0, self)
        self._open.changed.connect(self._on_open)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setStyleSheet("UpdateNotificationBanner { background: transparent; border: none; }")
        self._row = QWidget(self)      # the content keeps its size; the frame around it opens and closes
        layout = QHBoxLayout(self._row)
        layout.setContentsMargins(self.INSET_X + 14, self.INSET_Y + 5, self.INSET_X + 10, self.INSET_Y + 5)
        layout.setSpacing(10)

        self.badge_lbl = QLabel("UPDATE AVAILABLE")
        self.badge_lbl.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.badge_lbl)

        self.msg_lbl = QLabel("")
        layout.addWidget(self.msg_lbl, 1)

        self.progress = GlassProgressBar()
        self.progress.setFixedWidth(220)
        self.progress.hide()
        layout.addWidget(self.progress)

        def pill(text, kind, slot, pad=11, weight=QFont.DemiBold):
            button = PillButton(text, kind, self.accent_color, radius=8.0, pad=pad)
            button.setFont(_font(11, weight))
            button.setFixedHeight(28)
            button.clicked.connect(slot)
            layout.addWidget(button)
            return button

        self.notes_btn = pill("What's New", "glass", self.detailsClicked.emit)
        self.download_btn = pill("Update Now", "accent", self.downloadClicked.emit, 13, QFont.ExtraBold)
        self.cancel_btn = pill("Cancel", "glass", self.cancelClicked.emit)
        self.restart_btn = pill("Restart & Install Now", "accent", self.restartClicked.emit, 13, QFont.ExtraBold)
        self.exit_btn = pill("Install on Exit", "glass", self.installOnExitClicked.emit)
        self.reveal_btn = pill("Show Installer", "accent", self.revealClicked.emit, 13, QFont.ExtraBold)

        self.close_btn = PillButton("✕", "quiet", self.accent_color, radius=8.0, pad=6)
        self.close_btn.setFont(_font(12, QFont.Bold))
        self.close_btn.setFixedSize(28, 28)
        self.close_btn.setToolTip("Dismiss notification")
        self.close_btn.clicked.connect(self._on_dismiss)
        layout.addWidget(self.close_btn)

        self.setFixedHeight(0)
        self.hide()
        self._set_state("available")
        self._apply_styles()

    # ------------------------------------------------------------ states
    def state(self):
        return self._state

    def _set_state(self, state):
        self._state = state
        shown = {
            "available": (self.notes_btn, self.download_btn, self.close_btn),
            "downloading": (self.progress, self.cancel_btn),
            "ready": (self.restart_btn, self.exit_btn, self.close_btn),
            "scheduled": (self.restart_btn, self.close_btn),
            "source": (self.reveal_btn, self.close_btn),
        }.get(state, ())
        for widget in (self.progress, self.notes_btn, self.download_btn, self.cancel_btn,
                       self.restart_btn, self.exit_btn, self.reveal_btn, self.close_btn):
            widget.setVisible(widget in shown)
        self.badge_lbl.setText({
            "available": "UPDATE AVAILABLE",
            "downloading": "DOWNLOADING",
            "ready": "READY TO INSTALL",
            "scheduled": "INSTALLS ON EXIT",
            "source": "DOWNLOADED",
        }.get(state, "UPDATE"))
        self.restart_btn.setText("Restart & Install Now" if state == "ready" else "Restart Now")

    def show_update(self, info, current_version):
        self._info = dict(info)
        new_ver = info.get("version", "")
        self._set_state("available")
        self.msg_lbl.setText(f"Luma Player v{new_ver} is available!  (Current: v{current_version})")
        self._reveal()

    def show_downloading(self, done=0, total=0):
        self._set_state("downloading")
        self.progress.set_fraction(0.0, animate=False)
        self.set_progress(done, total)
        self._reveal()

    def set_progress(self, done, total):
        self.msg_lbl.setText(progress_text(done, total))
        if total > 0:
            self.progress.set_fraction(done / float(total))

    def show_ready(self, version, can_install=True, path=""):
        if can_install:
            self._set_state("ready")
            self.msg_lbl.setText(f"Update v{version} is ready! Restart Luma Player to complete installation.")
        else:
            self._set_state("source")
            self.msg_lbl.setText(
                f"Update v{version} downloaded. Running from source (python player.py), so it is not "
                f"installed automatically: {os.path.basename(path)}")
        self._reveal()

    def show_scheduled(self, version):
        self._set_state("scheduled")
        self.msg_lbl.setText(f"Update v{version} will install when you close Luma Player.")
        self._reveal()

    # ------------------------------------------------------------ showing and hiding
    def _reveal(self):
        if self.isHidden():
            self._open.set(0.0)
            self.show()
        self.raise_()
        self._animate_to(1.0)

    def dismiss(self):
        """Fold the banner away (the `dismissed` signal is for the close button only)."""
        if not self.isHidden():
            self._animate_to(0.0)

    def _on_dismiss(self):
        self.dismiss()
        self.dismissed.emit()

    def _animate_to(self, target):
        if Motion.enabled and self._fx is None:
            self._fx = QGraphicsOpacityEffect(self._row)
            self._row.setGraphicsEffect(self._fx)
        self._open.spring(target, 0.34, 1.0)
        if not self._open.animating():
            self._on_open(self._open.value)       # animations off: nothing will tick, settle now

    def _on_open(self, value):
        value = clamp(value)
        height = int(round(self.HEIGHT * value))
        if height != self.height():
            self.setFixedHeight(height)
        if self._fx is not None:
            self._fx.setOpacity(clamp((value - 0.2) / 0.8))
        settled = abs(value - self._open.target) < 0.004
        if settled and self._open.target >= 1.0:
            self.setFixedHeight(self.HEIGHT)
            self._drop_effect()
        elif settled and self._open.target <= 0.0:
            self._drop_effect()
            self.setFixedHeight(0)
            self.hide()

    def _drop_effect(self):
        if self._fx is not None:
            self._fx = None
            self._row.setGraphicsEffect(None)       # an idle banner costs nothing

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # the content's bottom edge follows the frame's: it slides down as the frame grows
        self._row.setGeometry(0, self.height() - self.HEIGHT, self.width(), self.HEIGHT)

    # ------------------------------------------------------------ look
    def paintEvent(self, _):
        """A glass card that slides with the content (theme palette, Liquid Glass layers)."""
        if self.height() <= 2:
            return
        from .overlay import glass_surface, paint_glass_rim
        from .theme import GLASS_ALPHA, is_light, rpx

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        top = self.height() - self.HEIGHT
        card = QRectF(self.INSET_X, top + self.INSET_Y, self.width() - 2 * self.INSET_X, self.HEIGHT - 2 * self.INSET_Y)
        if card.width() < 20:
            return
        radius = min(card.height() / 2.0, max(4.0, rpx("rpanel")))
        light = is_light()
        p.drawPixmap(card.topLeft(), glass_surface(card.width(), card.height(), radius, self.devicePixelRatioF(),
                                                   GLASS_ALPHA["panel"], accent=self.accent_color, light=light))
        tint = QColor(self.accent_color)
        tint.setAlpha(22)
        p.setPen(Qt.NoPen)
        p.setBrush(tint)
        p.drawRoundedRect(card, radius, radius)
        paint_glass_rim(p, card, radius, accent=self.accent_color, level=0.25, light=light)

    def set_theme_accent(self, color_or_name):
        if isinstance(color_or_name, QColor):
            self.accent_color = color_or_name
        elif str(color_or_name).lower() == "japanese_red":
            self.accent_color = QColor("#E60012")
        elif str(color_or_name).lower() == "amber":
            self.accent_color = QColor("#FFB300")
        else:
            self.accent_color = QColor(str(color_or_name))
        self._apply_styles()

    def _apply_styles(self):
        try:
            from .theme import is_light
            light = is_light()
        except Exception:
            light = False
        hex_col = self.accent_color.name()
        r, g, b = self.accent_color.red(), self.accent_color.green(), self.accent_color.blue()
        text = "#1f1b17" if light else "#F3F4F8"
        self.msg_lbl.setStyleSheet("color: %s; font-size: 12px; font-weight: 600; background: transparent;" % text)
        self.badge_lbl.setStyleSheet(
            f"""
            QLabel {{
                background-color: rgba({r}, {g}, {b}, 45);
                color: {hex_col};
                border: 1px solid rgba({r}, {g}, {b}, 120);
                border-radius: 5px;
                padding: 2px 8px;
                font-size: 10px;
                font-weight: 800;
                letter-spacing: 0.5px;
            }}
            """
        )
        self.progress.accent = QColor(self.accent_color)
        self.progress.light = light
        for button in (self.notes_btn, self.download_btn, self.cancel_btn, self.restart_btn,
                       self.exit_btn, self.reveal_btn, self.close_btn):
            button.set_accent(self.accent_color)
        self.update()


# ---------------------------------------------------------------- the release notes dialog
class UpdateDetailsDialog(QDialog):
    """අලුත් version එකේ විස්තර (Release Notes) සහ Update / Skip options පෙන්වන window එක."""

    skipVersionRequested = pyqtSignal(str)
    updateRequested = pyqtSignal()        # "Update Now": the player downloads and installs it

    def __init__(self, info, current_version, accent_color="#FFB300", parent=None):
        super().__init__(parent)
        self.info = dict(info)
        self.current_version = str(current_version)
        self.accent_color = QColor(accent_color)
        self._fade = Glide(1.0, self)
        self._fade.changed.connect(self._apply_fade)

        self.setWindowTitle("Software Update - Luma Player")
        self.setMinimumSize(480, 360)
        self.resize(520, 400)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self._build_ui()
        self._apply_styles()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(14)

        new_ver = self.info.get("version", "")

        title = QLabel(f"New Version Available: Luma Player v{new_ver}")
        title.setFont(QFont("Segoe UI", 13, QFont.Bold))
        title.setStyleSheet("color: #F5F6FA;")
        root.addWidget(title)

        size = int(self.info.get("installer_size") or 0)
        detail = f"You are currently running v{self.current_version}. "
        if self.info.get("installer_url"):
            detail += "Update Now downloads the installer inside Luma Player"
            detail += f" ({format_mb(size)} MB)" if size else ""
            detail += " and installs it when Luma restarts."
        else:
            detail += "This release has no Windows installer attached yet."
        sub = QLabel(detail)
        sub.setWordWrap(True)
        sub.setStyleSheet("color: #9DA3B4; font-size: 12px;")
        root.addWidget(sub)

        notes_lbl = QLabel("What's New:")
        notes_lbl.setStyleSheet("color: #D6DAE6; font-size: 12px; font-weight: 700;")
        root.addWidget(notes_lbl)

        self.notes_box = QPlainTextEdit()
        self.notes_box.setReadOnly(True)
        self.notes_box.setPlainText(self.info.get("notes") or "Performance improvements and bug fixes.")
        root.addWidget(self.notes_box, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.skip_btn = PillButton("Skip This Version", "ghost", self.accent_color, radius=7.0, pad=14)
        self.skip_btn.setFont(_font(12, QFont.DemiBold))
        self.skip_btn.setFixedHeight(34)
        self.skip_btn.clicked.connect(self._on_skip)
        btn_row.addWidget(self.skip_btn)

        btn_row.addStretch()

        self.later_btn = PillButton("Remind Me Later", "ghost", self.accent_color, radius=7.0, pad=14)
        self.later_btn.setFont(_font(12, QFont.DemiBold))
        self.later_btn.setFixedHeight(34)
        self.later_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.later_btn)

        self.download_btn = PillButton("Update Now", "accent", self.accent_color, radius=7.0, pad=18)
        self.download_btn.setFont(_font(12, QFont.ExtraBold))
        self.download_btn.setFixedHeight(34)
        self.download_btn.setEnabled(bool(self.info.get("installer_url")))
        self.download_btn.clicked.connect(self._on_download)
        btn_row.addWidget(self.download_btn)

        root.addLayout(btn_row)

    def _on_skip(self):
        ver = self.info.get("version", "")
        if ver:
            self.skipVersionRequested.emit(ver)
        self.accept()

    def _on_download(self):
        self.updateRequested.emit()
        self.accept()

    def _apply_styles(self):
        self.setStyleSheet(
            """
            QDialog {
                background-color: #111216;
                color: #F2F4F8;
            }
            QPlainTextEdit {
                background-color: #16181F;
                color: #DCE0EC;
                border: 1px solid #262934;
                border-radius: 8px;
                padding: 10px;
                font-family: "Segoe UI";
                font-size: 12px;
            }
            """
        )

    # ------------------------------------------------------------ window life cycle
    def _apply_fade(self, value):
        self.setWindowOpacity(clamp(value))

    def showEvent(self, event):
        super().showEvent(event)
        if Motion.enabled:
            self._fade.set(0.0)
            self._fade.to(1.0, 170)
        else:
            self._fade.set(1.0)

    def hideEvent(self, event):
        self._fade.stop()
        self.setWindowOpacity(1.0)
        super().hideEvent(event)
