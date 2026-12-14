"""Premium features of the main window, wired together in one mixin.

 1. Ambient Cinema Glow   - the picture's edge colours glow around the stage (ambient.py)
 2. Seek bar preview      - the frame under the mouse inside the seek bar's time bubble, for every video:
                            local files and direct URLs from thumbs.VideoThumbnailProvider
                            (ffmpeg, else a hidden libmpv), YouTube from storyboards. Audio-only
                            media keeps the plain time bubble
 3. HDR tone mapping      - mpv's BT.2390 tone mapping with peak detection (menu, QSettings)
 4. Subtitle delay        - G / H = -/+0.1 s, Shift = 0.5 s, reset in the subtitle menu
 5. A-B loop              - [ marks A, ] marks B (mpv loops without a gap), \\ clears
 6. Home hub              - "Continue Watching & Recent" cards when nothing plays (home.py)
 7. Synced lyrics         - L: .lrc beside audio files / YouTube captions over the visualizer
 8. YouTube offline save  - MP3 / MP4 buttons in the YouTube dialog (downloads.py)

The heavy work (frame grabs, sprite and thumbnail downloads, yt-dlp saves) runs on daemon
threads; timers here run only while their feature is visible and doing something.
"""

import os

from PyQt5.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from PyQt5.QtGui import QPixmap

from .ambient import AmbientController, AmbientGlow
from .downloads import DownloadManager
from .extras import CaptionWorker
from .framegrab import FrameGrabber, StoryboardLoader, WebThumbLoader, thumb_key
from .home import HomeHistory
from .lyrics import LyricsOverlay, LyricTrack, find_lrc, lines_from_cues, read_lrc
from .thumbs import VideoThumbnailProvider, is_segmented
from .streams import youtube_id
from .theme import rpx
from .util import AUDIO_EXTS, format_time

HISTORY_TICK_MS = 5000


class _Watcher(QObject):
    """Calls `callback` when a watched widget moves, resizes, shows or hides."""

    def __init__(self, callback, parent):
        super().__init__(parent)
        self._callback = callback

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Resize, QEvent.Move, QEvent.Show, QEvent.Hide):
            try:
                self._callback()
            except RuntimeError:      # the window is being torn down
                pass
        return False


class PremiumMixin:
    # ================================================================ setup
    def init_features(self):
        super().init_features()
        mp = self.media_player
        root = self.centralWidget()

        # 1. ambient glow
        self.ambient_on = self._flag("ambient_glow", False)
        self.ambient_glow = AmbientGlow(root)
        self._ambient = AmbientController(self.ambient_glow, self._ambient_rect, self._ambient_can_sample)
        self._watch = _Watcher(self._layout_premium, self)
        self.stage_frame.installEventFilter(self._watch)

        # 2. seek preview
        self.seek_preview = self.position_slider.bubble     # the preview lives in the seek bar's bubble
        self.frame_grabber = FrameGrabber()
        self.thumbs = VideoThumbnailProvider(self.frame_grabber, self)
        self.thumbs.ready.connect(self._on_thumb_ready)
        self.thumbs.failed.connect(self._on_thumb_failed)
        self.storyboards = StoryboardLoader()
        self.storyboards.signals.sprite_ready.connect(self._on_sprite_ready)
        self.storyboards.signals.sprite_failed.connect(self._on_sprite_failed)
        self._storyboard = None
        self._hover = None                       # (ms, anchor, chapter) under the mouse
        self.position_slider.hoverAt.connect(self._on_seek_hover)
        self.position_slider.hoverLeft.connect(self._on_seek_leave)

        # 3. HDR
        self.hdr_tone = self._flag("hdr_tone_mapping", True)
        mp.setToneMapping(self.hdr_tone)

        # 6. home hub
        self.home_history = HomeHistory(self.settings)
        self._home_thumbs = {}                   # target -> QPixmap
        self._home_keys = {}                     # cache key -> target
        self._home_seek = None                   # (target, ms) to apply once a stream is loaded
        self.web_thumbs = WebThumbLoader()
        self.web_thumbs.signals.ready.connect(self._on_home_thumb)
        self.frame_grabber.signals.thumb_ready.connect(self._on_home_thumb)
        self.empty_state.play_home.connect(self.open_home_item)
        self.empty_state.clear_home.connect(self.clear_home_history)
        self.empty_state.open_youtube.connect(self.toggle_youtube_dialog)
        self._history_timer = QTimer(self)
        self._history_timer.setInterval(HISTORY_TICK_MS)
        self._history_timer.timeout.connect(self._history_tick)
        self._history_ticks = 0
        self._history_entry = None               # (kind, target) of what plays now

        # 7. lyrics
        self.lyrics_on = self._flag("synced_lyrics", False)
        self.lyrics_overlay = LyricsOverlay(self.visualizer)
        self.visualizer.installEventFilter(self._watch)
        self._lyrics_for = None                  # what the loaded lyrics belong to
        self._lyrics_worker = None
        self._lyrics_said_none = None

        # 8. downloads
        self.downloads = DownloadManager(self)
        self.downloads.progress.connect(self._on_save_progress)
        self.downloads.finished.connect(self._on_save_finished)
        self.downloads.failed.connect(self._on_save_failed)
        self.downloads.queued.connect(self._on_save_queued)
        self.yt_dialog.saveRequested.connect(self.save_youtube)

        mp.mediaStatusChanged.connect(self._on_premium_status)
        mp.stateChanged.connect(self._on_premium_state)
        mp.durationChanged.connect(self._on_premium_duration)
        mp.positionChanged.connect(self._on_premium_position)
        mp.streamInfoReady.connect(self._on_premium_stream_info)
        QTimer.singleShot(0, self._refresh_home)

    def shutdown_features(self):
        self._history_tick(force_flush=True)
        self._ambient.stop()
        self.thumbs.shutdown()
        self.frame_grabber.shutdown()
        self.downloads.shutdown()
        if self._lyrics_worker is not None:
            self._lyrics_worker.cancel()
        try:
            self.position_slider.bubble.hide()
        except RuntimeError:
            pass
        super().shutdown_features()

    def _embedded_sub_active(self):
        return getattr(self, "_embedded_sid", None) is not None

    def sync_overlays(self):
        super().sync_overlays()
        self._layout_premium()
        self._ambient_update()

    def _layout_premium(self):
        if not hasattr(self, "ambient_glow"):
            return
        root = self.centralWidget()
        frame = self.stage_frame
        if frame.isVisible():
            rect = QRect(frame.mapTo(root, QPoint(0, 0)), frame.size())
            self.ambient_glow.follow(rect, rpx("rvideo"))
        vis = self.visualizer
        self.lyrics_overlay.setGeometry(0, 10, vis.width(), min(150, max(90, vis.height() // 4)))

    # ================================================================ 1. ambient glow
    def toggle_ambient_glow(self):
        self.ambient_on = not self.ambient_on
        self.settings.setValue("ambient_glow", self.ambient_on)
        self._ambient_update()
        self.toast("Ambient Cinema Glow: %s" % ("on" if self.ambient_on else "off"), "film")

    def _ambient_wanted(self):
        mp = self.media_player
        return (self.ambient_on and mp._active_file and not mp.isAudioOnly() and self.is_playing_video()
                and not self._immersive and not self._mini and self.isVisible() and not self.isMinimized())

    def is_playing_video(self):
        return self.video_host.isVisible()

    def _ambient_update(self):
        if not hasattr(self, "_ambient"):
            return
        if self._ambient_wanted():
            self._layout_premium()
            self._ambient.start()
        elif self._ambient.active() or self.ambient_glow.isVisible():
            self._ambient.stop()

    def _ambient_rect(self):
        """The visible picture in screen coordinates."""
        central = self.centralWidget()
        rect = self.video_rect()
        return QRect(central.mapToGlobal(rect.topLeft()), rect.size())

    def _ambient_can_sample(self):
        # another window over Luma would tint the glow: sample only while Luma is in front
        return self.isActiveWindow() and self.is_playing()

    # ================================================================ 2. seek preview
    def _preview_plan(self):
        """What the seek bar can preview for the media playing now:
            None                                  - the time bubble alone (audio only, live, no media)
            ("storyboard", None)                  - YouTube sprite sheets
            ("frames", (key, source, user agent)) - frames from self.thumbs"""
        mp = self.media_player
        if not mp._active_file or not mp.hasPreviewVideo() or mp.duration() <= 0:
            return None
        if self._is_stream_active():
            if self._storyboard:
                return ("storyboard", None)
            if youtube_id(mp._path):
                return None                     # YouTube: storyboards or nothing
            source, user_agent = mp.previewStreamUrl()
            if not source or is_segmented(source):
                return None                     # not resolved yet / HLS-DASH live streams
            return ("frames", (mp._path, source, user_agent))
        return ("frames", (mp._path, mp._path, ""))

    def _preview_source(self):
        plan = self._preview_plan()
        return plan[0] if plan else None

    def _on_seek_hover(self, ms, anchor, chapter):
        self._hover = (ms, anchor, chapter)
        plan = self._preview_plan()
        if plan is None:
            self._hide_preview()         # audio only: just the time (and chapter) bubble
            return
        kind, media = plan
        if kind == "storyboard":
            if self.storyboards.failed(self._storyboard, ms):
                self._hide_preview()
                return
            image = self.storyboards.tile(self._storyboard, ms)
            self._show_preview(image, loading=image is None)
            return
        key, source, user_agent = media
        thumbs = self.thumbs
        thumbs.set_media(key, source, self.media_player.duration(), user_agent)
        if not thumbs.available():
            self._hide_preview()
            return
        bucket = thumbs.bucket(ms)
        frame = thumbs.cached(bucket)
        if frame is not None:
            self._show_preview(frame)
            return
        if thumbs.is_failed(bucket):
            frame = thumbs.nearest(bucket)
            if frame is not None:
                self._show_preview(frame)
            else:
                self._hide_preview()
            return
        thumbs.request(bucket)                  # throttled: frames stream in while the mouse moves
        frame = thumbs.nearest(bucket)
        self._show_preview(frame, loading=frame is None)

    def _show_preview(self, image, loading=False):
        """The seek bar's one bubble turns into the frame card (it carries the time itself).
        Called before the bubble is placed on a hover, and on its own when a frame lands later:
        set_frame() then repaints and raises the bubble at once."""
        if self._hover is None:
            return
        try:
            self.position_slider.bubble.set_frame(image, loading=loading)
        except RuntimeError:            # closing: the bubble window is gone already
            pass

    def _hide_preview(self):
        """The bubble goes back to the compact time pill (audio only, no frame possible)."""
        try:
            self.position_slider.bubble.clear_frame()
        except RuntimeError:
            pass

    def _on_seek_leave(self):
        self._hover = None              # the seek bar fades the bubble out itself; its look stays

    def _hover_frame(self):
        """The best frame for the hovered time: exact, else a neighbour, else None."""
        bucket = self.thumbs.bucket(self._hover[0])
        frame = self.thumbs.cached(bucket)
        return frame if frame is not None else self.thumbs.nearest(bucket)

    def _on_thumb_ready(self, key, _bucket, _frame):
        if self._hover is None or key != self.thumbs.media_key or not self.position_slider.bubble.showing():
            return
        if self._preview_source() != "frames":
            return
        frame = self._hover_frame()
        if frame is not None:
            self._show_preview(frame)

    def _on_thumb_failed(self, key, bucket):
        if self._hover is None or key != self.thumbs.media_key:
            return
        if not self.thumbs.available():
            self._hide_preview()         # nothing can make frames for this media
            return
        if self.thumbs.bucket(self._hover[0]) == bucket:
            frame = self.thumbs.nearest(bucket)
            if frame is not None:
                self._show_preview(frame)
            else:
                self._hide_preview()     # back to the time bubble alone

    def _on_sprite_ready(self, _url):
        if self._hover is not None and self._preview_source() == "storyboard":
            image = self.storyboards.tile(self._storyboard, self._hover[0])
            if image is not None:
                self._show_preview(image)

    def _on_sprite_failed(self, _url):
        if self._hover is not None and self._preview_source() == "storyboard":
            if self.storyboards.failed(self._storyboard, self._hover[0]):
                self._hide_preview()

    # ================================================================ 3. HDR
    def toggle_hdr_tone_mapping(self):
        self.hdr_tone = not self.hdr_tone
        self.settings.setValue("hdr_tone_mapping", self.hdr_tone)
        self.media_player.setToneMapping(self.hdr_tone)
        self.toast("HDR Tone Mapping: %s" % ("on (BT.2390)" if self.hdr_tone else "off"), "film")

    # ================================================================ 4. subtitle delay keys
    def sub_delay_earlier(self):
        self.change_sub_delay(-100)

    def sub_delay_later(self):
        self.change_sub_delay(100)

    def sub_delay_earlier_big(self):
        self.change_sub_delay(-500)

    def sub_delay_later_big(self):
        self.change_sub_delay(500)

    # ================================================================ 6. home hub
    def _current_entry(self):
        mp = self.media_player
        if not mp._active_file:
            return None
        if self._is_stream_active() and self._yt_current_item is not None:
            url, title, quality = self._yt_current_item
            return "youtube", url, title, quality
        if 0 <= self.current_index < len(self.paths):
            path = self.paths[self.current_index]
            return "file", path, os.path.splitext(os.path.basename(path))[0], None
        return None

    def _on_premium_status(self, status):
        mp = self.media_player
        if status == mp.LoadingMedia:
            self._storyboard = None
            self.storyboards.clear()
            self.thumbs.reset()                 # a new file: its own frames, an empty cache
            self._hide_preview()
            entry = self._current_entry()
            if entry is not None:
                kind, target, title, quality = entry
                old = self.home_history.find(kind, target)
                self.home_history.touch(kind, target, title, quality=quality,
                                        pos=old.get("pos") if old else 0, dur=old.get("dur") if old else 0)
                self.home_history.flush()
                self._history_entry = (kind, target)
            self._lyrics_for = None
            self.lyrics_overlay.appear(False)
        elif status in (mp.LoadedMedia, mp.BufferedMedia):
            QTimer.singleShot(0, self._ambient_update)
            QTimer.singleShot(0, self._lyrics_refresh)
        elif status == mp.EndOfMedia and self._history_entry is not None:
            kind, target = self._history_entry
            dur = mp.duration()
            self.home_history.update_position(kind, target, dur, dur)
            self.home_history.flush()

    def _on_premium_state(self, state):
        playing = state == self.media_player.PlayingState
        if playing:
            self._history_timer.start()
        else:
            self._history_timer.stop()
            self._history_tick(force_flush=True)
        self._ambient_update()

    def _on_premium_duration(self, duration):
        pending = self._home_seek
        if pending and duration > 0 and self._is_stream_active() and self._yt_current_item is not None:
            target, ms = pending
            if youtube_id(self._yt_current_item[0]) == youtube_id(target):
                self._home_seek = None
                self.media_player.setPosition(ms)
                self.position_slider.jump(ms)
                self.toast("Continuing from %s" % format_time(ms), "play")

    def _history_tick(self, force_flush=False):
        entry = self._history_entry
        mp = self.media_player
        if entry is not None and mp._active_file:
            pos, dur = mp.position(), mp.duration()
            if dur > 0:
                self.home_history.update_position(entry[0], entry[1], pos, dur)
        self._history_ticks += 1
        if force_flush or self._history_ticks % 3 == 0:
            self.home_history.flush()

    def refresh_recent(self):
        super().refresh_recent()
        if hasattr(self, "home_history"):
            self._refresh_home()

    def _refresh_home(self):
        items = self.home_history.visible()
        self.empty_state.set_home(items, self._home_thumbs)
        for item in items:
            target = item.get("target", "")
            if target in self._home_thumbs:
                continue
            key = thumb_key(target)
            self._home_keys[key] = target
            if item.get("kind") == "youtube":
                vid = youtube_id(target)
                if vid:
                    self.web_thumbs.fetch("https://i.ytimg.com/vi/%s/mqdefault.jpg" % vid, key)
            elif not target.lower().endswith(AUDIO_EXTS):
                dur = item.get("dur") or 0
                at = item.get("pos") or (dur * 0.1 if dur else 30000)
                self.frame_grabber.thumb(target, int(at), key)

    def _on_home_thumb(self, key, path):
        target = self._home_keys.get(key)
        if not target:
            return
        pixmap = QPixmap(path)
        if pixmap.isNull():
            return
        self._home_thumbs[target] = pixmap
        self.empty_state.hub.set_thumb(target, pixmap)

    def open_home_item(self, item):
        kind, target = item.get("kind"), item.get("target", "")
        if kind == "file":
            if os.path.exists(target):
                self.open_recent(target)        # the saved spot is resumed as usual
            else:
                self.home_history.remove(kind, target)
                self._refresh_home()
                self.toast("That file is no longer there")
            return
        pos, dur = int(item.get("pos") or 0), int(item.get("dur") or 0)
        if pos > 8000 and (not dur or pos < dur * 0.97):
            self._home_seek = (target, pos)
        self._on_youtube_stream_requested(target, item.get("title", ""), item.get("quality") or "1080", False)

    def clear_home_history(self):
        self.home_history.clear()
        self.library.forget_all()
        self.library.flush()
        self._home_thumbs.clear()
        self.empty_state.set_home([], None)
        PremiumMixin.refresh_recent(self)
        self.toast("History cleared")

    # ================================================================ 7. synced lyrics
    def toggle_lyrics(self):
        self.lyrics_on = not self.lyrics_on
        self.settings.setValue("synced_lyrics", self.lyrics_on)
        self.toast("Synced Lyrics: %s" % ("On" if self.lyrics_on else "Off"), "cc")
        self._lyrics_said_none = None
        if self.lyrics_on:
            self._lyrics_refresh()
        else:
            self.lyrics_overlay.appear(False)

    def _lyrics_target(self):
        mp = self.media_player
        if not (mp._active_file and mp.isAudioOnly()):
            return None
        entry = self._current_entry()
        return entry[1] if entry else None

    def _lyrics_refresh(self):
        if not self.lyrics_on:
            return
        target = self._lyrics_target()
        if target is None:
            self.lyrics_overlay.appear(False)
            return
        if self._lyrics_for == target and self.lyrics_overlay.has_lines():
            self._layout_premium()
            self.lyrics_overlay.appear(True)
            return
        self._lyrics_for = target
        self.lyrics_overlay.set_track(None)
        if target.lower().startswith(("http://", "https://")):
            caption = getattr(self, "_premium_caption", None)
            if caption and caption[0] == target:
                self._load_stream_lyrics(target, caption[1])
            else:
                self._no_lyrics(target)
            return
        path = find_lrc(target)
        if not path:
            self._no_lyrics(target)
            return
        try:
            lines = read_lrc(path)
        except OSError:
            lines = []
        if not lines:
            self._no_lyrics(target)
            return
        self._show_lyrics(LyricTrack(lines, os.path.basename(path)))

    def _show_lyrics(self, track):
        self.lyrics_overlay.set_track(track)
        self._layout_premium()
        self.lyrics_overlay.set_position(self.media_player.position())
        self.lyrics_overlay.appear(True)

    def _no_lyrics(self, target):
        if self._lyrics_said_none != target:
            self._lyrics_said_none = target
            self.toast("No synced lyrics for this track (.lrc beside the file)", "cc")
        self.lyrics_overlay.appear(False)

    def _load_stream_lyrics(self, page_url, track):
        if self._lyrics_worker is not None:
            self._lyrics_worker.cancel()
        worker = CaptionWorker(page_url, track, self)
        worker.ready.connect(self._on_stream_lyrics)
        worker.failed.connect(lambda url, _err: self._no_lyrics(url))
        self._lyrics_worker = worker
        worker.start()

    def _on_stream_lyrics(self, page_url, name, cues):
        self._lyrics_worker = None
        if not self.lyrics_on or self._lyrics_target() != page_url:
            return
        self._show_lyrics(LyricTrack(lines_from_cues(cues), name))

    def _on_premium_position(self, ms):
        if self.lyrics_on and self.lyrics_overlay.isVisible():
            self.lyrics_overlay.set_position(ms)

    def _on_premium_stream_info(self, data):
        self._storyboard = data.get("storyboard") or None
        caption = data.get("caption")
        page = data.get("page_url") or ""
        self._premium_caption = (self._yt_current_item[0] if self._yt_current_item else page, caption) if caption else None
        if self.lyrics_on:
            self._lyrics_for = None
            QTimer.singleShot(0, self._lyrics_refresh)

    # ================================================================ 8. YouTube offline save
    def save_youtube(self, url, kind, title=""):
        if not self.downloads.save(url, kind, title):
            self.toast("Already saving that %s" % kind.upper())
            return
        self.yt_dialog.set_save_progress(url, kind, "Starting…")
        self.toast("Saving %s: %s" % (kind.upper(), title or "YouTube video"))

    def _on_save_progress(self, url, kind, pct, detail):
        self.yt_dialog.set_save_progress(url, kind, "%d%%" % int(pct) if pct < 100 else detail.split("  ")[0])
        self.set_status("Saving %s  ·  %s" % (kind.upper(), detail))

    def _on_save_queued(self, url, kind, place):
        self.yt_dialog.set_save_progress(url, kind, "Queued")

    def _on_save_finished(self, url, kind, path, note):
        self.yt_dialog.set_save_progress(url, kind, "Saved ✓", done=True)
        where = "Music/Luma Downloads" if kind == "mp3" else "Videos/Luma Downloads"
        label = "MP3" if kind == "mp3" else "MP4"
        if note:
            self.toast("Saved to %s (%s)" % (where, note))
        else:
            self.toast("Saved %s to %s" % (label, where), "check")
        self.set_status("Saved: %s" % path)

    def _on_save_failed(self, url, kind, error):
        self.yt_dialog.set_save_progress(url, kind, "♪ Save MP3" if kind == "mp3" else "▣ Save MP4", done=True)
        self.toast("Could not save that %s" % kind.upper())
        self.set_status("Save failed: %s" % error)
