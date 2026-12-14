"""The stage: the video surface, audio visualizer, frame, and welcome screen."""

import math
import sys

from PyQt5.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
    QRegion,
)
from PyQt5.QtWidgets import QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from .icons import paint_icon
from .motion import Glide, Motion, Spring, Ticker, clamp, damp, ease_out, lerp
from .streams import display_title
from .theme import C, col, rpx, ui_font
from .util import format_time
from .widgets import IconButton

def rounded_region(rect, radius):
    """A QRegion shaped like `rect` with round corners of `radius` px (None for a square rect).

    Built once per resize / theme change / mode change, never per frame. On a native widget
    setMask() becomes a Windows window region (SetWindowRgn), which clips the video surface - and
    libmpv's own child window inside it - in the compositor, at no cost per frame."""
    if radius <= 0.5 or rect.width() <= 0 or rect.height() <= 0:
        return None
    radius = min(float(radius), rect.width() / 2.0, rect.height() / 2.0)
    path = QPainterPath()
    path.addRoundedRect(QRectF(rect), radius, radius)
    return QRegion(path.toFillPolygon().toPolygon())


STAGE_TEXT = QColor("#ece9e2")
STAGE_MUTED = QColor("#a9a49a")


# ---------------------------------------------------------------- video surface
class VideoSurface(QWidget):
    """Native child window hosting the embedded libmpv video output.

    Mouse: a click plays / pauses, a double-click goes full screen, the wheel changes the volume,
    Ctrl + wheel zooms. While the picture is zoomed in, dragging with the left button pans it;
    the click is then sent on release, and only if the mouse did not travel (a pan is no click)."""

    clicked = pyqtSignal()
    double_clicked = pyqtSignal()
    context_requested = pyqtSignal(QPoint)
    wheeled = pyqtSignal(int)
    zoom_wheeled = pyqtSignal(int, QPoint)   # (notches, cursor in this surface's coordinates)
    drag_started = pyqtSignal()   # the left button moved a few pixels while held (moves the mini player)
    pan_moved = pyqtSignal(QPoint)           # pixels the pointer travelled since the last report

    PAN_SLOP = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_NativeWindow, True)
        self.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        self.setAttribute(Qt.WA_PaintOnScreen, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self._wheel = 0
        self._zoom_wheel = 0
        self._press_at = None
        self.pan_enabled = False     # set by the VideoHost while the picture is zoomed in
        self._pan_last = None
        self._panning = False

    def paintEngine(self):
        # libmpv renders directly into this native HWND; prevent Qt from painting over it
        return None

    def nativeEvent(self, event_type, message):
        # Windows: in the frameless window's resize band this native child steps aside, so the
        # window can be resized even where the video reaches its edge (cinema mode)
        if sys.platform.startswith("win") and bytes(event_type) == b"windows_generic_MSG":
            from .frameless import video_surface_hit
            answer = video_surface_hit(self, message)
            if answer is not None:
                return answer
        return super().nativeEvent(event_type, message)

    def set_pan_enabled(self, on):
        on = bool(on)
        if on == self.pan_enabled:
            return
        self.pan_enabled = on
        if not on:
            self._pan_last = None
            self._panning = False
        self.setCursor(Qt.OpenHandCursor if on else Qt.ArrowCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_at = event.globalPos()
            if self.pan_enabled:
                self._pan_last = event.globalPos()
                self._panning = False   # the click waits for the release
            else:
                self.clicked.emit()
        elif event.button() == Qt.RightButton:
            self.context_requested.emit(event.globalPos())

    def mouseMoveEvent(self, event):
        if self._pan_last is not None and event.buttons() & Qt.LeftButton:
            if not self._panning and self._press_at is not None and \
                    (event.globalPos() - self._press_at).manhattanLength() > self.PAN_SLOP:
                self._panning = True
                self.setCursor(Qt.ClosedHandCursor)
            if self._panning:
                delta = event.globalPos() - self._pan_last
                self._pan_last = event.globalPos()
                if not delta.isNull():
                    self.pan_moved.emit(delta)
            super().mouseMoveEvent(event)
            return
        start = self._press_at
        if start is not None and event.buttons() & Qt.LeftButton:
            if (event.globalPos() - start).manhattanLength() > 6:
                self._press_at = None
                self.drag_started.emit()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._pan_last is not None:
            was_pan = self._panning
            self._pan_last = None
            self._panning = False
            self.setCursor(Qt.OpenHandCursor if self.pan_enabled else Qt.ArrowCursor)
            if not was_pan:
                self.clicked.emit()
        self._press_at = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pan_last = None
            self._panning = False
            self.double_clicked.emit()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            self._zoom_wheel += event.angleDelta().y()
            steps = int(self._zoom_wheel / 120)
            if steps:
                self._zoom_wheel -= steps * 120
                self.zoom_wheeled.emit(steps, event.pos())
            event.accept()
            return
        self._wheel += event.angleDelta().y()
        steps = int(self._wheel / 120)
        if steps:
            self._wheel -= steps * 120
            self.wheeled.emit(steps)
        event.accept()

    # a native video surface can sit between the cursor and the window, so hand drag and drop up
    def dragEnterEvent(self, event):
        self.window().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.window().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.window().dropEvent(event)


# ---------------------------------------------------------------- animated audio visualizer stage
class AudioStage(QWidget):
    """Animated stage with an ambient aurora light backdrop when playing audio-only files.

    The aurora backdrop is rendered into a compact offscreen buffer and smoothly scaled up,
    giving silky diffused light motion with negligible CPU/GPU cost on low-end machines."""

    clicked = pyqtSignal()
    double_clicked = pyqtSignal()
    context_requested = pyqtSignal(QPoint)
    wheeled = pyqtSignal(int)
    drag_started = pyqtSignal()   # the left button moved a few pixels while held (moves the mini player)

    BAR_COUNT = 44

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self._wheel = 0
        self._title = ""
        self._meta = ""
        self._playing = False
        self._speed = 1.0
        self._phase = 0.0
        self._now = 0.0
        self._covered = False
        self._energy = Glide(0.0, self)
        self._energy.changed.connect(self._energy_changed)
        self._bars = [0.12] * self.BAR_COUNT
        self._aurora_pix = None
        self._aurora_key = None

        self._ticker = Ticker(self._step)
        Motion.watch(self._motion_changed)

    # -- API
    def set_track(self, title, meta=""):
        """`title` may also be a path or stream URL: it is shown through display_title(), so a
        YouTube / googlevideo URL appears as its real title and never as a query string."""
        self._title = display_title(title) if title else ""
        self._meta = meta or ""
        self.update()

    def meta(self):
        return self._meta

    def set_meta(self, meta):
        self._meta = meta or ""
        self.update()

    def set_playing(self, playing):
        self._playing = bool(playing)
        self._energy.spring(1.0 if self._playing else 0.0, 0.30, 1.0)
        self._wake()
        self.update()

    def set_speed(self, rate):
        self._speed = max(0.25, float(rate))

    def set_covered(self, covered):
        """True while another widget (the spectrum visualizer) hides this one completely."""
        covered = bool(covered)
        if covered == self._covered:
            return
        self._covered = covered
        if covered:
            self._ticker.stop()
        else:
            self._wake()

    # -- animation
    def _wake(self):
        if self.isVisible() and not self._covered and Motion.enabled:
            self._ticker.start()

    def _motion_changed(self, enabled):
        if enabled:
            self._wake()
        else:
            self._ticker.stop()
            self._settle()

    def _energy_changed(self, _value):
        if not self._covered and not self._ticker.running:
            self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self._wake()

    def hideEvent(self, event):
        self._ticker.stop()
        super().hideEvent(event)

    def _targets(self, now, energy):
        t = self._phase
        beat = 0.5 + 0.5 * math.sin(t * 4.2)
        count = float(self.BAR_COUNT)
        for i in range(self.BAR_COUNT):
            angle = (i / count) * math.tau
            w1 = 0.5 + 0.5 * math.sin(t * 2.3 + angle * 3.0)
            w2 = 0.5 + 0.5 * math.cos(t * 3.7 - angle * 5.0 + 0.8)
            w3 = 0.5 + 0.5 * math.sin(t * 5.1 + angle * 2.0 + 1.9)
            active_val = (0.42 * w1 + 0.36 * w2 + 0.22 * w3) * (0.65 + 0.35 * beat)
            idle_val = 0.08 + 0.04 * (0.5 + 0.5 * math.sin(now * 1.4 + angle * 2.0))
            yield lerp(idle_val, active_val, energy)

    def _settle(self):
        """Animations are off: show the calm resting shape and draw it once."""
        energy = self._energy.value
        self._bars = list(self._targets(0.0, energy))
        self.update()

    def _step(self, now, dt):
        if not self.isVisible() or self._covered or not Motion.enabled:
            return False
        dt = min(0.1, max(0.0005, dt))
        self._now = now
        energy = self._energy.value
        self._phase += dt * (2.6 * self._speed * energy + 0.35 * (1.0 - energy))
        for i, target in enumerate(self._targets(now, energy)):
            self._bars[i] = damp(self._bars[i], target, 14.0, dt)
        self.update()
        return True

    # -- input
    # The stage only reports what the mouse did; the window decides what that means:
    #   clicked           -> play / pause (after a short wait, so a double-click can cancel it)
    #   double_clicked    -> full screen (or back to the window from the mini player)
    #   context_requested -> the main menu
    #   wheeled           -> volume
    #   drag_started      -> moves the borderless mini player
    # No click ever changes the visualizer style: that is chosen in More > Visualizer style.
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_at = event.globalPos()
            self.clicked.emit()
        elif event.button() == Qt.RightButton:
            self.context_requested.emit(event.globalPos())

    def mouseMoveEvent(self, event):
        start = getattr(self, "_press_at", None)
        if start is not None and event.buttons() & Qt.LeftButton:
            if (event.globalPos() - start).manhattanLength() > 6:
                self._press_at = None
                self.drag_started.emit()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._press_at = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.double_clicked.emit()

    def wheelEvent(self, event):
        self._wheel += event.angleDelta().y()
        steps = int(self._wheel / 120)
        if steps:
            self._wheel -= steps * 120
            self.wheeled.emit(steps)
        event.accept()

    def dragEnterEvent(self, event):
        self.window().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.window().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.window().dropEvent(event)

    # -- aurora backdrop (low-res cached offscreen buffer for zero-lag low-end performance)
    def _aurora_layer(self, w, h, energy):
        bw = max(96, min(260, int(w // 5)))
        bh = max(54, min(160, int(h // 5)))
        accent = QColor(C["accent"])
        phase_q = int(round(self._phase * 14.0))
        energy_q = int(round(clamp(energy) * 12.0))
        key = (bw, bh, accent.rgba(), phase_q, energy_q)
        if key == self._aurora_key and self._aurora_pix is not None:
            return self._aurora_pix

        pix = QPixmap(bw, bh)
        pix.fill(QColor("#050608"))

        q = QPainter(pix)
        q.setRenderHint(QPainter.Antialiasing)
        q.setPen(Qt.NoPen)

        t = phase_q / 14.0
        en = energy_q / 12.0
        hue = accent.hsvHue()
        if hue >= 0:
            harmonic = QColor.fromHsv((hue + 34) % 360, min(255, int(accent.saturation() * 0.92 + 20)), accent.value())
        else:
            harmonic = QColor("#4A7DFF")

        # 1. Primary theme-tinted aurora curtain drifting across upper-left to center
        c1 = QPointF(
            bw * (0.34 + 0.16 * math.sin(t * 0.42)),
            bh * (0.32 + 0.14 * math.cos(t * 0.31)),
        )
        r1 = max(bw, bh) * (0.58 + 0.08 * en)
        g1 = QRadialGradient(c1, r1)
        g1.setColorAt(0.0, QColor(accent.red(), accent.green(), accent.blue(), int(46 + 34 * en)))
        g1.setColorAt(0.55, QColor(accent.red(), accent.green(), accent.blue(), int(16 + 14 * en)))
        g1.setColorAt(1.0, QColor(0, 0, 0, 0))
        q.setBrush(g1)
        q.drawEllipse(c1, r1, r1 * 0.78)

        # 2. Secondary harmonic aurora ribbon drifting across upper-right
        c2 = QPointF(
            bw * (0.68 + 0.16 * math.cos(t * 0.36 + 1.1)),
            bh * (0.38 + 0.15 * math.sin(t * 0.27 + 0.6)),
        )
        r2 = max(bw, bh) * (0.54 + 0.07 * en)
        g2 = QRadialGradient(c2, r2)
        g2.setColorAt(0.0, QColor(harmonic.red(), harmonic.green(), harmonic.blue(), int(38 + 30 * en)))
        g2.setColorAt(0.55, QColor(harmonic.red(), harmonic.green(), harmonic.blue(), int(12 + 12 * en)))
        g2.setColorAt(1.0, QColor(0, 0, 0, 0))
        q.setBrush(g2)
        q.drawEllipse(c2, r2, r2 * 0.72)

        # 3. Lower-horizon aurora wash (illuminates behind the Liquid Glass FloatingBar in fullscreen)
        c3 = QPointF(
            bw * (0.50 + 0.18 * math.sin(t * 0.25 + 2.2)),
            bh * 0.92,
        )
        r3 = bw * 0.65
        g3 = QRadialGradient(c3, r3)
        g3.setColorAt(0.0, QColor(accent.red(), accent.green(), accent.blue(), int(34 + 28 * en)))
        g3.setColorAt(0.65, QColor(harmonic.red(), harmonic.green(), harmonic.blue(), int(10 + 10 * en)))
        g3.setColorAt(1.0, QColor(0, 0, 0, 0))
        q.setBrush(g3)
        q.drawEllipse(c3, r3, bh * 0.44)

        # 4. Gentle top vignette so title bar / top HUD remains super legible
        vig = QLinearGradient(0.0, 0.0, 0.0, bh * 0.28)
        vig.setColorAt(0.0, QColor(5, 6, 8, 130))
        vig.setColorAt(1.0, QColor(5, 6, 8, 0))
        q.fillRect(QRectF(0.0, 0.0, bw, bh * 0.28), vig)

        q.end()
        self._aurora_pix = pix
        self._aurora_key = key
        return pix

    # -- painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)

        w, h = self.width(), self.height()
        energy = self._energy.value

        # Ambient Aurora Backdrop
        aurora = self._aurora_layer(w, h, energy)
        p.drawPixmap(self.rect(), aurora)

        cx = w / 2.0
        cy = h * 0.44
        center = QPointF(cx, cy)

        # Ambient radial glow
        glow_r = min(w, h) * 0.36 + 22.0 * energy * (0.5 + 0.5 * math.sin(self._phase * 2.1))
        glow = QRadialGradient(center, max(80.0, glow_r))
        glow.setColorAt(0.0, col("accent", 0.18 + 0.16 * energy))
        glow.setColorAt(0.55, col("accent", 0.06 + 0.06 * energy))
        glow.setColorAt(1.0, col("accent", 0.0))
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(center, glow_r, glow_r)

        # Expanding soundwave rings when playing
        if energy > 0.02:
            for ring in range(3):
                phase = ((self._phase * 0.32) + ring / 3.0) % 1.0
                r_wave = lerp(66.0, 168.0, ease_out(phase))
                alpha = ((1.0 - phase) ** 1.7) * 0.34 * energy
                p.setPen(QPen(col("accent", alpha), 1.6))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(center, r_wave, r_wave)

        # Circular spectrum equalizer bars
        inner_r = 62.0
        max_bar = 44.0
        count = float(self.BAR_COUNT)
        accent = QColor(C["accent"])
        for i, level in enumerate(self._bars):
            theta = (i / count) * math.tau - math.pi / 2.0
            cos_t, sin_t = math.cos(theta), math.sin(theta)
            bar_len = 5.0 + max_bar * clamp(level)
            p1 = QPointF(cx + cos_t * inner_r, cy + sin_t * inner_r)
            p2 = QPointF(cx + cos_t * (inner_r + bar_len), cy + sin_t * (inner_r + bar_len))
            tint = QColor(accent)
            tint.setAlphaF(lerp(0.32, 0.92, clamp(level)))
            p.setPen(QPen(tint, 3.2, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(p1, p2)

        # Central disc / medallion
        disc_r = 52.0 + 2.5 * energy * (0.5 + 0.5 * math.sin(self._phase * 4.2))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#11131a"))
        p.drawEllipse(center, disc_r, disc_r)
        p.setPen(QPen(col("accent", 0.85), 2.0))
        p.setBrush(col("accent", 0.14 + 0.08 * energy))
        p.drawEllipse(center, disc_r, disc_r)

        if C.get("seal"):
            side = 56.0
            rect = QRectF(cx - side / 2.0, cy - side / 2.0, side, side)
            p.setPen(Qt.NoPen)
            p.setBrush(col("accent"))
            p.drawRoundedRect(rect, 5, 5)
            p.setPen(col("ink"))
            p.setFont(ui_font(30, QFont.Bold, brand=True))
            p.drawText(rect, Qt.AlignCenter, "音")
        else:
            self._paint_music_note(p, center, col("accent"))

        # Track title and audio format info below the visualizer
        text_top = cy + inner_r + max_bar + 24.0
        max_text_w = max(220, int(w - 96))

        if self._title:
            title_font = ui_font(18, QFont.DemiBold)
            p.setFont(title_font)
            p.setPen(STAGE_TEXT)
            elided = QFontMetrics(title_font).elidedText(self._title, Qt.ElideMiddle, max_text_w)
            p.drawText(QRectF(48, text_top, w - 96, 28), Qt.AlignCenter, elided)

        sub_text = self._meta or ("AUDIO PLAYING" if self._playing else "AUDIO PAUSED")
        sub_font = ui_font(12, QFont.DemiBold)
        p.setFont(sub_font)
        p.setPen(col("accent", 0.9) if self._meta else STAGE_MUTED)
        p.drawText(QRectF(48, text_top + 32, w - 96, 22), Qt.AlignCenter, sub_text)

    @staticmethod
    def _paint_music_note(p, center, color):
        p.save()
        p.translate(center.x() - 18, center.y() - 18)
        p.scale(1.5, 1.5)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(QPointF(7.5, 17.5), 3.1, 2.4)
        p.drawEllipse(QPointF(16.5, 15.8), 3.1, 2.4)
        p.drawRoundedRect(QRectF(9.3, 5.5, 2.1, 12.0), 1.0, 1.0)
        p.drawRoundedRect(QRectF(18.3, 4.0, 2.1, 11.8), 1.0, 1.0)
        beam = QPolygonF([QPointF(9.3, 5.5), QPointF(20.4, 3.8), QPointF(20.4, 6.6), QPointF(9.3, 8.3)])
        p.drawPolygon(beam)
        p.restore()


class VideoHost(QWidget):
    """Holds the video surface and decides where the picture is, so every picture mode behaves
    the same on every video backend.

    Modes (config.ASPECTS):
      fit / ratio / stretch - the surface covers this host; mpv fits (or stretches) inside it
      fill / crop           - the surface is the whole picture, larger than what can be seen, and
                              offset; its window region cuts it to this host (crop: to a band)
    Zoom and pan never resize the native surface (a 3x zoom of a full screen 4K window would be
    a 34-megapixel swap chain on a weak GPU); they are mpv's own video-zoom / video-pan, which
    cost nothing. The rounded window region therefore stays exactly as it is."""

    zoom_changed = pyqtSignal(float, float, float)   # (zoom factor, pan x, pan y) for mpv

    def __init__(self, video):
        super().__init__()
        self.video = video
        video.setParent(self)
        self._kind = "fit"
        self._ratio = None
        self._native = QSize()
        self._radius = 0.0
        self._clip_key = None
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)   # offset of the picture's centre, in pixels of this host

    # -- corners
    def set_corner_radius(self, radius):
        """Round the corners of the picture (0 = square, used in full screen / cinema mode)."""
        radius = max(0.0, float(radius))
        if radius != self._radius:
            self._radius = radius
            self._apply_clip()
            self.update()

    def _apply_clip(self):
        """The native video surface ignores style sheets and the masks of its (non-native)
        parents, so it gets its own window region: this host's rounded rect (cut down to the
        band in crop mode), mapped into the surface's coordinates (in Fill / crop mode the
        surface is larger than the host and offset)."""
        video = self.video
        geo = video.geometry()
        view = self.view_rect()
        key = (self._radius, self.width(), self.height(), geo.x(), geo.y(), geo.width(), geo.height(),
               view.x(), view.y(), view.width(), view.height())
        if key == self._clip_key:
            return
        self._clip_key = key
        region = rounded_region(self.rect(), self._radius)
        if view != self.rect():
            region = (region if region is not None else QRegion(self.rect())).intersected(QRegion(view))
        if region is None:
            video.clearMask()
            return
        region.translate(-geo.x(), -geo.y())
        video.setMask(region.intersected(QRegion(video.rect())))

    # -- picture mode
    def set_mode(self, kind, ratio=None):
        kind = kind if kind in ("fit", "fill", "ratio", "crop", "stretch") else "fit"
        self._kind = kind
        self._ratio = float(ratio) if ratio else None
        self._pan = QPointF(0.0, 0.0)
        self._layout()
        self._emit_zoom()
        self.update()

    def mode(self):
        return self._kind, self._ratio

    def set_fill(self, on):
        """Older API: True = Fill (Crop), False = Fit."""
        self.set_mode("fill" if on else "fit")

    def is_fill(self):
        return self._kind == "fill"

    def set_native(self, size):
        """The video's own size in pixels (an invalid size when unknown)."""
        self._native = QSize(size) if size is not None else QSize()
        self._layout()
        self._emit_zoom()

    def _aspect(self):
        """The shape the picture is shown with (None while the video size is unknown)."""
        if self._kind == "ratio" and self._ratio:
            return self._ratio
        if self._native.width() > 0 and self._native.height() > 0:
            return self._native.width() / float(self._native.height())
        return None

    @staticmethod
    def _fitted(box, aspect, expand=False):
        """The largest (or, expanding, the smallest covering) rect of `aspect` centred in `box`."""
        w, h = float(box.width()), float(box.height())
        if w <= 0 or h <= 0 or not aspect:
            return QRectF(box)
        if (w / h > aspect) != expand:
            fw, fh = h * aspect, h
        else:
            fw, fh = w, w / aspect
        return QRectF(box.x() + (w - fw) / 2.0, box.y() + (h - fh) / 2.0, fw, fh)

    def _band(self):
        """crop mode: the band of the forced shape that is fitted into the window."""
        return self._fitted(self.rect(), self._ratio or (21.0 / 9.0))

    def _base_rect(self):
        """Where the whole picture is at zoom 1, in this widget's coordinates (float)."""
        box = self.rect()
        aspect = self._aspect()
        kind = self._kind
        if kind == "stretch" or aspect is None:
            return QRectF(box)
        if kind == "fill":
            return self._fitted(box, aspect, expand=True)
        if kind == "crop":
            band = self._band()
            if aspect >= (self._ratio or 21.0 / 9.0) - 1e-3:
                return self._fitted(box, aspect)          # already as wide as the band: just fit it
            w = band.width()
            h = w / aspect
            return QRectF(band.center().x() - w / 2.0, band.center().y() - h / 2.0, w, h)
        return self._fitted(box, aspect)                  # fit / ratio

    def view_rect(self):
        """The part of this widget the picture may show in (the band in crop mode)."""
        if self._kind == "crop" and self._aspect() is not None and \
                self._aspect() < (self._ratio or 21.0 / 9.0) - 1e-3:
            return self._band().toAlignedRect().intersected(self.rect())
        return self.rect()

    def picture_rect(self):
        """Where the picture is, in this widget's coordinates (it may stick out when filling or zoomed)."""
        if self._native.width() <= 0 or self._native.height() <= 0:
            if not (self._kind == "ratio" and self._ratio):
                return self.rect()
        base = self._base_rect()
        z = self._zoom
        w, h = base.width() * z, base.height() * z
        c = base.center() + self._pan
        return QRectF(c.x() - w / 2.0, c.y() - h / 2.0, w, h).toAlignedRect()

    def visible_picture(self):
        """The part of the picture that can be seen."""
        return self.picture_rect().intersected(self.view_rect())

    # -- zoom and pan
    def zoom(self):
        return self._zoom

    def pan(self):
        return QPointF(self._pan)

    def set_zoom(self, factor, anchor=None):
        """Zoom to `factor` (clamped by the caller), keeping the picture point under `anchor`
        (a point in this widget) where it is."""
        factor = max(1.0, float(factor))
        old = self._zoom
        if anchor is not None and old > 0:
            base = self._base_rect()
            centre = base.center() + self._pan
            a = QPointF(anchor)
            # the picture point under the anchor, as a fraction of the picture size ...
            ux = (a.x() - centre.x()) / max(1.0, base.width() * old)
            uy = (a.y() - centre.y()) / max(1.0, base.height() * old)
            # ... stays under the anchor at the new size
            new_centre = QPointF(a.x() - ux * base.width() * factor, a.y() - uy * base.height() * factor)
            self._pan = new_centre - base.center()
        self._zoom = factor
        if factor <= 1.0001:
            self._zoom = 1.0
            self._pan = QPointF(0.0, 0.0)
        self._clamp_pan()
        self._emit_zoom()

    def pan_by(self, delta):
        if self._zoom <= 1.0001:
            return
        self._pan = self._pan + QPointF(delta)
        self._clamp_pan()
        self._emit_zoom()

    def reset_zoom(self):
        changed = self._zoom != 1.0 or not self._pan.isNull()
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._emit_zoom()
        return changed

    def _clamp_pan(self):
        """The picture may move only as far as it still covers the visible area."""
        base = self._base_rect()
        view = QRectF(self.view_rect())
        w, h = base.width() * self._zoom, base.height() * self._zoom
        # the picture centre sits on the view centre at zero pan in every mode
        off = base.center() - view.center()
        limit_x = max(0.0, (w - view.width()) / 2.0)
        limit_y = max(0.0, (h - view.height()) / 2.0)
        x = max(-limit_x - off.x(), min(limit_x - off.x(), self._pan.x())) if limit_x > 0 else 0.0
        y = max(-limit_y - off.y(), min(limit_y - off.y(), self._pan.y())) if limit_y > 0 else 0.0
        self._pan = QPointF(x, y)

    def _emit_zoom(self):
        """mpv's video-pan is a fraction of the zoomed picture's size."""
        base = self._base_rect()
        z = self._zoom
        w, h = max(1.0, base.width() * z), max(1.0, base.height() * z)
        self.video.set_pan_enabled(z > 1.0001) if hasattr(self.video, "set_pan_enabled") else None
        self.zoom_changed.emit(z, self._pan.x() / w, self._pan.y() / h)

    # -- geometry
    def _layout(self):
        if self._kind == "fill" and self._native.width() > 0:
            target = self._base_rect().toAlignedRect()
        elif self._kind == "crop" and self.view_rect() != self.rect():
            target = self._base_rect().toAlignedRect()   # taller than the band; the region cuts it
        else:
            target = self.rect()
        if self.video.geometry() != target:   # a resize storm should not re-position an unchanged surface
            self.video.setGeometry(target)
        if self._zoom > 1.0:
            self._clamp_pan()
        self._apply_clip()

    def showEvent(self, event):
        super().showEvent(event)
        self._layout()
        self.video.show()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout()
        if self._zoom > 1.0:
            self._emit_zoom()

    def paintEvent(self, _):
        # crop mode: the bars above and below the band are black, like mpv's own letterbox
        if self._kind != "crop" or self.view_rect() == self.rect():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0))
        p.drawRoundedRect(QRectF(self.rect()), self._radius, self._radius)


class StageHolder(QWidget):
    """The area inside the stage frame that holds the empty state, the video and the audio stage.

    In the windowed mode of rounded themes its corners are cut to the frame's inner curve with a
    mask, so square children (the visualizer, the aurora, the welcome screen) never poke out past
    the frame. The mask is rebuilt only when the size or the radius changes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._radius = 0.0
        self._clip_size = None

    def set_corner_radius(self, radius):
        radius = max(0.0, float(radius))
        if radius != self._radius:
            self._radius = radius
            self._clip_size = None
            self._apply_clip()

    def corner_radius(self):
        return self._radius

    def _apply_clip(self):
        key = (self.width(), self.height(), self._radius)
        if key == self._clip_size:
            return
        self._clip_size = key
        region = rounded_region(self.rect(), self._radius)
        if region is None:
            self.clearMask()
        else:
            self.setMask(region)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_clip()


class StageFrame(QFrame):
    """The rounded frame around the picture; it glows while files are dragged over the window.

    It paints its own background and rim with antialiasing (style sheet corners are drawn with an
    aliased clip). The style sheet keeps a transparent 1 px border only so the frame's geometry -
    and therefore the picture's position - stays exactly as before."""

    def __init__(self):
        super().__init__()
        self.setObjectName("videoframe")
        self._square = False
        self.drag = Glide(0.0, self)
        self.drag.changed.connect(self.update)

    def set_drag(self, on):
        self.drag.spring(1.0 if on else 0.0, 0.30, 1.0)

    def set_square(self, square):
        """Square, borderless and edge to edge (full screen / cinema mode) or the themed frame."""
        square = bool(square)
        if square != self._square:
            self._square = square
            self.update()

    def inner_rect(self):
        """Where the holder sits (the area the video fills), in this frame's coordinates."""
        layout = self.layout()
        if layout is not None and layout.count():
            geo = layout.itemAt(0).geometry()
            if geo.isValid() and not geo.isEmpty():
                return geo
        return self.contentsRect()

    def inner_radius(self):
        """The holder's corner radius: the frame radius minus the inset, so both curves share
        one centre and the gap between them stays even all the way round."""
        if self._square:
            return 0.0
        # frame width (from the style sheet border) + layout margin; read from the live values so
        # it is right even before the layout has re-run (e.g. straight after leaving full screen)
        inset = self.contentsRect().left()
        layout = self.layout()
        if layout is not None:
            inset += layout.contentsMargins().left()
        return max(0.0, rpx("rvideo") - float(inset))

    def paintEvent(self, event):
        p = QPainter(self)
        stage = col("stage")
        if self._square:
            p.fillRect(self.rect(), stage)
        else:
            p.setRenderHint(QPainter.Antialiasing)
            radius = rpx("rvideo")
            outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)   # a 1 px line on the pixel grid
            p.setPen(QPen(col("line"), 1.0))
            p.setBrush(stage)
            p.drawRoundedRect(outer, max(0.0, radius - 0.5), max(0.0, radius - 0.5))
            # a soft inner rim along the holder's edge: it outlines the clipped picture corners
            inner_r = self.inner_radius()
            inner = QRectF(self.inner_rect()).adjusted(-0.5, -0.5, 0.5, 0.5)
            if inner.width() > 4 and inner.height() > 4:
                p.setPen(QPen(QColor(0, 0, 0, 120), 1.0))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(inner, inner_r + 0.5, inner_r + 0.5)
        k = clamp(self.drag.value)
        if k <= 0.01:
            return
        p.setRenderHint(QPainter.Antialiasing)
        radius = 0.0 if self._square else rpx("rvideo")
        p.setBrush(Qt.NoBrush)
        for width, alpha in ((7.0, 0.10), (4.5, 0.18), (2.2, 0.95)):
            p.setPen(QPen(col("accent", alpha * k), width))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5), radius, radius)


# ---------------------------------------------------------------- recent files
class RecentRow(QWidget):
    """One 'continue watching' entry: name, time left, and a thin progress line."""

    clicked = pyqtSignal(str)

    def __init__(self, path, title, fraction, note, parent=None):
        super().__init__(parent)
        self.path, self.title, self.fraction, self.note = path, title, fraction, note
        self.setFixedHeight(46)
        self.setCursor(Qt.PointingHandCursor)
        self.hover = Glide(0.0, self)
        self.hover.changed.connect(self.update)
        self.press = Glide(0.0, self)
        self.press.changed.connect(self.update)

    def enterEvent(self, event):
        self.hover.spring(1.0, *Spring.SNAP)

    def leaveEvent(self, event):
        self.hover.spring(0.0, 0.24, 1.0)
        self.press.spring(0.0, *Spring.SNAP)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.press.spring(1.0, *Spring.SNAP)

    def mouseReleaseEvent(self, event):
        self.press.spring(0.0, 0.22, 0.7)
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit(self.path)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        h = clamp(self.hover.value)
        squeeze = 1.2 * self.press.value
        rect = QRectF(self.rect()).adjusted(0.5 + squeeze, 1 + squeeze * 0.5, -0.5 - squeeze, -1 - squeeze * 0.5)
        radius = rpx("rbtn")
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, int(22 * h)))
        p.drawRoundedRect(rect, radius, radius)

        icon = QRectF(rect.left() + 12 + 2.0 * h, rect.center().y() - 10, 20, 20)
        paint_icon(p, "film", icon, STAGE_MUTED if h < 0.5 else col("accent"))
        note_font = ui_font(12, QFont.DemiBold)
        note_w = QFontMetrics(note_font).horizontalAdvance(self.note)
        p.setFont(note_font)
        p.setPen(STAGE_MUTED)
        p.drawText(QRectF(rect.right() - note_w - 14, rect.top(), note_w + 2, rect.height() - 4), Qt.AlignVCenter | Qt.AlignRight, self.note)

        left = icon.right() + 12 - 2.0 * h
        font = ui_font(13, QFont.DemiBold)
        p.setFont(font)
        p.setPen(STAGE_TEXT)
        room = int(rect.right() - note_w - 28 - left)
        p.drawText(
            QRectF(left, rect.top(), room, rect.height() - 4), Qt.AlignVCenter | Qt.AlignLeft,
            QFontMetrics(font).elidedText(self.title, Qt.ElideMiddle, room),
        )
        if self.fraction > 0:
            thick = 3.0 + 1.0 * h
            track = QRectF(left, rect.bottom() - 3 - thick, rect.right() - 14 - left, thick)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 36 + int(20 * h)))
            p.drawRoundedRect(track, thick / 2, thick / 2)
            p.setBrush(col("accent"))
            p.drawRoundedRect(QRectF(track.left(), track.top(), track.width() * clamp(self.fraction), thick), thick / 2, thick / 2)


# ---------------------------------------------------------------- welcome screen
class EmptyState(QWidget):
    """Shown before anything plays: a softly breathing emblem, two big buttons, recent media.

    The emblem is the only thing that moves while idle, so it is built to cost almost nothing:
    the big soft halo is rendered once into a pixmap (per theme colour and screen scale) and the
    ticker repaints only the small square around the rings and disc, about 30 times a second;
    the halo's slow breathing is quantised into a few steps so the big area is repainted only a
    few times a second. Nothing at all ticks while the screen is hidden, the window is minimised
    or animations are switched off."""

    open_files = pyqtSignal()
    open_folder = pyqtSignal()
    play_recent = pyqtSignal(str)
    # the "Continue Watching & Recent" home hub (see home.py)
    play_home = pyqtSignal(dict)
    clear_home = pyqtSignal()
    open_youtube = pyqtSignal()

    ART_W = 220
    MAX_RECENT = 3
    HALO_R = 226            # radius of the cached halo (the largest it is ever drawn: 170 + 16 + 36 ...)
    HALO_BASE = 170.0       # idle halo radius; breathes by +16 and swells by +36 while dragging
    RING_BOUND = 124        # rings and disc never leave this radius around the emblem centre
    STEPS = 8               # quantisation of the halo's breathing
    STILL_TIME = 0.0        # the pose shown while animations are off

    def __init__(self, parent=None):
        super().__init__(parent)
        self.seal = False
        self.drag = Glide(0.0, self)
        self.drag.changed.connect(self._refresh_art)
        self.intro = Glide(1.0, self)
        self.intro.changed.connect(self._intro_changed)
        self._rows = []
        self._recent_data = []
        self._tick_time = self.STILL_TIME
        self._level = self.STEPS // 2
        self._halo = None
        self._halo_key = None
        self._fade = None
        self._shown_once = False

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(0)
        root.addStretch(1)
        self.art = QWidget()
        self.art.setFixedSize(self.ART_W, 168)
        self.art.setAttribute(Qt.WA_TransparentForMouseEvents)
        root.addWidget(self.art, 0, Qt.AlignHCenter)

        # everything under the emblem lives in one container so it can fade in as a unit
        self.body = QWidget()
        self.body.setAttribute(Qt.WA_TranslucentBackground, True)
        body = QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.title = QLabel("Drop videos or audio here")
        self.title.setObjectName("stage_title")
        self.title.setAlignment(Qt.AlignCenter)
        self.sub = QLabel("or press Ctrl+O to choose files")
        self.sub.setObjectName("stage_sub")
        self.sub.setAlignment(Qt.AlignCenter)
        self.jp = QLabel("ここにメディアをドロップ")
        self.jp.setObjectName("stage_jp")
        self.jp.setAlignment(Qt.AlignCenter)
        self.jp.hide()
        body.addSpacing(4)
        body.addWidget(self.title)
        body.addSpacing(6)
        body.addWidget(self.sub)
        body.addWidget(self.jp)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        self.open_button = IconButton("folder", "Choose videos or audio files (Ctrl+O)", size=None, kind="primary", text="Open media")
        self.open_button.setFixedHeight(38)
        self.folder_button = IconButton("plus_folder", "Add every video or audio file in a folder (Ctrl+Shift+O)", size=None, kind="pill", text="Open folder")
        self.folder_button.setFixedHeight(38)
        self.open_button.setMinimumWidth(150)
        self.folder_button.setMinimumWidth(140)
        self.open_button.clicked.connect(self.open_files)
        self.folder_button.clicked.connect(self.open_folder)
        buttons.addStretch()
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.folder_button)
        buttons.addStretch()
        body.addSpacing(20)
        body.addLayout(buttons)

        self.recent = QWidget()
        self.recent.setFixedWidth(440)
        recent_box = QVBoxLayout(self.recent)
        recent_box.setContentsMargins(0, 0, 0, 0)
        recent_box.setSpacing(2)
        self.recent_head = QLabel("CONTINUE WATCHING")
        self.recent_head.setObjectName("stage_head")
        recent_box.addWidget(self.recent_head)
        recent_box.addSpacing(4)
        self.recent_box = recent_box
        body.addSpacing(22)
        body.addWidget(self.recent, 0, Qt.AlignHCenter)
        root.addWidget(self.body, 0)
        root.addStretch(2)
        self.recent.hide()

        # home hub: replaces the welcome while there is something to continue
        from .home import HomeHub
        self.hub = HomeHub(self)
        self.hub.hide()
        self.hub.open_item.connect(self.play_home)
        self.hub.clear_history.connect(self.clear_home)
        self.hub.open_media.connect(self.open_files)
        self.hub.open_youtube.connect(self.open_youtube)
        self._home = False
        self._root_layout = root

        self._ticker = Ticker(self._tick, fps=30)
        Motion.watch(self._motion_changed)

    # -- API
    def set_theme(self, seal):
        self.seal = bool(seal)
        self.jp.setVisible(self.seal)
        self._halo_key = None
        self.update()

    def set_home(self, items, thumbs=None):
        """Show the home hub (items) or the plain welcome (no items)."""
        home = bool(items)
        if home:
            self.hub.set_items(items, thumbs)
        if home == self._home:
            return
        self._home = home
        self.art.setVisible(not home)
        self.body.setVisible(not home)
        self.hub.setVisible(home)
        if home:
            self._ticker.stop()             # the breathing emblem is gone: nothing ticks
            self.hub.setGeometry(self.rect())
        elif self.isVisible() and Motion.enabled:
            self._ticker.start()
        self.update()

    def home_mode(self):
        return self._home

    def set_drag(self, on):
        self.drag.spring(1.0 if on else 0.0, 0.32, 0.82)
        self.title.setText("Release to play" if on else "Drop videos or audio here")

    def set_recent(self, items):
        """items: dicts with path, title, fraction (0..1) and remaining (ms)."""
        self._recent_data = list(items)[: self.MAX_RECENT]
        for row in self._rows:
            self.recent_box.removeWidget(row)
            row.deleteLater()
        self._rows = []
        for item in self._recent_data:
            note = "%s left" % format_time(item["remaining"]) if item.get("remaining") else ""
            row = RecentRow(item["path"], item["title"], item.get("fraction", 0.0), note)
            row.clicked.connect(self.play_recent)
            self.recent_box.addWidget(row)
            self._rows.append(row)
        self._fit()

    # -- layout: show only as many rows as the stage has room for
    def _fit(self):
        height = self.height()
        self.art.setFixedSize(self.ART_W, 168 if height >= 470 else 128)
        room = height - 40 - self.art.height() - 4 - 32 - 6 - 20 - 20 - 38 - 22 - 26
        if self.seal:
            room -= 26
        fit = int(max(0, min(len(self._rows), room // 48)))
        for i, row in enumerate(self._rows):
            row.setVisible(i < fit)
        self.recent.setVisible(fit > 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()
        if self._home:
            self.hub.setGeometry(self.rect())

    # -- life cycle: tick only while this screen is really on show
    def showEvent(self, event):
        super().showEvent(event)
        if Motion.enabled and not self._home:
            self._begin_intro()
            self._ticker.start()

    def hideEvent(self, event):
        self._ticker.stop()
        self._end_intro()
        super().hideEvent(event)

    def _motion_changed(self, enabled):
        if enabled and self.isVisible():
            self._ticker.start()
        else:
            self._ticker.stop()
            self._end_intro()
            self._tick_time = self.STILL_TIME
            self._level = self.STEPS // 2
            self.update()

    def _begin_intro(self):
        """Emblem and text rise in softly the moment the screen appears."""
        if self._fade is None:
            self._fade = QGraphicsOpacityEffect(self.body)
            self.body.setGraphicsEffect(self._fade)
        self._fade.setOpacity(0.0)
        self.intro.set(0.0)
        self.intro.spring(1.0, 0.55, 0.82)

    def _end_intro(self):
        self.intro.stop()
        if self._fade is not None:
            self.body.setGraphicsEffect(None)   # the effect is deleted with it
            self._fade = None
        self.intro.set(1.0)

    def _intro_changed(self, value):
        if self._fade is not None:
            if value >= 0.999 and not self.intro.animating():
                self.body.setGraphicsEffect(None)
                self._fade = None
            else:
                self._fade.setOpacity(clamp((value - 0.2) / 0.8))
        self._refresh_art()

    def _tick(self, now, _dt):
        if not (self.isVisible() and Motion.enabled) or self._home:
            return False
        self._tick_time = now
        window = self.window()
        if window is not None and window.isMinimized():
            return True   # keep the clock phase, draw nothing
        level = int(round((0.5 + 0.5 * math.sin(now * 1.6)) * self.STEPS))
        if level != self._level:
            self._level = level
            self.update(self._area(self.HALO_R + 2))   # the soft halo moved a step: repaint all of it
        else:
            self.update(self._area(self.RING_BOUND))     # just the rings and the disc
        return True

    def _area(self, radius):
        c = self.art.geometry().center()
        return QRect(c.x() - radius, c.y() - radius, 2 * radius + 1, 2 * radius + 1)

    def _refresh_art(self, *_):
        self.update(self._area(self.HALO_R + 2))

    # -- painting
    def _halo_pixmap(self):
        """The soft glow, rendered once per theme colour and screen scale."""
        dpr = self.devicePixelRatioF()
        key = (C["accent"], round(dpr, 3))
        if key != self._halo_key or self._halo is None:
            size = int(math.ceil(2 * self.HALO_R * dpr))
            pixmap = QPixmap(size, size)
            pixmap.setDevicePixelRatio(dpr)
            pixmap.fill(Qt.transparent)
            q = QPainter(pixmap)
            q.setRenderHint(QPainter.Antialiasing)
            centre = QPointF(size / dpr / 2.0, size / dpr / 2.0)
            gradient = QRadialGradient(centre, self.HALO_R)
            gradient.setColorAt(0.0, col("accent", 1.0))
            gradient.setColorAt(1.0, col("accent", 0.0))
            q.setPen(Qt.NoPen)
            q.setBrush(gradient)
            q.drawEllipse(centre, self.HALO_R, self.HALO_R)
            q.end()
            self._halo, self._halo_key = pixmap, key
        return self._halo

    def paintEvent(self, event):
        if self._home:
            return       # the hub paints its own cards over the stage
        c = QPointF(self.art.geometry().center())
        dirty = event.rect()
        if not dirty.intersects(self._area(self.HALO_R + 2)):
            return   # a button or a row repainted somewhere else: nothing of the emblem is involved

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        now = self._tick_time
        k = self.drag.value
        appear = clamp(self.intro.value)
        breathe = 0.5 + 0.5 * math.sin(now * 1.6)
        grow = lerp(0.88, 1.0, appear) + max(0.0, self.intro.value - 1.0)   # the emblem settles in with a hint of overshoot

        # the halo: cached, scaled to its current breathing size
        halo_r = (self.HALO_BASE + 16.0 * (self._level / float(self.STEPS)) + 36.0 * k) * grow
        p.setOpacity(clamp((0.20 + 0.16 * k) * appear))
        halo = self._halo_pixmap()
        p.drawPixmap(QRectF(c.x() - halo_r, c.y() - halo_r, 2 * halo_r, 2 * halo_r), halo, QRectF(halo.rect()))
        p.setOpacity(1.0)

        if not dirty.intersects(self._area(self.RING_BOUND)):
            return

        if Motion.enabled:
            for i in range(2):
                phase = ((now / 3.6) + i * 0.5) % 1.0
                radius = lerp(46.0, 106.0, ease_out(phase)) * (1.0 + 0.1 * k) * grow
                alpha = (1.0 - phase) ** 1.6 * (0.34 + 0.34 * k) * appear
                p.setPen(QPen(col("accent", alpha), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(c, radius, radius)
        else:
            p.setPen(QPen(col("accent", 0.22), 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(c, 70.0 * (1.0 + 0.1 * k), 70.0 * (1.0 + 0.1 * k))

        radius = 44.0 * (1.0 + 0.03 * breathe + 0.09 * k) * grow
        p.setPen(Qt.NoPen)
        p.setBrush(col("accent", (0.16 + 0.12 * k) * appear))
        p.drawEllipse(c, radius, radius)
        p.setPen(QPen(col("accent", 0.92 * appear), 2.2))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(c, radius, radius)

        p.setOpacity(appear)
        if self.seal:
            side = 58.0 * (1.0 + 0.09 * k) * grow
            rect = QRectF(c.x() - side / 2, c.y() - side / 2, side, side)
            p.setPen(Qt.NoPen)
            p.setBrush(col("accent"))
            p.drawRoundedRect(rect, 4, 4)
            p.setPen(QPen(col("ink", 0.5), 1.2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rect.adjusted(4, 4, -4, -4), 2, 2)
            p.setPen(col("ink"))
            p.setFont(ui_font(int(32 * (1.0 + 0.09 * k) * grow), QFont.Bold, brand=True))
            p.drawText(rect, Qt.AlignCenter, "光")
        else:
            size = 34.0 * (1.0 + 0.1 * k) * grow
            paint_icon(p, "plus" if k > 0.5 else "play", QRectF(c.x() - size / 2 + (0 if k > 0.5 else 2), c.y() - size / 2, size, size), col("accent"))