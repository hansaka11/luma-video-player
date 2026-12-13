"""Clean display titles for network streams (YouTube watch pages and their resolved CDN URLs).

yt-dlp turns a YouTube page into one or two raw `googlevideo.com/videoplayback?...` URLs. Those
are what mpv actually opens, so anything that derives a name from the URL (mpv's media-title,
os.path.basename, QUrl.fileName) shows a query string such as `videoplayback?expire=...&rqh=1`.

This module keeps one registry that maps every URL belonging to a stream - the watch URL, short
youtu.be / music.youtube.com / shorts forms, and the resolved CDN URLs - to the title yt-dlp
reported. `display_title()` is the single place the interface asks for a name:

  * a stream URL      -> its registered title, else the caller's fallback, else a neutral label
  * a local file path -> its file name

It never calls os.path.basename() or QUrl.fileName() on an http(s) URL.

The registry is filled from background threads (search, URL lookup, stream resolution). It is a
QObject living in the GUI thread, so its `changed` signal reaches the interface as a queued call.
"""

import os
import re
import threading
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit

from PyQt5.QtCore import QObject, pyqtSignal

# titles that only stand in for a real one (never stored, never preferred over a real title)
PLACEHOLDER_TITLES = {
    "", "youtube stream", "youtube video", "untitled video", "untitled", "stream", "youtube",
}

_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_QUERY_JUNK = re.compile(r"[?&][a-z0-9_]{2,}=", re.IGNORECASE)


def is_stream_url(text):
    return str(text or "").strip().lower().startswith(("http://", "https://"))


def youtube_id(url):
    """The 11-character video id of any common YouTube URL form, or "" if there is none."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path or ""
    vid = ""
    if host == "youtu.be":
        vid = path.strip("/").split("/")[0]
    elif host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
        if path == "/watch":
            vid = (parse_qs(parts.query).get("v") or [""])[0]
        else:
            for prefix in ("/shorts/", "/embed/", "/live/", "/v/"):
                if path.startswith(prefix):
                    vid = path[len(prefix):].split("/")[0]
                    break
    return vid if _YT_ID.match(vid or "") else ""


def youtube_playlist_id(url):
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if "youtube.com" not in host:
        return ""
    return (parse_qs(parts.query).get("list") or [""])[0]


def is_youtube_playlist_url(url):
    """True for a pure playlist link (playlist?list=...). A watch URL that also carries &list= is
    treated as the single video it points at, the same way the player resolves it."""
    return bool(youtube_playlist_id(url)) and not youtube_id(url)


def is_cdn_url(url):
    host = (urlsplit(str(url or "")).hostname or "").lower() if is_stream_url(url) else ""
    return host.endswith("googlevideo.com") or "videoplayback" in str(url or "")


def looks_like_url_junk(title):
    """True for 'titles' that are really a URL or a CDN file name with its query string."""
    t = str(title or "").strip()
    if not t:
        return True
    low = t.lower()
    if low.startswith(("http://", "https://", "www.")):
        return True
    if "videoplayback" in low or "googlevideo" in low:
        return True
    if low.startswith("watch?") or low.startswith("playlist?"):
        return True
    # e.g. "webm&rqh=1&gir=yes&clen=5291307&dur=..." (two or more key=value pairs)
    if len(_QUERY_JUNK.findall(t)) >= 2 or (t.count("&") >= 2 and t.count("=") >= 2 and " " not in t):
        return True
    return False


def is_real_title(title):
    t = str(title or "").strip()
    return bool(t) and t.lower() not in PLACEHOLDER_TITLES and not looks_like_url_junk(t)


def _key(url):
    """Registry key: every form of one YouTube video shares 'yt:<id>'; other URLs are keyed as
    given (without a #fragment)."""
    url = str(url or "").strip()
    if not url:
        return ""
    vid = youtube_id(url)
    if vid:
        return "yt:" + vid
    pid = youtube_playlist_id(url)
    if pid and is_youtube_playlist_url(url):
        return "ytpl:" + pid
    return url.split("#", 1)[0]


def host_label(url):
    """A short neutral name for a stream nobody has titled yet (never a file name)."""
    if youtube_id(url) or is_cdn_url(url):
        return "YouTube stream"
    if is_youtube_playlist_url(url):
        return "YouTube playlist"
    host = (urlsplit(str(url or "")).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host or "Network stream"


class StreamTitleRegistry(QObject):
    """URL -> clean title, shared by every part of the player. Thread-safe."""

    changed = pyqtSignal()   # one or more titles were added or improved

    LIMIT = 4000   # CDN URLs are long and one per play; the oldest entries are dropped first

    def __init__(self, parent=None):
        super().__init__(parent)
        self._titles = OrderedDict()
        self._lock = threading.Lock()

    def register(self, title, *urls):
        """Map each of `urls` to `title`. Placeholders and URL-looking titles are ignored."""
        return self.register_many([(title, urls)])

    def register_many(self, pairs):
        """pairs: iterable of (title, iterable of urls). Emits `changed` once if anything changed."""
        dirty = False
        with self._lock:
            for title, urls in pairs:
                if not is_real_title(title):
                    continue
                title = str(title).strip()
                for url in urls or ():
                    key = _key(url)
                    if not key:
                        continue
                    if self._titles.get(key) != title:
                        self._titles[key] = title
                        dirty = True
                    self._titles.move_to_end(key)
            while len(self._titles) > self.LIMIT:
                self._titles.popitem(last=False)
        if dirty:
            self.changed.emit()
        return dirty

    def title_for(self, url):
        key = _key(url)
        if not key:
            return ""
        with self._lock:
            return self._titles.get(key, "")

    def get(self, url, default=""):
        return self.title_for(url) or default

    def __contains__(self, url):
        return bool(self.title_for(url))

    def __len__(self):
        with self._lock:
            return len(self._titles)


_REGISTRY = None
_REGISTRY_LOCK = threading.Lock()


def stream_titles():
    """The process-wide registry (created on first use, in the thread that first asks - the GUI
    thread, since the main window asks for it while it is being built)."""
    global _REGISTRY
    if _REGISTRY is None:
        with _REGISTRY_LOCK:
            if _REGISTRY is None:
                _REGISTRY = StreamTitleRegistry()
    return _REGISTRY


def display_title(path_or_url, fallback=None):
    """The name to show for a playlist entry, the header, the window title, the visualizer ...

    Streams: registered title, else `fallback` (if it is a real title), else a neutral label.
    Local files: the file name."""
    value = str(path_or_url or "").strip()
    if not value:
        return fallback if is_real_title(fallback) else ""
    if is_stream_url(value):
        title = stream_titles().title_for(value)
        if title:
            return title
        if is_real_title(fallback):
            return str(fallback).strip()
        return host_label(value)
    return os.path.basename(value) or (str(fallback).strip() if fallback else value)


def chapters_from_info(info):
    """yt-dlp chapters -> [(start_ms, end_ms, title), ...] (empty when the video has none)."""
    out = []
    for chapter in (info or {}).get("chapters") or []:
        try:
            start = int(float(chapter.get("start_time") or 0) * 1000)
            end = int(float(chapter.get("end_time") or 0) * 1000)
        except (TypeError, ValueError, AttributeError):
            continue
        title = str(chapter.get("title") or "").strip() or "Chapter %d" % (len(out) + 1)
        out.append((start, max(start, end), title))
    out.sort(key=lambda c: c[0])
    return out


def chapters_from_mpv(chapter_list, duration_ms):
    """mpv's chapter-list ([{"title", "time"}, ...] in seconds) -> the same shape as above."""
    starts = []
    for index, chapter in enumerate(chapter_list or []):
        try:
            start = int(float(chapter.get("time") or 0) * 1000)
        except (TypeError, ValueError, AttributeError):
            continue
        starts.append((start, str(chapter.get("title") or "").strip() or "Chapter %d" % (index + 1)))
    starts.sort()
    out = []
    for i, (start, title) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else max(start, int(duration_ms or 0))
        out.append((start, end, title))
    return out


def chapter_at(chapters, ms):
    """Title of the chapter that contains `ms`, or ""."""
    title = ""
    for start, _end, name in chapters or ():
        if start <= ms:
            title = name
        else:
            break
    return title
