"""One-click YouTube offline save: MP3 to Music/Luma Downloads, MP4 to Videos/Luma Downloads.

DownloadManager runs one yt-dlp download at a time on a daemon thread (others wait in a queue)
and reports progress as Qt signals. FFmpeg is looked for next to Luma, on PATH and in the
imageio-ffmpeg package; with it MP3s are converted (192 kbit/s) and MP4s get the best video
and audio merged. Without it Luma still saves something playable and says what it did: the
best audio as M4A / WebM, or the best single-file MP4.
"""

import collections
import os
import shutil
import sys
import threading

from PyQt5.QtCore import QObject, QStandardPaths, pyqtSignal

FOLDER = "Luma Downloads"


def find_ffmpeg():
    """Path to ffmpeg(.exe), or "" (bundled next to Luma first, then PATH, then imageio-ffmpeg)."""
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    folders = [here, os.path.join(here, "ffmpeg"), os.path.join(here, "bin"), os.path.dirname(here)]
    if getattr(sys, "_MEIPASS", ""):
        folders.insert(1, sys._MEIPASS)     # bundled inside a one-file PyInstaller build
    for folder in folders:
        for name in ("ffmpeg.exe", "ffmpeg"):
            cand = os.path.join(folder, name)
            if os.path.isfile(cand):
                return cand
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return ""


def target_folder(kind):
    base = QStandardPaths.writableLocation(QStandardPaths.MusicLocation if kind == "mp3" else QStandardPaths.MoviesLocation)
    if not base:
        base = os.path.join(os.path.expanduser("~"), "Music" if kind == "mp3" else "Videos")
    path = os.path.join(base, FOLDER)
    os.makedirs(path, exist_ok=True)
    return path


def ydl_options(kind, folder, ffmpeg, hook):
    """yt-dlp options for one save (pure: easy to test)."""
    opts = {
        "outtmpl": os.path.join(folder, "%(title).180B [%(id)s].%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "restrictfilenames": False,
        "windowsfilenames": True,
        "progress_hooks": [hook],
        "retries": 3,
        "fragment_retries": 3,
        "overwrites": False,
    }
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    if kind == "mp3":
        if ffmpeg:
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"},
                                      {"key": "FFmpegMetadata"}]
        else:
            opts["format"] = "bestaudio[ext=m4a]/bestaudio"
    else:
        if ffmpeg:
            opts["format"] = "bv*[ext=mp4][height<=1080]+ba[ext=m4a]/b[ext=mp4][height<=1080]/bv*[height<=1080]+ba/b"
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = "b[ext=mp4]/b"
    return opts


class DownloadManager(QObject):
    progress = pyqtSignal(str, str, float, str)   # (url, kind, percent 0..100, detail text)
    finished = pyqtSignal(str, str, str, str)     # (url, kind, file path, note)
    failed = pyqtSignal(str, str, str)            # (url, kind, error)
    queued = pyqtSignal(str, str, int)            # (url, kind, place in the queue)

    def __init__(self, parent=None, yt_dlp_module=None):
        super().__init__(parent)
        self._ydl_mod = yt_dlp_module
        self._jobs = collections.deque()
        self._lock = threading.Lock()
        self._thread = None
        self._cancel = False
        self.active = None                         # (url, kind, title) now downloading

    def busy_with(self, url, kind):
        if self.active and self.active[0] == url and self.active[1] == kind:
            return True
        return any(j[0] == url and j[1] == kind for j in self._jobs)

    def save(self, url, kind, title=""):
        kind = "mp3" if kind == "mp3" else "mp4"
        with self._lock:
            if self.busy_with(url, kind):
                return False
            self._jobs.append((url, kind, title))
            place = len(self._jobs) - (0 if self.active is None else -1)
        if self._thread is None or not self._thread.is_alive():
            self._cancel = False
            self._thread = threading.Thread(target=self._run, name="luma-download", daemon=True)
            self._thread.start()
        else:
            self.queued.emit(url, kind, place)
        return True

    def shutdown(self):
        self._cancel = True
        with self._lock:
            self._jobs.clear()

    def _module(self):
        if self._ydl_mod is not None:
            return self._ydl_mod
        import yt_dlp
        return yt_dlp

    def _run(self):
        while not self._cancel:
            with self._lock:
                if not self._jobs:
                    self.active = None
                    return
                url, kind, title = self._jobs.popleft()
                self.active = (url, kind, title)
            self._download(url, kind, title)
        self.active = None

    def _download(self, url, kind, title):
        ffmpeg = find_ffmpeg()
        state = {"file": ""}

        def hook(d):
            if self._cancel:
                raise RuntimeError("cancelled")
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                pct = (100.0 * done / total) if total else 0.0
                speed = d.get("speed") or 0
                detail = "%.0f%%" % pct
                if speed:
                    detail += "  ·  %.1f MB/s" % (speed / 1048576.0)
                self.progress.emit(url, kind, pct, detail)
            elif status == "finished":
                state["file"] = d.get("filename") or d.get("info_dict", {}).get("_filename", "")
                self.progress.emit(url, kind, 100.0, "converting…" if ffmpeg else "finishing…")

        try:
            folder = target_folder(kind)
            ydl_mod = self._module()
            opts = ydl_options(kind, folder, ffmpeg, hook)
            with ydl_mod.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                path = state["file"]
                try:
                    path = ydl.prepare_filename(info) if info else path
                except Exception:
                    pass
            if kind == "mp3" and ffmpeg:
                path = os.path.splitext(path)[0] + ".mp3"
            note = ""
            if not ffmpeg:
                note = "no FFmpeg found: saved as %s" % (os.path.splitext(path)[1].lstrip(".").upper() or "original format")
            self.finished.emit(url, kind, path, note)
        except Exception as exc:
            if not self._cancel:
                self.failed.emit(url, kind, str(exc)[:200])
