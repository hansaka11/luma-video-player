"""YouTube Search, URL/Playlist Streamer, and Thumbnail Loader for Luma Player."""

import os
import shutil
import sys
import threading
import unicodedata
import urllib.request

from PyQt5.QtCore import QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .motion import Glide, Motion, Spring, Ticker, clamp
from .theme import mix
from .util import DaemonWorker
from .widgets import PillButton

MULTILINGUAL_FONTS = [
    "Segoe UI Variable Text",
    "Segoe UI",
    "Nirmala UI",
    "Iskoola Pota",
    "Yu Gothic UI",
    "Malgun Gothic",
    "Noto Sans",
]

_MODULES = {}


def _yt_dlp():
    """yt-dlp is big and slow to import, so it is loaded when the first search needs it (None if missing)."""
    if "yt_dlp" not in _MODULES:
        try:
            import yt_dlp as module
        except Exception:
            module = None
        _MODULES["yt_dlp"] = module
    return _MODULES["yt_dlp"]


_FONTS = {}


def _ui_font(pixel_size, weight=QFont.Normal):
    """A QFont that shows Sinhala, Tamil, Japanese and every other script clearly."""
    key = (int(pixel_size), int(weight))
    font = _FONTS.get(key)
    if font is None:
        font = QFont()
        font.setFamilies(MULTILINGUAL_FONTS)
        font.setPixelSize(int(pixel_size))
        font.setWeight(weight)
        _FONTS[key] = font
    return QFont(font)


def _normalize_text(text):
    return unicodedata.normalize("NFC", str(text or "").strip())


def find_ytdlp_executable():
    """venv හෝ system PATH තුළ ඇති yt-dlp executable path එක සොයා ගනී."""
    exe_dir = os.path.dirname(sys.executable)
    for name in ("yt-dlp.exe", "yt-dlp"):
        cand = os.path.join(exe_dir, name)
        if os.path.isfile(cand):
            return cand
    return shutil.which("yt-dlp") or shutil.which("youtube-dl") or ""


def is_stream_url(text):
    t = _normalize_text(text).lower()
    return t.startswith(("http://", "https://"))


def format_duration(seconds):
    if not seconds:
        return ""
    try:
        sec = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_views(views):
    if not views:
        return ""
    try:
        v = int(views)
    except (TypeError, ValueError):
        return ""
    if v >= 1_000_000_000:
        return f"{v / 1_000_000_000:.1f}B views"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M views"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K views"
    return f"{v} views"


class YouTubeSearchWorker(DaemonWorker):
    """Searches YouTube in the background, in any language, so the window never freezes."""

    resultsReady = pyqtSignal(list)
    searchFailed = pyqtSignal(str)

    def __init__(self, query, max_results=15, parent=None):
        super().__init__(parent)
        self.query = _normalize_text(query)
        self.max_results = max_results

    def run(self):
        yt_dlp = _yt_dlp()
        if yt_dlp is None:
            self.searchFailed.emit(
                "yt-dlp is not installed. Run 'pip install yt-dlp' in your terminal."
            )
            return
        if not self.query:
            self.resultsReady.emit([])
            return
        try:
            os.environ.setdefault("PYTHONIOENCODING", "utf-8")
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "skip_download": True,
                "default_search": "ytsearch",
                "encoding": "utf-8",
            }
            search_term = f"ytsearch{self.max_results}:{self.query}"
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(search_term, download=False)
            if self._cancelled:
                return

            entries = (info or {}).get("entries") or []
            parsed = []
            for entry in entries:
                if not entry:
                    continue
                vid_id = entry.get("id") or ""
                url = entry.get("url") or entry.get("webpage_url") or ""
                if vid_id and not str(url).startswith("http"):
                    url = f"https://www.youtube.com/watch?v={vid_id}"
                if not url:
                    continue

                thumbs = entry.get("thumbnails") or []
                thumb_url = ""
                if thumbs:
                    for t in thumbs:
                        if t.get("url") and 160 <= (t.get("width") or 0) <= 480:
                            thumb_url = t["url"]
                            break
                    if not thumb_url:
                        thumb_url = thumbs[-1].get("url") or ""
                elif vid_id:
                    thumb_url = f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg"

                parsed.append(
                    {
                        "id": vid_id,
                        "title": _normalize_text(entry.get("title")) or "Untitled Video",
                        "url": url,
                        "channel": _normalize_text(
                            entry.get("channel") or entry.get("uploader")
                        )
                        or "YouTube",
                        "duration": format_duration(entry.get("duration")),
                        "views": format_views(entry.get("view_count")),
                        "thumb_url": thumb_url,
                    }
                )
            if not self._cancelled:
                self.resultsReady.emit(parsed)
        except Exception as exc:
            if not self._cancelled:
                self.searchFailed.emit(str(exc))


class ThumbnailBatchLoader(DaemonWorker):
    """Downloads the thumbnails of a result list, four at a time.

    It hands over QImage objects: a QPixmap must only ever be created on the GUI thread, so the
    dialog converts them when they arrive."""

    thumbLoaded = pyqtSignal(int, QImage)
    PARALLEL = 4

    def __init__(self, items, parent=None):
        super().__init__(parent)
        self.items = list(items)

    def run(self):
        todo = [(i, item.get("thumb_url")) for i, item in enumerate(self.items) if item.get("thumb_url")]
        lock = threading.Lock()

        def pull():
            while not self._cancelled:
                with lock:
                    if not todo:
                        return
                    idx, url = todo.pop(0)
                try:
                    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(request, timeout=5) as response:
                        data = response.read()
                    if self._cancelled:
                        return
                    image = QImage.fromData(data)
                    if not image.isNull():
                        self.thumbLoaded.emit(idx, image)
                except Exception:
                    pass

        threads = [
            threading.Thread(target=pull, name="luma-thumbs", daemon=True)
            for _ in range(max(1, min(self.PARALLEL, len(todo))))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()


BASE_FILL = QColor("#181B24")
HOVER_FILL = QColor("#1F2330")
SELECTED_FILL = QColor("#232736")


class _Thumb(QWidget):
    """The 16:9 preview of a result. The picture fades in when it arrives; pointing at it zooms it
    a touch and shows a play glyph (a click plays the video)."""

    W, H = 128, 72
    clicked = pyqtSignal()

    def __init__(self, duration="", accent="#FFB300", parent=None):
        super().__init__(parent)
        self.setFixedSize(self.W, self.H)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)
        self.duration = duration
        self._accent = QColor(accent)
        self._source = None
        self._cover = None
        self._cover_dpr = 0.0
        self._down = False
        self.reveal = Glide(0.0, self)
        self.hover = Glide(0.0, self)
        self.reveal.changed.connect(self.update)
        self.hover.changed.connect(self.update)

    def set_accent(self, color):
        self._accent = QColor(color)
        self.update()

    def set_pixmap(self, pixmap):
        if pixmap is None or pixmap.isNull():
            return
        self._source = pixmap
        self._cover = None
        if self.isVisible() and Motion.enabled:
            self.reveal.set(0.0)
            self.reveal.to(1.0, Motion.SLOW)
        else:
            self.reveal.set(1.0)

    def _cover_pixmap(self):
        """The picture scaled to fill the frame, cut to size once per pixel ratio."""
        dpr = self.devicePixelRatioF()
        if self._cover is None or self._cover_dpr != dpr:
            pw, ph = int(round(self.W * dpr)), int(round(self.H * dpr))
            scaled = self._source.scaled(pw, ph, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            x = max(0, (scaled.width() - pw) // 2)
            y = max(0, (scaled.height() - ph) // 2)
            cover = scaled.copy(x, y, pw, ph)
            cover.setDevicePixelRatio(dpr)
            self._cover, self._cover_dpr = cover, dpr
        return self._cover

    def enterEvent(self, event):
        self.hover.spring(1.0, *Spring.SNAP)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._down = False
        self.hover.spring(0.0, *Spring.SNAP)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self._down = event.button() == Qt.LeftButton
        event.accept()

    def mouseReleaseEvent(self, event):
        was_down, self._down = self._down, False
        if was_down and event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
        event.accept()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        w, h = self.W, self.H
        frame = QRectF(0, 0, w, h)
        clip = QPainterPath()
        clip.addRoundedRect(frame, 7.0, 7.0)
        p.setClipPath(clip)
        p.fillRect(self.rect(), QColor("#1B1E28"))

        shown = clamp(self.reveal.value) if self._source is not None else 0.0
        hover = clamp(self.hover.value)
        if shown < 1.0:
            p.setOpacity(1.0 - shown)
            p.setPen(QColor("#5C6275"))
            p.setFont(_ui_font(11, QFont.Bold))
            p.drawText(frame, Qt.AlignCenter, "YouTube")
        if shown > 0.0:
            p.setOpacity(shown)
            zoom = 1.0 + 0.07 * hover
            p.save()
            p.translate(w / 2.0, h / 2.0)
            p.scale(zoom, zoom)
            p.translate(-w / 2.0, -h / 2.0)
            p.drawPixmap(0, 0, self._cover_pixmap())
            p.restore()
        p.setOpacity(1.0)

        if hover > 0.01:
            p.fillRect(self.rect(), QColor(0, 0, 0, int(105 * hover)))
            radius = 15.0 * (0.78 + 0.22 * hover)
            p.setOpacity(hover)
            p.setPen(Qt.NoPen)
            p.setBrush(self._accent)
            p.drawEllipse(frame.center(), radius, radius)
            glyph = QPainterPath()
            cx, cy, g = w / 2.0 + 1.0, h / 2.0, radius * 0.42
            glyph.moveTo(cx - g * 0.8, cy - g)
            glyph.lineTo(cx + g * 1.1, cy)
            glyph.lineTo(cx - g * 0.8, cy + g)
            glyph.closeSubpath()
            p.setBrush(QColor("#0D0E12"))
            p.drawPath(glyph)
            p.setOpacity(1.0)

        if self.duration:
            p.setFont(_ui_font(10, QFont.Bold))
            metrics = p.fontMetrics()
            tw = metrics.horizontalAdvance(self.duration) + 10
            th = 16
            badge = QRectF(w - tw - 5, h - th - 5, tw, th)
            p.setBrush(QColor(10, 11, 15, 215))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(badge, 4.0, 4.0)
            p.setPen(QColor("#F5F6FA"))
            p.drawText(badge, Qt.AlignCenter, self.duration)


class YouTubeResultCard(QWidget):
    """One search result: thumbnail, title, channel and the Play / Queue buttons."""

    playClicked = pyqtSignal(dict)
    queueClicked = pyqtSignal(dict)

    def __init__(self, item, accent_color="#FFB300", parent=None):
        super().__init__(parent)
        self.item = item
        self.accent_color = QColor(accent_color)
        self._raw_pixmap = None
        self.setAttribute(Qt.WA_Hover, True)

        self._hover = Glide(0.0, self)
        self._select = Glide(0.0, self)
        self._appear = Glide(1.0, self)
        self._fx = None
        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.timeout.connect(self._begin_appear)
        self._hover.changed.connect(self.update)
        self._select.changed.connect(self.update)
        self._appear.changed.connect(self._on_appear)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(12)

        self.thumb = _Thumb(item.get("duration", ""), accent_color)
        self.thumb.clicked.connect(lambda: self.playClicked.emit(self.item))
        layout.addWidget(self.thumb)

        # Title & channel (multilingual safe height and font)
        meta_col = QVBoxLayout()
        meta_col.setSpacing(4)
        meta_col.setContentsMargins(0, 2, 0, 2)

        self.title_lbl = QLabel(item.get("title", "Untitled"))
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setMaximumHeight(46)
        self.title_lbl.setFont(_ui_font(13, QFont.DemiBold))
        self.title_lbl.setStyleSheet("color: #F3F4F8; background: transparent;")
        meta_col.addWidget(self.title_lbl)

        sub_parts = [item.get("channel", "YouTube")]
        if item.get("views"):
            sub_parts.append(item["views"])
        self.meta_lbl = QLabel("  ·  ".join(sub_parts))
        self.meta_lbl.setFont(_ui_font(11, QFont.Normal))
        self.meta_lbl.setStyleSheet("color: #8F95A8; background: transparent;")
        meta_col.addWidget(self.meta_lbl)
        meta_col.addStretch()
        layout.addLayout(meta_col, 1)

        # Action buttons (Play & + Queue)
        btn_col = QVBoxLayout()
        btn_col.setSpacing(6)
        btn_col.setAlignment(Qt.AlignVCenter)

        self.play_btn = PillButton("▶ Play", "accent", accent_color, radius=6.0)
        self.play_btn.setFont(_ui_font(11, QFont.ExtraBold))
        self.play_btn.setFixedSize(84, 28)
        self.play_btn.clicked.connect(lambda: self.playClicked.emit(self.item))
        btn_col.addWidget(self.play_btn)

        self.queue_btn = PillButton("+ Queue", "ghost", accent_color, radius=6.0)
        self.queue_btn.setFont(_ui_font(11, QFont.DemiBold))
        self.queue_btn.setFixedSize(84, 26)
        self.queue_btn.clicked.connect(lambda: self.queueClicked.emit(self.item))
        btn_col.addWidget(self.queue_btn)
        layout.addLayout(btn_col)

    # ------------------------------------------------------------ public
    def set_thumbnail(self, pixmap):
        if isinstance(pixmap, QImage):
            pixmap = QPixmap.fromImage(pixmap)
        self._raw_pixmap = pixmap
        self.thumb.set_pixmap(pixmap)

    def set_accent(self, color):
        self.accent_color = QColor(color)
        self.play_btn.set_accent(color)
        self.queue_btn.set_accent(color)
        self.thumb.set_accent(color)
        self.update()

    def set_selected(self, selected):
        self._select.spring(1.0 if selected else 0.0, *Spring.SOFT)

    def appear(self, delay=0):
        """Fade the row in after `delay` ms, so a list of results ripples down the window."""
        if not Motion.enabled:
            return
        self._appear.set(0.0)
        effect = QGraphicsOpacityEffect(self)
        effect.setOpacity(0.0)
        self._fx = effect
        self.setGraphicsEffect(effect)
        self._delay.start(max(0, int(delay)))

    def _begin_appear(self):
        self._appear.to(1.0, Motion.SLOW)

    def _on_appear(self, value):
        effect = self._fx
        if effect is None:
            return
        if value >= 0.995:
            self._fx = None
            self.setGraphicsEffect(None)     # an idle row costs nothing: no offscreen rendering
        else:
            effect.setOpacity(clamp(value))

    # ------------------------------------------------------------ events
    def enterEvent(self, event):
        self._hover.spring(1.0, *Spring.SNAP)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover.spring(0.0, *Spring.SNAP)
        super().leaveEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        hover, select = clamp(self._hover.value), clamp(self._select.value)
        p.setPen(Qt.NoPen)
        p.setBrush(mix(mix(BASE_FILL, HOVER_FILL, hover), SELECTED_FILL, select))
        p.drawRoundedRect(card, 8.0, 8.0)
        if select > 0.01:
            edge = QColor(self.accent_color)
            edge.setAlphaF(select)
            p.setPen(QPen(edge, 1.2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(card.adjusted(0.6, 0.6, -0.6, -0.6), 7.4, 7.4)
        if hover > 0.01:   # a bar on the left edge that grows as the row is pointed at
            bar = QColor(self.accent_color)
            bar.setAlphaF(0.9 * hover)
            height = 10.0 + 34.0 * hover
            p.setPen(Qt.NoPen)
            p.setBrush(bar)
            p.drawRoundedRect(QRectF(card.left() + 1.5, card.center().y() - height / 2.0, 3.0, height), 1.5, 1.5)


class _SkeletonRow(QWidget):
    """A grey stand-in shaped like a result row. A light band sweeps over it while a search runs."""

    BONE = QColor("#222634")
    SHINE = QColor("#323850")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.phase = -1.0       # negative: no band (animations off)
        self._path = None
        self._path_size = None

    def _shapes(self):
        size = self.size()
        if self._path is None or self._path_size != size:
            w, h = float(size.width()), float(size.height())
            top = (h - _Thumb.H) / 2.0
            path = QPainterPath()
            path.addRoundedRect(QRectF(10, top, _Thumb.W, _Thumb.H), 7.0, 7.0)
            text_x = 10.0 + _Thumb.W + 12.0
            text_w = max(80.0, w - 10.0 - 84.0 - 12.0 - text_x)
            path.addRoundedRect(QRectF(text_x, top + 8, text_w * 0.82, 13), 5.0, 5.0)
            path.addRoundedRect(QRectF(text_x, top + 28, text_w * 0.56, 13), 5.0, 5.0)
            path.addRoundedRect(QRectF(text_x, top + 50, text_w * 0.30, 10), 5.0, 5.0)
            path.addRoundedRect(QRectF(w - 10.0 - 84.0, top + 8, 84, 28), 6.0, 6.0)
            path.addRoundedRect(QRectF(w - 10.0 - 84.0, top + 40, 84, 26), 6.0, 6.0)
            self._path, self._path_size = path, size
        return self._path

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(BASE_FILL)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 8.0, 8.0)

        centre = self.phase * 1.6 - 0.3     # the band travels from just off the left edge to past the right
        half = 0.17

        def tone(x):
            return mix(self.BONE, self.SHINE, 1.0 - abs(x - centre) / half)

        gradient = QLinearGradient(0, 0, self.width(), 0)
        for x in sorted({0.0, 1.0, clamp(centre - half), clamp(centre), clamp(centre + half)}):
            gradient.setColorAt(x, tone(x))
        p.setClipPath(self._shapes())
        p.fillRect(self.rect(), gradient)


class _ResultList(QListWidget):
    """The results; Enter plays the row that has the keyboard focus."""

    playRequested = pyqtSignal(object)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.currentItem() is not None:
            self.playRequested.emit(self.currentItem())
            return
        super().keyPressEvent(event)


class YouTubeDialog(QDialog):
    """YouTube Search & Direct URL/Playlist Stream Dialog (Multilingual IME Ready)."""

    # (url, title, quality_code, enqueue)
    streamRequested = pyqtSignal(str, str, str, bool)

    THEMES = {
        "amber": QColor("#FFB300"),
        "japanese_red": QColor("#E60012"),
    }

    QUALITY_OPTIONS = [
        ("1080p HD", "1080"),
        ("720p HD", "720"),
        ("480p", "480"),
        ("Best / 4K", "best"),
        ("Audio Only (Music)", "audio"),
    ]

    SKELETON_ROWS = 5

    def __init__(self, parent=None):
        super().__init__(parent)
        self.accent_color = QColor("#FFB300")
        self._search_worker = None
        self._thumb_worker = None
        self._cards = []
        self._skeletons = []
        self._searching = False
        self._shimmer = Ticker(self._shimmer_frame, fps=30)
        self._fade = Glide(1.0, self)
        self._fade.changed.connect(self._apply_fade)

        self.setWindowTitle("YouTube Search & Stream - Luma Player")
        self.setMinimumSize(700, 520)
        self.resize(750, 560)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self._build_ui()
        self._apply_styles()
        Motion.watch(self._motion_changed)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        # ---- Header Title & Quality Selector
        header = QHBoxLayout()
        header.setSpacing(10)

        yt_badge = QLabel("YouTube")
        yt_badge.setStyleSheet(
            "background-color: #E60012; color: #FFFFFF; border-radius: 6px; "
            "padding: 3px 9px; font-size: 11px; font-weight: 800;"
        )
        header.addWidget(yt_badge)

        title_lbl = QLabel("Search Videos or Paste YouTube / Playlist URL")
        title_lbl.setFont(_ui_font(15, QFont.Bold))
        title_lbl.setStyleSheet("color: #F4F5F8;")
        header.addWidget(title_lbl)

        header.addStretch()

        q_lbl = QLabel("Quality:")
        q_lbl.setStyleSheet("color: #9AA0B2; font-size: 12px;")
        header.addWidget(q_lbl)

        self.quality_combo = QComboBox()
        self.quality_combo.setFixedHeight(30)
        self.quality_combo.setMinimumWidth(145)
        for label, code in self.QUALITY_OPTIONS:
            self.quality_combo.addItem(label, code)
        header.addWidget(self.quality_combo)

        root.addLayout(header)

        # ---- Search / URL Input Row (Multilingual IME enabled)
        input_row = QHBoxLayout()
        input_row.setSpacing(8)

        self.search_input = QLineEdit()
        self.search_input.setAttribute(Qt.WA_InputMethodEnabled, True)
        self.search_input.setFont(_ui_font(14, QFont.Normal))
        self.search_input.setFixedHeight(40)
        self.search_input.setPlaceholderText(
            "Search YouTube in any language (සිංහල, English, தமிழ்...) or paste link..."
        )
        self.search_input.textChanged.connect(self._on_input_changed)
        self.search_input.returnPressed.connect(self._on_primary_action)
        input_row.addWidget(self.search_input, 1)

        self.action_btn = PillButton("Search", "accent", self.accent_color, radius=8.0, pad=20)
        self.action_btn.setFont(_ui_font(13, QFont.ExtraBold))
        self.action_btn.setFixedHeight(40)
        self.action_btn.setMinimumWidth(115)
        self.action_btn.clicked.connect(self._on_primary_action)
        input_row.addWidget(self.action_btn)

        root.addLayout(input_row)

        # ---- Status Bar
        self.status_lbl = QLabel(
            "Tip: Select 'Audio Only (Music)' in Quality to enjoy YouTube songs with the Beat Visualizer!"
        )
        self.status_lbl.setFont(_ui_font(11, QFont.Normal))
        self.status_lbl.setStyleSheet("color: #8E95A8;")
        root.addWidget(self.status_lbl)

        # ---- Results List
        self.results_list = _ResultList()
        self.results_list.setSpacing(4)
        self.results_list.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.results_list.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.results_list.playRequested.connect(self._on_item_double_clicked)
        self.results_list.currentItemChanged.connect(self._on_current_changed)
        root.addWidget(self.results_list, 1)

    def set_theme_accent(self, color_or_name):
        if isinstance(color_or_name, QColor):
            self.accent_color = color_or_name
        elif str(color_or_name).lower() in self.THEMES:
            self.accent_color = self.THEMES[str(color_or_name).lower()]
        else:
            self.accent_color = QColor(str(color_or_name))
        self._apply_styles()
        for card in self._cards:
            card.set_accent(self.accent_color)

    def _apply_styles(self):
        hex_col = self.accent_color.name()
        self.setStyleSheet(
            f"""
            QDialog {{
                background-color: #111216;
                color: #F2F4F8;
            }}
            QLineEdit {{
                background-color: #171921;
                color: #F5F6FA;
                border: 1px solid #2A2E3B;
                border-radius: 8px;
                padding: 2px 12px;
                font-family: "Segoe UI Variable Text", "Segoe UI", "Nirmala UI", "Iskoola Pota", "Noto Sans", sans-serif;
                font-size: 14px;
            }}
            QLineEdit:focus {{
                border: 1.5px solid {hex_col};
            }}
            QComboBox {{
                background-color: #191B24;
                color: #F2F4F8;
                border: 1px solid #2C303D;
                border-radius: 7px;
                padding: 0 10px;
                font-size: 12px;
                font-weight: 600;
            }}
            QComboBox:hover {{
                border-color: {hex_col};
            }}
            QComboBox QAbstractItemView {{
                background-color: #181A22;
                color: #F2F4F8;
                selection-background-color: {hex_col};
                selection-color: #0D0E12;
            }}
            QListWidget {{
                background-color: #14161D;
                border: 1px solid #232631;
                border-radius: 10px;
                padding: 4px;
                outline: none;
            }}
            QListWidget::item, QListWidget::item:hover, QListWidget::item:selected {{
                background: transparent;
                border: none;
                margin: 0px;
                padding: 0px;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 10px;
                margin: 4px 2px 4px 0px;
            }}
            QScrollBar::handle:vertical {{
                background: #2C303D;
                border-radius: 3px;
                min-height: 28px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: {hex_col};
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                background: transparent;
            }}
            """
        )
        self.action_btn.set_accent(self.accent_color)

    # ------------------------------------------------------------ input
    def _selected_quality(self):
        return self.quality_combo.currentData() or "1080"

    def _on_input_changed(self, text):
        if is_stream_url(text):
            self.action_btn.setText("▶ Play URL")
        else:
            self.action_btn.setText("Search")

    def _on_primary_action(self):
        raw = _normalize_text(self.search_input.text())
        if not raw:
            return
        if is_stream_url(raw):
            self.streamRequested.emit(raw, "YouTube Stream", self._selected_quality(), False)
            self.hide()
            return
        self._start_search(raw)

    # ------------------------------------------------------------ searching
    def _start_search(self, query):
        self._cancel_workers()      # a newer search always wins over one that is still running
        self._clear_results()
        self._searching = True
        self.action_btn.setEnabled(False)
        self.status_lbl.setText(f"Searching YouTube for '{query}'...")
        self._show_skeletons()

        worker = YouTubeSearchWorker(query, max_results=15, parent=self)
        worker.resultsReady.connect(self._on_search_results)
        worker.searchFailed.connect(self._on_search_error)
        self._search_worker = worker
        worker.start()

    def _cancel_workers(self):
        for worker in (self._search_worker, self._thumb_worker):
            if worker is not None:
                worker.cancel()
        self._search_worker = None
        self._thumb_worker = None

    def _is_current(self, worker):
        """False for a signal that a cancelled or replaced worker delivered late."""
        sender = self.sender()
        return sender is None or (worker is not None and sender is worker)

    def _clear_results(self):
        self._skeletons = []
        self._cards = []
        self.results_list.clear()

    def _finish_search(self):
        self._searching = False
        self._shimmer.stop()
        self._clear_results()
        self.action_btn.setEnabled(True)

    def _on_search_error(self, err):
        if not self._is_current(self._search_worker):
            return
        self._finish_search()
        self.status_lbl.setText(f"Search failed: {err}")

    def _on_search_results(self, items):
        if not self._is_current(self._search_worker):
            return
        self._finish_search()
        if not items:
            self.status_lbl.setText("No videos found. Try different keywords.")
            return

        self.status_lbl.setText(
            f"Found {len(items)} results · Double-click a video or click Play"
        )
        for index, item in enumerate(items):
            list_item = QListWidgetItem()
            list_item.setSizeHint(QSize(0, 96))
            list_item.setData(Qt.UserRole, item)

            card = YouTubeResultCard(item, accent_color=self.accent_color, parent=self)
            card.playClicked.connect(self._on_card_play)
            card.queueClicked.connect(self._on_card_queue)

            self.results_list.addItem(list_item)
            self.results_list.setItemWidget(list_item, card)
            self._cards.append(card)
            card.appear(26 * min(index, 9))

        worker = ThumbnailBatchLoader(items, parent=self)
        worker.thumbLoaded.connect(self._on_thumb_loaded)
        self._thumb_worker = worker
        worker.start()

    def _on_thumb_loaded(self, idx, image):
        if not self._is_current(self._thumb_worker):
            return
        if 0 <= idx < len(self._cards):
            self._cards[idx].set_thumbnail(QPixmap.fromImage(image))   # the pixmap is made here, on the GUI thread

    def _on_current_changed(self, current, previous):
        for list_item, selected in ((previous, False), (current, True)):
            if list_item is not None:
                card = self.results_list.itemWidget(list_item)
                if isinstance(card, YouTubeResultCard):
                    card.set_selected(selected)

    # ------------------------------------------------------------ loading placeholders
    def _show_skeletons(self):
        for _ in range(self.SKELETON_ROWS):
            list_item = QListWidgetItem()
            list_item.setSizeHint(QSize(0, 96))
            list_item.setFlags(Qt.NoItemFlags)       # not selectable while loading
            row = _SkeletonRow(self)
            self.results_list.addItem(list_item)
            self.results_list.setItemWidget(list_item, row)
            self._skeletons.append(row)
        if Motion.enabled and self.isVisible():
            self._shimmer.start()
        else:
            self._rest_skeletons()

    def _rest_skeletons(self):
        for row in self._skeletons:
            row.phase = -1.0
            row.update()

    def _shimmer_frame(self, now, _dt):
        if not (self._searching and self._skeletons and self.isVisible() and Motion.enabled):
            return False
        phase = (now * 0.8) % 1.0
        for row in self._skeletons:
            row.phase = phase
            row.update()
        return True

    def _motion_changed(self, enabled):
        if not self._searching:
            return
        if enabled and self.isVisible():
            self._shimmer.start()
        else:
            self._shimmer.stop()
            self._rest_skeletons()

    # ------------------------------------------------------------ actions
    def _on_card_play(self, item):
        self.streamRequested.emit(
            item["url"], item.get("title", "YouTube Video"), self._selected_quality(), False
        )
        self.hide()

    def _on_card_queue(self, item):
        self.streamRequested.emit(
            item["url"], item.get("title", "YouTube Video"), self._selected_quality(), True
        )

    def _on_item_double_clicked(self, list_item):
        item = list_item.data(Qt.UserRole)
        if isinstance(item, dict):
            self._on_card_play(item)

    # ------------------------------------------------------------ window life cycle
    def _apply_fade(self, value):
        self.setWindowOpacity(clamp(value))

    def showEvent(self, event):
        super().showEvent(event)
        if Motion.enabled:
            self._fade.set(0.0)
            self._fade.to(1.0, 170)
            if self._searching:
                self._shimmer.start()
        else:
            self._fade.set(1.0)
        self.search_input.setFocus(Qt.ActiveWindowFocusReason)

    def hideEvent(self, event):
        self._shimmer.stop()
        self._fade.stop()
        self.setWindowOpacity(1.0)
        super().hideEvent(event)

    def shutdown(self):
        """Stop every background job (called when the player closes)."""
        self._shimmer.stop()
        self._cancel_workers()

    def closeEvent(self, event):
        if self._thumb_worker is not None:
            self._thumb_worker.cancel()      # nobody is looking at the pictures any more
        super().closeEvent(event)
