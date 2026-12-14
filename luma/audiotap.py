"""Live audio for the visualizer: what Luma is playing right now, split into frequency bands.

Two sources feed the same thing (a list of band levels, linear RMS, low to high):

1. MpvBandTap (built in, preferred). libmpv already decodes and filters the audio, and every
   libmpv build carries FFmpeg's filters. A small audio filter is added after the equalizer:
   it splits a mono copy of the sound into BAND_COUNT log-spaced band-pass filters, measures
   each band's RMS level per audio frame (astats) and passes the music through untouched.
   The levels are read from mpv's `af-metadata` property on a light daemon thread. This hears
   exactly Luma's own audio (local files and YouTube streams alike, after the EQ), costs a
   few biquad filters in C, and needs no extra package and no second decode or download.

2. LoopbackCapture (optional fallback). If the mpv filter cannot be built, the Windows output
   is captured with WASAPI loopback through `pyaudiowpatch` or `sounddevice` (whichever is
   installed) and turned into the same bands with an FFT: numpy.fft.rfft when numpy is there,
   else a small pure-Python radix-2 FFT. This hears every sound the PC makes, not only Luma.

Neither needs anything at import time: optional modules are imported only when used.
"""

import cmath
import math
import threading
import time

from PyQt5.QtCore import QObject, pyqtSignal

BAND_COUNT = 24
BAND_LOW_HZ = 35.0
BAND_HIGH_HZ = 14000.0
BAND_WIDTH_OCT = 0.25          # each band-pass filter, in octaves (bands are ~0.37 octave apart)
TAP_LABEL = "lumavis"

# the six named ranges, for anyone who wants the coarse picture (spectrum_bands)
NAMED_RANGES = (
    ("Sub-Bass", 20.0, 80.0),
    ("Bass", 80.0, 250.0),
    ("Low-Mid", 250.0, 800.0),
    ("Mid", 800.0, 2500.0),
    ("High-Mid", 2500.0, 6000.0),
    ("Treble", 6000.0, 16000.0),
)


def band_centers(count=BAND_COUNT, low=BAND_LOW_HZ, high=BAND_HIGH_HZ):
    """Log-spaced centre frequencies, low to high."""
    if count == 1:
        return [math.sqrt(low * high)]
    ratio = (high / low) ** (1.0 / (count - 1))
    return [low * ratio ** i for i in range(count)]


CENTERS = band_centers()


# ---------------------------------------------------------------- 1. the mpv / FFmpeg tap
def tap_graph(centers=CENTERS, perchannel=True):
    """The lavfi graph: music in -> the same music out, band levels attached as metadata.

    channels after amerge: 1-2 = the music (stereo), 3.. = one mono channel per band.
    `pan` then keeps channels 1-2 only; it copies the frame's metadata along."""
    n = len(centers)
    parts = [
        "aformat=channel_layouts=stereo,asplit=2[lm][ls]",
        "[ls]aformat=channel_layouts=mono,asplit=%d%s" % (n, "".join("[s%d]" % i for i in range(n))),
    ]
    for i, f in enumerate(centers):
        parts.append("[s%d]bandpass=f=%.1f:t=o:w=%.2f[b%d]" % (i, f, BAND_WIDTH_OCT, i))
    stats = "astats=metadata=1:reset=1"
    if perchannel:   # FFmpeg 4.4+: only the one number we read, per channel
        stats += ":measure_perchannel=RMS_level:measure_overall=none"
    parts.append("[lm]%samerge=inputs=%d,%s,pan=stereo|c0=c0|c1=c1"
                 % ("".join("[b%d]" % i for i in range(n)), n + 1, stats))
    return ";".join(parts)


def tap_filter(perchannel=True, label=TAP_LABEL):
    """The entry for mpv's `af` list. %len% quoting carries the graph's own [ ] , ; unharmed."""
    graph = tap_graph(perchannel=perchannel)
    return "@%s:lavfi=graph=%%%d%%%s" % (label, len(graph.encode("utf-8")), graph)


def parse_tap_metadata(meta, count=BAND_COUNT):
    """af-metadata dict -> [linear RMS per band] (None when the frame carried no band data)."""
    if not meta:
        return None
    out = []
    for i in range(count):
        raw = meta.get("lavfi.astats.%d.RMS_level" % (i + 3))
        if raw is None:
            return None
        try:
            db = float(raw)
        except (TypeError, ValueError):
            return None
        out.append(0.0 if db == float("-inf") or db < -150.0 else 10.0 ** (db / 20.0))
    return out


class MpvBandTap:
    """Reads the band levels from a running mpv (owned by the player backend).

    The backend puts the filter in its `af` list; this object only polls `af-metadata` on a
    daemon thread while it is told the audio is playing, and calls `emit(levels, stamp)`.
    `stamp` is time.perf_counter() of the read. The filter runs ahead of the speakers by mpv's
    audio buffer, which is what `lead` says (the visualizer delays the data by that much)."""

    POLL_S = 0.010

    def __init__(self, mpv_instance, emit, label=TAP_LABEL):
        self._mpv = mpv_instance
        self._emit = emit
        self._label = label
        self._run = threading.Event()
        self._quit = threading.Event()
        self._thread = None
        self._last = None
        self.lead = self._read_lead()

    def _read_lead(self):
        try:
            buffered = float(getattr(self._mpv, "audio_buffer", 0.2) or 0.2)
        except Exception:
            buffered = 0.2
        return max(0.05, min(1.0, buffered)) + 0.02   # + a typical WASAPI device latency

    def set_active(self, on):
        if on:
            self._run.set()
            if self._thread is None or not self._thread.is_alive():
                self._quit.clear()
                self._thread = threading.Thread(target=self._loop, name="luma-audio-tap", daemon=True)
                self._thread.start()
        else:
            self._run.clear()

    def stop(self):
        self._quit.set()
        self._run.set()   # wake it so it can leave

    def _read(self):
        try:
            return self._mpv._get_property("af-metadata/" + self._label)
        except Exception:
            return None

    def _loop(self):
        while not self._quit.is_set():
            if not self._run.wait(0.5):
                continue
            if self._quit.is_set():
                break
            meta = self._read()
            levels = parse_tap_metadata(meta)
            if levels is not None:
                key = tuple(round(v, 9) for v in levels[:6])
                if key != self._last:          # a new audio frame went through the filter
                    self._last = key
                    try:
                        self._emit(levels, time.perf_counter())
                    except RuntimeError:       # the Qt side is gone (shutting down)
                        return
            time.sleep(self.POLL_S)


# ---------------------------------------------------------------- 2. FFT for the loopback fallback
def _fft_pure(values):
    """Iterative radix-2 FFT of a real sequence whose length is a power of two (complex out)."""
    n = len(values)
    a = [complex(v, 0.0) for v in values]
    j = 0
    for i in range(1, n):            # bit-reversal permutation
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    size = 2
    while size <= n:
        half = size // 2
        step = cmath.exp(-2j * math.pi / size)
        for start in range(0, n, size):
            w = 1.0 + 0j
            for k in range(start, start + half):
                t = w * a[k + half]
                a[k + half] = a[k] - t
                a[k] = a[k] + t
                w *= step
        size *= 2
    return a


_HANN = {}


def _hann(n):
    if n not in _HANN:
        _HANN[n] = [0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1)) for i in range(n)]
    return _HANN[n]


def _band_layout(n, rate, centers=CENTERS):
    """Per band: ("sum", lo, hi) over its FFT bins, or ("interp", k) for a band narrower than two
    bins (the bass at low resolution): its power is read at the centre, between two bins."""
    edges = [centers[0] / (centers[1] / centers[0]) ** 0.5]
    for a, b in zip(centers, centers[1:]):
        edges.append(math.sqrt(a * b))
    edges.append(centers[-1] * (centers[-1] / centers[-2]) ** 0.5)
    bin_hz = rate / float(n)
    top = n // 2
    layout = []
    for f, lo_hz, hi_hz in zip(centers, edges, edges[1:]):
        if (hi_hz - lo_hz) < 2.0 * bin_hz:
            layout.append(("interp", min(top - 1.0, max(1.0, f / bin_hz))))
        else:
            lo = max(1, int(math.floor(lo_hz / bin_hz)))
            hi = min(top, max(lo + 1, int(math.ceil(hi_hz / bin_hz))))
            layout.append(("sum", lo, hi))
    return layout


def fft_bands(samples, rate, centers=CENTERS, np=None):
    """[linear RMS per band] of one block of mono samples (len a power of two, e.g. 4096).

    The magnitudes are scaled so a full-scale sine at a band's centre reads about 0.707, like
    the RMS levels from the mpv tap: both sources look the same to the visualizer."""
    n = len(samples)
    layout = _band_layout(n, rate, centers)
    if np is not None:
        arr = np.asarray(samples, dtype=np.float32) * np.hanning(n).astype(np.float32)
        mags = np.abs(np.fft.rfft(arr))
        power = (mags * mags).tolist()
    else:
        win = _hann(n)
        spec = _fft_pure([s * w for s, w in zip(samples, win)])
        power = [c.real * c.real + c.imag * c.imag for c in spec[: n // 2 + 1]]
    out = []
    for item in layout:
        if item[0] == "sum":
            out.append(math.sqrt(sum(power[item[1]:item[2]])))
        else:
            k = item[1]
            i = int(k)
            frac = k - i
            out.append(math.sqrt(max(0.0, power[i] * (1.0 - frac) + power[i + 1] * frac)))
    scale = 2.0 / (0.5 * n) / math.sqrt(2.0)   # Hann coherent gain 0.5, one-sided spectrum, RMS
    return [v * scale for v in out]


class LoopbackCapture:
    """Windows WASAPI loopback (what the speakers play) -> band levels, on a daemon thread.

    Every BLOCK new samples the last `window` samples are analysed: 4096 with numpy (11.7 Hz
    bins at 48 kHz, so the bass bands stay apart, ~47 updates/s), 2048 every 2048 samples in
    pure Python (~23 updates/s at a few % of one core).
    available() says whether a capture library is installed. Nothing here runs on other systems."""

    BLOCK = 1024

    def __init__(self, emit):
        self._emit = emit
        self._quit = threading.Event()
        self._thread = None
        self.lead = 0.0      # captured after the speakers: nothing to delay
        self.backend = ""

    @staticmethod
    def available():
        import importlib.util
        import sys
        if not sys.platform.startswith("win"):
            return False
        for name in ("pyaudiowpatch", "sounddevice"):
            try:
                if importlib.util.find_spec(name) is not None:
                    return True
            except Exception:
                continue
        return False

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._quit.clear()
        self._thread = threading.Thread(target=self._run, name="luma-loopback", daemon=True)
        self._thread.start()

    def stop(self):
        self._quit.set()

    def running(self):
        return self._thread is not None and self._thread.is_alive()

    # -- worker
    def _numpy(self):
        try:
            import numpy
            return numpy
        except Exception:
            return None

    def _publish(self, mono, rate, np):
        """Collect samples; analyse the newest window every BLOCK (numpy) / every window (pure)."""
        window = 4096 if np is not None else 2048
        hop = self.BLOCK if np is not None else window
        ring = getattr(self, "_ring", None)
        if ring is None:
            ring = self._ring = []
            self._fresh = 0
        ring.extend(float(v) for v in mono)
        self._fresh += len(mono)
        if len(ring) > window:
            del ring[:-window]
        if len(ring) < window or self._fresh < hop:
            return
        self._fresh = 0
        try:
            self._emit(fft_bands(list(ring), rate, np=np), time.perf_counter())
        except RuntimeError:
            self._quit.set()

    def _run(self):
        np = self._numpy()
        for opener in (self._run_pyaudiowpatch, self._run_sounddevice):
            if self._quit.is_set():
                return
            try:
                if opener(np):
                    return
            except Exception:
                continue

    def _run_pyaudiowpatch(self, np):
        import struct

        import pyaudiowpatch as pyaudio
        pa = pyaudio.PyAudio()
        try:
            device = pa.get_default_wasapi_loopback()
            rate = int(device["defaultSampleRate"])
            channels = max(1, int(device["maxInputChannels"]))
            stream = pa.open(format=pyaudio.paFloat32, channels=channels, rate=rate, input=True,
                             input_device_index=device["index"], frames_per_buffer=self.BLOCK)
            self.backend = "pyaudiowpatch"
            try:
                while not self._quit.is_set():
                    data = stream.read(self.BLOCK, exception_on_overflow=False)
                    if np is not None:
                        frames = np.frombuffer(data, dtype=np.float32).reshape(-1, channels)
                        mono = frames.mean(axis=1)
                    else:
                        flat = struct.unpack("<%df" % (len(data) // 4), data)
                        mono = [sum(flat[i:i + channels]) / channels for i in range(0, len(flat), channels)]
                    if len(mono) == self.BLOCK:
                        self._publish(mono, rate, np)
            finally:
                stream.stop_stream()
                stream.close()
            return True
        finally:
            pa.terminate()

    def _run_sounddevice(self, np):
        import sounddevice as sd
        if np is None:
            return False      # sounddevice hands over numpy arrays
        device = None
        for index, info in enumerate(sd.query_devices()):
            name = str(info.get("name", ""))
            host = sd.query_hostapis(info["hostapi"])["name"]
            if "WASAPI" in host and "loopback" in name.lower() and info.get("max_input_channels", 0) > 0:
                device = index
                break
        if device is None:
            return False
        info = sd.query_devices(device)
        rate = int(info["default_samplerate"])
        channels = max(1, int(info["max_input_channels"]))
        self.backend = "sounddevice"
        with sd.InputStream(device=device, channels=channels, samplerate=rate, blocksize=self.BLOCK,
                            dtype="float32") as stream:
            while not self._quit.is_set():
                frames, _overflow = stream.read(self.BLOCK)
                self._publish(frames.mean(axis=1), rate, np)
        return True


# ---------------------------------------------------------------- the bridge to Qt
class AudioBandSource(QObject):
    """Hands band levels from either worker thread to the GUI thread as a Qt signal."""

    bands = pyqtSignal(list, float)     # (linear RMS per band, perf_counter stamp)

    def push(self, levels, stamp):
        self.bands.emit(list(levels), float(stamp))
