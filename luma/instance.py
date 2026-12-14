"""Start-up: the QApplication, and single-instance mode.

Opening a file in Explorer while Luma is running (or running `LumaPlayer.exe <file>` again) does
not start a second player. The new process hands its files to the running one over a local socket
(QLocalServer / QLocalSocket: a named pipe on Windows) and quits before it builds any window:

    second process                              running Luma (primary)
    --------------                              ----------------------
    connect to the server (250 ms)    ------>   accepts the connection
    {"paths": [...]}\\n  (UTF-8 JSON)  ------>   received(paths): open and play them, then come to
    AllowSetForegroundWindow, exit 0            the front (out of the tray / minimised state too)

Nothing heavy is imported here (no mpv, no player window), so handing the files over is quick.

Several files opened together from Explorer start several processes at the same moment. A lock
file decides which of them becomes the primary; the others wait for its server and hand their
files to it, so the playlist still ends up in one window.
"""

import hashlib
import json
import os
import sys
import time

from PyQt5.QtCore import QDir, QLockFile, QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtWidgets import QApplication

from . import APP_NAME, ORG_NAME

SOCKET_KEY = "LumaPlayer_SingleInstance_v1"
CONNECT_MS = 250            # how long a new process looks for a running Luma
STARTUP_WAIT_S = 4.0        # how long it waits for a primary that is starting up right now
WRITE_MS = 1500
CLIENT_TIMEOUT_MS = 3000    # a client that connects and says nothing is dropped after this
MAX_MESSAGE = 1 << 20       # 1 MB of paths is plenty


def create_application(argv):
    """The QApplication with the attributes the player needs (set before it exists).
    Cheap: it creates no window. Returns (app, argv) with Qt's own options removed from argv."""
    # libmpv needs one native child window (the video surface). Without this flag Qt would turn
    # that surface's siblings native as well, creating extra HWNDs during start-up.
    QApplication.setAttribute(Qt.AA_DontCreateNativeWidgetSiblings, True)
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except (AttributeError, TypeError):
        pass
    argv = list(argv)
    app = QApplication(argv)            # PyQt removes the options Qt understood from `argv`
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(ORG_NAME)
    app.setStyle("Fusion")
    return app, argv


def socket_name(key=SOCKET_KEY):
    """The server name, one per signed-in user: Windows pipe names are machine-wide, and two
    people signed in at once must each keep their own player."""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if not user:
        return key
    return "%s_%s" % (key, hashlib.sha1(user.encode("utf-8", "replace")).hexdigest()[:10])


def outgoing_paths(args):
    """Command-line arguments -> what to hand over: absolute paths (the running player has its own
    working folder). Empty strings and options are dropped; web addresses are passed unchanged."""
    out = []
    for arg in args:
        arg = str(arg or "").strip().strip('"')
        if not arg or arg.startswith("-"):
            continue
        if arg.lower().startswith(("http://", "https://")):
            out.append(arg)
        else:
            out.append(os.path.abspath(arg))
    return out


def encode_message(paths):
    return (json.dumps({"paths": list(paths)}, ensure_ascii=False) + "\n").encode("utf-8")


def decode_message(data):
    """Bytes from a client -> list of paths (an empty list just brings the player forward)."""
    line = bytes(data).split(b"\n", 1)[0].strip()
    if not line:
        return []
    try:
        message = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return []
    paths = message.get("paths") if isinstance(message, dict) else None
    if not isinstance(paths, list):
        return []
    return [p for p in paths if isinstance(p, str) and p.strip()]


def _allow_foreground():
    """Windows only lets the process the user just started take the foreground. Hand that right
    to the running player, so its window really comes to the front instead of only flashing."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(-1)      # ASFW_ANY
    except Exception:
        pass


class SingleInstance(QObject):
    """claim(paths): True when this process is the primary (it now listens and should build the
    player); False when a running Luma took the paths (this process should exit at once).

    received(list) fires in the primary each time another launch hands over its paths."""

    received = pyqtSignal(list)

    def __init__(self, key=None, parent=None):
        super().__init__(parent)
        self.name = socket_name(key or SOCKET_KEY)
        self._lock = QLockFile(os.path.join(QDir.tempPath(), self.name + ".lock"))
        self._lock.setStaleLockTime(0)  # a living holder is never "stale"; a crashed one is detected by its PID
        self._server = None
        self._pending = {}              # id(socket) -> (socket, bytearray)
        self.primary = False

    # ------------------------------------------------------------ the second process
    def send(self, paths, timeout_ms=CONNECT_MS):
        """Hand `paths` to a running Luma. True if it got them."""
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        if not sock.waitForConnected(timeout_ms):
            sock.abort()
            return False
        _allow_foreground()
        sock.write(encode_message(paths))
        sent = sock.waitForBytesWritten(WRITE_MS) or sock.bytesToWrite() == 0
        sock.disconnectFromServer()
        if sock.state() != QLocalSocket.UnconnectedState:
            sock.waitForDisconnected(500)
        return sent

    def claim(self, paths):
        """Become the primary, or hand `paths` over to the one already running."""
        if self.send(paths):
            return False
        if not self._lock.tryLock(0):
            # another Luma is starting right now (several files opened together): wait for its
            # server and give it our files, so they all land in one window
            deadline = time.monotonic() + STARTUP_WAIT_S
            while time.monotonic() < deadline:
                if self.send(paths, CONNECT_MS):
                    return False
                time.sleep(0.05)
                if self._lock.tryLock(0):        # it gave up (crashed): take over
                    break
            else:
                return True                      # unreachable: run on our own rather than not at all
        self._listen()
        return True

    # ------------------------------------------------------------ the primary
    def _listen(self):
        QLocalServer.removeServer(self.name)     # a socket left behind by a crash
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.UserAccessOption)
        if not server.listen(self.name):
            return                               # the player still works, just not as a single instance
        server.newConnection.connect(self._accept)
        self._server = server
        self.primary = True

    def listening(self):
        return self._server is not None and self._server.isListening()

    def _accept(self):
        while self._server is not None and self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if sock is None:
                break
            key = id(sock)
            self._pending[key] = (sock, bytearray())
            sock.readyRead.connect(lambda k=key: self._read(k))
            sock.disconnected.connect(lambda k=key: self._finish(k))
            QTimer.singleShot(CLIENT_TIMEOUT_MS, lambda k=key: self._finish(k, timed_out=True))
            if sock.bytesAvailable():
                self._read(key)

    def _read(self, key):
        entry = self._pending.get(key)
        if entry is None:
            return
        sock, buffer = entry
        try:
            buffer += bytes(sock.readAll())
        except RuntimeError:
            self._pending.pop(key, None)
            return
        if b"\n" in buffer or len(buffer) > MAX_MESSAGE:
            self._finish(key)

    def _finish(self, key, timed_out=False):
        entry = self._pending.pop(key, None)
        if entry is None:
            return
        sock, buffer = entry
        try:
            buffer += bytes(sock.readAll())
            sock.disconnectFromServer()
            sock.deleteLater()
        except RuntimeError:
            pass
        if timed_out and not buffer:
            return                               # a stray connection that never spoke
        self.received.emit(decode_message(buffer))

    def close(self):
        if self._server is not None:
            self._server.close()
            self._server = None
        if self._lock.isLocked():
            self._lock.unlock()
        self.primary = False
