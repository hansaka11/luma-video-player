"""Small helpers: file types, time formatting, folder scanning and the base class of the background workers."""

import os
import re
import sys
import threading

from PyQt5.QtCore import QObject, pyqtSignal

VIDEO_EXTS = (
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".webm", ".flv", ".mpg", ".mpeg", ".ts",
    ".m2ts", ".3gp", ".ogv",
)
AUDIO_EXTS = (
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a", ".opus", ".wma", ".alac", ".aiff",
    ".oga", ".mka", ".ac3", ".dts",
)
MEDIA_EXTS = VIDEO_EXTS + AUDIO_EXTS
SUB_EXTS = (".srt", ".vtt", ".ass", ".ssa")


def format_time(milliseconds):
    """65000 -> '01:05', 3725000 -> '01:02:05'."""
    total_seconds = max(0, int(milliseconds) // 1000)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return "%02d:%02d:%02d" % (hours, minutes, seconds)
    return "%02d:%02d" % (minutes, seconds)


def natural_key(text):
    """Sort key that puts 'Episode 2' before 'Episode 10' (plain string order would not)."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text.lower())]


def collect_videos(paths):
    """Expand files and folders (recursively) into a naturally sorted list of video and audio paths.
    Hidden files and folders (such as the '._name.mp4' leftovers macOS makes) are skipped."""
    found = []
    for path in paths:
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted((d for d in dirs if not d.startswith(".")), key=natural_key)
                found += [
                    os.path.join(root, f)
                    for f in sorted(files, key=natural_key)
                    if f.lower().endswith(MEDIA_EXTS) and not f.startswith(".")
                ]
        elif os.path.isfile(path) and path.lower().endswith(MEDIA_EXTS):
            found.append(path)
    return found


collect_media = collect_videos


def display_name(path):
    """Name to show for a path or stream URL (streams resolve through the title registry)."""
    from .streams import display_title   # local import: streams imports Qt, util must not

    return display_title(path)


def keep_awake(on):
    """Ask Windows not to sleep or blank the screen while media plays (does nothing elsewhere)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        continuous, system_required, display_required = 0x80000000, 0x00000001, 0x00000002
        flags = continuous | ((system_required | display_required) if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


_LIVE = set()   # a running worker stays referenced until its thread has finished


class DaemonWorker(QObject):
    """A background job on a daemon thread that offers the part of the QThread API the player uses
    (`start()`, `isRunning()`) plus `cancel()`.

    A QThread that is still busy when the application quits can abort the process ('QThread:
    Destroyed while thread is still running'). A daemon thread is simply dropped, so closing the
    player never waits for the network. Subclasses implement `run()` and report through signals,
    which arrive on the GUI thread; a cancelled worker should stay silent."""

    done = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancelled = False
        self._thread = None

    def start(self):
        _LIVE.add(self)
        self.done.connect(self.deleteLater)      # queued: the QObject goes away on the GUI thread
        self._thread = threading.Thread(target=self._main, name=type(self).__name__, daemon=True)
        self._thread.start()

    def _main(self):
        try:
            self.run()
        except Exception:
            pass   # a worker that outlives its dialog must not take a traceback down with it
        finally:
            try:
                self.done.emit()
            except RuntimeError:
                pass   # the dialog (and with it this object) is already gone
            _LIVE.discard(self)

    def isRunning(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def cancel(self):
        self._cancelled = True

    @property
    def cancelled(self):
        return self._cancelled

    def run(self):
        raise NotImplementedError
