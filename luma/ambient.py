"""Ambient Cinema Glow: the edges of the picture light up the frame around it.

Sampling (StripSampler) reads four thin strips just inside the picture's edges from the screen
(QScreen.grabWindow on a few thousand pixels, not the frame: the video is drawn by libmpv on
the GPU) and averages each into SEGMENTS colours. That is a 16-colour summary of the border,
15 times a second, for a fraction of a millisecond.

The glow (AmbientGlow) is a click-through child of the window's root, lowered beneath the
stage frame: soft radial pools of each edge colour bleed into the margins around the picture.
Colours ease toward each new sample, and the widget repaints only while they still move and
only the ring around the frame.
"""

import math

from PyQt5.QtCore import QPointF, QRect, QRectF, Qt, QTimer
from PyQt5.QtGui import QColor, QGuiApplication, QPainter, QRadialGradient, QRegion
from PyQt5.QtWidgets import QWidget

from .motion import Ticker

SEGMENTS = 4          # colours per edge
STRIP = 6             # px thickness of a sampled strip
GLOW = 34             # px the glow reaches beyond the frame
SAMPLE_MS = 66        # ~15 samples a second
EASE = 5.0            # 1/s: how quickly colours follow (time constant ~0.2 s)


def average_segments(image, count, vertical):
    """Average colours of `count` equal pieces of a strip image (scaled down by Qt first)."""
    if image is None or image.isNull():
        return None
    small = image.scaled(1 if vertical else count, count if vertical else 1,
                         Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    out = []
    for i in range(count):
        c = small.pixelColor(0, i) if vertical else small.pixelColor(i, 0)
        out.append(QColor(c.red(), c.green(), c.blue()))
    return out


class StripSampler:
    """grab(rect) -> {"top": [QColor]*n, "bottom": ..., "left": ..., "right": ...} or None.

    `rect` is the visible picture in global screen coordinates."""

    def __init__(self, segments=SEGMENTS):
        self.segments = segments

    def _grab(self, x, y, w, h):
        screen = QGuiApplication.screenAt(QRect(x, y, max(1, w), max(1, h)).center()) or QGuiApplication.primaryScreen()
        if screen is None or w <= 0 or h <= 0:
            return None
        geo = screen.geometry()
        pixmap = screen.grabWindow(0, x - geo.x(), y - geo.y(), w, h)
        return None if pixmap.isNull() else pixmap.toImage()

    def grab(self, rect):
        if rect.width() < 40 or rect.height() < 40:
            return None
        inset = 3
        x, y, w, h = rect.x() + inset, rect.y() + inset, rect.width() - 2 * inset, rect.height() - 2 * inset
        n = self.segments
        top = average_segments(self._grab(x, y, w, STRIP), n, False)
        bottom = average_segments(self._grab(x, y + h - STRIP, w, STRIP), n, False)
        left = average_segments(self._grab(x, y, STRIP, h), n, True)
        right = average_segments(self._grab(x + w - STRIP, y, STRIP, h), n, True)
        if not (top and bottom and left and right):
            return None
        return {"top": top, "bottom": bottom, "left": left, "right": right}


class AmbientGlow(QWidget):
    """The glow painted around the stage frame. Call follow(frame_rect, radius) when the stage
    moves, feed(colours) with samples, and start()/stop()."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._frame = QRect()
        self._radius = 12.0
        self._target = None
        self._colors = None             # current, eased {edge: [[r, g, b], ...]}
        self._strength = 0.0            # 0..1 overall fade in / out
        self._want = 0.0
        self._ticker = Ticker(self._step, fps=30)
        self.hide()

    # -- API
    def follow(self, frame_rect, radius):
        """`frame_rect`: the stage frame in the parent's coordinates."""
        frame_rect = QRect(frame_rect)
        if frame_rect == self._frame and abs(radius - self._radius) < 0.01:
            return
        self._frame = frame_rect
        self._radius = float(radius)
        area = frame_rect.adjusted(-GLOW, -GLOW, GLOW, GLOW).intersected(self.parentWidget().rect())
        self.setGeometry(area)
        self.update()

    def feed(self, colors):
        if not colors:
            return
        self._target = {edge: [[c.red(), c.green(), c.blue()] for c in values] for edge, values in colors.items()}
        if self._colors is None:
            self._colors = {edge: [list(v) for v in values] for edge, values in self._target.items()}
        self._ticker.start()

    def set_active(self, on):
        self._want = 1.0 if on else 0.0
        if on and not self.isVisible():
            self.show()
            self.lower()
        self._ticker.start()

    def colors(self):
        return self._colors

    def strength(self):
        return self._strength

    # -- animation
    def _step(self, _now, dt):
        dt = min(0.1, max(0.001, dt))
        a = 1.0 - math.exp(-EASE * dt)
        moved = False
        if self._target and self._colors:
            for edge, values in self._target.items():
                cur = self._colors[edge]
                for i, (r, g, b) in enumerate(values):
                    c = cur[i]
                    dr, dg, db = r - c[0], g - c[1], b - c[2]
                    if abs(dr) + abs(dg) + abs(db) > 1.5:
                        c[0] += dr * a
                        c[1] += dg * a
                        c[2] += db * a
                        moved = True
        ds = self._want - self._strength
        if abs(ds) > 0.004:
            self._strength += ds * (1.0 - math.exp(-6.0 * dt))
            moved = True
        else:
            self._strength = self._want
        if moved:
            self.update(self._ring())
            return True
        if self._strength <= 0.0:
            self.hide()
        return False                      # settled: the clock stops until the next sample

    def _ring(self):
        """Only the band around the frame needs painting (the frame covers the middle)."""
        inner = self._frame.translated(-self.x(), -self.y()).adjusted(2, 2, -2, -2)
        return QRegion(self.rect()).subtracted(QRegion(inner))

    def paintEvent(self, _):
        if self._colors is None or self._strength <= 0.01:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setClipRegion(self._ring())
        p.setPen(Qt.NoPen)
        f = QRectF(self._frame.translated(-self.x(), -self.y()))
        n = SEGMENTS
        reach = GLOW * 1.9
        alpha = 0.55 * self._strength

        def pool(cx, cy, rgb, radius):
            grad = QRadialGradient(QPointF(cx, cy), radius)
            c = QColor(int(rgb[0]), int(rgb[1]), int(rgb[2]))
            c.setAlphaF(alpha)
            grad.setColorAt(0.0, c)
            c2 = QColor(c)
            c2.setAlphaF(alpha * 0.35)
            grad.setColorAt(0.45, c2)
            c3 = QColor(c)
            c3.setAlphaF(0.0)
            grad.setColorAt(1.0, c3)
            p.setBrush(grad)
            p.drawEllipse(QPointF(cx, cy), radius, radius)

        seg_w = f.width() / n
        seg_h = f.height() / n
        r_h = max(reach, seg_w * 0.85)
        r_v = max(reach, seg_h * 0.85)
        for i in range(n):
            x = f.left() + seg_w * (i + 0.5)
            pool(x, f.top(), self._colors["top"][i], r_h)
            pool(x, f.bottom(), self._colors["bottom"][i], r_h)
            y = f.top() + seg_h * (i + 0.5)
            pool(f.left(), y, self._colors["left"][i], r_v)
            pool(f.right(), y, self._colors["right"][i], r_v)


class AmbientController:
    """Owns the sampler timer: samples only while the glow is wanted and the window is in front
    (a window lying over Luma must not tint the glow)."""

    def __init__(self, glow, rect_fn, can_sample_fn, sampler=None):
        self.glow = glow
        self._rect_fn = rect_fn
        self._can = can_sample_fn
        self.sampler = sampler or StripSampler()
        self._timer = QTimer(glow)
        self._timer.setInterval(SAMPLE_MS)
        self._timer.timeout.connect(self.sample)
        self.samples = 0

    def start(self):
        self.glow.set_active(True)
        if not self._timer.isActive():
            self._timer.start()

    def stop(self):
        self._timer.stop()
        self.glow.set_active(False)

    def active(self):
        return self._timer.isActive()

    def sample(self):
        if not self._can():
            return
        rect = self._rect_fn()
        if rect is None or rect.isEmpty():
            return
        colors = self.sampler.grab(rect)
        if colors:
            self.samples += 1
            self.glow.feed(colors)
