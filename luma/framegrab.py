"""Small pictures of videos, made off the GUI thread.

FrameGrabber
    A second, hidden libmpv instance on its own daemon thread (no window, no sound, no
    hardware decoding, scaled to THUMB_W wide by mpv itself). It answers two kinds of request:
      preview(path, ms)   - a seek bar frame when there is no ffmpeg (thumbs.VideoThumbnailProvider
                            asks; it also keeps the cache); only the newest one counts
      thumb(path, ms, key)- a home-screen thumbnail; queued, saved to the disk cache as JPEG
    A keyframe seek plus `screenshot-raw` takes ~20 ms for a 1080p file. The instance is
    started on first use and shut down again after IDLE_S seconds without work.

YouTube
    storyboard_from_info()  - yt-dlp lists "storyboard" formats: sprite sheets of small frames
                              (the pictures YouTube's own seek bar shows). No video is fetched.
    StoryboardLoader        - downloads a sprite sheet on demand and cuts out the tile.
    WebThumbLoader          - downloads i.ytimg.com thumbnails for the home screen.

Seek previews are cached in memory by thumbs.VideoThumbnailProvider, thumbnails on disk.
"""

import collections
import hashlib
import os
import threading
import time
import urllib.request

from PyQt5.QtCore import QObject, QRect, QStandardPaths, pyqtSignal
from PyQt5.QtGui import QImage

THUMB_W = 192
IDLE_S = 30.0
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LumaPlayer"


def cache_dir(sub="thumbs"):
    base = QStandardPaths.writableLocation(QStandardPaths.CacheLocation) or os.path.join(
        os.path.expanduser("~"), ".cache", "LumaPlayer")
    path = os.path.join(base, sub)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


def thumb_key(target, ms=0):
    return hashlib.sha1(("%s|%d" % (target, int(ms) // 60000)).encode("utf-8")).hexdigest()[:24]


def thumb_path(key):
    return os.path.join(cache_dir(), key + ".jpg")


def preview_bucket(duration_ms):
    """How far apart cached preview frames are: ~200 per video, between 2 and 20 seconds."""
    if duration_ms <= 0:
        return 5000
    return int(max(2000, min(20000, duration_ms / 200.0)))


def _image_from_raw(res):
    """mpv's screenshot-raw result (bgr0 / bgra) -> an independent QImage."""
    if not isinstance(res, dict):
        return None
    try:
        w, h, stride = int(res["w"]), int(res["h"]), int(res["stride"])
        data = res["data"]
    except (KeyError, TypeError, ValueError):
        return None
    if w <= 0 or h <= 0 or not data:
        return None
    fmt = QImage.Format_ARGB32 if str(res.get("format")) == "bgra" else QImage.Format_RGB32
    return QImage(bytes(data), w, h, stride, fmt).copy()   # copy: own the pixels


class _Bridge(QObject):
    preview_ready = pyqtSignal(str, int, QImage)        # (path, bucket ms, image)
    preview_failed = pyqtSignal(str, int)                # (path, bucket ms)
    thumb_ready = pyqtSignal(str, str)                   # (key, jpeg path)


class FrameGrabber:
    """See the module doc. All methods are called from the GUI thread; results arrive as Qt
    signals on `self.signals`."""

    def __init__(self, mpv_module=None):
        self.signals = _Bridge()
        self._mpv_module = mpv_module
        self._lock = threading.Condition()
        self._preview = None              # (path, ms) newest preview wish
        self._jobs = collections.deque()  # (path, ms, key)
        self._queued = set()
        self._thread = None
        self._quit = False
        self.available = True

    # -- requests
    def preview(self, path, bucket_ms):
        if not path:
            return
        if not self.available:
            self.signals.preview_failed.emit(path, int(bucket_ms))
            return
        with self._lock:
            self._preview = (path, int(bucket_ms))
            self._lock.notify()
        self._ensure_thread()

    def thumb(self, path, ms, key):
        if not self.available or not path or key in self._queued:
            return
        if os.path.exists(thumb_path(key)):
            self.signals.thumb_ready.emit(key, thumb_path(key))
            return
        with self._lock:
            self._queued.add(key)
            self._jobs.append((path, int(ms), key))
            self._lock.notify()
        self._ensure_thread()

    def shutdown(self):
        with self._lock:
            self._quit = True
            self._lock.notify()

    # -- worker
    def _ensure_thread(self):
        if self._thread is None or not self._thread.is_alive():
            self._quit = False
            self._thread = threading.Thread(target=self._run, name="luma-framegrab", daemon=True)
            self._thread.start()

    def _new_player(self):
        mpv = self._mpv_module
        if mpv is None:
            import mpv as mpv_mod
            mpv = mpv_mod
        player = mpv.MPV(vo="null", ao="null", aid="no", sid="no", pause=True, keep_open="yes",
                         hwdec="no", vf="scale=%d:-2" % THUMB_W, hr_seek="no", osc=False, ytdl=False,
                         input_default_bindings=False, cache="no", demuxer_readahead_secs=1,
                         vd_lavc_skiploopfilter="all", vd_lavc_fast=True, load_scripts=False)
        restart = threading.Event()

        @player.event_callback("playback-restart")
        def _restart(_event):
            restart.set()

        player._luma_restart = restart
        return player

    def _grab(self, player, state, path, ms):
        restart = player._luma_restart
        if state.get("path") != path:
            restart.clear()
            player.loadfile(path, "replace")
            if not restart.wait(5.0):
                state["path"] = None
                return None
            state["path"] = path
        restart.clear()
        player.seek(max(0.0, ms / 1000.0), "absolute", "keyframes")
        if not restart.wait(3.0):
            return None
        try:
            return _image_from_raw(player.command("screenshot-raw", "video"))
        except Exception:
            return None

    def _run(self):
        player, state = None, {}
        idle_since = time.monotonic()
        try:
            while True:
                with self._lock:
                    while not self._quit and self._preview is None and not self._jobs:
                        left = IDLE_S - (time.monotonic() - idle_since)
                        if left <= 0:
                            return
                        self._lock.wait(left)
                    if self._quit:
                        return
                    if self._preview is not None:
                        kind, (path, ms) = "preview", self._preview
                        self._preview = None
                        key = None
                    else:
                        kind = "thumb"
                        path, ms, key = self._jobs.popleft()
                if player is None:
                    try:
                        player = self._new_player()
                    except Exception:
                        self.available = False       # no libmpv here: previews quietly off
                        if kind == "preview":
                            self.signals.preview_failed.emit(path, ms)
                        return
                image = self._grab(player, state, path, ms)
                idle_since = time.monotonic()
                if image is None or image.isNull():
                    if key:
                        self._queued.discard(key)
                    elif kind == "preview":
                        self.signals.preview_failed.emit(path, ms)
                    continue
                if kind == "preview":
                    self.signals.preview_ready.emit(path, ms, image)
                else:
                    out = thumb_path(key)
                    if image.save(out, "JPG", 82):
                        self.signals.thumb_ready.emit(key, out)
                    self._queued.discard(key)
        finally:
            if player is not None:
                try:
                    player.terminate()
                except Exception:
                    pass


# ---------------------------------------------------------------- YouTube storyboards
def storyboard_from_info(info, want_w=THUMB_W):
    """yt-dlp info -> {"w", "h", "rows", "cols", "tile_ms", "fragments": [(start_ms, dur_ms, url)]}.

    The storyboard whose tiles are closest to `want_w` wide is picked (YouTube offers several)."""
    best, best_score = None, None
    for fmt in (info or {}).get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        note = str(fmt.get("format_note") or "").lower()
        if "storyboard" not in note and str(fmt.get("protocol")) != "mhtml":
            continue
        frags = fmt.get("fragments") or []
        try:
            w, h = int(fmt.get("width") or 0), int(fmt.get("height") or 0)
            rows, cols = int(fmt.get("rows") or 0), int(fmt.get("columns") or 0)
        except (TypeError, ValueError):
            continue
        if not frags or w <= 0 or h <= 0 or rows <= 0 or cols <= 0:
            continue
        score = abs(w - want_w)
        if best_score is None or score < best_score:
            best, best_score = (fmt, w, h, rows, cols, frags), score
    if best is None:
        return None
    fmt, w, h, rows, cols, frags = best
    out, start = [], 0.0
    for frag in frags:
        try:
            dur = float(frag.get("duration") or 0.0)
        except (TypeError, ValueError):
            dur = 0.0
        url = frag.get("url") or ""
        if not url and fmt.get("fragment_base_url") and frag.get("path"):
            url = fmt["fragment_base_url"] + frag["path"]
        if url and dur > 0:
            out.append((int(start * 1000), int(dur * 1000), str(url)))
        start += dur
    if not out:
        return None
    try:
        fps = float(fmt.get("fps") or 0.0)
    except (TypeError, ValueError):
        fps = 0.0
    tile_ms = int(1000.0 / fps) if fps > 0 else int(out[0][1] / float(rows * cols))
    return {"w": w, "h": h, "rows": rows, "cols": cols, "tile_ms": max(1, tile_ms), "fragments": out}


def storyboard_tile(board, ms):
    """(fragment url, QRect of the tile in the sprite sheet) for a moment, or None."""
    if not board:
        return None
    for start, dur, url in board["fragments"]:
        if start <= ms < start + dur or (url == board["fragments"][-1][2] and ms >= start):
            index = int(max(0, ms - start) // board["tile_ms"])
            index = min(index, board["rows"] * board["cols"] - 1)
            row, col = divmod(index, board["cols"])
            return url, QRect(col * board["w"], row * board["h"], board["w"], board["h"])
    return None


class _SpriteBridge(QObject):
    sprite_ready = pyqtSignal(str)       # url
    sprite_failed = pyqtSignal(str)      # url


class StoryboardLoader:
    """Downloads sprite sheets on a daemon thread, newest wish first; tiles are cut on demand."""

    MAX_SHEETS = 24

    def __init__(self):
        self.signals = _SpriteBridge()
        self._sheets = collections.OrderedDict()   # url -> QImage
        self._lock = threading.Condition()
        self._wanted = []                          # newest last
        self._failed = set()
        self._thread = None

    def tile(self, board, ms):
        """The tile as a QImage if its sheet is here; otherwise None (and the sheet is fetched)."""
        found = storyboard_tile(board, ms)
        if found is None:
            return None
        url, rect = found
        sheet = self._sheets.get(url)
        if sheet is None:
            self._want(url)
            return None
        self._sheets.move_to_end(url)
        return sheet.copy(rect)

    def failed(self, board, ms):
        """True when the sheet holding `ms` could not be downloaded (show the time bubble alone)."""
        found = storyboard_tile(board, ms)
        return found is None or found[0] in self._failed

    def clear(self):
        with self._lock:
            self._wanted = []

    def _want(self, url):
        if url in self._failed:
            return
        with self._lock:
            if url in self._wanted:
                self._wanted.remove(url)
            self._wanted.append(url)
            del self._wanted[:-3]                  # only the last few hover positions matter
            self._lock.notify()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="luma-storyboard", daemon=True)
            self._thread.start()

    def _run(self):
        while True:
            with self._lock:
                if not self._wanted:
                    self._lock.wait(20.0)
                    if not self._wanted:
                        return
                url = self._wanted.pop()
            if url in self._sheets:
                continue
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = resp.read(4 * 1024 * 1024)
                image = QImage.fromData(data)
            except Exception:
                image = QImage()
            if image.isNull():
                self._failed.add(url)
                self.signals.sprite_failed.emit(url)
                continue
            self._sheets[url] = image
            while len(self._sheets) > self.MAX_SHEETS:
                self._sheets.popitem(last=False)
            self.signals.sprite_ready.emit(url)


class _WebBridge(QObject):
    ready = pyqtSignal(str, str)         # (key, path)


class WebThumbLoader:
    """i.ytimg.com thumbnails for the home screen, saved to the disk cache."""

    def __init__(self):
        self.signals = _WebBridge()
        self._lock = threading.Condition()
        self._jobs = collections.deque()
        self._queued = set()
        self._thread = None

    def fetch(self, url, key):
        path = thumb_path(key)
        if os.path.exists(path):
            self.signals.ready.emit(key, path)
            return
        if key in self._queued or not url:
            return
        with self._lock:
            self._queued.add(key)
            self._jobs.append((url, key))
            self._lock.notify()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="luma-webthumb", daemon=True)
            self._thread.start()

    def _run(self):
        while True:
            with self._lock:
                if not self._jobs:
                    self._lock.wait(15.0)
                    if not self._jobs:
                        return
                url, key = self._jobs.popleft()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = resp.read(2 * 1024 * 1024)
                image = QImage.fromData(data)
                if not image.isNull():
                    path = thumb_path(key)
                    if image.scaledToWidth(min(image.width(), 320)).save(path, "JPG", 85):
                        self.signals.ready.emit(key, path)
            except Exception:
                pass
            self._queued.discard(key)
