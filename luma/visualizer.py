"""Beat-synced audio visualizer: a background spectrum analyzer and the circular equalizer widget.

The analyzer decodes the track once in a worker thread (PyAV, or the ffmpeg command line as a
fallback) and turns it into 60 frames of spectrum per second. The widget then only has to look
up "what is playing right now", which keeps drawing cheap:

* it rides the shared 60 Hz animation clock and every smoothing step is time-based, so the
  bars fall and rise at the same speed on a 60 Hz or a 144 Hz display and after a stall;
* the soft glow and the track title are rendered once into pixmaps instead of every frame;
* the bars share one gradient and are drawn from prepared transforms;
* only the square around the circle is repainted, and if drawing ever gets slow the widget
  quietly drops to 30 repaints a second instead of starving the rest of the interface.
"""

import importlib
import importlib.util
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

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


_MODULES = {}


def _module(name):
    """Import an optional heavy module the first time it is needed (None when it is missing)."""
    if name not in _MODULES:
        try:
            _MODULES[name] = importlib.import_module(name)
        except Exception:
            _MODULES[name] = None
    return _MODULES[name]


def _available(name):
    """True when `name` can be imported, without importing it (PyAV and yt-dlp are slow to load)."""
    if _MODULES.get(name) is not None:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _is_url(path):
    return str(path or "").strip().lower().startswith(("http://", "https://"))


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # no console flash for ffmpeg on Windows


class _Job:
    """One analysis run. Cancelling it also stops an ffmpeg process it may have started."""

    def __init__(self):
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._process = None

    @property
    def is_cancelled(self):
        return self.cancelled.is_set()

    def attach(self, process):
        with self._lock:
            self._process = process
        if self.is_cancelled:
            self._kill()

    def cancel(self):
        self.cancelled.set()
        self._kill()

    def _kill(self):
        with self._lock:
            process = self._process
        if process is not None:
            try:
                process.kill()
            except Exception:
                pass


class AudioSpectrumAnalyzer:
    """Real beat and frequency data for local files and YouTube audio.

    `load_file` never blocks: it starts a worker thread and returns. Every run owns a `_Job`;
    a newer `load_file` cancels the old job, and a cancelled job can never publish its result,
    so a slow analysis of the previous track cannot overwrite the data of the current one."""

    MAX_FILE_BYTES = 90 * 1024 * 1024
    MAX_SECONDS = 1800

    def __init__(self, half_bars=36, sample_rate=22050, fps=60):
        self.half_bars = half_bars
        self.num_bars = half_bars * 2
        self.sample_rate = sample_rate
        self.fps = fps
        self.hop_size = sample_rate // fps
        self.fft_size = 2048
        self.has_decoder = _available("av") or (shutil.which("ffmpeg") is not None)
        self._lock = threading.Lock()
        self._job = None
        self._state = None      # (frames, bass) published once, as one object
        self._thread = None

    # -- results (read-only views kept for compatibility)
    @property
    def frames(self):
        state = self._state
        return state[0] if state else None

    @property
    def bass_energy(self):
        state = self._state
        return state[1] if state else None

    @property
    def ready(self):
        return self._state is not None

    # -- control
    def clear(self):
        """Forget the current track: cancel the running analysis and drop its data."""
        with self._lock:
            job, self._job, self._state = self._job, None, None
        if job is not None:
            job.cancel()

    def load_file(self, file_path):
        self.clear()
        if not file_path or not self.has_decoder:
            return
        if _is_url(file_path):
            if not _available("yt_dlp"):
                return
        else:
            if not os.path.exists(file_path):
                return
            try:
                if os.path.getsize(file_path) > self.MAX_FILE_BYTES:
                    return
            except OSError:
                pass
        job = _Job()
        with self._lock:
            self._job = job
        thread = threading.Thread(target=self._extract_fft, args=(job, file_path), daemon=True, name="luma-spectrum")
        self._thread = thread
        thread.start()

    def shutdown(self, timeout=1.0):
        """Stop for good: cancel the job and give the worker a moment to remove its temp files."""
        self.clear()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout)

    # -- worker side
    def _download_yt_audio_temp(self, job, page_url):
        """Fetch a small audio-only file of a YouTube video into the temp folder (avoids 403s)."""
        yt_dlp = _module("yt_dlp")
        if yt_dlp is None:
            return None

        token = uuid.uuid4().hex[:10]
        tmp_dir = tempfile.gettempdir()
        prefix = "luma_yt_vis_%s" % token
        out_tmpl = os.path.join(tmp_dir, prefix + ".%(ext)s")

        def _progress_hook(_status):
            if job.is_cancelled:
                raise RuntimeError("Cancelled")

        try:
            # 1. look at duration / live status first
            info_opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}
            with yt_dlp.YoutubeDL(info_opts) as ydl:
                info = ydl.extract_info(page_url, download=False)
            if not info or job.is_cancelled:
                return None
            if "entries" in info and info["entries"]:
                info = info["entries"][0]
            if info.get("is_live"):
                return None
            duration = info.get("duration") or 0
            if duration and duration > self.MAX_SECONDS:   # skip streams over 30 minutes
                return None

            # 2. a very small audio stream (about 1 MB) is plenty for spectrum analysis
            dl_opts = {
                "format": "worstaudio[ext=m4a]/worstaudio[ext=webm]/worstaudio/bestaudio[abr<=96]/bestaudio",
                "outtmpl": out_tmpl,
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "noprogress": True,
                "retries": 2,
                "fragment_retries": 2,
                "progress_hooks": [_progress_hook],
            }
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                ydl.download([page_url])

            if job.is_cancelled:
                self._cleanup_temp_prefix(tmp_dir, prefix)
                return None

            for name in os.listdir(tmp_dir):
                if name.startswith(prefix) and not name.endswith(".part"):
                    full_path = os.path.join(tmp_dir, name)
                    if os.path.isfile(full_path) and os.path.getsize(full_path) > 0:
                        return full_path
        except Exception:
            pass
        self._cleanup_temp_prefix(tmp_dir, prefix)
        return None

    @staticmethod
    def _cleanup_temp_prefix(folder, prefix):
        try:
            for name in os.listdir(folder):
                if name.startswith(prefix):
                    try:
                        os.remove(os.path.join(folder, name))
                    except OSError:
                        pass
        except OSError:
            pass

    def _decode_local_file(self, job, local_path):
        """Mono float32 samples at `sample_rate`, or None."""
        av = _module("av")
        if av is not None:
            container = None
            try:
                container = av.open(local_path)
                stream = next((s for s in container.streams if s.type == "audio"), None)
                if stream is None:
                    return None
                if container.duration and container.duration > self.MAX_SECONDS * 1_000_000:
                    return None

                resampler = av.AudioResampler(format="fltp", layout="mono", rate=self.sample_rate)
                chunks = []

                def collect(frames):
                    if frames is None:
                        return
                    if not isinstance(frames, list):
                        frames = [frames]
                    for frame in frames:
                        arr = frame.to_ndarray()
                        if arr.ndim > 1:
                            arr = arr[0]
                        if arr.size > 0:
                            chunks.append(arr.astype(np.float32, copy=True))

                for frame in container.decode(stream):
                    if job.is_cancelled:
                        return None
                    collect(resampler.resample(frame))
                collect(resampler.resample(None))
                if chunks:
                    return np.concatenate(chunks)
            except Exception:
                pass
            finally:
                if container is not None:
                    try:
                        container.close()
                    except Exception:
                        pass
            if job.is_cancelled:
                return None

        # fallback: the ffmpeg command line
        if shutil.which("ffmpeg") is not None:
            cmd = ["ffmpeg", "-v", "quiet", "-i", local_path, "-ac", "1", "-ar", str(self.sample_rate), "-f", "s16le", "-"]
            try:
                process = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                    creationflags=_NO_WINDOW,
                )
                job.attach(process)
                raw_bytes, _ = process.communicate()
                if raw_bytes and not job.is_cancelled:
                    return np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            except Exception:
                pass
        return None

    def _extract_fft(self, job, file_path):
        temp_file = None
        try:
            target_path = file_path
            if _is_url(file_path):
                temp_file = self._download_yt_audio_temp(job, file_path)
                if job.is_cancelled or not temp_file:
                    return
                target_path = temp_file

            samples = self._decode_local_file(job, target_path)
            if job.is_cancelled or samples is None or len(samples) < self.fft_size:
                return

            window = np.hanning(self.fft_size).astype(np.float32)
            freqs = np.fft.rfftfreq(self.fft_size, d=1.0 / self.sample_rate)
            bin_hz = self.sample_rate / float(self.fft_size)

            bin_edges = np.geomspace(35.0, 11000.0, self.half_bars + 1)
            bin_indices = []
            for band in range(self.half_bars):
                idxs = np.where((freqs >= bin_edges[band]) & (freqs < bin_edges[band + 1]))[0]
                if len(idxs) == 0:
                    center = 0.5 * (bin_edges[band] + bin_edges[band + 1])
                    nearest = min(len(freqs) - 1, max(1, int(round(center / bin_hz))))
                    idxs = np.array([nearest], dtype=np.int64)
                bin_indices.append(idxs)

            starts = np.arange(0, len(samples) - self.fft_size, self.hop_size)
            total_frames = len(starts)
            if total_frames <= 0:
                return

            raw_bands = np.zeros((total_frames, self.half_bars), dtype=np.float32)
            fft_offsets = np.arange(self.fft_size)[None, :]
            batch_size = 512   # small batches: cancellable within a few milliseconds

            for first in range(0, total_frames, batch_size):
                if job.is_cancelled:
                    return
                last = min(total_frames, first + batch_size)
                idx_mat = starts[first:last, None] + fft_offsets
                chunk = samples[idx_mat] * window
                mag = np.abs(np.fft.rfft(chunk, axis=1))
                for band, idxs in enumerate(bin_indices):
                    raw_bands[first:last, band] = np.mean(mag[:, idxs], axis=1)

            freq_tilt = np.linspace(0.85, 2.5, self.half_bars, dtype=np.float32)
            raw_bands = np.log1p(raw_bands * 18.0) * freq_tilt

            p96 = np.maximum(np.percentile(raw_bands, 96, axis=0), 1e-4)
            norm_half = np.clip(raw_bands / p96, 0.0, 1.35)
            norm_half = np.clip(np.power(norm_half, 1.45), 0.02, 1.0)

            bass = np.ascontiguousarray(np.mean(norm_half[:, :5], axis=1), dtype=np.float32)
            mirrored = np.ascontiguousarray(np.concatenate([norm_half, norm_half[:, ::-1]], axis=1), dtype=np.float32)

            with self._lock:
                if self._job is job and not job.is_cancelled:
                    self._state = (mirrored, bass)   # one assignment: readers never see half of it
        except Exception:
            pass
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass

    # -- lookup
    def get_state_at(self, time_sec, is_playing=True):
        """(bars, bass) for a moment of the track; between two analysis frames it interpolates."""
        if not is_playing:
            return np.zeros(self.num_bars, dtype=np.float32), 0.0

        state = self._state
        if state is not None:
            frames, bass = state
            pos = max(0.0, time_sec) * self.fps
            idx = int(pos)
            count = len(frames)
            if idx < count - 1:
                frac = pos - idx
                a, b = frames[idx], frames[idx + 1]
                return a + (b - a) * frac, float(bass[idx] + (bass[idx + 1] - bass[idx]) * frac)
            if idx < count:
                return frames[idx], float(bass[idx])

        # no analysis yet (or no decoder): a calm symmetrical pulse
        t = time.time() * 5.2
        i = np.arange(self.half_bars, dtype=np.float32)
        half = 0.28 + 0.26 * np.sin(i * 0.45 + t) * np.cos(i * 0.22 - t * 0.65)
        half = np.clip(half, 0.08, 0.65).astype(np.float32)
        wave = np.concatenate([half, half[::-1]])
        pulse = 0.22 + 0.14 * math.sin(t * 1.5)
        return wave, pulse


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
        self.analyzer = AudioSpectrumAnalyzer(half_bars=half_bars, fps=60)

        self.bars = np.zeros(self.num_bars, dtype=np.float32)
        self.peaks = np.zeros(self.num_bars, dtype=np.float32)
        self.rings = []       # [radius offset in px, alpha 0..255]
        self.accent_color = QColor("#FFB300")
        self.stage_color = QColor("#050608")
        self.vis_style = "classic"      # the theme's flavour of the drawing (zen, hud, racing ...)
        self.layout_mode = "radial"     # what is drawn: radial circle / spectrum bars / aurora wave
        self._wave_phase = 0.0
        self._track_title = "No Audio Playing"
        self._track_subtitle = (
            "LUMA AUDIO ENGINE" if self.analyzer.has_decoder
            else "INSTALL 'av' (pip install av) FOR LIVE BEAT SYNC"
        )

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
        if self._is_playing:
            self._wake()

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
        if self._is_playing or self._bars_alive():
            self._wake()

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
        target, raw_bass = self.analyzer.get_state_at(self._current_sync_time(wall), self._is_playing)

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
        elif self._is_playing and raw_bass > 0.48 and raw_bass > self._bass_avg * 1.15:
            self.rings.append([0.0, 210.0])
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

        idle = (not self._is_playing and float(self.bars.max()) < 0.01
                and self._bass_smooth < 0.01 and not self.rings)

        moved = bool(self.rings) or abs(self._bass_smooth - old_bass) > 0.0015 \
            or float(np.abs(self.bars - old_bars).max()) > 0.0015
        if self.layout_mode == "wave" and self._is_playing:
            self._wave_phase += dt * (0.9 + 2.4 * self._bass_smooth)
            moved = True
        self._frame_no += 1
        if moved or idle:
            if not (self._lite and (self._frame_no & 1)):
                self.update(self._dirty())
        if idle:
            return False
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
