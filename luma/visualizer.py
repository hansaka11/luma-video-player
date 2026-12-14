"""Beat-synced audio visualizer: a background spectrum analyzer and the circular equalizer widget.

The bars follow what is playing right now: luma.audiotap measures the sound inside libmpv (or,
as a fallback, the Windows loopback) in log-spaced frequency bands, and LiveSpectrum turns
those into auto-gained bars and a beat pulse, delayed to line up with the speakers. Nothing is
decoded or downloaded a second time. Drawing stays cheap:

* it rides the shared 60 Hz animation clock and every smoothing step is time-based, so the
  bars fall and rise at the same speed on a 60 Hz or a 144 Hz display and after a stall;
* the soft glow and the track title are rendered once into pixmaps instead of every frame;
* the bars share one gradient and are drawn from prepared transforms;
* only the square around the circle is repainted, and if drawing ever gets slow the widget
  quietly drops to 30 repaints a second instead of starving the rest of the interface.
"""

import math
import os
import time

import numpy as np
from PyQt5.QtCore import QPointF, QRect, QRectF, Qt
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QTransform,
)
from PyQt5.QtWidgets import QWidget

from .motion import Glide, Motion, Spring, Ticker, clamp
from .streams import display_title

try:
    from .theme import C as THEME_C
except Exception:
    THEME_C = {}


def _is_url(path):
    return str(path or "").strip().lower().startswith(("http://", "https://"))


class LiveSpectrum:
    """Turns live band levels (from luma.audiotap) into what the widget draws.

    feed() is called for every audio frame the tap measured, in audio order. Each frame is
    normalised at once and queued with the moment it will reach the speakers (stamp + lead), so
    the bars move with the sound, not 0.2 s ahead of it. frame() is called by the widget's
    animation clock and returns the bars due now.

    * auto-gain: every band follows its own decaying rolling peak (and never sits more than
      SPREAD_DB below the loudest band's), so quiet and loud tracks both fill 0.05 .. 1.0, and
      bass, vocals and hi-hats each use the full height on their own;
    * beats: bass energy (bands under BASS_HZ) above BEAT_RATIO x its rolling average is a kick;
      the pulse jumps up with a fast attack (0.65) and falls back with a smooth decay (0.22);
    * no signal (paused, silent, no source): a slow, subtle breathing instead of zeros.
    """

    RANGE_DB = 30.0          # the height of a bar covers this many dB below the band's peak
    SPREAD_DB = 24.0         # a band is never normalised to more than this below the loudest band
    PEAK_FALL_DB = 5.0       # rolling peaks sink this much per second (quiet passages grow back)
    FLOOR_DB = -72.0         # quieter than this is silence
    BASS_HZ = 160.0
    BEAT_RATIO = 1.35
    BEAT_GAP = 0.11          # seconds: no two kicks closer than this
    BEAT_HOLD = 0.06         # the pulse aims at 1.0 this long after a kick
    BASS_AVG_TAU = 0.8       # seconds of the rolling bass average
    ATTACK = 0.65            # per 60 Hz frame
    DECAY = 0.22
    MIN_LEVEL = 0.05
    STALE = 0.35             # seconds without data before falling back to breathing

    def __init__(self, half_bars=36, centers=None):
        from .audiotap import CENTERS, NAMED_RANGES

        self.half_bars = half_bars
        self.num_bars = half_bars * 2
        self.centers = list(centers or CENTERS)
        self.lead = 0.22
        self.source = ""                  # "mpv", "loopback" or "" (nothing feeding it)
        n = len(self.centers)
        # each drawn bar reads two neighbouring bands (log-frequency interpolation)
        self._bar_map = []
        for i in range(half_bars):
            pos = (i / float(max(1, half_bars - 1))) * (n - 1)
            j = min(n - 2, int(pos))
            self._bar_map.append((j, pos - j))
        self._bass_idx = [i for i, f in enumerate(self.centers) if f < self.BASS_HZ] or [0]
        self._named = []
        for _name, f0, f1 in NAMED_RANGES:
            idx = [i for i, f in enumerate(self.centers) if f0 <= f < f1]
            self._named.append(idx or [min(range(n), key=lambda i: abs(math.log(self.centers[i] / math.sqrt(f0 * f1))))])
        self.reset()

    # -- state
    def reset(self):
        n = len(self.centers)
        self._queue = []                       # [(due, values, bass_level, beat)]
        self._peak = [self.FLOOR_DB] * n
        self._last_stamp = None
        self._last_feed = -1e9
        self._bass_avg = 0.0
        self._prev_bass = 0.0
        self._last_beat = -1e9
        self._beat_until = -1e9
        self.bands = [self.MIN_LEVEL] * n
        self.spectrum_bands = [self.MIN_LEVEL] * len(self._named)
        self.bass_level = 0.0
        self.beat_pulse = 0.0
        self._current = (list(self.bands), 0.0)

    def clear(self):
        self.reset()

    def shutdown(self):
        self.reset()

    def live(self, now=None):
        now = time.perf_counter() if now is None else now
        return now - self._last_feed < self.STALE + self.lead

    # -- input (audio order)
    def feed(self, levels, stamp):
        n = len(self.centers)
        if len(levels) != n:
            return
        dt = 0.05 if self._last_stamp is None else min(0.25, max(0.004, stamp - self._last_stamp))
        self._last_stamp = stamp
        self._last_feed = stamp
        fall = self.PEAK_FALL_DB * dt
        dbs = []
        for i, amp in enumerate(levels):
            db = 20.0 * math.log10(amp) if amp > 1e-9 else -180.0
            dbs.append(db)
            self._peak[i] = max(db, self._peak[i] - fall, self.FLOOR_DB)
        loudest = max(self._peak)
        values = []
        if loudest <= self.FLOOR_DB + 1.0:
            values = [self.MIN_LEVEL] * n           # silence: nothing to normalise against
        else:
            for i, db in enumerate(dbs):
                ref = max(self._peak[i], loudest - self.SPREAD_DB)
                k = (db - (ref - self.RANGE_DB)) / self.RANGE_DB
                k = k if k > 0.0 else 0.0
                values.append(max(self.MIN_LEVEL, min(1.0, k ** 1.25)))
        # beats: bass power against its own rolling average
        energy = sum(levels[i] * levels[i] for i in self._bass_idx)
        beat = (energy > self._bass_avg * self.BEAT_RATIO and energy > self._prev_bass
                and energy > 10.0 ** (self.FLOOR_DB / 10.0) and stamp - self._last_beat >= self.BEAT_GAP)
        if beat:
            self._last_beat = stamp
        self._bass_avg += (energy - self._bass_avg) * (1.0 - math.exp(-dt / self.BASS_AVG_TAU))
        self._prev_bass = energy
        bass_level = sum(values[i] for i in self._bass_idx) / float(len(self._bass_idx))
        self._queue.append((stamp + self.lead, values, bass_level, beat))
        if len(self._queue) > 200:          # nobody is drawing (hidden): keep it bounded
            del self._queue[:-50]

    # -- output (animation clock)
    def frame(self, now, dt, playing):
        """(bars as a mirrored numpy array, bass 0..1 for the glow, True when a kick lands now)."""
        fired = False
        due = None
        queue = self._queue
        while queue and queue[0][0] <= now:
            due = queue.pop(0)
            if due[3]:
                fired = True
        if due is not None:
            self._current = (due[1], due[2])
        if fired:
            self._beat_until = now + self.BEAT_HOLD
        live = playing and self.live(now)
        if live:
            values, bass = self._current
        else:
            values, bass = self._breathing(now), 0.0
            fired = False
        self.bands = values
        self.bass_level = bass
        self.spectrum_bands = [sum(values[i] for i in idx) / float(len(idx)) for idx in self._named]
        # the beat pulse: fast attack, smooth decay (frame-rate independent)
        target = 1.0 if (live and now < self._beat_until) else 0.0
        alpha = self.ATTACK if target > self.beat_pulse else self.DECAY
        a = 1.0 - (1.0 - alpha) ** max(0.25, dt * 60.0)
        self.beat_pulse += (target - self.beat_pulse) * a
        half = np.empty(self.half_bars, dtype=np.float32)
        for k, (j, frac) in enumerate(self._bar_map):
            half[k] = values[j] + (values[j + 1] - values[j]) * frac
        return np.concatenate([half, half[::-1]]), bass, fired

    def _breathing(self, now):
        """Paused or silent: a slow swell low on the scale, no beat."""
        n = len(self.centers)
        swell = 0.5 + 0.5 * math.sin(now * 1.3)
        return [self.MIN_LEVEL + 0.045 * swell * (0.6 + 0.4 * math.sin(now * 0.7 + i * 0.42)) for i in range(n)]

    # -- compatibility with the old offline analyzer's API
    def load_file(self, _path):
        self.reset()

    @property
    def has_decoder(self):
        return True

    @property
    def ready(self):
        return self.live()


class AudioVisualizerWidget(QWidget):
    """Theme-adaptive, beat-synced circular equalizer with bass pulse rings and the track title."""

    THEMES = {
        "amber": QColor("#FFB300"),
        "japanese_red": QColor("#E60012"),
    }
    SHARP_STYLES = ("zen", "hud", "studio", "racing")

    # model constants, per second (they used to be per 16 ms tick)
    RISE_RATE = 96.6        # a rising bar covers 80 % of the gap in one 60 Hz frame
    FALL_RATE = 11.9        # a falling bar keeps 82 % of its height per frame
    PEAK_FALL = 0.72        # peak-hold dots sink this much per second
    BASS_RISE = 83.2
    BASS_FALL = 10.5
    BASS_AVG_RATE = 3.7
    RING_GAP = 0.183        # seconds between two kick rings

    def __init__(self, parent=None, half_bars=36):
        super().__init__(parent)
        self.half_bars = half_bars
        self.num_bars = half_bars * 2
        self.analyzer = LiveSpectrum(half_bars=half_bars)

        self.bars = np.zeros(self.num_bars, dtype=np.float32)
        self.peaks = np.zeros(self.num_bars, dtype=np.float32)
        self.rings = []       # [radius offset in px, alpha 0..255]
        self.accent_color = QColor("#FFB300")
        self.stage_color = QColor("#050608")
        self.vis_style = "classic"      # the theme's flavour of the drawing (zen, hud, racing ...)
        self.layout_mode = "radial"     # what is drawn: radial circle / spectrum bars / aurora wave
        self._wave_phase = 0.0
        self._track_title = "No Audio Playing"
        self._track_subtitle = "LUMA AUDIO ENGINE"
        self._breath_frame = 0

        self._is_playing = False
        self._anchor_media_time = 0.0
        self._anchor_wall_time = time.perf_counter()
        self._speed = 1.0
        self._bass_smooth = 0.0
        self._bass_avg = 0.25
        self._ring_cooldown = 0.0

        # motion that is only decoration (switched off with the animation setting)
        self.reveal = Glide(1.0, self)
        self.reveal.changed.connect(self._reveal_changed)
        self.title_mix = Glide(1.0, self)
        self.title_mix.changed.connect(self._title_mix_changed)

        # caches
        self._geo = None
        self._geo_key = None
        self._text = None
        self._text_key = None
        self._text_prev = None
        self._halo = None
        self._halo_key = None
        self._title_font = QFont("Segoe UI", 13, QFont.DemiBold)
        self._sub_font = QFont("Segoe UI", 9, QFont.Bold)

        # drawing budget: if painting gets slow, repaint every other frame
        self._paint_ms = 0.0
        self._lite = False
        self._frame_no = 0

        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

        self._ticker = Ticker(self._on_frame)

    # ------------------------------------------------------------------ properties
    @property
    def track_title(self):
        return self._track_title

    @track_title.setter
    def track_title(self, value):
        value = str(value or "")
        if value == self._track_title:
            return
        self._begin_title_fade()
        self._track_title = value

    @property
    def track_subtitle(self):
        return self._track_subtitle

    @track_subtitle.setter
    def track_subtitle(self, value):
        self._track_subtitle = str(value or "")

    # ------------------------------------------------------------------ public API
    LAYOUT_MODES = ("radial", "bars", "wave")

    def set_layout_mode(self, mode):
        """radial (the beat circle), bars (mirrored spectrum with peak dots) or wave (aurora)."""
        mode = mode if mode in self.LAYOUT_MODES else "radial"
        if mode == self.layout_mode:
            return
        self.layout_mode = mode
        self._geo_key = None
        self._text_key = None
        self.update()
        if self._is_playing or self._bars_alive():
            self._wake()

    def _compact(self):
        """The mini player's audio bar: no room for the title block."""
        return self.height() < 170

    def _sync_theme_props(self):
        if isinstance(THEME_C, dict) and THEME_C:
            self.vis_style = str(THEME_C.get("vis_style", "classic"))
            stage_hex = THEME_C.get("stage")
            if stage_hex:
                self.stage_color = QColor(stage_hex)

    def set_theme_accent(self, color_or_name):
        if isinstance(color_or_name, QColor):
            self.accent_color = QColor(color_or_name)
        elif str(color_or_name).lower() in self.THEMES:
            self.accent_color = QColor(self.THEMES[str(color_or_name).lower()])
        else:
            self.accent_color = QColor(str(color_or_name))
        self._sync_theme_props()
        self._geo_key = None
        self.update()

    def set_track(self, file_path, title=None):
        if not title:
            # a stream URL gets its registered title (never "watch?v=..." / "videoplayback?...")
            title = display_title(file_path) if _is_url(file_path) else os.path.splitext(os.path.basename(file_path))[0]
        self.track_title = title
        self.bars.fill(0.0)
        self.peaks.fill(0.0)
        self.rings.clear()
        self._bass_smooth = 0.0
        self._bass_avg = 0.25
        self._anchor_media_time = 0.0
        self._anchor_wall_time = time.perf_counter()
        self.analyzer.load_file(file_path)
        self.update()

    # -- live audio (luma.audiotap): band levels of what is playing right now
    def feed_audio(self, levels, stamp):
        self.analyzer.feed(levels, stamp)
        if self._is_playing:
            self._wake()

    def set_audio_source(self, kind, lead):
        """kind: "mpv" (Luma's own audio), "loopback" (everything the PC plays) or ""."""
        self.analyzer.source = kind
        self.analyzer.lead = max(0.0, float(lead))
        label = {"mpv": "LIVE  ·  LUMA AUDIO ENGINE", "loopback": "LIVE  ·  SYSTEM AUDIO"}.get(kind, "LUMA AUDIO ENGINE")
        if label != self._track_subtitle:
            self._track_subtitle = label
            self._text_key = None
            self.update()

    @property
    def spectrum_bands(self):
        """Sub-Bass, Bass, Low-Mid, Mid, High-Mid, Treble (0.05 .. 1.0)."""
        return list(self.analyzer.spectrum_bands)

    @property
    def beat_pulse(self):
        return self.analyzer.beat_pulse

    @property
    def beat_level(self):
        """Read by the full screen bar's beat-synced rim."""
        return max(self.analyzer.beat_pulse, 0.6 * self._bass_smooth)

    def update_playback_state(self, is_playing, time_pos_sec, speed=1.0):
        """Called with every position report of the player.

        The reports arrive a little early or late, so the media clock is nudged toward them
        instead of being reset by each one (a reset would make the bars hop back and forth);
        only a real jump, like a seek, snaps the clock."""
        now = time.perf_counter()
        speed = float(speed) if speed else 1.0
        position = float(time_pos_sec)
        if is_playing and self._is_playing and abs(speed - self._speed) < 1e-6:
            error = position - self._current_sync_time()
            if abs(error) < 0.35:
                position = self._current_sync_time() + 0.25 * error
        self._is_playing = bool(is_playing)
        self._anchor_media_time = position
        self._anchor_wall_time = now
        self._speed = speed
        if self._is_playing or self.isVisible():
            self._wake()      # paused: the bars settle into a slow breathing

    def stop_visualizer(self):
        self._is_playing = False
        self._ticker.stop()
        self.analyzer.clear()
        self.bars.fill(0.0)
        self.peaks.fill(0.0)
        self.rings.clear()
        self._bass_smooth = 0.0
        self.update()

    def shutdown(self):
        """Window is closing: stop animating and stop the analysis thread."""
        self._is_playing = False
        self._ticker.stop()
        self.analyzer.shutdown()

    # ------------------------------------------------------------------ clock
    def _current_sync_time(self, now=None):
        if not self._is_playing:
            return self._anchor_media_time
        if now is None:
            now = time.perf_counter()
        return self._anchor_media_time + max(0.0, now - self._anchor_wall_time) * self._speed

    def _wake(self):
        if self.isVisible() and not self._ticker.running:
            self._frame_no = 0
            self._ticker.start()

    def showEvent(self, event):
        super().showEvent(event)
        self.reveal.stop()
        if Motion.enabled:
            self.reveal.set(0.0)
            self.reveal.spring(1.0, 0.50, 1.0)
        else:
            self.reveal.set(1.0)
        self._wake()     # playing: live bars; paused: the slow breathing

    def hideEvent(self, event):
        self._ticker.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._geo_key = None
        self._text_key = None

    def _bars_alive(self):
        return bool(self.rings) or self._bass_smooth >= 0.01 or float(self.bars.max()) >= 0.01

    # ------------------------------------------------------------------ the model, once per frame
    def _on_frame(self, now, dt):
        if not self.isVisible():
            return False
        dt = min(0.1, max(0.0005, dt))
        wall = time.perf_counter()
        target, raw_bass, kick = self.analyzer.frame(wall, dt, self._is_playing)
        live = self._is_playing and self.analyzer.live(wall)
        pulse = self.analyzer.beat_pulse
        raw_bass = max(0.7 * raw_bass, pulse)     # the glow / ring follow the bass and jump on kicks

        old_bars, old_bass = self.bars, self._bass_smooth
        rise = 1.0 - math.exp(-self.RISE_RATE * dt)
        fall = math.exp(-self.FALL_RATE * dt)
        self.bars = np.where(target > old_bars, old_bars + (target - old_bars) * rise, old_bars * fall).astype(np.float32)
        self.peaks = np.maximum(self.bars, np.maximum(0.0, self.peaks - self.PEAK_FALL * dt))

        if raw_bass > self._bass_smooth:
            self._bass_smooth += (raw_bass - self._bass_smooth) * (1.0 - math.exp(-self.BASS_RISE * dt))
        else:
            self._bass_smooth *= math.exp(-self.BASS_FALL * dt)
        self._bass_avg += (raw_bass - self._bass_avg) * (1.0 - math.exp(-self.BASS_AVG_RATE * dt))

        if self._ring_cooldown > 0.0:
            self._ring_cooldown -= dt
        if kick and live and self._ring_cooldown <= 0.0:
            self.rings.append([0.0, 120.0 + 110.0 * clamp(self.analyzer.bass_level + 0.3)])
            self._ring_cooldown = self.RING_GAP

        style = self.vis_style
        speed_px = 204.0 if style == "racing" else (126.0 if style == "ambient" else 168.0)
        fade = 300.0 if style == "racing" else (192.0 if style == "ambient" else 252.0)
        if self.rings:
            alive = []
            for offset, alpha in self.rings:
                alpha -= fade * dt
                if alpha > 0:
                    alive.append([offset + speed_px * dt, alpha])
            self.rings = alive

        moved = bool(self.rings) or abs(self._bass_smooth - old_bass) > 0.0015 \
            or float(np.abs(self.bars - old_bars).max()) > 0.0015
        if self.layout_mode == "wave":
            self._wave_phase += dt * ((0.9 + 2.4 * self._bass_smooth) if live else 0.25)
            moved = True
        self._frame_no += 1
        if not live:
            # breathing (paused / silent / no source): a slow swell does not need 60 repaints a
            # second; every third frame keeps a weak PC cool
            self._breath_frame += 1
            if self._breath_frame % 3:
                return True
        if moved and not (self._lite and (self._frame_no & 1)):
            self.update(self._dirty())
        return True

    def _dirty(self):
        """The square the circle can reach (glow, rings and HUD included)."""
        if self.layout_mode != "radial":
            label_y, _w = self._text_layout()
            return QRect(0, 0, self.width(), int(label_y) - 2).intersected(self.rect())
        g = self._geometry()
        reach = g["glow_r"]
        if self.rings:
            reach = max(reach, g["base0"] + g["expand"] + max(r for r, _ in self.rings) + 4.0)
        reach += 6.0
        rect = QRect(int(g["cx"] - reach), int(g["cy"] - reach), int(2 * reach) + 2, int(2 * reach) + 2)
        return rect.intersected(self.rect())

    # ------------------------------------------------------------------ title crossfade and reveal
    def _begin_title_fade(self):
        if self._text is not None and self.isVisible() and Motion.enabled:
            self._text_prev = self._text
            self.title_mix.set(0.0)
            self.title_mix.spring(1.0, *Spring.SOFT)

    def _title_mix_changed(self, value):
        if value >= 0.999 and not self.title_mix.animating():
            self._text_prev = None
        self.update(self._text_rect())

    def _reveal_changed(self, _value):
        self.update()

    # ------------------------------------------------------------------ cached geometry and pixmaps
    def _geometry(self):
        w, h = self.width(), self.height()
        key = (w, h, self.vis_style, round(self.devicePixelRatioF(), 3), self.accent_color.rgba(), self.layout_mode)
        if key == self._geo_key and self._geo is not None:
            return self._geo

        style = self.vis_style
        dpr = self.devicePixelRatioF()
        cx, cy = w / 2.0, h / 2.0
        min_dim = float(max(1, min(w, h)))
        max_len = min_dim * 0.20
        base0 = min_dim * 0.19
        expand = min_dim * 0.032
        glow_scale = 1.65 if style == "ambient" else 1.35
        glow_r = base0 + expand + max_len * glow_scale   # the biggest the glow ever gets
        sharp = style in self.SHARP_STYLES
        bar_w = 3.0 if sharp else 3.5
        r0_min = base0 + 5.0

        accent = QColor(self.accent_color)
        tip = accent.lighter(135)

        # one gradient shared by every bar: dim at the foot, full colour from two thirds up, lighter tip
        gradient = QLinearGradient(0.0, -r0_min, 0.0, -(r0_min + max_len))
        foot = QColor(accent)
        foot.setAlpha(170)
        gradient.setColorAt(0.0, foot)
        gradient.setColorAt(0.65, accent)
        gradient.setColorAt(1.0, tip)

        step = 360.0 / self.num_bars
        transforms = []
        for i in range(self.num_bars):
            t = QTransform()
            t.translate(cx, cy)
            t.rotate(i * step)
            transforms.append(t)
        angles = [i * (2.0 * math.pi / self.num_bars) - math.pi / 2.0 for i in range(self.num_bars)]

        # the soft glow, rendered once; breathing is done with opacity at paint time
        halo_r = max(8.0, glow_r - expand * 0.5)
        size = int(math.ceil(2 * halo_r * dpr))
        halo = QPixmap(size, size)
        halo.setDevicePixelRatio(dpr)
        halo.fill(Qt.transparent)
        q = QPainter(halo)
        q.setRenderHint(QPainter.Antialiasing)
        centre = QPointF(size / dpr / 2.0, size / dpr / 2.0)
        radial = QRadialGradient(centre, halo_r)
        inner = QColor(accent)
        inner.setAlpha(255)
        outer = QColor(accent)
        outer.setAlpha(0)
        radial.setColorAt(0.0, inner)
        radial.setColorAt(1.0, outer)
        q.setPen(Qt.NoPen)
        q.setBrush(radial)
        q.drawEllipse(centre, halo_r, halo_r)
        q.end()

        self._geo = {
            "cx": cx, "cy": cy, "min_dim": min_dim, "max_len": max_len, "base0": base0, "expand": expand,
            "glow_r": glow_r, "halo": halo, "halo_r": halo_r, "bar_w": bar_w, "sharp": sharp,
            "brush": QBrush(gradient), "transforms": transforms, "angles": angles,
            "accent": accent, "tip": tip, "dpr": dpr,
        }
        self._geo_key = key
        return self._geo

    def _text_layout(self):
        """Where the title block sits (below the drawing; off screen in the compact mini bar)."""
        g = self._geometry()
        w, h = self.width(), self.height()
        if self._compact():
            return float(h), w
        label_y = min(h - 75, g["cy"] + g["base0"] + g["max_len"] + 26)
        return label_y, w

    # ------------------------------------------------------------------ flat layouts
    def _band(self):
        """The rectangle the bars / the wave live in, above the title block."""
        w, h = self.width(), self.height()
        label_y, _w = self._text_layout()
        top = 14.0 if self._compact() else max(24.0, h * 0.12)
        bottom = label_y - (10.0 if self._compact() else 22.0)
        side = w * (0.04 if self._compact() else 0.08)
        return QRectF(side, top, max(10.0, w - 2 * side), max(10.0, bottom - top))

    def _paint_bars(self, p, g, reveal):
        """Classic spectrum: bass in the middle, highs toward both edges, a soft reflection under
        the baseline and peak-hold dots above."""
        band = self._band()
        half = self.half_bars
        values = self.bars[:half].tolist()
        peaks = self.peaks[:half].tolist()
        order = values[::-1] + values
        peak_order = peaks[::-1] + peaks
        n = len(order)
        step = band.width() / float(n)
        bar_w = max(1.5, step * 0.62)
        base = band.top() + band.height() * 0.74      # baseline: most of the room is above it
        max_h = band.height() * 0.70
        reflect = band.height() * 0.22
        accent = g["accent"]
        top_col = accent.lighter(130)
        grad = QLinearGradient(0.0, base - max_h, 0.0, base)
        grad.setColorAt(0.0, top_col)
        grad.setColorAt(1.0, accent)
        mirror = QLinearGradient(0.0, base, 0.0, base + reflect)
        dim = QColor(accent)
        dim.setAlpha(80)
        clear = QColor(accent)
        clear.setAlpha(0)
        mirror.setColorAt(0.0, dim)
        mirror.setColorAt(1.0, clear)
        radius = min(bar_w / 2.0, 2.5) if not g["sharp"] else 0.0
        p.setPen(Qt.NoPen)
        x = band.left() + (step - bar_w) / 2.0
        grow = reveal
        bar_brush = QBrush(grad)
        mirror_brush = QBrush(mirror)
        for i in range(n):
            height = 2.0 + order[i] * max_h * grow
            p.setBrush(bar_brush)
            p.drawRoundedRect(QRectF(x, base - height, bar_w, height), radius, radius)
            p.setBrush(mirror_brush)
            p.drawRect(QRectF(x, base + 1.5, bar_w, min(reflect, height * 0.45)))
            x += step
        # peak-hold dots
        p.setBrush(top_col)
        x = band.left() + step / 2.0
        dot = max(1.2, min(2.2, bar_w * 0.32))
        for i in range(n):
            peak = peak_order[i]
            if peak > 0.04:
                p.drawEllipse(QPointF(x, base - 6.0 - peak * max_h * grow), dot, dot)
            x += step
        # the baseline
        line = QColor(accent)
        line.setAlpha(int(70 + 90 * self._bass_smooth))
        p.setPen(QPen(line, 1.0))
        p.drawLine(QPointF(band.left(), base + 0.5), QPointF(band.right(), base + 0.5))

    def _paint_wave(self, p, g, reveal):
        """Layered aurora ribbons: low, mid and high bands each drive one theme-tinted sine wave."""
        band = self._band()
        half = self.half_bars
        bars = self.bars[:half]
        thirds = max(1, half // 3)
        levels = (float(bars[:thirds].mean()), float(bars[thirds:2 * thirds].mean()), float(bars[2 * thirds:].mean()))
        bass = self._bass_smooth
        cy = band.center().y()
        accent = g["accent"]
        hue = accent.hslHueF()
        hue = 0.0 if hue < 0 else hue
        # three tints from the accent's own family (a small hue drift plus lighter / deeper shades),
        # so every theme gets a cohesive aurora instead of off-palette greens or reds
        sat = min(1.0, accent.hslSaturationF() + 0.05)
        light = accent.lightnessF()
        tints = [
            QColor(accent),
            QColor.fromHslF((hue + 0.035) % 1.0, sat * 0.85, min(0.80, light + 0.16)),
            QColor.fromHslF((hue - 0.04) % 1.0, sat, max(0.30, light - 0.14)),
        ]
        points = 96
        width = band.width()
        phase = self._wave_phase
        layers = (
            (levels[0], 1.25, 1.00, 0.95),    # (level, cycles across the band, speed, height share)
            (levels[1], 2.10, -1.35, 0.72),
            (levels[2], 3.40, 1.80, 0.52),
        )
        for index, (level, cycles, speed, share) in enumerate(layers):
            amp = band.height() * 0.5 * share * clamp(0.16 + level * 1.1 + bass * 0.35) * reveal
            top, bottom = [], []
            for k in range(points + 1):
                u = k / float(points)
                envelope = math.sin(math.pi * u) ** 0.85          # tapers to nothing at both ends
                y = math.sin(2.0 * math.pi * cycles * u + phase * speed + index * 1.7)
                y += 0.35 * math.sin(2.0 * math.pi * cycles * 2.3 * u - phase * speed * 1.4)
                offset = amp * envelope * y / 1.35
                x = band.left() + u * width
                top.append(QPointF(x, cy - offset))
                bottom.append(QPointF(x, cy + offset * 0.35))
            ribbon = QPainterPath(top[0])
            for pt in top[1:]:
                ribbon.lineTo(pt)
            for pt in reversed(bottom):
                ribbon.lineTo(pt)
            ribbon.closeSubpath()
            tint = tints[index]
            fill = QLinearGradient(0.0, cy - amp, 0.0, cy + amp * 0.4)
            c0 = QColor(tint)
            c0.setAlpha(int(120 - 25 * index))
            c1 = QColor(tint)
            c1.setAlpha(8)
            fill.setColorAt(0.0, c0)
            fill.setColorAt(1.0, c1)
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(fill))
            p.drawPath(ribbon)
            crest = QPainterPath(top[0])
            for pt in top[1:]:
                crest.lineTo(pt)
            edge = QColor(tint).lighter(125)
            edge.setAlpha(int(220 - 40 * index))
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(edge, 2.0 - 0.4 * index))
            p.drawPath(crest)

    def _text_rect(self):
        label_y, w = self._text_layout()
        return QRect(0, int(label_y) - 10, w, 80).intersected(self.rect())

    def _text_pixmap(self):
        """Title and subtitle, rendered once per text, colour and width."""
        label_y, w = self._text_layout()
        dpr = self.devicePixelRatioF()
        accent = self.accent_color
        key = (self._track_title, self._track_subtitle, w, round(dpr, 3), accent.rgba())
        if key == self._text_key and self._text is not None:
            return self._text
        width = max(10, w - 48)
        pixmap = QPixmap(int(math.ceil(width * dpr)), int(math.ceil(56 * dpr)))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.transparent)
        q = QPainter(pixmap)
        q.setRenderHint(QPainter.TextAntialiasing)
        q.setPen(QColor("#F5F5F5"))
        q.setFont(self._title_font)
        title = QFontMetrics(self._title_font).elidedText(self._track_title, Qt.ElideRight, int(w - 60))
        q.drawText(QRectF(0, 0, width, 32), Qt.AlignCenter, title)
        sub = QColor(accent)
        sub.setAlpha(205)
        q.setPen(sub)
        q.setFont(self._sub_font)
        q.drawText(QRectF(0, 30, width, 22), Qt.AlignCenter, self._track_subtitle)
        q.end()
        self._text, self._text_key = pixmap, key
        return pixmap

    # ------------------------------------------------------------------ painting
    def paintEvent(self, event):
        started = time.perf_counter()
        self._sync_theme_props()
        g = self._geometry()
        style = self.vis_style
        accent = g["accent"]
        cx, cy = g["cx"], g["cy"]
        max_len = g["max_len"]
        reveal = clamp(self.reveal.value)
        bass = self._bass_smooth

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(event.rect(), self.stage_color)
        p.setOpacity(reveal)

        beat_expand = bass * g["expand"]
        base_radius = g["base0"] + beat_expand

        if self.layout_mode != "radial":
            if self.layout_mode == "bars":
                self._paint_bars(p, g, reveal)
            else:
                self._paint_wave(p, g, reveal)
            self._paint_title_block(p, reveal)
            p.end()
            self._account_paint(started)
            return

        # 1. beat-reactive radial glow (cached pixmap, intensity follows the bass)
        base_alpha = 48 if style == "ambient" else (25 if style == "zen" else 35)
        p.setOpacity(reveal * clamp((base_alpha + bass * 65.0) / 255.0))
        halo_r = g["halo_r"]
        p.drawPixmap(QPointF(cx - halo_r, cy - halo_r), g["halo"])
        p.setOpacity(reveal)

        # 2. structural geometry of the theme
        if style == "hud":
            hud_r = base_radius + max_len + 14.0
            colour = QColor(accent)
            colour.setAlpha(95)
            p.setPen(QPen(colour, 1.2, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(cx, cy), hud_r, hud_r)
            colour.setAlpha(150)
            p.setPen(QPen(colour, 1.5))
            for deg in range(0, 360, 30):
                rad = math.radians(deg)
                cos_r, sin_r = math.cos(rad), math.sin(rad)
                p.drawLine(
                    QPointF(cx + cos_r * (hud_r - 4), cy + sin_r * (hud_r - 4)),
                    QPointF(cx + cos_r * (hud_r + 4), cy + sin_r * (hud_r + 4)),
                )
        elif style == "racing":
            rpm_r = base_radius + max_len + 12.0
            colour = QColor(accent)
            colour.setAlpha(120)
            p.setPen(QPen(colour, 2.5, Qt.SolidLine, Qt.FlatCap))
            p.setBrush(Qt.NoBrush)
            p.drawArc(QRectF(cx - rpm_r, cy - rpm_r, rpm_r * 2.0, rpm_r * 2.0), 225 * 16, -270 * 16)
        elif style == "zen":
            zen_r = base_radius - 7.0
            colour = QColor(accent)
            colour.setAlpha(90)
            p.setPen(QPen(colour, 1.1))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(cx, cy), zen_r, zen_r)

        # 3. kick-drum shockwave rings
        if self.rings:
            ring_w = 1.4 if style == "zen" else (3.2 if style == "ambient" else 2.2)
            p.setBrush(Qt.NoBrush)
            for offset, alpha in self.rings:
                colour = QColor(accent)
                colour.setAlpha(int(alpha))
                p.setPen(QPen(colour, ring_w))
                radius = base_radius + offset
                p.drawEllipse(QPointF(cx, cy), radius, radius)

        # 4. inner base ring
        colour = QColor(accent)
        colour.setAlpha(int(130 + bass * 125))
        p.setPen(QPen(colour, 2.2 + bass * 2.2))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(cx, cy), base_radius, base_radius)

        # 5. the bars: one shared gradient, one prepared transform each
        r0 = g["base0"] + 5.0
        bar_w = g["bar_w"]
        half = bar_w / 2.0
        round_caps = not g["sharp"]
        grow = reveal   # bars rise out of the ring while the visualizer fades in
        p.setPen(Qt.NoPen)
        p.setBrush(g["brush"])
        transforms = g["transforms"]
        for i, val in enumerate(self.bars.tolist()):
            length = 4.0 + val * max_len * grow
            p.setTransform(transforms[i])
            p.translate(0.0, -beat_expand)   # the whole bar, gradient included, rides the beat outwards
            if round_caps:
                p.drawRoundedRect(QRectF(-half, -(r0 + length + half), bar_w, length + bar_w), half, half)
            else:
                p.drawRect(QRectF(-half, -(r0 + length), bar_w, length))
        p.resetTransform()

        # studio theme: peak-hold dots
        if style == "studio":
            tip = g["tip"]
            p.setPen(Qt.NoPen)
            p.setBrush(tip)
            angles = g["angles"]
            for i, peak in enumerate(self.peaks.tolist()):
                if peak > 0.05:
                    dist = base_radius + 9.0 + peak * max_len * grow
                    p.drawEllipse(QPointF(cx + math.cos(angles[i]) * dist, cy + math.sin(angles[i]) * dist), 1.6, 1.6)

        # 6. track title and subtitle (cached pixmaps, cross-faded when the track changes)
        self._paint_title_block(p, reveal)
        p.end()
        self._account_paint(started)

    def _paint_title_block(self, p, reveal):
        if self._compact():
            return
        label_y, w = self._text_layout()
        mix = clamp(self.title_mix.value)
        rise = (1.0 - reveal) * 8.0
        text = self._text_pixmap()
        if self._text_prev is not None and mix < 1.0:
            p.setOpacity(reveal * (1.0 - mix))
            p.drawPixmap(QPointF(24, label_y + rise), self._text_prev)
            p.setOpacity(reveal * mix)
        else:
            p.setOpacity(reveal)
        p.drawPixmap(QPointF(24, label_y + rise), text)
        p.setOpacity(1.0)

    def _account_paint(self, started):
        # drawing budget
        spent = (time.perf_counter() - started) * 1000.0
        self._paint_ms = spent if self._paint_ms == 0.0 else self._paint_ms * 0.9 + spent * 0.1
        if not self._lite and self._paint_ms > 11.0:
            self._lite = True
        elif self._lite and self._paint_ms < 6.5:
            self._lite = False
