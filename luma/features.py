"""The extra playback features of the main window, kept together in one mixin.

 1. Smart resume      - "Resume from 12:34?" glass prompt (or automatic) for videos over 5 minutes
 2. Mini player       - borderless always-on-top corner window with hover controls (I / Alt+M)
 3. Picture           - brightness / contrast / saturation, done by mpv's video output
 4. Screenshot        - Ctrl+S saves the decoded frame (no overlays) to Pictures/Luma Captures
 5. Chapters          - ticks on the seek bar, the chapter title in the time bubble
 6. YouTube captions  - English (uploaded, else auto-generated) captions fetched in the background
 7. Audio-only music  - bestaudio only, no video decoding, the visualizer takes the stage
 8. Visualizer styles - radial circle, spectrum bars, aurora wave (chosen in the menu only)
 9. Sleep timer       - presets, end of video / playlist; fades the sound out, then pauses or quits
10. Track switcher    - audio tracks and embedded subtitles from mpv's track list

Everything slow (yt-dlp, caption downloads, screenshot encoding) runs off the GUI thread; the
timers here only tick while their feature is in use.
"""

import os
import time
import unicodedata

from PyQt5.QtCore import QElapsedTimer, QSize, QStandardPaths, Qt, QTimer, QUrl
from PyQt5.QtGui import QCursor, QDesktopServices

from .extras import CaptionWorker, MiniControls, PictureAdjustPopup, ResumePrompt, screen_corner
from .menus import make_menu, popup_above, populate_sleep_menu
from .util import format_time

VIS_MODES = (("radial", "Radial circle"), ("bars", "Spectrum bars"), ("wave", "Aurora wave"))
SLEEP_CHOICES = (
    (15, "15 minutes"), (30, "30 minutes"), (45, "45 minutes"), (60, "60 minutes"),
    ("video", "End of the current video"), ("playlist", "End of the playlist"),
)
RESUME_MODES = (("ask", "Ask me first"), ("auto", "Resume automatically"), ("off", "Always start over"))
SLEEP_FADE_MS = 6000
MINI_WIDTH = 360


def _safe_filename(text, limit=60):
    """Letters (any script, with their vowel signs), digits, spaces and . _ - only."""
    keep = []
    for ch in str(text or ""):
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "M", "N") or ch in " ._-":
            keep.append(ch)
        elif ch in "/\\:|":
            keep.append(" ")
    name = " ".join("".join(keep).split())[:limit].strip(" .")
    return name or "Luma"


class FeaturesMixin:
    # ================================================================ setup
    def init_features(self):
        """Called once at the end of VideoPlayer.__init__ (the backend, FX layer and visualizer
        exist by then). Nothing here is shown or given a native window until it is needed."""
        mp = self.media_player

        # 1. resume
        mode = str(self.settings.value("resume_mode", "ask"))
        self.resume_mode = mode if mode in ("ask", "auto") else "ask"
        self._resume_offer = None
        self._resume_target = None
        self.resume_prompt = ResumePrompt(self)
        self.resume_prompt.resume.connect(self._accept_resume)

        # 2. mini player
        self._mini = False
        self._mini_saved = None
        self._mini_last_inside = 0.0
        self.mini_controls = MiniControls(self)
        self.mini_controls.play_clicked.connect(self.toggle_playback)
        self.mini_controls.next_clicked.connect(lambda: self.next_video())
        self.mini_controls.expand_clicked.connect(self.exit_mini_player)
        self._mini_poll = QTimer(self)
        self._mini_poll.setInterval(120)
        self._mini_poll.timeout.connect(self._poll_mini_hover)
        mp.stateChanged.connect(lambda _state: self.mini_controls.set_playing(self.is_playing()))
        for surface in (self.video_widget, self.audio_stage):
            signal = getattr(surface, "drag_started", None)
            if signal is not None:
                signal.connect(self._surface_drag)

        # 3. picture adjustments (session only: a fresh start always shows the true picture)
        self.picture_popup = PictureAdjustPopup(self)
        self.picture_popup.changed.connect(mp.setPictureAdjust)

        # 4. screenshots
        mp.screenshotTaken.connect(self._on_screenshot_taken)

        # 5. chapters
        mp.chaptersChanged.connect(self.position_slider.set_chapters)

        # 6. YouTube captions
        self._caption_worker = None
        self._yt_caption_for = ""
        mp.streamInfoReady.connect(self._on_stream_info_ready)

        # 8. visualizer styles
        mode = str(self.settings.value("vis_mode", "radial"))
        self.vis_mode = mode if mode in dict(VIS_MODES) else "radial"
        self.visualizer.set_layout_mode(self.vis_mode)

        # 9. sleep timer
        self._sleep_mode = None
        self._sleep_deadline = 0.0
        self._sleep_warned = False
        self._sleep_hold_end = False
        self.sleep_close = self._flag("sleep_close", False)
        self._sleep_tick = QTimer(self)
        self._sleep_tick.setInterval(1000)
        self._sleep_tick.timeout.connect(self._on_sleep_tick)
        self._sleep_fade = QTimer(self)
        self._sleep_fade.setInterval(50)
        self._sleep_fade.timeout.connect(self._on_sleep_fade)
        self._sleep_fade_clock = QElapsedTimer()
        self._sleep_fade_from = 0
        if hasattr(self, "sleep_label"):
            self.sleep_label.clicked.connect(self.show_sleep_menu)

        # 10. tracks
        self._embedded_sid = None
        self._embedded_visible = True
        mp.tracksChanged.connect(self._on_tracks_changed)

    def shutdown_features(self):
        """Called first thing in closeEvent."""
        if self._mini and self._mini_saved is not None:
            # remember the real window, not the little corner player
            self.settings.setValue("geometry", self._mini_saved["geometry"])
        self._mini_poll.stop()
        self._sleep_tick.stop()
        self._sleep_fade.stop()
        if self._caption_worker is not None:
            self._caption_worker.cancel()
            self._caption_worker = None
        for widget in (self.resume_prompt, self.mini_controls):
            widget.hide()

    # ================================================================ clicks on the stage
    def _on_stage_click(self):
        """A single click on the picture or the audio stage: play / pause, nothing else.
        (The visualizer style is never changed by a click; it is picked in More > Visualizer style.)"""
        self.toggle_playback()

    def _surface_drag(self):
        """Dragging the picture moves the borderless mini player."""
        if not self._mini:
            return
        self.click_timer.stop()
        handle = self.windowHandle()
        if handle is not None and hasattr(handle, "startSystemMove"):
            handle.startSystemMove()

    # ================================================================ 1. resume
    def set_resume_mode(self, mode):
        if mode == "off":
            self.resume_enabled = False
        else:
            self.resume_enabled = True
            self.resume_mode = mode
            self.settings.setValue("resume_mode", mode)
        self.settings.setValue("resume", self.resume_enabled)
        self.toast("Resume: %s" % dict(RESUME_MODES)[mode if self.resume_enabled else "off"].lower())

    def toggle_resume(self):
        self.set_resume_mode("off" if self.resume_enabled else self.resume_mode)

    def _cancel_resume_offer(self):
        self._resume_offer = None
        self._resume_target = None
        if self.resume_prompt.isVisible():
            self.resume_prompt._close()

    def _offer_resume(self):
        """Once the video has loaded: offer the saved position (called from media_status_changed)."""
        offer = self._resume_offer
        if not offer:
            return
        self._resume_offer = None
        path, position = offer
        if not (0 <= self.current_index < len(self.paths)) or self.paths[self.current_index] != path:
            return
        self._resume_target = (path, position)
        self.resume_prompt.offer(format_time(position))

    def _accept_resume(self):
        target = self._resume_target
        self._resume_target = None
        if not target or not (0 <= self.current_index < len(self.paths)):
            return
        path, position = target
        if self.paths[self.current_index] != path:
            return
        self.media_player.setPosition(position)
        self.position_slider.jump(position)
        self.toast("Continuing from %s" % format_time(position), "play")

    # ================================================================ 2. mini player
    def toggle_mini_player(self):
        if self._mini:
            self.exit_mini_player()
        else:
            self.enter_mini_player()

    def _mini_size(self):
        mp = self.media_player
        if mp._active_file and mp.isAudioOnly():
            return QSize(MINI_WIDTH, 120)
        native = mp.resolution()
        if native.isValid() and native.width() > 0:
            height = int(round(MINI_WIDTH * native.height() / float(native.width())))
            return QSize(MINI_WIDTH, max(150, min(300, height)))
        return QSize(MINI_WIDTH, 202)   # 16:9

    def enter_mini_player(self):
        if self._mini:
            return
        if self.isFullScreen():
            self.exit_fullscreen()
        if self.cinema:
            self.toggle_cinema()
        for popup in (self.shortcuts_sheet, self.playlist_popup, self.speed_popup, self.picture_popup):
            if popup.isVisible():
                popup.hide()
        self._mini_saved = {
            "geometry": self.saveGeometry(),
            # the client rectangle of the normal (not maximized) window, put back after the frame
            # returns: restoreGeometry() before that would land the window one title bar too low
            "rect": self.normalGeometry() if self.isMaximized() else self.geometry(),
            "maximized": self.isMaximized(),
            "min": self.minimumSize(),
            "flags": self.windowFlags(),
        }
        self._mini = True
        for wrap in (self.header_wrap, self.status_wrap, self.bottom_wrap):
            wrap.set_open(False, False)
        self.inset.set(0.0)
        self.apply_stage_clip()
        if self.isMaximized():
            self.showNormal()
        self.setMinimumSize(200, 96)
        size = self._mini_size()
        # the native window survives a flag change (tested), so libmpv keeps its surface
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.resize(size)
        self.move(screen_corner(self, size))
        self.show()
        self.mini_controls.set_playing(self.is_playing())
        self._mini_last_inside = time.monotonic()
        self._mini_poll.start()
        QTimer.singleShot(0, self.sync_overlays)
        self.toast("Mini player · double-click or press I to go back")

    def exit_mini_player(self):
        if not self._mini:
            return
        self._mini = False
        self._mini_poll.stop()
        self.mini_controls.conceal(instant=True)
        saved = self._mini_saved or {}
        self._mini_saved = None
        self.setWindowFlags(saved.get("flags", Qt.Window))
        self.setMinimumSize(saved.get("min", QSize(900, 600)))
        for wrap in (self.header_wrap, self.status_wrap, self.bottom_wrap):
            wrap.set_open(True, False)
        self.inset.set(1.0)
        self.apply_stage_clip()
        self.show()                       # the frame exists again from here on
        rect = saved.get("rect")
        if rect is not None and rect.isValid():
            self.setGeometry(rect)
        elif saved.get("geometry") is not None:
            self.restoreGeometry(saved["geometry"])
        if saved.get("maximized"):
            self.showMaximized()
        self.activateWindow()
        QTimer.singleShot(0, self.sync_overlays)

    def _poll_mini_hover(self):
        if not self._mini:
            self._mini_poll.stop()
            return
        pos = QCursor.pos()
        inside = self.frameGeometry().contains(pos) or (
            self.mini_controls.isVisible() and self.mini_controls.geometry().contains(pos))
        now = time.monotonic()
        if inside:
            self._mini_last_inside = now
            self.mini_controls.reveal()
        elif now - self._mini_last_inside > 1.2 and self.mini_controls.isVisible():
            self.mini_controls.conceal()

    # ================================================================ 3. picture
    def show_picture_adjust(self):
        if self.picture_popup.isVisible():
            self.picture_popup.close_animated()
            return
        self.picture_popup.open_centered(self)

    # ================================================================ 4. screenshots
    def captures_folder(self):
        base = QStandardPaths.writableLocation(QStandardPaths.PicturesLocation)
        if not base:
            base = os.path.join(os.path.expanduser("~"), "Pictures")
        return os.path.join(base, "Luma Captures")

    def take_screenshot(self):
        mp = self.media_player
        if not mp._active_file or mp.isAudioOnly() or not mp.isVideoAvailable():
            self.toast("Nothing to capture: there is no video picture")
            return
        folder = self.captures_folder()
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as error:
            self.toast("Could not create the captures folder")
            self.set_status("Screenshot error: %s" % error)
            return
        if self._is_stream_active():
            title = self._current_stream_title()
        elif 0 <= self.current_index < len(self.paths):
            title = os.path.splitext(os.path.basename(self.paths[self.current_index]))[0]
        else:
            title = "Luma"
        at = format_time(mp.position()).replace(":", ".")
        stamp = time.strftime("%Y-%m-%d %H.%M.%S")
        path = os.path.join(folder, "%s %s %s.png" % (_safe_filename(title), at, stamp))
        self.fx.flash()                  # the camera flash answers the key press at once
        mp.screenshot(path)              # mpv encodes the PNG on its command thread

    def _on_screenshot_taken(self, path, saved):
        if saved:
            self._last_capture = path
            self.toast("Screenshot saved", "check")
            self.set_status("Saved %s" % path)
        else:
            self.toast("Could not save the screenshot")

    def open_captures_folder(self):
        folder = self.captures_folder()
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    # ================================================================ 6. YouTube captions
    def _reset_stream_extras(self):
        """A new YouTube item is starting: drop the previous one's captions and chapters."""
        if self._caption_worker is not None:
            self._caption_worker.cancel()
            self._caption_worker = None
        if self.track is not None:
            self.clear_subtitles()
        self._yt_caption_for = ""
        self.position_slider.set_chapters([])

    def _on_stream_info_ready(self, data):
        track = data.get("caption")
        page = data.get("page_url", "")
        mp = self.media_player
        if not track or self.track is not None:   # an external subtitle file always wins
            return
        if not self._is_stream_active() or mp._path != page:
            return
        if self._caption_worker is not None:
            self._caption_worker.cancel()
        worker = CaptionWorker(page, track, self)
        worker.ready.connect(self._on_captions_ready)
        worker.failed.connect(self._on_captions_failed)
        self._caption_worker = worker
        worker.start()

    def _on_captions_ready(self, page, name, cues):
        if self.sender() is not self._caption_worker:
            return
        self._caption_worker = None
        if self.media_player._path != page or self.track is not None:
            return
        self.load_cues(name, cues, quiet=True)
        self._yt_caption_for = page
        self.toast("%s captions · C turns them off" % name, "cc")

    def _on_captions_failed(self, page, error):
        if self.sender() is self._caption_worker:
            self._caption_worker = None
            self.set_status("Captions unavailable: %s" % error[:120])

    # ================================================================ 8. visualizer styles
    def set_visualizer_mode(self, mode, announce=True):
        if mode not in dict(VIS_MODES):
            return
        self.vis_mode = mode
        self.settings.setValue("vis_mode", mode)
        self.visualizer.set_layout_mode(mode)
        if announce:
            self.toast("Visualizer: %s" % dict(VIS_MODES)[mode])

    # ================================================================ 9. sleep timer
    def set_sleep_timer(self, choice):
        self._sleep_tick.stop()
        self._sleep_fade.stop()
        self._sleep_mode = choice
        self._sleep_warned = False
        if choice is None:
            self._update_sleep_label()
            self.toast("Sleep timer off")
            return
        if isinstance(choice, int):
            self._sleep_deadline = time.monotonic() + choice * 60.0
            self._sleep_tick.start()
            self.toast("Sleep timer: %d minutes" % choice)
        elif choice == "video":
            self.toast("Sleep timer: at the end of this video")
        else:
            self.toast("Sleep timer: at the end of the playlist")
        self._update_sleep_label()

    def show_sleep_menu(self):
        menu = make_menu(self)
        populate_sleep_menu(self, menu)
        popup_above(menu, self.sleep_label, align="right")

    def toggle_sleep_close(self):
        self.sleep_close = not self.sleep_close
        self.settings.setValue("sleep_close", self.sleep_close)
        self.toast("When the sleep timer ends: %s" % ("close Luma" if self.sleep_close else "pause"))

    def sleep_remaining_text(self):
        mode = self._sleep_mode
        if mode is None:
            return ""
        if isinstance(mode, int):
            left = max(0, int(round(self._sleep_deadline - time.monotonic())))
            return "%d:%02d" % (left // 60, left % 60)
        return "end of video" if mode == "video" else "end of playlist"

    def _update_sleep_label(self):
        label = getattr(self, "sleep_label", None)
        if label is None:
            return
        if self._sleep_mode is None:
            label.hide()
        else:
            label.setText("☾  Sleep  %s" % self.sleep_remaining_text())
            label.show()

    def _on_sleep_tick(self):
        left = self._sleep_deadline - time.monotonic()
        if left <= 0:
            self._sleep_tick.stop()
            self._start_sleep_fade()
            return
        if left <= 60 and not self._sleep_warned:
            self._sleep_warned = True
            self.toast("Sleep timer: pausing in 1 minute")
        self._update_sleep_label()

    def _start_sleep_fade(self):
        if not self.is_playing():
            self._finish_sleep()
            return
        self._sleep_fade_from = self.volume_slider.value()
        self._sleep_fade_clock.start()
        self._sleep_fade.start()
        if hasattr(self, "sleep_label"):
            self.sleep_label.setText("☾  Fading out…")

    def _on_sleep_fade(self):
        t = min(1.0, self._sleep_fade_clock.elapsed() / float(SLEEP_FADE_MS))
        # equal-power curve: sounds like an even fade to the ear
        level = self._sleep_fade_from * (1.0 - t) ** 2
        self.media_player.setVolume(int(round(level)))
        if t >= 1.0:
            self._sleep_fade.stop()
            self._finish_sleep()

    def _finish_sleep(self, at_end=False):
        self._sleep_fade.stop()
        self._sleep_tick.stop()
        if not at_end and self.is_playing():
            self.toggle_playback()
        # the slider never moved during the fade: put the real volume back for next time
        self.media_player.setVolume(self.volume_slider.value())
        self._sleep_mode = None
        self._update_sleep_label()
        self.set_status("Sleep timer finished")
        if self.sleep_close:
            self.toast("Sleep timer: closing Luma")
            QTimer.singleShot(900, self.close)
        else:
            self.toast("Sleep timer: paused. Sleep well", "pause")

    def _at_playlist_end(self):
        if self._is_stream_active():
            return not self._yt_queue
        count, current = len(self.paths), self.current_index
        if count == 0:
            return True
        if self.shuffle and count > 1:
            return not [i for i, uid in enumerate(self.uids) if uid not in self._played and i != current]
        return current >= count - 1

    def _on_end(self):
        """End of media: a sleep timer set to "end of video / playlist" stops here instead of
        letting the playlist (or the YouTube queue) carry on."""
        mode = self._sleep_mode
        if mode == "video" or (mode == "playlist" and self._at_playlist_end()):
            self._ended = True
            if 0 <= self.current_index < len(self.paths):
                self.library.clear_resume(self.paths[self.current_index])
                self._refresh_item_progress(self.current_index)
            self._sleep_hold_end = True   # _on_stream_status_changed must not start the next item
            self._finish_sleep(at_end=True)
            return
        if self._is_stream_active():
            # a YouTube item: its queue moves on in _on_stream_status_changed, the local playlist must not
            self._ended = True
            return
        super()._on_end()

    # ================================================================ 10. tracks
    def _on_tracks_changed(self):
        subs = self.media_player.subtitleTracks()
        selected = [t["id"] for t in subs if t["selected"]]
        self._embedded_sid = selected[0] if selected else None

    @staticmethod
    def track_label(track, index):
        parts = []
        title = track.get("title", "")
        lang = track.get("lang", "")
        if title:
            parts.append(title)
        if lang and lang.lower() not in title.lower():
            parts.append(lang.upper())
        if not parts:
            parts.append("Track %d" % index)
        codec = track.get("codec", "")
        if codec:
            parts.append(codec.upper())
        channels = track.get("channels", "")
        if channels:
            parts.append(channels)
        if track.get("forced"):
            parts.append("forced")
        if track.get("external"):
            parts.append("external")
        return "  ·  ".join(parts)

    def select_audio_track(self, track_id):
        self.media_player.setAudioTrack(track_id)
        tracks = {t["id"]: t for t in self.media_player.audioTracks()}
        index = list(tracks).index(track_id) + 1 if track_id in tracks else 1
        self.toast("Audio: %s" % self.track_label(tracks.get(track_id, {}), index))

    def select_embedded_subtitle(self, track_id):
        mp = self.media_player
        mp.setSubtitleTrack(track_id)
        self._embedded_sid = track_id
        if track_id is None:
            self.toast("Embedded subtitles off", "cc")
            return
        self._embedded_visible = True
        mp.setSubtitleVisible(True)
        if self.track is not None and self.subs_enabled:
            # one subtitle at a time: the overlay's file steps aside for the embedded track
            self.sub_strip.show_strip(False)
            self.subs_enabled = False
            self.subtitle_button.set_active(False)
        tracks = {t["id"]: t for t in mp.subtitleTracks()}
        index = list(tracks).index(track_id) + 1 if track_id in tracks else 1
        self.toast("Subtitles: %s" % self.track_label(tracks.get(track_id, {}), index), "cc")

    def toggle_subtitles(self):
        """C: with no subtitle file loaded but an embedded track chosen, show / hide that track."""
        if self.track is None and self._embedded_sid is not None:
            self._embedded_visible = not self._embedded_visible
            self.media_player.setSubtitleVisible(self._embedded_visible)
            self.subtitle_button.set_active(self._embedded_visible)
            self.toast("Subtitles %s" % ("on" if self._embedded_visible else "off"), "cc")
            return
        super().toggle_subtitles()

    # ================================================================ window-mode guards
    def toggle_fullscreen(self):
        if self._mini:
            self.exit_mini_player()
        super().toggle_fullscreen()

    def toggle_cinema(self):
        if self._mini:
            self.toast("Leave the mini player first (I)")
            return
        super().toggle_cinema()

    def escape(self):
        if self.resume_prompt.is_open():
            self.resume_prompt.dismiss()
            return
        if self.picture_popup.isVisible():
            self.picture_popup.close_animated()
            return
        popups_open = any(p.isVisible() for p in (self.shortcuts_sheet, self.playlist_popup, self.speed_popup))
        if self._mini and not popups_open:
            self.exit_mini_player()
            return
        super().escape()
