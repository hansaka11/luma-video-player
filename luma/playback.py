"""Playback: opening files, the playlist, seeking, speed, volume, A-B loop and resume."""

import os
import random
import time

from PyQt5.QtCore import QSize, QUrl, Qt
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtMultimedia import QMediaContent, QMediaPlayer
from PyQt5.QtWidgets import QFileDialog, QListWidgetItem

from . import APP_NAME
from .config import ASPECT_CYCLE, ASPECTS, REPEAT_ALL, REPEAT_NAMES, REPEAT_OFF, REPEAT_ONE, SPEEDS
from .motion import clamp
from .popups import ROLE_DUR, ROLE_PATH, ROLE_PROGRESS, ROLE_UID
from .streams import display_title as _display_title, is_stream_url
from .subtitles import find_subtitle_for
from .util import AUDIO_EXTS, MEDIA_EXTS, SUB_EXTS, VIDEO_EXTS, collect_videos, format_time, keep_awake


class PlaybackMixin:
    # ------------------------------------------------------------ names
    def display_title(self, path_or_url, fallback=None):
        """The one way the interface names a playlist entry, the header, the window title, the
        visualizer and the full screen title.

        Stream URLs resolve through `self._stream_titles` (YouTube watch URL and resolved
        googlevideo URL -> the title yt-dlp reported); local files show their file name.
        os.path.basename() / QUrl.fileName() are never applied to an http(s) URL."""
        return _display_title(path_or_url, fallback)

    def refresh_stream_titles(self):
        """Re-label playlist rows that point at streams (called when the title registry learns a
        new title, which can happen long after the row was added)."""
        listing = self.playlist_popup.list
        changed = False
        for row in range(listing.count()):
            item = listing.item(row)
            path = item.data(ROLE_PATH)
            if path and is_stream_url(path):
                name = self.display_title(path, fallback=item.text())
                if name and item.text() != name:
                    item.setText(name)
                    changed = True
        if changed:
            listing.viewport().update()
        current = self.current_index
        if 0 <= current < len(self.paths) and is_stream_url(self.paths[current]):
            name = self.display_title(self.paths[current])
            self.now_playing.setText(name)
            self.fx.title = name
            self.setWindowTitle("%s – %s" % (name, APP_NAME))

    # ------------------------------------------------------------ opening media
    def open_file(self):
        media_patterns = " ".join("*" + ext for ext in MEDIA_EXTS)
        video_patterns = " ".join("*" + ext for ext in VIDEO_EXTS)
        audio_patterns = " ".join("*" + ext for ext in AUDIO_EXTS)
        names, _ = QFileDialog.getOpenFileNames(
            self,
            "Open media",
            str(self.settings.value("last_dir", "")),
            "Media files (%s);;Video files (%s);;Audio files (%s);;All files (*)"
            % (media_patterns, video_patterns, audio_patterns),
        )
        if names:
            self.settings.setValue("last_dir", os.path.dirname(names[0]))
            self.clear_playlist()
            self.add_files(names, play_first=True)

    def open_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Add a folder of media", str(self.settings.value("last_dir", "")))
        if not folder:
            return
        self.settings.setValue("last_dir", folder)
        videos = collect_videos([folder])
        if not videos:
            self.toast("No supported video or audio files in that folder")
            return
        self.add_files(videos, play_first=self.current_index == -1)

    def open_paths(self, paths, enqueue=False, replace=False):
        """Open dropped or command-line files: videos, audio, folders and subtitle files."""
        paths = [os.path.abspath(p) for p in paths]
        videos = collect_videos(paths)
        subs = [p for p in paths if p.lower().endswith(SUB_EXTS)]
        if videos:
            if replace:
                self.clear_playlist()
            self.add_files(videos, play_first=not enqueue or self.current_index == -1)
        if subs:
            if self.current_index != -1:
                self.load_subtitles(subs[0])
            elif not videos:
                self.toast("Open a video or audio file first, then add its subtitles")
        if not videos and not subs:
            self.toast("Those files are not supported video, audio, or subtitle formats")

    def open_recent(self, path):
        if os.path.exists(path):
            self.add_files([path], play_first=True)
        else:
            self.toast("That file is no longer there")
            self.refresh_recent()

    def clear_recent(self):
        self.library.forget_all()
        self.library.flush()
        self.refresh_recent()
        self.toast("Watch history cleared")

    def refresh_recent(self):
        self.empty_state.set_recent(self.library.continue_watching())

    # ------------------------------------------------------------ playlist
    def add_files(self, paths, play_first):
        start, added = None, 0
        for path in paths:
            path = os.path.abspath(path)
            if path in self.paths:
                if play_first and start is None:
                    start = self.paths.index(path)
                continue
            self._append_item(path)
            added += 1
            if start is None:
                start = len(self.paths) - 1
        self.update_playlist_ui()
        if play_first and start is not None:
            self.play_index(start)
        elif added:
            self.toast("Added %d video%s to the playlist" % (added, "" if added == 1 else "s"), "playlist")

    def _append_item(self, path):
        uid = self._next_uid
        self._next_uid += 1
        item = QListWidgetItem(self.display_title(path))
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled)
        item.setToolTip(path)
        item.setData(ROLE_PATH, path)
        item.setData(ROLE_UID, uid)
        entry = self.library.resume.get(path)
        if isinstance(entry, dict) and entry.get("dur"):
            item.setData(ROLE_DUR, int(entry["dur"]))
        fraction = self.library.fraction(path)
        if fraction:
            item.setData(ROLE_PROGRESS, float(fraction))
        self.playlist_popup.list.addItem(item)
        self.paths.append(path)
        self.uids.append(uid)

    def update_playlist_ui(self):
        count = len(self.paths)
        self.playlist_button.setText("Playlist (%d)" % count if count else "Playlist")
        self.playlist_popup.set_count(count)
        self.playlist_popup.set_state(self.current_index, self.is_playing())
        self.prev_button.setEnabled(count > 0)
        self.next_button.setEnabled(count > 1 or self.repeat_mode == REPEAT_ALL)
        self.refresh_recent()

    def on_reordered(self):
        """The user dragged a row: rebuild the order and find the playing video again."""
        listing = self.playlist_popup.list
        self.paths = [listing.item(i).data(ROLE_PATH) for i in range(listing.count())]
        self.uids = [listing.item(i).data(ROLE_UID) for i in range(listing.count())]
        self.current_index = self.uids.index(self.current_uid) if self.current_uid in self.uids else -1
        self.update_playlist_ui()

    def play_from_list(self, row):
        self.playlist_popup.close_animated()
        self.play_index(row)

    def remove_at(self, row):
        if not 0 <= row < len(self.paths):
            return
        if row == self.current_index:
            self.reset_player()
        elif row < self.current_index:
            self.current_index -= 1
        self.playlist_popup.list.takeItem(row)
        del self.paths[row]
        del self.uids[row]
        self.update_playlist_ui()

    def clear_playlist(self):
        self.reset_player()
        self.playlist_popup.list.clear()
        self.paths, self.uids = [], []
        self._history, self._played = [], set()
        self.update_playlist_ui()

    def reveal_in_folder(self, row):
        if 0 <= row < len(self.paths):
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(self.paths[row])))

    def reset_player(self):
        self._save_resume()
        self.media_player.stop()
        self.media_player.setMedia(QMediaContent())
        self.current_index, self.current_uid = -1, None
        self.clear_subtitles()
        self.clear_ab_loop(silent=True)
        self.position_slider.reset()
        self.current_time.setText("00:00")
        self.duration_time.setText("00:00")
        self.audio_stage.set_playing(False)
        self.video_stack.setCurrentWidget(self.empty_state)
        self.fx.cover.set(0.0)
        self.fx.title = ""
        self.setWindowTitle(APP_NAME)
        self.now_playing.setText("Nothing playing")
        self.info_label.setText("")
        self.set_status("Ready")
        self.refresh_recent()

    # ------------------------------------------------------------ starting a video
    def play_index(self, index, record=True, from_start=False, start_at=None, fade=True):
        """Load and play playlist entry `index`.

        from_start - ignore the saved position;  start_at - begin at this many ms instead;
        fade - hold the picture black until the first frame (not wanted when looping one video).
        """
        if not 0 <= index < len(self.paths):
            return
        self._save_resume()
        if record and self.current_uid is not None:
            self._history.append(self.current_uid)
            del self._history[:-200]
        self.current_index, self.current_uid = index, self.uids[index]
        self._played.add(self.current_uid)
        path = self.paths[index]
        name = self.display_title(path)

        mp = self.media_player
        self._ended = False
        self._last_pos = 0
        self._duration = 0
        self.clear_ab_loop(silent=True)
        self.position_slider.reset()
        self.current_time.setText("00:00")
        self.duration_time.setText("00:00")
        mp.setMedia(QMediaContent(QUrl.fromLocalFile(path)))
        mp.setPlaybackRate(self.speed)
        self.video_host.set_native(QSize())
        self.video_stack.setCurrentWidget(self.video_host)
        if fade:
            self.fx.cover.set(1.0)  # keep the picture black until the first frame is ready
            self._cover_timer.start()
        self.setWindowTitle("%s – %s" % (name, APP_NAME))
        self.now_playing.setText(name)
        self.fx.title = name
        self.info_label.setText("")
        self.set_status("Loading %s" % name)

        self.library.push_recent(path)
        self._pending_resume, self._announce_resume = None, False
        self._cancel_resume_offer()
        if start_at is not None:
            self._pending_resume = int(start_at)
        elif self.resume_enabled and not from_start:
            entry = self.library.get_resume(path)   # only videos over 5 minutes, stopped before 95 %
            if entry and self.resume_mode == "auto":
                self._pending_resume, self._announce_resume = entry[0], True
            elif entry:
                self._resume_offer = (path, entry[0])   # "Resume from 12:34?" once it has loaded
        self.clear_subtitles()
        found = find_subtitle_for(path)
        if found:
            self.load_subtitles(found, quiet=True)
        self.update_playlist_ui()
        mp.play()

    def _release_cover(self, *_):
        self._cover_timer.stop()
        self.fx.cover.to(0.0, 420)

    def _apply_pending_resume(self):
        """Jump to the saved spot once the video is loaded enough to seek."""
        position = self._pending_resume
        mp = self.media_player
        if position is None or mp.duration() <= 0:
            return
        if mp.mediaStatus() not in (QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia, QMediaPlayer.BufferingMedia):
            return
        self._pending_resume = None
        mp.setPosition(position)
        self.position_slider.jump(position)
        if self._announce_resume:
            self.toast("Continuing from %s" % format_time(position), "play")

    def _restart_current(self, start_at=None, fade=True):
        """Play the current video again from `start_at`. Some backends cannot replay or seek a video
        that has run to its end ('Internal data stream error'), so it is simply loaded again."""
        if 0 <= self.current_index < len(self.paths):
            self.play_index(self.current_index, record=False, from_start=True, start_at=start_at or None, fade=fade)

    # ------------------------------------------------------------ transport
    def is_playing(self):
        return self.media_player.state() == QMediaPlayer.PlayingState

    def state_text(self):
        """What the status line says when nothing else has just happened."""
        if self.current_index == -1:
            return "Ready"
        if self._ended:
            return "Playback finished"
        state = self.media_player.state()
        if state == QMediaPlayer.PlayingState:
            return "Now playing"
        return "Paused" if state == QMediaPlayer.PausedState else "Stopped"

    def toggle_playback(self):
        if self.shortcuts_sheet.isVisible():
            self.shortcuts_sheet.close_animated()
            return
        if self.current_index == -1:
            if self.paths:
                self.play_index(0)
            else:
                self.open_file()
            return
        if self._ended:  # the video finished: Space watches it again
            self.fx.pulse("play")
            self._restart_current()
        elif self.is_playing():
            self.media_player.pause()
            self.fx.pulse("pause")
        else:
            self.media_player.play()
            self.fx.pulse("play")

    def stop_playback(self):
        if self.current_index == -1:
            return
        self._save_resume()
        self.media_player.stop()
        self.position_slider.jump(0)

    def _next_index(self, auto):
        count, current = len(self.paths), self.current_index
        if count == 0:
            return None
        if self.shuffle and count > 1:
            pool = [i for i, uid in enumerate(self.uids) if uid not in self._played and i != current]
            if not pool:
                if self.repeat_mode != REPEAT_ALL and auto:
                    return None
                self._played = {self.current_uid}
                pool = [i for i in range(count) if i != current]
            return random.choice(pool)
        if current + 1 < count:
            return current + 1
        return 0 if self.repeat_mode == REPEAT_ALL else None

    def next_video(self, auto=False):
        index = self._next_index(auto)
        if index is None:
            if not auto:
                self.toast("That was the last video")
            return False
        self.play_index(index)
        return True

    def previous_video(self):
        if not self.paths:
            return
        if self.current_index != -1 and not self._ended and self.media_player.position() > 3000:
            self.set_position(0)  # like a CD player: first press restarts the video
            return
        if self.shuffle and self._history:
            uid = self._history.pop()
            if uid in self.uids:
                self.play_index(self.uids.index(uid), record=False)
                return
        index = self.current_index - 1
        if index < 0:
            index = len(self.paths) - 1 if self.repeat_mode == REPEAT_ALL else 0
        self.play_index(index, record=False)

    def set_repeat(self, mode, announce=True):
        self.repeat_mode = mode
        self.repeat_button.set_icon("repeat_one" if mode == REPEAT_ONE else "repeat")
        self.repeat_button.set_active(mode != REPEAT_OFF)
        self.repeat_button.setToolTip("Repeat: %s (R)" % REPEAT_NAMES[mode])
        self.settings.setValue("repeat", mode)
        self.next_button.setEnabled(len(self.paths) > 1 or mode == REPEAT_ALL)
        if announce:
            self.toast("Repeat: %s" % REPEAT_NAMES[mode], "repeat_one" if mode == REPEAT_ONE else "repeat")

    def cycle_repeat(self):
        self.set_repeat((self.repeat_mode + 1) % 3)

    def set_shuffle(self, on, announce=True):
        self.shuffle = bool(on)
        self.shuffle_button.set_checked_silently(self.shuffle)
        self.playlist_popup.set_shuffle(self.shuffle)
        self._played = {self.current_uid} if self.current_uid is not None else set()
        self.settings.setValue("shuffle", self.shuffle)
        if announce:
            self.toast("Shuffle %s" % ("on" if self.shuffle else "off"), "shuffle")

    def toggle_shuffle(self):
        self.set_shuffle(not self.shuffle)

    # ------------------------------------------------------------ seeking
    def set_position(self, position, user=False):
        if self._ended and self.current_index != -1:  # seeking a finished video means playing it again from there
            self._restart_current(start_at=position, fade=False)
            return
        mp = self.media_player
        duration = mp.duration()
        position = int(max(0, min(position, duration) if duration > 0 else max(0, position)))
        mp.setPosition(position)
        if not user:
            self.position_slider.jump(position)
        self._last_pos = position
        self._show_time(position)
        self.update_subtitle(position)

    def seek_by(self, amount):
        if self.current_index == -1:
            return
        now = time.monotonic()
        # quick repeated presses build on the target of the last one (the backend lags behind)
        base = self._seek_target if now - self._seek_time < 0.45 else self.media_player.position()
        duration = self.media_player.duration()
        target = base + amount
        target = max(0, min(target, duration) if duration > 0 else target)
        self._seek_target, self._seek_time = target, now
        self.set_position(target)
        self.fx.seek(1 if amount > 0 else -1, abs(amount) / 1000.0)

    def jump_to_fraction(self, fraction):
        duration = self.media_player.duration()
        if self.current_index == -1 or duration <= 0:
            return
        target = int(duration * clamp(fraction))
        self._seek_target, self._seek_time = target, time.monotonic()
        self.set_position(target)
        self.fx.toast(format_time(target), "play")

    def seek_to_end(self):
        duration = self.media_player.duration()
        if self.current_index != -1 and duration > 0:
            self.set_position(max(0, duration - 1000))

    # ------------------------------------------------------------ player signals
    def position_changed(self, position):
        self._last_pos = position
        if not self.position_slider.isSliderDown():
            self.position_slider.setValue(position)
        self._show_time(position)
        self.update_subtitle(position)
        if self._duration > 0:
            self.mini_progress.set_fraction(position / float(self._duration))
        if self.loop_a is not None and self.loop_b is not None and position >= self.loop_b - 25 \
                and not getattr(self.media_player, "supports_ab_loop", False):
            self.media_player.setPosition(self.loop_a)
            self.position_slider.jump(self.loop_a)   # the fill glides back instead of snapping, stale reports are held off

    def duration_changed(self, duration):
        self._duration = duration
        self.position_slider.setRange(0, max(0, duration))
        self._show_time(self._last_pos)
        if duration > 0:
            if 0 <= self.current_index < self.playlist_popup.list.count():
                self.playlist_popup.list.item(self.current_index).setData(ROLE_DUR, int(duration))
            self._apply_pending_resume()

    def _show_time(self, position):
        self.current_time.setText(format_time(position))
        if self.remaining_mode and self._duration > 0:
            self.duration_time.setText("−" + format_time(max(0, self._duration - position)))
        else:
            self.duration_time.setText(format_time(self._duration))

    def toggle_remaining(self):
        self.remaining_mode = not self.remaining_mode
        self.settings.setValue("remaining", self.remaining_mode)
        self._show_time(self._last_pos)

    def playback_state_changed(self, state):
        playing = state == QMediaPlayer.PlayingState
        self.play_button.set_playing(playing)
        self.position_slider.set_playing(playing, self.speed)
        self.playlist_popup.set_state(self.current_index, playing)
        keep_awake(playing)
        if playing:
            self.set_status("Now playing")
            self._save_timer.start()
            if self.immersive:
                self.restart_hide_timer()
        else:
            self._save_timer.stop()
            if state == QMediaPlayer.PausedState:
                self.set_status("Paused")
                self._save_resume()
            elif state == QMediaPlayer.StoppedState and self.current_index != -1 and not self._ended:
                self.set_status("Stopped")

    def media_status_changed(self, status):
        S = QMediaPlayer
        if status in (S.LoadingMedia, S.StalledMedia):
            self._busy_timer.start()
        elif status != S.BufferingMedia:
            self._busy_timer.stop()
            self.play_button.set_busy(False)
        if status in (S.LoadedMedia, S.BufferedMedia):
            self._apply_pending_resume()
            self._offer_resume()
            self.update_info()
        if status == S.EndOfMedia:
            self._on_end()
        elif status == S.InvalidMedia:
            self._release_cover()
            self.video_stack.setCurrentWidget(self.empty_state)
            self.set_status("This video could not be opened. Its format may need a codec pack.")
            self.toast("Could not open this video")

    def _on_end(self):
        self._ended = True
        if 0 <= self.current_index < len(self.paths):
            self.library.clear_resume(self.paths[self.current_index])
            self._refresh_item_progress(self.current_index)
        if self.repeat_mode == REPEAT_ONE:
            self._restart_current(fade=False)
        elif not self.next_video(auto=True):
            self.set_status("Playback finished")
            self.position_slider.jump(0)

    def handle_error(self, error):
        near_end = self._duration > 0 and self._last_pos >= self._duration - 1500
        if self._ended or near_end or self.media_player.mediaStatus() == QMediaPlayer.EndOfMedia:
            return  # some backends report a harmless error right at the end of a file
        message = self.media_player.errorString() or "error code %s" % int(error)
        self.set_status("Playback error: %s" % message)
        if error == QMediaPlayer.FormatError:
            self.toast("This format needs a codec pack")

    # ------------------------------------------------------------ resume
    def _save_resume(self):
        if not self.resume_enabled or self.current_index == -1 or self._ended:
            return
        duration = self.media_player.duration()
        if duration > 0:
            self.library.set_resume(self.paths[self.current_index], self.media_player.position(), duration)
            self._refresh_item_progress(self.current_index)
        self.library.flush()

    def _refresh_item_progress(self, index):
        listing = self.playlist_popup.list
        if 0 <= index < listing.count():
            fraction = self.library.fraction(self.paths[index])
            listing.item(index).setData(ROLE_PROGRESS, float(fraction) if fraction else None)

    def toggle_resume(self):
        self.resume_enabled = not self.resume_enabled
        self.settings.setValue("resume", self.resume_enabled)
        self.toast("Resume %s" % ("on" if self.resume_enabled else "off"))

    # ------------------------------------------------------------ volume
    def set_volume(self, volume):
        volume = int(max(0, min(100, volume)))
        self.media_player.setVolume(volume)
        self.volume_value.setText("%d%%" % volume)
        self.volume_button.set_icon("volume", level=volume / 100.0, muted=1.0 if volume == 0 else 0.0)
        if volume > 0:
            self._previous_volume = volume
        self.settings.setValue("volume", volume)

    def nudge_volume(self, delta):
        value = int(max(0, min(100, self.volume_slider.value() + delta)))
        self.volume_slider.setValue(value)
        self.fx.volume(value / 100.0, value == 0)

    def toggle_mute(self):
        if self.volume_slider.value() == 0:
            self.volume_slider.setValue(self._previous_volume or 65)
        else:
            self.volume_slider.setValue(0)
        value = self.volume_slider.value()
        self.fx.volume(value / 100.0, value == 0)

    # ------------------------------------------------------------ speed and picture
    def set_speed(self, rate, announce=True):
        rate = min(SPEEDS, key=lambda s: abs(s - rate))
        self.speed = rate
        self.media_player.setPlaybackRate(rate)
        self.position_slider.set_playing(self.is_playing(), rate)
        self.audio_stage.set_speed(rate)
        self.speed_button.setText("%g×" % rate)
        self.speed_button.set_active(abs(rate - 1.0) > 1e-6)
        self.speed_popup.set_current(rate)
        if announce:
            self.toast("Speed %g×" % rate)

    def change_speed(self, step):
        index = SPEEDS.index(self.speed) if self.speed in SPEEDS else SPEEDS.index(1.0)
        self.set_speed(SPEEDS[max(0, min(len(SPEEDS) - 1, index + step))])

    def reset_speed(self):
        self.set_speed(1.0)

    def set_aspect(self, index, announce=True):
        """Picture shape (config.ASPECTS). The window decides where the picture goes, mpv is told
        whether to keep or force the shape; the zoom is left as it is."""
        self.aspect_idx = index % len(ASPECTS)
        name, kind, ratio = ASPECTS[self.aspect_idx]
        self.media_player.setAspectMode(kind, ratio)
        self.video_host.set_mode(kind, ratio)
        self.sync_overlays()
        self.settings.setValue("aspect", self.aspect_idx)
        if announce:
            self.toast("Aspect: %s" % name, "film")

    def cycle_aspect(self):
        """A: Auto (Fit) -> 16:9 -> 21:9 -> 4:3 -> Stretch -> Auto ..."""
        current = self.aspect_idx
        if current in ASPECT_CYCLE:
            nxt = ASPECT_CYCLE[(ASPECT_CYCLE.index(current) + 1) % len(ASPECT_CYCLE)]
        else:
            nxt = ASPECT_CYCLE[1]   # from Fill (menu only) on to the next shape after Fit
        self.set_aspect(nxt)

    # ------------------------------------------------------------ A-B loop
    def toggle_ab_loop(self):
        if self.current_index == -1:
            return
        position = self.media_player.position()
        if self.loop_a is None:
            self.loop_a, self.loop_b = position, None
            self.toast("Loop start at %s. Press B for the end" % format_time(position), "repeat")
        elif self.loop_b is None:
            if position - self.loop_a < 500:
                self.toast("Pick a point a little later")
                return
            self.loop_b = position
            self.toast("Looping %s – %s" % (format_time(self.loop_a), format_time(self.loop_b)), "repeat")
            self.set_position(self.loop_a)
        else:
            self.clear_ab_loop()
            return
        self._loop_changed()

    def mark_loop_a(self):
        """[ : Loop start (point A) at the current moment."""
        if not self.media_player._active_file:
            return
        position = self.media_player.position()
        self.loop_a = position
        if self.loop_b is not None and self.loop_b - position < 500:
            self.loop_b = None
        self.toast("Loop A set  ·  %s" % format_time(position), "repeat")
        self._loop_changed()

    def mark_loop_b(self):
        """] : Loop end (point B); playback loops between A and B from now on."""
        if not self.media_player._active_file:
            return
        position = self.media_player.position()
        if self.loop_a is None:
            self.toast("Press [ to set Loop A first", "repeat")
            return
        if position - self.loop_a < 500:
            self.toast("Pick a point a little later than A")
            return
        self.loop_b = position
        self.toast("Loop A–B active  ·  %s – %s" % (format_time(self.loop_a), format_time(position)), "repeat")
        self._loop_changed()
        self.set_position(self.loop_a)

    def clear_loop_key(self):
        """\\ : clear the loop (says so even when there was none)."""
        if self.loop_a is None:
            self.toast("No loop to clear", "repeat")
            return
        self.clear_ab_loop()

    def clear_ab_loop(self, silent=False):
        had = self.loop_a is not None
        self.loop_a = self.loop_b = None
        self._loop_changed()
        if had and not silent:
            self.toast("Loop cleared", "repeat")

    def _loop_changed(self):
        mp = self.media_player
        if hasattr(mp, "setAbLoop"):
            mp.setAbLoop(self.loop_a, self.loop_b)     # mpv loops without a gap
        self.position_slider.set_loop(self.loop_a, self.loop_b)
        active = self.loop_a is not None
        self.loop_chip.setText("A–B" if self.loop_b is not None else "A–")
        self.loop_chip.set_active(active)
        self.loop_chip.setVisible(active)
        self.bottom_wrap.refit()