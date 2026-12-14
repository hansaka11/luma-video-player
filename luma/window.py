"""The main window: wires the widgets, overlays and playback together, and owns the app's state."""

import locale
import logging
import math
import os
import queue
import subprocess
import sys
import threading

from PyQt5.QtCore import QEvent, QObject, QPoint, QSettings, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QKeySequence, QResizeEvent
from PyQt5.QtWidgets import (
    QAbstractButton,
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QShortcut,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, ORG_NAME, __version__
from .config import ASPECTS, DEFAULT_SUB_SIZE, REPEAT_OFF, SUB_SIZES
from .equalizer import AudioEqualizerDialog, build_mpv_af
from .icons import make_app_icon
from .immersive import ImmersiveMixin
from .keys import bind_shortcuts
from .layout import Veil
from .motion import Glide, Motion, clamp, damp
from .overlay import FloatingBar, FxOverlay, MiniProgress
from .playback import PlaybackMixin
from .stage import VideoSurface
from .features import FeaturesMixin
from .frameless import FramelessMixin
from .power import PowerMixin
from .premium import PremiumMixin
from .store import Library
from .streams import chapters_from_info, chapters_from_mpv, is_real_title, is_stream_url, looks_like_url_junk, stream_titles
from .subtitles import pick_caption_track
from .subs_mixin import UNSET, SubtitleMixin
from .theme import THEMES
from .ui_build import BuildMixin
from .updater import (
    UpdateCheckWorker,
    UpdateDetailsDialog,
    UpdateDownloadWorker,
    UpdateNotificationBanner,
    installer_path,
    is_frozen,
    launch_installer,
)
from .util import AUDIO_EXTS, keep_awake
from .audiotap import AudioBandSource, LoopbackCapture, MpvBandTap, tap_filter
from .framegrab import storyboard_from_info
from .visualizer import AudioVisualizerWidget
from .youtube import YouTubeDialog, find_ytdlp_executable

APP_VERSION = str(__version__)
log = logging.getLogger("luma")


LIBMPV_NAMES = ("libmpv-2.dll", "mpv-2.dll", "mpv-1.dll")


def _dll_folders():
    """Where libmpv-2.dll may be, most trusted first: the folder of LumaPlayer.exe and the
    PyInstaller bundle (frozen), or the project folder (from source). Never the current working
    folder: that is wherever the user double-clicked a file (Downloads ...), and a DLL planted
    there must not be loaded."""
    folders = []
    if getattr(sys, "frozen", False):
        folders.append(os.path.dirname(os.path.abspath(sys.executable)))
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        folders.append(meipass)
    here = os.path.dirname(os.path.abspath(__file__))
    folders += [os.path.dirname(here), here]
    out = []
    for folder in folders:
        folder = os.path.normcase(os.path.abspath(folder))
        if folder not in out and os.path.isdir(folder):
            out.append(folder)
    return out


_DLL_DIR_HANDLES = []          # os.add_dll_directory() handles: kept so the folders stay registered


def _prepare_mpv_dll():
    """Make libmpv-2.dll (and anything it loads) findable on any PC: every app folder goes on the
    DLL search path and at the front of PATH (python-mpv looks there), Unicode and spaces in the
    path included. player.py did the same before anything was imported; doing it here too keeps
    `python -m luma.window` and tests working."""
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    known = {os.path.normcase(part) for part in path_parts if part}
    front = []
    for folder in _dll_folders():
        if os.path.normcase(folder) not in known:
            front.append(folder)
        if hasattr(os, "add_dll_directory"):
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(folder))
            except OSError:
                pass
    if front:
        os.environ["PATH"] = os.pathsep.join(front + path_parts)


def _describe_dll_error(exc):
    """A reason a person can act on, from a Windows loader error."""
    code = getattr(exc, "winerror", None)
    if code == 193:
        return "libmpv-2.dll is for a different processor type (32-bit / 64-bit) than Luma Player"
    if code == 126:
        return "libmpv-2.dll or a file it needs could not be found"
    if code == 127:
        return "libmpv-2.dll is too old for this version of Luma Player"
    if code in (5, 1260):
        return "Windows blocked libmpv-2.dll (antivirus or an app-control policy)"
    return str(exc) or exc.__class__.__name__


def _preload_libmpv():
    """Load libmpv-2.dll by its full path before python-mpv asks for it, so the copy shipped with
    Luma is the one used (not another mpv on PATH). Returns (path, reason): reason is "" when it
    loaded, else why not."""
    if sys.platform != "win32":
        return "", ""
    import ctypes

    last = ""
    for folder in _dll_folders():
        for name in LIBMPV_NAMES:
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            try:
                ctypes.CDLL(path)          # full path: its own folder is searched for its dependencies
                return path, ""
            except OSError as exc:
                last = _describe_dll_error(exc)
    return "", last or "libmpv-2.dll was not found next to Luma Player"


_prepare_mpv_dll()
LIBMPV_PATH, _LIBMPV_LOAD_ERR = _preload_libmpv()
try:
    locale.setlocale(locale.LC_NUMERIC, "C")
except locale.Error:
    pass

try:
    import mpv
except Exception as _mpv_import_error:  # pragma: no cover - depends on the PC
    mpv = None
    _MPV_IMPORT_ERR = _LIBMPV_LOAD_ERR or _describe_dll_error(_mpv_import_error)
else:
    _MPV_IMPORT_ERR = None


class MpvPlayerBackend(QObject):
    """Thread-safe PyQt5 adapter around libmpv (python-mpv) for universal & YouTube playback."""

    StoppedState = 0
    PlayingState = 1
    PausedState = 2

    # Same numbers as QMediaPlayer.MediaStatus: playback.py compares these statuses with the
    # QMediaPlayer names. (They used to be one lower, so a finished file read as "buffered" and
    # never advanced the playlist, while a broken file read as "finished".)
    UnknownMediaStatus = 0
    NoMedia = 1
    LoadingMedia = 2
    LoadedMedia = 3
    StalledMedia = 4
    BufferingMedia = 5
    BufferedMedia = 6
    EndOfMedia = 7
    InvalidMedia = 8

    NoError = 0
    ResourceError = 1
    FormatError = 2

    positionChanged = pyqtSignal(int)
    _position_pulse = pyqtSignal()    # mpv's thread -> the GUI thread: "a newer position is waiting"
    _streamResolved = pyqtSignal(int, str, str, str, str)  # (gen, video_url, audio_url, title, user_agent)
    _streamFailed = pyqtSignal(int, str)                   # (gen, fallback_page_url)
    durationChanged = pyqtSignal(int)
    stateChanged = pyqtSignal(int)
    mediaStatusChanged = pyqtSignal(int)
    error = pyqtSignal(int)
    metaDataChanged = pyqtSignal()
    videoAvailableChanged = pyqtSignal(bool)
    tracksChanged = pyqtSignal()                 # mpv's track-list changed (audio / subtitle choice)
    chaptersChanged = pyqtSignal(list)           # [(start_ms, end_ms, title), ...]
    streamInfoReady = pyqtSignal(dict)           # yt-dlp info of the stream now loading (captions ...)
    screenshotTaken = pyqtSignal(str, bool)      # (path, saved)
    _streamInfo = pyqtSignal(int, dict)          # resolver thread -> GUI thread
    _mpvChapters = pyqtSignal(list)              # mpv thread -> GUI thread
    audioBands = pyqtSignal(list, float)         # live band levels for the visualizer (tap thread -> GUI)
    tapStatus = pyqtSignal(str)                  # "live" | "off" | "failed"

    def __init__(self, video_widget, parent=None):
        super().__init__(parent)
        if mpv is None:
            raise RuntimeError(_MPV_IMPORT_ERR or "libmpv could not be loaded")

        self._video_widget = video_widget
        self._state = self.StoppedState
        self._status = self.NoMedia
        self._path = ""
        self._active_file = False
        self._stopped = False
        self._eof_reached = False
        self._stopping = False
        self._stream_gen = 0
        self._pending_audio_url = ""
        self._yt_quality = "1080"
        self._time_pos_sec = 0.0
        self._duration_sec = 0.0
        self._width = 0
        self._height = 0
        self._tracks = []
        self._video_codec = ""
        self._audio_codec = ""
        self._sample_rate = 0
        self._channels = ""
        self._fps = 0.0
        self._media_title = ""
        self._force_audio_only = False
        self._error_string = ""
        self._chapters = []
        self._stream_chapters = False   # True while the chapters came from yt-dlp (mpv has none for a CDN URL)
        self._shutting_down = False
        self._pos_pending = False
        self._position_pulse.connect(self._deliver_position)
        self._streamResolved.connect(self._on_stream_resolved)
        self._streamFailed.connect(self._on_stream_failed)
        self._streamInfo.connect(self._on_stream_info)
        self._mpvChapters.connect(self._on_mpv_chapters)

        wid = str(int(video_widget.winId()))
        ytdl_exe = find_ytdlp_executable()
        mpv_opts = dict(
            wid=wid,
            vo="gpu,direct3d",
            hwdec="auto-safe",
            keep_open="yes",
            idle="yes",
            force_window="yes",
            osc=False,
            osd_level=0,
            input_default_bindings=False,
            input_vo_keyboard=False,
            cursor_autohide="no",
            sid="no",
            ytdl=True,
            ytdl_format="bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        )
        if ytdl_exe:
            mpv_opts["script_opts"] = f"ytdl_hook-ytdl_path={ytdl_exe}"

        self.mpv = mpv.MPV(**mpv_opts)
        self._cmd_queue = queue.Queue()
        self._zoom_lock = threading.Lock()
        self._zoom_pending = None
        # the audio filter list is shared: the equalizer's chain, then the visualizer's band tap
        self._eq_af = ""
        self._tap_on = False
        self._tap_perchannel = True
        self._tap_broken = False
        self._tap = MpvBandTap(self.mpv, self.audioBands.emit)
        self._cmd_thread = threading.Thread(
            target=self._command_worker, name="luma-mpv-cmd", daemon=True
        )
        self._cmd_thread.start()
        self._register_observers()

    def _enqueue_cmd(self, item):
        if not self._shutting_down:
            self._cmd_queue.put(item)

    def _command_worker(self):
        """Executes all mpv commands sequentially off the GUI thread so Win32 HWND never deadlocks."""
        while not self._shutting_down:
            try:
                cmd = self._cmd_queue.get(timeout=0.25)
            except queue.Empty:
                continue

            if cmd is None or self._shutting_down:
                break

            op = cmd[0]
            try:
                if op == "load":
                    _, target_url, gen, user_agent, media_title = cmd
                    if gen != self._stream_gen or not self._active_file:
                        continue
                    if user_agent:
                        self.mpv.user_agent = user_agent
                    # mpv names a URL after its last path segment ("videoplayback?expire=...");
                    # pin the real title for streams and clear it again for local files
                    try:
                        self.mpv.force_media_title = media_title or ""
                    except Exception:
                        pass
                    # aid/sid are options in mpv and would carry over to the next file:
                    # every file starts with its default audio track and embedded subtitles off
                    try:
                        self.mpv.aid = "auto"
                        self.mpv.sid = "no"
                        if self._force_audio_only:
                            self.mpv.vid = "no"     # audio-only YouTube: never decode a picture
                    except Exception:
                        pass
                    self.mpv.mute = False
                    self.mpv.pause = False
                    self.mpv.loadfile(target_url, "replace")

                elif op == "seek":
                    _, sec, gen = cmd
                    while True:
                        try:
                            nxt = self._cmd_queue.get_nowait()
                        except queue.Empty:
                            break
                        if nxt is None:
                            return
                        if nxt[0] == "seek" and nxt[2] == gen:
                            sec = nxt[1]
                        else:
                            self._cmd_queue.put(nxt)
                            break
                    if gen != self._stream_gen or not self._active_file:
                        continue
                    prec = "keyframes" if sec <= 0.05 else "exact"
                    self.mpv.seek(sec, reference="absolute", precision=prec)

                elif op == "pause":
                    _, paused_val, gen = cmd
                    if gen != self._stream_gen or not self._active_file:
                        continue
                    if not paused_val:
                        self.mpv.mute = False
                    self.mpv.pause = bool(paused_val)

                elif op == "stop":
                    _, unload, gen = cmd
                    if gen != self._stream_gen:
                        continue
                    self.mpv.mute = True
                    self.mpv.pause = True
                    if not unload and self._active_file:
                        self.mpv.seek(0.0, reference="absolute", precision="keyframes")

                elif op == "yt_quality":
                    _, vid_val, fmt_val = cmd
                    self.mpv.vid = vid_val
                    self.mpv.ytdl_format = fmt_val

                elif op == "audio_add":
                    _, audio_url, gen = cmd
                    if gen != self._stream_gen or not self._active_file:
                        continue
                    self.mpv.command("audio-add", audio_url, "select")

                elif op == "prop":
                    _, prop_name, prop_val = cmd
                    setattr(self.mpv, prop_name, prop_val)

                elif op == "af_apply":
                    self._apply_af_chain()

                elif op == "aspect":
                    _, keep, override = cmd
                    try:
                        self.mpv.keepaspect = bool(keep)
                    except Exception:
                        pass
                    try:
                        self.mpv.video_aspect_override = override
                    except Exception:
                        # mpv before 0.33 spells "no override" as -1
                        if override == "no":
                            try:
                                self.mpv.video_aspect_override = "-1"
                            except Exception:
                                pass

                elif op == "zoom":
                    # only the newest zoom / pan matters: a drag sends dozens, mpv applies the last
                    with self._zoom_lock:
                        value, self._zoom_pending = self._zoom_pending, None
                    if value is not None:
                        zoom, pan_x, pan_y = value
                        self.mpv.video_zoom = math.log2(max(1.0, zoom))
                        self.mpv.video_pan_x = float(pan_x)
                        self.mpv.video_pan_y = float(pan_y)

                elif op == "frame_step":
                    _, forward, fallback_sec, gen = cmd
                    if gen != self._stream_gen or not self._active_file:
                        continue
                    try:
                        self.mpv.command("frame-step" if forward else "frame-back-step")
                    except Exception:
                        # no frame stepping in this build / stream: an exact seek by one frame
                        self.mpv.pause = True
                        self.mpv.seek(max(0.0, fallback_sec), "absolute+exact")

                elif op == "screenshot":
                    _, out_path = cmd
                    saved = False
                    try:
                        # "video": the decoded frame at its own resolution, no subtitles, no OSD
                        self.mpv.command("screenshot-to-file", out_path, "video")
                        saved = os.path.isfile(out_path)
                    except Exception:
                        saved = False
                    self.screenshotTaken.emit(out_path, saved)
            except Exception:
                pass

    def _register_observers(self):
        @self.mpv.property_observer("time-pos")
        def _on_time_pos(_name, value):
            if (
                self._shutting_down
                or self._stopping
                or self._stopped
                or not self._active_file
                or value is None
            ):
                return
            self._time_pos_sec = max(0.0, float(value))
            if not self._pos_pending:
                self._pos_pending = True
                self._position_pulse.emit()

        @self.mpv.property_observer("duration")
        def _on_duration(_name, value):
            if self._shutting_down or self._stopping or not self._active_file or value is None:
                return
            sec = max(0.0, float(value))
            if sec > 0:
                self._duration_sec = sec
                self.durationChanged.emit(int(round(sec * 1000.0)))

        @self.mpv.property_observer("pause")
        def _on_pause(_name, paused):
            if (
                self._shutting_down
                or self._stopping
                or self._stopped
                or not self._active_file
                or self._eof_reached
            ):
                return
            new_state = self.PausedState if paused else self.PlayingState
            if new_state != self._state:
                self._state = new_state
                self.stateChanged.emit(new_state)

        @self.mpv.property_observer("eof-reached")
        def _on_eof(_name, reached):
            if (
                self._shutting_down
                or self._stopping
                or self._stopped
                or not self._active_file
            ):
                return
            if reached and not self._eof_reached:
                self._eof_reached = True
                self._status = self.EndOfMedia
                self._state = self.StoppedState
                self.mediaStatusChanged.emit(self.EndOfMedia)
                self.stateChanged.emit(self.StoppedState)

        @self.mpv.property_observer("width")
        def _on_width(_name, value):
            if self._shutting_down or self._stopping or not self._active_file or not value:
                return
            w = int(value)
            if w > 0 and w != self._width:
                self._width = w
                if self._height > 0:
                    self.videoAvailableChanged.emit(not self.isAudioOnly())
                    self.metaDataChanged.emit()

        @self.mpv.property_observer("height")
        def _on_height(_name, value):
            if self._shutting_down or self._stopping or not self._active_file or not value:
                return
            h = int(value)
            if h > 0 and h != self._height:
                self._height = h
                if self._width > 0:
                    self.videoAvailableChanged.emit(not self.isAudioOnly())
                    self.metaDataChanged.emit()

        @self.mpv.property_observer("track-list")
        def _on_track_list(_name, tracks):
            if self._shutting_down:
                return
            self._tracks = list(tracks) if tracks else []
            self.tracksChanged.emit()

        @self.mpv.property_observer("chapter-list")
        def _on_chapter_list(_name, chapters):
            if self._shutting_down:
                return
            self._mpvChapters.emit(list(chapters) if chapters else [])

        @self.mpv.event_callback("file-loaded")
        def _on_file_loaded(_event):
            if self._shutting_down or self._stopping or not self._active_file:
                return
            pending_audio = self._pending_audio_url
            self._pending_audio_url = ""
            if pending_audio:
                self._enqueue_cmd(("audio_add", pending_audio, self._stream_gen))
            self._refresh_metadata()
            if self._duration_sec > 0:
                self.durationChanged.emit(int(round(self._duration_sec * 1000.0)))
            self.videoAvailableChanged.emit(self.isVideoAvailable())
            self.metaDataChanged.emit()
            self._status = self.BufferedMedia
            self.mediaStatusChanged.emit(self.BufferedMedia)
            if self._stopped:
                return
            try:
                paused = bool(self.mpv.pause)
            except Exception:
                paused = False
            new_state = self.PausedState if paused else self.PlayingState
            self._state = new_state
            self.stateChanged.emit(new_state)

        @self.mpv.event_callback("end-file")
        def _on_end_file(event):
            if self._shutting_down or self._stopping or not self._active_file:
                return
            data = getattr(event, "data", None)
            reason = getattr(data, "reason", None) if data is not None else None
            if reason == 4 or str(reason).lower() == "error":
                err_code = getattr(data, "error", -1)
                self._active_file = False
                self._error_string = "Unable to decode media stream (code %s)" % err_code
                self._status = self.InvalidMedia
                self._state = self.StoppedState
                self.error.emit(self.FormatError)
                self.mediaStatusChanged.emit(self.InvalidMedia)
                self.stateChanged.emit(self.StoppedState)

    def _deliver_position(self):
        self._pos_pending = False
        if self._shutting_down or self._stopping or self._stopped or not self._active_file:
            return
        self.positionChanged.emit(int(round(self._time_pos_sec * 1000.0)))

    def _refresh_metadata(self):
        if not self._active_file or self._stopping:
            return
        if is_stream_url(self._path):
            # For a stream mpv only knows the CDN URL, so its media-title is that URL's file
            # name + query string. The registry (filled from yt-dlp) has the real title.
            registered = stream_titles().title_for(self._path)
            if registered:
                self._media_title = registered
            else:
                try:
                    title = str(self.mpv.media_title or "")
                    if is_real_title(title):
                        self._media_title = title
                except Exception:
                    pass
        else:
            try:
                title = self.mpv.media_title
                if title and not looks_like_url_junk(title):
                    self._media_title = str(title)
            except Exception:
                pass
        try:
            dur = self.mpv.duration
            if dur is not None and dur > 0:
                self._duration_sec = float(dur)
        except Exception:
            pass
        try:
            w = self.mpv.width
            h = self.mpv.height
            if w and h:
                self._width, self._height = int(w), int(h)
        except Exception:
            pass
        try:
            codec = self.mpv.video_codec
            if codec:
                self._video_codec = str(codec).split()[0]
        except Exception:
            pass
        try:
            fps = self.mpv.container_fps or self.mpv.estimated_vf_fps
            if fps:
                self._fps = float(fps)
        except Exception:
            pass
        try:
            acodec = self.mpv.audio_codec_name or self.mpv.audio_codec
            if acodec:
                self._audio_codec = str(acodec).split()[0].upper()
        except Exception:
            pass
        try:
            aparams = self.mpv.audio_params or {}
            if isinstance(aparams, dict):
                sr = aparams.get("samplerate")
                if sr:
                    self._sample_rate = int(sr)
                ch = aparams.get("hr-channels") or aparams.get("channels")
                if ch:
                    self._channels = str(ch).capitalize()
        except Exception:
            pass

    # ----------------------------------------------------------------- transport API
    def setYouTubeQuality(self, quality):
        q = str(quality or "1080").lower()
        self._yt_quality = q
        if q == "audio":
            self._force_audio_only = True
            self._enqueue_cmd(("yt_quality", "no", "bestaudio/best"))
        elif q == "best":
            self._force_audio_only = False
            self._enqueue_cmd(("yt_quality", "auto", "bestvideo+bestaudio/best"))
        else:
            try:
                h = int(q)
            except (TypeError, ValueError):
                h = 1080
            self._force_audio_only = False
            self._enqueue_cmd(
                ("yt_quality", "auto", f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best")
            )

    def setMedia(self, path):
        if hasattr(path, "isNull"):
            if path.isNull():
                path = ""
            else:
                url = path.canonicalUrl()
                path = url.toLocalFile() if url.isLocalFile() else url.toString()
        elif hasattr(path, "toLocalFile"):
            path = path.toLocalFile() if path.isLocalFile() else path.toString()
        elif path is None:
            path = ""
        else:
            path = str(path)

        if not path:
            self._path = ""
            self.stop(unload=True)
            self._status = self.NoMedia
            self.mediaStatusChanged.emit(self.NoMedia)
            return

        if not path.lower().startswith(("http://", "https://")):
            self._force_audio_only = False
            self._enqueue_cmd(("prop", "vid", "auto"))

        self._stream_gen += 1
        gen = self._stream_gen
        self._pending_audio_url = ""
        self._stream_video_url = ""     # what mpv really opens for a URL (seek previews read it too)
        self._stream_ua = ""
        self._path = path
        self._active_file = True
        self._stopped = False
        self._eof_reached = False
        self._error_string = ""
        self._media_title = ""
        self._time_pos_sec = 0.0
        self._duration_sec = 0.0
        self._width = 0
        self._height = 0
        self._tracks = []
        self._video_codec = ""
        self._audio_codec = ""
        self._sample_rate = 0
        self._channels = ""
        self._fps = 0.0
        self._chapters = []
        self._stream_chapters = False
        self.chaptersChanged.emit([])
        self.tracksChanged.emit()
        self._status = self.LoadingMedia
        self.mediaStatusChanged.emit(self.LoadingMedia)

        if self._path.lower().startswith(("http://", "https://")):
            self._resolve_youtube_stream(gen, self._path)
        else:
            self._enqueue_cmd(("load", self._path, gen, "", ""))

    def _resolve_youtube_stream(self, gen, page_url):
        """Resolves direct YouTube stream URLs in Python (avoids external yt-dlp.exe path issues in .exe builds)."""
        try:
            import yt_dlp
        except Exception:
            self._enqueue_cmd(("load", page_url, gen, "", stream_titles().title_for(page_url)))
            return

        q = self._yt_quality
        audio_only = self._force_audio_only
        if audio_only or q == "audio":
            # an audio-only stream (m4a / webm-opus); "best" is only a last resort for odd uploads
            fmt = "bestaudio[vcodec=none]/bestaudio/best"
        elif q == "best":
            fmt = "bestvideo+bestaudio/best"
        else:
            try:
                h = int(q)
            except (TypeError, ValueError):
                h = 1080
            fmt = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"

        def _worker():
            try:
                opts = {
                    "format": fmt,
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                }
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(page_url, download=False)

                if self._shutting_down or gen != self._stream_gen or not self._active_file:
                    return

                if isinstance(info, dict) and "entries" in info and info["entries"]:
                    info = info["entries"][0]

                title = str((info or {}).get("title") or "")
                # chapters and caption tracks ride along with the resolution (no second request)
                self._streamInfo.emit(gen, {
                    "page_url": page_url,
                    "chapters": chapters_from_info(info),
                    "caption": pick_caption_track(info),
                    "title": title,
                    # sprite sheets for the seek bar's preview (no video is fetched for them)
                    "storyboard": storyboard_from_info(info),
                    "thumbnail": str((info or {}).get("thumbnail") or ""),
                })
                headers = (info or {}).get("http_headers") or {}
                ua = str(headers.get("User-Agent") or "")

                req_formats = (info or {}).get("requested_formats") or []
                video_url = ""
                audio_url = ""

                if len(req_formats) >= 2 and not audio_only:
                    video_url = str(req_formats[0].get("url") or "")
                    audio_url = str(req_formats[1].get("url") or "")
                else:
                    video_url = str((info or {}).get("url") or "")

                # every URL of this stream (watch page, canonical page, CDN video + audio) -> title
                stream_titles().register(
                    title, page_url, (info or {}).get("webpage_url") or "",
                    (info or {}).get("original_url") or "", video_url, audio_url,
                )
                if video_url:
                    self._streamResolved.emit(gen, video_url, audio_url, title, ua)
                else:
                    self._streamFailed.emit(gen, page_url)
            except Exception:
                if not self._shutting_down and gen == self._stream_gen and self._active_file:
                    self._streamFailed.emit(gen, page_url)

        threading.Thread(target=_worker, name="luma-yt-resolve", daemon=True).start()

    def _on_stream_resolved(self, gen, video_url, audio_url, title, user_agent):
        if self._shutting_down or self._stopping or gen != self._stream_gen or not self._active_file:
            return
        if is_real_title(title):
            self._media_title = title
        title = self._media_title or stream_titles().title_for(self._path)
        self._pending_audio_url = audio_url or ""
        self._stream_video_url = video_url or ""
        self._stream_ua = user_agent or ""
        self._enqueue_cmd(("load", video_url, gen, user_agent, title))

    def _on_stream_failed(self, gen, fallback_url):
        if self._shutting_down or self._stopping or gen != self._stream_gen or not self._active_file:
            return
        self._pending_audio_url = ""
        self._enqueue_cmd(("load", fallback_url, gen, "", stream_titles().title_for(fallback_url)))

    # ------------------------------------------------------------ chapters
    def _on_stream_info(self, gen, data):
        if self._shutting_down or gen != self._stream_gen or not self._active_file:
            return
        chapters = list(data.get("chapters") or [])
        self._chapters = chapters
        self._stream_chapters = bool(chapters)
        self.chaptersChanged.emit(chapters)
        self.streamInfoReady.emit(dict(data))

    def _on_mpv_chapters(self, chapter_list):
        if self._shutting_down or not self._active_file or self._stream_chapters:
            return
        chapters = chapters_from_mpv(chapter_list, int(self._duration_sec * 1000))
        if chapters != self._chapters:
            self._chapters = chapters
            self.chaptersChanged.emit(chapters)

    def chapters(self):
        return list(self._chapters)

    # ------------------------------------------------------------ tracks
    def _tracks_of(self, kind):
        out = []
        for t in self._tracks:
            if not isinstance(t, dict) or t.get("type") != kind:
                continue
            out.append({
                "id": t.get("id"),
                "title": str(t.get("title") or ""),
                "lang": str(t.get("lang") or ""),
                "codec": str(t.get("codec") or ""),
                "channels": str(t.get("demux-channels") or t.get("audio-channels") or ""),
                "selected": bool(t.get("selected")),
                "external": bool(t.get("external")),
                "default": bool(t.get("default")),
                "forced": bool(t.get("forced")),
            })
        return out

    def audioTracks(self):
        return self._tracks_of("audio")

    def subtitleTracks(self):
        return self._tracks_of("sub")

    def setAudioTrack(self, track_id):
        self._enqueue_cmd(("prop", "aid", track_id if track_id is not None else "auto"))

    def setSubtitleTrack(self, track_id):
        """mpv draws embedded subtitles itself, on the picture; None switches them off."""
        self._enqueue_cmd(("prop", "sid", track_id if track_id is not None else "no"))

    def setSubtitleVisible(self, on):
        self._enqueue_cmd(("prop", "sub_visibility", bool(on)))

    # ------------------------------------------------------------ picture and screenshots
    def setPictureAdjust(self, name, value):
        """brightness / contrast / saturation, -100 .. +100 (done by mpv's video output)."""
        if name in ("brightness", "contrast", "saturation"):
            self._enqueue_cmd(("prop", name, int(max(-100, min(100, int(value))))))

    def setAspectMode(self, kind, ratio=None):
        """Picture shape: 'ratio' shows the video as if it had `ratio`, 'stretch' fills the
        window without keeping the shape, anything else keeps the video's own shape."""
        if kind == "ratio" and ratio:
            override = "%.6f" % float(ratio)
        else:
            override = "no"
        self._enqueue_cmd(("aspect", kind != "stretch", override))

    def setZoomPan(self, zoom, pan_x, pan_y):
        """mpv's own zoom (1.0 = none) and pan (fractions of the zoomed picture's size)."""
        with self._zoom_lock:
            first = self._zoom_pending is None
            self._zoom_pending = (float(zoom), float(pan_x), float(pan_y))
        if first:
            self._enqueue_cmd(("zoom",))

    def frameStep(self, forward=True, frame_ms=42):
        """One frame forward / back (mpv pauses for it). `frame_ms` is the fallback seek size."""
        if not self._active_file or self._stopping:
            return
        step = max(1, int(frame_ms)) / 1000.0
        target = self._time_pos_sec + (step if forward else -step)
        self._enqueue_cmd(("frame_step", bool(forward), target, self._stream_gen))

    def screenshot(self, out_path):
        """Save the current decoded frame (no overlays) as `out_path`; answers via screenshotTaken."""
        self._enqueue_cmd(("screenshot", out_path))

    def play(self):
        if not self._active_file or self._stopping:
            return
        gen = self._stream_gen
        if self._eof_reached or self._stopped:
            self._eof_reached = False
            self._stopped = False
            self._time_pos_sec = 0.0
            self._enqueue_cmd(("seek", 0.0, gen))
        self._enqueue_cmd(("pause", False, gen))
        self._state = self.PlayingState
        self.stateChanged.emit(self.PlayingState)

    def pause(self):
        if not self._active_file or self._stopping or self._stopped:
            return
        self._enqueue_cmd(("pause", True, self._stream_gen))
        self._state = self.PausedState
        self.stateChanged.emit(self.PausedState)

    def stop(self, unload=False):
        if self._stopping:
            return
        self._stopping = True
        try:
            self._stream_gen += 1
            gen = self._stream_gen
            self._pending_audio_url = ""
            self._stopped = True
            self._eof_reached = False
            self._time_pos_sec = 0.0

            if unload:
                self._active_file = False
                self._force_audio_only = False
                self._duration_sec = 0.0
                self._width = 0
                self._height = 0
                self._tracks = []

            self._enqueue_cmd(("stop", unload, gen))

            self.positionChanged.emit(0)
            if unload:
                self.durationChanged.emit(0)

            if self._state != self.StoppedState:
                self._state = self.StoppedState
                self.stateChanged.emit(self.StoppedState)
        finally:
            self._stopping = False

    def setPosition(self, position_ms):
        if not self._active_file or self._stopping:
            return
        sec = max(0.0, float(position_ms) / 1000.0)
        self._time_pos_sec = sec
        self._enqueue_cmd(("seek", sec, self._stream_gen))

    def position(self):
        return int(round(self._time_pos_sec * 1000.0))

    def duration(self):
        return int(round(self._duration_sec * 1000.0))

    def state(self):
        return self._state

    def mediaStatus(self):
        return self._status

    def setVolume(self, volume):
        self._enqueue_cmd(("prop", "volume", float(max(0, min(100, volume)))))

    def setPlaybackRate(self, rate):
        self._enqueue_cmd(("prop", "speed", float(rate)))

    def setAudioFilter(self, af_string):
        """The equalizer's filter chain (the visualizer tap, when on, stays after it)."""
        self._eq_af = af_string or ""
        self._enqueue_cmd(("af_apply",))

    def setVisualizerTap(self, on):
        """Measure the playing audio in frequency bands for the visualizer (audioBands signal)."""
        on = bool(on)
        if on == self._tap_on:
            return
        self._tap_on = on
        if not on:
            self._tap.set_active(False)
        self._enqueue_cmd(("af_apply",))

    def tapLead(self):
        return self._tap.lead

    supports_ab_loop = True     # mpv loops A-B itself, without a gap

    def setAbLoop(self, a_ms, b_ms):
        """Seamless A-B loop (mpv's ab-loop-a/b); None clears. Only set when both points exist."""
        if a_ms is None or b_ms is None:
            self._enqueue_cmd(("prop", "ab_loop_a", "no"))
            self._enqueue_cmd(("prop", "ab_loop_b", "no"))
        else:
            self._enqueue_cmd(("prop", "ab_loop_a", max(0.0, a_ms / 1000.0)))
            self._enqueue_cmd(("prop", "ab_loop_b", max(0.0, b_ms / 1000.0)))

    def setSubDelay(self, ms):
        """mpv's own subtitle delay (embedded tracks it draws itself), in ms."""
        self._enqueue_cmd(("prop", "sub_delay", float(ms) / 1000.0))

    def setToneMapping(self, on):
        """HDR -> SDR: BT.2390 tone mapping with per-scene peak detection, or mpv's defaults."""
        self._enqueue_cmd(("prop", "tone_mapping", "bt.2390" if on else "auto"))
        self._enqueue_cmd(("prop", "hdr_compute_peak", "auto"))

    def errorString(self):
        return self._error_string

    def isAudioOnly(self):
        if not self._active_file or self._stopping:
            return False
        if self._force_audio_only:
            return True
        if self._path.lower().endswith(AUDIO_EXTS):
            return True
        tracks = self._tracks
        if tracks:
            video_tracks = [
                t for t in tracks if isinstance(t, dict) and t.get("type") == "video" and not t.get("albumart")
            ]
            if not video_tracks:
                return True
        return False

    def hasPreviewVideo(self):
        """True only when the media has a real picture worth previewing on the seek bar.

        False for audio files (by extension), YouTube "Audio Only (Music)" (vid=no), files whose
        tracks turn out to hold no video (cover art does not count), a video track mpv has
        switched off, and a video track that reports a 0x0 picture."""
        if not self._active_file or self._stopping:
            return False
        if self.isAudioOnly():                  # extension, forced audio mode, no video track
            return False
        if self._yt_quality == "audio" and self._path.lower().startswith(("http://", "https://")):
            return False
        video = [t for t in (self._tracks or [])
                 if isinstance(t, dict) and t.get("type") == "video" and not t.get("albumart") and not t.get("image")]
        if self._tracks and not video:
            return False                        # only cover art / still images
        loaded = self._status in (self.LoadedMedia, self.BufferedMedia)
        if video and loaded and any("selected" in t for t in video):
            chosen = [t for t in video if t.get("selected")]
            if not chosen:
                return False                    # vid == "no"
            w, h = chosen[0].get("demux-w"), chosen[0].get("demux-h")
            if w is not None and h is not None and int(w or 0) <= 0 and int(h or 0) <= 0:
                return False                    # a 0x0 "video"
        return True

    def previewStreamUrl(self):
        """(resolved media URL, user agent) of the playing stream, or ("", "")."""
        if not self._active_file or not self._path.lower().startswith(("http://", "https://")):
            return "", ""
        return getattr(self, "_stream_video_url", "") or "", getattr(self, "_stream_ua", "") or ""

    def isVideoAvailable(self):
        if not self._active_file or self.isAudioOnly():
            return False
        return self._width > 0 and self._height > 0

    def resolution(self):
        if self._width > 0 and self._height > 0:
            return QSize(self._width, self._height)
        return QSize()

    def videoCodec(self):
        return self._video_codec

    def videoFps(self):
        return self._fps

    def audioInfo(self):
        parts = []
        if self._audio_codec:
            parts.append(self._audio_codec)
        if self._sample_rate > 0:
            parts.append("%g kHz" % round(self._sample_rate / 1000.0, 1))
        if self._channels:
            parts.append(self._channels)
        return "   ·   ".join(parts)

    def _apply_af_chain(self):
        """Runs on the command thread. If the tap's filter cannot be built by this libmpv /
        FFmpeg, a simpler variant is tried, and if that fails too the equalizer alone is kept
        (and the window is told, so it can use the loopback fallback)."""
        eq = self._eq_af
        if not (self._tap_on and not self._tap_broken):
            try:
                self.mpv.af = eq
            except Exception:
                pass
            self.tapStatus.emit("failed" if (self._tap_on and self._tap_broken) else "off")
            return
        variants = [self._tap_perchannel] + ([False] if self._tap_perchannel else [])
        for perchannel in variants:
            chain = ",".join(x for x in (eq, tap_filter(perchannel=perchannel)) if x)
            try:
                self.mpv.af = chain
            except Exception:
                continue
            self._tap_perchannel = perchannel
            self._tap.set_active(True)
            self.tapStatus.emit("live")
            return
        self._tap_broken = True
        self._tap.set_active(False)
        try:
            self.mpv.af = eq
        except Exception:
            pass
        self.tapStatus.emit("failed")

    def shutdown(self):
        self._shutting_down = True
        self._stream_gen += 1
        try:
            self._tap.stop()
        except Exception:
            pass
        try:
            self._cmd_queue.put(None)
        except Exception:
            pass
        try:
            self.mpv.terminate()
        except Exception:
            pass


class VideoPlayer(FramelessMixin, PremiumMixin, PowerMixin, FeaturesMixin, BuildMixin, PlaybackMixin, SubtitleMixin, ImmersiveMixin, QMainWindow):
    _applied_af = None        # the audio filter chain mpv currently has
    _eq_announced = None      # (enabled, preset) the last equalizer toast spoke about

    def __init__(self):
        super().__init__()
        self.fx = None
        self.settings = QSettings(ORG_NAME, "Player")
        if self.settings.status() != QSettings.NoError:     # unreadable store: start from defaults
            log.warning("settings could not be read (status %s): using defaults", self.settings.status())
            self.settings.clear()
        self.library = Library(self.settings)
        Motion.enabled = self._flag("animations", True)
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.setWindowIcon(make_app_icon())
        self.resize(1180, 760)
        self.setMinimumSize(900, 600)
        self.setAcceptDrops(True)

        # ---- state
        self.paths, self.uids = [], []
        self._next_uid = 1
        self.current_index, self.current_uid = -1, None
        self._history, self._played = [], set()
        self.repeat_mode = REPEAT_OFF
        self.shuffle = False
        self.speed = 1.0
        self.aspect_idx = 0
        self._previous_volume = 65
        self.loop_a = self.loop_b = None
        self.track, self.sub_name, self.sub_delay = None, "", 0
        self.subs_enabled = True
        self.sub_size_idx = DEFAULT_SUB_SIZE
        self._shown_cue = UNSET
        self.resume_enabled = self._flag("resume", True)
        self.remaining_mode = self._flag("remaining", False)
        self.cinema = False
        self._immersive = False
        self._was_maximized = False
        self._pending_resume = None
        self._announce_resume = False
        self._ended = False
        self._last_pos = 0
        self._duration = 0
        self._seek_target, self._seek_time = 0, 0.0
        self._last_mouse = QPoint()
        self._shown_once = False
        self.theme_name = "Normal"

        self._yt_queue = []
        self._yt_history = []
        self._yt_current_item = None
        self._yt_current_title = ""
        # one registry: YouTube watch URL / resolved googlevideo URL -> clean title (see streams.py)
        self._stream_titles = stream_titles()
        self._stream_titles.changed.connect(self._on_stream_titles_changed)

        # ---- build UI first so video_widget is parented inside VideoHost before winId() is queried
        self.video_widget = VideoSurface()
        self.inset = Glide(1.0, self)
        self.inset.changed.connect(self._apply_inset)
        self.build_ui()

        self._header_title_lbl = self._find_header_title_label()

        # ---- the playback engine: libmpv, or (if it cannot start on this PC) QtMultimedia, so the
        # player always opens and plays instead of failing with a traceback
        self.playback_engine = "mpv"
        self.engine_problem = ""
        try:
            self.media_player = MpvPlayerBackend(self.video_widget, self)
        except Exception as exc:
            from .qtbackend import QtMediaBackend

            self.engine_problem = _MPV_IMPORT_ERR or _describe_dll_error(exc)
            log.error("libmpv unavailable, using basic playback: %s", self.engine_problem, exc_info=True)
            self.media_player = QtMediaBackend(self.video_widget, self, reason=self.engine_problem)
            self.playback_engine = "basic"
            QTimer.singleShot(1500, self._announce_basic_playback)

        # ---- audio visualizer overlay on audio_stage
        self._vis_path = ""
        self.visualizer = AudioVisualizerWidget(self.audio_stage)
        self.visualizer.setAutoFillBackground(True)
        vis_pal = self.visualizer.palette()
        vis_pal.setColor(self.visualizer.backgroundRole(), QColor("#0A0A0C"))
        self.visualizer.setPalette(vis_pal)
        self.visualizer.setGeometry(self.audio_stage.rect())
        self.visualizer.hide()
        self.audio_stage.installEventFilter(self)
        # ---- live audio for the visualizer: mpv's own band tap, or the Windows loopback
        self._vis_source = ""
        self._loopback = None
        self._loopback_bridge = AudioBandSource(self)
        self._loopback_bridge.bands.connect(self._on_loopback_bands)
        self.media_player.audioBands.connect(self._on_tap_bands)
        self.media_player.tapStatus.connect(self._on_tap_status)
        if hasattr(self, "empty_state"):
            self.empty_state.installEventFilter(self)

        # ---- YouTube Search & Stream Dialog + 10-Band Audio Equalizer
        self.yt_dialog = YouTubeDialog(self)
        self.yt_dialog.setWindowFlag(Qt.Window, True)
        self.yt_dialog.streamRequested.connect(self._on_youtube_stream_requested)

        self.eq_dialog = AudioEqualizerDialog(self.settings, self)
        self.eq_dialog.setWindowFlag(Qt.Window, True)
        self.eq_dialog.settingsChanged.connect(self._apply_equalizer_state)

        self.yt_button = None
        self.eq_button = None
        self._inject_toolbar_buttons()

        self._yt_shortcut = QShortcut(QKeySequence("Ctrl+Y"), self)
        self._yt_shortcut.activated.connect(self.toggle_youtube_dialog)
        self._eq_shortcut = QShortcut(QKeySequence("E"), self.centralWidget())
        self._eq_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self._eq_shortcut.activated.connect(self.toggle_equalizer)

        # ---- auto-update notification banner & worker
        self._latest_update_info = None
        self._update_worker = None
        self.update_banner = UpdateNotificationBanner(self.centralWidget())
        self._download_worker = None
        self._update_installer = ""      # a downloaded, verified installer waiting to run
        self._install_on_exit = False
        self._update_launched = False
        self.update_banner.detailsClicked.connect(self._open_update_details)
        self.update_banner.downloadClicked.connect(self._download_latest_update)
        self.update_banner.cancelClicked.connect(self._cancel_update_download)
        self.update_banner.restartClicked.connect(self.restart_and_install)
        self.update_banner.installOnExitClicked.connect(self._choose_install_on_exit)
        self.update_banner.revealClicked.connect(self._reveal_installer)
        self._mount_update_banner()
        self._update_shortcut = QShortcut(QKeySequence("Ctrl+U"), self)
        self._update_shortcut.activated.connect(lambda: self.check_for_updates(manual=True))

        # ---- windows that float above the picture
        self.fx = FxOverlay(self, self.overlay_area, self.video_rect)
        self.float_bar = FloatingBar(self)
        self.float_bar.installEventFilter(self)
        self.mini_progress = MiniProgress(self)
        self.veil = Veil(self.centralWidget())

        # ---- beat-synced Liquid Glass rim state (runs only while fullscreen FloatingBar is visible)
        self._fb_beat_level = 0.0
        self._fb_beat_timer = self._timer(33, self._tick_float_bar_beat)
        for _sig_name in ("levelChanged", "beatChanged", "energyChanged", "audioLevelChanged"):
            _sig = getattr(self.visualizer, _sig_name, None)
            if _sig is not None and hasattr(_sig, "connect"):
                _sig.connect(self._on_visualizer_beat_signal)
                break

        # ---- timers
        self.fs_timer = self._timer(2500, self.hide_fs_controls, once=True)
        self.mouse_poll = self._timer(80, self.poll_mouse)
        # a single click: play / pause (a double-click cancels it and toggles full screen)
        self.click_timer = self._timer(220, self._on_stage_click, once=True)
        self._save_timer = self._timer(5000, self._save_resume)
        self._busy_timer = self._timer(250, lambda: self.play_button.set_busy(True), once=True)
        self._cover_timer = self._timer(900, self._release_cover, once=True)

        # ---- signals
        mp = self.media_player
        mp.positionChanged.connect(self.position_changed)
        mp.durationChanged.connect(self.duration_changed)
        mp.stateChanged.connect(self.playback_state_changed)
        mp.mediaStatusChanged.connect(self.media_status_changed)
        mp.mediaStatusChanged.connect(self._on_stream_status_changed)
        mp.error.connect(self.handle_error)
        mp.metaDataChanged.connect(self.update_info)
        mp.videoAvailableChanged.connect(self._on_video_available)
        mp.positionChanged.connect(self._sync_visualizer_pos)
        mp.stateChanged.connect(self._sync_visualizer_state)
        mp.mediaStatusChanged.connect(self._sync_visualizer_media)
        mp.metaDataChanged.connect(self._sync_visualizer_media)
        for surface in (self.video_widget, self.audio_stage):
            surface.clicked.connect(self.click_timer.start)
            surface.double_clicked.connect(self._video_double_click)
            surface.context_requested.connect(self.show_main_menu)
            surface.wheeled.connect(lambda steps: self.nudge_volume(steps * 5))
        self.init_features()   # resume prompt, mini player, picture, screenshots, chapters, captions ...
        self.shortcuts = bind_shortcuts(self)

        # ---- Stop button එක UI එකෙන් සම්පූර්ණයෙන්ම ඉවත් කිරීම
        self._remove_stop_controls()

        self._restore_settings()
        self._apply_equalizer_state(self.eq_dialog.get_state(), announce=False)

        QTimer.singleShot(2500, lambda: self.check_for_updates(manual=False))

    @staticmethod
    def _detach_and_hide_widget(btn):
        if btn is None:
            return
        try:
            parent = btn.parentWidget()
            if parent is not None and parent.layout() is not None:
                parent.layout().removeWidget(btn)
                parent.layout().activate()
            btn.hide()
            btn.setEnabled(False)
            btn.setFixedSize(0, 0)
        except Exception:
            pass

    def _remove_stop_controls(self):
        """Removes the Stop button from the main control bar and floating bar."""
        self._detach_and_hide_widget(getattr(self, "stop_button", None))
        if hasattr(self, "float_bar") and self.float_bar is not None:
            self._detach_and_hide_widget(getattr(self.float_bar, "stop_button", None))

        protected = {
            getattr(self, "play_button", None),
            getattr(self, "prev_button", None),
            getattr(self, "next_button", None),
        }
        for container in (self, getattr(self, "float_bar", None)):
            if container is None:
                continue
            for btn in container.findChildren(QAbstractButton):
                if btn in protected:
                    continue
                obj_name = btn.objectName().strip().lower()
                tip = btn.toolTip().strip().lower()
                if obj_name in ("stop", "stop_button", "btn_stop") or tip.startswith("stop"):
                    self._detach_and_hide_widget(btn)

    # ------------------------------------------------------------ beat-synced Liquid Glass rim
    def _push_float_bar_audio_level(self, level):
        fb = getattr(self, "float_bar", None)
        if fb is None:
            return
        lvl = clamp(float(level))
        if hasattr(fb, "set_audio_level"):
            fb.set_audio_level(lvl)
        elif hasattr(fb, "set_beat"):
            fb.set_beat(lvl)

    def _on_visualizer_beat_signal(self, level):
        self._fb_beat_level = clamp(float(level))
        if getattr(self, "float_bar", None) is not None and self.float_bar.isVisible():
            self._push_float_bar_audio_level(self._fb_beat_level)

    def _read_visualizer_beat(self):
        vis = getattr(self, "visualizer", None)
        if vis is None or not vis.isVisible():
            return None
        for attr in ("bass_level", "beat_level", "current_level", "energy", "_bass", "_energy"):
            val = getattr(vis, attr, None)
            if isinstance(val, (int, float)):
                return clamp(float(val))
        for bars_attr in ("bars", "_bars", "_levels", "_heights"):
            bars = getattr(vis, bars_attr, None)
            if isinstance(bars, (list, tuple)) and bars:
                bass_bins = [float(x) for x in bars[:6] if isinstance(x, (int, float))]
                if bass_bins:
                    peak = max(bass_bins)
                    avg = sum(bass_bins) / len(bass_bins)
                    return clamp(0.62 * peak + 0.38 * avg)
        return None

    def _update_float_bar_beat_state(self):
        fb = getattr(self, "float_bar", None)
        mp = getattr(self, "media_player", None)
        should_run = bool(
            fb is not None
            and fb.isVisible()
            and Motion.enabled
            and mp is not None
            and mp.state() == MpvPlayerBackend.PlayingState
        )
        if should_run:
            if not self._fb_beat_timer.isActive():
                self._fb_beat_timer.start()
        else:
            if self._fb_beat_timer.isActive():
                self._fb_beat_timer.stop()
            self._fb_beat_level = 0.0
            self._push_float_bar_audio_level(0.0)

    def _tick_float_bar_beat(self):
        fb = getattr(self, "float_bar", None)
        mp = getattr(self, "media_player", None)
        if (
            fb is None
            or not fb.isVisible()
            or not Motion.enabled
            or mp is None
            or mp.state() != MpvPlayerBackend.PlayingState
        ):
            self._update_float_bar_beat_state()
            return

        live = self._read_visualizer_beat()
        if live is not None:
            target = live
        else:
            # Timeline-locked harmonic pulse for video / YouTube playback
            t = (mp.position() / 1000.0) * max(0.25, float(self.speed))
            pulse = (
                0.52 * (0.5 + 0.5 * math.sin(t * 4.4))
                + 0.30 * (0.5 + 0.5 * math.sin(t * 8.8 + 0.7))
                + 0.18 * (0.5 + 0.5 * math.cos(t * 2.2))
            )
            target = clamp(pulse ** 1.35)

        self._fb_beat_level = damp(self._fb_beat_level, target, 16.0, 0.033)
        self._push_float_bar_audio_level(self._fb_beat_level)

    def playback_state_changed(self, state):
        super().playback_state_changed(state)
        self._update_float_bar_beat_state()

    # ------------------------------------------------------------ stream transport overrides
    def _announce_basic_playback(self):
        """libmpv could not start: say so once, quietly (status line + one toast), with the reason
        in the tooltip. Playback itself already works."""
        notice = "Basic playback mode: some formats and audio features are unavailable"
        self.set_status(notice)
        self.status_label.setToolTip("libmpv-2.dll could not be loaded: %s.\n"
                                     "Reinstalling Luma Player restores full playback." % self.engine_problem)
        self.toast("Basic playback mode (libmpv unavailable)")

    def _is_stream_active(self):
        mp = getattr(self, "media_player", None)
        return bool(
            mp is not None
            and mp._active_file
            and mp._path.lower().startswith(("http://", "https://"))
        )

    def toggle_playback(self):
        """Main Play button, Center video click, සහ Spacebar සඳහා YouTube-aware Play/Pause."""
        if self._is_stream_active():
            self._stream_toggle_playback()
            return
        super().toggle_playback()

    def seek_by(self, amount):
        if self._is_stream_active():
            self._stream_skip(amount)
            return
        super().seek_by(amount)

    def previous_video(self):
        if self._is_stream_active():
            self._stream_prev()
            return
        super().previous_video()

    def next_video(self, auto=False):
        if self._is_stream_active() and not auto:
            self._stream_next()
            return True
        return super().next_video(auto=auto)

    def stop_playback(self):
        if self._is_stream_active():
            self._stream_stop()
            return
        super().stop_playback()

    def _stream_toggle_playback(self):
        mp = self.media_player
        if mp.state() == MpvPlayerBackend.PlayingState:
            mp.pause()
            self.playback_state_changed(MpvPlayerBackend.PausedState)
            self.toast("Paused")
        else:
            mp.play()
            self.playback_state_changed(MpvPlayerBackend.PlayingState)
            self.toast("Playing")

    def _stream_skip(self, delta_ms):
        mp = self.media_player
        dur = mp.duration()
        cur = mp.position()
        target = max(0, cur + int(delta_ms))
        if dur > 0:
            target = min(dur - 500, target)
        mp.setPosition(target)
        self.position_changed(target)
        sec = int(round(delta_ms / 1000.0))
        self.toast(f"{sec:+d}s")

    def _stream_prev(self):
        mp = self.media_player
        if mp.position() > 4000 or not self._yt_history:
            mp.setPosition(0)
            self.position_changed(0)
            self.toast("Restarted stream")
            return
        prev_url, prev_title, prev_quality = self._yt_history.pop()
        if self._yt_current_item is not None:
            self._yt_queue.insert(0, self._yt_current_item)
        self._play_youtube_item(prev_url, prev_title, prev_quality, record_history=False)

    def _stream_next(self):
        if self._yt_queue:
            next_url, next_title, next_quality = self._yt_queue.pop(0)
            self._play_youtube_item(next_url, next_title, next_quality, record_history=True)
        else:
            self.toast("No more videos in YouTube queue")

    def _stream_stop(self):
        self.media_player.stop(unload=True)
        self._vis_path = ""
        self._yt_current_item = None
        self._yt_current_title = ""
        if self.fx is not None:
            self.fx.title = ""
        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self._set_header_title("Nothing playing")
        self.info_label.setText("")
        self._ensure_visualizer_visible()
        self.toast("Stopped")

    # ------------------------------------------------------------ small helpers
    def _timer(self, interval, callback, once=False):
        timer = QTimer(self)
        timer.setInterval(interval)
        timer.setSingleShot(once)
        timer.timeout.connect(callback)
        return timer

    def _flag(self, key, default):
        value = self.settings.value(key, default)
        if isinstance(value, str):
            return value.lower() in ("1", "true", "yes")
        return bool(value)

    def _number(self, key, default, low, high):
        try:
            return max(low, min(high, int(self.settings.value(key, default))))
        except (TypeError, ValueError):
            return default

    def _find_header_title_label(self):
        for attr in ("title_label", "now_playing", "media_title", "header_title", "track_label"):
            lbl = getattr(self, attr, None)
            if isinstance(lbl, QLabel):
                return lbl
        for lbl in self.findChildren(QLabel):
            if lbl.text().strip().lower() == "nothing playing":
                return lbl
        return None

    def _set_header_title(self, text):
        if self._header_title_lbl is not None:
            self._header_title_lbl.setText(text)

    def _get_active_theme_colors(self):
        theme = THEMES.get(self.theme_name, THEMES.get("Normal", {}))
        if isinstance(theme, dict):
            return {
                "accent": theme.get("accent", "#f2a93b"),
                "text": theme.get("text", "#ece9e2"),
                "ink": theme.get("ink", "#1a1206"),
                "raised": theme.get("raised", "#1c1f29"),
                "line": theme.get("line", "#272b37"),
                "hover": theme.get("hover", "#262a36"),
            }
        return {
            "accent": "#f2a93b",
            "text": "#ece9e2",
            "ink": "#1a1206",
            "raised": "#1c1f29",
            "line": "#272b37",
            "hover": "#262a36",
        }

    def _restore_settings(self):
        self.sub_size_idx = self._number("sub_size", DEFAULT_SUB_SIZE, 0, len(SUB_SIZES) - 1)
        self.apply_sub_size()
        volume = self._number("volume", 65, 0, 100)
        self.volume_slider.setValue(volume)
        self.set_volume(volume)
        self.set_repeat(self._number("repeat", REPEAT_OFF, 0, 2), announce=False)
        self.set_shuffle(self._flag("shuffle", False), announce=False)
        self.set_aspect(self._number("aspect", 0, 0, len(ASPECTS) - 1), announce=False)
        self.set_speed(1.0, announce=False)
        name = str(self.settings.value("theme", "Normal"))
        self.apply_theme(name if name in THEMES else "Normal", save=False, animate=False)
        self.theme_switch.set_current(self.theme_name, animate=False)
        geometry = self.settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        self.update_playlist_ui()

    def set_status(self, text):
        self.status_label.setText(text)

    def toast(self, text, icon=None):
        """Say something short: in the status line and as a pill over the picture."""
        self.set_status(text)
        if self.fx is not None:
            self.fx.toast(text, icon)

    def _fit_video_surface(self):
        if not hasattr(self, "video_host"):
            return
        if hasattr(self, "stage_frame") and self.stage_frame.width() > 0:
            parent = self.video_host.parentWidget()
            if parent is not None and parent.layout() is None:
                self.video_host.setGeometry(parent.rect())
        self.video_host.updateGeometry()
        sz = self.video_host.size()
        if sz.width() > 0 and sz.height() > 0:
            QApplication.sendEvent(self.video_host, QResizeEvent(sz, sz))
        if hasattr(self, "inset"):
            self._apply_inset(self.inset.value)
        self.video_widget.updateGeometry()

    def _on_video_available(self, ok):
        if ok and not self.media_player.isAudioOnly():
            self._release_cover()
            self._ensure_visualizer_visible()
            QTimer.singleShot(0, self._fit_video_surface)
            QTimer.singleShot(80, self._fit_video_surface)

    def update_info(self):
        mp = self.media_player
        parts = []
        native = QSize()
        try:
            if is_stream_url(mp._path):
                self._apply_stream_title()

            if mp.isAudioOnly():
                ainfo = mp.audioInfo()
                if ainfo:
                    parts.append(ainfo)
                self.audio_stage.set_meta(ainfo)
            else:
                size = mp.resolution()
                if size is not None and size.width() > 0:
                    native = size
                    parts.append("%d × %d" % (size.width(), size.height()))
                codec = mp.videoCodec()
                if codec:
                    parts.append(str(codec))
                fps = mp.videoFps()
                if fps:
                    parts.append("%g fps" % round(float(fps), 2))
        except Exception:
            pass
        self.video_host.set_native(native)
        self._fit_video_surface()
        self.sync_overlays()
        self.info_label.setText("   ·   ".join(parts))

    # ------------------------------------------------------------ youtube streaming
    def toggle_youtube_dialog(self):
        if self.yt_dialog.isVisible():
            self.yt_dialog.hide()
        else:
            self.yt_dialog.show()
            self.yt_dialog.raise_()
            self.yt_dialog.activateWindow()
            self.yt_dialog.search_input.setFocus(Qt.ActiveWindowFocusReason)

    def _on_youtube_stream_requested(self, url, title, quality, enqueue):
        # a real title from the search results / URL lookup is registered for the watch URL, so
        # every view (header, playlist, visualizer, full screen title) can find it again
        self._stream_titles.register(title, url)
        if enqueue and self.media_player._active_file and not self.media_player._stopped:
            self._yt_queue.append((url, title, quality))
            shown = self.display_title(url, fallback=title)
            self.toast(f"Added to queue: {shown} ({len(self._yt_queue)} waiting)")
            return

        self._play_youtube_item(url, title, quality, record_history=True)

    # ------------------------------------------------------------ stream titles
    def _current_stream_title(self):
        """The clean title of the stream now loaded (never its URL)."""
        mp = self.media_player
        fallback = mp._media_title if is_real_title(mp._media_title) else self._yt_current_title
        return self.display_title(mp._path, fallback=fallback)

    def _apply_stream_title(self, title=None):
        """Push the current stream's title to every place that shows it."""
        mp = self.media_player
        if self._yt_current_item is None or not is_stream_url(mp._path):
            return
        title = title or self._current_stream_title()
        if not title:
            return
        url, _old, quality = self._yt_current_item
        self._yt_current_item = (url, title, quality)
        self._yt_current_title = title
        self.setWindowTitle(f"{title} - {APP_NAME}")
        self._set_header_title(title)
        if self.fx is not None:
            self.fx.title = title
            self.fx.update()
        if hasattr(self, "visualizer") and self._vis_path and self.visualizer.track_title != title:
            self.visualizer.track_title = title
            self.visualizer.update()
        if self._vis_path and hasattr(self, "audio_stage"):   # an audio-only stream
            self.audio_stage.set_track(title, self.audio_stage.meta())

    def _on_stream_titles_changed(self):
        """yt-dlp (search, URL lookup or stream resolution) reported a title on some thread."""
        self._apply_stream_title()
        if hasattr(self, "refresh_stream_titles"):
            self.refresh_stream_titles()

    def _play_youtube_item(self, url, title, quality, record_history=True):
        if record_history and self._yt_current_item is not None and self._is_stream_active():
            self._yt_history.append(self._yt_current_item)

        self._stream_titles.register(title, url)
        self._reset_stream_extras()   # the previous item's captions and chapters
        self._cancel_resume_offer()
        shown = self.display_title(url, fallback=title)
        self._yt_current_item = (url, shown, quality)
        self._yt_current_title = shown
        self._vis_path = ""
        self.setWindowTitle(f"{shown} - {APP_NAME}")
        self._set_header_title(shown)
        if self.fx is not None:
            self.fx.title = shown

        self.media_player.setYouTubeQuality(quality)
        self.toast(f"Loading YouTube: {shown}...")
        self.media_player.setMedia(url)

        if quality == "audio" and hasattr(self, "visualizer"):
            self._vis_path = url
            self.visualizer.set_track(url, title=shown)
            self._ensure_visualizer_visible()
            self.visualizer.update_playback_state(True, 0.0, self.speed)
        else:
            self._ensure_visualizer_visible()
            self._release_cover()
            QTimer.singleShot(50, self._fit_video_surface)

    def _on_stream_status_changed(self, status):
        if status == MpvPlayerBackend.EndOfMedia and self._sleep_hold_end:
            self._sleep_hold_end = False   # the sleep timer ended playback here: do not start the next item
            return
        if status == MpvPlayerBackend.EndOfMedia and self._yt_queue:
            next_url, next_title, next_quality = self._yt_queue.pop(0)
            QTimer.singleShot(
                150,
                lambda: self._play_youtube_item(
                    next_url, next_title, next_quality, record_history=True
                ),
            )

    # ------------------------------------------------------------ auto-updater
    def _mount_update_banner(self):
        cw = self.centralWidget()
        if cw is not None and isinstance(cw.layout(), QVBoxLayout):
            cw.layout().insertWidget(1, self.update_banner)

    def check_for_updates(self, manual=False):
        if self._update_worker is not None and self._update_worker.isRunning():
            return
        if manual:
            self.toast("Checking for updates...")
        self._update_worker = UpdateCheckWorker(APP_VERSION, manual=manual, parent=self)
        self._update_worker.updateAvailable.connect(
            lambda info: self._on_update_available(info, manual=manual)
        )
        self._update_worker.upToDate.connect(
            lambda ver: self.toast(f"Luma Player v{ver} is up to date") if manual else None
        )
        self._update_worker.checkFailed.connect(
            lambda err: self.toast(f"Update check failed: {err}") if manual else None
        )
        self._update_worker.start()

    def _on_update_available(self, info, manual=False):
        new_ver = str(info.get("version", ""))
        skipped = str(self.settings.value("updates/skipped_version", ""))
        if not manual and skipped and skipped == new_ver:
            return
        self._latest_update_info = info
        self.update_banner.show_update(info, APP_VERSION)
        self.toast(f"New update available: v{new_ver}")
        QTimer.singleShot(50, self.sync_overlays)

    def _open_update_details(self):
        if not self._latest_update_info:
            return
        accent = self._get_active_theme_colors()["accent"]
        dlg = UpdateDetailsDialog(
            self._latest_update_info, APP_VERSION, accent_color=accent, parent=self
        )
        dlg.skipVersionRequested.connect(self._on_skip_version)
        dlg.updateRequested.connect(self._download_latest_update)
        dlg.exec_()

    def _on_skip_version(self, ver):
        self.settings.setValue("updates/skipped_version", str(ver))
        self.update_banner.dismiss()
        self.toast(f"Skipped update v{ver}")

    def _download_latest_update(self):
        """Update Now: download the installer inside the player (never a web browser)."""
        info = self._latest_update_info
        if not info:
            return
        if self._download_worker is not None:
            return                                   # already on its way
        if self._update_installer:
            self._on_update_downloaded(self._update_installer)
            return
        url = info.get("installer_url") or ""
        if not url:
            self.toast("This release has no Windows installer attached yet")
            self.set_status("Update v%s: the release has no .exe installer to download." % info.get("version", ""))
            return
        size = int(info.get("installer_size") or 0)
        dest = installer_path(info.get("installer_name") or os.path.basename(url.split("?")[0]))
        worker = UpdateDownloadWorker(url, size, dest, parent=self)
        worker.progress.connect(self.update_banner.set_progress)
        worker.finished.connect(self._on_update_downloaded)
        worker.failed.connect(self._on_update_download_failed)
        self._download_worker = worker
        self.update_banner.show_downloading(0, size)
        worker.start()

    def _cancel_update_download(self):
        worker, self._download_worker = self._download_worker, None
        if worker is not None:
            worker.cancel()
        if self._latest_update_info:
            self.update_banner.show_update(self._latest_update_info, APP_VERSION)
        self.toast("Update download cancelled")

    def _on_update_downloaded(self, path):
        self._download_worker = None
        self._update_installer = path
        version = (self._latest_update_info or {}).get("version", "")
        self.update_banner.show_ready(version, can_install=is_frozen(), path=path)
        if is_frozen():
            self.toast("Update v%s is ready to install" % version)
        else:
            self.set_status("Update downloaded to %s (running from source: not installed automatically)" % path)
        QTimer.singleShot(50, self.sync_overlays)

    def _on_update_download_failed(self, error):
        self._download_worker = None
        if self._latest_update_info:
            self.update_banner.show_update(self._latest_update_info, APP_VERSION)
        self.toast("Update download failed")
        self.set_status("Update download failed: %s" % error[:160])

    def _choose_install_on_exit(self):
        self._install_on_exit = True
        version = (self._latest_update_info or {}).get("version", "")
        self.update_banner.show_scheduled(version)
        self.toast("Update v%s will install when you close Luma Player" % version)

    def _reveal_installer(self):
        path = self._update_installer
        if not path or not os.path.exists(path):
            return
        if sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def _start_update_helper(self):
        """Hand the installer to %TEMP%\\luma_updater.bat (it waits for this process to end)."""
        if self._update_launched or not self._update_installer:
            return self._update_launched
        if not is_frozen():
            self.set_status("Running from source (python player.py): run the downloaded installer yourself: %s"
                            % self._update_installer)
            return False
        if not os.path.exists(self._update_installer):
            self.toast("The downloaded update is gone; download it again")
            self._update_installer = ""
            return False
        try:
            launch_installer(self._update_installer)
        except Exception as exc:
            self.toast("Could not start the installer")
            self.set_status("Update: %s" % exc)
            return False
        self._update_launched = True
        return True

    def restart_and_install(self):
        """Restart & Install Now: start the helper, then close (saving everything) and quit."""
        if not is_frozen():
            self.toast("Running from source: run the downloaded installer yourself")
            self._start_update_helper()   # (only writes the status notice)
            self._reveal_installer()
            return
        if not self._start_update_helper():
            return
        self.close()
        QTimer.singleShot(0, QApplication.quit)

    # ------------------------------------------------------------ toolbar buttons & equalizer
    def _inject_toolbar_buttons(self):
        try:
            if not hasattr(self, "theme_switch"):
                return
            parent = self.theme_switch.parentWidget()
            layout = parent.layout() if parent is not None else None
            if isinstance(layout, QHBoxLayout):
                idx = layout.indexOf(self.theme_switch)

                yt_btn = QPushButton("▶ YouTube", parent)
                yt_btn.setCursor(Qt.PointingHandCursor)
                yt_btn.setFixedHeight(26)
                yt_btn.setToolTip("Search YouTube or Paste URL (Ctrl+Y)")
                yt_btn.clicked.connect(self.toggle_youtube_dialog)
                layout.insertWidget(max(0, idx), yt_btn)
                self.yt_button = yt_btn

                eq_btn = QPushButton("EQ", parent)
                eq_btn.setCursor(Qt.PointingHandCursor)
                eq_btn.setFixedHeight(26)
                eq_btn.setToolTip("Open 10-Band Audio Equalizer (E)")
                eq_btn.clicked.connect(self.toggle_equalizer)
                layout.insertWidget(max(0, idx + 1), eq_btn)
                self.eq_button = eq_btn

                self._style_toolbar_buttons()
        except Exception:
            pass

    @staticmethod
    def _set_css(widget, css):
        """setStyleSheet re-parses and re-polishes even when nothing changed, so identical sheets are skipped."""
        if getattr(widget, "_luma_css", None) != css:
            widget._luma_css = css
            widget.setStyleSheet(css)

    def _style_toolbar_buttons(self):
        tc = self._get_active_theme_colors()
        accent = tc["accent"]
        text_col = tc["text"]
        ink_col = tc["ink"]
        raised_col = tc["raised"]
        line_col = tc["line"]
        hover_col = tc["hover"]

        if self.yt_button is not None:
            self._set_css(
                self.yt_button,
                f"QPushButton {{ background: rgba(230, 0, 18, 0.16); color: {text_col}; "
                "border: 1px solid rgba(230, 0, 18, 0.45); border-radius: 7px; "
                "padding: 0 10px; font-weight: 700; font-size: 11px; }"
                "QPushButton:hover { background: rgba(230, 0, 18, 0.28); }",
            )

        if self.eq_button is not None:
            af_active = bool(
                hasattr(self, "eq_dialog") and build_mpv_af(self.eq_dialog.get_state())
            )
            if af_active:
                self._set_css(
                    self.eq_button,
                    f"QPushButton {{ background: {accent}; color: {ink_col}; border: none; "
                    f"border-radius: 7px; padding: 0 10px; font-weight: 700; font-size: 11px; }}",
                )
            else:
                self._set_css(
                    self.eq_button,
                    f"QPushButton {{ background: {raised_col}; color: {text_col}; "
                    f"border: 1px solid {line_col}; border-radius: 7px; "
                    f"padding: 0 10px; font-weight: 600; font-size: 11px; }}"
                    f"QPushButton:hover {{ background: {hover_col}; }}",
                )

    def toggle_equalizer(self):
        if self.eq_dialog.isVisible():
            self.eq_dialog.hide()
        else:
            self.eq_dialog.show()
            self.eq_dialog.raise_()
            self.eq_dialog.activateWindow()

    def _apply_equalizer_state(self, state, announce=True):
        af_str = build_mpv_af(state)
        if af_str != self._applied_af:
            self._applied_af = af_str
            self.media_player.setAudioFilter(af_str)
        self._style_toolbar_buttons()
        key = (bool(state.get("enabled", True)), state.get("preset", "Custom"))
        if announce and key != self._eq_announced:
            if not key[0]:
                self.toast("Equalizer bypassed")
            else:
                self.toast("Equalizer: %s" % key[1])
        self._eq_announced = key

    # ------------------------------------------------------------ audio visualizer
    def _ensure_visualizer_visible(self):
        if not hasattr(self, "visualizer") or not hasattr(self, "audio_stage"):
            return
        mp = getattr(self, "media_player", None)
        has_active = bool(mp is not None and mp._active_file and mp._path)
        is_audio = bool(has_active and mp.isAudioOnly())

        self._set_visualizer_live(is_audio)
        if is_audio:
            if hasattr(self, "empty_state"):
                self.empty_state.hide()
            if hasattr(self, "video_host"):
                self.video_host.hide()

            parent = self.audio_stage.parentWidget()
            if parent is not None and parent.layout() is not None:
                lay = parent.layout()
                if hasattr(lay, "setCurrentWidget"):
                    lay.setCurrentWidget(self.audio_stage)

            self.audio_stage.show()
            self.audio_stage.raise_()

            for child in self.audio_stage.findChildren(
                QWidget, options=Qt.FindDirectChildrenOnly
            ):
                if child is not self.visualizer:
                    child.hide()

            if self.audio_stage.width() <= 0 or self.audio_stage.height() <= 0:
                if hasattr(self, "stage_frame"):
                    self.audio_stage.setGeometry(self.stage_frame.rect())

            self.visualizer.setGeometry(self.audio_stage.rect())
            self.visualizer.show()
            self.visualizer.raise_()
            self.audio_stage.set_covered(True)
        elif has_active:
            if hasattr(self, "empty_state"):
                self.empty_state.hide()
            self.visualizer.hide()
            self.audio_stage.set_covered(False)
            self.audio_stage.hide()
            if hasattr(self, "video_host"):
                parent = self.video_host.parentWidget()
                if parent is not None and parent.layout() is not None:
                    lay = parent.layout()
                    if hasattr(lay, "setCurrentWidget"):
                        lay.setCurrentWidget(self.video_host)
                self.video_host.show()
                self.video_host.raise_()
                self._fit_video_surface()
        else:
            self.visualizer.hide()
            self.audio_stage.set_covered(False)
            self.audio_stage.hide()
            if hasattr(self, "empty_state"):
                self.empty_state.show()
                self.empty_state.raise_()

    def sync_overlays(self):
        super().sync_overlays()
        self._ensure_visualizer_visible()

    # -- live audio feeding the visualizer
    def _set_visualizer_live(self, on):
        """Audio-only media on screen: measure what plays. (The tap downmixes to stereo while it
        is on, so it is only switched on for music, never for a film's surround track.)"""
        mp = self.media_player
        mp.setVisualizerTap(on)
        if not on:
            self._stop_loopback()
        elif mp._tap_broken:
            self._start_loopback()

    def _on_tap_status(self, status):
        if status == "live":
            self._stop_loopback()
            self._vis_source = "mpv"
            self.visualizer.set_audio_source("mpv", self.media_player.tapLead())
        elif status == "failed":
            self._start_loopback()
        elif self._loopback is None:
            self._vis_source = ""
            self.visualizer.set_audio_source("", 0.0)

    def _on_tap_bands(self, levels, stamp):
        if self._vis_source == "mpv":
            self.visualizer.feed_audio(levels, stamp)

    def _start_loopback(self):
        if self._loopback is not None or not LoopbackCapture.available():
            if self._loopback is None:
                self._vis_source = ""
                self.visualizer.set_audio_source("", 0.0)
            return
        self._loopback = LoopbackCapture(self._loopback_bridge.push)
        self._loopback.start()
        self._vis_source = "loopback"
        self.visualizer.set_audio_source("loopback", 0.0)

    def _stop_loopback(self):
        if self._loopback is not None:
            self._loopback.stop()
            self._loopback = None
            if self._vis_source == "loopback":
                self._vis_source = ""

    def _on_loopback_bands(self, levels, stamp):
        if self._vis_source == "loopback":
            self.visualizer.feed_audio(levels, stamp)

    def _sync_visualizer_media(self, *_args):
        if not hasattr(self, "visualizer"):
            return
        mp = self.media_player
        if mp.isAudioOnly() and mp._active_file and mp._path:
            if self._vis_path != mp._path:
                self._vis_path = mp._path
                # streams: the registered title, never the URL; local files: the visualizer's own name
                custom_title = self._current_stream_title() if is_stream_url(mp._path) else None
                self.visualizer.set_track(mp._path, title=custom_title)
            self._ensure_visualizer_visible()
            is_playing = mp.state() == MpvPlayerBackend.PlayingState
            self.visualizer.update_playback_state(
                is_playing, mp.position() / 1000.0, self.speed
            )
            QTimer.singleShot(0, self._ensure_visualizer_visible)
        else:
            self._vis_path = ""
            self.visualizer.stop_visualizer()
            self._ensure_visualizer_visible()

    def _sync_visualizer_state(self, state):
        if not hasattr(self, "visualizer"):
            return
        if state == MpvPlayerBackend.StoppedState:
            self.visualizer.stop_visualizer()
            self._ensure_visualizer_visible()
        else:
            self._ensure_visualizer_visible()
            is_playing = state == MpvPlayerBackend.PlayingState
            self.visualizer.update_playback_state(
                is_playing, self.media_player.position() / 1000.0, self.speed
            )
            QTimer.singleShot(0, self._ensure_visualizer_visible)

    def _sync_visualizer_pos(self, pos_ms):
        if hasattr(self, "visualizer"):
            mp = self.media_player
            if mp.isAudioOnly() and mp._active_file:
                if not self.visualizer.isVisible():
                    self._ensure_visualizer_visible()
                is_playing = mp.state() == MpvPlayerBackend.PlayingState
                self.visualizer.update_playback_state(
                    is_playing, pos_ms / 1000.0, self.speed
                )

    def apply_theme(self, name, *args, **kwargs):
        super().apply_theme(name, *args, **kwargs)
        target_accent = self._get_active_theme_colors()["accent"]

        if hasattr(self, "visualizer"):
            self.visualizer.set_theme_accent(target_accent)
        if hasattr(self, "eq_dialog"):
            self.eq_dialog.set_theme_accent(target_accent)
        if hasattr(self, "yt_dialog"):
            self.yt_dialog.set_theme_accent(target_accent)
        if hasattr(self, "update_banner"):
            self.update_banner.set_theme_accent(target_accent)
        self._style_toolbar_buttons()

    def toggle_animations(self):
        Motion.set_enabled(not Motion.enabled)
        self.settings.setValue("animations", Motion.enabled)
        self._update_float_bar_beat_state()
        self.toast("Smooth animations %s" % ("on" if Motion.enabled else "off"))

    def _video_double_click(self):
        self.click_timer.stop()
        if self._mini:
            self.exit_mini_player()     # in the corner player a double-click means "back to the window"
            return
        self.toggle_fullscreen()

    # ------------------------------------------------------------ drag and drop
    def _set_drag(self, on):
        self.stage_frame.set_drag(on)
        self.empty_state.set_drag(on)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self._set_drag(True)

    def dragLeaveEvent(self, event):
        self._set_drag(False)

    def dropEvent(self, event):
        self._set_drag(False)
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        enqueue = bool(event.keyboardModifiers() & Qt.ShiftModifier)
        self.open_paths(paths, enqueue=enqueue)

    # ------------------------------------------------------------ window events
    def eventFilter(self, obj, event):
        if obj is getattr(self, "audio_stage", None) and event.type() in (
            QEvent.Resize,
            QEvent.Show,
        ):
            if hasattr(self, "visualizer"):
                self.visualizer.setGeometry(self.audio_stage.rect())
        elif obj is getattr(self, "empty_state", None) and event.type() == QEvent.Show:
            mp = getattr(self, "media_player", None)
            if mp is not None and mp._active_file and mp._path:
                QTimer.singleShot(0, self._ensure_visualizer_visible)
        elif obj is getattr(self, "float_bar", None) and event.type() in (
            QEvent.Show,
            QEvent.Hide,
        ):
            self._update_float_bar_beat_state()
        return super().eventFilter(obj, event)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._shown_once:
            self._shown_once = True
            self.veil.clear()
        QTimer.singleShot(0, self.sync_overlays)

    def hideEvent(self, event):
        if self.fx is not None:
            self.fx.clear()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fx is not None:
            self.sync_overlays()

    def moveEvent(self, event):
        super().moveEvent(event)
        if self.fx is not None:
            self.sync_overlays()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            if self.isMinimized():
                if self.fx is not None:
                    self.fx.clear()
                self.float_bar.conceal(instant=True)
                self.mini_progress.conceal(instant=True)
            else:
                QTimer.singleShot(0, self.sync_overlays)

    def closeEvent(self, event):
        self.shutdown_features()   # (stores the real window size if the mini player is up)
        self._save_resume()
        self.library.flush()
        if not self.isFullScreen() and not self._mini:
            self.settings.setValue("geometry", self.saveGeometry())
        keep_awake(False)
        if hasattr(self, "_fb_beat_timer"):
            self._fb_beat_timer.stop()
        if hasattr(self, "yt_dialog"):
            self.yt_dialog.close()
        if hasattr(self, "eq_dialog"):
            self.eq_dialog.close()
        if hasattr(self, "visualizer"):
            self.visualizer.shutdown()
        self._stop_loopback()
        if self._install_on_exit and not self._update_launched:
            self._start_update_helper()      # installs as soon as this process has exited
        self._stop_background_workers()
        if self.fx is not None:
            self.fx.clear()
        self.float_bar.conceal(instant=True)
        self.mini_progress.conceal(instant=True)
        self.media_player.shutdown()
        super().closeEvent(event)

    def _stop_background_workers(self):
        for name in ("_update_worker", "_download_worker"):
            worker = getattr(self, name, None)
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:
                    pass
        dialog = getattr(self, "yt_dialog", None)
        if dialog is not None and hasattr(dialog, "shutdown"):
            try:
                dialog.shutdown()
            except Exception:
                pass


def main(argv=None):
    """Start the player in this process (no single-instance check: player.py does that)."""
    from .instance import create_application

    app, argv = create_application(sys.argv if argv is None else argv)
    app.setWindowIcon(make_app_icon())
    player = VideoPlayer()
    player.show()
    if len(argv) > 1:
        player.open_paths(argv[1:], replace=True)
    return app.exec_()
