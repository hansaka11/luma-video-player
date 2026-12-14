"""Seek bar preview frames for every video Luma can open (local files and direct video URLs).

VideoThumbnailProvider - one per window, holding the frames of the media that plays now.

    set_media(key, source, duration_ms, user_agent)
                        point it at the playing media; a new key empties the cache
    bucket(ms)          the slot a time falls into. Slots are step = max(1, duration_s // 120)
                        seconds wide, so moving the mouse over nearby pixels reuses one frame
    cached(bucket)      a QPixmap, or None (LRU of CACHE_SIZE frames for this media only)
    nearest(bucket)     a cached neighbour to show while the exact frame is still coming
    request(bucket)     leading-edge throttle: the first hover is extracted at once, then at most
                        one dispatch every THROTTLE_MS while the mouse moves. One frame is in
                        flight at a time and one wish waits in a single slot (the newest
                        replaces it), so frames stream in WHILE the mouse moves
    signals             ready(media_key, bucket, QPixmap) / failed(media_key, bucket)

Extractors, best first. The playing libmpv is never touched or seeked:

 1. ffmpeg(.exe): found next to Luma / in sys._MEIPASS / on PATH. One short subprocess per
    frame: `-ss` BEFORE `-i` (fast keyframe seek, no decoding up to the exact time), scaled by
    ffmpeg to THUMB_W px wide, MJPEG on stdout, decoded in memory (no temporary files). It runs
    in a one-thread QThreadPool, at below-normal priority on Windows, so playback keeps the CPU.
 2. framegrab.FrameGrabber: a hidden second libmpv (screenshot-raw, also in memory), used when
    there is no ffmpeg or when ffmpeg keeps failing on this media.

Audio-only media never reaches this module (the window asks the backend first). YouTube keeps
its storyboard sprite sheets (framegrab.StoryboardLoader); this provider is for everything else.
"""

import collections
import os
import subprocess
import sys
import threading
import time

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, QTimer, pyqtSignal
from PyQt5.QtGui import QImage, QPixmap

THUMB_W = 160               # px wide; the height follows the picture's display aspect ratio
CACHE_SIZE = 100            # frames kept per media file
THROTTLE_MS = 60            # minimum time between two dispatches (leading edge: the first is at once)
GRAB_LOST_S = 8.0           # a libmpv grab that never answered is given up after this
LOCAL_TIMEOUT = 4.0         # s for one frame from a file
REMOTE_TIMEOUT = 8.0        # s for one frame from a URL
MAX_FAILS = 3               # consecutive failures before trying the next extractor

_CREATE_NO_WINDOW = 0x08000000          # no console window flashing up for each frame
_BELOW_NORMAL_PRIORITY = 0x00004000     # the player's own decoding comes first

_ffmpeg_cache = None


def find_ffmpeg():
    """ffmpeg(.exe) bundled with Luma (app folder, PyInstaller's sys._MEIPASS), else PATH, else ""."""
    global _ffmpeg_cache
    if _ffmpeg_cache is not None:
        return _ffmpeg_cache
    folders = []
    if getattr(sys, "frozen", False):
        folders.append(os.path.dirname(os.path.abspath(sys.executable)))
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        folders.append(meipass)
    here = os.path.dirname(os.path.abspath(__file__))
    folders += [os.path.dirname(here), here]
    for folder in list(folders):
        folders += [os.path.join(folder, "ffmpeg"), os.path.join(folder, "bin")]
    names = ("ffmpeg.exe",) if sys.platform == "win32" else ("ffmpeg", "ffmpeg.exe")
    for folder in folders:
        for name in names:
            cand = os.path.join(folder, name)
            if os.path.isfile(cand):
                _ffmpeg_cache = cand
                return cand
    try:
        from .downloads import find_ffmpeg as _download_ffmpeg   # PATH, then imageio-ffmpeg
        _ffmpeg_cache = _download_ffmpeg() or ""
    except Exception:
        _ffmpeg_cache = ""
    return _ffmpeg_cache


def is_remote(source):
    return str(source or "").lower().startswith(("http://", "https://"))


def is_segmented(url):
    """HLS / DASH manifests (live streams and the like): one frame would cost whole segment downloads."""
    low = str(url or "").lower()
    return any(tag in low for tag in (".m3u8", ".mpd", "/manifest/", "hls_playlist", "/hls/", "format=m3u8"))


def bucket_step_ms(duration_ms):
    """Width of one cached slot: max(1, duration_s // 120) seconds (about 120 frames per video)."""
    return max(1, int((max(0, duration_ms) / 1000.0) // 120)) * 1000


def ffmpeg_command(ffmpeg, source, seconds, user_agent=""):
    """One frame at `seconds` as a JPEG on stdout (pure: easy to test)."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "2"]
    if is_remote(source):
        cmd += ["-rw_timeout", "6000000"]
        if user_agent:
            cmd += ["-user_agent", user_agent]
    cmd += [
        "-noaccurate_seek", "-ss", "%.3f" % max(0.0, seconds), "-i", source,
        "-map", "0:V:0?",                   # the first real video stream, never cover art
        "-an", "-sn", "-dn", "-frames:v", "1",
        # width THUMB_W, height from the display aspect ratio (anamorphic DVDs come out right)
        "-vf", "scale=%d:trunc(ow/dar/2)*2:flags=fast_bilinear,setsar=1" % THUMB_W,
        "-pix_fmt", "yuvj420p", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "5", "pipe:1",
    ]
    return cmd


class _Bridge(QObject):
    done = pyqtSignal(object, int, int, QImage, bool)    # (job, generation, bucket, image, cancelled)


class _FfmpegJob(QRunnable):
    """One ffmpeg run on the provider's pool thread. cancel() kills the process."""

    def __init__(self, bridge, generation, bucket, cmd, timeout):
        super().__init__()
        self.setAutoDelete(False)       # the provider holds the reference until `done`
        self.bridge = bridge
        self.generation = generation
        self.bucket = bucket
        self.cmd = cmd
        self.timeout = timeout
        self._proc = None
        self._lock = threading.Lock()
        self._cancelled = threading.Event()

    def cancel(self):
        self._cancelled.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def run(self):
        image = QImage()
        try:
            kwargs = {}
            if sys.platform == "win32":
                kwargs["creationflags"] = _CREATE_NO_WINDOW | _BELOW_NORMAL_PRIORITY
            with self._lock:
                if self._cancelled.is_set():
                    raise InterruptedError
                self._proc = subprocess.Popen(self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                              stderr=subprocess.DEVNULL, **kwargs)
            try:
                data, _ = self._proc.communicate(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.communicate()
                data = b""
            if data[:2] == b"\xff\xd8":                     # a JPEG came out
                image = QImage.fromData(data, "JPG")
                if not image.isNull():          # premultiplied ARGB: drawn as is, at full opacity
                    image = image.convertToFormat(QImage.Format_ARGB32_Premultiplied)
        except Exception:
            image = QImage()
        try:
            self.bridge.done.emit(self, self.generation, self.bucket, image, self._cancelled.is_set())
        except RuntimeError:            # the provider is gone (the app is closing)
            pass


class VideoThumbnailProvider(QObject):
    """See the module doc. Every method is called from the GUI thread."""

    ready = pyqtSignal(str, int, QPixmap)       # (media key, bucket ms, frame)
    failed = pyqtSignal(str, int)               # (media key, bucket ms)

    def __init__(self, grabber=None, parent=None, ffmpeg=None):
        super().__init__(parent)
        self._grabber = grabber
        self._ffmpeg_override = ffmpeg          # tests: "" forces the libmpv fallback
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._pool.setExpiryTimeout(15000)      # the idle thread goes away after 15 s
        self._bridge = _Bridge(self)
        self._bridge.done.connect(self._on_done)
        self._throttle = QTimer(self)           # fires when the throttle window allows the next dispatch
        self._throttle.setSingleShot(True)
        self._throttle.timeout.connect(self._kick)
        self._last_dispatch = -1e9              # time.monotonic() of the last dispatch
        self._closed = False
        self._gen = 0
        self._key = ""
        self._source = ""
        self._ua = ""
        self._step = 1000
        self._mode = None                       # None (not chosen yet) | "ffmpeg" | "mpv" | "off"
        self._cache = collections.OrderedDict()   # bucket -> QPixmap
        self._failed = set()
        self._fails = 0
        self._wish = None                       # the one pending slot: the newest bucket wanted
        self._job = None                        # the ffmpeg job in flight
        self._grab_wait = None                  # the libmpv grab in flight: (bucket, since)
        self.stats = {"ffmpeg": 0, "mpv": 0, "requests": 0}
        self.dispatch_times = collections.deque(maxlen=64)   # monotonic times (tests, tuning)
        if grabber is not None:
            grabber.signals.preview_ready.connect(self._on_grabbed)
            grabber.signals.preview_failed.connect(self._on_grab_failed)

    # -- media
    @property
    def media_key(self):
        return self._key

    @property
    def mode(self):
        return self._mode

    def set_media(self, key, source, duration_ms, user_agent=""):
        if key != self._key:
            self.reset()
            self._key = key
        self._source = source
        self._ua = user_agent or ""
        step = bucket_step_ms(duration_ms)
        if step != self._step:                  # the duration became known: new slots
            self._step = step
            self._cache.clear()
            self._failed.clear()
        if self._mode is None:
            self._mode = self._choose_mode()

    def reset(self):
        """Forget the current media: empty cache, drop the queued wish, stop the running job."""
        self._gen += 1
        self._key = ""
        self._source = ""
        self._mode = None
        self._cache.clear()
        self._failed.clear()
        self._fails = 0
        self._wish = None
        self._grab_wait = None
        self._throttle.stop()
        if self._job is not None:
            self._job.cancel()

    def available(self):
        return self._mode not in (None, "off") and bool(self._source)

    def _choose_mode(self):
        ffmpeg = find_ffmpeg() if self._ffmpeg_override is None else self._ffmpeg_override
        if ffmpeg:
            self._ffmpeg = ffmpeg
            return "ffmpeg"
        if self._grabber is not None and self._grabber.available:
            return "mpv"
        return "off"

    # -- frames
    def bucket(self, ms):
        return int(max(0, ms) // self._step) * self._step

    def cached(self, bucket):
        pm = self._cache.get(bucket)
        if pm is not None:
            self._cache.move_to_end(bucket)
        return pm

    def nearest(self, bucket, reach=3):
        for k in range(1, reach + 1):
            for b in (bucket - k * self._step, bucket + k * self._step):
                pm = self._cache.get(b)
                if pm is not None:
                    return pm
        return None

    def is_failed(self, bucket):
        return bucket in self._failed

    def request(self, bucket):
        if not self.available() or bucket in self._cache or bucket in self._failed:
            return
        self._wish = bucket                     # the single pending slot: the newest wish wins
        self._kick()

    def shutdown(self):
        self._closed = True
        self._throttle.stop()
        self._wish = None
        if self._job is not None:
            self._job.cancel()
        self._pool.clear()
        self._pool.waitForDone(2000)

    # -- workers
    def _busy(self):
        if self._mode == "ffmpeg":
            return self._job is not None
        if self._grab_wait is not None and time.monotonic() - self._grab_wait[1] > GRAB_LOST_S:
            self._grab_wait = None              # the hidden libmpv never answered: move on
        return self._grab_wait is not None

    def _kick(self):
        """Dispatch the pending wish now if the throttle and the worker allow it, else later.
        A finished frame kicks again, so frames keep streaming while the mouse moves."""
        bucket = self._wish
        if self._closed or bucket is None:
            return
        if bucket in self._cache or bucket in self._failed or not self.available():
            self._wish = None
            return
        if self._busy():
            return                              # the frame in flight kicks when it lands
        wait_ms = THROTTLE_MS - (time.monotonic() - self._last_dispatch) * 1000.0
        if wait_ms > 0:
            if not self._throttle.isActive():
                self._throttle.start(int(wait_ms) + 1)
            return
        self._throttle.stop()
        self._wish = None
        self._dispatch(bucket)

    def _dispatch(self, bucket):
        now = time.monotonic()
        self._last_dispatch = now
        self.dispatch_times.append(now)
        self.stats["requests"] += 1
        if self._mode == "ffmpeg":
            timeout = REMOTE_TIMEOUT if is_remote(self._source) else LOCAL_TIMEOUT
            cmd = ffmpeg_command(self._ffmpeg, self._source, bucket / 1000.0, self._ua)
            self._job = _FfmpegJob(self._bridge, self._gen, bucket, cmd, timeout)
            self._pool.start(self._job)
        elif self._mode == "mpv":
            self._grab_wait = (bucket, now)
            self._grabber.preview(self._source, bucket)

    def _on_done(self, job, generation, bucket, image, cancelled):
        if job is self._job:
            self._job = None
        if self._closed:
            return
        if generation == self._gen and not cancelled:
            if not image.isNull():
                self._fails = 0
                self.stats["ffmpeg"] += 1
                self._store(bucket, QPixmap.fromImage(image))
            else:
                self._fail(bucket)
        self._kick()

    def _on_grabbed(self, path, bucket, image):
        if self._closed or self._mode != "mpv" or path != self._source:
            return
        self._grab_wait = None
        self._fails = 0
        self.stats["mpv"] += 1
        self._store(bucket, QPixmap.fromImage(image.convertToFormat(QImage.Format_ARGB32_Premultiplied)))
        self._kick()

    def _on_grab_failed(self, path, bucket):
        if self._closed or self._mode != "mpv" or path != self._source:
            return
        self._grab_wait = None
        if self._grabber is not None and not self._grabber.available:
            self._mode = "off"                  # no libmpv to fall back on
        self._fail(bucket)
        self._kick()

    def _store(self, bucket, pm):
        self._cache[bucket] = pm
        self._cache.move_to_end(bucket)
        while len(self._cache) > CACHE_SIZE:
            self._cache.popitem(last=False)
        self.ready.emit(self._key, bucket, pm)

    def _fail(self, bucket):
        self._failed.add(bucket)
        self._fails += 1
        if self._fails >= MAX_FAILS:
            self._fails = 0
            self._failed.clear()
            if self._mode == "ffmpeg" and self._grabber is not None and self._grabber.available:
                self._mode = "mpv"              # this media defeats ffmpeg: the hidden libmpv
            else:
                self._mode = "off"              # nothing works here: the time bubble alone
        self.failed.emit(self._key, bucket)
