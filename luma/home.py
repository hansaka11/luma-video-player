"""The home screen's "Continue Watching & Recent": a history of local files and YouTube videos,
and the Liquid Glass card grid that shows it when nothing is playing.

HomeHistory keeps the last MAX_ITEMS things watched in QSettings (one small JSON string):
kind ("file" / "youtube"), target (path / URL), title, position, duration, quality, when.
The player updates the playing entry every few seconds and on stop / close.

HomeHub is the grid: up to MAX_ITEMS glass cards (thumbnail, title, "12:34 / 45:00", a
progress line), a heading with "Open media", "YouTube" and "Clear history". Cards are custom
painted from the theme palette; thumbnails arrive later from the frame grabber (local files)
or i.ytimg.com (YouTube) and are cached on disk.
"""

import json
import os
import time

from PyQt5.QtCore import QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PyQt5.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget

from .motion import Glide, Motion, clamp
from .streams import display_title, youtube_id
from .theme import col, is_light, rpx, ui_font
from .util import format_time

MAX_ITEMS = 10
FINISHED = 0.97


class HomeHistory:
    KEY = "home_history_json"

    def __init__(self, settings):
        self._settings = settings
        try:
            data = json.loads(str(settings.value(self.KEY, "") or "[]"))
        except ValueError:
            data = []
        self.items = [d for d in data if isinstance(d, dict) and d.get("target")] if isinstance(data, list) else []
        self._dirty = False

    @staticmethod
    def _same(a, kind, target):
        if a.get("kind") != kind:
            return False
        if kind == "youtube":
            return (youtube_id(a.get("target")) or a.get("target")) == (youtube_id(target) or target)
        return os.path.normcase(a.get("target", "")) == os.path.normcase(target)

    def find(self, kind, target):
        for item in self.items:
            if self._same(item, kind, target):
                return item
        return None

    def touch(self, kind, target, title="", pos=None, dur=None, quality=None):
        """Move an entry to the front (creating it); position / duration if given."""
        item = self.find(kind, target)
        if item is None:
            item = {"kind": kind, "target": target, "title": title, "pos": 0, "dur": 0}
        else:
            self.items.remove(item)
        if title:
            item["title"] = title
        if pos is not None:
            item["pos"] = int(max(0, pos))
        if dur is not None and dur > 0:
            item["dur"] = int(dur)
        if quality:
            item["quality"] = quality
        item["ts"] = time.time()
        self.items.insert(0, item)
        del self.items[MAX_ITEMS:]
        self._dirty = True
        return item

    def update_position(self, kind, target, pos, dur):
        item = self.find(kind, target)
        if item is None:
            return
        item["pos"] = int(max(0, pos))
        if dur > 0:
            item["dur"] = int(dur)
        self._dirty = True

    def remove(self, kind, target):
        item = self.find(kind, target)
        if item is not None:
            self.items.remove(item)
            self._dirty = True

    def clear(self):
        self.items = []
        self._dirty = True
        self.flush()

    def visible(self):
        """What the home screen shows: local files that still exist, YouTube items, newest first."""
        out = []
        for item in self.items:
            if item.get("kind") == "file" and not os.path.exists(item.get("target", "")):
                continue
            out.append(dict(item))
        return out

    def flush(self):
        if self._dirty:
            self._settings.setValue(self.KEY, json.dumps(self.items, ensure_ascii=False))
            self._dirty = False


def item_title(item):
    title = item.get("title") or ""
    if item.get("kind") == "file":
        return title or os.path.splitext(os.path.basename(item.get("target", "")))[0]
    return display_title(item.get("target", ""), fallback=title) or title or "YouTube video"


def item_fraction(item):
    dur = item.get("dur") or 0
    return clamp(item.get("pos", 0) / float(dur)) if dur > 0 else 0.0


# ---------------------------------------------------------------- one card
class HomeCard(QWidget):
    clicked = pyqtSignal(dict)

    W, H = 208, 172
    THUMB_H = 108

    def __init__(self, item, parent=None):
        super().__init__(parent)
        self.item = dict(item)
        self.thumb = None
        self.setFixedSize(QSize(self.W, self.H))
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(item_title(item))
        self._hover = Glide(0.0, self)
        self._hover.changed.connect(lambda _v: self.update())

    def set_thumb(self, pixmap):
        self.thumb = pixmap
        self.update()

    def enterEvent(self, event):
        self._hover.to(1.0, Motion.FAST if Motion.enabled else 1)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover.to(0.0, Motion.BASE if Motion.enabled else 1)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit(self.item)
        super().mouseReleaseEvent(event)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        h = self._hover.value
        lift = 2.0 * h
        card = QRectF(1, 1 - lift + 2, self.W - 2, self.H - 4)
        radius = max(6.0, min(16.0, rpx("rpanel")))
        light = is_light()
        # glass body: translucent smoke with a brighter rim, lifting slightly on hover
        body = QColor(255, 255, 255, int(16 + 12 * h)) if not light else QColor(0, 0, 0, int(10 + 8 * h))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, int(60 + 30 * h)))
        p.drawRoundedRect(card.translated(0, 3), radius, radius)
        p.setBrush(body)
        p.drawRoundedRect(card, radius, radius)
        rim = QLinearGradient(card.topLeft(), card.bottomLeft())
        rim.setColorAt(0.0, QColor(255, 255, 255, int(70 + 50 * h)))
        rim.setColorAt(1.0, col("accent", 0.20 + 0.45 * h))
        p.setPen(QPen(rim, 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

        # thumbnail (or an icon tile while it loads)
        thumb = QRectF(card.left() + 6, card.top() + 6, card.width() - 12, self.THUMB_H)
        clip = QPainterPath()
        clip.addRoundedRect(thumb, radius - 3, radius - 3)
        p.save()
        p.setClipPath(clip)
        if self.thumb is not None and not self.thumb.isNull():
            pm = self.thumb.scaled(int(thumb.width() * self.devicePixelRatioF()), int(thumb.height() * self.devicePixelRatioF()),
                                   Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            pm.setDevicePixelRatio(self.devicePixelRatioF())
            sx = (pm.width() / pm.devicePixelRatio() - thumb.width()) / 2.0
            sy = (pm.height() / pm.devicePixelRatio() - thumb.height()) / 2.0
            p.drawPixmap(QRectF(thumb.left() - sx, thumb.top() - sy, pm.width() / pm.devicePixelRatio(),
                                pm.height() / pm.devicePixelRatio()), pm, QRectF(pm.rect()))
        else:
            grad = QLinearGradient(thumb.topLeft(), thumb.bottomRight())
            grad.setColorAt(0.0, col("accent", 0.28))
            grad.setColorAt(1.0, QColor(10, 11, 15, 220))
            p.fillRect(thumb, grad)
            p.setPen(QColor(255, 255, 255, 170))
            p.setFont(ui_font(22, QFont.Bold))
            p.drawText(thumb, Qt.AlignCenter, "▶" if self.item.get("kind") == "youtube" else "♪" if self._is_audio() else "▣")
        # source badge
        badge = "YouTube" if self.item.get("kind") == "youtube" else ""
        if badge:
            f = ui_font(10, QFont.Bold)
            bw = QFontMetrics(f).horizontalAdvance(badge) + 12
            r = QRectF(thumb.left() + 6, thumb.top() + 6, bw, 17)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(230, 0, 18, 225))
            p.drawRoundedRect(r, 4, 4)
            p.setPen(QColor(255, 255, 255))
            p.setFont(f)
            p.drawText(r, Qt.AlignCenter, badge)
        # progress line along the bottom of the thumbnail
        frac = item_fraction(self.item)
        if frac > 0.0:
            track = QRectF(thumb.left(), thumb.bottom() - 4, thumb.width(), 4)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawRect(track)
            p.setBrush(col("accent"))
            p.drawRect(QRectF(track.left(), track.top(), track.width() * frac, 4))
        p.restore()

        # title and time
        text = col("text") if light else QColor(244, 244, 248)
        muted = col("muted") if light else QColor(196, 199, 210, 210)
        tf = ui_font(13, QFont.DemiBold)
        fm = QFontMetrics(tf)
        title_rect = QRectF(card.left() + 10, thumb.bottom() + 6, card.width() - 20, 20)
        p.setFont(tf)
        p.setPen(text)
        p.drawText(title_rect, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(item_title(self.item), Qt.ElideRight, int(title_rect.width())))
        pos, dur = self.item.get("pos", 0), self.item.get("dur", 0)
        if dur > 0 and frac >= FINISHED:
            note = "Watched  ·  %s" % format_time(dur)
        elif dur > 0:
            note = "%s / %s" % (format_time(pos), format_time(dur))
        else:
            note = "Not started"
        p.setFont(ui_font(11, QFont.DemiBold))
        p.setPen(muted)
        p.drawText(QRectF(card.left() + 10, title_rect.bottom() + 1, card.width() - 20, 18), Qt.AlignLeft | Qt.AlignVCenter, note)

    def _is_audio(self):
        from .util import AUDIO_EXTS
        return str(self.item.get("target", "")).lower().endswith(AUDIO_EXTS)


# ---------------------------------------------------------------- the grid
class HomeHub(QWidget):
    open_item = pyqtSignal(dict)
    clear_history = pyqtSignal()
    open_media = pyqtSignal()
    open_youtube = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        from .widgets import IconButton

        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._cards = []
        self._items = []
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 20, 28, 20)
        root.setSpacing(14)
        head = QHBoxLayout()
        head.setSpacing(8)
        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        self.title = QLabel("Continue Watching")
        self.title.setObjectName("stage_title")
        self.sub = QLabel("Pick up where you left off")
        self.sub.setObjectName("stage_sub")
        title_box.addWidget(self.title)
        title_box.addWidget(self.sub)
        head.addLayout(title_box)
        head.addStretch()
        self.open_button = IconButton("folder", "Choose videos or audio files (Ctrl+O)", size=None, kind="primary", text="Open media")
        self.open_button.setFixedHeight(32)
        self.yt_button = IconButton(None, "Search YouTube or paste a link (Ctrl+Y)", size=None, kind="pill", text="▶  YouTube")
        self.yt_button.setFixedHeight(32)
        self.clear_button = IconButton(None, "Forget everything on this screen", size=None, kind="pill", text="Clear history")
        self.clear_button.setFixedHeight(32)
        for button in (self.open_button, self.yt_button, self.clear_button):
            head.addWidget(button)
        self.open_button.clicked.connect(self.open_media)
        self.yt_button.clicked.connect(self.open_youtube)
        self.clear_button.clicked.connect(self.clear_history)
        root.addLayout(head)
        self.grid_host = QWidget()
        self.grid_host.setAttribute(Qt.WA_TranslucentBackground, True)
        self.grid = QGridLayout(self.grid_host)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(14)
        self.grid.setVerticalSpacing(14)
        self.grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        root.addWidget(self.grid_host, 1)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def cards(self):
        return list(self._cards)

    def set_items(self, items, thumbs=None):
        """items: HomeHistory.visible(); thumbs: {target: QPixmap} already on hand."""
        self._items = list(items)[:MAX_ITEMS]
        for card in self._cards:
            self.grid.removeWidget(card)
            card.hide()                 # gone at once (deleteLater waits for the event loop)
            card.setParent(None)
            card.deleteLater()
        self._cards = []
        for item in self._items:
            card = HomeCard(item, self.grid_host)
            card.clicked.connect(self.open_item)
            pm = (thumbs or {}).get(item.get("target"))
            if pm is not None:
                card.set_thumb(pm)
            self._cards.append(card)
        self._relayout()

    def set_thumb(self, target, pixmap):
        for card in self._cards:
            if card.item.get("target") == target:
                card.set_thumb(pixmap)

    def _columns(self):
        usable = max(HomeCard.W, self.width() - 56)
        return max(1, min(5, int((usable + 14) // (HomeCard.W + 14))))

    def _rows_that_fit(self):
        usable = self.height() - 20 - 20 - 14 - 44
        return max(1, int((usable + 14) // (HomeCard.H + 14)))

    def _relayout(self):
        cols = self._columns()
        rows = self._rows_that_fit()
        for card in self._cards:
            self.grid.removeWidget(card)
        for i, card in enumerate(self._cards):
            r, c = divmod(i, cols)
            visible = r < rows
            card.setVisible(visible)
            if visible:
                self.grid.addWidget(card, r, c)
        self.sub.setText("Pick up where you left off  ·  %d recent" % len(self._cards))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._cards:
            self._relayout()
