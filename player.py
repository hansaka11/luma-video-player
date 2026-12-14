"""Luma Player: start it with `python player.py` (optionally followed by video files or folders).

Single-instance mode: if Luma is already running, the files given here (Explorer double-click,
`LumaPlayer.exe <file>`, "Open with") are handed to the running window, which plays them and
comes to the front; this process then exits without opening a window of its own.

Hardened for any Windows PC (no Python, no runtimes, old GPUs, Unicode user folders):

  * DLLs: the app folder and the PyInstaller bundle are on the DLL search path and PATH before
    PyQt5, luma or mpv is imported, so libmpv-2.dll, ffmpeg.exe and their dependencies load from
    Luma's own folder (luma.window then preloads libmpv by full path, and falls back to Windows'
    own media engine if it still cannot start)
  * no console: a windowed .exe has no stdout / stderr; they are pointed at nul, so a stray print
    or warning can never crash it
  * crashes: every unexpected error is written to %LOCALAPPDATA%\\LumaPlayer\\crash.log and shown
    as a short, friendly dialog (Continue / Open log folder / Quit) instead of a Python traceback;
    hard crashes inside DLLs are recorded too (faulthandler)
  * settings: `--reset-settings` starts from defaults (the old settings are backed up first); two
    start-ups in a row that never finished, or a window that cannot be built with the saved
    settings, reset them automatically, so a damaged setting can never cause a crash loop
"""

import os
import sys


# ---------------------------------------------------------------- before anything else is imported
def _app_dirs():
    """(the folder LumaPlayer.exe / player.py is in, the PyInstaller bundle folder)."""
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        app_dir = os.path.dirname(os.path.abspath(__file__))
    internal_dir = os.path.abspath(getattr(sys, "_MEIPASS", "") or app_dir)
    return app_dir, internal_dir


APP_DIR, INTERNAL_DIR = _app_dirs()
_DLL_DIR_HANDLES = []          # os.add_dll_directory() handles, kept alive for the whole run


def _register_dll_dirs():
    """libmpv-2.dll, ffmpeg.exe and whatever they load come from Luma's own folders on every PC:
    both folders go on the DLL search path (Python 3.8+ no longer uses PATH for that) and at the
    front of PATH (python-mpv and child processes look there). Unicode and spaces are fine: these
    are wide-character Windows calls."""
    path_parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    known = {os.path.normcase(p) for p in path_parts}
    front = []
    for folder in (INTERNAL_DIR, APP_DIR):
        if not os.path.isdir(folder):
            continue
        if os.path.normcase(folder) not in known and folder not in front:
            front.append(folder)
        if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(folder))
            except OSError:
                pass
    os.environ["PATH"] = os.pathsep.join(front + path_parts)


def _fix_std_streams():
    """A windowed .exe has sys.stdout / sys.stderr = None: the first print() or warning anywhere
    (yt-dlp, a library) would raise. Point them at nul; where they exist, make them UTF-8."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def user_data_dir():
    """%LOCALAPPDATA%\\LumaPlayer (crash.log, settings backups, yt-dlp's cache), created on
    demand; the temp folder if that is not writable (locked-down PCs)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    else:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    for folder in (os.path.join(base, "LumaPlayer"), os.path.join(_temp_dir(), "LumaPlayer")):
        try:
            os.makedirs(folder, exist_ok=True)
            probe = os.path.join(folder, ".write-test")
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("ok")
            os.remove(probe)
            return folder
        except OSError:
            continue
    return _temp_dir()


def _temp_dir():
    import tempfile
    return tempfile.gettempdir()


def _prepare_environment():
    """UTF-8 for child processes, and yt-dlp's cache in Luma's own folder (yt-dlp honours
    XDG_CACHE_HOME on Windows too), so a Unicode user name or a read-only home never breaks it."""
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    os.environ.setdefault("XDG_CACHE_HOME", os.path.join(DATA_DIR, "cache"))
    if not getattr(sys, "frozen", False) and APP_DIR not in sys.path:
        sys.path.insert(0, APP_DIR)


_register_dll_dirs()
_fix_std_streams()
DATA_DIR = user_data_dir()
CRASH_LOG = os.path.join(DATA_DIR, "crash.log")
_prepare_environment()

import faulthandler  # noqa: E402  (after the environment is ready)
import json  # noqa: E402
import logging  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402

log = logging.getLogger("luma")
SETTINGS_APP = "Player"         # QSettings(ORG_NAME, "Player"), as luma.window uses it
STARTUP_KEY = "startup/unfinished"
MAX_LOG_BYTES = 1024 * 1024


# ---------------------------------------------------------------- the crash log
_fault_file = None


def _setup_logging():
    """Warnings and errors go to crash.log (UTF-8). A log over 1 MB is moved to crash.old.log
    first, so the file never grows without end."""
    global _fault_file
    try:
        if os.path.getsize(CRASH_LOG) > MAX_LOG_BYTES:
            os.replace(CRASH_LOG, os.path.join(DATA_DIR, "crash.old.log"))
    except OSError:
        pass
    handler = logging.FileHandler(CRASH_LOG, encoding="utf-8", delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-8s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    try:
        # crashes inside a DLL (a driver, libmpv) never reach Python: faulthandler still writes
        # the Python side of the stack into the same file
        _fault_file = open(CRASH_LOG, "a", encoding="utf-8")
        faulthandler.enable(file=_fault_file, all_threads=True)
    except (OSError, RuntimeError, ValueError):
        _fault_file = None


def _environment_summary():
    parts = ["Luma Player", "Python %s" % sys.version.split()[0], sys.platform,
             "frozen" if getattr(sys, "frozen", False) else "source"]
    try:
        from luma import __version__
        parts.insert(1, __version__)
    except Exception:
        pass
    try:
        from PyQt5.QtCore import PYQT_VERSION_STR, QT_VERSION_STR
        parts.append("Qt %s / PyQt %s" % (QT_VERSION_STR, PYQT_VERSION_STR))
    except Exception:
        pass
    return " · ".join(parts)


class CrashReporter:
    """sys.excepthook / threading.excepthook: every unexpected error is logged with its full
    traceback; on the GUI thread a friendly dialog offers Continue, Open log folder or Quit.

    With a custom excepthook PyQt5 does not abort on an error inside a slot, so after Continue the
    player simply carries on. The same error is not shown twice within a minute, a dialog never
    opens over another one, and after three dialogs further errors are only logged."""

    MAX_DIALOGS = 3
    REPEAT_S = 60.0

    def __init__(self):
        self._showing = False
        self._shown = 0
        self._recent = {}
        self._app = None

    def install(self):
        sys.excepthook = self.hook
        threading.excepthook = self.thread_hook

    def app_ready(self, app):
        self._app = app
        try:
            from PyQt5.QtCore import QtMsgType, qInstallMessageHandler

            def qt_messages(kind, _context, message):
                if kind in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
                    log.error("Qt: %s", message)
            qInstallMessageHandler(qt_messages)
        except Exception:
            pass

    @staticmethod
    def _record(exc_type, exc, tb, where="main thread"):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        log.critical("unexpected error (%s) · %s\n%s", where, _environment_summary(), text)
        return text

    def thread_hook(self, args):
        if args.exc_type is SystemExit:
            return
        name = getattr(args.thread, "name", "thread")
        self._record(args.exc_type, args.exc_value, args.exc_traceback, "thread %s" % name)

    def hook(self, exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        try:
            text = self._record(exc_type, exc, tb)
        except Exception:
            text = "%s: %s" % (exc_type.__name__, exc)
        last = traceback.extract_tb(tb)[-1] if tb else None
        key = (exc_type.__name__, getattr(last, "filename", ""), getattr(last, "lineno", 0))
        now = time.monotonic()
        if now - self._recent.get(key, -1e9) < self.REPEAT_S or self._shown >= self.MAX_DIALOGS or self._showing:
            return
        self._recent[key] = now
        self._shown += 1
        self.show_problem("Luma Player ran into an unexpected problem.",
                          "Playback usually carries on. The details were saved for troubleshooting.", text)

    def show_problem(self, headline, advice, details="", fatal=False):
        """The friendly dialog (Qt when it is running, else a plain Windows message box)."""
        self._showing = True
        try:
            if self._app is not None and threading.current_thread() is threading.main_thread():
                self._qt_dialog(headline, advice, details, fatal)
            else:
                native_message("%s\n\n%s\n\nDetails: %s" % (headline, advice, CRASH_LOG))
        except Exception:
            native_message("%s\n\nDetails: %s" % (headline, CRASH_LOG))
        finally:
            self._showing = False

    def _qt_dialog(self, headline, advice, details, fatal):
        from PyQt5.QtCore import Qt, QUrl
        from PyQt5.QtGui import QDesktopServices
        from PyQt5.QtWidgets import QApplication, QMessageBox

        box = QMessageBox(QMessageBox.Critical if fatal else QMessageBox.Warning, "Luma Player", headline)
        box.setInformativeText("%s\n\nLog file:\n%s" % (advice, CRASH_LOG))
        if details:
            box.setDetailedText(details)
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        go_on = None if fatal else box.addButton("Continue", QMessageBox.AcceptRole)
        open_logs = box.addButton("Open log folder", QMessageBox.ActionRole)
        quit_button = box.addButton("Close" if fatal else "Quit Luma Player", QMessageBox.RejectRole)
        box.setDefaultButton(go_on or quit_button)
        box.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is open_logs:
            QDesktopServices.openUrl(QUrl.fromLocalFile(DATA_DIR))
        elif clicked is quit_button and not fatal:
            QApplication.quit()


def native_message(text, title="Luma Player"):
    """A message box that needs no Qt (Qt itself may be what failed to load)."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, str(text), str(title), 0x10 | 0x10000)   # error icon, foreground
            return
        except Exception:
            pass
    try:
        sys.stderr.write("%s: %s\n" % (title, text))
    except Exception:
        pass


REPORTER = CrashReporter()


# ---------------------------------------------------------------- settings: reset, backup, crash loops
def _settings():
    from PyQt5.QtCore import QSettings

    from luma import ORG_NAME
    return QSettings(ORG_NAME, SETTINGS_APP)


def backup_and_reset_settings(reason):
    """Save every setting to settings-backup-<time>.json in the log folder, then clear them all.
    Returns the backup's path ("" if nothing was saved)."""
    store = _settings()
    backup = ""
    try:
        data = {}
        for key in store.allKeys():
            value = store.value(key)
            data[key] = value if isinstance(value, (str, int, float, bool, type(None))) else str(value)
        if data:
            backup = os.path.join(DATA_DIR, "settings-backup-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
            with open(backup, "w", encoding="utf-8") as handle:
                json.dump({"reason": reason, "settings": data}, handle, indent=1, ensure_ascii=False)
    except Exception:
        log.exception("could not back up the settings")
        backup = ""
    store.clear()
    store.sync()
    log.warning("settings reset (%s); backup: %s", reason, backup or "none")
    return backup


def begin_startup():
    """Count a start-up that has begun. If the last two never finished (the window crashed while
    opening), the saved settings are the likely cause: back them up and start from defaults.
    Returns a notice for the user, or ""."""
    store = _settings()
    notice = ""
    try:
        unfinished = int(store.value(STARTUP_KEY, 0) or 0)
    except (TypeError, ValueError):
        unfinished = 0
    if store.status() != store.NoError:
        backup_and_reset_settings("the settings could not be read")
        notice = "Your settings could not be read, so Luma started with its defaults"
        store = _settings()
        unfinished = 0
    elif unfinished >= 2:
        backup_and_reset_settings("the last %d start-ups did not finish" % unfinished)
        notice = "Luma didn't start properly last time, so it reset its settings"
        store = _settings()
        unfinished = 0
    store.setValue(STARTUP_KEY, unfinished + 1)
    store.sync()
    return notice


def finish_startup():
    store = _settings()
    store.setValue(STARTUP_KEY, 0)
    store.sync()


def build_player(VideoPlayer):
    """The main window. If it cannot be built with the saved settings, they are backed up and
    cleared and it is built once more; None if even that fails."""
    try:
        return VideoPlayer(), ""
    except Exception:
        log.exception("the window could not start with the saved settings")
    backup_and_reset_settings("the window could not start with them")
    try:
        return VideoPlayer(), "Luma couldn't start with your saved settings, so it reset them"
    except Exception:
        log.exception("the window could not start with default settings either")
        return None, ""


def _take_flag(args, *names):
    found = any(arg.lower() in names for arg in args)
    return found, [arg for arg in args if arg.lower() not in names]


# ---------------------------------------------------------------- start
def main():
    _setup_logging()
    REPORTER.install()

    reset, rest = _take_flag(sys.argv[1:], "--reset-settings", "/reset-settings")

    # only light modules before we know whether a Luma is already running: handing files over
    # must be quick, and must never flash a second window. create_application() turns on High-DPI
    # scaling (AA_EnableHighDpiScaling, AA_UseHighDpiPixmaps, PassThrough rounding) before the
    # QApplication exists, so 125 % / 150 % screens render crisp, unclipped controls.
    from luma.instance import SingleInstance, create_application, outgoing_paths

    app, argv = create_application([sys.argv[0]] + rest)
    REPORTER.app_ready(app)
    paths = outgoing_paths(argv[1:])

    instance = SingleInstance()
    if reset:
        if instance.send([]):          # a Luma is running: its settings live in that process
            REPORTER.show_problem("Luma Player is already running.",
                                  "Close it first, then start it again with --reset-settings.", fatal=True)
            return 1
        backup_and_reset_settings("requested with --reset-settings")
    if not instance.claim(paths):
        return 0                    # the running Luma has the files and is coming to the front

    notice = begin_startup()

    from PyQt5.QtCore import QTimer

    from luma.icons import make_app_icon
    from luma.window import VideoPlayer

    app.setWindowIcon(make_app_icon())
    player, rebuilt = build_player(VideoPlayer)
    if player is None:
        REPORTER.show_problem("Luma Player could not start.",
                              "Reinstalling Luma Player usually fixes this. The details were saved.",
                              _tail(CRASH_LOG), fatal=True)
        instance.close()
        return 1
    notice = rebuilt or notice or ("Settings were reset to their defaults" if reset else "")

    instance.received.connect(player.open_from_instance)
    player.show()
    if paths:
        player.open_from_instance(paths)     # files (or a link) given to this first launch
    if notice:
        QTimer.singleShot(1200, lambda: player.toast(notice))
    # the start-up counts as finished once the window has run for a few seconds (or was closed)
    QTimer.singleShot(4000, finish_startup)
    app.aboutToQuit.connect(finish_startup)
    code = app.exec_()
    instance.close()
    return code


def _tail(path, lines=60):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return "".join(handle.readlines()[-lines:])
    except OSError:
        return ""


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:                      # even PyQt5 failing to import ends in a readable box
        REPORTER.hook(*sys.exc_info())
        sys.exit(1)
