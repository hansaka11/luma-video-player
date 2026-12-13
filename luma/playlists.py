"""Playlist files and series detection, kept free of widgets so they can run on a worker thread.

* series_siblings()  - the episodes that follow an opened video in its folder
* save_playlist()    - writes a .json (Luma's own, keeps YouTube quality) or a .m3u playlist
* load_playlist()    - reads .json / .m3u / .m3u8 back into entries

An entry is a dict: {"type": "file" | "youtube", "target": path or URL, "title": str,
"quality": str (YouTube only), "duration": ms (0 when unknown)}.

The workers at the bottom run these on daemon threads (DaemonWorker), so a slow network drive
or a folder with thousands of files never freezes the window.
"""

import difflib
import json
import os
import re
import time
from urllib.parse import unquote, urlsplit

from PyQt5.QtCore import pyqtSignal

from .streams import is_real_title, is_youtube_playlist_url, youtube_id
from .util import VIDEO_EXTS, DaemonWorker, natural_key

JSON_FORMAT = "luma-playlist"
SERIES_LIMIT = 400          # never queue more than this from one folder
SERIES_SIMILARITY = 0.6     # how alike two names must look, digits aside


# ---------------------------------------------------------------- series
def _series_pattern(name):
    """'Show.S01E07.1080p.mkv' -> 'show.s#e#.#p': the name with its numbers blanked out."""
    stem = os.path.splitext(name)[0].lower()
    stem = re.sub(r"[\s._\-]+", " ", stem)
    return re.sub(r"\d+", "#", stem).strip()


def series_siblings(path, limit=SERIES_LIMIT):
    """The videos that come after `path` in its folder, in natural order, if they look like the
    same series (same name apart from the numbers). An opened file with no number in its name
    is not an episode, so nothing is returned for it. Hidden files are skipped."""
    path = os.path.abspath(path)
    folder, name = os.path.split(path)
    if not name.lower().endswith(VIDEO_EXTS) or not re.search(r"\d", os.path.splitext(name)[0]):
        return []
    pattern = _series_pattern(name)
    names = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                fname = entry.name
                if fname.startswith(".") or not fname.lower().endswith(VIDEO_EXTS):
                    continue
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                names.append(fname)
                if len(names) > limit * 4:   # a dump folder, not a season: stop reading
                    break
    except OSError:
        return []
    names.sort(key=natural_key)
    if name not in names:
        return []
    after = names[names.index(name) + 1:]
    matcher = difflib.SequenceMatcher(None, pattern, "")
    found = []
    for fname in after:
        other = _series_pattern(fname)
        if other != pattern:
            matcher.set_seq2(other)
            if matcher.ratio() < SERIES_SIMILARITY:
                continue
        found.append(os.path.join(folder, fname))
        if len(found) >= limit:
            break
    return found


# ---------------------------------------------------------------- saving
def _entry(kind, target, title="", quality="", duration=0):
    return {"type": kind, "target": str(target), "title": str(title or ""),
            "quality": str(quality or ""), "duration": int(duration or 0)}


def file_entry(path, title="", duration=0):
    return _entry("file", os.path.abspath(path), title, "", duration)


def youtube_entry(url, title="", quality="1080"):
    return _entry("youtube", url, title if is_real_title(title) else "", quality or "1080")


def _m3u_text(entries):
    lines = ["#EXTM3U", "#PLAYLIST:Luma Player"]
    for e in entries:
        seconds = int(round(e.get("duration", 0) / 1000.0)) if e.get("duration") else -1
        title = (e.get("title") or "").replace("\n", " ").replace("\r", " ").strip()
        if not title and e["type"] == "file":
            title = os.path.splitext(os.path.basename(e["target"]))[0]
        lines.append("#EXTINF:%d,%s" % (seconds, title))
        if e["type"] == "youtube":
            # other players skip unknown # lines; Luma reads the quality back from it
            lines.append("#LUMA-QUALITY:%s" % (e.get("quality") or "1080"))
        lines.append(e["target"])
    return "\n".join(lines) + "\n"


def _json_text(entries):
    items = []
    for e in entries:
        item = {"type": e["type"], "title": e.get("title", "")}
        if e["type"] == "file":
            item["path"] = e["target"]
            if e.get("duration"):
                item["duration_ms"] = int(e["duration"])
        else:
            item["url"] = e["target"]
            item["quality"] = e.get("quality") or "1080"
        items.append(item)
    doc = {"format": JSON_FORMAT, "version": 1,
           "saved": time.strftime("%Y-%m-%dT%H:%M:%S"), "items": items}
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def save_playlist(path, entries):
    """Write `entries` to `path` (.json, else M3U). Atomic: a crash never leaves half a file."""
    text = _json_text(entries) if path.lower().endswith(".json") else _m3u_text(entries)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, path)
    return len(entries)


# ---------------------------------------------------------------- loading
def _resolve_local(target, base_dir):
    """A path from a playlist file: file:// URLs, relative paths (next to the playlist)."""
    target = str(target or "").strip()
    if not target:
        return ""
    if target.lower().startswith("file:"):
        parts = urlsplit(target)
        target = unquote(parts.path or "")
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", target):
            target = target[1:]
        if parts.netloc and parts.netloc.lower() != "localhost":
            target = "//" + parts.netloc + target      # a UNC share
    target = os.path.expanduser(target)
    if not os.path.isabs(target):
        target = os.path.join(base_dir, target)
    return os.path.normpath(target)


def _classify(target, title, quality, duration, base_dir):
    """An entry for a playlist line, or None for something Luma cannot play."""
    if re.match(r"^https?://", target, re.I):
        if youtube_id(target) or is_youtube_playlist_url(target):
            return youtube_entry(target, title, quality)
        return None
    path = _resolve_local(target, base_dir)
    if path and os.path.isfile(path):
        return file_entry(path, title, duration)
    return None


def _parse_json(text, base_dir):
    doc = json.loads(text)
    items = doc.get("items") if isinstance(doc, dict) else doc
    if not isinstance(items, list):
        raise ValueError("this is not a Luma playlist")
    entries, skipped = [], 0
    for item in items:
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            skipped += 1
            continue
        target = item.get("url") or item.get("path") or item.get("target") or ""
        entry = _classify(str(target), item.get("title", ""), item.get("quality", ""),
                          item.get("duration_ms", 0), base_dir)
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return entries, skipped


def _parse_m3u(text, base_dir):
    entries, skipped = [], 0
    title, duration, quality = "", 0, ""
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line:
            continue
        if line.startswith("#"):
            upper = line.upper()
            if upper.startswith("#EXTINF:"):
                head, _, name = line[8:].partition(",")
                title = name.strip()
                try:
                    seconds = float(head.split()[0]) if head.split() else -1
                    duration = int(seconds * 1000) if seconds > 0 else 0
                except ValueError:
                    duration = 0
            elif upper.startswith("#LUMA-QUALITY:"):
                quality = line.split(":", 1)[1].strip()
            continue
        entry = _classify(line, title, quality, duration, base_dir)
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
        title, duration, quality = "", 0, ""
    return entries, skipped


def load_playlist(path):
    """(entries, skipped): files that no longer exist and addresses Luma cannot play are skipped."""
    with open(path, "rb") as handle:
        data = handle.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")     # an old .m3u from another player
    base_dir = os.path.dirname(os.path.abspath(path))
    stripped = text.lstrip()
    if path.lower().endswith(".json") or stripped.startswith(("{", "[")):
        return _parse_json(text, base_dir)
    return _parse_m3u(text, base_dir)


# ---------------------------------------------------------------- workers
class SeriesScanWorker(DaemonWorker):
    """Finds the episodes after `path` in its folder."""

    found = pyqtSignal(str, list)   # (opened path, following episodes)

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.path = path

    def run(self):
        siblings = series_siblings(self.path)
        if not self._cancelled:
            self.found.emit(self.path, siblings)


class PlaylistSaveWorker(DaemonWorker):
    saved = pyqtSignal(str, int)     # (file, entries written)
    failed = pyqtSignal(str, str)    # (file, error)

    def __init__(self, path, entries, parent=None):
        super().__init__(parent)
        self.path = path
        self.entries = [dict(e) for e in entries]

    def run(self):
        try:
            count = save_playlist(self.path, self.entries)
        except Exception as exc:
            if not self._cancelled:
                self.failed.emit(self.path, str(exc))
            return
        if not self._cancelled:
            self.saved.emit(self.path, count)


class PlaylistLoadWorker(DaemonWorker):
    loaded = pyqtSignal(str, list, int)   # (file, entries, skipped)
    failed = pyqtSignal(str, str)

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.path = path

    def run(self):
        try:
            entries, skipped = load_playlist(self.path)
        except Exception as exc:
            if not self._cancelled:
                self.failed.emit(self.path, str(exc))
            return
        if not self._cancelled:
            self.loaded.emit(self.path, entries, skipped)
