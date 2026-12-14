"""The custom-painted, animated controls.

None of these use QSS: they paint themselves from the active palette so hover, press,
checked and value changes can spring and ease smoothly instead of snapping.
"""

import time

from PyQt5.QtCore import QEasingCurve, QPoint, QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QRadialGradient,
)
from PyQt5.QtWidgets import QAbstractButton, QLabel, QPushButton, QSizePolicy, QWidget

from .icons import paint_icon
from .motion import Ease, Glide, Motion, Spring, Ticker, clamp, lerp
from .overlay import TimeBubble
from .theme import C, col, mix, rpx, ui_font, with_alpha


def _light_theme():
    """True on the paper-white themes, where 'raised' means a shade underneath, not a shine on top."""
    return QColor(C["panel"]).lightnessF() > 0.55


# ---------------------------------------------------------------- small labels
class ClickLabel(QLabel):
    clicked = pyqtSignal()

    def __init__(self, *args):
        super().__init__(*args)
        self.setCursor(Qt.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class ElideLabel(QLabel):
    """A label that trims long text with an ellipsis instead of forcing the window wider."""

    def paintEvent(self, _):
        p = QPainter(self)
        p.setPen(self.palette().color(QPalette.WindowText))
        p.setFont(self.font())
        rect = self.contentsRect()
        p.drawText(rect, int(self.alignment()), self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width()))


# ---------------------------------------------------------------- buttons
class IconButton(QAbstractButton):
    """Icon and/or text button with spring hover, press and checked states and a tap ripple.

    kind: "ghost"   transparent, lights up on hover        (toolbar icons)
          "pill"    bordered, checked turns the border accent (dropdown buttons)
          "primary" solid accent                             (the main call to action)

    Hovering raises the button: it grows a touch, picks up a soft sheen and a glow in the
    theme's accent; pressing sinks it and it springs back with a small bounce.
    """

    def __init__(self, icon=None, tip="", size=(40, 40), kind="ghost", text="", trailing=None,
                 icon_px=22, idle="text", parent=None):
        super().__init__(parent)
        self.icon_name = icon
        self.icon_args = {}
        self.trailing = trailing
        self.kind = kind
        self.icon_px = icon_px
        self.idle_key = idle
        self._fixed = size
        super().setText(text)
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        if size:
            self.setFixedSize(*size)
        else:
            self.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Fixed)
        self.hover = Glide(0.0, self)
        self.press = Glide(0.0, self)
        self.on = Glide(0.0, self)
        self.ripple = Glide(1.0, self)
        for glide in (self.hover, self.press, self.on, self.ripple):
            glide.changed.connect(self.update)
        self._ripple_at = QPointF()
        self._ripple_from_center = False
        self.toggled.connect(lambda checked: self.on.spring(1.0 if checked else 0.0, *Spring.SOFT))

    # -- API
    def setText(self, text):
        if text == self.text():
            return
        super().setText(text)
        self.updateGeometry()
        self.update()

    def set_icon(self, name, **kwargs):
        self.icon_name = name
        self.icon_args = kwargs
        self.update()

    def set_active(self, active):
        """Light the button up (accent colour and tint) without making it a toggle."""
        active = bool(active)
        if active and self.on.target < 0.5 and self.isVisible() and Motion.enabled:
            self._ripple_from_center = True   # a soft pulse from the middle when it switches on
            self.ripple.set(0.0)
            self.ripple.to(1.0, 560)
        self.on.spring(1.0 if active else 0.0, *Spring.SOFT)

    def set_checked_silently(self, checked):
        self.blockSignals(True)
        self.setChecked(checked)
        self.blockSignals(False)
        self.on.set(1.0 if checked else 0.0)

    def sizeHint(self):
        if self._fixed:
            return QSize(*self._fixed)
        fm = QFontMetrics(ui_font(13))
        width = 28
        if self.icon_name:
            width += self.icon_px + (8 if self.text() else 0)
        width += fm.horizontalAdvance(self.text())
        if self.trailing:
            width += 6 + 14
        return QSize(width, 30)

    # -- events
    def enterEvent(self, event):
        self.hover.spring(1.0, *Spring.SNAP)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hover.spring(0.0, 0.24, 0.96)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.press.spring(1.0, 0.085, 0.95)
            self._ripple_at = QPointF(event.pos())
            self._ripple_from_center = False
            self.ripple.set(0.0)
            self.ripple.to(1.0, 520)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self.press.spring(0.0, *Spring.POP)
        super().mouseReleaseEvent(event)

    # -- painting
    def _colors(self):
        h, on = self.hover.value, self.on.value
        if self.kind == "primary":
            return mix(col("accent"), col("acchov"), h), None, col("ink")
        if self.kind == "pill":
            bg = mix(col("raised"), col("hover"), h)
            border = mix(mix(col("line"), col("border2"), h), col("accent"), on)
            fg = mix(mix(col(self.idle_key), col("text"), h), col("accent"), on)
            return bg, border, fg
        bg = with_alpha(col("raised"), h * 0.95)
        fg = mix(mix(col(self.idle_key), col("text"), h), col("accent"), on)
        return bg, None, fg

    def _sheen(self, p, rect, radius, hover, press):
        """The 'raised' look: a shine on the top edge on dark themes, a shade underneath on light ones."""
        grad = QLinearGradient(0.0, rect.top(), 0.0, rect.bottom())
        if _light_theme():
            grad.setColorAt(0.0, QColor(255, 255, 255, int(70 * hover)))
            grad.setColorAt(0.5, QColor(255, 255, 255, 0))
            grad.setColorAt(1.0, QColor(0, 0, 0, int(22 * hover)))
        else:
            grad.setColorAt(0.0, QColor(255, 255, 255, int(30 * hover)))
            grad.setColorAt(0.55, QColor(255, 255, 255, 0))
            grad.setColorAt(1.0, QColor(0, 0, 0, int(26 * clamp(press))))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawRoundedRect(rect, radius, radius)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        w, h = self.width(), self.height()
        hover, press, on = self.hover.value, self.press.value, self.on.value
        if not self.isEnabled():
            p.setOpacity(0.4)
        bg, border, fg = self._colors()
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        radius = min(rpx("rbtn"), h / 2.0)

        scale = 1.0 + 0.035 * hover - 0.07 * press
        p.translate(w / 2.0, h / 2.0)
        p.scale(scale, scale)
        p.translate(-w / 2.0, -h / 2.0)

        p.setPen(Qt.NoPen)
        if hover > 0.01:  # a soft glow in the accent colour behind the button
            glow = QRadialGradient(QPointF(w / 2.0, h / 2.0), max(w, h) * 0.62)
            strength = 0.35 if self.kind == "primary" else 0.12
            glow.setColorAt(0.0, col("accent", strength * hover))
            glow.setColorAt(1.0, col("accent", 0.0))
            p.setBrush(glow)
            p.drawRoundedRect(rect.adjusted(-6, -3, 6, 3), radius + 4, radius + 4)
        p.setBrush(bg)
        if border is not None:
            p.setPen(QPen(border, 1))
        p.drawRoundedRect(rect, radius, radius)
        p.setPen(Qt.NoPen)
        if self.kind == "ghost" and on > 0.01:  # checked: accent tint
            p.setBrush(col("accent", 0.16 * on))
            p.drawRoundedRect(rect, radius, radius)
        if hover > 0.01 or press > 0.01:
            self._sheen(p, rect, radius, clamp(hover), press)

        ripple = self.ripple.value
        if ripple < 1.0:
            clip = QPainterPath()
            clip.addRoundedRect(rect, radius, radius)
            p.save()
            p.setClipPath(clip)
            origin = QPointF(w / 2.0, h / 2.0) if self._ripple_from_center else self._ripple_at
            reach = max(w, h) * 1.15 * ripple
            tone = QColor(col("accent") if self._ripple_from_center else fg)
            tone.setAlphaF(clamp(0.20 * (1.0 - ripple)))
            p.setBrush(tone)
            p.drawEllipse(origin, reach, reach)
            p.restore()

        # content: icon, text, trailing chevron, centred as a group
        font = ui_font(13, QFont.DemiBold)
        text = self.text()
        fm = QFontMetrics(font)
        text_w = fm.horizontalAdvance(text) if text else 0
        icon_w = self.icon_px if self.icon_name else 0
        trail_w = 14 if self.trailing else 0
        gap = 8
        total = icon_w
        if text:
            total += (gap if total else 0) + text_w
        if self.trailing:
            total += (gap - 2 if total else 0) + trail_w
        x = (w - total) / 2.0
        cy = h / 2.0
        if self.icon_name:
            paint_icon(p, self.icon_name, QRectF(x, cy - icon_w / 2.0, icon_w, icon_w), fg, **self.icon_args)
            x += icon_w + gap
        if text:
            p.setFont(font)
            p.setPen(fg)
            p.drawText(QRectF(x, 0, text_w + 4, h), Qt.AlignVCenter | Qt.AlignLeft, text)
            x += text_w + gap - 2
        if self.trailing:
            paint_icon(p, self.trailing, QRectF(x, cy - 7, 14, 14), fg)


class PlayButton(IconButton):
    """The big round play/pause button: the glyph morphs, the ring spins while loading."""

    SPIN_SECONDS = 1.1

    def __init__(self, tip="", parent=None):
        super().__init__(None, tip, size=(56, 56), kind="round", parent=parent)
        self.morph = Glide(0.0, self)   # 0 = play shape, 1 = pause shape
        self.busy = Glide(0.0, self)    # 0..1 loading ring
        self.pop = Glide(0.0, self)     # little bounce when the state flips
        for glide in (self.morph, self.busy, self.pop):
            glide.changed.connect(self.update)
        self._angle = 0.0
        self._wants_busy = False
        self._spinner = Ticker(self._spin_frame)
        self.busy.changed.connect(self._busy_changed)

    def set_playing(self, playing):
        self.morph.to(1.0 if playing else 0.0, 320, Ease.IN_OUT)
        self.pop.set(1.0)
        self.pop.spring(0.0, *Spring.POP)   # swells at once, then settles with a little give

    def set_busy(self, busy):
        self._wants_busy = bool(busy)
        self.busy.to(1.0 if busy else 0.0, 220)
        if busy:
            self._spinner.start()

    def set_diameter(self, d):
        self.setFixedSize(d, d)

    def _busy_changed(self, value):
        if value <= 0.001 and not self._wants_busy:
            self._spinner.stop()

    def _spin_frame(self, now, _dt):
        self._angle = (now / self.SPIN_SECONDS * 360.0) % 360.0
        if self.busy.value > 0.01:
            self.update()
        return True

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        hover, press, busy = self.hover.value, self.press.value, self.busy.value
        center = QPointF(w / 2.0, h / 2.0)
        d = min(w, h)
        outer = d / 2.0 - 1.5
        radius = outer - 4.0 * busy
        radius *= 1.0 + 0.04 * hover - 0.075 * press + 0.06 * self.pop.value
        if not self.isEnabled():
            p.setOpacity(0.45)

        if hover > 0.01:  # halo
            halo = QRadialGradient(center, outer + 10)
            halo.setColorAt(0.65, col("accent", 0.38 * clamp(hover)))
            halo.setColorAt(1.0, col("accent", 0.0))
            p.setPen(Qt.NoPen)
            p.setBrush(halo)
            p.drawEllipse(center, outer + 10, outer + 10)

        p.setPen(Qt.NoPen)
        p.setBrush(mix(col("accent"), col("acchov"), hover))
        p.drawEllipse(center, radius, radius)
        if hover > 0.01:  # sheen on the upper half
            shine = QLinearGradient(0.0, center.y() - radius, 0.0, center.y() + radius)
            shine.setColorAt(0.0, QColor(255, 255, 255, int(46 * clamp(hover))))
            shine.setColorAt(0.55, QColor(255, 255, 255, 0))
            p.setBrush(shine)
            p.drawEllipse(center, radius, radius)

        ripple = self.ripple.value
        if ripple < 1.0:  # the tap ripple, inside the disc
            clip = QPainterPath()
            clip.addEllipse(center, radius, radius)
            p.save()
            p.setClipPath(clip)
            tone = QColor(col("ink"))
            tone.setAlphaF(clamp(0.16 * (1.0 - ripple)))
            p.setBrush(tone)
            reach = d * 0.9 * ripple
            p.drawEllipse(self._ripple_at if not self._ripple_from_center else center, reach, reach)
            p.restore()

        if busy > 0.01:  # loading ring
            ring = QRectF(center.x() - outer, center.y() - outer, 2 * outer, 2 * outer)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(col("accent", 0.25 * busy), 2.2))
            p.drawEllipse(ring)
            p.setPen(QPen(col("acchov", busy), 2.6, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(ring, int(-self._angle * 16), 96 * 16)

        icon = d * 0.46
        paint_icon(
            p, "playpause", QRectF(center.x() - icon / 2.0, center.y() - icon / 2.0, icon, icon),
            col("ink"), morph=clamp(self.morph.value),
        )


class PillButton(QPushButton):
    """A flat rounded push button for the dialogs and banners that keep their own dark look.

    Its colours glide on hover, it dips a little under the finger and it draws a focus ring for the
    keyboard. `kind` is "accent" (filled with the accent colour), "ghost" (outlined), "glass"
    (translucent white, for tinted surfaces) or "quiet" (no fill until it is pointed at)."""

    def __init__(self, text="", kind="ghost", accent="#FFB300", radius=6.0, pad=14, parent=None):
        super().__init__(text, parent)
        self.kind = kind
        self._accent = QColor(accent)
        self._radius = float(radius)
        self._pad = int(pad)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)
        self.setAutoDefault(False)
        self._hover = Glide(0.0, self)
        self._press = Glide(0.0, self)
        self._hover.changed.connect(self.update)
        self._press.changed.connect(self.update)

    def set_accent(self, color):
        self._accent = QColor(color)
        self.update()

    def sizeHint(self):
        metrics = QFontMetrics(self.font())
        return QSize(metrics.horizontalAdvance(self.text()) + self._pad * 2, max(24, metrics.height() + 10))

    def enterEvent(self, event):
        self._hover.spring(1.0, *Spring.SNAP)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover.spring(0.0, *Spring.SNAP)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press.to(1.0, Motion.FAST)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self._press.spring(0.0, *Spring.POP)
        super().mouseReleaseEvent(event)

    def changeEvent(self, event):
        if event.type() == event.EnabledChange:
            self.update()
        super().changeEvent(event)

    def _look(self, hover, live):
        """(fill, edge or None, text) for the current hover amount."""
        accent = self._accent
        if self.kind == "accent":
            if not live:
                return QColor("#2A2D38"), None, QColor("#777D8F")
            return mix(accent, accent.lighter(115), hover), None, QColor("#0D0E12")
        if self.kind == "glass":
            return (
                mix(QColor(255, 255, 255, 20), QColor(255, 255, 255, 38), hover),
                mix(QColor(255, 255, 255, 36), QColor(255, 255, 255, 60), hover),
                mix(QColor("#E5E8F0"), QColor("#FFFFFF"), hover),
            )
        if self.kind == "quiet":
            return (
                mix(QColor(255, 255, 255, 0), QColor(255, 255, 255, 26), hover),
                None,
                mix(QColor("#9AA0B2"), QColor("#FFFFFF"), hover),
            )
        return (
            mix(QColor("#20232E"), QColor("#2B2F3E"), hover),
            mix(QColor("#2F3444"), accent, hover * 0.6),
            mix(QColor("#D5D9E6"), QColor("#FFFFFF"), hover),
        )

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        live = self.isEnabled()
        hover = self._hover.value if live else 0.0
        press = self._press.value if live else 0.0
        fill, edge, text = self._look(clamp(hover), live)
        if not live and self.kind != "accent":
            p.setOpacity(0.45)
        centre = rect.center()
        squeeze = 1.0 - 0.045 * clamp(press)
        p.translate(centre)
        p.scale(squeeze, squeeze)
        p.translate(-centre)
        p.setPen(QPen(edge, 1.0) if edge is not None else Qt.NoPen)
        p.setBrush(fill)
        p.drawRoundedRect(rect, self._radius, self._radius)
        if live and self.hasFocus():
            ring = QColor(self._accent)
            ring.setAlpha(150)
            p.setPen(QPen(ring, 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rect.adjusted(-1.0, -1.0, 1.0, 1.0), self._radius + 1.0, self._radius + 1.0)
        p.setPen(text)
        p.setFont(self.font())
        p.drawText(rect, Qt.AlignCenter, self.text())


class Chip(QAbstractButton):
    """A small selectable value (used for the playback speed choices)."""

    def __init__(self, text, size=(60, 36), parent=None):
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self.setFixedSize(*size)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.hover = Glide(0.0, self)
        self.on = Glide(0.0, self)
        self.press = Glide(0.0, self)
        self.appear = Glide(1.0, self)   # 0..1, scales the chip up as its popup opens
        for glide in (self.hover, self.on, self.press, self.appear):
            glide.changed.connect(self.update)
        self.toggled.connect(lambda c: self.on.spring(1.0 if c else 0.0, *Spring.POP if c else Spring.SOFT))

    def pop_in(self, delay_ms=0):
        """Grow in from small after `delay_ms` (a popup staggers its chips); skipped when animations are off."""
        if not Motion.enabled:
            return
        self.appear.set(0.0)
        QTimer.singleShot(int(delay_ms), lambda: self.appear.spring(1.0, 0.36, 0.62))

    def enterEvent(self, event):
        self.hover.spring(1.0, *Spring.SNAP)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hover.spring(0.0, 0.24, 0.96)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        self.press.spring(1.0, 0.085, 0.95)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self.press.spring(0.0, *Spring.POP)
        super().mouseReleaseEvent(event)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        hover, on, press, appear = self.hover.value, self.on.value, self.press.value, self.appear.value
        scale = (1.0 + 0.03 * hover - 0.07 * press) * (0.7 + 0.3 * appear)
        if appear < 1.0:
            p.setOpacity(clamp(appear * 1.6))
        p.translate(w / 2.0, h / 2.0)
        p.scale(scale, scale)
        p.translate(-w / 2.0, -h / 2.0)
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        radius = min(rpx("rbtn"), h / 2.0)
        bg = mix(mix(col("raised"), col("hover"), hover), col("accent"), on)
        border = mix(mix(col("line"), col("border2"), hover), col("accent"), on)
        p.setPen(QPen(border, 1))
        p.setBrush(bg)
        p.drawRoundedRect(rect, radius, radius)
        p.setFont(ui_font(13, QFont.Bold if on > 0.5 else QFont.DemiBold))
        p.setPen(mix(col("text"), col("ink"), on))
        p.drawText(rect, Qt.AlignCenter, self.text())


# ---------------------------------------------------------------- sliders
class ValueSlider(QWidget):
    """A flat slider: the track thickens and a handle springs in on hover; clicks glide the fill;
    grabbing the handle swells it and lights a halo around it."""

    valueChanged = pyqtSignal(int)
    sliderMoved = pyqtSignal(int)      # the user moved it (not code)
    sliderPressed = pyqtSignal()
    sliderReleased = pyqtSignal()
    wheelStep = pyqtSignal(int)        # +1 / -1 per wheel notch

    MARGIN = 9.0
    BASE_THICK, HOT_THICK = 4.0, 7.0
    HANDLE_R = 7.0
    OPAQUE = False       # True: paints its own backdrop (the panel colour), so repaints skip the parents
    COMET_TIP = False    # True: paints a glowing radial comet head at the leading tip of the progress bar

    def __init__(self, parent=None):
        super().__init__(parent)
        if self.OPAQUE:
            self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self._min, self._max, self._value = 0, 100, 0
        self._down = False
        self._hover_x = None
        self._wheel = 0
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(28)
        self.hover = Glide(0.0, self)    # track thickness
        self.handle = Glide(0.0, self)   # handle size
        self.held = Glide(0.0, self)     # 1 while the handle is held
        self.disp = Glide(0.0, self)     # the value actually drawn (eased)
        self.hx = Glide(0.0, self)       # where the pointer is, trailing a little behind it
        for glide in (self.hover, self.handle, self.held, self.disp, self.hx):
            glide.changed.connect(self.update)

    # -- QSlider-like API
    def minimum(self):
        return self._min

    def maximum(self):
        return self._max

    def value(self):
        return self._value

    def isSliderDown(self):
        return self._down

    def set_opaque(self, opaque):
        opaque = bool(opaque)
        if self.OPAQUE == opaque:
            return
        self.OPAQUE = opaque
        self.setAttribute(Qt.WA_OpaquePaintEvent, opaque)
        self.update()

    def setRange(self, lo, hi):
        self._min, self._max = int(lo), max(int(lo), int(hi))
        self._value = int(clamp(self._value, self._min, self._max))
        self.disp.set(self._value)

    def setValue(self, value):
        value = int(clamp(value, self._min, self._max))
        if value == self._value:
            return
        old, self._value = self._value, value
        if not self._down:
            self._glide_display(old, value)   # whatever it moves repaints through `disp.changed`
        self.valueChanged.emit(value)

    def _glide_display(self, old, new):
        self.disp.to(new, Motion.FAST)

    # -- geometry
    def _span(self):
        return float(max(1, self._max - self._min))

    def _x_for(self, value):
        left, right = self.MARGIN, self.width() - self.MARGIN
        return left + (right - left) * (value - self._min) / self._span()

    def _x_to_value(self, x):
        left, right = self.MARGIN, self.width() - self.MARGIN
        fraction = clamp((x - left) / max(1.0, right - left))
        return int(round(self._min + fraction * self._span()))

    # -- mouse
    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton or self._max <= self._min:
            return
        self._down = True
        self.handle.to(1.0, Motion.BASE, QEasingCurve.OutBack, 2.4)
        self.held.spring(1.0, 0.16, 0.7)
        self.sliderPressed.emit()
        self._drag_to(event.x(), glide=True)

    def mouseMoveEvent(self, event):
        if self._hover_x is None:
            self.hx.set(event.x())
        else:
            self.hx.spring(event.x(), *Spring.FOLLOW)
        self._hover_x = event.x()
        if self._down:
            self._drag_to(event.x(), glide=False)
        self._hovered(event)

    def mouseReleaseEvent(self, event):
        if self._down and event.button() == Qt.LeftButton:
            self._down = False
            self.held.spring(0.0, *Spring.POP)
            self.sliderReleased.emit()
            if not self.rect().contains(event.pos()):
                self._left()

    def enterEvent(self, event):
        self.hover.spring(1.0, *Spring.SNAP)
        self.handle.to(1.0, Motion.BASE, QEasingCurve.OutBack, 2.4)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover_x = None
        if not self._down:
            self._left()
        self.update()
        super().leaveEvent(event)

    def wheelEvent(self, event):
        self._wheel += event.angleDelta().y()
        steps = int(self._wheel / 120)
        if steps:
            self._wheel -= steps * 120
            self.wheelStep.emit(steps)
        event.accept()

    def _left(self):
        self.hover.spring(0.0, 0.24, 1.0)
        self.handle.spring(0.0, 0.18, 1.0)
        self._left_hook()

    def _drag_to(self, x, glide):
        value = self._x_to_value(x)
        if glide:
            self.disp.to(value, 200)
        else:
            self.disp.set(value)
        if value != self._value:
            self._value = value
            self.valueChanged.emit(value)
        self.sliderMoved.emit(value)
        self.update()

    # hooks for subclasses
    def _hovered(self, event):
        pass

    def _left_hook(self):
        pass

    def _paint_extras(self, p, thick, cy):
        pass

    # -- painting
    def paintEvent(self, _):
        p = QPainter(self)
        if self.OPAQUE:
            p.fillRect(self.rect(), col("panel"))
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        cy = h / 2.0
        hover = clamp(self.hover.value)
        held = self.held.value
        thick = lerp(self.BASE_THICK, self.HOT_THICK, hover) + 1.0 * clamp(held)
        left, right = self.MARGIN, w - self.MARGIN
        p.setPen(Qt.NoPen)

        track = QRectF(left, cy - thick / 2.0, right - left, thick)
        p.setBrush(col("line"))
        p.drawRoundedRect(track, thick / 2.0, thick / 2.0)

        fill_x = self._x_for(self.disp.value)
        if self._hover_x is not None and hover > 0.01 and self._max > self._min:  # where a click would land
            target = clamp(self.hx.value, left, right)
            if target > fill_x:
                p.setBrush(col("text", 0.16 * hover))
                p.drawRoundedRect(QRectF(fill_x, track.top(), target - fill_x, thick), thick / 2.0, thick / 2.0)

        fill = QRectF(left, track.top(), max(0.0, fill_x - left), thick)
        if fill.width() > 0.5:
            if hover > 0.01:  # glow
                p.setBrush(col("accent", 0.22 * hover + 0.10 * clamp(held)))
                p.drawRoundedRect(fill.adjusted(-1, -3, 1, 3), thick / 2.0 + 2, thick / 2.0 + 2)
            p.setBrush(col("accent"))
            p.drawRoundedRect(fill, thick / 2.0, thick / 2.0)

            if self.COMET_TIP and fill.width() > 1.5:
                tip_pt = QPointF(clamp(fill_x, left, right), cy)
                halo_r = thick * (2.3 + 0.5 * hover)
                halo = QRadialGradient(tip_pt, halo_r)
                halo.setColorAt(0.0, col("accent", 0.55 + 0.25 * hover))
                halo.setColorAt(1.0, col("accent", 0.0))
                p.setBrush(halo)
                p.drawEllipse(tip_pt, halo_r, halo_r)

                core_r = thick * 0.44
                p.setBrush(QColor(255, 255, 255, int(200 + 45 * hover)))
                p.drawEllipse(tip_pt, core_r, core_r)

        self._paint_extras(p, thick, cy)

        radius = self.HANDLE_R * max(0.0, self.handle.value) * (1.0 + 0.22 * held)
        if radius > 0.4:
            center = QPointF(clamp(fill_x, left, right), cy)
            if held > 0.01:  # a halo while it is held
                ring = radius + 5.0 * clamp(held)
                p.setBrush(col("accent", 0.24 * clamp(held)))
                p.drawEllipse(center, ring, ring)
            p.setBrush(QColor(0, 0, 0, 60))
            p.drawEllipse(center + QPointF(0, 1.2), radius + 1.5, radius + 1.5)
            p.setBrush(col("handleb"))
            p.drawEllipse(center, radius, radius)
            inner = max(0.0, radius - 2.0)
            p.setBrush(col("handle"))
            p.drawEllipse(center, inner, inner)


class SeekBar(ValueSlider):
    """The timeline: smooth progress, a time bubble that glides along under the mouse, A-B markers.

    The fill does not hop from one player report to the next. While the video runs it is dead
    reckoned from the player's clock (each report only nudges the estimate), so it moves evenly on
    every frame, and it is repainted only once it has travelled a visible fraction of a pixel:
    a two hour film moves about once every seven seconds, not sixty times a second."""

    hoverAt = pyqtSignal(int, QPoint, str)   # (ms under the mouse, bubble anchor, chapter title)
    hoverLeft = pyqtSignal()

    OPAQUE = True               # it repaints up to 60 times a second: do not drag the parents along
    COMET_TIP = True            # glowing radial comet tip at the leading edge of the timeline
    TICK = 600                  # ms: a report this close to the estimate is ordinary playback
    EXTRAPOLATE_LIMIT = 0.40    # s: never run ahead of the last report for longer than this
    GAIN = 0.2                  # how hard each report pulls the estimate (0 ignores it, 1 trusts it blindly)
    PIXEL_GATE = 0.4            # px: smaller moves are not worth a repaint
    NO_PIXEL = -1e9

    def __init__(self, formatter, parent=None):
        super().__init__(parent)
        self._fmt = formatter
        self._loop = (None, None)
        self._chapters = []          # [(start_ms, end_ms, title), ...]
        self._pins = []              # scene bookmarks: [(ms, label), ...]
        self._hold_until = 0.0
        self.bubble = TimeBubble()
        self.hover_text = ""            # the time under the mouse, as the bubble shows it
        self.sliderReleased.connect(self._released)
        self.sliderPressed.connect(self._hold)
        self._want = False           # the player says it is running
        self._playing = False        # ... and animations are on, so the fill is dead reckoned
        self._rate = 1.0
        self._anchor_v = 0.0         # estimated media position (ms) ...
        self._anchor_t = 0.0         # ... at this clock time (s)
        self._px = self.NO_PIXEL     # where the fill was last drawn
        self._offset = Glide(0.0, self)   # how far the drawn fill lags behind a jump, eased back to 0
        self._follow = Ticker(self._follow_frame)

    def set_loop(self, a, b):
        self._loop = (a, b)
        self.update()

    def _hold(self):
        # ignore stale position updates for a moment after the user seeks
        self._hold_until = time.monotonic() + 0.3

    def _released(self):
        self._hold()
        self._glide_to(self._value)

    def set_chapters(self, chapters):
        """Chapter boundaries (YouTube chapters or a file's own): small notches in the groove,
        and the chapter's title in the time bubble while the mouse is over the bar."""
        chapters = [tuple(c) for c in (chapters or []) if len(c) >= 3]
        if chapters != self._chapters:
            self._chapters = chapters
            self.update()

    def chapters(self):
        return list(self._chapters)

    def set_bookmarks(self, pins):
        """Scene bookmarks: accent pins on the bar, their name in the time bubble on hover."""
        pins = sorted((int(ms), str(label)) for ms, label in (pins or []))
        if pins != self._pins:
            self._pins = pins
            self.update()

    def bookmarks(self):
        return list(self._pins)

    def bookmark_near(self, x, reach=7.0):
        """The bookmark drawn within `reach` pixels of x, or None."""
        if not self._pins or self._max <= self._min:
            return None
        best, best_d = None, reach
        for ms, label in self._pins:
            d = abs(self._x_for(ms) - x)
            if d <= best_d:
                best, best_d = (ms, label), d
        return best

    def chapter_at(self, ms):
        title = ""
        for start, _end, name in self._chapters:
            if start <= ms:
                title = name
            else:
                break
        return title

    def reset(self):
        """A new video is loading: empty timeline, no markers, no leftover hold."""
        self._hold_until = 0.0
        self._loop = (None, None)
        self._chapters = []
        self._pins = []
        self._min, self._max, self._value = 0, 0, 0
        self._offset.set(0.0)
        self._anchor(0)
        self._follow.stop()
        self._px = self.NO_PIXEL
        self.disp.set(0)

    def jump(self, value):
        """Move to `value` because of a seek (keyboard, API): glide there and hold off stale ticks."""
        value = int(clamp(value, self._min, self._max))
        self._hold()
        if value != self._value:
            self._value = value
            self.valueChanged.emit(value)
        self._glide_to(value)

    def setValue(self, value):
        if time.monotonic() < self._hold_until and not self._down:
            return
        super().setValue(value)

    def set_playing(self, playing, rate=None):
        """Tell the bar whether the video is running (and how fast) so it can move between reports."""
        now = Motion.clock().time()
        if rate is not None and float(rate) != self._rate:
            self._anchor(self._estimate(now), now)   # the playhead stays put, only its speed changes
            self._rate = float(rate)
        self._want = bool(playing)
        live = self._want and Motion.enabled
        if live == self._playing:
            return
        self._playing = live
        if live:
            self._anchor(self._value, now)
            self._resume()
        else:
            self._anchor(self._value, now)
            if not self._offset.animating():
                self._follow.stop()
                self.disp.to(self._value, 90)   # settle on the true position

    # -- how the fill is driven
    def _anchor(self, value, now=None):
        self._anchor_v = float(value)
        self._anchor_t = Motion.clock().time() if now is None else now

    def _estimate(self, now):
        """Where the playhead is right now."""
        if not self._playing:
            return self._anchor_v
        return self._anchor_v + min(now - self._anchor_t, self.EXTRAPOLATE_LIMIT) * 1000.0 * self._rate

    def _resume(self):
        if not self._down and (self._playing or self._offset.animating()):
            self._follow.start()

    def _glide_to(self, new):
        """A jump in position: the fill eases across while the playhead carries on from `new`."""
        shown = self.disp.value
        self._anchor(new)
        if Motion.enabled and self._max > self._min:
            self._offset.set(shown - new)
            self._offset.spring(0.0, 0.28, 1.0)
            self._resume()
        else:
            self._offset.set(0.0)
            self._px = self._x_for(new)
            self.disp.set(new)

    def _glide_display(self, old, new):
        now = Motion.clock().time()
        if (self._want and Motion.enabled) != self._playing:
            self.set_playing(self._want)     # animations were switched on or off meanwhile
        if abs(new - old) > self.TICK * max(1.0, self._rate):
            self._glide_to(new)              # a seek: ease across instead of teleporting
        elif self._playing:                  # an ordinary report: nudge the estimate, never jump
            estimate = self._estimate(now)
            error = new - estimate
            self._anchor(estimate + error * self.GAIN if abs(error) < self.TICK else new, now)
            self._resume()
        elif self._offset.animating():
            self._anchor(new, now)           # still easing after a seek; the follower draws it
        elif Motion.enabled:
            self._anchor(new, now)
            self.disp.to(new, 90)
        else:
            self._anchor(new, now)
            px = self._x_for(new)
            if abs(px - self._px) >= self.PIXEL_GATE:
                self._px = px
                self.disp.set(new)

    def _follow_frame(self, now, _dt):
        if self._down or self._max <= self._min:
            return False
        done = not self._playing and not self._offset.animating()
        shown = clamp(self._estimate(now) + self._offset.value, self._min, self._max)
        px = self._x_for(shown)
        if done or abs(px - self._px) >= self.PIXEL_GATE:
            self._px = px
            self.disp.set(shown)
        return not done

    def resizeEvent(self, event):
        self._px = self.NO_PIXEL
        super().resizeEvent(event)

    # -- the bubble
    def _hovered(self, event):
        if self._max <= self._min:
            return
        pin = self.bookmark_near(event.x())
        if pin is not None:
            # over a bookmark: its exact time and its name
            value, anchor, caption = pin[0], self.mapToGlobal(QPoint(int(round(self._x_for(pin[0]))), 3)), "◆  " + pin[1]
        else:
            value = self._x_to_value(event.x())
            anchor = self.mapToGlobal(QPoint(event.x(), 3))
            caption = self.chapter_at(value)
        self.hover_text = self._fmt(value)
        # the window hears first and picks the bubble's look for this spot (a video frame card, or
        # the compact pill for audio); then the one bubble is placed and shown with the time
        self.hoverAt.emit(int(value), anchor, caption)
        self.bubble.present(self.hover_text, anchor, caption)

    def _left_hook(self):
        self._dismiss_bubble()
        self.hoverLeft.emit()

    def _dismiss_bubble(self):
        try:
            self.bubble.dismiss()
        except RuntimeError:  # the bubble is a window of its own and may be gone already while the app shuts down
            pass

    def hideEvent(self, event):
        self._dismiss_bubble()
        super().hideEvent(event)

    def _paint_extras(self, p, thick, cy):
        if self._chapters and self._max > self._min:
            # chapter boundaries: a thin gap in the groove (the backdrop colour when the bar paints
            # its own panel, a dark divider over the full screen glass)
            p.setPen(Qt.NoPen)
            p.setBrush(col("panel") if self.OPAQUE else QColor(0, 0, 0, 170))
            for start, _end, _title in self._chapters:
                if self._min < start < self._max:
                    x = self._x_for(start)
                    p.drawRect(QRectF(x - 1.0, cy - thick / 2.0 - 1.0, 2.0, thick + 2.0))
        if self._pins and self._max > self._min:
            self._paint_pins(p, thick, cy)
        a, b = self._loop
        if a is None or self._max <= self._min:
            return
        xa = self._x_for(a)
        p.setPen(Qt.NoPen)
        if b is not None:
            xb = self._x_for(b)
            p.setBrush(col("accent", 0.30))
            p.drawRoundedRect(QRectF(xa, cy - thick / 2.0 - 3, xb - xa, thick + 6), 3, 3)
        p.setBrush(col("acchov"))
        p.drawRoundedRect(QRectF(xa - 1.5, cy - thick / 2.0 - 5, 3, thick + 10), 1.5, 1.5)
        if b is not None:
            p.drawRoundedRect(QRectF(self._x_for(b) - 1.5, cy - thick / 2.0 - 5, 3, thick + 10), 1.5, 1.5)


    def _paint_pins(self, p, thick, cy):
        """Bookmark pins: a small accent drop standing on the groove, with a dark rim so it
        reads over the fill, the glass and a bright picture alike."""
        top = cy - thick / 2.0
        r = 3.3
        p.setRenderHint(QPainter.Antialiasing)
        for ms, _label in self._pins:
            if not (self._min <= ms <= self._max):
                continue
            x = self._x_for(ms)
            head = QPointF(x, top - r - 2.2)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 120))
            p.drawEllipse(head, r + 1.2, r + 1.2)
            p.drawRect(QRectF(x - 1.5, head.y(), 3.0, cy + thick / 2.0 - head.y() + 1.0))
            p.setBrush(col("accent"))
            p.drawRect(QRectF(x - 0.75, head.y(), 1.5, cy + thick / 2.0 - head.y()))
            p.drawEllipse(head, r, r)
            p.setBrush(QColor(255, 255, 255, 200))
            p.drawEllipse(QPointF(head.x() - 0.9, head.y() - 0.9), 1.0, 1.0)


class VolumeSlider(ValueSlider):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(112)


# ---------------------------------------------------------------- segmented switch (theme picker)
class SegmentedSwitch(QWidget):
    """A small segmented control whose highlight slides to the chosen option."""

    changed = pyqtSignal(str)

    def __init__(self, names, parent=None):
        super().__init__(parent)
        self.names = list(names)
        self._index = 0
        self._hover = -1
        self.setFixedHeight(30)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.slide = Glide(0.0, self)
        self.slide.changed.connect(self.update)
        self._lefts, self._widths = [], []
        self._measure()

    def _measure(self):
        fm = QFontMetrics(ui_font(13, QFont.DemiBold))
        self._widths = [max(58, fm.horizontalAdvance(n) + 28) for n in self.names]
        self._lefts = []
        x = 2
        for width in self._widths:
            self._lefts.append(x)
            x += width
        self.setFixedWidth(x + 2)

    def refresh_metrics(self):
        self._measure()
        self.update()

    def set_current(self, name, animate=True):
        if name not in self.names:
            return
        self._index = self.names.index(name)
        if animate:
            self.slide.spring(self._index, 0.30, 0.8)
        else:
            self.slide.set(self._index)

    def current(self):
        return self.names[self._index]

    def _segment_at(self, x):
        for i, (left, width) in enumerate(zip(self._lefts, self._widths)):
            if left <= x < left + width:
                return i
        return -1

    def mouseMoveEvent(self, event):
        index = self._segment_at(event.x())
        if index != self._hover:
            self._hover = index
            self.update()

    def leaveEvent(self, event):
        self._hover = -1
        self.update()

    def mouseReleaseEvent(self, event):
        index = self._segment_at(event.x())
        if event.button() == Qt.LeftButton and index >= 0 and index != self._index:
            self.set_current(self.names[index])
            self.changed.emit(self.names[index])

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        radius = min(rpx("rbtn"), self.height() / 2.0)
        outer = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setPen(QPen(col("line"), 1))
        p.setBrush(col("raised", 0.55))
        p.drawRoundedRect(outer, radius, radius)

        pos = clamp(self.slide.value, 0, len(self.names) - 1)
        i0 = int(pos)
        i1 = min(i0 + 1, len(self.names) - 1)
        f = pos - i0
        left = lerp(self._lefts[i0], self._lefts[i1], f)
        width = lerp(self._widths[i0], self._widths[i1], f)
        pill = QRectF(left, 2.5, width, self.height() - 5)
        p.setPen(Qt.NoPen)
        p.setBrush(col("accent"))
        p.drawRoundedRect(pill, max(1.0, radius - 1.5), max(1.0, radius - 1.5))

        p.setFont(ui_font(13, QFont.DemiBold))
        for i, name in enumerate(self.names):
            cell = QRectF(self._lefts[i], 0, self._widths[i], self.height())
            overlap = clamp(1.0 - abs(pos - i))  # how much of the pill sits under this label
            idle = col("text") if i == self._hover else col("muted")
            p.setPen(mix(idle, col("ink"), overlap))
            p.drawText(cell, Qt.AlignCenter, name)