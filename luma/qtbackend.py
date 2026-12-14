"""Basic playback when libmpv cannot be loaded: QtMultimedia (Windows Media Foundation).

luma.window tries the libmpv backend first. If libmpv-2.dll is missing, damaged, the wrong
architecture, or refuses to start on this PC, the window uses QtMediaBackend instead, so the
player still opens and plays videos at once (with a quiet notice in the status line).

It has exactly the interface of window.MpvPlayerBackend (the QMediaPlayer-style signals, statuses
and methods the rest of the app calls), so nothing else needs to know which engine runs. What
QtMultimedia cannot do is a harmless no-op here: the equalizer, embedded subtitle and audio track
choice, picture adjustments, zoom, tone mapping and the visualizer tap (the visualizer then uses
the Windows loopback capture). Formats are whatever Windows itself decodes: MP4 / H.264, MP3, AAC,
WMV and (with the Microsoft codec extensions) HEVC, MKV and more. YouTube links are resolved with
yt-dlp to a single progressive MP4 / M4A stream that Media Foundation can play.
"""

import logging
import os
import threading

from PyQt5.QtCore import QEvent, QObject, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtMultimedia import QMediaContent, QMediaMetaData, QMediaPlayer
from PyQt5.QtMultimediaWidgets import QVideoWidget

from .framegrab import storyboard_from_info
from .streams import chapters_from_info, is_real_title, stream_titles
from .subtitles import pick_caption_track
from .util import AUDIO_EXTS

log = logging.getLogger("luma.playback")


def _as_path(media):
    """A path / URL string from whatever setMedia() got (QMediaContent, QUrl, str or None)."""
    if media is None:
        return ""
    if hasattr(media, "isNull"):
        if media.isNull():
            return ""
        url = media.canonicalUrl()
        return url.toLocalFile() if url.isLocalFile() else url.toString()
    if hasattr(media, "toLocalFile"):
        return media.toLocalFile() if media.isLocalFile() else media.toString()
    return str(media)


class QtMediaBackend(QObject):
    """QMediaPlayer + QVideoWidget behind MpvPlayerBackend's interface."""

    StoppedState = 0
    PlayingState = 1
    PausedState = 2

    # the same numbers as QMediaPlayer.MediaStatus (and MpvPlayerBackend)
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
    durationChanged = pyqtSignal(int)
    stateChanged = pyqtSignal(int)
    mediaStatusChanged = pyqtSignal(int)
    error = pyqtSignal(int)
    metaDataChanged = pyqtSignal()
    videoAvailableChanged = pyqtSignal(bool)
    tracksChanged = pyqtSignal()
    chaptersChanged = pyqtSignal(list)
    streamInfoReady = pyqtSignal(dict)
    screenshotTaken = pyqtSignal(str, bool)
    audioBands = pyqtSignal(list, float)
    tapStatus = pyqtSignal(str)
    _resolved = pyqtSignal(int, str, dict)       # resolver thread -> GUI thread: (gen, url, info)
    _resolve_failed = pyqtSignal(int, str)

    supports_ab_loop = False     # playback.py loops A-B itself with setPosition()
    is_fallback = True

    def __init__(self, video_widget, parent=None, reason=""):
        super().__init__(parent)
        self.reason = str(reason or "")
        self._host = video_widget
        self._player = QMediaPlayer(self, QMediaPlayer.VideoSurface)
        self._video = QVideoWidget(video_widget)
        self._video.setAttribute(Qt.WA_TransparentForMouseEvents, True)   # clicks reach the stage
        self._video.setAspectRatioMode(Qt.KeepAspectRatio)
        self._video.setGeometry(video_widget.rect())
        self._video.show()
        video_widget.installEventFilter(self)
        self._player.setVideoOutput(self._video)

        self._path = ""
        self._active_file = False
        self._stopped = False
        self._stopping = False
        self._media_title = ""
        self._error_string = ""
        self._tap_broken = True          # no audio tap: the visualizer uses the loopback capture
        self._tap_on = False
        self._yt_quality = "1080"
        self._force_audio_only = False
        self._chapters = []
        self._gen = 0
        self._want_play = False
        self._stream_url = ""
        self._shutting_down = False

        p = self._player
        p.positionChanged.connect(lambda ms: self.positionChanged.emit(int(ms)))
        p.durationChanged.connect(lambda ms: self.durationChanged.emit(int(ms)))
        p.stateChanged.connect(lambda state: self.stateChanged.emit(int(state)))
        p.mediaStatusChanged.connect(self._on_status)
        p.videoAvailableChanged.connect(self.videoAvailableChanged.emit)
        p.metaDataChanged.connect(self._on_meta)
        p.error.connect(self._on_error)
        self._resolved.connect(self._on_resolved)
        self._resolve_failed.connect(self._on_resolve_failed)

    # ------------------------------------------------------------ the video widget follows the stage
    def eventFilter(self, obj, event):
        if obj is self._host and event.type() in (QEvent.Resize, QEvent.Show):
            self._video.setGeometry(self._host.rect())
        return False

    # ------------------------------------------------------------ player signals
    def _on_status(self, status):
        status = int(status)
        if status == self.LoadedMedia and self._want_play:
            self._player.play()
        self.mediaStatusChanged.emit(status)

    def _on_meta(self):
        title = self._player.metaData(QMediaMetaData.Title)
        if title and is_real_title(str(title)):
            self._media_title = str(title)
        self.metaDataChanged.emit()

    def _on_error(self, code):
        self._error_string = self._player.errorString() or "error %d" % int(code)
        log.warning("basic playback error on %r: %s", self._path, self._error_string)
        self.error.emit(int(code))

    # ------------------------------------------------------------ opening
    def setYouTubeQuality(self, quality):
        q = str(quality or "1080").lower()
        self._yt_quality = q
        self._force_audio_only = q == "audio"

    def setMedia(self, media):
        path = _as_path(media)
        self._gen += 1
        self._want_play = False
        self._chapters = []
        self._media_title = ""
        self._error_string = ""
        self._stream_url = ""
        self.chaptersChanged.emit([])
        self.tracksChanged.emit()
        if not path:
            self._path = ""
            self._active_file = False
            self._player.setMedia(QMediaContent())
            return
        self._path = path
        self._active_file = True
        self._stopped = False
        if path.lower().startswith(("http://", "https://")):
            self._player.setMedia(QMediaContent())
            self.mediaStatusChanged.emit(self.LoadingMedia)
            self._resolve(self._gen, path)
        else:
            self._force_audio_only = False
            self._player.setMedia(QMediaContent(QUrl.fromLocalFile(path)))

    def _resolve(self, gen, page_url):
        """yt-dlp -> one progressive MP4 (or M4A) URL: Media Foundation plays a single file, not
        separate video and audio streams."""
        audio = self._force_audio_only
        try:
            height = int(self._yt_quality)
        except (TypeError, ValueError):
            height = 1080
        if audio:
            fmt = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/best[ext=mp4]"
        else:
            fmt = ("best[ext=mp4][vcodec^=avc1][acodec!=none][height<=%d]/best[ext=mp4][acodec!=none]"
                   "/best[acodec!=none][vcodec!=none]" % height)

        def worker():
            try:
                import yt_dlp
                with yt_dlp.YoutubeDL({"format": fmt, "quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
                    info = ydl.extract_info(page_url, download=False)
                if isinstance(info, dict) and info.get("entries"):
                    info = info["entries"][0]
                url = str((info or {}).get("url") or "")
                title = str((info or {}).get("title") or "")
                stream_titles().register(title, page_url, (info or {}).get("webpage_url") or "", url)
                data = {
                    "page_url": page_url, "chapters": chapters_from_info(info), "caption": pick_caption_track(info),
                    "title": title, "storyboard": storyboard_from_info(info),
                    "thumbnail": str((info or {}).get("thumbnail") or ""),
                }
                if url:
                    self._resolved.emit(gen, url, data)
                else:
                    self._resolve_failed.emit(gen, "no playable stream")
            except Exception as exc:                      # network, yt-dlp missing or out of date
                try:
                    self._resolve_failed.emit(gen, str(exc) or exc.__class__.__name__)
                except RuntimeError:
                    pass

        threading.Thread(target=worker, name="luma-basic-resolve", daemon=True).start()

    def _on_resolved(self, gen, url, data):
        if self._shutting_down or gen != self._gen or not self._active_file:
            return
        title = data.get("title") or ""
        if is_real_title(title):
            self._media_title = title
        self._stream_url = url
        self._chapters = list(data.get("chapters") or [])
        self.chaptersChanged.emit(self._chapters)
        self.streamInfoReady.emit(dict(data))
        self._player.setMedia(QMediaContent(QUrl(url)))
        if self._want_play:
            self._player.play()

    def _on_resolve_failed(self, gen, message):
        if self._shutting_down or gen != self._gen:
            return
        self._error_string = "Could not open this stream: %s" % message
        log.warning("basic playback could not resolve %r: %s", self._path, message)
        self.mediaStatusChanged.emit(self.InvalidMedia)
        self.error.emit(self.ResourceError)

    # ------------------------------------------------------------ transport
    def play(self):
        if not self._active_file:
            return
        self._want_play = True
        self._stopped = False
        if self._player.mediaStatus() == QMediaPlayer.EndOfMedia:
            self._player.setPosition(0)
        if not self._player.media().isNull():
            self._player.play()
        else:
            self.stateChanged.emit(self.PlayingState)   # a stream still resolving: plays when ready

    def pause(self):
        self._want_play = False
        self._player.pause()

    def stop(self, unload=False):
        self._want_play = False
        self._stopped = True
        self._player.stop()
        if unload:
            self._active_file = False
            self._player.setMedia(QMediaContent())
        self.positionChanged.emit(0)

    def setPosition(self, position_ms):
        if self._active_file:
            self._player.setPosition(int(max(0, position_ms)))

    def position(self):
        return int(self._player.position())

    def duration(self):
        return int(max(0, self._player.duration()))

    def state(self):
        if self._want_play and self._player.media().isNull() and self._active_file:
            return self.PlayingState
        return int(self._player.state())

    def mediaStatus(self):
        return int(self._player.mediaStatus())

    def setVolume(self, volume):
        self._player.setVolume(int(max(0, min(100, volume))))

    def setPlaybackRate(self, rate):
        self._player.setPlaybackRate(float(rate))

    def frameStep(self, forward=True, frame_ms=42):
        if not self._active_file:
            return
        self._want_play = False
        self._player.pause()
        step = max(1, int(frame_ms))
        self._player.setPosition(max(0, self._player.position() + (step if forward else -step)))

    def chapters(self):
        return list(self._chapters)

    # ------------------------------------------------------------ what this engine can tell
    def errorString(self):
        return self._error_string

    def isAudioOnly(self):
        if not self._active_file:
            return False
        if self._force_audio_only or self._path.lower().endswith(AUDIO_EXTS):
            return True
        loaded = self._player.mediaStatus() in (QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia,
                                                QMediaPlayer.BufferingMedia, QMediaPlayer.EndOfMedia)
        return loaded and not self._player.isVideoAvailable()

    def isVideoAvailable(self):
        return self._active_file and not self.isAudioOnly() and self._player.isVideoAvailable()

    def hasPreviewVideo(self):
        return self.isVideoAvailable()

    def previewStreamUrl(self):
        if not self._active_file or not self._path.lower().startswith(("http://", "https://")):
            return "", ""
        return self._stream_url, ""

    def resolution(self):
        size = self._player.metaData(QMediaMetaData.Resolution)
        return size if isinstance(size, QSize) and size.isValid() else QSize()

    def videoCodec(self):
        return str(self._player.metaData(QMediaMetaData.VideoCodec) or "")

    def videoFps(self):
        try:
            return float(self._player.metaData(QMediaMetaData.VideoFrameRate) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def audioInfo(self):
        parts = []
        codec = self._player.metaData(QMediaMetaData.AudioCodec)
        if codec:
            parts.append(str(codec))
        rate = self._player.metaData(QMediaMetaData.SampleRate)
        try:
            if rate and int(rate) > 0:
                parts.append("%g kHz" % round(int(rate) / 1000.0, 1))
        except (TypeError, ValueError):
            pass
        return "   ·   ".join(parts)

    def audioTracks(self):
        return []

    def subtitleTracks(self):
        return []

    # ------------------------------------------------------------ picture
    def setAspectMode(self, kind, ratio=None):
        mode = {"stretch": Qt.IgnoreAspectRatio, "fill": Qt.KeepAspectRatioByExpanding}.get(kind, Qt.KeepAspectRatio)
        self._video.setAspectRatioMode(mode)

    def screenshot(self, out_path):
        pixmap = self._video.grab()
        saved = False
        try:
            saved = not pixmap.isNull() and pixmap.save(out_path)
        except Exception:
            saved = False
        QTimer.singleShot(0, lambda: self.screenshotTaken.emit(out_path, bool(saved)))

    # ------------------------------------------------------------ the visualizer tap: not here
    def setVisualizerTap(self, on):
        on = bool(on)
        if on == self._tap_on:
            return
        self._tap_on = on
        QTimer.singleShot(0, lambda: self.tapStatus.emit("failed" if on else "off"))

    def tapLead(self):
        return 0.0

    # ------------------------------------------------------------ mpv-only features: quietly ignored
    def setAudioTrack(self, track_id):
        pass

    def setSubtitleTrack(self, track_id):
        pass

    def setSubtitleVisible(self, on):
        pass

    def setPictureAdjust(self, name, value):
        pass

    def setZoomPan(self, zoom, pan_x, pan_y):
        pass

    def setAudioFilter(self, af_string):
        pass

    def setAbLoop(self, a_ms, b_ms):
        pass

    def setSubDelay(self, ms):
        pass

    def setToneMapping(self, on):
        pass

    def shutdown(self):
        self._shutting_down = True
        self._gen += 1
        try:
            self._player.stop()
            self._player.setMedia(QMediaContent())
        except RuntimeError:
            pass
