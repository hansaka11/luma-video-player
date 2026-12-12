"""Windows that float above the video.

A native video surface always paints over ordinary child widgets, so anything that
has to sit on top of the picture is its own see-through top-level window:

  FloatingBar  - the control bar in full screen (springs in and fades out)
  FxOverlay    - on-screen feedback: play/pause pulse, seek ripples, volume and toast
                 pills, the fade-in from black, the full screen title
  FadeWindow   - a picture that never changes (the dim behind a sheet, the old theme during a
                 cross-fade) and fades by window opacity, so the desktop compositor does the work
  TimeBubble   - the time that glides along with the mouse over the seek bar
  MiniProgress - a hairline progress strip along the bottom edge in full screen

These are translucent windows, so every repaint costs a full-size blend on the desktop
compositor. FxOverlay therefore repaints only the small rectangle an effect actually
occupies (plus where it was a frame ago), not the whole screen-sized window, and anything that
covers the whole window fades through a FadeWindow instead of being repainted every frame.
"""

import math

from PyQt5.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt5.QtWidgets import QApplication, QVBoxLayout, QWidget

from .icons import paint_icon
from .motion import Ease, Glide, Motion, Spring, Ticker, clamp, damp, ease_in, ease_out, lerp, spring_response
from .theme import col, rpx, ui_font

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
    """A soft drop shadow under a rounded rect, no graphics effects needed.

    The shadow is made of a few layered rounded rects; they are painted once per size and the
    picture is reused (sizes round up to a multiple of 8 px, so a pill that grows does not
    make a new picture for every pixel it grows)."""
    dpr = p.device().devicePixelRatioF()
    w = max(8, int(math.ceil(rect.width() / 8.0)) * 8)
    h = max(8, int(math.ceil(rect.height() / 8.0)) * 8)
    pad = spread + abs(drop)
    key = (w, h, int(round(radius)), strength, spread, drop, dpr)
    picture = _SHADOWS.get(key)
    if picture is None:
        if len(_SHADOWS) > 40:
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


def _now():
    return Motion.clock().time()


# ---------------------------------------------------------------- full screen control bar
class FloatingBar(QWidget):
    """Frameless window that holds the control bar above the video in full screen."""

    PAD = 18  # transparent margin so the drop shadow has room
    RISE = 18  # pixels it travels while appearing

    def __init__(self, parent):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        box = QVBoxLayout(self)
        box.setContentsMargins(self.PAD, self.PAD, self.PAD, self.PAD)
        box.setSpacing(0)
        self._t = Glide(0.0, self)
        self._t.changed.connect(self._apply)
        self._base = QPoint()
        self._shown = False
        self._alpha = -1
        self._at = QPoint(-99999, -99999)

    def place(self, pos):
        self._base = QPoint(pos)
        self._apply(self._t.value)

    def reveal(self):
        self._shown = True
        if not self.isVisible():
            self._t.set(0.0)
            self._apply(0.0)
            self.show()
        self._t.spring(1.0, 0.36, 0.84)   # rises into place with the faintest settle

    def conceal(self, instant=False):
        self._shown = False
        if instant or not self.isVisible():
            self._t.set(0.0)
            self.hide()
            return
        self._t.to(0.0, Motion.BASE, Ease.ACCELERATE)

    def is_revealed(self):
        return self._shown

    def paintEvent(self, _):
        # the bar itself is an ordinary child widget; only its soft shadow is painted here
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(self.rect()).adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)
        soft_shadow(p, card, rpx("rbottom"), 2.0, 12, 6)

    def _apply(self, t):
        # native calls only when the value actually changed on screen (8-bit opacity, whole pixels)
        alpha = int(round(clamp(t) * 255))
        if alpha != self._alpha:
            self._alpha = alpha
            self.setWindowOpacity(alpha / 255.0)
        at = QPoint(self._base.x(), self._base.y() + int(round((1.0 - t) * self.RISE)))
        if at != self._at:
            self._at = at
            self.move(at)
        if t <= 0.001 and not self._shown and self.isVisible():
            self.hide()
            self._alpha = -1


# ---------------------------------------------------------------- time bubble over the seek bar
class TimeBubble(QWidget):
    """The time under the mouse. The pill trails the pointer on a spring while a small caret
    stays pinned to the exact spot, so it feels attached but never jittery."""

    PAD = 10
    HEIGHT = 26
    CARET = 5

    def __init__(self):
        super().__init__(None, TIP_FLAGS)
        _ghost(self)
        self._text = ""
        self._want = False
        self._anchor = QPoint()
        self._area = QRect()
        self._alpha = Glide(0.0, self)
        self._alpha.changed.connect(self._fade)
        self._cx = Glide(0.0, self)      # where the pill is centred (screen x)
        self._rise = Glide(0.0, self)    # 0..1, slides up a few pixels as it appears
        self._cx.changed.connect(self._place)
        self._rise.changed.connect(self._place)

    def present(self, text, anchor):
        """Show `text` centred above the global point `anchor`."""
        self._text = text
        font = ui_font(12, QFont.Bold)
        # sized for the digits of this format, so the pill does not breathe as the numbers change
        width = QFontMetrics(font).horizontalAdvance("0" * len(text)) + 24
        size = QSize(int(width + 2 * self.PAD), self.HEIGHT + self.CARET + 2 * self.PAD)
        if self.size() != size:
            self.setFixedSize(size)
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        self._area = screen.geometry()
        self._anchor = QPoint(anchor)
        half = self.width() / 2.0
        lo = self._area.left() - self.PAD + 4 + half
        hi = self._area.right() + self.PAD - 4 - half
        target = max(lo, min(float(anchor.x()), hi))
        self._want = True
        if not self.isVisible():
            self._cx.set(target)
            self._rise.set(0.0)
            self._alpha.set(0.0)
            self.setWindowOpacity(0.0)
            self._place()
            self.show()
            self._rise.spring(1.0, 0.26, 0.78)
        else:
            self._cx.spring(target, *Spring.FOLLOW)
        self._alpha.to(1.0, Motion.FAST)
        self.update()

    def dismiss(self):
        self._want = False
        if self.isVisible():
            self._alpha.to(0.0, Motion.FAST)

    def _place(self, *_):
        x = int(round(self._cx.value - self.width() / 2.0))
        y = self._anchor.y() - self.height() + 2 + int(round((1.0 - clamp(self._rise.value, 0.0, 1.2)) * 7))
        if self.x() != x or self.y() != y:
            self.move(x, y)
        self.update()

    def _fade(self, value):
        self.setWindowOpacity(clamp(value))
        if value <= 0.001 and not self._want and self.isVisible():
            self.hide()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        rect = QRectF(self.PAD, self.PAD, self.width() - 2 * self.PAD, self.HEIGHT)
        radius = min(self.HEIGHT / 2.0, rpx("rbtn") + 2)
        soft_shadow(p, rect, radius, 1.0, 5, 3)
        # the caret stays under the real pointer, wherever the pill has drifted to
        reach = radius + 4
        cx = clamp(self._anchor.x() - self.x(), rect.left() + reach, rect.right() - reach)
        caret = QPainterPath()
        caret.moveTo(cx - 5.0, rect.bottom() - 0.5)
        caret.lineTo(cx, rect.bottom() + self.CARET)
        caret.lineTo(cx + 5.0, rect.bottom() - 0.5)
        caret.closeSubpath()
        body = QPainterPath()
        body.addRoundedRect(rect, radius, radius)
        body = body.united(caret)
        p.setPen(QPen(col("border2"), 1))
        p.setBrush(col("panel", 0.97))
        p.drawPath(body)
        p.setPen(Qt.NoPen)   # hide the seam where the caret meets the pill
        p.setBrush(col("panel", 0.97))
        p.drawRect(QRectF(cx - 4.2, rect.bottom() - 1.5, 8.4, 2.4))
        p.setPen(col("text"))
        p.setFont(ui_font(12, QFont.Bold))
        p.drawText(rect, Qt.AlignCenter, self._text)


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
        self._pulse = self._hud = None
        self._ripples.clear()
        self._ticker.stop()
        self._dirty = QRect()
        self._snap_level.set(0.0)
        self.scrim.set(0.0)
        self.hide()

    # ------------------------------------------------------------ clock
    def _idle(self):
        return (
            not self._pulse and not self._ripples and not self._hud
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
        """The pill's rectangle right now (sliding in from above with a touch of overshoot)."""
        hud = self._hud
        age = now - hud["t0"]
        slide = spring_response(age, 0.30, 0.72)
        left = hud["life"] - age
        leave = ease_in(1.0 - clamp(left / FADE_OUT))
        width = hud["w"]
        x = video.center().x() - width / 2.0
        y = video.top() + 18 - (1.0 - slide) * 14 - leave * 6
        return QRectF(x, y, width, HUD_HEIGHT), slide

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
        if self.cover.value > 0.001:
            box = box.united(video)
        if self.chrome.value > 0.001 and self.title:
            box = box.united(QRect(0, 0, self.width(), 130))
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

    def _paint_title(self, p):
        k = clamp(self.chrome.value)
        height = 120
        grad = QLinearGradient(0, 0, 0, height)
        grad.setColorAt(0.0, QColor(0, 0, 0, int(165 * k)))
        grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(0, 0, self.width(), height, grad)
        font = ui_font(17, QFont.DemiBold)
        p.setFont(font)
        p.setPen(QColor(255, 255, 255, int(235 * k)))
        text = QFontMetrics(font).elidedText(self.title, Qt.ElideMiddle, self.width() - 80)
        p.drawText(QPointF(32, 40 - (1.0 - k) * 8), text)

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
        radius = min(HUD_HEIGHT / 2.0, rpx("rpanel") * 1.7)
        bump = 1.0 + 0.035 * (1.0 - spring_response(now - hud.get("bump", -9.0), 0.28, 0.55))
        scale = (0.94 + 0.06 * min(slide, 1.15)) * bump
        p.save()
        p.setOpacity(alpha)
        c = rect.center()
        p.translate(c)
        p.scale(scale, scale)
        p.translate(-c)
        soft_shadow(p, rect, radius, 1.4, 6, 4)
        p.setPen(QPen(col("border2"), 1))
        p.setBrush(col("panel", 0.96))
        p.drawRoundedRect(rect, radius, radius)
        p.setFont(font)
        if hud["kind"] == "volume":
            muted = bool(hud["muted"])
            level = clamp(hud.get("shown", 0.0 if muted else hud["value"]))
            icon = QRectF(rect.left() + 16, rect.top() + 10, 22, 22)
            paint_icon(p, "volume", icon, col("text"), level=hud["value"], muted=1.0 if muted else 0.0)
            track = QRectF(icon.right() + 12, rect.center().y() - 2, 120, 4)
            p.setPen(Qt.NoPen)
            p.setBrush(col("line"))
            p.drawRoundedRect(track, 2, 2)
            if level > 0:
                p.setBrush(col("accent"))
                p.drawRoundedRect(QRectF(track.left(), track.top(), track.width() * level, 4), 2, 2)
            p.setPen(col("muted") if muted else col("text"))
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
            p.setPen(col("text"))
            p.drawText(QRectF(left, rect.top(), rect.right() - left - 20, HUD_HEIGHT), Qt.AlignVCenter | Qt.AlignLeft, hud["text"])
        p.restore()
