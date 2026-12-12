"""Subtitle handling for the main window: loading, timing, size and the on/off switch."""

import os

from PyQt5.QtWidgets import QFileDialog

from .config import SUB_SIZES
from .motion import clamp
from .subtitles import SubtitleTrack, parse_file
from .util import SUB_EXTS

UNSET = object()  # "no cue has been shown yet" (None already means "no cue right now")


class SubtitleMixin:
    def load_subtitle_dialog(self):
        patterns = " ".join("*" + ext for ext in SUB_EXTS)
        if self.current_index != -1:
            start = os.path.dirname(self.paths[self.current_index])
        else:
            start = str(self.settings.value("last_dir", ""))
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose a subtitle file", start, "Subtitles (%s);;All files (*)" % patterns)
        if path:
            self.load_subtitles(path)

    def load_subtitles(self, path, quiet=False):
        try:
            cues = parse_file(path)
        except Exception as error:  # unreadable file, odd encoding ...
            self.toast("Could not read that subtitle file")
            self.set_status("Subtitle error: %s" % error)
            return
        if not cues:
            self.toast("No subtitles found in that file")
            return
        self.track = SubtitleTrack(os.path.basename(path), cues)
        self.sub_name = os.path.basename(path)
        self.sub_delay = 0
        self.subs_enabled = True
        self._shown_cue = UNSET
        self.sub_strip.show_strip(True, animate=not quiet)
        self.subtitle_button.set_active(True)
        self.update_subtitle(self.media_player.position())
        if not quiet:
            self.toast("Subtitles: %s" % self.sub_name, "cc")

    def clear_subtitles(self):
        self.track = None
        self.sub_name = ""
        self.sub_delay = 0
        self._shown_cue = UNSET
        self.sub_strip.set_html("")
        self.sub_strip.show_strip(False, animate=self.isVisible())
        self.subtitle_button.set_active(False)

    def toggle_subtitles(self):
        if self.track is None:
            self.load_subtitle_dialog()
            return
        self.subs_enabled = not self.subs_enabled
        self.sub_strip.show_strip(self.subs_enabled)
        self.subtitle_button.set_active(self.subs_enabled)
        self._shown_cue = UNSET
        if self.subs_enabled:
            self.update_subtitle(self.media_player.position())
        else:
            self.sub_strip.set_html("")
        self.toast("Subtitles %s" % ("on" if self.subs_enabled else "off"), "cc")

    def update_subtitle(self, position):
        if self.track is None or not self.subs_enabled:
            return
        index = self.track.index_at(position - self.sub_delay)
        if index != self._shown_cue:
            self._shown_cue = index
            self.sub_strip.set_html(self.track.text(index))

    def change_sub_delay(self, delta):
        if self.track is None:
            self.toast("Load a subtitle file first")
            return
        self.sub_delay = 0 if delta is None else self.sub_delay + delta
        self._shown_cue = UNSET
        self.update_subtitle(self.media_player.position())
        if self.sub_delay == 0:
            self.toast("Subtitle timing reset", "cc")
        else:
            self.toast("Subtitles %s by %.1f s" % ("later" if self.sub_delay > 0 else "earlier", abs(self.sub_delay) / 1000.0), "cc")

    def change_sub_size(self, step):
        if self.track is None:
            self.toast("Load a subtitle file first")
            return
        self.sub_size_idx = int(clamp(self.sub_size_idx + step, 0, len(SUB_SIZES) - 1))
        self.settings.setValue("sub_size", self.sub_size_idx)
        self.apply_sub_size()
        self.toast("Subtitle size %d of %d" % (self.sub_size_idx + 1, len(SUB_SIZES)), "cc")

    def apply_sub_size(self):
        px = SUB_SIZES[self.sub_size_idx]
        if self.isFullScreen():
            px = int(px * 1.3)  # a bigger screen wants bigger text
        self.sub_strip.set_size(px)
        if self.immersive and self.float_bar.is_revealed():
            self.place_float_bar()
