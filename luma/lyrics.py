"""Synced lyrics (.lrc) and the karaoke-style overlay drawn over the audio visualizer.

LRC is a plain text format: "[mm:ss.xx]line", several stamps may share one line, an
"[offset:+250]" tag shifts everything, and "enhanced" LRC puts <mm:ss.xx> word stamps inside
lines (they are removed here: the whole line lights up). find_lrc() looks beside an audio
file for "Song.lrc" (any case), YouTube captions can stand in as lyric lines.

LyricsOverlay paints three lines: the one before (dim), the current one (large, bright, with
a soft accent glow) and the next one (dim). When the line changes it glides up. It repaints only
during that glide: an idle overlay costs nothing.
"""

import bisect
import html
import os
import re

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import QWidget

from .motion import Glide, Motion
from .theme import col, ui_font

_STAMP = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_WORD = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")
_OFFSET = re.compile(r"^\s*\[offset:\s*([+-]?\d+)\s*\]", re.I | re.M)
_TAG = re.compile(r"<[^>]+>")


def _ms(m, s, frac):
    frac = (frac or "0")
    return (int(m) * 60 + int(s)) * 1000 + int(frac.ljust(3, "0")[:3])


def parse_lrc(text):
    """[(ms, line), ...] sorted, empty lines kept (they clear the screen between verses)."""
    text = str(text or "").replace("﻿", "")
    offset = 0
    found = _OFFSET.search(text)
    if found:
        offset = int(found.group(1))       # positive offset: lyrics come earlier
    out = []
    for raw in text.splitlines():
        stamps = list(_STAMP.finditer(raw))
        if not stamps:
            continue
        # stamps can also be written one after another before the text: take all of them
        pos, times = 0, []
        for m in _STAMP.finditer(raw):
            if m.start() != pos:
                break
            times.append(_ms(*m.groups()))
            pos = m.end()
        line = _WORD.sub("", raw[pos:]).strip()
        for t in times:
            out.append((max(0, t - offset), line))
    out.sort(key=lambda item: item[0])
    return out


def lines_from_cues(cues):
    """Caption cues [(start, end, html)] -> lyric lines (text only, one line per cue)."""
    out = []
    for start, end, body in cues or []:
        text = html.unescape(_TAG.sub("", str(body).replace("<br>", " / "))).strip()
        out.append((int(start), text))
        out.append((int(end), ""))
    out.sort(key=lambda item: item[0])
    return out


def find_lrc(audio_path):
    """Song.lrc beside Song.mp3 (case-insensitive), or None."""
    folder, name = os.path.split(os.path.abspath(audio_path))
    stem = os.path.splitext(name)[0].lower()
    try:
        for entry in os.listdir(folder):
            base, ext = os.path.splitext(entry)
            if ext.lower() == ".lrc" and base.lower() == stem:
                return os.path.join(folder, entry)
    except OSError:
        return None
    return None


def read_lrc(path):
    with open(path, "rb") as handle:
        data = handle.read(2 * 1024 * 1024)
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return parse_lrc(data.decode(enc))
        except UnicodeDecodeError:
            continue
    return parse_lrc(data.decode("utf-8", errors="replace"))


class LyricTrack:
    def __init__(self, lines, source=""):
        self.lines = [(int(t), str(s)) for t, s in lines]
        self.starts = [t for t, _ in self.lines]
        self.source = source

    def index_at(self, ms):
        return bisect.bisect_right(self.starts, ms) - 1

    def line(self, index):
        if 0 <= index < len(self.lines):
            return self.lines[index][1]
        return ""


class LyricsOverlay(QWidget):
    """Three lyric lines over the visualizer; click-through, transparent."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.track = None
        self._index = -2
        self._shift = Glide(0.0, self)        # 1 -> 0 while a new line rises into place
        self._shift.changed.connect(lambda _v: self.update())
        self._fade = Glide(0.0, self)         # whole overlay in / out
        self._fade.changed.connect(self._on_fade)
        self.hide()

    # -- API
    def set_track(self, track):
        self.track = track
        self._index = -2
        self.update()

    def has_lines(self):
        return self.track is not None and bool(self.track.lines)

    def appear(self, on):
        if on and not self.isVisible():
            self.show()
            self.raise_()
        if Motion.enabled:
            self._fade.to(1.0 if on else 0.0, 260)
        else:
            self._fade.set(1.0 if on else 0.0)
            self._on_fade(self._fade.value)

    def set_position(self, ms):
        if self.track is None:
            return
        index = self.track.index_at(ms)
        if index == self._index:
            return
        forward = index == self._index + 1
        self._index = index
        if forward and Motion.enabled and self.isVisible():
            self._shift.set(1.0)
            self._shift.to(0.0, 360)
        else:
            self._shift.set(0.0)
        self.update()

    def current_line(self):
        return self.track.line(self._index) if self.track is not None else ""

    def _on_fade(self, value):
        if value <= 0.001 and self._fade.target <= 0.0:
            self.hide()
        else:
            self.update()

    # -- painting
    def paintEvent(self, _):
        if self.track is None or self._fade.value <= 0.001:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setOpacity(self._fade.value)
        w = self.width()
        line_h = 34.0
        k = self._shift.value
        centre = 46.0 + k * line_h
        big = ui_font(22, QFont.Bold)
        small = ui_font(15, QFont.DemiBold)
        rows = ((self._index - 1, centre - line_h, small, 0.36 * (1.0 - k)),
                (self._index, centre, big, 1.0),
                (self._index + 1, centre + line_h, small, 0.45))
        for index, y, font, alpha in rows:
            text = self.track.line(index)
            if not text or alpha <= 0.01:
                continue
            fm = QFontMetrics(font)
            text = fm.elidedText(text, Qt.ElideRight, int(w - 60))
            rect = QRectF(30, y - line_h / 2.0, w - 60, line_h)
            if index == self._index:
                self._paint_glow_text(p, rect, font, text, k)
            else:
                p.setFont(font)
                c = QColor(236, 233, 226)
                c.setAlphaF(alpha * 0.85)
                p.setPen(c)
                p.drawText(rect, Qt.AlignCenter, text)

    def _paint_glow_text(self, p, rect, font, text, k):
        """The current line: an accent glow (a few soft strokes of the outline) under bright text."""
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(text)
        x = rect.center().x() - tw / 2.0
        y = rect.center().y() + (fm.ascent() - fm.descent()) / 2.0
        path = QPainterPath()
        path.addText(QPointF(x, y), font, text)
        glow = col("accent")
        p.setBrush(Qt.NoBrush)
        for width, alpha in ((9.0, 0.10), (5.0, 0.16), (2.4, 0.28)):
            c = QColor(glow)
            c.setAlphaF(alpha * (1.0 - 0.5 * k))
            p.setPen(QPen(c, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(path)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255))
        p.drawPath(path)
