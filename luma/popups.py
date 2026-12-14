"""Floating panels: the playlist, the speed chooser and the keyboard shortcut sheet.

All of them are click-away popups that spring into place and fade out again when closed from
code. They share the Liquid Glass renderer in overlay.py (glass_surface / glass_shadow), so in full
screen they match the floating control bar, the HUD pills and the time bubble exactly. Both the
shadows and the glass are cached pixmaps, so nothing that moves inside a popup (the playlist's
equaliser, say) ever forces the glass or shadow to be recomputed per frame.
"""

import math
import time

from PyQt5.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QPainter,
    QPen,
)
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from .motion import Ease, Glide, Motion, Spring, Ticker, clamp, ease_out, lerp
from .overlay import GlassMode, glass_shadow, glass_surface
from .theme import GLASS_ALPHA, C, col, rpx, ui_font
from .util import format_time
from .widgets import Chip, IconButton

# data roles carried by playlist items
ROLE_PATH = Qt.UserRole
ROLE_UID = Qt.UserRole + 1
ROLE_DUR = Qt.UserRole + 2        # duration in ms, once known
ROLE_PROGRESS = Qt.UserRole + 3   # watched fraction 0..1, when resumable


def _light_theme():
    return QColor(C["panel"]).lightnessF() > 0.55


# ---------------------------------------------------------------- base popup (Liquid Glass)
class AnimatedPopup(QWidget):
    """A click-away Liquid Glass popup that springs into place, and fades out when closed from code."""

    closed = pyqtSignal()
    PAD = 18  # transparent margin around the card for its shadow

    def __init__(self, parent, card=True):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.closed_at = 0.0
        self.drift = -14          # pixels it travels while appearing (negative = comes down)
        self._anchor = QPoint()
        self._closing = False
        self._alpha = -1
        self._at = QPoint(-99999, -99999)
        self._t = Glide(0.0, self)
        self._t.changed.connect(self._apply)
        self.frame = None
        if card:
            shell = QVBoxLayout(self)
            shell.setContentsMargins(self.PAD, self.PAD, self.PAD, self.PAD)
            self.frame = QFrame()
            self.frame.setObjectName("dropdown")
            self.frame.setAutoFillBackground(False)
            self.frame.setStyleSheet(
                "#dropdown { background: transparent; background-color: transparent; border: none; }"
            )
            shell.addWidget(self.frame)

    def _glass_layer(self, w, h, radius):
        """The cached Liquid Glass card. Over the video (full screen / cinema mode) the glass is the
        thinner smoked obsidian of every other floating surface; in the normal window, where the
        popup sits over the interface, it is a touch denser so busy controls never show through."""
        alpha = GLASS_ALPHA["popup"] if GlassMode.immersive else GLASS_ALPHA["panel"]
        return glass_surface(w, h, radius, self.devicePixelRatioF(), alpha, rim=True, light=_light_theme())

    def open_at(self, pos, size):
        """Open with the card's top-left corner at global `pos`; `size` is the card's size."""
        self.setFixedSize(size.width() + 2 * self.PAD, size.height() + 2 * self.PAD)
        self._anchor = QPoint(pos.x() - self.PAD, pos.y() - self.PAD)
        self._closing = False
        self._alpha = -1
        self._at = QPoint(-99999, -99999)
        self._t.set(0.0)
        self._apply(0.0)
        self.show()
        self._t.spring(1.0, 0.34, 0.68)   # a touch of give as it lands

    def close_animated(self):
        if not self.isVisible() or self._closing:
            return
        self._closing = True
        self._t.to(0.0, Motion.FAST, Ease.ACCELERATE)

    def _apply(self, t):
        # native calls only when the value changes on screen (8-bit opacity, whole pixels)
        alpha = int(round(clamp(t) * 255))
        if alpha != self._alpha:
            self._alpha = alpha
            self.setWindowOpacity(alpha / 255.0)
        at = QPoint(self._anchor.x(), self._anchor.y() + int(round((1.0 - t) * self.drift)))
        if at != self._at:
            self._at = at
            self.move(at)
        if self._closing and t <= 0.001:
            self._closing = False
            self.hide()

    def paintEvent(self, _):
        if self.frame is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(self.rect()).adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)
        if card.width() <= 4.0 or card.height() <= 4.0:
            return
        radius = rpx("rpanel")
        glass_shadow(p, card, radius, 1.8)
        glass_pix = self._glass_layer(card.width(), card.height(), radius)
        p.drawPixmap(card.topLeft(), glass_pix)

    def hideEvent(self, event):
        self.closed_at = time.monotonic()
        self._closing = False
        self.closed.emit()
        super().hideEvent(event)


# ---------------------------------------------------------------- playlist
class ReorderList(QListWidget):
    """A list you can reorder by dragging; tells the owner once the drop has landed.

    It also paints what makes the rows feel alive: a highlight that glides from row to row under
    the pointer, a marker that slides to the video now playing, and the rows rising in one after
    another when the list opens."""

    reordered = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.hover_pos = Glide(0.0, self)    # the highlight's row (fractional while it glides)
        self.hover_a = Glide(0.0, self)
        self.mark_pos = Glide(0.0, self)     # the accent marker's row
        self.mark_a = Glide(0.0, self)
        self.flash = Glide(0.0, self)        # a short glow on the row that just started playing
        self.flash_row = -1
        self.reveal = Glide(1.0, self)       # 0..1 entrance of the rows
        self._hover_row = -1
        self._mark_row = -1
        self._visual = None                  # {row: position among the shown rows} while filtered
        for glide in (self.hover_pos, self.hover_a, self.mark_pos, self.mark_a, self.flash, self.reveal):
            glide.changed.connect(self._repaint)

    def _repaint(self, *_):
        self.viewport().update()

    # -- filtering (rows are hidden, never moved: the queue order stays exactly as it is)
    def set_hidden_rows(self, hidden):
        """Hide the rows in `hidden` (a set of row numbers), show every other row."""
        hidden = set(hidden or ())
        state = (frozenset(hidden), self.count())
        if state == getattr(self, "_filter_state", None):
            return          # nothing changed: keep the hover and the playing-row glow as they are
        self._filter_state = state
        for row in range(self.count()):
            item = self.item(row)
            if item.isHidden() != (row in hidden):
                item.setHidden(row in hidden)
        if hidden:
            shown = [row for row in range(self.count()) if row not in hidden]
            self._visual = {row: i for i, row in enumerate(shown)}
        else:
            self._visual = None
        self._hover_row = -1
        self.hover_a.set(0.0)
        self.mark(self._mark_row, animate=False)

    def visual_index(self, row):
        """Where `row` is drawn, counted in rows from the top of the list (-1 when hidden)."""
        if row < 0:
            return -1
        if self._visual is None:
            return row
        return self._visual.get(row, -1)

    # -- hover
    def _set_hover(self, row):
        if row == self._hover_row:
            return
        self._hover_row = row
        vis = self.visual_index(row)
        if vis < 0:
            self.hover_a.to(0.0, 170)
            return
        if self.hover_a.value < 0.05:
            self.hover_pos.set(vis)
        else:
            self.hover_pos.spring(vis, 0.22, 0.88)
        self.hover_a.to(1.0, 140)

    def _row_at(self, pos):
        item = self.itemAt(pos)
        return self.row(item) if item is not None else -1

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if self.state() != QAbstractItemView.DraggingState:
            self._set_hover(self._row_at(event.pos()))

    def viewportEvent(self, event):
        if event.type() == QEvent.Leave:
            self._set_hover(-1)
        return super().viewportEvent(event)

    def wheelEvent(self, event):
        super().wheelEvent(event)
        QTimer.singleShot(0, self._refresh_hover)   # the row under a still pointer changes as the list scrolls

    def _refresh_hover(self):
        view = self.viewport()
        if view.underMouse():
            self._set_hover(self._row_at(view.mapFromGlobal(QCursor.pos())))

    # -- the playing row
    def mark(self, row, animate):
        """Slide the marker to `row` (-1: none) and make the row glow once."""
        self._mark_row = row
        vis = self.visual_index(row)
        if vis < 0:   # no current video, or it is filtered out of view
            self.mark_a.set(0.0) if not animate else self.mark_a.to(0.0, 160)
            return
        if animate and self.mark_a.value > 0.05:
            self.mark_pos.spring(vis, 0.34, 0.78)
        else:
            self.mark_pos.set(vis)
        if animate:
            self.mark_a.to(1.0, 200)
            self.flash_row = row
            self.flash.set(1.0)
            self.flash.to(0.0, 1100, Ease.STANDARD)
        else:
            self.mark_a.set(1.0)
            self.flash.set(0.0)

    def start_reveal(self):
        if Motion.enabled:
            self.reveal.set(0.0)
            self.reveal.to(1.0, 760, Ease.STANDARD)
        else:
            self.reveal.set(1.0)

    def entrance(self, row):
        """(opacity, rise in px) of a row while the list is filling in."""
        progress = self.reveal.value
        if progress >= 0.999:
            return 1.0, 0.0
        first = self.verticalScrollBar().value() // PlaylistDelegate.ROW_H
        local = clamp((progress * 1.6 - max(0, self.visual_index(row) - first) * 0.09) / 0.6)
        k = ease_out(local)
        return k, (1.0 - k) * 10.0

    # -- painting
    def paintEvent(self, event):
        row_h = PlaylistDelegate.ROW_H
        scroll = self.verticalScrollBar().value()
        width = self.viewport().width()
        if self.hover_a.value > 0.01 and self.state() != QAbstractItemView.DraggingState and self.reveal.value > 0.5:
            p = QPainter(self.viewport())
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            ha = clamp(self.hover_a.value)
            if _light_theme():
                p.setBrush(col("raised", ha))
            else:
                p.setBrush(QColor(255, 255, 255, int(24 * ha)))
            radius = rpx("rbtn")
            p.drawRoundedRect(QRectF(2, self.hover_pos.value * row_h - scroll + 1, width - 4, row_h - 2), radius, radius)
            p.end()
        super().paintEvent(event)
        if self.mark_a.value > 0.01 and self.reveal.value > 0.3:
            p = QPainter(self.viewport())
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(col("accent", clamp(self.mark_a.value)))
            top = self.mark_pos.value * row_h - scroll + (row_h - 22) / 2.0
            p.drawRoundedRect(QRectF(3, top, 3, 22), 1.5, 1.5)
            p.end()

    def dropEvent(self, event):
        super().dropEvent(event)
        self._set_hover(-1)
        self.reordered.emit()


class PlaylistDelegate(QStyledItemDelegate):
    """Paints a row: number or animated equaliser, title, length, and a watched-progress line."""

    ROW_H = 46

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_row = -1
        self.playing = False
        self.paused = Glide(1.0, self)     # 0 while playing, 1 when paused: the bars settle and rise again

    def sizeHint(self, option, index):
        return QSize(option.rect.width(), self.ROW_H)

    def paint(self, p, option, index):
        view = self.parent()
        opacity, rise = view.entrance(index.row()) if isinstance(view, ReorderList) else (1.0, 0.0)
        if opacity <= 0.0:
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        if opacity < 1.0:
            p.setOpacity(opacity)
            p.translate(0, rise)
        rect = QRectF(option.rect).adjusted(2, 1, -2, -1)
        radius = rpx("rbtn")
        current = index.row() == self.current_row

        p.setPen(Qt.NoPen)
        if current:
            glow = view.flash.value if isinstance(view, ReorderList) and view.flash_row == index.row() else 0.0
            p.setBrush(col("accent", 0.16 + 0.24 * clamp(glow)))
            p.drawRoundedRect(rect, radius, radius)

        lead = QRectF(rect.left() + 8, rect.top(), 28, rect.height())
        if current:
            self._equaliser(p, lead)
        else:
            p.setPen(col("muted"))
            p.setFont(ui_font(12, QFont.DemiBold))
            p.drawText(lead, Qt.AlignCenter, str(index.row() + 1))

        right = rect.right() - 12
        duration = index.data(ROLE_DUR)
        if duration:
            text = format_time(duration)
            p.setFont(ui_font(12, QFont.DemiBold))
            width = QFontMetrics(p.font()).horizontalAdvance(text)
            p.setPen(col("muted"))
            p.drawText(QRectF(right - width, rect.top(), width, rect.height()), Qt.AlignVCenter | Qt.AlignRight, text)
            right -= width + 12

        progress = index.data(ROLE_PROGRESS)
        has_bar = isinstance(progress, float) and 0.0 < progress < 1.0
        font = ui_font(13, QFont.Bold if current else QFont.DemiBold)
        p.setFont(font)
        p.setPen(col("accent") if current else col("text"))
        left = lead.right() + 6
        text_rect = QRectF(left, rect.top(), max(10.0, right - left), rect.height() - (5 if has_bar else 0))
        title = QFontMetrics(font).elidedText(str(index.data(Qt.DisplayRole)), Qt.ElideMiddle, int(text_rect.width()))
        p.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, title)

        if has_bar:
            track = QRectF(left, rect.bottom() - 8, max(10.0, right - left), 3)
            p.setPen(Qt.NoPen)
            p.setBrush(col("line"))
            p.drawRoundedRect(track, 1.5, 1.5)
            p.setBrush(col("accent", 0.9))
            p.drawRoundedRect(QRectF(track.left(), track.top(), track.width() * progress, 3), 1.5, 1.5)
        p.restore()

    def _equaliser(self, p, area):
        """Three bars that dance while playing and settle into a still shape when paused."""
        now = time.monotonic()
        count, bar, gap = 3, 3.4, 2.4
        x = area.center().x() - (count * bar + (count - 1) * gap) / 2.0
        base = area.center().y() + 8
        still = self.paused.value if Motion.enabled else 1.0
        p.setPen(Qt.NoPen)
        p.setBrush(col("accent"))
        for i in range(count):
            rest = (0.35, 0.8, 0.55)[i]
            level = rest
            if still < 0.999:
                wave = 0.5 + 0.34 * math.sin(now * (5.4 + i * 1.7) + i * 1.9) + 0.16 * math.sin(now * (9.1 + i) + i * 0.7)
                level = lerp(wave, rest, still)
            height = 4 + 12 * level
            p.drawRoundedRect(QRectF(x + i * (bar + gap), base - height, bar, height), 1.5, 1.5)


class PlaylistPopup(AnimatedPopup):
    play_requested = pyqtSignal(int)
    context_requested = pyqtSignal(int, QPoint)
    clear_requested = pyqtSignal()
    shuffle_toggled = pyqtSignal(bool)
    reordered = pyqtSignal()
    save_requested = pyqtSignal()
    load_requested = pyqtSignal()

    WIDTH = 360

    def __init__(self, parent):
        super().__init__(parent)
        layout = QVBoxLayout(self.frame)
        layout.setContentsMargins(12, 12, 12, 10)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(6)
        title = QLabel("Playlist")
        title.setObjectName("panel_title")
        self.count_label = QLabel("0 videos")
        self.count_label.setObjectName("count")
        self.load_button = IconButton(None, "Load a saved playlist (.json or .m3u)", size=None, kind="pill", text="Load")
        self.load_button.setFixedHeight(26)
        self.load_button.clicked.connect(self.load_requested)
        self.save_button = IconButton(None, "Save this playlist and the YouTube queue", size=None, kind="pill", text="Save")
        self.save_button.setFixedHeight(26)
        self.save_button.clicked.connect(self.save_requested)
        self.shuffle_button = IconButton("shuffle", "Shuffle (S)", size=(30, 30), icon_px=18, idle="muted")
        self.shuffle_button.setCheckable(True)
        self.shuffle_button.toggled.connect(self.shuffle_toggled)
        top.addWidget(title)
        top.addSpacing(4)
        top.addWidget(self.count_label)
        top.addStretch()
        top.addWidget(self.load_button)
        top.addWidget(self.save_button)
        top.addWidget(self.shuffle_button)
        layout.addLayout(top)

        # live search: hides the rows that do not match, the queue order never changes
        self.search = QLineEdit()
        self.search.setObjectName("playlist_search")
        self.search.setPlaceholderText("Search the playlist")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedHeight(30)
        self.search.textChanged.connect(self.apply_filter)
        layout.addWidget(self.search)
        self._filter = ""
        self._style_key = None

        self.list = ReorderList()
        self.list.setFocusPolicy(Qt.NoFocus)
        self.list.setMouseTracking(True)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setDragDropMode(QAbstractItemView.InternalMove)
        self.list.setDefaultDropAction(Qt.MoveAction)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setStyleSheet("QListWidget { background: transparent; border: none; outline: none; }")
        self.list.viewport().setAutoFillBackground(False)
        self.delegate = PlaylistDelegate(self.list)
        self.list.setItemDelegate(self.delegate)
        self.list.itemClicked.connect(lambda item: self.play_requested.emit(self.list.row(item)))
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._context)
        self.list.reordered.connect(self.reordered)
        layout.addWidget(self.list, 1)

        self.empty = QLabel("Videos you open appear here.\nDrop files or a folder anywhere on the player.")
        self.empty.setObjectName("empty")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty, 1)

        footer = QHBoxLayout()
        self.hint = QLabel("Drag to reorder  ·  right-click for more")
        self.hint.setObjectName("hint")
        self.clear_button = IconButton(None, "Remove every video from the playlist", size=None, kind="pill", text="Clear all")
        self.clear_button.clicked.connect(self.clear_requested)
        footer.addWidget(self.hint)
        footer.addStretch()
        footer.addWidget(self.clear_button)
        layout.addLayout(footer)

        # the equaliser bars: only their own little rectangle is repainted, and only while a video plays
        self._beat = Ticker(self._beat_frame, fps=30)
        self.delegate.paused.changed.connect(self._repaint_current)

    # -- API
    def set_count(self, n):
        self.count_label.setText("%d video%s" % (n, "" if n == 1 else "s"))
        self.clear_button.setEnabled(n > 0)
        self.save_button.setEnabled(True)
        self.apply_filter(self.search.text())   # new or removed rows must follow the search too

    def apply_filter(self, text=None):
        """Show only the rows whose title (or file name) contains every word typed."""
        text = self.search.text() if text is None else text
        words = [w for w in str(text or "").casefold().split() if w]
        self._filter = " ".join(words)
        hidden = set()
        if words:
            for row in range(self.list.count()):
                item = self.list.item(row)
                haystack = ("%s %s" % (item.text(), item.data(ROLE_PATH) or "")).casefold()
                if not all(w in haystack for w in words):
                    hidden.add(row)
        self.list.set_hidden_rows(hidden)
        n = self.list.count()
        shown = n - len(hidden)
        # dragging a filtered list would move rows past ones you cannot see: only unfiltered
        self.list.setDragDropMode(QAbstractItemView.NoDragDrop if words else QAbstractItemView.InternalMove)
        self.list.setVisible(shown > 0)
        self.empty.setVisible(shown == 0)
        if n == 0:
            self.empty.setText("Videos you open appear here.\nDrop files or a folder anywhere on the player.")
        elif shown == 0:
            self.empty.setText("Nothing in the playlist matches “%s”" % str(text).strip())
        if words:
            self.hint.setText("%d of %d shown" % (shown, n))
        else:
            self.hint.setText("Drag to reorder  ·  right-click for more")

    def filter_text(self):
        return self._filter

    def _style_search(self):
        """The search field follows the theme (built when the popup opens, not every frame)."""
        light = _light_theme()
        key = (C["text"], C["muted"], C["accent"], C["line"], light)
        if key == self._style_key:
            return
        self._style_key = key
        base = "rgba(0, 0, 0, 0.06)" if light else "rgba(255, 255, 255, 0.07)"
        radius = int(round(min(rpx("rbtn"), 15)))
        self.search.setStyleSheet(
            "QLineEdit#playlist_search { background: %s; color: %s; border: 1px solid %s;"
            " border-radius: %dpx; padding: 0 10px; font-size: 13px;"
            " selection-background-color: %s; }"
            "QLineEdit#playlist_search:focus { border: 1px solid %s; }"
            % (base, C["text"], C["line"], radius, C["accent"], C["accent"])
        )

    def set_state(self, current_row, playing):
        delegate = self.delegate
        moved = current_row != delegate.current_row
        delegate.current_row = current_row
        delegate.playing = playing
        shown = self.isVisible()
        if moved:
            self.list.mark(current_row, animate=shown and Motion.enabled)
        if shown and Motion.enabled:
            delegate.paused.to(0.0 if playing else 1.0, 320)
        else:
            delegate.paused.set(0.0 if playing else 1.0)
        if playing and shown and Motion.enabled:
            self._beat.start()
        self.list.viewport().update()

    def set_shuffle(self, on):
        self.shuffle_button.set_checked_silently(on)

    def _context(self, pos):
        item = self.list.itemAt(pos)
        if item is not None:
            self.context_requested.emit(self.list.row(item), self.list.viewport().mapToGlobal(pos))

    def keyPressEvent(self, event):
        # Ctrl+F jumps to the search field (single letters stay the player's shortcuts until
        # the field has the focus; then they are typed)
        if event.key() == Qt.Key_F and event.modifiers() & Qt.ControlModifier:
            self.search.setFocus(Qt.ShortcutFocusReason)
            self.search.selectAll()
            return
        super().keyPressEvent(event)

    # -- the equaliser
    def _repaint_current(self, *_):
        row = self.delegate.current_row
        if 0 <= row < self.list.count() and self.isVisible():
            rect = self.list.visualItemRect(self.list.item(row))
            self.list.viewport().update(QRect(rect.left(), rect.top(), 50, rect.height()))

    def _beat_frame(self, _now, _dt):
        if not self.isVisible() or not self.delegate.playing or not Motion.enabled:
            return False
        self._repaint_current()
        return True

    def open_at(self, pos, size):
        self.list.start_reveal()
        super().open_at(pos, size)

    def showEvent(self, event):
        self._style_search()
        row = self.delegate.current_row
        self.list.mark(row, animate=False)
        self.delegate.paused.set(0.0 if self.delegate.playing else 1.0)
        if self.delegate.playing and Motion.enabled:
            self._beat.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._beat.stop()
        # no remembered focus: next time the popup opens, single keys are shortcuts again
        # until the search field is clicked (the typed search itself stays)
        self.search.clearFocus()
        super().hideEvent(event)


# ---------------------------------------------------------------- speed chooser (Liquid Glass)
class SpeedPopup(AnimatedPopup):
    chosen = pyqtSignal(float)

    def __init__(self, parent, speeds):
        super().__init__(parent)
        self.drift = 14  # opens above its button, so it rises into place
        layout = QVBoxLayout(self.frame)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        head = QHBoxLayout()
        title = QLabel("Playback speed")
        title.setObjectName("panel_title")
        self.value_label = QLabel("1×")
        self.value_label.setObjectName("count")
        head.addWidget(title)
        head.addStretch()
        head.addWidget(self.value_label)
        layout.addLayout(head)

        grid = QGridLayout()
        grid.setSpacing(6)
        self.speeds = list(speeds)
        self.chips = []
        per_row = 5
        for i, rate in enumerate(self.speeds):
            chip = Chip("%g×" % rate)
            chip.clicked.connect(lambda _=False, r=rate: self._pick(r))
            grid.addWidget(chip, i // per_row, i % per_row)
            self.chips.append(chip)
        layout.addLayout(grid)
        hint = QLabel("< and > step through speeds  ·  Backspace resets")
        hint.setObjectName("hint")
        layout.addWidget(hint)

    def set_current(self, rate):
        self.value_label.setText("%g×" % rate)
        for chip, value in zip(self.chips, self.speeds):
            was = chip.isChecked()
            chip.blockSignals(True)
            chip.setChecked(abs(value - rate) < 1e-6)
            chip.blockSignals(False)
            if chip.isChecked():
                chip.on.spring(1.0, *Spring.POP) if self.isVisible() else chip.on.set(1.0)
            elif was or chip.on.value > 0.0:
                chip.on.spring(0.0, *Spring.SOFT) if self.isVisible() else chip.on.set(0.0)

    def open_at(self, pos, size):
        super().open_at(pos, size)
        for i, chip in enumerate(self.chips):   # the chips pop in one after another
            chip.pop_in(40 + 24 * i)

    def _pick(self, rate):
        self.chosen.emit(rate)
        self.close_animated()


# ---------------------------------------------------------------- keyboard shortcut sheet (Liquid Glass)
class ShortcutsSheet(AnimatedPopup):
    """A card listing every shortcut. `columns` is a list of columns, each a list of
    (section title, [(keys, description), ...]); `keys` is a space separated list of key caps."""

    COL_W, GAP, PAD_X = 380, 40, 36   # COL_W is only the minimum: columns grow to fit their text
    HEAD_H, ROW_H, SEC_H, FOOT_H = 84, 27, 38, 60
    KEY_W = 168

    def __init__(self, parent, columns, tip=""):
        super().__init__(parent, card=False)
        self.drift = -18
        self.columns = columns
        self.tip = tip
        self.col_w, self.key_w = self.COL_W, self.KEY_W
        self.card_size = QSize()        # the card at full size (what it is laid out in)
        self._scale = 1.0               # < 1 when the window is too small for the full card
        self._measure()

    def _measure(self):
        """Fit the columns to the real text, so no label is cut off whatever font the system picks."""
        entries = [entry for column in self.columns for _, section in column for entry in section]
        text_font = QFontMetrics(ui_font(13, QFont.Normal))
        keys_w = max(self._keys_width(keys) for keys, _ in entries)
        text_w = max(text_font.horizontalAdvance(text) for _, text in entries)
        self.key_w = max(self.KEY_W, int(keys_w) + 34)
        self.col_w = max(self.COL_W, self.key_w + text_w + 14)
        count = len(self.columns)
        body = max(sum(self.SEC_H + self.ROW_H * len(rows) for _, rows in column) for column in self.columns)
        self.card_size = QSize(self.PAD_X * 2 + self.col_w * count + self.GAP * (count - 1),
                               self.HEAD_H + body + self.FOOT_H)

    MIN_SCALE = 0.62     # never smaller than this: still readable on a small laptop screen

    def open_centered(self, area):
        """Open centred on the global rectangle `area`, scaled down evenly if the card would not
        fit inside it (a small window or a 1366 x 768 screen): nothing is cut off or wrapped."""
        self._measure()  # the theme (and so the font) may have changed since the last time
        room_w, room_h = max(1, area.width() - 32), max(1, area.height() - 32)
        self._scale = max(self.MIN_SCALE, min(1.0, room_w / float(self.card_size.width()),
                                              room_h / float(self.card_size.height())))
        size = QSize(int(round(self.card_size.width() * self._scale)), int(round(self.card_size.height() * self._scale)))
        top_left = QPoint(area.center().x() - size.width() // 2, area.center().y() - size.height() // 2)
        self.open_at(top_left, size)

    def mousePressEvent(self, event):
        self.close_animated()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Escape, Qt.Key_F1, Qt.Key_Question, Qt.Key_Space, Qt.Key_Return):
            self.close_animated()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        # laid out at full size; scaled as a whole when the card had to shrink to fit the window
        p.translate(self.PAD, self.PAD)
        p.scale(self._scale, self._scale)
        card = QRectF(0, 0, self.card_size.width(), self.card_size.height())
        radius = rpx("rpanel") + 6
        glass_shadow(p, card, radius, 1.7)
        glass_pix = self._glass_layer(card.width(), card.height(), radius)
        p.drawPixmap(card.topLeft(), glass_pix)

        left = card.left() + self.PAD_X
        p.setPen(col("text"))
        p.setFont(ui_font(21, QFont.Bold, brand=True))
        p.drawText(QRectF(left, card.top() + 22, 420, 36), Qt.AlignVCenter | Qt.AlignLeft, "Keyboard shortcuts")
        p.setPen(Qt.NoPen)
        p.setBrush(col("accent"))
        p.drawRoundedRect(QRectF(left, card.top() + 62, 30, 3), 1.5, 1.5)
        self._keys(p, card.right() - self.PAD_X, card.top() + 24, "Esc", align_right=True)

        for index, column in enumerate(self.columns):
            x = left + index * (self.col_w + self.GAP)
            y = card.top() + self.HEAD_H
            for title, rows in column:
                p.setPen(col("accent"))
                p.setFont(ui_font(11, QFont.Bold))
                p.drawText(QRectF(x, y, self.col_w, self.SEC_H), Qt.AlignVCenter | Qt.AlignLeft, title.upper())
                y += self.SEC_H
                for keys, text in rows:
                    self._keys(p, x, y + (self.ROW_H - 22) / 2.0, keys)
                    p.setPen(col("text"))
                    p.setFont(ui_font(13, QFont.Normal))
                    p.drawText(QRectF(x + self.key_w, y, self.col_w - self.key_w, self.ROW_H), Qt.AlignVCenter | Qt.AlignLeft, text)
                    y += self.ROW_H

        p.setPen(col("muted"))
        p.setFont(ui_font(12, QFont.Normal))
        p.drawText(
            QRectF(left, card.bottom() - self.FOOT_H, card.width() - 2 * self.PAD_X, self.FOOT_H),
            Qt.AlignVCenter | Qt.AlignLeft, self.tip,
        )

    RANGE = "–"     # "0 – 9": the dash is drawn as plain text between two key caps, not as a key

    @classmethod
    def _key_widths(cls, keys):
        fm = QFontMetrics(ui_font(11, QFont.Bold))
        tokens = keys.split()
        return tokens, [fm.horizontalAdvance(t) + 2 if t == cls.RANGE else max(24, fm.horizontalAdvance(t) + 16)
                        for t in tokens]

    @classmethod
    def _keys_width(cls, keys):
        tokens, widths = cls._key_widths(keys)
        return sum(widths) + 6 * (len(tokens) - 1)

    def _keys(self, p, x, y, keys, align_right=False):
        tokens, widths = self._key_widths(keys)
        if align_right:
            x -= self._keys_width(keys)
        p.setFont(ui_font(11, QFont.Bold))
        for token, width in zip(tokens, widths):
            cap = QRectF(x, y, width, 22)
            if token == self.RANGE:
                p.setPen(col("muted"))
                p.drawText(cap, Qt.AlignCenter, token)
                x += width + 6
                continue
            p.setPen(QPen(col("border2"), 1))
            p.setBrush(col("raised"))
            p.drawRoundedRect(cap, min(6.0, rpx("rbtn")), min(6.0, rpx("rbtn")))
            p.setPen(QPen(col("line"), 2))  # a darker lip along the bottom gives it a keycap feel
            p.drawLine(int(cap.left() + 5), int(cap.bottom() - 0.5), int(cap.right() - 5), int(cap.bottom() - 0.5))
            p.setPen(col("text"))
            p.drawText(cap, Qt.AlignCenter, token)
            x += width + 6