"""Two small layout helpers: a wrapper that folds a widget away smoothly, and the subtitle strip."""

from PyQt5.QtCore import QEvent, QRectF, Qt
from PyQt5.QtGui import QAbstractTextDocumentLayout, QColor, QFont, QPainter, QPalette, QTextDocument, QTextOption
from PyQt5.QtWidgets import QSizePolicy, QWidget

from .motion import Ease, Glide, Motion, clamp
from .theme import SUBTITLE_FONT, col


class Veil(QWidget):
    """A cover in the window's own colour that fades away at start-up, so the window eases in.

    It is an ordinary child widget (not a separate window), so it is in place from the very
    first frame. It only ever covers the interface, never the video, which is not yet visible.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.alpha = Glide(1.0, self)
        self.alpha.changed.connect(self._changed)
        parent.installEventFilter(self)
        self.setGeometry(parent.rect())
        self.raise_()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Resize:
            self.setGeometry(self.parentWidget().rect())
        return False

    def clear(self):
        self.alpha.to(0.0, 620, Ease.DECELERATE)

    def _changed(self, value):
        if value <= 0.001:
            self.hide()
        else:
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), col("bg", self.alpha.value))


class Collapsible(QWidget):
    """Holds one widget and can fold it away. The child keeps its natural height and slides
    while this wrapper's own height animates, so nothing inside ever gets squashed.

    top / bottom are the gaps kept around the child (they fold away with it).

    Every height change is a layout pass for the whole window, so a step that would land on the
    same whole pixel as the last one does nothing at all.
    """

    def __init__(self, child, top=0, bottom=0, parent=None):
        super().__init__(parent)
        self.child = None
        self.top, self.bottom = top, bottom
        self._height = 1
        self._shown_h = -1
        self._placed = None
        self.open = Glide(1.0, self)
        self.open.changed.connect(self._apply)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.adopt(child)

    # -- the child
    def adopt(self, child):
        """Take (back) a widget as the child."""
        self.child = child
        self._placed = None
        child.setParent(self)
        child.show()
        self.refit()

    def release(self):
        """Give the child up (it is about to live somewhere else). The wrapper keeps its last height."""
        child, self.child = self.child, None
        return child

    def _natural(self):
        child = self.child
        if child is None:
            return self._height
        if child.minimumHeight() == child.maximumHeight() and child.minimumHeight() > 0:
            return child.minimumHeight()
        return max(1, child.sizeHint().height())

    def refit(self):
        """Re-measure the child (call after fonts or content change)."""
        self._height = self._natural()
        self._apply(self.open.value)

    # -- folding
    def set_open(self, on, animate=True):
        target = 1.0 if on else 0.0
        if animate:
            # folding away starts gently and ends fast; unfolding starts fast and settles softly
            self.open.to(target, Motion.SLOW, Ease.EMPHASIZED if on else Ease.IN_OUT)
        else:
            self.open.set(target)

    def is_open(self):
        return self.open.target > 0.5

    def _apply(self, k):
        k = clamp(k)
        height = int(round((self.top + self._height + self.bottom) * k))
        if height != self._shown_h:
            self._shown_h = height
            self.setFixedHeight(height)
        self._place()
        self._sync_visible()

    def _sync_visible(self):
        # A wrapper that has not been put into a layout yet has no parent, which makes it a
        # top-level window: calling setVisible(True) then maps a real, bordered native window
        # (titled with the application name) for a split second at start-up. Only a wrapper that
        # already lives inside the window may change its own visibility; until then it simply
        # shows up together with its parent.
        if self.isWindow():
            return
        visible = clamp(self.open.value) > 0.001
        if self.isHidden() == visible:
            self.setVisible(visible)

    def event(self, event):
        if event.type() == QEvent.ParentChange:
            self._sync_visible()
        return super().event(event)

    def _place(self):
        if self.child is None:
            return
        k = clamp(self.open.value)
        y = int(round(self.top - (1.0 - k) * self._height * 0.35))
        rect = (0, y, self.width(), self._height)
        if rect != self._placed:
            self._placed = rect
            self.child.setGeometry(*rect)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place()


class SubtitleStrip(QWidget):
    """The strip under the picture that carries the subtitle text.

    Its height is fixed for two lines (so the picture never jumps between cues); a longer cue
    shrinks to fit instead. The strip grows open when subtitles are on and each cue fades in.
    The laid-out text is kept between paints, so the fade costs one draw per frame, not a new
    document each time.
    """

    LINES = 2
    PAD = 12
    TEXT = QColor("#f4f1ea")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.open = Glide(0.0, self)
        self.fade = Glide(0.0, self)
        self._html = ""
        self._px = 24
        self._wanted = False
        self._shown_h = -1
        self._fit = None             # (key, document, height) of the cue as last laid out
        self._fonts = {}
        self.open.changed.connect(self._grow)
        self.fade.changed.connect(lambda _: self.update())
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFixedHeight(0)
        self.hide()

    # -- API
    def full_height(self):
        return int(self._px * 1.4 * self.LINES + 2 * self.PAD)

    def set_size(self, px):
        self._px = px
        self._grow(self.open.value)
        self.update()

    def show_strip(self, on, animate=True):
        self._wanted = on
        if animate:
            self.open.to(1.0 if on else 0.0, Motion.SLOW, Ease.EMPHASIZED if on else Ease.IN_OUT)
        else:
            self.open.set(1.0 if on else 0.0)

    def is_shown(self):
        return self._wanted

    def set_html(self, html):
        if html == self._html:
            return
        self._html = html
        self._fit = None
        if html:
            self.fade.set(0.0)
            self.fade.to(1.0, 190)
        else:
            self.fade.to(0.0, 120)
        self.update()

    # -- internals
    def _grow(self, k):
        k = clamp(k)
        height = int(round(self.full_height() * k))
        if height != self._shown_h:
            self._shown_h = height
            self.setFixedHeight(height)
        visible = k > 0.001
        if self.isHidden() == visible and (not visible or not self.isWindow()):
            self.setVisible(visible)   # never map it as a stray top-level window

    def _font(self, px):
        px = max(8, int(px))
        font = self._fonts.get(px)
        if font is None:
            families = [f.strip().strip('"') for f in SUBTITLE_FONT.split(",")]
            font = QFont()
            font.setFamilies([f for f in families if f and f != "sans-serif"])
            font.setPixelSize(px)
            font.setWeight(QFont.DemiBold)
            self._fonts[px] = font
        return font

    def _document(self, width, px):
        doc = QTextDocument()
        doc.setDefaultFont(self._font(px))
        option = QTextOption(Qt.AlignHCenter)
        option.setWrapMode(QTextOption.WordWrap)
        doc.setDefaultTextOption(option)
        doc.setDocumentMargin(0)
        doc.setTextWidth(width)
        doc.setHtml(self._html)
        return doc

    def _laid_out(self, width, room):
        key = (self._html, int(width), int(room), self._px)
        if self._fit is None or self._fit[0] != key:
            px = self._px
            doc = self._document(width, px)
            while doc.size().height() > room and px > self._px * 0.6:  # a long cue: shrink until it fits
                px -= 1
                doc = self._document(width, px)
            self._fit = (key, doc, doc.size().height())
        return self._fit[1], self._fit[2]

    def paintEvent(self, _):
        if not self._html or self.fade.value <= 0.001:
            return
        width = max(40.0, self.width() - 2 * self.PAD - 16)
        room = max(10.0, self.height() - 2 * self.PAD + 6)
        doc, height = self._laid_out(width, room)
        fade = clamp(self.fade.value)
        p = QPainter(self)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setOpacity(fade)
        p.translate((self.width() - width) / 2.0, (self.height() - height) / 2.0 + (1.0 - fade) * 5.0)
        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.palette.setColor(QPalette.Text, self.TEXT)
        p.setClipRect(QRectF(0, -6, width, height + 12))
        doc.documentLayout().draw(p, ctx)
