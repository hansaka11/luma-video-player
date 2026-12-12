"""Subtitle loading: SRT, WebVTT and ASS/SSA. No Qt in here, so it is easy to test."""

import bisect
import html
import os
import re

from .util import SUB_EXTS

TIME_RE = re.compile(
    r"(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})"
)
ASS_STAMP = re.compile(r"\s*(\d+):(\d{2}):(\d{2})[.](\d{1,3})")


def _ms(h, m, s, frac):
    return ((int(h or 0) * 60 + int(m)) * 60 + int(s)) * 1000 + int(frac.ljust(3, "0")[:3])


def _font_open(match):
    color = match.group(1)
    if re.fullmatch(r"[0-9a-fA-F]{6}", color):
        color = "#" + color
    if not re.fullmatch(r"#[0-9a-fA-F]{3,8}|[a-zA-Z]+", color):
        return ""
    return '<span style="color:%s">' % color


def clean_markup(text):
    """Escape the text, keep <i> <b> <u> and font colours, drop every other tag and {\\an8}-style codes."""
    text = html.escape(text, quote=False)
    text = re.sub(r"\{\\[^}]*\}", "", text)  # ASS style overrides that leaked into an SRT file
    text = re.sub(r"&lt;(/?)(i|b|u)&gt;", r"<\1\2>", text, flags=re.I)
    text = re.sub(r"&lt;font\b[^&]*?color\s*=\s*[\"']?([#\w]+)[\"']?[^&]*?&gt;", _font_open, text, flags=re.I)
    text = re.sub(r"&lt;/font&gt;", "</span>", text, flags=re.I)
    # any other real tag goes (it starts with a letter), but "1 < 2", "<3" and "a -> b" are just text
    text = re.sub(r"&lt;/?[A-Za-z](?:[^&]|&amp;)*?&gt;", "", text)
    return text.replace("\r", "").replace("\n", "<br>")


def read_text(path):
    """Read a subtitle file whatever its encoding (BOMs, UTF-16, UTF-8, then a best guess)."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    head = raw[:400]
    if head.count(b"\x00") > len(head) // 4:  # UTF-16 without a BOM: every other byte is zero
        return raw.decode("utf-16-le" if head[1:2] == b"\x00" else "utf-16-be", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:  # optional: used when installed, never required
        from charset_normalizer import from_bytes

        best = from_bytes(raw).best()
        if best is not None:
            return str(best)
    except Exception:
        pass
    return raw.decode("cp1252", errors="replace")


def parse_srt_vtt(text):
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("﻿", "")):
        lines = block.strip().splitlines()
        for i, line in enumerate(lines):
            m = TIME_RE.search(line)
            if m:
                g = m.groups()
                body = "\n".join(lines[i + 1:]).strip()
                if body:
                    cues.append((_ms(*g[0:4]), _ms(*g[4:8]), clean_markup(body)))
                break
    return cues


def parse_ass(text):
    cues = []
    columns = None  # positions of Start / End / Text from the "Format:" line
    for line in text.splitlines():
        stripped = line.strip()
        lowered = stripped.lower()
        if lowered.startswith("format:") and "start" in lowered and "text" in lowered:
            names = [n.strip().lower() for n in stripped[7:].split(",")]
            if "start" in names and "end" in names and "text" in names:
                columns = (names.index("start"), names.index("end"), names.index("text"), len(names))
            continue
        if not lowered.startswith("dialogue:"):
            continue
        start_i, end_i, text_i, count = columns or (1, 2, 9, 10)
        parts = stripped[9:].split(",", count - 1)
        if len(parts) < count:
            continue
        a, b = ASS_STAMP.match(parts[start_i]), ASS_STAMP.match(parts[end_i])
        if not (a and b):
            continue
        body = parts[text_i]
        if "\\p1" in body:  # vector drawing, not text
            continue
        body = re.sub(r"\{\\i1\}", "<i>", body)
        body = re.sub(r"\{\\i0\}", "</i>", body)
        body = re.sub(r"\{\\b1\}", "<b>", body)
        body = re.sub(r"\{\\b0\}", "</b>", body)
        body = re.sub(r"\{[^}]*\}", "", body)
        body = body.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ").strip()
        if body:
            cues.append((_ms(*a.groups()), _ms(*b.groups()), clean_markup(body)))
    return cues


def parse_file(path):
    """Parse a subtitle file into [(start_ms, end_ms, html), ...] sorted by start time."""
    text = read_text(path)
    cues = parse_ass(text) if path.lower().endswith((".ass", ".ssa")) else parse_srt_vtt(text)
    cues.sort(key=lambda c: c[0])
    return cues


class SubtitleTrack:
    """A loaded subtitle file with fast 'what should be on screen at time t' lookup."""

    def __init__(self, name, cues):
        self.name = name
        self.cues = cues
        self.starts = [c[0] for c in cues]

    def index_at(self, t):
        """Index of the cue showing at t (ms), or None."""
        i = bisect.bisect_right(self.starts, t) - 1
        for j in (i, i - 1):  # the second check covers a long line that overlaps a short one
            if j >= 0 and self.cues[j][0] <= t < self.cues[j][1]:
                return j
        return None

    def text(self, index):
        return self.cues[index][2] if index is not None else ""


def find_subtitle_for(video_path):
    """Look next to the video for a subtitle with the same name (Movie.srt, Movie.en.srt ...)."""
    folder, name = os.path.split(video_path)
    base = os.path.splitext(name)[0].lower()
    try:
        files = sorted(os.listdir(folder))
    except OSError:
        return None
    exact, prefixed = None, None
    for f in files:
        stem, ext = os.path.splitext(f)
        if ext.lower() not in SUB_EXTS:
            continue
        if stem.lower() == base and exact is None:
            exact = os.path.join(folder, f)
        elif stem.lower().startswith(base + ".") and prefixed is None:
            prefixed = os.path.join(folder, f)
    return exact or prefixed
