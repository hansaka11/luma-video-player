"""10-Band ISO Graphic Equalizer, DSP effects, and live frequency curve for Luma Player."""

import json
import math

from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .motion import Glide, Motion, Spring, Ticker, clamp, damp, lerp

EQ_BANDS = [
    (32, "32"),
    (64, "64"),
    (125, "125"),
    (250, "250"),
    (500, "500"),
    (1000, "1K"),
    (2000, "2K"),
    (4000, "4K"),
    (8000, "8K"),
    (16000, "16K"),
]

NIGHT_PRESET = "Night Mode (Dialogue Boost)"

BUILTIN_PRESETS = {
    "Flat": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    "Bass Boost": [7.5, 6.0, 4.0, 1.5, 0.0, 0.0, 0.0, 0.5, 1.0, 1.5],
    "Super Bass & Clarity": [8.5, 6.5, 3.0, -1.0, -1.5, 0.5, 2.5, 4.5, 5.5, 6.0],
    "Vocal / Podcast": [-3.0, -2.0, -0.5, 2.0, 4.5, 5.0, 3.5, 1.5, -0.5, -1.5],
    "Pop": [-1.5, 1.5, 3.5, 4.0, 2.0, -0.5, -1.5, 1.5, 3.0, 4.0],
    "Rock": [5.0, 3.5, 1.5, -1.5, -2.5, 0.5, 3.0, 4.5, 5.5, 6.0],
    "Electronic / EDM": [6.5, 5.0, 1.5, -1.0, -2.0, 1.0, 2.5, 4.5, 6.0, 6.5],
    "Classical": [4.0, 3.0, 2.0, 0.5, -1.0, -1.0, 0.5, 2.5, 3.5, 4.5],
    "Jazz": [3.5, 2.5, 1.0, 2.0, -1.5, -1.5, 0.5, 2.0, 3.5, 4.0],
    "Cinema / Movie": [6.0, 4.5, 2.0, -1.0, 0.5, 2.5, 3.5, 2.0, 3.5, 4.5],
    # late-night films: the 60-170 Hz boom (explosions, score) comes down, the 1-4 kHz speech
    # band comes up, so dialogue is clear at a volume that will not wake the house
    NIGHT_PRESET: [-3.0, -6.0, -5.0, -1.5, 0.5, 3.0, 4.5, 3.5, 0.5, -1.0],
}


def build_mpv_af(state):
    """EQ state dictionary එක libmpv lavfi audio filter string එකක් බවට පත් කරයි."""
    if not state or not state.get("enabled", True):
        return ""

    filters = []
    preamp = float(state.get("preamp", 0.0))
    if abs(preamp) >= 0.05:
        filters.append(f"volume=volume={preamp:.1f}dB")

    gains = state.get("gains", [0.0] * len(EQ_BANDS))
    for (freq, _), gain in zip(EQ_BANDS, gains):
        g = float(gain)
        if abs(g) >= 0.05:
            filters.append(f"equalizer=f={freq}:t=q:w=1.41:g={g:.1f}")

    width = float(state.get("stereo_width", 1.0))
    if width > 1.01:
        filters.append(f"extrastereo=m={width:.2f}")

    if state.get("compressor", False):
        filters.append(
            "acompressor=threshold=-18dB:ratio=3.2:attack=20:release=250:makeup=2dB"
        )

    if not filters:
        return ""
    return "lavfi=[" + ",".join(filters) + "]"


class DoubleClickSlider(QSlider):
    """Double-click කළ විට 0 (default) අගයට reset වන custom slider."""

    def __init__(self, orientation=Qt.Vertical, default_val=0, parent=None):
        super().__init__(orientation, parent)
        self._default_val = default_val

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.setValue(self._default_val)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class EQCurveWidget(QWidget):
    """Live frequency-response graph of the 10 band gains.

    The curve glides to new settings instead of jumping (dragging a slider, picking a preset,
    switching the EQ off), the node under the pointer lights up with a small read-out, the band
    being dragged glows, and a preset change sends a quick wave of pulses along the nodes.
    The card, grid and labels never change, so they are drawn once into a pixmap."""

    PAD_X = 26.0
    PAD_Y = 14.0
    FOLLOW_RATE = 22.0   # 1/s: the curve closes ~60 % of the gap to its target in 45 ms

    def __init__(self, parent=None):
        super().__init__(parent)
        count = len(EQ_BANDS)
        self.gains = [0.0] * count        # where the curve is heading
        self._shown = [0.0] * count       # what is drawn right now
        self.accent_color = QColor("#FFB300")
        self.enabled = True
        self.setMinimumHeight(105)
        self.setMaximumHeight(125)
        self.setMouseTracking(True)

        self._power = Glide(1.0, self)                       # 1 = EQ on, 0 = bypassed (flat and grey)
        self._hover = [Glide(0.0, self) for _ in range(count)]
        self._focus = [Glide(0.0, self) for _ in range(count)]   # 1 while its slider is held
        self._pulse = [Glide(0.0, self) for _ in range(count)]   # 1 -> 0 ring after a change
        for glide in [self._power] + self._hover + self._focus + self._pulse:
            glide.changed.connect(self._glide_changed)
        self._hover_index = -1
        self._ticker = Ticker(self._step)

        self._static = None
        self._static_key = None
        self._label_font = QFont("Segoe UI", 7)
        self._tip_font = QFont("Segoe UI", 8, QFont.DemiBold)

    # -- data
    def set_data(self, gains, accent_color=None, enabled=True):
        self.gains = [float(g) for g in gains]
        if accent_color is not None:
            self.accent_color = QColor(accent_color)
        enabled = bool(enabled)
        if self.isVisible() and Motion.enabled:
            if enabled != self.enabled:
                self._power.spring(1.0 if enabled else 0.0, 0.32, 1.0)
        else:
            self._power.set(1.0 if enabled else 0.0)
        self.enabled = enabled
        if self.isVisible() and Motion.enabled:
            self._ticker.start()
        else:
            self._shown = list(self.gains)
            self.update()

    def set_focus(self, index, on):
        """The slider of band `index` is held (on) or released (off): its node glows."""
        if 0 <= index < len(self._focus):
            self._focus[index].spring(1.0 if on else 0.0, *Spring.SNAP)

    def pulse(self, index):
        if Motion.enabled and 0 <= index < len(self._pulse):
            try:
                self._pulse[index].set(1.0)
                self._pulse[index].to(0.0, 620)
            except RuntimeError:   # the window was closed while a wave was still queued
                pass

    def pulse_wave(self):
        """A pulse running left to right along every node (a preset was loaded)."""
        if not (Motion.enabled and self.isVisible()):
            return
        for i in range(len(self._pulse)):
            QTimer.singleShot(24 * i, lambda i=i: self.pulse(i))

    # -- animation
    def _glide_changed(self, _value):
        self.update()

    def _step(self, _now, dt):
        moving = False
        for i, target in enumerate(self.gains):
            value = damp(self._shown[i], target, self.FOLLOW_RATE, min(dt, 0.1))
            if abs(value - target) < 0.004:
                value = target
            else:
                moving = True
            self._shown[i] = value
        self.update()
        return moving

    def showEvent(self, event):
        super().showEvent(event)
        self._shown = list(self.gains)          # opening the window never replays old motion
        self._power.set(1.0 if self.enabled else 0.0)

    def hideEvent(self, event):
        self._ticker.stop()
        super().hideEvent(event)

    # -- pointer
    def _band_at(self, x):
        count = len(self.gains)
        plot_w = max(10.0, self.width() - self.PAD_X * 2.0)
        gap = plot_w / float(max(1, count - 1))
        index = int(round((x - self.PAD_X) / gap))
        if 0 <= index < count and abs(self.PAD_X + index * gap - x) <= gap * 0.5:
            return index
        return -1

    def mouseMoveEvent(self, event):
        index = self._band_at(event.x())
        if index != self._hover_index:
            self._hover_index = index
            for i, glide in enumerate(self._hover):
                glide.spring(1.0 if i == index else 0.0, *Spring.SNAP)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover_index != -1:
            self._hover_index = -1
            for glide in self._hover:
                glide.spring(0.0, 0.24, 1.0)
        super().leaveEvent(event)

    # -- painting
    def _static_layer(self):
        w, h = self.width(), self.height()
        dpr = self.devicePixelRatioF()
        key = (w, h, round(dpr, 3))
        if key == self._static_key and self._static is not None:
            return self._static
        pixmap = QPixmap(int(math.ceil(w * dpr)), int(math.ceil(h * dpr)))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.transparent)
        p = QPainter(pixmap)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        p.setBrush(QColor("#0B0C0F"))
        p.setPen(QPen(QColor("#22252E"), 1.0))
        p.drawRoundedRect(rect, 10.0, 10.0)

        plot_h = max(10.0, h - self.PAD_Y * 2.0)
        mid_y = self.PAD_Y + plot_h / 2.0
        p.setFont(self._label_font)
        for db in (-12, -6, 0, 6, 12):   # grid lines
            y = mid_y - (db / 12.0) * (plot_h / 2.0)
            if db == 0:
                p.setPen(QPen(QColor("#343846"), 1.2, Qt.DashLine))
            else:
                p.setPen(QPen(QColor("#1A1C23"), 1.0))
            p.drawLine(QPointF(self.PAD_X, y), QPointF(w - self.PAD_X, y))
            p.setPen(QColor("#6E7485"))
            label = "%+d" % db if db != 0 else "0dB"
            p.drawText(QRectF(2, y - 7, self.PAD_X - 5, 14), Qt.AlignRight | Qt.AlignVCenter, label)
        p.end()
        self._static, self._static_key = pixmap, key
        return pixmap

    @staticmethod
    def _band_text(index, gain):
        freq = EQ_BANDS[index][0]
        name = "%d Hz" % freq if freq < 1000 else "%g kHz" % (freq / 1000.0)
        return "%s   %+.1f dB" % (name, gain) if abs(gain) >= 0.05 else "%s   0 dB" % name

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        w, h = float(self.width()), float(self.height())
        p.drawPixmap(0, 0, self._static_layer())

        pad_x, pad_y = self.PAD_X, self.PAD_Y
        plot_w = max(10.0, w - pad_x * 2.0)
        plot_h = max(10.0, h - pad_y * 2.0)
        mid_y = pad_y + plot_h / 2.0
        power = clamp(self._power.value, 0.0, 1.0)

        count = len(self._shown)
        points = []
        for i, g in enumerate(self._shown):
            x = pad_x + (i / float(max(1, count - 1))) * plot_w
            y = mid_y - (max(-12.0, min(12.0, g)) * power / 12.0) * (plot_h / 2.0)
            points.append(QPointF(x, y))
        if len(points) < 2:
            return

        accent = QColor(self.accent_color)
        grey = QColor("#5E6472")
        active_col = QColor(
            int(lerp(grey.red(), accent.red(), power)),
            int(lerp(grey.green(), accent.green(), power)),
            int(lerp(grey.blue(), accent.blue(), power)),
        )

        # a guide line under the hovered node
        for i, glide in enumerate(self._hover):
            k = clamp(glide.value)
            if k > 0.01:
                guide = QColor(active_col)
                guide.setAlpha(int(70 * k))
                p.setPen(QPen(guide, 1.0))
                p.drawLine(QPointF(points[i].x(), pad_y - 4), QPointF(points[i].x(), h - pad_y + 4))

        path = QPainterPath(points[0])
        for a, b in zip(points, points[1:]):
            mid_x = (a.x() + b.x()) / 2.0
            path.cubicTo(QPointF(mid_x, a.y()), QPointF(mid_x, b.y()), b)

        fill_path = QPainterPath(path)
        fill_path.lineTo(QPointF(points[-1].x(), mid_y))
        fill_path.lineTo(QPointF(points[0].x(), mid_y))
        fill_path.closeSubpath()
        gradient = QLinearGradient(QPointF(0, pad_y), QPointF(0, h - pad_y))
        edge = QColor(active_col)
        edge.setAlpha(int(lerp(25, 75, power)))
        centre = QColor(active_col)
        centre.setAlpha(12)
        gradient.setColorAt(0.0, edge)
        gradient.setColorAt(0.5, centre)
        gradient.setColorAt(1.0, edge)
        p.fillPath(fill_path, gradient)

        p.setPen(QPen(active_col, 2.4, Qt.SolidLine, Qt.RoundCap))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)

        # nodes: they swell under the pointer and glow while their slider is held
        for i, pt in enumerate(points):
            hover = clamp(self._hover[i].value)
            focus = clamp(self._focus[i].value)
            pulse = clamp(self._pulse[i].value)
            radius = 3.6 + 1.5 * hover + 1.6 * focus
            if focus > 0.01:
                halo = QColor(active_col)
                halo.setAlpha(int(60 * focus))
                p.setPen(Qt.NoPen)
                p.setBrush(halo)
                p.drawEllipse(pt, radius + 6.0 * focus, radius + 6.0 * focus)
            if pulse > 0.01:
                ring = QColor(active_col)
                ring.setAlpha(int(150 * pulse))
                p.setPen(QPen(ring, 1.5))
                p.setBrush(Qt.NoBrush)
                reach = radius + 3.0 + 11.0 * (1.0 - pulse)
                p.drawEllipse(pt, reach, reach)
            p.setPen(QPen(QColor("#0B0C0F"), 1.5))
            p.setBrush(active_col)
            p.drawEllipse(pt, radius, radius)

        # read-out of the hovered band
        for i, glide in enumerate(self._hover):
            k = clamp(glide.value)
            if k <= 0.02:
                continue
            text = self._band_text(i, self.gains[i] if self.enabled else 0.0)
            p.setFont(self._tip_font)
            width = p.fontMetrics().horizontalAdvance(text) + 16.0
            box = QRectF(0, 0, width, 20.0)
            top = points[i].y() - 30.0 - 4.0 * (1.0 - k)
            if top < 3.0:
                top = points[i].y() + 12.0 + 4.0 * (1.0 - k)
            box.moveTo(max(3.0, min(w - width - 3.0, points[i].x() - width / 2.0)), top)
            p.setOpacity(k)
            p.setPen(QPen(QColor("#2D313F"), 1.0))
            p.setBrush(QColor("#171922"))
            p.drawRoundedRect(box, 6.0, 6.0)
            p.setPen(QColor("#F2F4F8"))
            p.drawText(box, Qt.AlignCenter, text)
            p.setOpacity(1.0)


class AudioEqualizerDialog(QDialog):
    """Luma Player සඳහා 10-Band Graphic Equalizer + Pro DSP Window."""

    settingsChanged = pyqtSignal(dict)

    THEMES = {
        "amber": QColor("#FFB300"),
        "japanese_red": QColor("#E60012"),
    }

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.accent_color = QColor("#FFB300")
        self._updating_ui = False

        # Slider drags report many values per second. The labels and the curve follow every one
        # of them, but the audio filter (which makes mpv rebuild its filter graph) and the saved
        # settings are updated at most ~16 times a second, and always with the final value.
        self._pending_state = None
        self._emit_timer = QTimer(self)
        self._emit_timer.setSingleShot(True)
        self._emit_timer.setInterval(60)
        self._emit_timer.timeout.connect(self._emit_timer_fired)
        self._fade = Glide(1.0, self)
        self._fade.changed.connect(self._apply_fade)

        self.setWindowTitle("Luma Audio Equalizer & DSP")
        self.setMinimumSize(720, 480)
        self.resize(760, 500)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)

        self._custom_presets = self._load_custom_presets()
        self._build_ui()
        self._load_state()
        self._apply_styles()

    def _load_custom_presets(self):
        raw = self.settings.value("eq/custom_presets", "{}")
        try:
            data = json.loads(str(raw))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {}

    def _save_custom_presets(self):
        self.settings.setValue("eq/custom_presets", json.dumps(self._custom_presets))

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(14)

        # ---- Top Header Bar
        header = QHBoxLayout()
        header.setSpacing(10)

        self.power_btn = QPushButton("EQ ON")
        self.power_btn.setCheckable(True)
        self.power_btn.setChecked(True)
        self.power_btn.setFixedHeight(32)
        self.power_btn.setMinimumWidth(84)
        self.power_btn.toggled.connect(self._on_power_toggled)
        header.addWidget(self.power_btn)

        title_lbl = QLabel("10-Band Graphic Equalizer")
        title_lbl.setFont(QFont("Segoe UI", 12, QFont.Bold))
        title_lbl.setStyleSheet("color: #F4F5F8;")
        header.addWidget(title_lbl)

        header.addStretch()

        preset_lbl = QLabel("Preset:")
        preset_lbl.setStyleSheet("color: #9AA0B2; font-size: 12px;")
        header.addWidget(preset_lbl)

        self.preset_combo = QComboBox()
        self.preset_combo.setMinimumWidth(175)
        self.preset_combo.setFixedHeight(32)
        self._populate_presets()
        self.preset_combo.currentTextChanged.connect(self._on_preset_selected)
        header.addWidget(self.preset_combo)

        self.save_preset_btn = QPushButton("+ Save")
        self.save_preset_btn.setFixedHeight(32)
        self.save_preset_btn.setToolTip("Save current EQ curve as a custom preset")
        self.save_preset_btn.clicked.connect(self._save_new_preset)
        header.addWidget(self.save_preset_btn)

        self.del_preset_btn = QPushButton("Delete")
        self.del_preset_btn.setFixedHeight(32)
        self.del_preset_btn.setToolTip("Delete selected custom preset")
        self.del_preset_btn.clicked.connect(self._delete_custom_preset)
        header.addWidget(self.del_preset_btn)

        self.reset_btn = QPushButton("Reset")
        self.reset_btn.setFixedHeight(32)
        self.reset_btn.setToolTip("Reset all bands & DSP to flat (0 dB)")
        self.reset_btn.clicked.connect(self.reset_all)
        header.addWidget(self.reset_btn)

        root.addLayout(header)

        # ---- Live Frequency Curve Preview
        self.curve_widget = EQCurveWidget(self)
        root.addWidget(self.curve_widget)

        # ---- Sliders Area (Preamp + Separator + 10 Bands)
        sliders_card = QFrame()
        sliders_card.setObjectName("SlidersCard")
        sliders_layout = QHBoxLayout(sliders_card)
        sliders_layout.setContentsMargins(16, 14, 16, 14)
        sliders_layout.setSpacing(8)

        # Preamp Column
        preamp_col = QVBoxLayout()
        preamp_col.setSpacing(6)
        self.preamp_val_lbl = QLabel("0.0")
        self.preamp_val_lbl.setAlignment(Qt.AlignCenter)
        self.preamp_val_lbl.setStyleSheet("color: #D2D6E2; font-size: 11px; font-weight: 600;")

        self.preamp_slider = DoubleClickSlider(Qt.Vertical, default_val=0)
        self.preamp_slider.setRange(-120, 120)
        self.preamp_slider.setValue(0)
        self.preamp_slider.setFixedWidth(34)
        self.preamp_slider.setToolTip("Preamp Gain (-12 dB to +12 dB) · Double-click to reset")
        self.preamp_slider.valueChanged.connect(self._on_control_changed)
        # (the preamp has no node on the curve, so it only needs the throttled update)

        preamp_name = QLabel("PRE")
        preamp_name.setAlignment(Qt.AlignCenter)
        preamp_name.setStyleSheet("color: #8F95A8; font-size: 11px; font-weight: bold;")

        preamp_col.addWidget(self.preamp_val_lbl)
        preamp_col.addWidget(self.preamp_slider, 1, Qt.AlignHCenter)
        preamp_col.addWidget(preamp_name)
        sliders_layout.addLayout(preamp_col)

        # Vertical Divider
        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setStyleSheet("color: #262A35;")
        sliders_layout.addWidget(sep)

        # 10 Frequency Band Columns
        self.band_sliders = []
        self.band_val_labels = []
        for index, (freq, label_text) in enumerate(EQ_BANDS):
            col = QVBoxLayout()
            col.setSpacing(6)

            val_lbl = QLabel("0.0")
            val_lbl.setAlignment(Qt.AlignCenter)
            val_lbl.setStyleSheet("color: #D2D6E2; font-size: 11px; font-weight: 600;")

            slider = DoubleClickSlider(Qt.Vertical, default_val=0)
            slider.setRange(-120, 120)
            slider.setValue(0)
            slider.setFixedWidth(34)
            slider.setToolTip(f"{freq} Hz · Double-click to reset to 0 dB")
            slider.valueChanged.connect(lambda value, i=index: self._on_band_changed(value, i))
            slider.sliderPressed.connect(lambda i=index: self.curve_widget.set_focus(i, True))
            slider.sliderReleased.connect(lambda i=index: self.curve_widget.set_focus(i, False))

            freq_lbl = QLabel(label_text)
            freq_lbl.setAlignment(Qt.AlignCenter)
            freq_lbl.setStyleSheet("color: #8F95A8; font-size: 11px; font-weight: 600;")

            col.addWidget(val_lbl)
            col.addWidget(slider, 1, Qt.AlignHCenter)
            col.addWidget(freq_lbl)

            sliders_layout.addLayout(col, 1)
            self.band_sliders.append(slider)
            self.band_val_labels.append(val_lbl)

        root.addWidget(sliders_card, 1)

        # ---- Bottom DSP Controls Bar (Stereo Width & Night Mode Compressor)
        dsp_card = QFrame()
        dsp_card.setObjectName("DspCard")
        dsp_layout = QHBoxLayout(dsp_card)
        dsp_layout.setContentsMargins(16, 10, 16, 10)
        dsp_layout.setSpacing(14)

        stereo_lbl = QLabel("Spatial / Stereo Width:")
        stereo_lbl.setStyleSheet("color: #C7CCD8; font-size: 12px; font-weight: 600;")
        dsp_layout.addWidget(stereo_lbl)

        self.stereo_slider = DoubleClickSlider(Qt.Horizontal, default_val=100)
        self.stereo_slider.setRange(100, 220)
        self.stereo_slider.setValue(100)
        self.stereo_slider.setFixedWidth(150)
        self.stereo_slider.setToolTip("Expand stereo soundstage (1.0x – 2.2x) · Double-click to reset")
        self.stereo_slider.valueChanged.connect(self._on_control_changed)
        dsp_layout.addWidget(self.stereo_slider)

        self.stereo_val_lbl = QLabel("1.00x")
        self.stereo_val_lbl.setFixedWidth(42)
        self.stereo_val_lbl.setStyleSheet("color: #9AA0B2; font-size: 12px;")
        dsp_layout.addWidget(self.stereo_val_lbl)

        dsp_layout.addStretch()

        self.comp_btn = QPushButton("Night Mode (Compressor): OFF")
        self.comp_btn.setCheckable(True)
        self.comp_btn.setFixedHeight(30)
        self.comp_btn.setToolTip("Evens out loud explosions and boosts quiet vocals/dialogues")
        self.comp_btn.toggled.connect(self._on_comp_toggled)
        dsp_layout.addWidget(self.comp_btn)

        hint_lbl = QLabel("Tip: Double-click any slider to reset")
        hint_lbl.setStyleSheet("color: #6B7182; font-size: 11px;")
        dsp_layout.addWidget(hint_lbl)

        root.addWidget(dsp_card)

    def _populate_presets(self):
        self._updating_ui = True
        current = self.preset_combo.currentText()
        self.preset_combo.clear()
        self.preset_combo.addItem("Custom")
        for name in BUILTIN_PRESETS:
            self.preset_combo.addItem(name)
        for name in sorted(self._custom_presets.keys()):
            if name not in BUILTIN_PRESETS and name != "Custom":
                self.preset_combo.addItem(name)
        idx = self.preset_combo.findText(current)
        if idx >= 0:
            self.preset_combo.setCurrentIndex(idx)
        self._updating_ui = False

    def set_theme_accent(self, color_or_name):
        if isinstance(color_or_name, QColor):
            self.accent_color = color_or_name
        elif str(color_or_name).lower() in self.THEMES:
            self.accent_color = self.THEMES[str(color_or_name).lower()]
        else:
            self.accent_color = QColor(str(color_or_name))
        self._apply_styles()
        self.curve_widget.set_data(
            self._current_gains(), self.accent_color, self.power_btn.isChecked()
        )

    def _apply_styles(self):
        hex_col = self.accent_color.name()
        hover_col = self.accent_color.lighter(115).name()
        self.setStyleSheet(
            f"""
            QDialog {{
                background-color: #111216;
                color: #F2F4F8;
            }}
            QFrame#SlidersCard, QFrame#DspCard {{
                background-color: #16181F;
                border: 1px solid #242731;
                border-radius: 10px;
            }}
            QPushButton {{
                background-color: #1E212B;
                color: #E2E5EE;
                border: 1px solid #2D313F;
                border-radius: 7px;
                padding: 4px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: #272B38;
                border-color: #3C4254;
            }}
            QPushButton:checked {{
                background-color: {hex_col};
                color: #0D0E12;
                border-color: {hex_col};
                font-weight: bold;
            }}
            QPushButton:checked:hover {{
                background-color: {hover_col};
            }}
            QComboBox {{
                background-color: #1E212B;
                color: #F2F4F8;
                border: 1px solid #2D313F;
                border-radius: 7px;
                padding: 4px 10px;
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
                border: 1px solid #2D313F;
            }}
            QSlider::groove:vertical {{
                background: #232632;
                width: 6px;
                border-radius: 3px;
            }}
            QSlider::sub-page:vertical {{
                background: #232632;
                border-radius: 3px;
            }}
            QSlider::add-page:vertical {{
                background: {hex_col};
                border-radius: 3px;
            }}
            QSlider::handle:vertical {{
                background: #F5F6FA;
                border: 2px solid {hex_col};
                height: 14px;
                width: 14px;
                margin: 0 -5px;
                border-radius: 8px;
            }}
            QSlider::handle:vertical:hover {{
                background: {hex_col};
            }}
            QSlider::groove:horizontal {{
                background: #232632;
                height: 6px;
                border-radius: 3px;
            }}
            QSlider::sub-page:horizontal {{
                background: {hex_col};
                border-radius: 3px;
            }}
            QSlider::handle:horizontal {{
                background: #F5F6FA;
                border: 2px solid {hex_col};
                width: 14px;
                height: 14px;
                margin: -5px 0;
                border-radius: 8px;
            }}
            """
        )

    def _current_gains(self):
        return [round(s.value() / 10.0, 1) for s in self.band_sliders]

    def get_state(self):
        return {
            "enabled": self.power_btn.isChecked(),
            "preset": self.preset_combo.currentText(),
            "preamp": round(self.preamp_slider.value() / 10.0, 1),
            "gains": self._current_gains(),
            "stereo_width": round(self.stereo_slider.value() / 100.0, 2),
            "compressor": self.comp_btn.isChecked(),
        }

    def _save_state(self):
        state = self.get_state()
        self.settings.setValue("eq/enabled", state["enabled"])
        self.settings.setValue("eq/preset", state["preset"])
        self.settings.setValue("eq/preamp", state["preamp"])
        self.settings.setValue("eq/gains", json.dumps(state["gains"]))
        self.settings.setValue("eq/stereo_width", state["stereo_width"])
        self.settings.setValue("eq/compressor", state["compressor"])

    def _load_state(self):
        self._updating_ui = True
        enabled = str(self.settings.value("eq/enabled", "true")).lower() in ("1", "true", "yes")
        self.power_btn.setChecked(enabled)
        self.power_btn.setText("EQ ON" if enabled else "BYPASSED")

        try:
            preamp = float(self.settings.value("eq/preamp", 0.0))
        except (TypeError, ValueError):
            preamp = 0.0
        self.preamp_slider.setValue(int(round(max(-12.0, min(12.0, preamp)) * 10)))

        try:
            gains = json.loads(str(self.settings.value("eq/gains", "[]")))
        except Exception:
            gains = []
        if not isinstance(gains, list) or len(gains) != len(EQ_BANDS):
            gains = [0.0] * len(EQ_BANDS)

        for slider, val_lbl, g in zip(self.band_sliders, self.band_val_labels, gains):
            clamped = max(-12.0, min(12.0, float(g)))
            slider.setValue(int(round(clamped * 10)))
            val_lbl.setText(f"{clamped:+.1f}" if abs(clamped) >= 0.05 else "0.0")

        try:
            width = float(self.settings.value("eq/stereo_width", 1.0))
        except (TypeError, ValueError):
            width = 1.0
        self.stereo_slider.setValue(int(round(max(1.0, min(2.2, width)) * 100)))

        comp = str(self.settings.value("eq/compressor", "false")).lower() in ("1", "true", "yes")
        self.comp_btn.setChecked(comp)
        self.comp_btn.setText(f"Night Mode (Compressor): {'ON' if comp else 'OFF'}")

        preset = str(self.settings.value("eq/preset", "Flat"))
        idx = self.preset_combo.findText(preset)
        self.preset_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._update_delete_btn_state()
        self._updating_ui = False

        self._refresh_labels()
        self.curve_widget.set_data(self._current_gains(), self.accent_color, enabled)

    def _refresh_labels(self):
        pre = self.preamp_slider.value() / 10.0
        self.preamp_val_lbl.setText(f"{pre:+.1f}" if abs(pre) >= 0.05 else "0.0")
        for slider, lbl in zip(self.band_sliders, self.band_val_labels):
            g = slider.value() / 10.0
            lbl.setText(f"{g:+.1f}" if abs(g) >= 0.05 else "0.0")
        w = self.stereo_slider.value() / 100.0
        self.stereo_val_lbl.setText(f"{w:.2f}x")

    def _update_delete_btn_state(self):
        name = self.preset_combo.currentText()
        self.del_preset_btn.setEnabled(name in self._custom_presets)

    def _on_power_toggled(self, checked):
        self.power_btn.setText("EQ ON" if checked else "BYPASSED")
        if not self._updating_ui:
            self._emit_change()

    def _on_comp_toggled(self, checked):
        self.comp_btn.setText(f"Night Mode (Compressor): {'ON' if checked else 'OFF'}")
        if not self._updating_ui:
            self._emit_change()

    def _on_band_changed(self, _value, index=None):
        if self._updating_ui:
            return
        self._updating_ui = True
        self.preset_combo.setCurrentIndex(0)  # "Custom"
        self._update_delete_btn_state()
        self._updating_ui = False
        if index is not None and not self.band_sliders[index].isSliderDown():
            self.curve_widget.pulse(index)    # a key press or wheel notch: show which band moved
        self._emit_change()

    def _on_control_changed(self, _value):
        if self._updating_ui:
            return
        self._emit_change()

    def _on_preset_selected(self, name):
        self._update_delete_btn_state()
        if self._updating_ui:
            return
        gains = BUILTIN_PRESETS.get(name) or self._custom_presets.get(name)
        if gains is None or len(gains) != len(EQ_BANDS):
            return
        self._updating_ui = True
        for slider, g in zip(self.band_sliders, gains):
            slider.setValue(int(round(max(-12.0, min(12.0, float(g))) * 10)))
        self._updating_ui = False
        self._emit_change(immediate=True)
        self.curve_widget.pulse_wave()

    def current_preset(self):
        return self.preset_combo.currentText()

    def apply_preset(self, name):
        """Pick a preset from code (the menu's Night Mode): turns the EQ on if it was bypassed."""
        idx = self.preset_combo.findText(name)
        if idx < 0:
            return False
        if not self.power_btn.isChecked():
            self._updating_ui = True
            self.power_btn.setChecked(True)
            self.power_btn.setText("EQ ON")
            self._updating_ui = False
        if self.preset_combo.currentIndex() == idx:
            self._on_preset_selected(name)       # re-apply: the sliders may have been moved since
        else:
            self.preset_combo.setCurrentIndex(idx)   # -> _on_preset_selected
        return True

    def set_gains(self, gains):
        """Put back exact band gains (a "Custom" curve), as if the sliders had been moved."""
        if not isinstance(gains, (list, tuple)) or len(gains) != len(EQ_BANDS):
            return
        self._updating_ui = True
        for slider, g in zip(self.band_sliders, gains):
            slider.setValue(int(round(max(-12.0, min(12.0, float(g))) * 10)))
        self.preset_combo.setCurrentIndex(0)   # "Custom"
        self._update_delete_btn_state()
        self._updating_ui = False
        self._emit_change(immediate=True)

    def _save_new_preset(self):
        name, ok = QInputDialog.getText(
            self, "Save EQ Preset", "Enter a name for your custom preset:"
        )
        name = name.strip()
        if not ok or not name:
            return
        if name in BUILTIN_PRESETS or name == "Custom":
            QMessageBox.warning(
                self, "Invalid Name", "Cannot overwrite a built-in preset name."
            )
            return
        self._custom_presets[name] = self._current_gains()
        self._save_custom_presets()
        self._populate_presets()
        idx = self.preset_combo.findText(name)
        if idx >= 0:
            self.preset_combo.setCurrentIndex(idx)
        self._save_state()

    def _delete_custom_preset(self):
        name = self.preset_combo.currentText()
        if name in self._custom_presets:
            del self._custom_presets[name]
            self._save_custom_presets()
            self._populate_presets()
            self.preset_combo.setCurrentIndex(0)
            self._save_state()

    def reset_all(self):
        self._updating_ui = True
        self.preamp_slider.setValue(0)
        for slider in self.band_sliders:
            slider.setValue(0)
        self.stereo_slider.setValue(100)
        self.comp_btn.setChecked(False)
        self.comp_btn.setText("Night Mode (Compressor): OFF")
        flat_idx = self.preset_combo.findText("Flat")
        self.preset_combo.setCurrentIndex(flat_idx if flat_idx >= 0 else 0)
        self._update_delete_btn_state()
        self._updating_ui = False
        self._emit_change(immediate=True)
        self.curve_widget.pulse_wave()

    def _emit_change(self, immediate=False):
        self._refresh_labels()
        state = self.get_state()
        self.curve_widget.set_data(state["gains"], self.accent_color, state["enabled"])
        self._pending_state = state
        if immediate or not self._emit_timer.isActive():
            # first change of a burst (or a button press): apply right away, then throttle
            self._flush_pending()
            self._emit_timer.start()
        # otherwise the running timer applies the newest state when it fires

    def _emit_timer_fired(self):
        if self._pending_state is not None:
            self._flush_pending()
            self._emit_timer.start()   # keep spacing consecutive updates while the burst lasts

    def _flush_pending(self):
        state, self._pending_state = self._pending_state, None
        if state is None:
            return
        self._save_state()
        self.settingsChanged.emit(state)

    # -- window life cycle
    def showEvent(self, event):
        super().showEvent(event)
        if Motion.enabled:
            self._fade.set(0.0)
            self._fade.to(1.0, 170)
        else:
            self._fade.set(1.0)

    def hideEvent(self, event):
        self._emit_timer.stop()
        self._flush_pending()        # the last value of a drag must never be lost
        self._fade.stop()
        self.setWindowOpacity(1.0)
        super().hideEvent(event)

    def _apply_fade(self, value):
        self.setWindowOpacity(clamp(value))