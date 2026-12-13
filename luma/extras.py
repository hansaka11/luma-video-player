"""Small Liquid Glass surfaces and workers used by the extra playback features (features.py).

* ResumePrompt       - "Resume from 12:34?" pill over the picture (Enter / click resumes)
* PictureAdjustPopup - brightness / contrast / saturation sliders (-100 .. +100)
* MiniControls       - the floating hover controls of the borderless mini player
* CaptionWorker      - downloads a YouTube caption track on a background thread
* ClipboardPill      - "YouTube link copied" pill at the top: [Play Now] [+ Queue]

Everything paints from the shared, cached glass renderer in overlay.py, so nothing here costs
more than a pixmap blit per frame.
"""

import urllib.request

from PyQt5.QtCore import QElapsedTimer, QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter
from PyQt5.QtWidgets import QApplication, QGridLayout, QHBoxLayout, QLabel, QShortcut, QVBoxLayout, QWidget

from .motion import Glide, Motion, clamp
from .overlay import GLASS_ALPHA, glass_shadow, glass_surface, glass_text_colors
from .popups import AnimatedPopup
from .subtitles import parse_caption_text
from .theme import col, ui_font
from .util import DaemonWorker
from .widgets import IconButton, PillButton, ValueSlider

GLASS_FLAGS = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint


def _glass_window(widget):
    widget.setAttribute(Qt.WA_TranslucentBackground)
    widget.setAttribute(Qt.WA_ShowWithoutActivating)
    widget.setAttribute(Qt.WA_NoSystemBackground)


class _FollowHost:
    """Mixin for small glass windows that sit over the main window and must follow it."""

    def _track_host(self, host):
        self._host = host
        host.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self._host:
            kind = event.type()
            if kind in (QEvent.Move, QEvent.Resize) and self.isVisible():
                self.place()
            elif kind == QEvent.Hide or (kind == QEvent.WindowStateChange and self._host.isMinimized()):
                self.hide()
        return False

    def _host_ready(self):
        host = self._host
        return host.isVisible() and not host.isMinimized()


# ---------------------------------------------------------------- resume prompt
class ResumePrompt(_FollowHost, QWidget):
    """A glass pill: "Resume from 12:34?"  [Resume]  [Start over].

    It never pauses anything: the video plays from the start underneath, and the pill quietly
    leaves after LIFE seconds (a thin line along its bottom counts down). Enter resumes too."""

    resume = pyqtSignal()
    dismissed = pyqtSignal()

    PAD = 16
    H = 46
    LIFE = 12000   # ms

    def __init__(self, host):
        QWidget.__init__(self, host, GLASS_FLAGS)
        _glass_window(self)
        self._track_host(host)
        self._text = ""
        # the countdown is wall-clock time, not a Glide: Glide durations collapse to 0 when the
        # "smooth animations" setting is off, which would dismiss the pill at once
        self._clock = QElapsedTimer()
        self._expire = QTimer(self)
        self._expire.setSingleShot(True)
        self._expire.timeout.connect(self.dismiss)
        self._tick = QTimer(self)
        self._tick.setInterval(100)
        self._tick.timeout.connect(self._on_tick)
        self._fade = Glide(0.0, self)
        self._fade.changed.connect(self._on_fade)
        self._alpha = -1

        row = QHBoxLayout(self)
        row.setContentsMargins(self.PAD + 18, self.PAD + 7, self.PAD + 8, self.PAD + 7)
        row.setSpacing(8)
        self.label = QLabel("")
        self.label.setFont(ui_font(13, QFont.DemiBold))
        row.addWidget(self.label, 1)
        self.resume_btn = PillButton("Resume  ↵", "accent", col("accent"), radius=15.0, pad=14)
        self.resume_btn.setFixedHeight(30)
        self.resume_btn.setFocusPolicy(Qt.NoFocus)
        self.resume_btn.clicked.connect(self._accept)
        self.over_btn = PillButton("Start over", "glass", col("accent"), radius=15.0, pad=12)
        self.over_btn.setFixedHeight(30)
        self.over_btn.setFocusPolicy(Qt.NoFocus)
        self.over_btn.clicked.connect(self.dismiss)
        row.addWidget(self.resume_btn)
        row.addWidget(self.over_btn)

        # Enter resumes, but only while the pill is up (a disabled shortcut never steals the key)
        self._keys = []
        for seq in ("Return", "Enter"):
            shortcut = QShortcut(QKeySequence(seq), host)
            shortcut.setContext(Qt.ApplicationShortcut)
            shortcut.setEnabled(False)
            shortcut.activated.connect(self._accept)
            self._keys.append(shortcut)

    # -- API
    def offer(self, position_text):
        if not self._host_ready():
            return
        self._text = "Resume from %s?" % position_text
        self.label.setText(self._text)
        text_color, _muted, _track = glass_text_colors()
        self.label.setStyleSheet("color: %s; background: transparent;" % text_color.name())
        self.resume_btn.set_accent(col("accent"))
        self.over_btn.set_accent(col("accent"))
        fm = QFontMetrics(self.label.font())
        width = fm.horizontalAdvance(self._text) + 260 + 2 * self.PAD
        self.setFixedSize(QSize(width, self.H + 2 * self.PAD))
        self.place()
        self._alpha = -1
        self._fade.set(0.0)
        self._on_fade(0.0, force=True)
        self.show()
        self.raise_()
        self._fade.to(1.0, Motion.FAST if Motion.enabled else 1)
        self._clock.start()
        self._expire.start(self.LIFE)
        self._tick.start()
        for shortcut in self._keys:
            shortcut.setEnabled(True)

    def is_open(self):
        return self.isVisible() and self._fade.value > 0.0

    def dismiss(self):
        self._close()
        self.dismissed.emit()

    def _accept(self):
        if not self.isVisible():
            return
        self._close()
        self.resume.emit()

    def _close(self):
        for shortcut in self._keys:
            shortcut.setEnabled(False)
        self._expire.stop()
        self._tick.stop()
        if self.isVisible():
            self._fade.to(0.0, Motion.FAST if Motion.enabled else 1)

    # -- geometry
    def place(self):
        host = self._host
        video = host.video_rect()
        origin = host.centralWidget().mapToGlobal(QPoint(0, 0))
        lift = 132 if getattr(host, "_immersive", False) else 26
        x = origin.x() + video.center().x() - self.width() // 2
        y = origin.y() + video.bottom() - self.height() - lift + self.PAD
        self.move(x, max(origin.y(), y))

    # -- animation
    def _life_left(self):
        if not self._clock.isValid() or not self._expire.isActive():
            return 0.0
        return clamp(1.0 - self._clock.elapsed() / float(self.LIFE))

    def _on_tick(self):
        self.update(QRect(self.PAD, self.height() - self.PAD - 5, self.width() - 2 * self.PAD, 5))

    def _on_fade(self, value, force=False):
        alpha = int(round(clamp(value) * 255))
        if alpha != self._alpha and (force or self.isVisible()):
            self._alpha = alpha
            self.setWindowOpacity(alpha / 255.0)
        if value <= 0.001 and self.isVisible() and not self._fade.animating() and not force:
            self.hide()

    def hideEvent(self, event):
        for shortcut in self._keys:
            shortcut.setEnabled(False)
        self._expire.stop()
        self._tick.stop()
        super().hideEvent(event)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(self.rect()).adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)
        radius = card.height() / 2.0
        glass_shadow(p, card, radius, 1.4)
        p.drawPixmap(card.topLeft(), glass_surface(card.width(), card.height(), radius,
                                                   self.devicePixelRatioF(), GLASS_ALPHA["popup"]))
        # the countdown hairline
        k = self._life_left()
        if k > 0.0:
            line = QRectF(card.left() + radius, card.bottom() - 3.0, (card.width() - 2 * radius) * k, 2.0)
            p.setPen(Qt.NoPen)
            p.setBrush(col("accent", 0.85))
            p.drawRoundedRect(line, 1.0, 1.0)


# ---------------------------------------------------------------- clipboard link pill
class ClipboardPill(_FollowHost, QWidget):
    """A glass pill at the top of the picture when a YouTube link is on the clipboard:
    "▶ <title>"   [Play Now]  [+ Queue]   (it leaves by itself after LIFE ms)."""

    play_now = pyqtSignal(str)
    enqueue = pyqtSignal(str)
    dismissed = pyqtSignal()

    PAD = 16
    H = 46
    LIFE = 6000
    MAX_TEXT = 360   # px of title before it is elided

    def __init__(self, host):
        QWidget.__init__(self, host, GLASS_FLAGS)
        _glass_window(self)
        self._track_host(host)
        self.url = ""
        self._title = ""
        self._clock = QElapsedTimer()
        self._expire = QTimer(self)
        self._expire.setSingleShot(True)
        self._expire.timeout.connect(self.dismiss)
        self._tick = QTimer(self)
        self._tick.setInterval(100)
        self._tick.timeout.connect(self._on_tick)
        self._fade = Glide(0.0, self)
        self._fade.changed.connect(self._on_fade)
        self._alpha = -1

        row = QHBoxLayout(self)
        row.setContentsMargins(self.PAD + 30, self.PAD + 7, self.PAD + 8, self.PAD + 7)
        row.setSpacing(8)
        self.kicker = QLabel("YouTube")
        self.kicker.setFont(ui_font(11, QFont.Bold))
        row.addWidget(self.kicker)
        self.label = QLabel("")
        self.label.setFont(ui_font(13, QFont.DemiBold))
        row.addWidget(self.label, 1)
        self.play_btn = PillButton("Play Now", "accent", col("accent"), radius=15.0, pad=14)
        self.queue_btn = PillButton("+ Queue", "glass", col("accent"), radius=15.0, pad=12)
        for button in (self.play_btn, self.queue_btn):
            button.setFixedHeight(30)
            button.setFocusPolicy(Qt.NoFocus)
            row.addWidget(button)
        self.play_btn.clicked.connect(lambda: self._act(self.play_now))
        self.queue_btn.clicked.connect(lambda: self._act(self.enqueue))

    # -- API
    def offer(self, url, title, queue_label="+ Queue"):
        if not self._host_ready():
            return False
        self.url = url
        self.queue_btn.setText(queue_label)
        text_color, muted, _track = glass_text_colors()
        self.label.setStyleSheet("color: %s; background: transparent;" % text_color.name())
        self.kicker.setStyleSheet("color: %s; background: transparent;" % col("accent").name())
        self.play_btn.set_accent(col("accent"))
        self.queue_btn.set_accent(col("accent"))
        self.set_title(title, relayout=False)
        self._fit()
        self.place()
        self._alpha = -1
        self._fade.set(0.0)
        self._on_fade(0.0, force=True)
        self.show()
        self.raise_()
        self._fade.to(1.0, Motion.FAST if Motion.enabled else 1)
        self._clock.start()
        self._expire.start(self.LIFE)
        self._tick.start()
        return True

    def set_title(self, title, relayout=True):
        """The real title arrives from the background lookup a moment after the pill appears."""
        self._title = str(title or "")
        fm = QFontMetrics(self.label.font())
        self.label.setText(fm.elidedText(self._title, Qt.ElideRight, self.MAX_TEXT))
        if relayout and self.isVisible():
            self._fit()
            self.place()

    def title(self):
        return self._title

    def is_open(self):
        return self.isVisible() and self._fade.value > 0.0

    def dismiss(self):
        self._close()
        self.dismissed.emit()

    def _act(self, signal):
        if not self.isVisible() or not self.url:
            return
        url = self.url
        self._close()
        signal.emit(url)

    def _close(self):
        self._expire.stop()
        self._tick.stop()
        if self.isVisible():
            self._fade.to(0.0, Motion.FAST if Motion.enabled else 1)

    # -- geometry
    def _fit(self):
        fm_label = QFontMetrics(self.label.font())
        fm_kick = QFontMetrics(self.kicker.font())
        text_w = min(self.MAX_TEXT, fm_label.horizontalAdvance(self.label.text()))
        buttons = self.play_btn.sizeHint().width() + self.queue_btn.sizeHint().width()
        width = fm_kick.horizontalAdvance(self.kicker.text()) + text_w + buttons + 3 * 8 + 38 + 2 * self.PAD + 6
        self.setFixedSize(QSize(max(320, width), self.H + 2 * self.PAD))

    def place(self):
        host = self._host
        video = host.video_rect()
        origin = host.centralWidget().mapToGlobal(QPoint(0, 0))
        # below the full screen title capsule, else just inside the top of the picture
        drop = 62 if getattr(host, "_immersive", False) else 14
        x = origin.x() + video.center().x() - self.width() // 2
        y = origin.y() + video.top() + drop - self.PAD
        self.move(x, max(origin.y() - self.PAD, y))

    # -- animation
    def _life_left(self):
        if not self._clock.isValid() or not self._expire.isActive():
            return 0.0
        return clamp(1.0 - self._clock.elapsed() / float(self.LIFE))

    def _on_tick(self):
        self.update(QRect(self.PAD, self.height() - self.PAD - 5, self.width() - 2 * self.PAD, 5))

    def _on_fade(self, value, force=False):
        alpha = int(round(clamp(value) * 255))
        if alpha != self._alpha and (force or self.isVisible()):
            self._alpha = alpha
            self.setWindowOpacity(alpha / 255.0)
        if value <= 0.001 and self.isVisible() and not self._fade.animating() and not force:
            self.hide()

    def hideEvent(self, event):
        self._expire.stop()
        self._tick.stop()
        super().hideEvent(event)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(self.rect()).adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)
        radius = card.height() / 2.0
        glass_shadow(p, card, radius, 1.4)
        p.drawPixmap(card.topLeft(), glass_surface(card.width(), card.height(), radius,
                                                   self.devicePixelRatioF(), GLASS_ALPHA["popup"]))
        # the red YouTube dot before the kicker
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(230, 0, 18))
        p.drawEllipse(QPointF(card.left() + 18, card.center().y()), 4.0, 4.0)
        k = self._life_left()
        if k > 0.0:
            line = QRectF(card.left() + radius, card.bottom() - 3.0, (card.width() - 2 * radius) * k, 2.0)
            p.setBrush(col("accent", 0.85))
            p.drawRoundedRect(line, 1.0, 1.0)


# ---------------------------------------------------------------- picture adjustments
class PictureAdjustPopup(AnimatedPopup):
    """Brightness, contrast and saturation (-100 .. +100), applied live by mpv's video output."""

    changed = pyqtSignal(str, int)   # (property, value)

    ROWS = (("brightness", "Brightness"), ("contrast", "Contrast"), ("saturation", "Saturation"))

    def __init__(self, parent):
        super().__init__(parent)
        self.drift = 14
        layout = QVBoxLayout(self.frame)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        head = QHBoxLayout()
        title = QLabel("Picture")
        title.setObjectName("panel_title")
        head.addWidget(title)
        head.addStretch()
        self.reset_btn = IconButton(None, "Back to the original picture", size=None, kind="pill", text="Reset")
        self.reset_btn.setFixedHeight(26)
        self.reset_btn.clicked.connect(self.reset)
        head.addWidget(self.reset_btn)
        layout.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        self.sliders, self.values = {}, {}
        for row, (key, label) in enumerate(self.ROWS):
            name = QLabel(label)
            name.setObjectName("count")
            slider = ValueSlider()
            slider.setRange(-100, 100)
            slider.setValue(0)
            slider.setFixedWidth(210)
            slider.valueChanged.connect(lambda value, k=key: self._moved(k, value))
            value = QLabel("0")
            value.setObjectName("time")
            value.setMinimumWidth(38)
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(name, row, 0)
            grid.addWidget(slider, row, 1)
            grid.addWidget(value, row, 2)
            self.sliders[key], self.values[key] = slider, value
        layout.addLayout(grid)
        hint = QLabel("Applies to every video until you reset it or close Luma")
        hint.setObjectName("hint")
        layout.addWidget(hint)

    def values_now(self):
        return {key: slider.value() for key, slider in self.sliders.items()}

    def _moved(self, key, value):
        self.values[key].setText("%+d" % value if value else "0")
        self.changed.emit(key, int(value))

    def reset(self):
        for slider in self.sliders.values():
            slider.setValue(0)

    def open_centered(self, host):
        size = self.frame.sizeHint().expandedTo(QSize(360, 0))
        video = host.video_rect()
        centre = host.centralWidget().mapToGlobal(video.center())
        self.open_at(QPoint(centre.x() - size.width() // 2, centre.y() - size.height() // 2), size)


# ---------------------------------------------------------------- mini player controls
class MiniControls(_FollowHost, QWidget):
    """Hover controls of the mini player: play/pause, next, back to the full window."""

    play_clicked = pyqtSignal()
    next_clicked = pyqtSignal()
    expand_clicked = pyqtSignal()

    PAD = 12
    H = 44

    def __init__(self, host):
        QWidget.__init__(self, host, GLASS_FLAGS)
        _glass_window(self)
        self._track_host(host)
        self._alpha = -1
        self._fade = Glide(0.0, self)
        self._fade.changed.connect(self._on_fade)
        row = QHBoxLayout(self)
        row.setContentsMargins(self.PAD + 8, self.PAD + 4, self.PAD + 8, self.PAD + 4)
        row.setSpacing(4)
        self.play_btn = IconButton("play", "Play or pause (Space)", size=(36, 36), icon_px=18)
        self.next_btn = IconButton("next", "Next (N)", size=(36, 36), icon_px=16)
        self.expand_btn = IconButton("expand", "Back to the full window (I)", size=(36, 36), icon_px=16)
        self.play_btn.clicked.connect(self.play_clicked)
        self.next_btn.clicked.connect(self.next_clicked)
        self.expand_btn.clicked.connect(self.expand_clicked)
        for button in (self.play_btn, self.next_btn, self.expand_btn):
            button.setFocusPolicy(Qt.NoFocus)
            row.addWidget(button)
        self.setFixedSize(3 * 36 + 2 * 4 + 2 * (self.PAD + 8), self.H + 2 * self.PAD)

    def set_playing(self, playing):
        self.play_btn.set_icon("pause" if playing else "play")

    def place(self):
        host = self._host
        geo = host.geometry()
        self.move(geo.center().x() - self.width() // 2, geo.bottom() - self.height() + self.PAD - 12)

    def reveal(self):
        if not self._host_ready():
            return
        if not self.isVisible():
            self.place()
            self._alpha = -1
            self._fade.set(0.0)
            self._on_fade(0.0, force=True)
            self.show()
        self.raise_()
        self._fade.to(1.0, Motion.FAST if Motion.enabled else 1)

    def conceal(self, instant=False):
        if instant or not self.isVisible():
            self._fade.set(0.0)
            self.hide()
            return
        self._fade.to(0.0, Motion.BASE if Motion.enabled else 1)

    def _on_fade(self, value, force=False):
        alpha = int(round(clamp(value) * 255))
        if alpha != self._alpha and (force or self.isVisible()):
            self._alpha = alpha
            self.setWindowOpacity(alpha / 255.0)
        if value <= 0.001 and self.isVisible() and not self._fade.animating() and not force:
            self.hide()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(self.rect()).adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)
        radius = card.height() / 2.0
        glass_shadow(p, card, radius, 1.2)
        p.drawPixmap(card.topLeft(), glass_surface(card.width(), card.height(), radius,
                                                   self.devicePixelRatioF(), GLASS_ALPHA["hud"]))


# ---------------------------------------------------------------- caption download
class CaptionWorker(DaemonWorker):
    """Downloads one YouTube caption track (json3 / vtt / srt) and parses it off the GUI thread."""

    ready = pyqtSignal(str, str, list)   # (page_url, track name, cues)
    failed = pyqtSignal(str, str)        # (page_url, error)

    def __init__(self, page_url, track, parent=None):
        super().__init__(parent)
        self.page_url = page_url
        self.track = dict(track or {})

    def run(self):
        try:
            request = urllib.request.Request(self.track["url"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read(8 * 1024 * 1024)
            if self._cancelled:
                return
            text = raw.decode("utf-8", errors="replace")
            cues = parse_caption_text(text, self.track.get("ext"))
            if self._cancelled:
                return
            if not cues:
                self.failed.emit(self.page_url, "the caption track is empty")
                return
            self.ready.emit(self.page_url, str(self.track.get("name") or "YouTube captions"), cues)
        except Exception as error:
            if not self._cancelled:
                self.failed.emit(self.page_url, str(error))


def screen_corner(widget, size, margin=24):
    """Top-left point that puts a window of `size` in the bottom-right corner of the screen the
    widget is on (inside the work area, so it never hides under the taskbar)."""
    screen = QApplication.screenAt(widget.frameGeometry().center()) or QApplication.primaryScreen()
    area = screen.availableGeometry()
    return QPoint(area.right() - size.width() - margin + 1, area.bottom() - size.height() - margin + 1)


__all__ = ["CaptionWorker", "MiniControls", "PictureAdjustPopup", "ResumePrompt", "screen_corner"]
