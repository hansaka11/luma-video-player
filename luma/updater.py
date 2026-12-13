"""Background auto-update checker, notification banner, and release notes dialog for Luma Player."""

import json
import re
import ssl
import urllib.error
import urllib.request

from PyQt5.QtCore import Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QFont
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

    def _fetch_github_release(self, repo):
        url = f"https://api.github.com/repos/{repo}/releases/latest"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "LumaPlayer-AutoUpdater/1.0",
                "Accept": "application/vnd.github+json",
            },
        )
        with urllib.request.urlopen(req, timeout=6, context=_ssl_context()) as resp:
            data = json.loads(resp.read(MAX_REPLY_BYTES).decode("utf-8"))

        tag = str(data.get("tag_name") or data.get("name") or "").strip()
        version = tag.lstrip("vV")
        html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases")
        notes = str(data.get("body") or "Bug fixes and performance improvements.").strip()

        # Windows installer (.exe / .msi / .zip) asset එකක් attach කර ඇත්නම් එහි direct link එක ලබා ගැනීම
        download_url = html_url
        for asset in data.get("assets", []):
            name = str(asset.get("name", "")).lower()
            b_url = asset.get("browser_download_url")
            if b_url and name.endswith((".exe", ".msi")):
                download_url = b_url
                break
            if b_url and name.endswith(".zip") and download_url == html_url:
                download_url = b_url

        return {
            "version": version,
            "tag": tag or f"v{version}",
            "download_url": download_url,
            "release_url": html_url,
            "notes": notes,
        }

    def _fetch_custom_json(self, json_url):
        req = urllib.request.Request(
            json_url,
            headers={"User-Agent": "LumaPlayer-AutoUpdater/1.0"},
        )
        with urllib.request.urlopen(req, timeout=6, context=_ssl_context()) as resp:
            data = json.loads(resp.read(MAX_REPLY_BYTES).decode("utf-8"))

        version = str(data.get("version", "")).strip().lstrip("vV")
        url = str(data.get("download_url") or data.get("url") or "")
        notes = str(data.get("notes") or data.get("changelog") or "").strip()
        return {
            "version": version,
            "tag": f"v{version}",
            "download_url": url,
            "release_url": url,
            "notes": notes,
        }


class UpdateNotificationBanner(QFrame):
    """Player එකේ ඉහළින් දිස්වන සිනිඳු Update Notification තීරුව.

    The bar grows out of the top edge (its content slides down and fades in as it opens) and folds
    away the same way. With animations off it simply appears and disappears."""

    detailsClicked = pyqtSignal()
    downloadClicked = pyqtSignal()
    dismissed = pyqtSignal()

    HEIGHT = 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.accent_color = QColor("#FFB300")
        self._info = {}
        self._fx = None
        self._open = Glide(0.0, self)
        self._open.changed.connect(self._on_open)
        self._row = QWidget(self)      # the content keeps its size; the frame around it opens and closes
        layout = QHBoxLayout(self._row)
        layout.setContentsMargins(16, 4, 12, 4)
        layout.setSpacing(10)

        self.badge_lbl = QLabel("UPDATE AVAILABLE")
        self.badge_lbl.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.badge_lbl)

        self.msg_lbl = QLabel("")
        self.msg_lbl.setStyleSheet("color: #F3F4F8; font-size: 12px; font-weight: 600; background: transparent;")
        layout.addWidget(self.msg_lbl, 1)

        self.notes_btn = PillButton("What's New", "glass", self.accent_color, radius=6.0, pad=11)
        self.notes_btn.setFont(_font(11, QFont.DemiBold))
        self.notes_btn.setFixedHeight(26)
        self.notes_btn.clicked.connect(self.detailsClicked.emit)
        layout.addWidget(self.notes_btn)

        self.download_btn = PillButton("Download Update", "accent", self.accent_color, radius=6.0, pad=13)
        self.download_btn.setFont(_font(11, QFont.ExtraBold))
        self.download_btn.setFixedHeight(26)
        self.download_btn.clicked.connect(self.downloadClicked.emit)
        layout.addWidget(self.download_btn)

        self.close_btn = PillButton("✕", "quiet", self.accent_color, radius=6.0, pad=6)
        self.close_btn.setFont(_font(12, QFont.Bold))
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setToolTip("Dismiss notification")
        self.close_btn.clicked.connect(self._on_dismiss)
        layout.addWidget(self.close_btn)

        self.setFixedHeight(0)
        self.hide()
        self._apply_styles()

    # ------------------------------------------------------------ showing and hiding
    def show_update(self, info, current_version):
        self._info = dict(info)
        new_ver = info.get("version", "")
        self.msg_lbl.setText(
            f"Luma Player v{new_ver} is available!  (Current: v{current_version})"
        )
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
        hex_col = self.accent_color.name()
        r, g, b = self.accent_color.red(), self.accent_color.green(), self.accent_color.blue()

        self.setStyleSheet(
            f"""
            UpdateNotificationBanner {{
                background-color: rgba({r}, {g}, {b}, 26);
                border-bottom: 1px solid rgba({r}, {g}, {b}, 95);
            }}
            """
        )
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
        for button in (self.notes_btn, self.download_btn, self.close_btn):
            button.set_accent(self.accent_color)


class UpdateDetailsDialog(QDialog):
    """අලුත් version එකේ විස්තර (Release Notes) සහ Download / Skip options පෙන්වන window එක."""

    skipVersionRequested = pyqtSignal(str)

    def __init__(self, info, current_version, accent_color="#FFB300", parent=None):
        super().__init__(parent)
        self.info = dict(info)
        self.current_version = str(current_version)
        self.accent_color = QColor(accent_color)
        self._fade = Glide(1.0, self)
        self._fade.changed.connect(self._apply_fade)

        self.setWindowTitle("Software Update - Luma Player")
        self.setMinimumSize(480, 360)
        self.resize(520, 390)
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

        sub = QLabel(
            f"You are currently running v{self.current_version}. "
            f"Update now to get the latest features and improvements."
        )
        sub.setWordWrap(True)
        sub.setStyleSheet("color: #9DA3B4; font-size: 12px;")
        root.addWidget(sub)

        notes_lbl = QLabel("What's New:")
        notes_lbl.setStyleSheet("color: #D6DAE6; font-size: 12px; font-weight: 700;")
        root.addWidget(notes_lbl)

        self.notes_box = QPlainTextEdit()
        self.notes_box.setReadOnly(True)
        self.notes_box.setPlainText(
            self.info.get("notes") or "Performance improvements and bug fixes."
        )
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

        self.download_btn = PillButton("Download Now", "accent", self.accent_color, radius=7.0, pad=18)
        self.download_btn.setFont(_font(12, QFont.ExtraBold))
        self.download_btn.setFixedHeight(34)
        self.download_btn.clicked.connect(self._on_download)
        btn_row.addWidget(self.download_btn)

        root.addLayout(btn_row)

    def _on_skip(self):
        ver = self.info.get("version", "")
        if ver:
            self.skipVersionRequested.emit(ver)
        self.accept()

    def _on_download(self):
        url = self.info.get("download_url") or self.info.get("release_url")
        if url:
            QDesktopServices.openUrl(QUrl(url))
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