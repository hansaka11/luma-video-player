"""YouTube Search, URL/Playlist Streamer, and Thumbnail Loader for Luma Player.

Search results are classified as music or not (`classify_music`) and can be filtered instantly
with the All · Music · Videos pills. Every title yt-dlp reports is put in the shared title
registry (streams.py), so the player shows real titles instead of stream URLs."""

import math
import os
import re
import shutil
import sys
import threading
import unicodedata
import urllib.request

from PyQt5.QtCore import QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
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
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .motion import Glide, Motion, Spring, Ticker, clamp
from .streams import is_stream_url, is_youtube_playlist_url, stream_titles, youtube_id
from .theme import C, is_light, mix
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
_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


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
    """PyInstaller _internal (sys._MEIPASS), app folder, හෝ system PATH තුළ ඇති yt-dlp executable path එක සොයා ගනී."""
    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(sys._MEIPASS)
    candidates.append(os.path.dirname(sys.executable))
    for folder in candidates:
        if not folder:
            continue
        for name in ("yt-dlp.exe", "yt-dlp"):
            cand = os.path.join(folder, name)
            if os.path.isfile(cand):
                return cand.replace("\\", "/")
    found = shutil.which("yt-dlp") or shutil.which("youtube-dl") or ""
    return found.replace("\\", "/") if found else ""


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


# ---------------------------------------------------------------- music vs video classification
# Patterns are matched case-insensitively against the title (and, for the "music channel" check,
# the channel name). Latin keywords use word boundaries so "cover" never matches "discover".
_MUSIC_STRONG = [
    r"official\s+(?:hd\s+)?audio", r"official\s+music\s+video", r"official\s+lyric(?:al)?\s+video",
    r"\blyric(?:al)?\s+video\b", r"\blyrics?\b", r"\bvisuali[sz]er\b", r"\bfull\s+album\b",
    r"\baudio\s+song\b", r"\bmusic\s+video\b",
]
_MUSIC_WEAK = [
    r"\bsongs?\b", r"(?<![a-z])ft\.(?=\s|$)", r"(?<![a-z])feat\.?(?=\s)", r"\bfeaturing\b",
    r"\bcover\b", r"\bremix(?:ed)?\b", r"\bslowed\b", r"\breverb\b", r"\bacoustic\b",
    r"(?<![a-z0-9])m/?v(?![a-z0-9])", r"\bkaraoke\b", r"\binstrumental\b", r"\bunplugged\b",
    r"\bnightcore\b", r"\blo-?fi\b", r"\b8d\s+audio\b", r"[(\[]\s*audio\s*[)\]]", r"\bofficial\s+video\b",
    r"\bsped\s+up\b", r"\bmashup\b", r"\bsingle\b", r"\bjukebox\b",
]
# words in scripts without word boundaries: plain substrings (Sinhala / Tamil / Hindi "song")
_MUSIC_WORDS = ["ගීතය", "ගීත", "සින්දු", "සිංදු", "பாடல்", "गाना", "गीत", "歌", "노래"]
_NOT_MUSIC = [
    r"\bpodcasts?\b", r"\bepisodes?\b", r"\bep\s*\.?\s*\d+\b", r"\bfull\s+movie\b", r"\btutorials?\b",
    r"\bhow\s+to\b", r"\bgameplay\b", r"\bwalkthrough\b", r"\blet'?s\s+play\b", r"\breviews?\b",
    r"\btrailers?\b", r"\bunboxing\b", r"\bdocumentary\b", r"\binterview\b", r"\breaction\b",
    r"\bexplained\b", r"\blecture\b", r"\bvlog\b", r"\bhighlights\b",
]
_MUSIC_CHANNEL = r"\b(?:music|records|recordings|songs|vevo|official\s+audio)\b"
# "Artist - Song" style titles of song length are almost always music
_ARTIST_DASH = r"^[^\-–—|]{2,48}\s[\-–—]\s[^\-–—]{2,}"

_RX_STRONG = re.compile("|".join(_MUSIC_STRONG), re.IGNORECASE)
_RX_WEAK = re.compile("|".join(_MUSIC_WEAK), re.IGNORECASE)
_RX_NOT = re.compile("|".join(_NOT_MUSIC), re.IGNORECASE)
_RX_CHANNEL = re.compile(_MUSIC_CHANNEL, re.IGNORECASE)
_RX_DASH = re.compile(_ARTIST_DASH)


def _tagged_music(entry):
    """yt-dlp metadata that marks an upload as music (only present on full extractions and on
    YouTube Music / auto-generated "Topic" uploads)."""
    categories = entry.get("categories") or []
    if any(str(c).strip().lower() == "music" for c in categories):
        return True
    if any(entry.get(key) for key in ("track", "artist", "album")):
        return True
    channel = str(entry.get("channel") or entry.get("uploader") or "")
    low = channel.lower()
    return low.endswith(" - topic") or "vevo" in low


def classify_music(entry):
    """True if a yt-dlp entry (flat search result or full info dict) is a song / music upload.

    Order: metadata tags win; then non-music formats (podcast, episode, full movie, tutorial,
    gameplay, review, trailer ...) rule it out; then title keywords, a music channel name, or an
    "Artist - Title" title of song length mark it as music."""
    if not isinstance(entry, dict):
        return False
    if _tagged_music(entry):
        return True
    title = _normalize_text(entry.get("title"))
    if not title:
        return False
    if _RX_NOT.search(title):
        return False
    if _RX_STRONG.search(title) or _RX_WEAK.search(title):
        return True
    if any(word in title for word in _MUSIC_WORDS):
        return True
    channel = _normalize_text(entry.get("channel") or entry.get("uploader"))
    if channel and _RX_CHANNEL.search(channel):
        return True
    try:
        seconds = float(entry.get("duration") or 0)
    except (TypeError, ValueError):
        seconds = 0
    return bool(_RX_DASH.search(title)) and 90 <= seconds <= 600


def _query_wants_music(query):
    q = _normalize_text(query)
    return bool(_RX_STRONG.search(q) or _RX_WEAK.search(q) or any(w in q for w in _MUSIC_WORDS))


def _pick_thumb(entry, vid_id):
    thumbs = entry.get("thumbnails") or []
    for t in thumbs:
        if t.get("url") and 160 <= (t.get("width") or 0) <= 480:
            return t["url"]
    if vid_id:
        return f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg"
    if thumbs:
        return thumbs[-1].get("url") or ""
    return str(entry.get("thumbnail") or "")


def parse_entry(entry):
    """A yt-dlp entry -> the result dict the dialog shows (None if it has no playable URL)."""
    if not entry:
        return None
    vid_id = entry.get("id") or ""
    url = entry.get("webpage_url") or entry.get("url") or ""
    if vid_id and (not str(url).startswith("http") or "youtube.com" not in str(url) and "youtu.be" not in str(url)):
        if _YT_ID.match(str(vid_id)):
            url = f"https://www.youtube.com/watch?v={vid_id}"
    if not url or not str(url).startswith("http"):
        return None
    try:
        seconds = int(float(entry.get("duration") or 0))
    except (TypeError, ValueError):
        seconds = 0
    return {
        "id": vid_id,
        "title": _normalize_text(entry.get("title")) or "Untitled Video",
        "url": str(url),
        "channel": _normalize_text(entry.get("channel") or entry.get("uploader") or entry.get("artist")) or "YouTube",
        "artist": _normalize_text(entry.get("artist") or entry.get("creator") or ""),
        "duration": format_duration(entry.get("duration")),
        "duration_s": seconds,
        "views": format_views(entry.get("view_count")),
        "thumb_url": _pick_thumb(entry, vid_id if _YT_ID.match(str(vid_id)) else ""),
        "is_music": classify_music(entry),
    }


def _register_items(items, extra=()):
    """Put every result title in the shared registry (callable from worker threads)."""
    pairs = [(item["title"], [item["url"]]) for item in items if item]
    pairs.extend(extra)
    stream_titles().register_many(pairs)


class YouTubeSearchWorker(DaemonWorker):
    """Searches YouTube in the background, in any language, so the window never freezes.

    mode "music" biases the query toward songs (unless it already asks for them) and lists music
    first; mode "videos" lists non-music first. Every item carries `is_music` for the instant
    client-side filter, and every title is registered for display_title()."""

    resultsReady = pyqtSignal(list)
    searchFailed = pyqtSignal(str)

    def __init__(self, query, max_results=15, mode="all", parent=None):
        super().__init__(parent)
        self.query = _normalize_text(query)
        self.max_results = max_results
        self.mode = mode if mode in ("all", "music", "videos") else "all"

    def search_term(self):
        query = self.query
        count = self.max_results
        if self.mode == "music":
            count = max(count, 20)
            if not _query_wants_music(query):
                query = f"{query} song"
        elif self.mode == "videos":
            count = max(count, 20)
        return f"ytsearch{count}:{query}"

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
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(self.search_term(), download=False)
            if self._cancelled:
                return

            parsed = [item for item in (parse_entry(e) for e in ((info or {}).get("entries") or [])) if item]
            if self.mode == "music":
                parsed.sort(key=lambda item: not item["is_music"])     # stable: music first
            elif self.mode == "videos":
                parsed.sort(key=lambda item: item["is_music"])         # stable: videos first
            _register_items(parsed)
            if not self._cancelled:
                self.resultsReady.emit(parsed)
        except Exception as exc:
            if not self._cancelled:
                self.searchFailed.emit(str(exc))


class YouTubeUrlInfoWorker(DaemonWorker):
    """Looks up a pasted YouTube video or playlist URL (title, channel, thumbnail, entries) in the
    background, so its real title is registered and shown before anything plays."""

    infoReady = pyqtSignal(dict)       # {"url", "kind": "video"|"playlist", "title", "items": [...]}
    infoFailed = pyqtSignal(str, str)  # (url, error)

    PLAYLIST_LIMIT = 200

    def __init__(self, url, parent=None):
        super().__init__(parent)
        self.url = _normalize_text(url)

    def run(self):
        yt_dlp = _yt_dlp()
        if yt_dlp is None:
            self.infoFailed.emit(self.url, "yt-dlp is not installed")
            return
        playlist = is_youtube_playlist_url(self.url)
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "encoding": "utf-8",
            "noplaylist": not playlist,
        }
        if playlist:
            opts["extract_flat"] = "in_playlist"
            opts["playlistend"] = self.PLAYLIST_LIMIT
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                # a single video needs no format selection, only its metadata
                info = ydl.extract_info(self.url, download=False, process=playlist)
            if self._cancelled or not isinstance(info, dict):
                return
            if info.get("entries") is not None:
                entries = list(info.get("entries") or [])[: self.PLAYLIST_LIMIT]
                items = [item for item in (parse_entry(e) for e in entries) if item]
                title = _normalize_text(info.get("title")) or "YouTube playlist"
                _register_items(items, extra=[(title, [self.url])])
                result = {"url": self.url, "kind": "playlist", "title": title,
                          "channel": _normalize_text(info.get("channel") or info.get("uploader")), "items": items}
            else:
                item = parse_entry(info)
                if item is None:
                    raise ValueError("no playable video at that address")
                _register_items([item], extra=[(item["title"], [self.url, info.get("webpage_url") or ""])])
                result = {"url": self.url, "kind": "video", "title": item["title"],
                          "channel": item["channel"], "items": [item]}
            if not self._cancelled:
                self.infoReady.emit(result)
        except Exception as exc:
            if not self._cancelled:
                self.infoFailed.emit(self.url, str(exc))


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
    saveClicked = pyqtSignal(dict, str)      # (item, "mp3" | "mp4")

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
        meta_text = "  ·  ".join(sub_parts)
        if item.get("is_music"):
            meta_text = "♪  " + meta_text
        self.meta_lbl = QLabel(meta_text)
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

        # offline save: one click, the download runs in the background (see downloads.py)
        save_col = QVBoxLayout()
        save_col.setSpacing(6)
        save_col.setAlignment(Qt.AlignVCenter)
        self.save_buttons = {}
        for kind, label, tip in (("mp3", "♪ Save MP3", "Save the audio as MP3 to Music/Luma Downloads"),
                                 ("mp4", "▣ Save MP4", "Save the video as MP4 to Videos/Luma Downloads")):
            button = PillButton(label, "ghost", accent_color, radius=6.0, pad=8)
            button.setFont(_ui_font(11, QFont.DemiBold))
            button.setFixedSize(92, 26 if kind == "mp4" else 28)
            button.setToolTip(tip)
            button.clicked.connect(lambda _=False, k=kind: self.saveClicked.emit(self.item, k))
            save_col.addWidget(button)
            self.save_buttons[kind] = button
        layout.addLayout(btn_col)
        layout.addLayout(save_col)

    # ------------------------------------------------------------ public
    def set_thumbnail(self, pixmap):
        if isinstance(pixmap, QImage):
            pixmap = QPixmap.fromImage(pixmap)
        self._raw_pixmap = pixmap
        self.thumb.set_pixmap(pixmap)

    def set_save_state(self, kind, text, done=False):
        """Live progress on the save button ("42%"), its label back (or "Saved ✓") when done."""
        button = self.save_buttons.get(kind)
        if button is None:
            return
        button.setText(text)
        button.setEnabled(done or text.endswith("✓") or text.startswith(("♪", "▣")))

    def set_accent(self, color):
        self.accent_color = QColor(color)
        self.play_btn.set_accent(color)
        self.queue_btn.set_accent(color)
        for button in getattr(self, "save_buttons", {}).values():
            button.set_accent(color)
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
            self.setGraphicsEffect(None)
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
        if hover > 0.01:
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
        self.phase = -1.0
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

        centre = self.phase * 1.6 - 0.3
        half = 0.17

        def tone(x):
            return mix(self.BONE, self.SHINE, 1.0 - abs(x - centre) / half)

        gradient = QLinearGradient(0, 0, self.width(), 0)
        for x in sorted({0.0, 1.0, clamp(centre - half), clamp(centre), clamp(centre + half)}):
            gradient.setColorAt(x, tone(x))
        p.setClipPath(self._shapes())
        p.fillRect(self.rect(), gradient)


class FilterPills(QWidget):
    """Compact segmented control: All · Music · Videos.

    Custom painted (no extra widgets per segment), with a highlight that glides between segments.
    Colours follow the active Luma theme (C["accent"], C["panel"], C["border"], C["text"],
    C["muted"], C["hover"], C["ink"]); on the light Japanese theme, whose panel colour would clash
    with this always-dark dialog, it keeps the dialog's own dark tones and only borrows the accent."""

    changed = pyqtSignal(str)

    SEGMENTS = (
        ("all", "All", "Show every result"),
        ("music", "Music", "Songs, official audio, lyric videos (searching switches Quality to Audio Only)"),
        ("videos", "Videos", "Everything that is not music"),
    )
    H = 26
    PAD_X = 13
    INSET = 2.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_Hover, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self._accent = QColor(C.get("accent", "#FFB300"))
        self._current = 0
        self._hover = -1
        self._pos = Glide(0.0, self)       # highlight position (segment index, fractional while gliding)
        self._hover_a = Glide(0.0, self)
        self._pos.changed.connect(self.update)
        self._hover_a.changed.connect(self.update)
        self._font = _ui_font(11, QFont.Bold)
        self._layout_segments()

    # -- API
    def mode(self):
        return self.SEGMENTS[self._current][0]

    def set_mode(self, mode, animate=True, emit=False):
        for index, (key, _label, _tip) in enumerate(self.SEGMENTS):
            if key == mode:
                self._select(index, animate, emit)
                return

    def set_accent(self, color):
        self._accent = QColor(color)
        self.update()

    # -- geometry
    def _layout_segments(self):
        fm = QFontMetricsF(self._font)
        widths = [fm.horizontalAdvance(label) + 2 * self.PAD_X for _key, label, _tip in self.SEGMENTS]
        x = self.INSET
        self._rects = []
        for w in widths:
            self._rects.append(QRectF(x, self.INSET, w, self.H - 2 * self.INSET))
            x += w
        self.setFixedSize(int(math.ceil(x + self.INSET)), self.H)

    def _segment_at(self, pos):
        for index, rect in enumerate(self._rects):
            if rect.adjusted(-1, -self.INSET, 1, self.INSET).contains(QPointF(pos)):
                return index
        return -1

    def _rect_at(self, value):
        """The highlight rectangle for a fractional segment index (interpolated while gliding)."""
        lo = int(clamp(math.floor(value), 0, len(self._rects) - 1))
        hi = int(clamp(lo + 1, 0, len(self._rects) - 1))
        t = clamp(value - lo)
        a, b = self._rects[lo], self._rects[hi]
        return QRectF(a.left() + (b.left() - a.left()) * t, a.top(),
                      a.width() + (b.width() - a.width()) * t, a.height())

    def _palette(self):
        if is_light():
            return {"panel": QColor("#191B24"), "border": QColor("#2C303D"), "text": QColor("#F2F4F8"),
                    "muted": QColor("#8E95A8"), "hover": QColor("#232736"), "ink": QColor("#0D0E12")}
        return {key: QColor(C.get(key, fallback)) for key, fallback in (
            ("panel", "#14161d"), ("border", "#353a49"), ("text", "#ece9e2"),
            ("muted", "#8b8f9c"), ("hover", "#262a36"), ("ink", "#1a1206"))}

    # -- interaction
    def _select(self, index, animate=True, emit=True):
        index = int(clamp(index, 0, len(self.SEGMENTS) - 1))
        changed = index != self._current
        self._current = index
        if animate and Motion.enabled and self.isVisible():
            self._pos.spring(float(index), *Spring.SNAP)
        else:
            self._pos.set(float(index))
        self.update()
        if changed and emit:
            self.changed.emit(self.mode())

    def mouseMoveEvent(self, event):
        index = self._segment_at(event.pos())
        if index != self._hover:
            self._hover = index
            self._hover_a.set(0.0)
            if index >= 0:
                self._hover_a.to(1.0, 120)
                self.setToolTip(self.SEGMENTS[index][2])
            self.update()

    def leaveEvent(self, event):
        self._hover = -1
        self._hover_a.set(0.0)
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            index = self._segment_at(event.pos())
            if index >= 0:
                self._select(index)
        event.accept()

    def paintEvent(self, _event):
        pal = self._palette()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = outer.height() / 2.0
        p.setPen(QPen(pal["border"], 1.0))
        p.setBrush(pal["panel"])
        p.drawRoundedRect(outer, radius, radius)

        # hover feedback on an inactive segment
        if 0 <= self._hover != self._current and self._hover_a.value > 0.01:
            hover = QColor(pal["hover"])
            hover.setAlphaF(clamp(self._hover_a.value))
            rect = self._rects[self._hover]
            p.setPen(Qt.NoPen)
            p.setBrush(hover)
            p.drawRoundedRect(rect, rect.height() / 2.0, rect.height() / 2.0)

        # the active segment: an accent capsule that glides between segments
        active = self._rect_at(self._pos.value)
        p.setPen(Qt.NoPen)
        p.setBrush(self._accent)
        p.drawRoundedRect(active, active.height() / 2.0, active.height() / 2.0)

        p.setFont(self._font)
        for index, (key, label, _tip) in enumerate(self.SEGMENTS):
            rect = self._rects[index]
            # text colour blends to "ink" as the capsule passes underneath
            cover = clamp(1.0 - abs(self._pos.value - index))
            base = pal["text"] if index == self._hover else pal["muted"]
            p.setPen(mix(base, pal["ink"], cover))
            p.drawText(rect, Qt.AlignCenter, label)


class _ResultList(QListWidget):
    """The results; Enter plays the row that has the keyboard focus."""

    playRequested = pyqtSignal(object)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.currentItem() is not None:
            self.playRequested.emit(self.currentItem())
            return
        super().keyPressEvent(event)


class YouTubeDialog(QDialog):
    """YouTube Search & Direct URL/Playlist Stream Dialog (Multilingual IME Ready).

    Results can be narrowed instantly with the All · Music · Videos pills (no new request: the
    full list stays in memory). A search started while Music is selected looks for songs and
    switches Quality to Audio Only, unless the user picks a quality themselves. A pasted YouTube
    video or playlist link is looked up in the background, so its real title is known (and shown
    everywhere in the player) before it plays."""

    # (url, title, quality_code, enqueue)
    streamRequested = pyqtSignal(str, str, str, bool)
    saveRequested = pyqtSignal(str, str, str)     # (url, "mp3" | "mp4", title)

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
    HINT = "Double-click a video or click Play"
    URL_LOOKUP_DELAY = 450   # ms of quiet typing before a pasted link is looked up

    def __init__(self, parent=None):
        super().__init__(parent)
        self.accent_color = QColor("#FFB300")
        self._search_worker = None
        self._thumb_worker = None
        self._url_worker = None
        self._cards = []
        self._skeletons = []
        self._searching = False
        # results: the full, unfiltered list stays here; the view shows the filtered part
        self._all_items = []
        self._context = {"kind": "none"}       # what the list holds: search / video / playlist
        self._filter = "all"
        self._thumb_items = []                 # the list the thumbnail loader indexes into
        self._thumb_cache = {}                 # item url -> QPixmap (survives re-filtering)
        self._card_for_url = {}
        self._save_states = {}                 # url -> {"mp3": "42%", ...} (survives re-rendering)
        # quality follows the filter until the user picks one themselves
        self._auto_audio = False
        self._quality_before_auto = None
        self._quality_user_override = False
        # pasted links
        self._url_info = None                  # last finished lookup (dict from YouTubeUrlInfoWorker)
        self._url_pending = ""
        self._url_timer = QTimer(self)
        self._url_timer.setSingleShot(True)
        self._url_timer.setInterval(self.URL_LOOKUP_DELAY)
        self._url_timer.timeout.connect(self._lookup_pasted_url)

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
        # `activated` fires only for the user's own choice, never for setCurrentIndex()
        self.quality_combo.activated.connect(self._on_quality_activated)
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

        # ---- Status row: the result counter on the left, the All · Music · Videos pills on the right
        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.status_lbl = QLabel(
            "Tip: Select 'Audio Only (Music)' in Quality to enjoy YouTube songs with the Beat Visualizer!"
        )
        self.status_lbl.setFont(_ui_font(11, QFont.Normal))
        self.status_lbl.setStyleSheet("color: #8E95A8;")
        self.status_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        status_row.addWidget(self.status_lbl, 1)
        self.filter_pills = FilterPills(self)
        self.filter_pills.changed.connect(self._on_filter_changed)
        status_row.addWidget(self.filter_pills, 0, Qt.AlignRight | Qt.AlignVCenter)
        root.addLayout(status_row)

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
        self.filter_pills.set_accent(self.accent_color)

    # ------------------------------------------------------------ quality <-> filter
    def _selected_quality(self):
        return self.quality_combo.currentData() or "1080"

    def _set_quality_code(self, code):
        index = self.quality_combo.findData(code)
        if index >= 0 and index != self.quality_combo.currentIndex():
            self.quality_combo.setCurrentIndex(index)

    def _on_quality_activated(self, _index):
        """The user picked a quality: from now on the filter leaves it alone."""
        self._quality_user_override = True
        self._auto_audio = False

    def _sync_quality_to_filter(self):
        """Music -> Audio Only; Videos / All -> back to the video quality, but only if it was this
        dialog (not the user) that switched to audio."""
        if self._quality_user_override:
            return
        if self._filter == "music":
            if self._selected_quality() != "audio":
                self._quality_before_auto = self._selected_quality()
                self._set_quality_code("audio")
                self._auto_audio = True
        elif self._auto_audio:
            self._set_quality_code(self._quality_before_auto or "1080")
            self._auto_audio = False
            self._quality_before_auto = None

    def _on_filter_changed(self, mode):
        self._filter = mode
        self._quality_user_override = False   # a new filter choice is a new request
        self._sync_quality_to_filter()
        if self._all_items:
            self._render_results(animate=True)     # instant: no new request
        elif not self._searching:
            self.status_lbl.setText(self._idle_hint())

    def _idle_hint(self):
        if self._filter == "music":
            return "Music: searches look for songs and play them as Audio Only with the Beat Visualizer"
        if self._filter == "videos":
            return "Videos: searches skip songs and lyric videos"
        return "Tip: Select 'Audio Only (Music)' in Quality to enjoy YouTube songs with the Beat Visualizer!"

    # ------------------------------------------------------------ input
    def _on_input_changed(self, text):
        if is_stream_url(text):
            self.action_btn.setText("▶ Play URL")
            self._url_pending = _normalize_text(text)
            if self._is_lookup_url(self._url_pending):
                self._url_timer.start()      # debounced: pasting or typing more restarts it
        else:
            self.action_btn.setText("Search")
            self._url_timer.stop()
            self._url_pending = ""

    @staticmethod
    def _is_lookup_url(url):
        return bool(youtube_id(url) or is_youtube_playlist_url(url))

    def _on_primary_action(self):
        raw = _normalize_text(self.search_input.text())
        if not raw:
            return
        if is_stream_url(raw):
            self._play_url(raw)
            return
        self._start_search(raw)

    def _play_url(self, url):
        """Stream a pasted link. With a finished lookup the real title goes along (and a playlist
        plays its visible entries in order: the first now, the rest queued)."""
        quality = self._selected_quality()
        info = self._url_info if self._url_info and self._url_info.get("url") == url else None
        if info and info["kind"] == "playlist" and info["items"]:
            entries = self._visible_items() or info["items"]
            first, rest = entries[0], entries[1:]
            self.streamRequested.emit(first["url"], first["title"], quality, False)
            for item in rest:
                self.streamRequested.emit(item["url"], item["title"], quality, True)
        else:
            title = (info["title"] if info else "") or stream_titles().title_for(url) or "YouTube Stream"
            self.streamRequested.emit(url, title, quality, False)
        self.hide()

    # ------------------------------------------------------------ pasted links
    def _lookup_pasted_url(self):
        url = self._url_pending
        if not url or not self._is_lookup_url(url):
            return
        if self._url_info and self._url_info.get("url") == url:
            return
        if self._url_worker is not None and getattr(self._url_worker, "url", "") == url:
            return
        self._cancel_workers()
        self._clear_results()
        self._all_items = []
        self._context = {"kind": "lookup", "url": url}
        self._searching = True
        playlist = is_youtube_playlist_url(url)
        self.status_lbl.setText("Fetching playlist details..." if playlist else "Fetching video details...")
        self._show_skeletons(3 if playlist else 1)

        worker = YouTubeUrlInfoWorker(url, parent=self)
        worker.infoReady.connect(self._on_url_info)
        worker.infoFailed.connect(self._on_url_failed)
        self._url_worker = worker
        worker.start()

    def _on_url_info(self, info):
        if not self._is_current(self._url_worker):
            return
        self._url_worker = None
        self._url_info = info
        self._finish_search()
        self._context = {"kind": info["kind"], "url": info["url"], "title": info.get("title", "")}
        self._show_items(info["items"])

    def _on_url_failed(self, url, err):
        if not self._is_current(self._url_worker):
            return
        self._url_worker = None
        self._finish_search()
        self._context = {"kind": "none"}
        self.status_lbl.setText("Could not read that link (%s) · ▶ Play URL still tries to stream it" % err[:90])

    # ------------------------------------------------------------ searching
    def _start_search(self, query):
        self._cancel_workers()
        self._clear_results()
        self._all_items = []
        self._sync_quality_to_filter()      # Music -> Audio Only (unless the user chose otherwise)
        self._searching = True
        self._context = {"kind": "search", "query": query}
        self.action_btn.setEnabled(False)
        label = {"music": "music", "videos": "videos"}.get(self._filter, "")
        what = f"{label} for '{query}'" if label else f"'{query}'"
        self.status_lbl.setText(f"Searching YouTube {what}...")
        self._show_skeletons()

        worker = YouTubeSearchWorker(query, max_results=15, mode=self._filter, parent=self)
        worker.resultsReady.connect(self._on_search_results)
        worker.searchFailed.connect(self._on_search_error)
        self._search_worker = worker
        worker.start()

    def _cancel_workers(self):
        for worker in (self._search_worker, self._thumb_worker, self._url_worker):
            if worker is not None:
                worker.cancel()
        self._search_worker = None
        self._thumb_worker = None
        self._url_worker = None

    def _is_current(self, worker):
        """False for a signal that a cancelled or replaced worker delivered late."""
        sender = self.sender()
        return sender is None or (worker is not None and sender is worker)

    def _clear_results(self):
        self._skeletons = []
        self._cards = []
        self._card_for_url = {}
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
            self._all_items = []
            self.status_lbl.setText("No videos found. Try different keywords.")
            return
        self._show_items(items)

    def _show_items(self, items):
        """Keep the full list, draw the filtered view and fetch every thumbnail once."""
        self._all_items = list(items)
        self._thumb_cache = {}
        self._render_results(animate=True)
        worker = ThumbnailBatchLoader(self._all_items, parent=self)
        worker.thumbLoaded.connect(self._on_thumb_loaded)
        self._thumb_items = list(self._all_items)
        self._thumb_worker = worker
        worker.start()

    # ------------------------------------------------------------ filtering (client side)
    def _matches(self, item):
        if self._filter == "music":
            return bool(item.get("is_music"))
        if self._filter == "videos":
            return not item.get("is_music")
        return True

    def _visible_items(self):
        return [item for item in self._all_items if self._matches(item)]

    def _status_text(self, shown, total):
        kind = self._context.get("kind")
        word = {"music": "Music", "videos": "Video"}.get(self._filter, "")
        plural = "" if shown == 1 else "s"
        if kind == "video":
            if shown:
                return "YouTube video · press Enter or ▶ Play URL to stream it, or click Play"
            other = "a music track" if self._filter == "videos" else "not music"
            return f"This link is {other} · select All to see it"
        if kind == "playlist":
            name = self._context.get("title") or "YouTube playlist"
            if self._filter == "all":
                return f"Playlist “{name}” · {total} videos · ▶ Play URL plays them in order"
            return f"Playlist “{name}” · showing {shown} {word} of {total} · ▶ Play URL plays these in order"
        if self._filter == "all":
            return f"Found {total} result{'' if total == 1 else 's'} · {self.HINT}"
        if not shown:
            return f"No {word} results among these {total} · search again with {word if word == 'Music' else 'Videos'} selected"
        return f"Showing {shown} {word} result{plural} · {self.HINT}"

    def _render_results(self, animate=True):
        self._clear_results()
        visible = self._visible_items()
        self.status_lbl.setText(self._status_text(len(visible), len(self._all_items)))
        for index, item in enumerate(visible):
            list_item = QListWidgetItem()
            list_item.setSizeHint(QSize(0, 96))
            list_item.setData(Qt.UserRole, item)

            card = YouTubeResultCard(item, accent_color=self.accent_color, parent=self)
            card.playClicked.connect(self._on_card_play)
            card.queueClicked.connect(self._on_card_queue)
            card.saveClicked.connect(self._on_card_save)
            state = self._save_states.get(item["url"], {})
            for kind, text in state.items():
                card.set_save_state(kind, text, done=text.endswith("✓"))
            cached = self._thumb_cache.get(item["url"])
            if cached is not None:
                card.set_thumbnail(cached)

            self.results_list.addItem(list_item)
            self.results_list.setItemWidget(list_item, card)
            self._cards.append(card)
            self._card_for_url[item["url"]] = card
            if animate:
                card.appear(22 * min(index, 9))

    def _on_thumb_loaded(self, idx, image):
        if not self._is_current(self._thumb_worker):
            return
        if not 0 <= idx < len(self._thumb_items):
            return
        url = self._thumb_items[idx]["url"]
        pixmap = QPixmap.fromImage(image)
        self._thumb_cache[url] = pixmap
        card = self._card_for_url.get(url)
        if card is not None:
            card.set_thumbnail(pixmap)

    def _on_current_changed(self, current, previous):
        for list_item, selected in ((previous, False), (current, True)):
            if list_item is not None:
                card = self.results_list.itemWidget(list_item)
                if isinstance(card, YouTubeResultCard):
                    card.set_selected(selected)

    # ------------------------------------------------------------ loading placeholders
    def _show_skeletons(self, rows=None):
        for _ in range(rows or self.SKELETON_ROWS):
            list_item = QListWidgetItem()
            list_item.setSizeHint(QSize(0, 96))
            list_item.setFlags(Qt.NoItemFlags)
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

    def _on_card_save(self, item, kind):
        self.saveRequested.emit(item["url"], kind, item.get("title", ""))

    def set_save_progress(self, url, kind, text, done=False):
        """Called by the player while a save runs; also shown in the status line."""
        self._save_states.setdefault(url, {})[kind] = text
        card = self._card_for_url.get(url)
        if card is not None:
            card.set_save_state(kind, text, done=done)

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
        self._url_timer.stop()
        self._cancel_workers()

    def closeEvent(self, event):
        if self._thumb_worker is not None:
            self._thumb_worker.cancel()
        super().closeEvent(event)
