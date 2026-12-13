"""Subtitle loading: SRT, WebVTT and ASS/SSA. No Qt in here, so it is easy to test."""

import bisect
import html
import json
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


# ---------------------------------------------------------------- YouTube captions
_VTT_STAMP = re.compile(r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}>")
_VTT_CLASS = re.compile(r"</?c(?:\.[\w.-]+)?>", re.IGNORECASE)


def _one_at_a_time(cues, min_ms=250):
    """Trim each cue so it ends when the next begins (YouTube's rolling captions overlap)."""
    out = []
    for i, (start, end, body) in enumerate(cues):
        if i + 1 < len(cues) and end > cues[i + 1][0]:
            end = max(start + min_ms, cues[i + 1][0])
        if end > start:
            out.append((start, end, body))
    return out


def parse_json3(text):
    """YouTube's json3 caption format -> cues. Used for both uploaded and auto-generated captions:
    unlike the VTT version of auto captions it has no rolling duplicate lines."""
    data = json.loads(text)
    cues = []
    for event in data.get("events") or []:
        segs = event.get("segs")
        if not segs:
            continue
        body = "".join(str(seg.get("utf8", "")) for seg in segs).strip()
        if not body:
            continue   # "\n" append events between lines
        start = int(event.get("tStartMs", 0) or 0)
        length = int(event.get("dDurationMs", 0) or 0) or 2500
        cues.append((start, start + length, body))
    cues.sort(key=lambda c: c[0])
    # json3 text is plain text, not markup: escape it (clean_markup would drop "<friends>")
    return [(s, e, html.escape(b, quote=False).replace("\n", "<br>")) for s, e, b in _one_at_a_time(cues)]


def parse_youtube_vtt(text):
    """WebVTT from YouTube. Auto captions carry per-word timestamps (<00:00:01.200><c>word</c>)
    and repeat the previous line in every cue; both are removed here."""
    cleaned = _VTT_CLASS.sub("", _VTT_STAMP.sub("", text))
    cues = [c for c in parse_srt_vtt(cleaned) if c[1] - c[0] >= 40]
    out, previous = [], []
    for start, end, body in cues:
        lines = [line for line in body.split("<br>") if line.strip()]
        fresh = [line for line in lines if line not in previous] or lines
        previous = lines
        out.append((start, end, "<br>".join(fresh)))
    out.sort(key=lambda c: c[0])
    return _one_at_a_time(out)


def parse_caption_text(text, ext):
    ext = (ext or "").lower()
    if ext == "json3":
        return parse_json3(text)
    if ext == "vtt":
        return parse_youtube_vtt(text)
    if ext in ("ass", "ssa"):
        return sorted(parse_ass(text), key=lambda c: c[0])
    return sorted(parse_srt_vtt(text), key=lambda c: c[0])


_CAPTION_EXT_ORDER = ("json3", "vtt", "srt", "srv3", "ttml")
_PARSEABLE = ("json3", "vtt", "srt")


def _english_keys(tracks, auto):
    keys = [k for k in tracks if k == "en" or k.lower().startswith(("en-", "en_"))]
    def rank(key):
        low = key.lower()
        if auto:   # the original-language ASR track beats a machine translation into English
            return (0 if low == "en-orig" else 1 if low == "en" else 2, low)
        return (0 if low == "en" else 1 if low in ("en-us", "en-gb") else 2, low)
    return sorted(keys, key=rank)


def pick_caption_track(info):
    """The English caption track to show for a YouTube video, from yt-dlp's info dict.

    Uploaded subtitles win over auto-generated ones. Returns
    {"url", "ext", "lang", "auto", "name"} or None."""
    if not isinstance(info, dict):
        return None
    for source, auto in ((info.get("subtitles") or {}, False), (info.get("automatic_captions") or {}, True)):
        for lang in _english_keys(source, auto):
            formats = [f for f in (source.get(lang) or []) if isinstance(f, dict) and f.get("url")]
            formats.sort(key=lambda f: _CAPTION_EXT_ORDER.index(f.get("ext")) if f.get("ext") in _CAPTION_EXT_ORDER else 99)
            for fmt in formats:
                if fmt.get("ext") in _PARSEABLE:
                    label = fmt.get("name") or ("English (auto-generated)" if auto else "English")
                    return {"url": fmt["url"], "ext": fmt["ext"], "lang": lang, "auto": auto, "name": label}
    return None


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
