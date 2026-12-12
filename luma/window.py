"""The main window: wires the widgets, overlays and playback together, and owns the app's state."""

import functools
import locale
import os
import sys

from PyQt5.QtCore import QEvent, QObject, QPoint, QSettings, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices, QKeySequence, QResizeEvent
from PyQt5.QtWidgets import (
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
from .motion import Glide, Motion
from .overlay import FloatingBar, FxOverlay, MiniProgress
from .playback import PlaybackMixin
from .stage import VideoSurface
from .store import Library
from .subs_mixin import UNSET, SubtitleMixin
from .theme import THEMES
from .ui_build import BuildMixin
from .updater import UpdateCheckWorker, UpdateDetailsDialog, UpdateNotificationBanner
from .util import AUDIO_EXTS, keep_awake
from .visualizer import AudioVisualizerWidget
from .youtube import YouTubeDialog, find_ytdlp_executable

APP_VERSION = str(__version__)


def _prepare_mpv_dll():
    """Ensure Windows locates libmpv-2.dll in the app folder or PyInstaller bundle."""
    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(sys._MEIPASS)
        candidates.append(os.path.dirname(sys.executable))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(here)
    candidates.append(os.path.dirname(here))
    candidates.append(os.getcwd())
    seen = set()
    for folder in candidates:
        if folder and folder not in seen and os.path.isdir(folder):
            seen.add(folder)
            os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(folder)
                except OSError:
                    pass


_prepare_mpv_dll()
try:
    locale.setlocale(locale.LC_NUMERIC, "C")
except locale.Error:
    pass

try:
    import mpv
except Exception as _mpv_import_error:  # pragma: no cover
    mpv = None
    _MPV_IMPORT_ERR = _mpv_import_error
else:
    _MPV_IMPORT_ERR = None


class MpvPlayerBackend(QObject):
    """Thread-safe PyQt5 adapter around libmpv (python-mpv) for universal & YouTube playback."""

    StoppedState = 0
    PlayingState = 1
    PausedState = 2

    NoMedia = 0
    LoadingMedia = 1
    LoadedMedia = 2
    StalledMedia = 3
    BufferingMedia = 4
    BufferedMedia = 5
    EndOfMedia = 6
    InvalidMedia = 7

    NoError = 0
    ResourceError = 1
    FormatError = 2

    positionChanged = pyqtSignal(int)
    _position_pulse = pyqtSignal()    # mpv's thread -> the GUI thread: "a newer position is waiting"
    durationChanged = pyqtSignal(int)
    stateChanged = pyqtSignal(int)
    mediaStatusChanged = pyqtSignal(int)
    error = pyqtSignal(int)
    metaDataChanged = pyqtSignal()
    videoAvailableChanged = pyqtSignal(bool)

    def __init__(self, video_widget, parent=None):
        super().__init__(parent)
        if mpv is None:
            raise RuntimeError(
                "Could not load python-mpv / libmpv-2.dll (%s). "
                "Install python-mpv and place libmpv-2.dll in the luma-video-player folder."
                % _MPV_IMPORT_ERR
            )

        self._state = self.StoppedState
        self._status = self.NoMedia
        self._path = ""
        self._active_file = False
        self._eof_reached = False
        self._time_pos_sec = 0.0
        self._duration_sec = 0.0
        self._width = 0
        self._height = 0
        self._video_codec = ""
        self._audio_codec = ""
        self._sample_rate = 0
        self._channels = ""
        self._fps = 0.0
        self._media_title = ""
        self._force_audio_only = False
        self._error_string = ""
        self._shutting_down = False
        self._pos_pending = False
        self._position_pulse.connect(self._deliver_position)   # crosses threads as a queued call

        wid = str(int(video_widget.winId()))
        ytdl_exe = find_ytdlp_executable()
        mpv_opts = dict(
            wid=wid,
            vo="gpu,direct3d",
            hwdec="auto-safe",
            keep_open="yes",
            idle="yes",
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
        self._register_observers()

    def _register_observers(self):
        @self.mpv.property_observer("time-pos")
        def _on_time_pos(_name, value):
            if self._shutting_down or value is None:
                return
            self._time_pos_sec = max(0.0, float(value))
            # mpv reports once per video frame, from its own thread. Queue at most one wake-up for
            # the GUI thread: if the interface is busy drawing, it then handles the newest position
            # once instead of replaying a backlog of stale ones.
            if not self._pos_pending:
                self._pos_pending = True
                self._position_pulse.emit()

        @self.mpv.property_observer("duration")
        def _on_duration(_name, value):
            if self._shutting_down or value is None:
                return
            sec = max(0.0, float(value))
            if sec > 0:
                self._duration_sec = sec
                self.durationChanged.emit(int(round(sec * 1000.0)))

        @self.mpv.property_observer("pause")
        def _on_pause(_name, paused):
            if self._shutting_down or not self._active_file or self._eof_reached:
                return
            new_state = self.PausedState if paused else self.PlayingState
            if new_state != self._state:
                self._state = new_state
                self.stateChanged.emit(new_state)

        @self.mpv.property_observer("eof-reached")
        def _on_eof(_name, reached):
            if self._shutting_down or not self._active_file:
                return
            if reached and not self._eof_reached:
                self._eof_reached = True
                self._status = self.EndOfMedia
                self._state = self.StoppedState
                self.mediaStatusChanged.emit(self.EndOfMedia)
                self.stateChanged.emit(self.StoppedState)

        @self.mpv.property_observer("width")
        def _on_width(_name, value):
            if self._shutting_down or not value:
                return
            w = int(value)
            if w > 0 and w != self._width:
                self._width = w
                if self._height > 0:
                    self.videoAvailableChanged.emit(not self.isAudioOnly())
                    self.metaDataChanged.emit()

        @self.mpv.property_observer("height")
        def _on_height(_name, value):
            if self._shutting_down or not value:
                return
            h = int(value)
            if h > 0 and h != self._height:
                self._height = h
                if self._width > 0:
                    self.videoAvailableChanged.emit(not self.isAudioOnly())
                    self.metaDataChanged.emit()

        @self.mpv.event_callback("file-loaded")
        def _on_file_loaded(_event):
            if self._shutting_down or not self._active_file:
                return
            self._refresh_metadata()
            if self._duration_sec > 0:
                self.durationChanged.emit(int(round(self._duration_sec * 1000.0)))
            self.videoAvailableChanged.emit(self.isVideoAvailable())
            self.metaDataChanged.emit()
            self._status = self.BufferedMedia
            self.mediaStatusChanged.emit(self.BufferedMedia)
            try:
                paused = bool(self.mpv.pause)
            except Exception:
                paused = False
            new_state = self.PausedState if paused else self.PlayingState
            self._state = new_state
            self.stateChanged.emit(new_state)

        @self.mpv.event_callback("end-file")
        def _on_end_file(event):
            if self._shutting_down:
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
        self._pos_pending = False   # cleared first: a report that lands right now queues the next pulse
        if self._shutting_down:
            return
        self.positionChanged.emit(int(round(self._time_pos_sec * 1000.0)))

    def _refresh_metadata(self):
        try:
            title = self.mpv.media_title
            if title:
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
        try:
            if q == "audio":
                self._force_audio_only = True
                self.mpv.vid = "no"
                self.mpv.ytdl_format = "bestaudio/best"
            elif q == "best":
                self._force_audio_only = False
                self.mpv.vid = "auto"
                self.mpv.ytdl_format = "bestvideo+bestaudio/best"
            else:
                h = int(q)
                self._force_audio_only = False
                self.mpv.vid = "auto"
                self.mpv.ytdl_format = (
                    f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
                )
        except Exception:
            pass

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
            self.stop()
            self._status = self.NoMedia
            self.mediaStatusChanged.emit(self.NoMedia)
            return

        if not path.lower().startswith(("http://", "https://")):
            self._force_audio_only = False
            try:
                self.mpv.vid = "auto"
            except Exception:
                pass

        self._path = path
        self._active_file = True
        self._eof_reached = False
        self._error_string = ""
        self._media_title = ""
        self._time_pos_sec = 0.0
        self._duration_sec = 0.0
        self._width = 0
        self._height = 0
        self._video_codec = ""
        self._audio_codec = ""
        self._sample_rate = 0
        self._channels = ""
        self._fps = 0.0
        self._status = self.LoadingMedia
        self.mediaStatusChanged.emit(self.LoadingMedia)
        self.mpv.pause = False
        self.mpv.loadfile(self._path, "replace")

    def play(self):
        if not self._active_file:
            return
        if self._eof_reached:
            self._eof_reached = False
            self.mpv.seek(0.0, reference="absolute", precision="exact")
        self.mpv.pause = False
        self._state = self.PlayingState
        self.stateChanged.emit(self.PlayingState)

    def pause(self):
        if not self._active_file:
            return
        self.mpv.pause = True
        self._state = self.PausedState
        self.stateChanged.emit(self.PausedState)

    def stop(self):
        self._active_file = False
        self._eof_reached = False
        self._force_audio_only = False
        self._time_pos_sec = 0.0
        try:
            self.mpv.command("stop")
        except Exception:
            pass
        if self._state != self.StoppedState:
            self._state = self.StoppedState
            self.stateChanged.emit(self.StoppedState)

    def setPosition(self, position_ms):
        if not self._active_file:
            return
        sec = max(0.0, float(position_ms) / 1000.0)
        self._time_pos_sec = sec
        try:
            self.mpv.seek(sec, reference="absolute", precision="exact")
        except Exception:
            try:
                self.mpv.time_pos = sec
            except Exception:
                pass

    def position(self):
        return int(round(self._time_pos_sec * 1000.0))

    def duration(self):
        return int(round(self._duration_sec * 1000.0))

    def state(self):
        return self._state

    def mediaStatus(self):
        return self._status

    def setVolume(self, volume):
        try:
            self.mpv.volume = float(max(0, min(100, volume)))
        except Exception:
            pass

    def setPlaybackRate(self, rate):
        try:
            self.mpv.speed = float(rate)
        except Exception:
            pass

    def setAudioFilter(self, af_string):
        try:
            self.mpv.af = af_string or ""
        except Exception:
            pass

    def errorString(self):
        return self._error_string

    def isAudioOnly(self):
        if self._force_audio_only:
            return True
        if self._path.lower().endswith(AUDIO_EXTS):
            return True
        try:
            tracks = self.mpv.track_list or []
            video_tracks = [t for t in tracks if t.get("type") == "video" and not t.get("albumart")]
            if tracks and not video_tracks:
                return True
        except Exception:
            pass
        return False

    def isVideoAvailable(self):
        if self.isAudioOnly():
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

    def shutdown(self):
        self._shutting_down = True
        try:
            self.mpv.terminate()
        except Exception:
            pass


class VideoPlayer(BuildMixin, PlaybackMixin, SubtitleMixin, ImmersiveMixin, QMainWindow):
    _applied_af = None        # the audio filter chain mpv currently has
    _eq_announced = None      # (enabled, preset) the last equalizer toast spoke about

    def __init__(self):
        super().__init__()
        self.fx = None
        self.settings = QSettings(ORG_NAME, "Player")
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

        # build_ui() ට පෙර transport methods wrap කිරීම (Main Play button, Center click, Shortcuts සියල්ලටම)
        self._wrap_stream_transport_methods()

        # ---- build UI first so video_widget is parented inside VideoHost before winId() is queried
        self.video_widget = VideoSurface()
        self.inset = Glide(1.0, self)
        self.inset.changed.connect(self._apply_inset)
        self.build_ui()

        self._header_title_lbl = self._find_header_title_label()

        # ---- initialize embedded libmpv backend using the final child HWND
        self.media_player = MpvPlayerBackend(self.video_widget, self)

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
        if hasattr(self, "empty_state"):
            self.empty_state.installEventFilter(self)

        # ---- YouTube Search & Stream Dialog + 10-Band Audio Equalizer (Separate top-level windows for clean IME)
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
        self.update_banner.detailsClicked.connect(self._open_update_details)
        self.update_banner.downloadClicked.connect(self._download_latest_update)
        self._mount_update_banner()
        self._update_shortcut = QShortcut(QKeySequence("Ctrl+U"), self)
        self._update_shortcut.activated.connect(lambda: self.check_for_updates(manual=True))

        # ---- windows that float above the picture
        self.fx = FxOverlay(self, self.overlay_area, self.video_rect)
        self.float_bar = FloatingBar(self)
        self.mini_progress = MiniProgress(self)
        self.veil = Veil(self.centralWidget())

        # ---- timers
        self.fs_timer = self._timer(2500, self.hide_fs_controls, once=True)
        self.mouse_poll = self._timer(80, self.poll_mouse)
        self.click_timer = self._timer(220, self.toggle_playback, once=True)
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
        self.shortcuts = bind_shortcuts(self)

        self._restore_settings()
        self._apply_equalizer_state(self.eq_dialog.get_state(), announce=False)

        QTimer.singleShot(2500, lambda: self.check_for_updates(manual=False))

    # ------------------------------------------------------------ stream transport overrides
    def toggle_playback(self):
        """Main Play button, Center video click, සහ Spacebar සඳහා YouTube-aware Play/Pause."""
        if self._is_stream_active():
            self._stream_toggle_playback()
            return
        super().toggle_playback()

    def _is_stream_active(self):
        mp = getattr(self, "media_player", None)
        return bool(
            mp is not None
            and mp._active_file
            and mp._path.lower().startswith(("http://", "https://"))
        )

    def _wrap_stream_transport_methods(self):
        for name, fn in list(PlaybackMixin.__dict__.items()):
            if not callable(fn) or name.startswith("__") or name == "toggle_playback":
                continue

            if name in ("skip", "seek_relative", "seek_by", "jump", "nudge_position"):
                orig = getattr(self, name)

                @functools.wraps(fn)
                def _wrapped_skip(delta, *args, orig_fn=orig, **kwargs):
                    if self._is_stream_active():
                        self._stream_skip(delta)
                        return
                    return orig_fn(delta, *args, **kwargs)

                setattr(self, name, _wrapped_skip)

            elif name in ("prev_track", "previous_track", "previous_video", "prev", "previous", "play_prev"):
                orig = getattr(self, name)

                @functools.wraps(fn)
                def _wrapped_prev(*args, orig_fn=orig, **kwargs):
                    if self._is_stream_active():
                        self._stream_prev()
                        return
                    return orig_fn(*args, **kwargs)

                setattr(self, name, _wrapped_prev)

            elif name in ("next_track", "next_video", "next", "play_next"):
                orig = getattr(self, name)

                @functools.wraps(fn)
                def _wrapped_next(*args, orig_fn=orig, **kwargs):
                    # `next_video(auto=True)` is the end-of-media advance; the stream queue has its
                    # own handler for that, so only a deliberate Next press is taken over here
                    automatic = bool(kwargs.get("auto") or (args and args[0] is True))
                    if self._is_stream_active() and not automatic:
                        self._stream_next()
                        return True
                    return orig_fn(*args, **kwargs)

                setattr(self, name, _wrapped_next)

            elif name in ("stop", "stop_playback"):
                orig = getattr(self, name)

                @functools.wraps(fn)
                def _wrapped_stop(*args, orig_fn=orig, **kwargs):
                    if self._is_stream_active():
                        self._stream_stop()
                        return
                    return orig_fn(*args, **kwargs)

                setattr(self, name, _wrapped_stop)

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
        self.media_player.stop()
        self._vis_path = ""
        self._yt_current_item = None
        self._yt_current_title = ""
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
            if mp._path.lower().startswith(("http://", "https://")):
                display_title = mp._media_title or self._yt_current_title
                if display_title:
                    self.setWindowTitle(f"{display_title} - {APP_NAME}")
                    self._set_header_title(display_title)
                    if mp.isAudioOnly() and hasattr(self, "visualizer"):
                        self.visualizer.track_title = display_title
                        self.visualizer.update()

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
        if enqueue and self.media_player._active_file:
            self._yt_queue.append((url, title, quality))
            self.toast(f"Added to queue: {title} ({len(self._yt_queue)} waiting)")
            return

        self._play_youtube_item(url, title, quality, record_history=True)

    def _play_youtube_item(self, url, title, quality, record_history=True):
        if record_history and self._yt_current_item is not None and self._is_stream_active():
            self._yt_history.append(self._yt_current_item)

        self._yt_current_item = (url, title, quality)
        self._yt_current_title = title or "YouTube Stream"
        self._vis_path = ""
        self.setWindowTitle(f"{self._yt_current_title} - {APP_NAME}")
        self._set_header_title(self._yt_current_title)

        self.media_player.setYouTubeQuality(quality)
        self.toast(f"Loading YouTube: {self._yt_current_title}...")
        self.media_player.setMedia(url)

        if quality == "audio" and hasattr(self, "visualizer"):
            self._vis_path = url
            self.visualizer.set_track(url, title=self._yt_current_title)
            self._ensure_visualizer_visible()
            self.visualizer.update_playback_state(True, 0.0, self.speed)
        else:
            self._ensure_visualizer_visible()
            self._release_cover()
            QTimer.singleShot(50, self._fit_video_surface)

    def _on_stream_status_changed(self, status):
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
        dlg.exec_()

    def _on_skip_version(self, ver):
        self.settings.setValue("updates/skipped_version", str(ver))
        self.update_banner.dismiss()
        self.toast(f"Skipped update v{ver}")

    def _download_latest_update(self):
        if not self._latest_update_info:
            return
        url = self._latest_update_info.get("download_url") or self._latest_update_info.get("release_url")
        if url:
            QDesktopServices.openUrl(QUrl(url))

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
        if af_str != self._applied_af:       # dragging a band sends many updates; only real changes reach mpv
            self._applied_af = af_str
            self.media_player.setAudioFilter(af_str)
        self._style_toolbar_buttons()
        key = (bool(state.get("enabled", True)), state.get("preset", "Custom"))
        if announce and key != self._eq_announced:   # one toast per preset / bypass change, not one per drag step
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
            self.audio_stage.set_covered(True)   # the stage's own animation would be hidden anyway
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

    def _sync_visualizer_media(self, *_args):
        if not hasattr(self, "visualizer"):
            return
        mp = self.media_player
        if mp.isAudioOnly() and mp._active_file and mp._path:
            if self._vis_path != mp._path:
                self._vis_path = mp._path
                custom_title = (
                    self._yt_current_title
                    if mp._path.lower().startswith(("http://", "https://"))
                    else None
                )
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
        self.toast("Smooth animations %s" % ("on" if Motion.enabled else "off"))

    def _video_double_click(self):
        self.click_timer.stop()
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
        self._save_resume()
        self.library.flush()
        if not self.isFullScreen():
            self.settings.setValue("geometry", self.saveGeometry())
        keep_awake(False)
        if hasattr(self, "yt_dialog"):
            self.yt_dialog.close()
        if hasattr(self, "eq_dialog"):
            self.eq_dialog.close()
        if hasattr(self, "visualizer"):
            self.visualizer.shutdown()
        self._stop_background_workers()
        if self.fx is not None:
            self.fx.clear()
        self.float_bar.conceal(instant=True)
        self.mini_progress.conceal(instant=True)
        self.media_player.shutdown()
        super().closeEvent(event)

    def _stop_background_workers(self):
        """Ask every helper thread to finish before the window goes away (no 'thread destroyed'
        crashes, no half-written temp files)."""
        worker = getattr(self, "_update_worker", None)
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
    argv = list(sys.argv if argv is None else argv)
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except (AttributeError, TypeError):
        pass
    app = QApplication(argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(ORG_NAME)
    app.setStyle("Fusion")
    app.setWindowIcon(make_app_icon())
    player = VideoPlayer()
    player.show()
    if len(argv) > 1:
        player.open_paths(argv[1:], replace=True)
    return app.exec_()