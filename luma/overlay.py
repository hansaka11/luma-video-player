"""Windows that float above the video.

A native video surface always paints over ordinary child widgets, so anything that
has to sit on top of the picture is its own see-through top-level window:

  FloatingBar             - the Liquid Glass control bar in full screen (springs in and fades out)
  FloatingSubtitleOverlay - click-through cinema subtitles that float over the picture without
                            resizing the video and lift smoothly above FloatingBar
  FxOverlay               - on-screen feedback: play/pause pulse, seek ripples, volume and toast
                            pills, the fade-in from black, the full screen title
  FadeWindow              - a picture that never changes (the dim behind a sheet, the old theme during a
                            cross-fade) and fades by window opacity, so the desktop compositor does the work
  TimeBubble              - the time under the mouse over the seek bar; for video the same window
                            becomes the frame preview card (opaque, masked: no MPO bleed-through)
  MiniProgress            - a hairline progress strip along the bottom edge in full screen
"""

import math
import re
from collections import OrderedDict

from PyQt5.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QRegion,
    QTextDocument,
    QTextOption,
)
from PyQt5.QtWidgets import QApplication, QVBoxLayout, QWidget

from .icons import paint_icon
from .motion import Ease, Glide, Motion, Spring, Ticker, clamp, damp, ease_in, ease_out, lerp, spring_response
from .theme import GLASS_ALPHA, GLASS_MILK, GLASS_SMOKE, SUBTITLE_FONT, col, is_light, rpx, ui_font

# a window that never takes focus or clicks
GHOST_FLAGS = (
    Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    | Qt.NoDropShadowWindowHint | Qt.WindowTransparentForInput
)


# the same, as a tooltip-type window (window types must not be OR-ed together: Tool | ToolTip is a splash screen)
TIP_FLAGS = (
    Qt.ToolTip | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    | Qt.NoDropShadowWindowHint | Qt.WindowTransparentForInput
)


def cover_flags():
    """Flags for a see-through window that covers the whole picture.

    On X11 the window manager puts a frame around every window it manages, and that frame does not
    share the window's input transparency: it swallows the clicks and wheel turns meant for the
    picture underneath. A window the manager never sees has no frame."""
    if QGuiApplication.platformName() == "xcb":
        return GHOST_FLAGS | Qt.X11BypassWindowManagerHint
    return GHOST_FLAGS


def _ghost(widget):
    widget.setAttribute(Qt.WA_TranslucentBackground)
    widget.setAttribute(Qt.WA_ShowWithoutActivating)
    widget.setAttribute(Qt.WA_TransparentForMouseEvents)
    widget.setAttribute(Qt.WA_MacAlwaysShowToolWindow)


_SHADOWS = {}


def soft_shadow(p, rect, radius, strength=1.0, spread=5, drop=3):
    """A soft drop shadow under a rounded rect, no graphics effects needed."""
    dpr = p.device().devicePixelRatioF()
    w = max(8, int(math.ceil(rect.width() / 8.0)) * 8)
    h = max(8, int(math.ceil(rect.height() / 8.0)) * 8)
    pad = spread + abs(drop)
    key = (w, h, int(round(radius)), strength, spread, drop, dpr)
    picture = _SHADOWS.get(key)
    if picture is None:
        if len(_SHADOWS) > 48:
            _SHADOWS.clear()
        picture = QPixmap(int((w + 2 * pad) * dpr), int((h + 2 * pad) * dpr))
        picture.setDevicePixelRatio(dpr)
        picture.fill(Qt.transparent)
        q = QPainter(picture)
        q.setRenderHint(QPainter.Antialiasing)
        q.setPen(Qt.NoPen)
        body = QRectF(pad, pad, w, h)
        for i in range(spread, 0, -1):
            q.setBrush(QColor(0, 0, 0, int(15 * strength * (1 - i / (spread + 1.0)) + 2)))
            q.drawRoundedRect(body.adjusted(-i, -i + drop, i, i + drop), radius + i, radius + i)
        q.end()
        _SHADOWS[key] = picture
    p.drawPixmap(QPointF(rect.center().x() - w / 2.0 - pad, rect.center().y() - h / 2.0 - pad), picture)


def glass_shadow(p, rect, radius, strength=1.0):
    """Multi-layered ambient shadow for a glass surface: a wide, faint ambient pool plus a tight
    contact shadow. Both layers are cached pixmaps, so this costs two blits per paint."""
    soft_shadow(p, rect, radius, 0.85 * strength, 16, 9)
    soft_shadow(p, rect, radius, 1.15 * strength, 4, 2)


# ---------------------------------------------------------------- Liquid Glass
class GlassMode:
    """Whether the player is in full screen / cinema mode. Surfaces that exist in both modes
    (HUD pills, the time bubble, popups) switch to their Liquid Glass look while this is on.
    Set by ImmersiveMixin._set_immersive; every glass cache key includes it."""

    immersive = False

    @classmethod
    def set_immersive(cls, on):
        cls.immersive = bool(on)


_GLASS = OrderedDict()
_GLASS_LIMIT = 48


def glass_surface(w, h, radius, dpr=1.0, alpha=None, rim=True, accent=None, light=None):
    """A cached Liquid Glass card of logical size w x h (a QPixmap with devicePixelRatio = dpr).

    Layers, back to front:
      1. translucent smoked obsidian base (frosted milk on light themes, so dark text stays legible)
      2. chromatic refraction: a diagonal gradient tinted with the theme accent
      3. top meniscus: a curved specular highlight over the top ~22 % of the card
      4. bottom caustic: a faint accent bounce light along the lower edge
      5. a dark 1 px outer edge (keeps the card readable over bright scenes)
      6. optional 1 px inner specular rim: white at the top, fading into an accent glow at the bottom

    Everything is painted once per (size, radius, accent, tone, dpr) and reused; nothing here runs
    per frame unless the size itself changes."""
    if accent is None:
        accent = col("accent")
    if light is None:
        light = is_light()
    if alpha is None:
        alpha = GLASS_ALPHA["hud"]
    w = max(4, int(math.ceil(w)))
    h = max(4, int(math.ceil(h)))
    dpr = max(1.0, float(dpr))
    key = (w, h, round(float(radius), 2), accent.rgba(), bool(light), int(alpha), bool(rim), round(dpr, 3))
    pix = _GLASS.get(key)
    if pix is not None:
        _GLASS.move_to_end(key)
        return pix

    pix = QPixmap(int(math.ceil(w * dpr)), int(math.ceil(h * dpr)))
    pix.setDevicePixelRatio(dpr)
    pix.fill(Qt.transparent)
    q = QPainter(pix)
    q.setRenderHint(QPainter.Antialiasing)

    ar, ag, ab = accent.red(), accent.green(), accent.blue()
    rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
    radius = max(1.0, min(float(radius), rect.height() / 2.0, rect.width() / 2.0))
    shape = QPainterPath()
    shape.addRoundedRect(rect, radius, radius)
    q.setClipPath(shape)

    # 1. base
    if light:
        r, g, b = GLASS_MILK
        q.fillRect(rect, QColor(r, g, b, min(238, int(alpha) + 62)))
    else:
        r, g, b = GLASS_SMOKE
        q.fillRect(rect, QColor(r, g, b, int(alpha)))

    # 2. chromatic refraction (diagonal, accent tinted)
    chroma = QLinearGradient(rect.topLeft(), rect.bottomRight())
    if light:
        chroma.setColorAt(0.00, QColor(ar, ag, ab, 20))
        chroma.setColorAt(0.45, QColor(255, 255, 255, 34))
        chroma.setColorAt(1.00, QColor(ar, ag, ab, 14))
    else:
        chroma.setColorAt(0.00, QColor(ar, ag, ab, 34))
        chroma.setColorAt(0.40, QColor(255, 255, 255, 9))
        chroma.setColorAt(0.62, QColor(255, 255, 255, 0))
        chroma.setColorAt(1.00, QColor(ar, ag, ab, 26))
    q.fillRect(rect, chroma)

    # 3. top meniscus: the lower edge of a wide ellipse gives the highlight a soft curved bottom
    mh = max(5.0, min(rect.height() * 0.23, 44.0))
    lens = QRectF(rect.left() - rect.width() * 0.2, rect.top() - mh * 2.0, rect.width() * 1.4, mh * 3.0)
    gloss = QLinearGradient(QPointF(0.0, rect.top()), QPointF(0.0, rect.top() + mh))
    top_a = 165 if light else 74
    gloss.setColorAt(0.00, QColor(255, 255, 255, top_a))
    gloss.setColorAt(0.55, QColor(255, 255, 255, int(top_a * 0.38)))
    gloss.setColorAt(1.00, QColor(255, 255, 255, 0))
    q.setPen(Qt.NoPen)
    q.setBrush(gloss)
    q.drawEllipse(lens)

    # 4. bottom caustic bounce
    floor = QLinearGradient(QPointF(0.0, rect.bottom() - rect.height() * 0.32), QPointF(0.0, rect.bottom()))
    floor.setColorAt(0.0, QColor(ar, ag, ab, 0))
    floor.setColorAt(1.0, QColor(ar, ag, ab, 16 if light else 22))
    q.fillRect(rect, floor)
    q.setClipping(False)

    # 5. outer edge
    q.setBrush(Qt.NoBrush)
    q.setPen(QPen(QColor(0, 0, 0, 44 if light else 72), 1.0))
    q.drawRoundedRect(rect, radius, radius)

    # 6. inner specular rim
    if rim:
        paint_glass_rim(q, rect, radius, accent, 0.0, light)

    q.end()
    _GLASS[key] = pix
    while len(_GLASS) > _GLASS_LIMIT:
        _GLASS.popitem(last=False)
    return pix


def paint_glass_rim(p, rect, radius, accent=None, level=0.0, light=None):
    """The crisp 1 px inner rim: a bright specular line at the top that turns into a theme-tinted
    glow at the bottom. `level` (0..1) brightens it for the beat-reactive FloatingBar."""
    if accent is None:
        accent = col("accent")
    if light is None:
        light = is_light()
    lvl = clamp(level)
    inner = QRectF(rect).adjusted(1.0, 1.0, -1.0, -1.0)
    inner_r = max(1.0, radius - 1.0)
    ar, ag, ab = accent.red(), accent.green(), accent.blue()
    rim = QLinearGradient(QPointF(0.0, inner.top()), QPointF(0.0, inner.bottom()))
    rim.setColorAt(0.00, QColor(255, 255, 255, int(min(255, (215 if light else 140) + 75 * lvl))))
    rim.setColorAt(0.30, QColor(255, 255, 255, int((70 if light else 34) + 40 * lvl)))
    rim.setColorAt(0.70, QColor(ar, ag, ab, int(28 + 95 * lvl)))
    rim.setColorAt(1.00, QColor(ar, ag, ab, int(min(255, (70 if light else 88) + 135 * lvl))))
    p.save()
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(rim, 1.0 + 0.5 * lvl))
    p.drawRoundedRect(inner, inner_r, inner_r)
    p.restore()


def glass_text_colors():
    """(text, muted, track) colours that read well on the glass of the current theme."""
    if is_light():
        return col("text"), col("muted"), QColor(0, 0, 0, 40)
    return QColor(246, 246, 250), QColor(206, 210, 222, 210), QColor(255, 255, 255, 48)


def _now():
    return Motion.clock().time()


# ---------------------------------------------------------------- floating cinema subtitle overlay
def _subtitle_font(px):
    families = [f.strip().strip('"') for f in SUBTITLE_FONT.split(",")]
    font = QFont()
    font.setFamilies([f for f in families if f and f not in ("sans-serif", "serif", "monospace")])
    font.setPixelSize(int(px))
    font.setWeight(QFont.DemiBold)
    font.setStyleStrategy(QFont.PreferAntialias)
    return font


class FloatingSubtitleOverlay(QWidget):
    """Click-through top-level overlay that renders subtitles directly over the video picture.

    It is never part of a layout, so toggling subtitles (C) cannot resize or shift the video:
    the picture keeps its exact aspect ratio in every mode. In full screen / cinema mode it rests
    near the bottom edge and glides up in step with FloatingBar's spring (`progress`) far enough
    to clear both the bar and the TimeBubble that floats above the seek bar.

    The cue is rendered once into a cached QPixmap (dark perimeter outline + soft drop shadow +
    white text), with generous top/bottom padding so Sinhala and other complex-script vowel signs
    above and below the line are never clipped."""

    PAD_X = 18
    PAD_TOP = 12       # minimum; grows with the font size (Sinhala signs that sit above the line)
    PAD_BOTTOM = 16    # minimum; grows with the font size (descenders, stacked vowel signs, shadow)
    REST_IMMERSIVE = 28   # px between the bottom edge and the text when FloatingBar is hidden
    REST_WINDOWED = 14
    BAR_CLEAR = 38        # px kept above FloatingBar's card when it is revealed
    BUBBLE_CLEAR = 10     # px kept above the TimeBubble pill

    def __init__(self, host):
        super().__init__(host, cover_flags())
        _ghost(self)
        self._host = host
        self._html = ""
        self._px = 24
        self._enabled = False
        self._pix = None
        self._pix_key = None
        self._max_w = 240
        self._alpha_val = -1
        self._fade = Glide(0.0, self)
        self._fade.changed.connect(self._on_fade)
        host.installEventFilter(self)

    # ------------------------------------------------------------ host tracking
    def eventFilter(self, obj, event):
        if obj is self._host:
            etype = event.type()
            if etype in (QEvent.Move, QEvent.Resize):
                self.reposition()
            elif etype == QEvent.Show:
                self._sync_visibility()
            elif etype == QEvent.Hide:
                self.hide()
            elif etype == QEvent.WindowStateChange:
                if self._host.isMinimized():
                    self.hide()
                else:
                    self._sync_visibility()
        return super().eventFilter(obj, event)

    def _can_show(self):
        host = self._host
        return host.isVisible() and not host.isMinimized()

    def _sync_visibility(self):
        """After the host comes back (shown, restored), put a cue that is still current back up."""
        if not self._can_show():
            self.hide()
            return
        if self._enabled and self._html:
            self.reposition()
            if not self.isVisible():
                self._fade.set(1.0)
                self._present()
        else:
            self.reposition()

    def keep_on_top(self):
        """Raise above the other overlay windows, unless a popup or a dimmed sheet is open (the
        subtitles must not jump in front of the shortcut sheet or the playlist)."""
        if not self.isVisible():
            return
        if QApplication.activePopupWidget() is not None:
            return
        fx = getattr(self._host, "fx", None)
        scrim = getattr(fx, "scrim", None) if fx is not None else None
        if scrim is not None and scrim.value > 0.01:
            return
        self.raise_()

    # ------------------------------------------------------------ API
    def show_strip(self, on, animate=True):
        self._enabled = bool(on)
        if not self._enabled:
            if animate and Motion.enabled and self.isVisible():
                self._fade.to(0.0, Motion.FAST)   # the last cue fades out from its cached picture
            else:
                self._fade.set(0.0)
                self._alpha_val = -1
                self.hide()
            return

        if not self._html or not self._can_show():
            self._fade.set(1.0)
            self.hide()
            return

        self.reposition()
        if animate and Motion.enabled and not self.isVisible():
            self._fade.set(0.0)
            self._present()
            self._fade.to(1.0, Motion.FAST)
        else:
            self._fade.set(1.0)
            self._present()

    def set_size(self, px):
        px = max(12, int(px))
        if px != self._px:
            self._px = px
            self._pix = None
            self._pix_key = None
            self.reposition()
            self.update()

    def set_html(self, html):
        clean = (html or "").strip()
        if clean:
            clean = clean.replace("\r\n", "\n").replace("\n", "<br>")
        if clean == self._html:
            return
        self._html = clean
        if not self._enabled:
            return   # an ongoing fade-out keeps painting the cached last cue
        if not clean:
            self.hide()   # the gap between two cues
            return
        if not self._can_show():
            return
        self.reposition()
        self._fade.set(1.0)
        self._present()
        self.update()

    # ------------------------------------------------------------ visibility / opacity
    def _present(self):
        """Show without ever touching the native window before it is really needed."""
        if not self._can_show():
            return
        if not self.isVisible():
            self._alpha_val = -1
            self._apply_opacity(self._fade.value, force=True)
            self.show()
        else:
            self._apply_opacity(self._fade.value)
        self.keep_on_top()

    def _apply_opacity(self, value, force=False):
        alpha = int(round(clamp(value) * 255))
        if alpha != self._alpha_val and (force or self.isVisible()):
            self._alpha_val = alpha
            self.setWindowOpacity(alpha / 255.0)

    def _on_fade(self, val):
        v = clamp(val)
        self._apply_opacity(v)
        if v <= 0.001 and not self._enabled and self.isVisible():
            self.hide()
            self._alpha_val = -1

    # ------------------------------------------------------------ geometry
    def _target_area(self):
        host = self._host
        if getattr(host, "_immersive", False):
            return host.overlay_area()
        holder = getattr(host, "holder", None)
        if holder is not None and holder.width() > 0 and holder.height() > 0:
            return QRect(holder.mapToGlobal(QPoint(0, 0)), holder.size())
        return host.overlay_area()

    def _pads(self):
        top = max(self.PAD_TOP, int(round(self._px * 0.45)))
        bottom = max(self.PAD_BOTTOM, int(round(self._px * 0.62)))
        return top, bottom

    def _lifted_text_bottom(self, area):
        """Global y the text box must stay above while FloatingBar is fully revealed."""
        host = self._host
        bar = getattr(host, "float_bar", None)
        floor = area.bottom() + 1
        limits = []
        card_h = 0
        if bar is not None:
            card = bar.resting_card_rect()
            if card.isValid():
                card_h = card.height()
                limits.append(card.top() - self.BAR_CLEAR)
                slider = getattr(host, "position_slider", None)
                if slider is not None and slider.window() is bar:
                    slider_top = bar.resting_origin().y() + slider.mapTo(bar, QPoint(0, 0)).y()
                    limits.append(TimeBubble.pill_top_for(slider_top) - self.BUBBLE_CLEAR)
        if not limits:   # the bar has not been placed yet: estimate from the control bar's size
            bottom = getattr(host, "bottom", None)
            card_h = max(64, bottom.sizeHint().height() if bottom is not None else 64)
            limits.append(floor - 20 - card_h - self.BAR_CLEAR)
        limits.append(floor - (card_h + self.BAR_CLEAR))
        return min(limits)

    def _text_bottom(self, area):
        host = self._host
        floor = area.bottom() + 1
        if not getattr(host, "_immersive", False):
            return floor - self.REST_WINDOWED
        rest = floor - self.REST_IMMERSIVE
        t = clamp(getattr(host, "_sub_lift_t", 0.0))
        if t <= 0.0005:
            return rest
        lifted = min(rest, self._lifted_text_bottom(area))
        return int(round(lerp(rest, lifted, t)))

    def _build_pixmap(self, max_w):
        dpr = max(1.0, self.devicePixelRatioF())
        key = (self._html, self._px, int(max_w), round(dpr, 3))
        if key == self._pix_key and self._pix is not None:
            return self._pix

        font = _subtitle_font(self._px)
        opt = QTextOption()
        opt.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
        opt.setWrapMode(QTextOption.WordWrap)

        doc = QTextDocument()
        doc.setDocumentMargin(0.0)
        doc.setDefaultFont(font)
        doc.setDefaultTextOption(opt)
        doc.setDefaultStyleSheet("body, div, p, span { color: #FFFFFF; }")
        doc.setHtml(f"<div align='center'>{self._html}</div>")
        doc.setTextWidth(float(max_w))
        ideal_w = min(float(max_w), max(40.0, math.ceil(doc.idealWidth()) + 8.0))
        doc.setTextWidth(ideal_w)
        sz = doc.size()

        shadow_html = re.sub(r'color\s*=\s*["\']?[^"\'\s>]+["\']?', "", self._html, flags=re.IGNORECASE)
        sdoc = QTextDocument()
        sdoc.setDocumentMargin(0.0)
        sdoc.setDefaultFont(font)
        sdoc.setDefaultTextOption(opt)
        sdoc.setDefaultStyleSheet("body, div, p, span, font { color: #000000; }")
        sdoc.setHtml(f"<div align='center'>{shadow_html}</div>")
        sdoc.setTextWidth(ideal_w)

        pad_top, pad_bottom = self._pads()
        w = int(math.ceil(ideal_w)) + 2 * self.PAD_X
        h = int(math.ceil(sz.height())) + pad_top + pad_bottom

        mask_img = QImage(int(math.ceil(w * dpr)), int(math.ceil(h * dpr)), QImage.Format_ARGB32_Premultiplied)
        mask_img.setDevicePixelRatio(dpr)
        mask_img.fill(Qt.transparent)
        mp = QPainter(mask_img)
        mp.setRenderHint(QPainter.Antialiasing)
        mp.setRenderHint(QPainter.TextAntialiasing)
        mp.translate(self.PAD_X, pad_top)
        sdoc.drawContents(mp)
        mp.end()

        pix = QPixmap(int(math.ceil(w * dpr)), int(math.ceil(h * dpr)))
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.transparent)

        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)

        # soft drop shadow
        p.setOpacity(0.55)
        for dy in (2.0, 3.2):
            p.drawImage(QPointF(0.0, dy), mask_img)

        # crisp dark perimeter outline (scales a little with the text)
        o = max(1.4, min(2.4, self._px / 16.0))
        d = o * 0.75
        p.setOpacity(0.92)
        for dx, dy in ((-o, 0.0), (o, 0.0), (0.0, -o), (0.0, o), (-d, -d), (d, -d), (-d, d), (d, d)):
            p.drawImage(QPointF(dx, dy), mask_img)

        p.setOpacity(1.0)
        p.translate(self.PAD_X, pad_top)
        doc.drawContents(p)
        p.end()

        self._pix = pix
        self._pix_key = key
        return pix

    def reposition(self):
        if not self._can_show():
            if self.isVisible():
                self.hide()
            return
        if not self._enabled or not self._html:
            return

        area = self._target_area()
        if area.width() <= 40 or area.height() <= 40:
            return

        self._max_w = max(240, int(area.width() * 0.84))
        pix = self._build_pixmap(self._max_w)
        pw = int(round(pix.width() / pix.devicePixelRatioF()))
        ph = int(round(pix.height() / pix.devicePixelRatioF()))
        _pad_top, pad_bottom = self._pads()

        x = area.left() + (area.width() - pw) // 2
        y = self._text_bottom(area) + pad_bottom - ph
        y = max(area.top() + 8, y)

        if self.width() != pw or self.height() != ph:
            self.setGeometry(x, y, pw, ph)
            self.update()
        elif self.x() != x or self.y() != y:
            self.move(x, y)

    def paintEvent(self, _):
        pix = self._pix
        if self._enabled and self._html:
            pix = self._build_pixmap(self._max_w)
        if pix is None:
            return
        p = QPainter(self)
        p.drawPixmap(0, 0, pix)


# ---------------------------------------------------------------- full screen control bar (Liquid Glass)
class FloatingBar(QWidget):
    """Frameless Liquid Glass window that holds the control bar above the video in full screen."""

    progress = pyqtSignal(float)  # 0.0 (hidden) .. 1.0 (revealed), used to lift subtitles in sync
    PAD = 18  # transparent margin so the drop shadow has room
    RISE = 18  # pixels it travels while appearing

    def __init__(self, parent):
        super().__init__(
            parent,
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint,
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WA_NoSystemBackground)
        box = QVBoxLayout(self)
        box.setContentsMargins(self.PAD, self.PAD, self.PAD, self.PAD)
        box.setSpacing(0)
        self._t = Glide(0.0, self)
        self._t.changed.connect(self._apply)
        self._base = QPoint()
        self._placed = False
        self._shown = False
        self._alpha = -1
        self._at = QPoint(-99999, -99999)
        self._audio_level = 0.0

    def set_audio_level(self, level):
        lvl = clamp(float(level))
        if abs(lvl - self._audio_level) > 0.015:
            self._audio_level = lvl
            if self.isVisible():
                self.update()

    set_beat = set_audio_level

    def place(self, pos):
        self._base = QPoint(pos)
        self._placed = True
        if self.isVisible():
            self._apply(self._t.value)
        else:
            self._at = QPoint(-99999, -99999)   # moved for real when it is next shown

    def resting_origin(self):
        """Global top-left of the window once fully revealed (no rise offset)."""
        return QPoint(self._base)

    def resting_card_rect(self):
        """Global rectangle of the glass card once fully revealed (invalid until first placed)."""
        if not self._placed or self.height() <= 2 * self.PAD + 4:
            return QRect()
        return QRect(self._base.x() + self.PAD, self._base.y() + self.PAD,
                     self.width() - 2 * self.PAD, self.height() - 2 * self.PAD)

    def reveal(self):
        self._shown = True
        parent = self.parentWidget()
        if parent is not None and (not parent.isVisible() or parent.isMinimized()):
            return
        if not self.isVisible():
            self._t.set(0.0)
            self._alpha = -1
            self._at = QPoint(-99999, -99999)
            self._apply(0.0, force=True)
            self.show()
        self._t.spring(1.0, 0.36, 0.84)

    def conceal(self, instant=False):
        self._shown = False
        if instant or not self.isVisible():
            self._t.set(0.0)
            self.progress.emit(0.0)
            self.hide()
            self._alpha = -1
            return
        self._t.to(0.0, Motion.BASE, Ease.ACCELERATE)

    def is_revealed(self):
        return self._shown

    def _card(self):
        return QRectF(self.rect()).adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)

    def paintEvent(self, _):
        card = self._card()
        if card.width() <= 4.0 or card.height() <= 4.0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        radius = min(card.height() / 2.0, 24.0)
        glass_shadow(p, card, radius, 1.6)
        # cached Liquid Glass body (no rim: the rim below follows the music)
        p.drawPixmap(card.topLeft(), glass_surface(
            card.width(), card.height(), radius, self.devicePixelRatioF(), GLASS_ALPHA["bar"], rim=False))
        # beat-synced specular inner rim, cheap enough to draw every frame
        paint_glass_rim(p, QRectF(card.topLeft(), QSizeF(math.ceil(card.width()), math.ceil(card.height())))
                        .adjusted(0.5, 0.5, -0.5, -0.5), radius, None, self._audio_level)

    def _apply(self, t, force=False):
        clamped = clamp(t)
        visible = self.isVisible()
        alpha = int(round(clamped * 255))
        if alpha != self._alpha and (visible or force):
            self._alpha = alpha
            self.setWindowOpacity(alpha / 255.0)
        at = QPoint(self._base.x(), self._base.y() + int(round((1.0 - t) * self.RISE)))
        if at != self._at and (visible or force):
            self._at = at
            self.move(at)
        self.progress.emit(clamped)
        if t <= 0.001 and not self._shown and visible:
            self.hide()
            self._alpha = -1


# ---------------------------------------------------------------- time bubble over the seek bar
class TimeBubble(QWidget):
    """The time under the mouse over the seek bar and, for video, the frame at that time.

    ONE floating window with two looks, so there is never a second window to stack and never a
    second timestamp:

      pill  the compact time pill. It trails the pointer on a spring while a small caret stays
            pinned to the exact spot. Liquid Glass in full screen / cinema mode, the theme's
            panel otherwise. Audio-only media (and video while no frame can be made) only ever
            gets this look.
      card  set_frame(image): the frame, then the chapter and the time under it, with the same
            caret below. clear_frame() goes back to the pill.

    Windows 11 + libmpv: the video can be on a hardware overlay plane (MPO) that shows through
    every pixel of a translucent floating window whose alpha is below 255 on the live display,
    while screenshots (composed by DWM) look right. So the card has no translucent pixel at
    all: its body is painted 100% opaque (QColor(14, 16, 24, 255)) without antialiasing, its
    rounded shape comes from setMask(), the frame is drawn at full opacity, and it appears
    at window opacity 1.0 instead of fading in. Every new frame repaints at once (update() +
    repaint()) and raises the window."""

    PAD = 10
    HEIGHT = 26
    CARET = 5
    ANCHOR_DY = 3   # SeekBar anchors the bubble this many px below its own top edge
    CAPTION_MAX = 260   # px: a long chapter title is elided

    # the card
    IMG_W, IMG_H = 160, 90      # frames are extracted 160 px wide: drawn 1:1
    INSET = 6                   # picture inset inside the card
    STRIP = 24                  # chapter / time strip under the picture
    CARD_RADIUS = 10
    CARD_BG = QColor(14, 16, 24, 255)
    PIC_BG = QColor(12, 14, 20, 255)
    CARD_TEXT = QColor(242, 244, 250)
    CARD_MUTED = QColor(166, 172, 188)
    SHEEN_S = 1.15              # seconds for the placeholder sheen to cross the frame

    @classmethod
    def pill_bottom_for(cls, anchor_y):
        """Global y of the pill's bottom edge (where its caret starts) for a bubble anchored at
        global y `anchor_y`. The card's body ends at the same line."""
        return anchor_y + 2 - cls.PAD - cls.CARET

    @classmethod
    def pill_top_for(cls, slider_top):
        """Global y of the pill's top edge (shadow included) when shown over a seek bar whose top is
        at global `slider_top`. Lets the subtitles keep clear of it without it being on screen."""
        anchor = slider_top + cls.ANCHOR_DY
        window_top = anchor - (cls.HEIGHT + cls.CARET + 2 * cls.PAD) + 2
        return window_top + cls.PAD - 6

    def __init__(self):
        super().__init__(None, TIP_FLAGS)
        _ghost(self)
        self._text = ""
        self._caption = ""   # the chapter under the pointer (pill: shown before the time)
        self._caption_src = ""
        self._want = False
        self._anchor = QPoint()
        self._area = QRect()
        self._alpha = Glide(0.0, self)
        self._alpha.changed.connect(self._fade)
        self._cx = Glide(0.0, self)      # where the window is centred (screen x)
        self._rise = Glide(0.0, self)    # 0..1, the pill slides up a few pixels as it appears
        self._cx.changed.connect(self._place)
        self._rise.changed.connect(self._place)
        # card state
        self._card = False
        self._image = None               # QPixmap of the frame, or None
        self._loading = False            # card without a frame yet: the placeholder
        self._sheen = 0.0
        self._sheen_ticker = Ticker(self._tick_sheen, fps=30)
        self._mask_key = None

    # ------------------------------------------------------------ public
    def present(self, text, anchor, caption=""):
        """Show `text` (and an optional `caption`: the chapter's title) for the global point
        `anchor`, in the current look (pill, or card after set_frame)."""
        self._text = text
        self._caption_src = str(caption or "")
        self._anchor = QPoint(anchor)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        self._area = screen.geometry()
        self._fit()
        target = self._target_x()
        self._want = True
        if not self.isVisible():
            self._cx.set(target)
            self._rise.set(1.0 if self._card else 0.0)
            if self._card:                  # opaque at once: no translucent frames over the video
                self._alpha.set(1.0)
                self.setWindowOpacity(1.0)
            else:
                self._alpha.set(0.0)
                self.setWindowOpacity(0.0)
            self._place()
            self.show()
            if not self._card:
                self._rise.spring(1.0, 0.26, 0.78)
        else:
            self._cx.spring(target, *Spring.FOLLOW)
        self._alpha.to(1.0, Motion.FAST)
        self.update()

    def set_frame(self, image, loading=False):
        """Card look with `image` (QPixmap or QImage). image None + loading=True: the card with a
        placeholder while the first frame is extracted. image None + loading False: the pill."""
        pixmap = self._as_pixmap(image)
        if pixmap is None and not loading:
            self.clear_frame()
            return
        changed = (not self._card) or pixmap is not self._image or (pixmap is None) != self._loading
        self._card = True
        self._image = pixmap
        self._loading = pixmap is None
        if self._loading:
            self._sheen_ticker.start()
        else:
            self._sheen_ticker.stop()
        if changed and self.isVisible():
            self._fit()
            self._cx.set(self._target_x())
            self._place()
            if self._want:
                self._alpha.set(1.0)
                self.setWindowOpacity(1.0)
            self.raise_()
            self.update()
            self.repaint()                  # on screen now, not at the next mouse move

    def clear_frame(self):
        """Back to the compact pill (audio only, no frame possible)."""
        if not self._card:
            return
        self._card = False
        self._image = None
        self._loading = False
        self._sheen_ticker.stop()
        if self.isVisible():
            self._fit()
            self._cx.set(self._target_x())
            self._place()
            self.update()

    def dismiss(self):
        self._want = False
        if self.isVisible():
            self._alpha.to(0.0, Motion.FAST)

    # state (window logic, tests)
    def card_mode(self):
        return self._card

    def frame(self):
        return self._image

    def loading(self):
        return self._card and self._loading

    def showing(self):
        return self._want and self.isVisible()

    def time_text(self):
        return self._text

    def caption(self):
        return self._caption_src

    # ------------------------------------------------------------ geometry
    @staticmethod
    def _as_pixmap(image):
        if image is None or image.isNull():
            return None
        if isinstance(image, QPixmap):
            return image
        # a QImage (storyboard tile, libmpv grab): premultiplied ARGB, then a pixmap, drawn at 1.0
        return QPixmap.fromImage(image.convertToFormat(QImage.Format_ARGB32_Premultiplied))

    def _card_size(self):
        return QSize(self.IMG_W + 2 * self.INSET, self.INSET + self.IMG_H + self.STRIP + self.CARET)

    def _fit(self):
        """Size for the current look (the pill is sized for this format's digits, so it does not
        breathe as the numbers change); the card's shape mask follows."""
        if self._card:
            size = self._card_size()
            self._caption = self._caption_src
        else:
            font = ui_font(12, QFont.Bold)
            width = QFontMetrics(font).horizontalAdvance("0" * len(self._text)) + 24
            caption = self._caption_src
            if caption:
                fm = QFontMetrics(ui_font(12, QFont.DemiBold))
                caption = fm.elidedText(caption, Qt.ElideRight, self.CAPTION_MAX)
                width += fm.horizontalAdvance(caption) + 14
            self._caption = caption
            size = QSize(int(width + 2 * self.PAD), self.HEIGHT + self.CARET + 2 * self.PAD)
        if self.size() != size:
            self.setFixedSize(size)
        if not self._card and self._mask_key is not None:
            self.clearMask()
            self._mask_key = None

    def _target_x(self):
        half = self.width() / 2.0
        margin = 4 - (0 if self._card else self.PAD)
        lo = self._area.left() + margin + half
        hi = self._area.right() - margin - half
        return max(lo, min(float(self._anchor.x()), hi))

    def _card_caret_x(self, window_x):
        reach = self.CARD_RADIUS + 6
        return clamp(self._anchor.x() - window_x, reach, self.width() - reach)

    def _card_path(self, caret_x):
        """The card's outline: rounded body plus the caret under the exact spot."""
        body = QRectF(0, 0, self.width(), self.height() - self.CARET)
        path = QPainterPath()
        path.addRoundedRect(body, self.CARD_RADIUS, self.CARD_RADIUS)
        caret = QPainterPath()
        caret.moveTo(caret_x - 5.5, body.bottom() - 1.0)
        caret.lineTo(caret_x, body.bottom() + self.CARET)
        caret.lineTo(caret_x + 5.5, body.bottom() - 1.0)
        caret.closeSubpath()
        return path.united(caret)

    def _update_mask(self, caret_x):
        key = (self.width(), self.height(), int(round(caret_x)))
        if key == self._mask_key:
            return
        self._mask_key = key
        polygon = self._card_path(key[2]).toFillPolygon().toPolygon()
        self.setMask(QRegion(polygon, Qt.WindingFill))

    def _place(self, *_):
        x = int(round(self._cx.value - self.width() / 2.0))
        if self._card:
            y = self.pill_bottom_for(self._anchor.y()) - (self.height() - self.CARET)
            self._update_mask(self._card_caret_x(x))
        else:
            y = self._anchor.y() - self.height() + 2 + int(round((1.0 - clamp(self._rise.value, 0.0, 1.2)) * 7))
        if self.x() != x or self.y() != y:
            self.move(x, y)
        if self.isVisible():
            self.update()

    def _fade(self, value):
        if self.isVisible():
            # the card stays fully opaque while it is wanted; only its fade-out is translucent
            self.setWindowOpacity(1.0 if (self._card and self._want) else clamp(value))
        if value <= 0.001 and not self._want and self.isVisible():
            self.hide()
            self._sheen_ticker.stop()

    def _tick_sheen(self, now, _dt):
        if not self.isVisible() or not self.loading():
            return False
        self._sheen = (now / self.SHEEN_S) % 1.0
        self.update()
        return True

    def hideEvent(self, event):
        self._sheen_ticker.stop()
        super().hideEvent(event)

    # ------------------------------------------------------------ painting
    def _caret(self, rect, cx):
        caret = QPainterPath()
        caret.moveTo(cx - 5.0, rect.bottom() - 0.5)
        caret.lineTo(cx, rect.bottom() + self.CARET)
        caret.lineTo(cx + 5.0, rect.bottom() - 0.5)
        caret.closeSubpath()
        return caret

    def paintEvent(self, _):
        p = QPainter(self)
        if self._card:
            self._paint_card(p)
            return
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        rect = QRectF(self.PAD, self.PAD, self.width() - 2 * self.PAD, self.HEIGHT)
        # the caret stays under the real pointer, wherever the pill has drifted to
        if GlassMode.immersive:
            radius = self.HEIGHT / 2.0
            reach = radius + 4
            cx = clamp(self._anchor.x() - self.x(), rect.left() + reach, rect.right() - reach)
            soft_shadow(p, rect, radius, 1.1, 7, 2)   # sized to fit inside PAD (no clipped edges)
            light = is_light()
            base = QColor(*(GLASS_MILK if light else GLASS_SMOKE))
            base.setAlpha(min(238, GLASS_ALPHA["bubble"] + 62) if light else GLASS_ALPHA["bubble"])
            p.setPen(Qt.NoPen)
            p.setBrush(base)
            p.drawPath(self._caret(rect, cx))
            p.drawPixmap(rect.topLeft(), glass_surface(
                rect.width(), rect.height(), radius, self.devicePixelRatioF(), GLASS_ALPHA["bubble"]))
            # hide the rim where the caret meets the pill
            p.setCompositionMode(QPainter.CompositionMode_Source)
            p.fillRect(QRectF(cx - 4.0, rect.bottom() - 1.8, 8.0, 2.6), base)
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
            text_color, _muted, _track = glass_text_colors()
        else:
            radius = min(self.HEIGHT / 2.0, rpx("rbtn") + 2)
            reach = radius + 4
            cx = clamp(self._anchor.x() - self.x(), rect.left() + reach, rect.right() - reach)
            soft_shadow(p, rect, radius, 1.0, 5, 3)
            body = QPainterPath()
            body.addRoundedRect(rect, radius, radius)
            body = body.united(self._caret(rect, cx))
            p.setPen(QPen(col("border2"), 1))
            p.setBrush(col("panel", 0.97))
            p.drawPath(body)
            p.setPen(Qt.NoPen)   # hide the seam where the caret meets the pill
            p.setBrush(col("panel", 0.97))
            p.drawRect(QRectF(cx - 4.2, rect.bottom() - 1.5, 8.4, 2.4))
            text_color = col("text")
        if self._caption:
            time_font = ui_font(12, QFont.Bold)
            time_w = QFontMetrics(time_font).horizontalAdvance("0" * len(self._text))
            inner = rect.adjusted(12, 0, -12, 0)
            muted = QColor(text_color)
            muted.setAlphaF(0.72)
            p.setPen(muted)
            p.setFont(ui_font(12, QFont.DemiBold))
            p.drawText(QRectF(inner.left(), inner.top(), inner.width() - time_w - 14, inner.height()),
                       Qt.AlignVCenter | Qt.AlignLeft, self._caption)
            p.setPen(text_color)
            p.setFont(time_font)
            p.drawText(QRectF(inner.right() - time_w, inner.top(), time_w, inner.height()),
                       Qt.AlignVCenter | Qt.AlignRight, self._text)
            return
        p.setPen(text_color)
        p.setFont(ui_font(12, QFont.Bold))
        p.drawText(rect, Qt.AlignCenter, self._text)

    def _paint_card(self, p):
        """Every visible pixel ends up with alpha 255 (see the class doc)."""
        w, h = self.width(), self.height()
        caret_x = self._card_caret_x(self.x())
        outline = self._card_path(caret_x)
        body = QRectF(0, 0, w, h - self.CARET)
        # 1. the opaque body written straight into the pixels: alpha 255 exactly where the mask
        #    lets the window show, alpha 0 everywhere else (same region, so no stray edge pixel)
        shape = self.mask()
        if shape.isEmpty():
            shape = QRegion(outline.toFillPolygon().toPolygon(), Qt.WindingFill)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.setRenderHint(QPainter.Antialiasing, False)
        p.fillRect(self.rect(), self.CARD_BG)
        p.setClipRegion(QRegion(self.rect()).subtracted(shape))
        p.fillRect(self.rect(), QColor(0, 0, 0, 0))
        p.setClipping(False)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setOpacity(1.0)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        p.save()
        p.setClipPath(outline)
        # Liquid Glass hints, painted over the opaque body (so they stay opaque): a soft top sheen,
        # a faint accent bloom and a thin light rim
        sheen = QLinearGradient(0, 0, 0, body.height() * 0.55)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 20))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(body, sheen)
        bloom = QRadialGradient(QPointF(w * 0.5, body.bottom()), w * 0.75)
        accent = col("accent", 0.10)
        bloom.setColorAt(0.0, accent)
        bloom.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
        p.fillRect(body, bloom)
        p.restore()
        p.setPen(QPen(QColor(255, 255, 255, 34), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(body.adjusted(0.5, 0.5, -0.5, -0.5), self.CARD_RADIUS - 0.5, self.CARD_RADIUS - 0.5)
        p.setPen(Qt.NoPen)              # no rim line across the caret's root
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.fillRect(QRectF(caret_x - 4.5, body.bottom() - 1.6, 9.0, 1.6), self.CARD_BG)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)

        # 2. the picture: opaque backing, then the frame at full opacity (or the placeholder)
        pic = QRectF(self.INSET, self.INSET, self.IMG_W, self.IMG_H)
        pic_path = QPainterPath()
        pic_path.addRoundedRect(pic, self.CARD_RADIUS - 4, self.CARD_RADIUS - 4)
        p.save()
        p.setClipPath(pic_path)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.fillRect(pic, self.PIC_BG)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setOpacity(1.0)
        image = self._image
        if image is not None:
            scaled = QSizeF(image.width(), image.height())
            scaled.scale(pic.size(), Qt.KeepAspectRatio)      # portrait / 4:3 pictures letterbox
            target = QRectF(pic.center().x() - scaled.width() / 2.0, pic.center().y() - scaled.height() / 2.0,
                            scaled.width(), scaled.height())
            p.drawPixmap(target, image, QRectF(image.rect()))
        else:
            self._paint_placeholder(p, pic)
        p.restore()
        p.setPen(QPen(QColor(255, 255, 255, 30), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(pic.adjusted(0.5, 0.5, -0.5, -0.5), self.CARD_RADIUS - 4, self.CARD_RADIUS - 4)

        # 3. the chapter (left) and the time (right): the only timestamp on screen
        strip = QRectF(self.INSET + 4, pic.bottom() + 1, w - 2 * self.INSET - 8, self.STRIP)
        tf = ui_font(12, QFont.Bold)
        tw = QFontMetrics(tf).horizontalAdvance(self._text)
        p.setFont(tf)
        p.setPen(self.CARD_TEXT)
        p.drawText(QRectF(strip.right() - tw, strip.top(), tw + 1, strip.height()), Qt.AlignVCenter | Qt.AlignRight, self._text)
        if self._caption:
            cf = ui_font(12, QFont.DemiBold)
            p.setFont(cf)
            p.setPen(self.CARD_MUTED)
            room = int(strip.width() - tw - 10)
            p.drawText(QRectF(strip.left(), strip.top(), room, strip.height()), Qt.AlignVCenter | Qt.AlignLeft,
                       QFontMetrics(cf).elidedText(self._caption, Qt.ElideRight, room))

    def _paint_placeholder(self, p, pic):
        """Dark smoked glass with a faint accent glow and a soft sheen sweeping across (opaque)."""
        base = QLinearGradient(pic.topLeft(), pic.bottomRight())
        base.setColorAt(0.0, QColor(28, 30, 38))
        base.setColorAt(1.0, QColor(12, 14, 20))
        p.fillRect(pic, base)
        glow = QRadialGradient(pic.center(), pic.width() * 0.55)
        accent = col("accent", 0.16)
        glow.setColorAt(0.0, accent)
        glow.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
        p.fillRect(pic, glow)
        band = pic.width() * 0.45
        x = pic.left() - band + (pic.width() + 2 * band) * ease_out(self._sheen)
        sheen = QLinearGradient(QPointF(x - band / 2.0, pic.top()), QPointF(x + band / 2.0, pic.bottom()))
        sheen.setColorAt(0.0, QColor(255, 255, 255, 0))
        sheen.setColorAt(0.5, QColor(255, 255, 255, 22))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(pic, sheen)
        r = 2.2                          # three quiet dots: "a frame is on its way"
        p.setPen(Qt.NoPen)
        for i in range(3):
            phase = (self._sheen * 3.0 - i * 0.35) % 3.0
            lit = max(0.0, 1.0 - abs(phase - 0.5) * 1.6)
            p.setBrush(QColor(255, 255, 255, int(55 + 120 * lit)))
            p.drawEllipse(QPointF(pic.center().x() + (i - 1) * 9.0, pic.center().y()), r, r)


# ---------------------------------------------------------------- full screen progress hairline
class MiniProgress(QWidget):
    HEIGHT = 3

    def __init__(self, parent):
        super().__init__(parent, GHOST_FLAGS)
        _ghost(self)
        self._fraction = 0.0
        self._shown = False
        self._alpha = Glide(0.0, self)
        self._alpha.changed.connect(self._fade)
        self._last_alpha = -1

    def set_fraction(self, fraction):
        fraction = clamp(fraction)
        if abs(fraction - self._fraction) > 0.0004:
            self._fraction = fraction
            if self.isVisible():
                self.update()

    def place(self, area):
        """Hug the bottom edge of the global rectangle `area`."""
        self.setGeometry(area.left(), area.bottom() - self.HEIGHT + 1, area.width(), self.HEIGHT)

    def reveal(self):
        self._shown = True
        if not self.isVisible():
            self._alpha.set(0.0)
            self.setWindowOpacity(0.0)
            self._last_alpha = 0
            self.show()
        self._alpha.to(1.0, Motion.BASE)

    def conceal(self, instant=False):
        self._shown = False
        if instant:
            self._alpha.set(0.0)
            self.hide()
        elif self.isVisible():
            self._alpha.to(0.0, Motion.BASE)

    def _fade(self, value):
        alpha = int(round(clamp(value) * 255))
        if alpha != self._last_alpha:
            self._last_alpha = alpha
            self.setWindowOpacity(alpha / 255.0)
        if value <= 0.001 and not self._shown and self.isVisible():
            self.hide()

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 120))
        p.fillRect(0, 0, int(self.width() * self._fraction), self.height(), col("accent"))


# ---------------------------------------------------------------- fixed pictures that fade
class FadeWindow(QWidget):
    """A see-through window whose picture is painted once and that fades by window opacity.

    The desktop compositor does the blending, so the application paints nothing while it fades.
    `set_level(0..1)` is driven by whoever owns the animation."""

    def __init__(self, host, area_fn):
        super().__init__(host, cover_flags())
        _ghost(self)
        self._host = host
        self._area_fn = area_fn
        self._fill = None
        self._pixmap = None
        self._hole = QRect()
        self._alpha = -1

    def set_fill(self, color):
        self._fill, self._pixmap = QColor(color), None
        self.update()

    def set_pixmap(self, pixmap, hole):
        """Show `pixmap` over the whole window, except `hole` (where the video plays)."""
        self._pixmap, self._hole, self._fill = pixmap, QRect(hole), None
        self.update()

    def sync(self):
        if self.isVisible():
            self.setGeometry(self._area_fn())

    def set_level(self, level):
        level = clamp(level)
        if level > 0.001:
            if not self.isVisible():
                host = self._host
                if not host.isVisible() or host.isMinimized():
                    return
                self.setGeometry(self._area_fn())
                self._alpha = 0
                self.setWindowOpacity(0.0)
                self.show()
            alpha = int(round(level * 255))
            if alpha != self._alpha:
                self._alpha = alpha
                self.setWindowOpacity(alpha / 255.0)
        elif self.isVisible():
            self.hide()
            self._alpha = -1
            self._pixmap = None

    def paintEvent(self, _):
        p = QPainter(self)
        if self._pixmap is not None:
            p.drawPixmap(self.rect(), self._pixmap)
            if not self._hole.isNull():
                p.setCompositionMode(QPainter.CompositionMode_Clear)
                p.fillRect(self._hole, Qt.transparent)
        elif self._fill is not None:
            p.fillRect(self.rect(), self._fill)


# ---------------------------------------------------------------- the FX layer
PULSE_LIFE = 0.62
RIPPLE_LIFE = 0.78
FADE_IN = 0.14
FADE_OUT = 0.30
VOLUME_LIFE = 1.35
TOAST_LIFE = 1.8
HUD_HEIGHT = 42.0
FLASH_LIFE = 0.42     # s: the screenshot flash
TITLE_LEFT = 24.0     # full screen title capsule
TITLE_TOP = 18.0
TITLE_H = 40.0
TITLE_TEXT_X = 38.0   # text inset (after the accent jewel)


class FxOverlay(QWidget):
    """A see-through, click-through window laid over the whole player.

    Nothing here ever takes input. Callers ask for an effect (`pulse`, `seek`, `volume`,
    `toast`, `crossfade`, or drive `cover` / `scrim` / `chrome`) and the overlay shows
    itself only while something is on screen, then hides again.

    area_fn()  -> global QRect the overlay should cover
    video_fn() -> QRect (in overlay coordinates) of the picture, where effects are centred
    """

    shown = pyqtSignal()  # the overlay just appeared (so owners can lift their popups above it)

    def __init__(self, host, area_fn, video_fn):
        super().__init__(host, cover_flags())
        _ghost(self)
        self._host = host
        self._area_fn = area_fn
        self._video_fn = video_fn
        self._pulse = None        # (start time, icon)
        self._ripples = {}        # side (-1 / +1) -> {"t0": time, "secs": total seconds}
        self._hud = None          # the one pill at the top: a toast or the volume bar
        self._flash = None        # start time of a screenshot camera flash
        self.title = ""
        self.cover = Glide(0.0, self)    # 0..1 black over the picture (fade in from black)
        self.scrim = Glide(0.0, self)    # 0..1 dim over the whole window (behind sheets)
        self.chrome = Glide(0.0, self)   # 0..1 full screen title strip
        self._snap_level = Glide(0.0, self)   # 1..0 the old theme fading away
        for glide in (self.cover, self.chrome):
            glide.changed.connect(self._wake)
        # the two things that cover the whole window fade as windows of their own
        self._dim = FadeWindow(host, area_fn)
        self._dim.set_fill(QColor(0, 0, 0, 165))
        self._old_look = FadeWindow(host, area_fn)
        self.scrim.changed.connect(self._scrim_changed)
        self._snap_level.changed.connect(self._old_look.set_level)
        self._dirty = QRect()            # what the previous frame painted
        self._ticker = Ticker(self._frame)

    # ------------------------------------------------------------ requests
    def sync(self):
        self.setGeometry(self._area_fn())
        self._dim.sync()
        self._old_look.sync()

    def dim(self, target, ms):
        """Fade the dimming layer to `target` (0..1).

        The layer is mapped right away, so whatever opens next (a sheet or a popup) lies above it
        and not below."""
        if target > 0.001 and not self._dim.isVisible():
            self._dim.set_level(0.004)
        self.scrim.to(target, ms)

    def _scrim_changed(self, value):
        self._dim.set_level(value)

    def pulse(self, icon):
        self._pulse = (_now(), icon)
        self._wake()

    def seek(self, direction, seconds):
        """Show a ripple on the left (-1) or right (+1); quick repeats add up (+10 s, +20 s ...)."""
        now = _now()
        signed = direction * abs(seconds)
        self._ripples.pop(-direction, None)
        current = self._ripples.get(direction)
        if current and now - current["t0"] < 0.9:
            current["secs"] += signed
            current["t0"] = now - 0.12  # replay quickly instead of restarting from scratch
        else:
            self._ripples[direction] = {"t0": now, "secs": signed}
        self._wake()

    def volume(self, level, muted):
        """Show (or refresh) the volume pill. level is 0..1."""
        now = _now()
        hud = self._hud
        shown = 0.0 if muted else level
        if hud and hud["kind"] == "volume":
            hud.update(value=level, muted=muted, life=(now - hud["t0"]) + VOLUME_LIFE)
        else:
            self._hud = {"kind": "volume", "t0": now, "life": VOLUME_LIFE, "value": level, "muted": muted,
                         "shown": shown}
            self._size_hud(self._hud, snap=True)
        self._wake()

    def flash(self):
        """A soft white camera flash over the picture (screenshots)."""
        self._flash = _now()
        self._wake()

    def toast(self, text, icon=None):
        now = _now()
        hud = self._hud
        if hud and hud["kind"] == "toast" and now - hud["t0"] < hud["life"] - FADE_OUT:
            hud.update(text=text, icon=icon, life=(now - hud["t0"]) + TOAST_LIFE, bump=now)  # swap text in place
            self._size_hud(hud, snap=False)
        else:
            self._hud = {"kind": "toast", "t0": now, "life": TOAST_LIFE, "text": text, "icon": icon, "bump": -9.0}
            self._size_hud(self._hud, snap=True)
        self._wake()

    def crossfade(self, pixmap, duration=0.42):
        """Lay `pixmap` (the old look) over the window and fade it out."""
        self._old_look.set_pixmap(pixmap, self._video_fn())
        self._snap_level.set(1.0)
        self._snap_level.to(0.0, duration * 1000.0, Ease.STANDARD)

    def clear(self):
        """Drop every effect at once (used when the window is hidden or minimised)."""
        self._pulse = self._hud = self._flash = None
        self._ripples.clear()
        self._ticker.stop()
        self._dirty = QRect()
        self._snap_level.set(0.0)
        self.scrim.set(0.0)
        self.hide()

    # ------------------------------------------------------------ clock
    def _idle(self):
        return (
            not self._pulse and not self._ripples and not self._hud and not self._flash
            and self.cover.value <= 0.001 and self.chrome.value <= 0.001
        )

    def _wake(self, *_):
        host = self._host
        if self._idle() or not host.isVisible() or host.isMinimized():
            return
        if not self.isVisible():
            self.sync()
            self.show()
            self._dirty = QRect()
            self.shown.emit()
        self._ticker.start()
        self._invalidate(_now())

    def _frame(self, now, dt):
        if self._pulse and now - self._pulse[0] > PULSE_LIFE:
            self._pulse = None
        if self._flash is not None and now - self._flash > FLASH_LIFE:
            self._flash = None
        for side in list(self._ripples):
            if now - self._ripples[side]["t0"] > RIPPLE_LIFE:
                del self._ripples[side]
        hud = self._hud
        if hud and now - hud["t0"] > hud["life"]:
            self._hud = hud = None
        if hud:   # the pill's width and the volume bar glide to their new values
            hud["w"] = damp(hud["w"], hud["w_target"], 24.0, dt)
            if "shown" in hud:
                hud["shown"] = damp(hud["shown"], 0.0 if hud["muted"] else hud["value"], 22.0, dt)
        if self._idle():
            self._invalidate(now)
            self._ticker.stop()
            self._dirty = QRect()
            self.hide()
            return False
        self._invalidate(now)
        return True

    def _invalidate(self, now):
        """Repaint what is on screen now plus what was there a frame ago, nothing more."""
        rect = self._bounds(now)
        if not rect.isNull():
            self.update(rect.united(self._dirty) if not self._dirty.isNull() else rect)
        elif not self._dirty.isNull():
            self.update(self._dirty)
        self._dirty = rect

    # ------------------------------------------------------------ geometry (shared by paint and bounds)
    def _size_hud(self, hud, snap):
        font = ui_font(13, QFont.DemiBold)
        fm = QFontMetrics(font)
        if hud["kind"] == "volume":
            width = 16 + 22 + 12 + 120 + 12 + fm.horizontalAdvance("100%") + 4 + 16
        else:
            icon_w = 22 + 10 if hud.get("icon") else 0
            width = 20 + icon_w + fm.horizontalAdvance(hud["text"]) + 20
        hud["w_target"] = float(width)
        if snap or "w" not in hud:
            hud["w"] = float(width)

    def _hud_rect(self, video, now):
        """The pill's rectangle right now (sliding in from above with a touch of overshoot).

        While the full screen title capsule is on screen the pill settles just below it, so the
        two never overlap however long the title is."""
        hud = self._hud
        age = now - hud["t0"]
        slide = spring_response(age, 0.30, 0.72)
        left = hud["life"] - age
        leave = ease_in(1.0 - clamp(left / FADE_OUT))
        width = hud["w"]
        x = video.center().x() - width / 2.0
        top = float(video.top() + 18)
        k = clamp(self.chrome.value) if self.title else 0.0
        if k > 0.0:
            top = max(top, k * (TITLE_TOP + TITLE_H + 12))
        y = top - (1.0 - slide) * 14 - leave * 6
        return QRectF(x, y, width, HUD_HEIGHT), slide

    def _title_rect(self):
        """Geometry of the full screen title capsule (resting position) and its elided text."""
        font = ui_font(15, QFont.DemiBold)
        fm = QFontMetrics(font)
        max_w = max(220, int(self.width() * 0.62))
        text = fm.elidedText(self.title, Qt.ElideMiddle, int(max_w - TITLE_TEXT_X - 22))
        width = min(max_w, TITLE_TEXT_X + fm.horizontalAdvance(text) + 22)
        return QRectF(TITLE_LEFT, TITLE_TOP, width, TITLE_H), text, font

    def _pulse_geom(self, video, now):
        t0, icon = self._pulse
        age = now - t0
        k = clamp(age / PULSE_LIFE)
        scale = 0.72 + 0.62 * spring_response(age, 0.34, 0.6)
        return QPointF(video.center()), 38.0 * scale, scale, 1.0 - ease_in(k), icon

    def _ripple_geom(self, video, side, ripple, now):
        k = clamp((now - ripple["t0"]) / RIPPLE_LIFE)
        base = min(video.width() * 0.2, video.height() * 0.36)
        cx = video.center().x() + side * video.width() * 0.27
        cy = video.center().y()
        radius = base * lerp(0.55, 1.35, ease_out(min(1.0, k * 1.7)))
        return k, cx, cy, radius

    def _bounds(self, now):
        """A rectangle that covers everything painted at time `now` (an empty one if nothing)."""
        full = self.rect()
        video = self._video_fn()
        box = QRect()
        if self.cover.value > 0.001 or self._flash is not None:
            box = box.united(video)
        if self.chrome.value > 0.001 and self.title:
            box = box.united(QRect(0, 0, self.width(), 130))   # scrim + capsule + its shadow
        if self._pulse:
            center, radius, _scale, _alpha, _icon = self._pulse_geom(video, now)
            r = int(radius) + 4
            box = box.united(QRect(int(center.x()) - r, int(center.y()) - r, 2 * r, 2 * r))
        for side, ripple in self._ripples.items():
            _k, cx, cy, radius = self._ripple_geom(video, side, ripple, now)
            r = int(radius) + 6
            blob = QRect(int(cx) - r, int(cy) - r, 2 * r, 2 * r).united(QRect(int(cx) - 74, int(cy), 148, 38))
            box = box.united(blob.intersected(video))
        if self._hud:
            rect, _slide = self._hud_rect(video, now)
            box = box.united(rect.adjusted(-26, -26, 26, 30).toAlignedRect())
        return box.intersected(full) if not box.isNull() else box

    # ------------------------------------------------------------ painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        now = _now()
        video = self._video_fn()

        if self.cover.value > 0.001:
            p.fillRect(video, col("stage", clamp(self.cover.value)))
        if self.chrome.value > 0.001 and self.title:
            self._paint_title(p)
        if self._pulse:
            self._paint_pulse(p, video, now)
        for side, ripple in self._ripples.items():
            self._paint_ripple(p, video, now, side, ripple)
        if self._hud:
            self._paint_hud(p, video, now)
        if self._flash is not None:
            # a fast rise, then a gentle fall, like a real flash
            t = clamp((now - self._flash) / FLASH_LIFE)
            k = (t / 0.12) if t < 0.12 else (1.0 - ease_out((t - 0.12) / 0.88))
            if k > 0.0:
                p.fillRect(video, QColor(255, 255, 255, int(150 * clamp(k))))

    def _paint_title(self, p):
        """The full screen title: a soft cinematic scrim plus a Liquid Glass capsule that slides
        down into place. The capsule surface is a cached pixmap; only opacity and offset change."""
        k = clamp(self.chrome.value)
        scrim = QLinearGradient(0, 0, 0, 110)
        scrim.setColorAt(0.0, QColor(0, 0, 0, int(95 * k)))
        scrim.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(0, 0, self.width(), 110, scrim)

        rect, text, font = self._title_rect()
        rect.translate(0.0, -(1.0 - ease_out(k)) * 10.0)
        radius = TITLE_H / 2.0
        p.save()
        p.setOpacity(k)
        glass_shadow(p, rect, radius, 1.1)
        p.drawPixmap(rect.topLeft(), glass_surface(
            rect.width(), rect.height(), radius, self.devicePixelRatioF(), GLASS_ALPHA["title"]))
        # a small accent "now playing" jewel
        accent = col("accent")
        dot = QPointF(rect.left() + 20.0, rect.center().y())
        halo = QRadialGradient(dot, 9.0)
        halo.setColorAt(0.0, QColor(accent.red(), accent.green(), accent.blue(), 150))
        halo.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
        p.setPen(Qt.NoPen)
        p.setBrush(halo)
        p.drawEllipse(dot, 9.0, 9.0)
        p.setBrush(accent)
        p.drawEllipse(dot, 3.6, 3.6)
        text_color, _muted, _track = glass_text_colors()
        p.setFont(font)
        p.setPen(text_color)
        p.drawText(QRectF(rect.left() + TITLE_TEXT_X, rect.top(), rect.width() - TITLE_TEXT_X - 16, rect.height()),
                   Qt.AlignVCenter | Qt.AlignLeft, text)
        p.restore()

    def _paint_pulse(self, p, video, now):
        center, radius, scale, alpha, icon = self._pulse_geom(video, now)
        p.save()
        p.setOpacity(clamp(alpha))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 150))
        p.drawEllipse(center, radius, radius)
        size = 34.0 * scale
        paint_icon(p, icon, QRectF(center.x() - size / 2, center.y() - size / 2, size, size), QColor(255, 255, 255))
        p.restore()

    def _paint_ripple(self, p, video, now, side, ripple):
        k, cx, cy, radius = self._ripple_geom(video, side, ripple, now)
        if k >= 1.0:
            return
        alpha = 1.0 if k < 0.55 else 1.0 - (k - 0.55) / 0.45
        p.save()
        p.setClipRect(video)  # the glow must never spill onto the black bars around the picture
        p.setOpacity(alpha)
        glow = QRadialGradient(QPointF(cx, cy), radius)
        glow.setColorAt(0.0, QColor(255, 255, 255, 72))
        glow.setColorAt(0.72, QColor(255, 255, 255, 40))
        glow.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(cx, cy), radius, radius)
        # three chevrons lighting up one after another in the direction of travel
        for i in range(3):
            phase = k * 2.3 - i * 0.3
            strength = max(0.3, clamp(1.0 - abs(phase - 0.5) * 2.4))
            x = cx + side * (i - 1) * 15
            y = cy - 16
            pen = QPen(QColor(255, 255, 255, int(255 * strength)), 3.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPolyline(
                QPointF(x - side * 3.5, y - 8), QPointF(x + side * 3.5, y), QPointF(x - side * 3.5, y + 8)
            )
        secs = ripple["secs"]
        label = "%s%d s" % ("+" if secs > 0 else "−", abs(int(secs)))
        p.setFont(ui_font(18, QFont.Bold))
        p.setPen(QColor(255, 255, 255))
        p.drawText(QRectF(cx - 70, cy + 4, 140, 30), Qt.AlignCenter, label)
        p.restore()

    def _paint_hud(self, p, video, now):
        hud = self._hud
        age = now - hud["t0"]
        fade_in = clamp(age / FADE_IN)
        alpha = min(ease_out(fade_in), clamp((hud["life"] - age) / FADE_OUT))
        if alpha <= 0.0:
            return
        rect, slide = self._hud_rect(video, now)
        font = ui_font(13, QFont.DemiBold)
        glass = GlassMode.immersive
        radius = HUD_HEIGHT / 2.0 if glass else min(HUD_HEIGHT / 2.0, rpx("rpanel") * 1.7)
        bump = 1.0 + 0.035 * (1.0 - spring_response(now - hud.get("bump", -9.0), 0.28, 0.55))
        scale = (0.94 + 0.06 * min(slide, 1.15)) * bump
        p.save()
        p.setOpacity(alpha)
        if abs(scale - 1.0) > 0.002:
            p.setRenderHint(QPainter.SmoothPixmapTransform)
        c = rect.center()
        p.translate(c)
        p.scale(scale, scale)
        p.translate(-c)
        if glass:
            # the width glides; snapping the cached surface to 4 px keeps the cache small
            gw = max(HUD_HEIGHT, math.ceil(rect.width() / 4.0) * 4.0)
            body = QRectF(c.x() - gw / 2.0, rect.top(), gw, HUD_HEIGHT)
            glass_shadow(p, body, radius, 1.2)
            p.drawPixmap(QPointF(round(body.left()), round(body.top())), glass_surface(
                gw, HUD_HEIGHT, radius, self.devicePixelRatioF(), GLASS_ALPHA["hud"]))
            text_color, muted_color, track_color = glass_text_colors()
        else:
            soft_shadow(p, rect, radius, 1.4, 6, 4)
            p.setPen(QPen(col("border2"), 1))
            p.setBrush(col("panel", 0.96))
            p.drawRoundedRect(rect, radius, radius)
            text_color, muted_color, track_color = col("text"), col("muted"), col("line")
        p.setFont(font)
        if hud["kind"] == "volume":
            muted = bool(hud["muted"])
            level = clamp(hud.get("shown", 0.0 if muted else hud["value"]))
            icon = QRectF(rect.left() + 16, rect.top() + 10, 22, 22)
            paint_icon(p, "volume", icon, text_color, level=hud["value"], muted=1.0 if muted else 0.0)
            track = QRectF(icon.right() + 12, rect.center().y() - 2, 120, 4)
            p.setPen(Qt.NoPen)
            p.setBrush(track_color)
            p.drawRoundedRect(track, 2, 2)
            if level > 0:
                p.setBrush(col("accent"))
                p.drawRoundedRect(QRectF(track.left(), track.top(), track.width() * level, 4), 2, 2)
            p.setPen(muted_color if muted else text_color)
            label = "Muted" if muted else "%d%%" % round(hud["value"] * 100)
            p.drawText(
                QRectF(track.right() + 10, rect.top(), rect.right() - track.right() - 14, HUD_HEIGHT),
                Qt.AlignVCenter | Qt.AlignRight, label,
            )
        else:
            left = rect.left() + 20
            if hud.get("icon"):
                paint_icon(p, hud["icon"], QRectF(left, rect.top() + 10, 22, 22), col("accent"))
                left += 32
            p.setPen(text_color)
            p.drawText(QRectF(left, rect.top(), rect.right() - left - 20, HUD_HEIGHT), Qt.AlignVCenter | Qt.AlignLeft, hud["text"])
        p.restore()
