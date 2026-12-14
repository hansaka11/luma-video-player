"""Power-user features of the main window, kept together in one mixin.

 1. Clipboard links   - a YouTube link on the clipboard when Luma comes to the front: a glass
                        pill at the top offers [Play Now] [+ Queue] (each link is offered once)
 2. Series queue      - opening one episode queues the episodes after it from the same folder
 3. Playlist tools    - live search in the playlist; Save / Load as .json or .m3u (files and
                        YouTube links together, with their clean titles)
 4. Aspect and zoom   - A cycles Auto (Fit), 16:9, 21:9, 4:3, Stretch; Ctrl + wheel zooms
                        1x - 3x, dragging pans a zoomed picture, Ctrl+0 resets
 5. Bookmarks         - Ctrl+B pins the current scene; pins on the seek bar, a Bookmarks menu
 6. Frame stepping    - . and , step one frame forward / back (paused)
 7. Sound             - Smooth Track Fade between tracks; Night Mode (Dialogue Boost) EQ preset
 8. Desktop           - Windows taskbar thumbnail buttons; minimize to the system tray

Disk and network work (folder scans, playlist files, YouTube lookups) runs on daemon threads.
The timers here only run while their feature is doing something.
"""

import hashlib
import json
import math
import os
import re
import sys

from PyQt5.QtCore import QElapsedTimer, QEvent, QStandardPaths, Qt, QTimer
from PyQt5.QtWidgets import QApplication, QFileDialog, QInputDialog, QSystemTrayIcon

from .config import FRAME_MS_DEFAULT, REPEAT_OFF, ZOOM_MAX, ZOOM_MIN, ZOOM_STEP
from .equalizer import NIGHT_PRESET
from .extras import ClipboardPill
from .icons import make_app_icon, make_icon
from .menus import add_item, make_menu
from .playlists import (
    PlaylistLoadWorker,
    PlaylistSaveWorker,
    SeriesScanWorker,
    file_entry,
    youtube_entry,
)
from .popups import ROLE_DUR
from .streams import display_title, is_youtube_playlist_url, stream_titles, youtube_id, youtube_playlist_id
from .util import VIDEO_EXTS, format_time

TRACK_FADE_MS = 1800
CLIPBOARD_DELAY_MS = 150
_YT_LINK = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*(?:youtube\.com|youtube-nocookie\.com|youtu\.be)/[^\s<>\"']+", re.I
)


def find_youtube_link(text):
    """The first YouTube video / playlist address in `text` (clipboard text can hold more)."""
    text = str(text or "")
    if len(text) > 4096:
        text = text[:4096]
    for match in _YT_LINK.finditer(text):
        url = match.group(0).rstrip(".,;:)]}>")
        if youtube_id(url) or is_youtube_playlist_url(url):
            return url
    return ""


def link_key(url):
    """One key per video (or playlist), whatever form its address takes."""
    vid = youtube_id(url)
    if vid:
        return "v:" + vid
    pid = youtube_playlist_id(url)
    return "l:" + pid if pid else ""


def _windows():
    return sys.platform.startswith("win")


class PowerMixin:
    # ================================================================ setup
    def init_features(self):
        super().init_features()
        mp = self.media_player

        # 1. clipboard
        self.clipboard_watch = self._flag("clipboard_watch", True)
        self._clip_seen = set()
        self._clip_info = {}          # link key -> URL lookup result
        self._clip_worker = None
        self._clip_pending = None     # ("play" | "queue", url) waiting for a playlist lookup
        self.clip_pill = ClipboardPill(self)
        self.clip_pill.play_now.connect(lambda url: self._clip_action("play", url))
        self.clip_pill.enqueue.connect(lambda url: self._clip_action("queue", url))
        self._clip_timer = QTimer(self)
        self._clip_timer.setSingleShot(True)
        self._clip_timer.setInterval(CLIPBOARD_DELAY_MS)
        self._clip_timer.timeout.connect(self.check_clipboard)

        # 2. series
        self.series_queue = self._flag("series_queue", True)
        self._series_worker = None

        # 3. playlist tools
        self._playlist_io = None
        self.playlist_popup.save_requested.connect(self.save_playlist_dialog)
        self.playlist_popup.load_requested.connect(self.load_playlist_dialog)

        # 4. zoom and pan
        self.video_host.zoom_changed.connect(mp.setZoomPan)
        surface = self.video_widget
        if hasattr(surface, "zoom_wheeled"):
            surface.zoom_wheeled.connect(self._on_zoom_wheel)
            surface.pan_moved.connect(self.video_host.pan_by)
        mp.mediaStatusChanged.connect(self._on_power_media_status)

        # 5. bookmarks
        self._bookmarks = []      # [(ms, label)] of the media now loaded
        self._bookmark_key = ""
        mp.durationChanged.connect(self._on_power_duration)

        # 7. smooth track fade
        self.track_fade = self._flag("track_fade", False)
        self._tf_phase = None     # None | "out" | "wait" | "in"
        self._tf_sent = -1
        self._tf_clock = QElapsedTimer()
        self._tf_timer = QTimer(self)
        self._tf_timer.setInterval(40)
        self._tf_timer.timeout.connect(self._tf_frame)
        self._tf_watchdog = QTimer(self)
        self._tf_watchdog.setSingleShot(True)
        self._tf_watchdog.timeout.connect(self._tf_restore)
        mp.positionChanged.connect(self._tf_check)
        mp.stateChanged.connect(self._tf_state)
        self._night_prev = None

        # 8. desktop: taskbar buttons (Windows) and the tray
        self.tray_minimize = self._flag("tray_minimize", False)
        self.tray = None
        self._tray_told = False
        self._tray_state = Qt.WindowNoState
        self._thumbbar = None
        self._thumbbar_tried = False
        mp.stateChanged.connect(self._sync_desktop_controls)
        if self.tray_minimize:
            self._ensure_tray()

    def shutdown_features(self):
        for worker in (self._clip_worker, self._series_worker, self._playlist_io):
            if worker is not None:
                worker.cancel()
        self._clip_worker = self._series_worker = self._playlist_io = None
        self._clip_timer.stop()
        self._tf_timer.stop()
        self._tf_watchdog.stop()
        self.clip_pill.hide()
        if self.tray is not None:
            self.tray.hide()      # no ghost icon left in the notification area
        super().shutdown_features()

    # ================================================================ window events
    def event(self, event):
        if event.type() == QEvent.WindowActivate and getattr(self, "clipboard_watch", False):
            self._clip_timer.start()   # let the activation settle (and the clipboard owner let go)
        return super().event(event)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._thumbbar_tried:
            QTimer.singleShot(0, self._setup_thumbbar)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and self.isMinimized() and self.tray_minimize \
                and self.tray is not None and self.isVisible():
            QTimer.singleShot(0, self._hide_to_tray)

    def escape(self):
        if self.clip_pill.is_open():
            self.clip_pill.dismiss()
            return
        popup = self.playlist_popup
        if popup.isVisible() and popup.search.hasFocus() and popup.search.text():
            popup.search.clear()
            return
        super().escape()

    # ================================================================ 1. clipboard links
    def toggle_clipboard_watch(self):
        self.clipboard_watch = not self.clipboard_watch
        self.settings.setValue("clipboard_watch", self.clipboard_watch)
        if not self.clipboard_watch:
            self.clip_pill.dismiss()
        self.toast("YouTube links from the clipboard: %s" % ("on" if self.clipboard_watch else "off"))

    def _clip_quality(self):
        dialog = getattr(self, "yt_dialog", None)
        try:
            return dialog._selected_quality() if dialog is not None else "1080"
        except Exception:
            return "1080"

    def _clip_busy_with(self, key):
        """True when that video is playing now or already waiting in the YouTube queue."""
        current = getattr(self, "_yt_current_item", None)
        if current is not None and self._is_stream_active() and link_key(current[0]) == key:
            return True
        return any(link_key(item[0]) == key for item in getattr(self, "_yt_queue", []))

    def check_clipboard(self):
        """Called a moment after the window is activated."""
        if not self.clipboard_watch or self._mini or not self.isVisible() or self.isMinimized():
            return
        clipboard = QApplication.clipboard()
        if clipboard is None:
            return
        url = find_youtube_link(clipboard.text())
        if not url:
            return
        key = link_key(url)
        if not key or key in self._clip_seen:
            return
        self._clip_seen.add(key)   # offered once per session, whatever the answer
        if self._clip_busy_with(key):
            return
        playlist = key.startswith("l:")
        title = stream_titles().title_for(url)
        if not title:
            title = "Playlist link copied" if playlist else "Video link copied"
            self._lookup_clip(url)
        self.clip_pill.offer(url, title, "+ Queue all" if playlist else "+ Queue")

    def _lookup_clip(self, url):
        from .youtube import YouTubeUrlInfoWorker   # yt-dlp is imported lazily inside the worker

        if self._clip_worker is not None:
            self._clip_worker.cancel()
        worker = YouTubeUrlInfoWorker(url)
        worker.infoReady.connect(self._on_clip_info)
        worker.infoFailed.connect(self._on_clip_info_failed)
        self._clip_worker = worker
        worker.start()

    def _on_clip_info(self, info):
        if self.sender() is not self._clip_worker:
            return
        self._clip_worker = None
        key = link_key(info.get("url", ""))
        self._clip_info[key] = info
        if self.clip_pill.isVisible() and link_key(self.clip_pill.url) == key:
            title = info.get("title") or ""
            if info.get("kind") == "playlist":
                title = "%s  ·  %d videos" % (title, len(info.get("items") or []))
            self.clip_pill.set_title(title)
        pending = self._clip_pending
        if pending is not None and link_key(pending[1]) == key:
            self._clip_pending = None
            self._clip_action(*pending)

    def _on_clip_info_failed(self, url, error):
        if self.sender() is not self._clip_worker:
            return
        self._clip_worker = None
        if self._clip_pending is not None and link_key(self._clip_pending[1]) == link_key(url):
            self._clip_pending = None
            self.toast("Could not open that YouTube link")
            self.set_status("YouTube: %s" % error[:140])

    def _clip_action(self, action, url):
        quality = self._clip_quality()
        key = link_key(url)
        if key.startswith("v:"):
            title = stream_titles().title_for(url) or ""
            self._on_youtube_stream_requested(url, title, quality, action == "queue")
            return
        info = self._clip_info.get(key)
        if info is None:
            # a playlist: its videos are still being looked up
            self._clip_pending = (action, url)
            if self._clip_worker is None:
                self._lookup_clip(url)
            self.toast("Opening the playlist…", "playlist")
            return
        items = [item for item in (info.get("items") or []) if item.get("url")]
        if not items:
            self.toast("That playlist has no playable videos")
            return
        start = 0
        if action == "play":
            first = items[0]
            self._on_youtube_stream_requested(first["url"], first.get("title", ""), quality, False)
            start = 1
        for item in items[start:]:
            self._yt_queue.append((item["url"], item.get("title", ""), quality))
        queued = len(items) - start
        if queued:
            self.toast("%s queued (%d videos)" % (info.get("title") or "Playlist", queued), "playlist")

    # ================================================================ 2. series auto-queue
    def toggle_series_queue(self):
        self.series_queue = not self.series_queue
        self.settings.setValue("series_queue", self.series_queue)
        self.toast("Queue the next episodes: %s" % ("on" if self.series_queue else "off"), "playlist")

    def add_files(self, paths, play_first):
        """One episode opened on its own: look for the ones after it (in the background)."""
        paths = list(paths)
        single = None
        if len(paths) == 1 and play_first and self.series_queue:
            candidate = os.path.abspath(paths[0])
            if candidate.lower().endswith(VIDEO_EXTS) and candidate not in self.paths:
                single = candidate
        super().add_files(paths, play_first)
        if single is not None and single in self.paths:
            if self._series_worker is not None:
                self._series_worker.cancel()
            worker = SeriesScanWorker(single)
            worker.found.connect(self._on_series_found)
            self._series_worker = worker
            worker.start()

    def _on_series_found(self, opened, siblings):
        if self.sender() is not self._series_worker:
            return
        self._series_worker = None
        if opened not in self.paths:
            return   # the playlist moved on meanwhile
        fresh = [path for path in siblings if path not in self.paths]
        if not fresh:
            return
        at = self.paths.index(opened) + 1
        for offset, path in enumerate(fresh):
            self._append_item(path)
            self._move_last_to(at + offset)
        self.update_playlist_ui()
        self.toast("Series: %d more episode%s queued" % (len(fresh), "" if len(fresh) == 1 else "s"), "playlist")

    def _move_last_to(self, row):
        """Move the row just appended to `row`, keeping paths, ids and the current index in step."""
        last = len(self.paths) - 1
        if row >= last:
            return
        lst = self.playlist_popup.list
        item = lst.takeItem(last)
        lst.insertItem(row, item)
        self.paths.insert(row, self.paths.pop())
        self.uids.insert(row, self.uids.pop())
        if self.current_index >= row:
            self.current_index += 1

    # ================================================================ 3. playlist save / load
    def _playlist_folder(self):
        saved = str(self.settings.value("playlist_dir", "") or "")
        if saved and os.path.isdir(saved):
            return saved
        for kind in (QStandardPaths.DocumentsLocation, QStandardPaths.MoviesLocation, QStandardPaths.HomeLocation):
            path = QStandardPaths.writableLocation(kind)
            if path and os.path.isdir(path):
                return path
        return os.path.expanduser("~")

    def playlist_entries(self):
        """What a saved playlist holds: the local playlist and the YouTube queue, with what plays
        now first (a YouTube video playing -> the YouTube items lead)."""
        lst = self.playlist_popup.list
        files = []
        for row, path in enumerate(self.paths):
            item = lst.item(row)
            title = item.text() if item is not None else ""
            duration = item.data(ROLE_DUR) if item is not None else 0
            files.append(file_entry(path, title, duration or 0))
        streams = []
        if self._is_stream_active() and self._yt_current_item is not None:
            url, title, quality = self._yt_current_item
            streams.append(youtube_entry(url, display_title(url, fallback=title), quality))
        for url, title, quality in self._yt_queue:
            streams.append(youtube_entry(url, display_title(url, fallback=title), quality))
        return streams + files if self._is_stream_active() else files + streams

    def save_playlist_dialog(self):
        entries = self.playlist_entries()
        if not entries:
            self.toast("Nothing to save yet: the playlist is empty", "playlist")
            return
        self.playlist_popup.close_animated()
        start = os.path.join(self._playlist_folder(), "Luma playlist.json")
        path, chosen = QFileDialog.getSaveFileName(
            self, "Save playlist", start,
            "Luma playlist (*.json);;M3U playlist (*.m3u);;M3U playlist, UTF-8 (*.m3u8)")
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".m3u8" if "m3u8" in chosen else ".m3u" if "m3u" in chosen.lower() else ".json"
        self.settings.setValue("playlist_dir", os.path.dirname(path))
        self.save_playlist_to(path, entries)

    def save_playlist_to(self, path, entries=None):
        worker = PlaylistSaveWorker(path, entries if entries is not None else self.playlist_entries())
        worker.saved.connect(self._on_playlist_saved)
        worker.failed.connect(self._on_playlist_io_failed)
        self._playlist_io = worker
        worker.start()

    def _on_playlist_saved(self, path, count):
        self._playlist_io = None
        self.toast("Playlist saved: %s (%d item%s)" % (os.path.basename(path), count, "" if count == 1 else "s"), "playlist")

    def _on_playlist_io_failed(self, path, error):
        self._playlist_io = None
        self.toast("Could not use %s" % os.path.basename(path))
        self.set_status("Playlist file: %s" % error[:160])

    def load_playlist_dialog(self):
        self.playlist_popup.close_animated()
        path, _ = QFileDialog.getOpenFileName(
            self, "Load playlist", self._playlist_folder(),
            "Playlists (*.json *.m3u *.m3u8);;All files (*)")
        if path:
            self.settings.setValue("playlist_dir", os.path.dirname(path))
            self.load_playlist_from(path)

    def load_playlist_from(self, path):
        worker = PlaylistLoadWorker(path)
        worker.loaded.connect(self._on_playlist_loaded)
        worker.failed.connect(self._on_playlist_io_failed)
        self._playlist_io = worker
        worker.start()

    def _on_playlist_loaded(self, path, entries, skipped):
        """The loaded list replaces the playlist and the YouTube queue. Its first item starts."""
        self._playlist_io = None
        if not entries:
            self.toast("Nothing playable in %s" % os.path.basename(path))
            return
        files = [e["target"] for e in entries if e["type"] == "file"]
        streams = [e for e in entries if e["type"] == "youtube"]
        stream_titles().register_many([(e["title"], [e["target"]]) for e in streams if e["title"]])
        self._yt_queue[:] = []
        lead_stream = entries[0]["type"] == "youtube"
        if files:
            self.clear_playlist()
            series, self.series_queue = self.series_queue, False   # a list is a list: no auto-queue
            try:
                PowerMixin.add_files(self, files, play_first=not lead_stream)
            finally:
                self.series_queue = series
        if streams:
            first, rest = (streams[0], streams[1:]) if lead_stream else (None, streams)
            if first is not None:
                self._on_youtube_stream_requested(first["target"], first["title"], first["quality"] or "1080", False)
            self._yt_queue.extend((e["target"], e["title"], e["quality"] or "1080") for e in rest)
        parts = []
        if files:
            parts.append("%d file%s" % (len(files), "" if len(files) == 1 else "s"))
        if streams:
            parts.append("%d YouTube" % len(streams))
        note = "  ·  %d skipped" % skipped if skipped else ""
        self.toast("Loaded %s: %s%s" % (os.path.basename(path), ", ".join(parts), note), "playlist")

    def _on_end(self):
        """Smooth track fade: the next item fades in. Mixed playlists: when the local playlist
        is done (and does not repeat), the YouTube queue carries on."""
        if self._tf_phase == "out":
            self._tf_wait()
        stream = self._is_stream_active()
        sleeping = self._sleep_mode in ("video", "playlist")
        super()._on_end()
        if (not stream and not sleeping and self._ended and self._yt_queue
                and self.repeat_mode == REPEAT_OFF):
            url, title, quality = self._yt_queue.pop(0)
            QTimer.singleShot(150, lambda: self._play_youtube_item(url, title, quality, record_history=True))

    # ================================================================ 4. aspect, zoom and pan
    def _on_zoom_wheel(self, steps, pos):
        anchor = self.video_widget.mapTo(self.video_host, pos)
        self.zoom_by(steps, anchor)

    def zoom_by(self, steps, anchor=None):
        if not self.media_player.isVideoAvailable() and not self.video_host.isVisible():
            return
        host = self.video_host
        target = max(ZOOM_MIN, min(ZOOM_MAX, host.zoom() * (ZOOM_STEP ** steps)))
        if abs(target - 1.0) < 0.03:
            target = 1.0
        if abs(target - host.zoom()) < 1e-4:
            if steps > 0 and target >= ZOOM_MAX:
                self.toast("Zoom %.1f× (largest)" % target)
            return
        if anchor is None:
            anchor = host.rect().center()
        host.set_zoom(target, anchor)
        self.sync_overlays()
        self.toast("Zoom %.1f×" % target if target > 1.0 else "Zoom off")

    def zoom_in(self):
        self.zoom_by(1)

    def zoom_out(self):
        self.zoom_by(-1)

    def reset_zoom(self):
        if self.video_host.reset_zoom():
            self.sync_overlays()
            self.toast("Zoom reset")

    def _on_power_media_status(self, status):
        mp = self.media_player
        if status == mp.LoadingMedia:
            # a new picture starts at its full size with no pins from the last one
            if self.video_host.zoom() > 1.0:
                self.video_host.reset_zoom()
            self._bookmark_key = ""
            self._bookmarks = []

    # ================================================================ 5. bookmarks
    def _media_key(self):
        """Bookmarks belong to the file (its path) or the YouTube video (its id)."""
        mp = self.media_player
        if not mp._active_file:
            return ""
        if self._is_stream_active() and self._yt_current_item is not None:
            url = self._yt_current_item[0]
            vid = youtube_id(url)
            return "yt:" + vid if vid else url
        if 0 <= self.current_index < len(self.paths):
            return os.path.normcase(os.path.abspath(self.paths[self.current_index]))
        return mp._path or ""

    @staticmethod
    def _bookmark_slot(key):
        return "bookmarks/" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]

    def _read_bookmarks(self, key):
        if not key:
            return []
        raw = self.settings.value(self._bookmark_slot(key), "")
        try:
            doc = json.loads(str(raw)) if raw else {}
        except ValueError:
            return []
        items = doc.get("items") if isinstance(doc, dict) else None
        out = []
        for item in items or []:
            try:
                out.append((int(item["ms"]), str(item.get("label") or "")))
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(out)

    def _write_bookmarks(self, key, pins):
        slot = self._bookmark_slot(key)
        if not pins:
            self.settings.remove(slot)
        else:
            doc = {"key": key, "items": [{"ms": ms, "label": label} for ms, label in sorted(pins)]}
            self.settings.setValue(slot, json.dumps(doc, ensure_ascii=False))

    def refresh_bookmarks(self):
        key = self._media_key()
        self._bookmark_key = key
        self._bookmarks = self._read_bookmarks(key)
        self.position_slider.set_bookmarks(self._bookmarks)

    def _on_power_duration(self, duration):
        if duration > 0:
            self.refresh_bookmarks()

    def bookmarks(self):
        return list(self._bookmarks)

    def add_bookmark(self, label=None):
        key = self._media_key()
        if not key:
            self.toast("Open a video first, then bookmark a scene")
            return False
        ms = max(0, self.media_player.position())
        pins = self._read_bookmarks(key)
        if any(abs(ms - other) < 1000 for other, _ in pins):
            self.toast("This scene is already bookmarked", "pin")
            return False
        stamp = format_time(ms)
        label = (label or "").strip() or "Bookmark · %s" % stamp
        pins.append((ms, label))
        self._write_bookmarks(key, pins)
        self._bookmark_key, self._bookmarks = key, sorted(pins)
        self.position_slider.set_bookmarks(self._bookmarks)
        self.toast("Bookmarked %s" % stamp if label.startswith("Bookmark · ") else "Bookmarked “%s” at %s" % (label, stamp), "pin")
        return True

    def add_named_bookmark(self):
        if not self._media_key():
            self.toast("Open a video first, then bookmark a scene")
            return
        ms = self.media_player.position()   # the scene on screen now, not after the typing
        text, ok = QInputDialog.getText(self, "Bookmark this scene", "Name (at %s):" % format_time(ms))
        if not ok:
            return
        key = self._media_key()
        pins = [p for p in self._read_bookmarks(key) if abs(p[0] - ms) >= 1000]
        pins.append((ms, text.strip() or "Bookmark · %s" % format_time(ms)))
        self._write_bookmarks(key, pins)
        self.refresh_bookmarks()
        self.toast("Bookmarked “%s”" % pins[-1][1], "pin")

    def jump_to_bookmark(self, ms):
        if not self.media_player._active_file:
            return
        self.media_player.setPosition(ms)
        self.position_slider.jump(ms)
        self._show_time(ms)
        label = dict(self._bookmarks).get(ms, "")
        self.toast("%s  ·  %s" % (label, format_time(ms)) if label else format_time(ms), "pin")

    def delete_bookmark(self, ms):
        key = self._bookmark_key or self._media_key()
        pins = [p for p in self._read_bookmarks(key) if p[0] != ms]
        self._write_bookmarks(key, pins)
        self.refresh_bookmarks()
        self.toast("Bookmark removed", "pin")

    def clear_bookmarks(self):
        key = self._bookmark_key or self._media_key()
        if key:
            self._write_bookmarks(key, [])
        self.refresh_bookmarks()
        self.toast("Bookmarks cleared", "pin")

    # ================================================================ 6. frame stepping
    def frame_ms(self):
        try:
            fps = float(self.media_player.videoFps() or 0)
        except (TypeError, ValueError):
            fps = 0.0
        return int(round(1000.0 / fps)) if 1.0 <= fps <= 480.0 else FRAME_MS_DEFAULT

    def step_frame(self, forward=True):
        mp = self.media_player
        if not mp._active_file or mp.isAudioOnly():
            return
        if self.is_playing():
            mp.pause()
        step = self.frame_ms()
        mp.frameStep(forward, step)
        duration = mp.duration()
        target = mp.position() + (step if forward else -step)
        target = max(0, min(target, duration) if duration > 0 else target)
        self.position_slider.jump(target)
        self._show_time(target)
        whole, ms = divmod(int(target), 1000)
        self.toast("%s  %s.%03d" % ("Frame ▸" if forward else "◂ Frame", format_time(whole * 1000), ms),
                   "next" if forward else "prev")

    def next_frame(self):
        self.step_frame(True)

    def previous_frame(self):
        self.step_frame(False)

    # ================================================================ 7. smooth track fade
    def toggle_track_fade(self):
        self.track_fade = not self.track_fade
        self.settings.setValue("track_fade", self.track_fade)
        if not self.track_fade:
            self._tf_restore()
        self.toast("Smooth track fade: %s" % ("on" if self.track_fade else "off"))

    def _tf_base(self):
        return self.volume_slider.value()

    def _tf_send(self, level):
        level = int(round(max(0, min(100, level))))
        if level != self._tf_sent:
            self._tf_sent = level
            self.media_player.setVolume(level)

    def _tf_blocked(self):
        return self._sleep_fade.isActive()   # the sleep timer's own fade-out has the volume

    def _tf_check(self, position):
        """Every position report: enter the fade-out window, leave it again after a seek back,
        or start the fade-in once the next item plays."""
        if not self.track_fade or self._tf_blocked():
            return
        mp = self.media_player
        phase = self._tf_phase
        if phase == "wait":
            if self.is_playing() and position < 4000:
                self._tf_watchdog.stop()
                self._tf_phase = "in"
                self._tf_clock.start()
                self._tf_timer.start()
            return
        duration = mp.duration()
        if duration < 8000 or position <= 0:
            if phase == "out":
                self._tf_restore()
            return
        remaining = duration - position
        if phase is None and 0 < remaining <= TRACK_FADE_MS and self.is_playing():
            self._tf_phase = "out"
            self._tf_sent = -1
            self._tf_timer.start()
        elif phase == "out" and remaining > TRACK_FADE_MS + 400:
            self._tf_restore()    # the user went back: full volume again

    def _tf_frame(self):
        phase = self._tf_phase
        base = self._tf_base()
        if phase == "out":
            mp = self.media_player
            remaining = mp.duration() - mp.position()
            k = max(0.0, min(1.0, remaining / float(TRACK_FADE_MS)))
            self._tf_send(base * math.sin(k * math.pi / 2.0))   # equal-power: an even fade to the ear
        elif phase == "in":
            t = min(1.0, self._tf_clock.elapsed() / float(TRACK_FADE_MS))
            self._tf_send(base * math.sin(t * math.pi / 2.0))
            if t >= 1.0:
                self._tf_phase = None
                self._tf_timer.stop()
                self._tf_send(base)
        else:
            self._tf_timer.stop()

    def _tf_wait(self):
        """The track ended mid-fade: keep it quiet until the next item starts (or give up)."""
        self._tf_timer.stop()
        self._tf_send(0)
        self._tf_phase = "wait"
        self._tf_watchdog.start(5000)

    def _tf_state(self, state):
        # a pause by hand during the fade-out puts the volume back at once
        if self._tf_phase == "out" and state != self.media_player.PlayingState:
            mp = self.media_player
            if mp.duration() - mp.position() > 300:
                self._tf_restore()

    def _tf_restore(self):
        self._tf_timer.stop()
        self._tf_watchdog.stop()
        if self._tf_phase is not None:
            self._tf_phase = None
            self._tf_sent = -1
            self.media_player.setVolume(self._tf_base())

    # ================================================================ 7b. night mode
    def night_mode_on(self):
        dialog = getattr(self, "eq_dialog", None)
        return dialog is not None and dialog.power_btn.isChecked() and dialog.current_preset() == NIGHT_PRESET

    def toggle_night_mode(self):
        dialog = self.eq_dialog
        if self.night_mode_on():
            prev = self._night_prev or {}
            self._night_prev = None
            name = prev.get("preset") or "Flat"
            if name == "Custom" and prev.get("gains"):
                dialog.set_gains(prev["gains"])
            elif not dialog.apply_preset(name):
                dialog.apply_preset("Flat")
            if prev and not prev.get("enabled", True):
                dialog.power_btn.setChecked(False)
            self.toast("Night Mode off")
            return
        self._night_prev = dialog.get_state()
        dialog.apply_preset(NIGHT_PRESET)
        self.toast("Night Mode: dialogue up, rumble down")

    # ================================================================ 8. taskbar buttons and the tray
    def _setup_thumbbar(self):
        """Previous / Play-Pause / Next under the taskbar preview (Windows only, optional)."""
        if self._thumbbar_tried:
            return
        self._thumbbar_tried = True
        if not _windows():
            return
        try:
            from PyQt5.QtWinExtras import QWinThumbnailToolBar, QWinThumbnailToolButton
        except ImportError:
            return   # PyQt5 built without QtWinExtras: the window works the same without it
        handle = self.windowHandle()
        if handle is None:
            return
        try:
            bar = QWinThumbnailToolBar(self)
            bar.setWindow(handle)
            buttons = {}
            for key, tip, slot in (("prev", "Previous", self.previous_video),
                                   ("play", "Play", self.toggle_playback),
                                   ("next", "Next", lambda: self.next_video())):
                button = QWinThumbnailToolButton(bar)
                button.setToolTip(tip)
                button.setIcon(make_icon(key, "#FFFFFF", size=32))
                button.setDismissOnClick(False)
                button.clicked.connect(slot)
                bar.addButton(button)
                buttons[key] = button
        except Exception:
            return
        self._thumbbar = (bar, buttons)
        self._sync_desktop_controls()

    def _sync_desktop_controls(self, *_):
        playing = self.is_playing()
        if self._thumbbar is not None:
            _bar, buttons = self._thumbbar
            try:
                button = buttons["play"]
                button.setIcon(make_icon("pause" if playing else "play", "#FFFFFF", size=32))
                button.setToolTip("Pause" if playing else "Play")
                has_media = bool(self.paths) or self._is_stream_active()
                buttons["prev"].setEnabled(has_media)
                buttons["next"].setEnabled(len(self.paths) > 1 or bool(self._yt_queue))
            except RuntimeError:
                self._thumbbar = None
        if self.tray is not None:
            title = self._tray_title()
            self.tray.setToolTip("Luma Player  ·  %s%s" % ("Playing  " if playing else "", title)
                                 if title else "Luma Player")

    def _tray_title(self):
        if self._is_stream_active() and self._yt_current_item is not None:
            return self._yt_current_item[1] or ""
        if 0 <= self.current_index < len(self.paths):
            return display_title(self.paths[self.current_index])
        return ""

    def toggle_tray_minimize(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.toast("This desktop has no system tray")
            return
        self.tray_minimize = not self.tray_minimize
        self.settings.setValue("tray_minimize", self.tray_minimize)
        if self.tray_minimize:
            self._ensure_tray()
        elif self.tray is not None:
            self.tray.hide()
        self.toast("Minimize to the system tray: %s" % ("on" if self.tray_minimize else "off"))

    def _ensure_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        if self.tray is None:
            tray = QSystemTrayIcon(make_app_icon(), self)
            menu = make_menu(self)
            menu.aboutToShow.connect(lambda m=menu: self._fill_tray_menu(m))
            tray.setContextMenu(menu)
            tray.activated.connect(self._on_tray_activated)
            self.tray = tray
            self._tray_menu = menu
        self.tray.show()
        self._sync_desktop_controls()
        return self.tray

    def _fill_tray_menu(self, menu):
        menu.clear()
        shown = self.isVisible() and not self.isMinimized()
        add_item(menu, "Hide Player" if shown else "Show Player", self.toggle_from_tray)
        menu.addSeparator()
        add_item(menu, "Pause" if self.is_playing() else "Play", self.toggle_playback,
                 enabled=bool(self.paths) or self._is_stream_active())
        add_item(menu, "Next", lambda: self.next_video(),
                 enabled=len(self.paths) > 1 or bool(self._yt_queue))
        menu.addSeparator()
        add_item(menu, "Quit Luma", self.quit_from_tray)

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.toggle_from_tray()
        elif reason == QSystemTrayIcon.MiddleClick:
            self.toggle_playback()

    def _hide_to_tray(self):
        if not self.isMinimized() or self.tray is None:
            return
        self._tray_state = self.windowState() & ~Qt.WindowMinimized
        self.hide()
        if not self._tray_told:
            self._tray_told = True
            self.tray.showMessage("Luma Player", "Still here in the tray. Click the icon to bring the player back.",
                                  make_app_icon(), 3500)

    def show_from_tray(self):
        state = self._tray_state
        self.setWindowState(state)
        if state & Qt.WindowFullScreen:
            self.showFullScreen()
        elif state & Qt.WindowMaximized:
            self.showMaximized()
        else:
            self.showNormal()
        self.raise_()
        self.activateWindow()
        QTimer.singleShot(0, self.sync_overlays)

    # ---- single instance: another launch handed its files over (luma/instance.py)
    def open_from_instance(self, paths):
        """Explorer double-click or `LumaPlayer.exe <file>` while Luma runs: the files come here
        instead of opening a second player. They are added and the first one plays at once; then
        the window comes to the front, out of the tray or the taskbar if it was hidden there."""
        self.bring_to_front()
        local = [p for p in paths if not p.lower().startswith(("http://", "https://"))]
        links = [p for p in paths if p.lower().startswith(("http://", "https://"))]
        if local:
            self.open_paths(local, replace=False)
        elif links:
            self._on_youtube_stream_requested(links[0], "", self.yt_dialog._selected_quality(), False)

    def bring_to_front(self):
        if not self.isVisible():
            self.show_from_tray()              # hidden in the tray: back in its old state
            return
        if self.isMinimized():
            # restore what it was before (maximised stays maximised, unlike showNormal())
            self.setWindowState((self.windowState() & ~Qt.WindowMinimized) | Qt.WindowActive)
            self.show()
        self.raise_()
        self.activateWindow()

    def toggle_from_tray(self):
        if self.isVisible() and not self.isMinimized():
            if self.tray is not None:
                self.setWindowState(self.windowState() | Qt.WindowMinimized)   # -> changeEvent hides it
            else:
                self.showMinimized()
        else:
            self.show_from_tray()

    def quit_from_tray(self):
        # closeEvent saves everything (a hidden window keeps its real geometry); then make sure
        # the application ends even though no window was visible when it closed
        if self.close():
            QTimer.singleShot(0, QApplication.quit)
