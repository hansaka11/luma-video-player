"""A frameless main window that still behaves like a native Windows window.

The window has Qt.FramelessWindowHint, but on Windows it keeps the native styles that make a
window feel right: WS_THICKFRAME (Win + arrow snapping, Aero Snap when dragged to an edge),
WS_CAPTION / WS_SYSMENU / min-max boxes (the taskbar button minimises and restores it, the
minimise / maximise animations play, Alt+Space opens the system menu). The visible frame is
removed in nativeEvent:

  WM_NCCALCSIZE  - the whole window is client area (when maximised, inset by the frame size
                   that Windows pushes past the monitor edge, so nothing is cut off)
  WM_NCHITTEST   - a GRIP-pixel band around the edge answers HTLEFT / HTTOPRIGHT / ...: native
                   8-direction resizing with the right cursors (off when maximised / full screen)
  WM_NCACTIVATE  - no stale frame flash on activation

DWM adds the soft window shadow, rounds the corners on Windows 11 to match the theme
(round / small round / square) and tints the 1 px border with the theme's line colour. The
window is cloaked until its first frame is painted: no white flash at start-up.

The title bar is the window's own header: dragging empty header space moves the window
(a maximised window restores under the cursor first, as Windows does), a double-click
maximises / restores, a right-click opens the native system menu.

On other systems the same edge band is handled with Qt's startSystemResize / startSystemMove.
"""

import ctypes
import sys

from PyQt5.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt, QTimer
from PyQt5.QtGui import QColor, QCursor, QPainter, QPen
from PyQt5.QtWidgets import QAbstractButton, QApplication

from .motion import Glide, Motion
from .theme import C, WINDOW_CLOSE_RED, col, is_light, rpx

GRIP = 6                     # px of the window edge that resizes
DRAG_START = 4               # px the mouse travels before a press on the title bar becomes a drag

FRAME_FLAGS = (Qt.Window | Qt.FramelessWindowHint | Qt.WindowSystemMenuHint
               | Qt.WindowMinMaxButtonsHint)

IS_WINDOWS = sys.platform.startswith("win")

# Win32
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCACTIVATE = 0x0086
WM_SYSCOMMAND = 0x0112
HTCLIENT, HTTRANSPARENT = 1, -1
HTLEFT, HTRIGHT, HTTOP, HTTOPLEFT, HTTOPRIGHT, HTBOTTOM, HTBOTTOMLEFT, HTBOTTOMRIGHT = 10, 11, 12, 13, 14, 15, 16, 17
GWL_STYLE = -16
WS_CAPTION, WS_THICKFRAME, WS_SYSMENU = 0x00C00000, 0x00040000, 0x00080000
WS_MINIMIZEBOX, WS_MAXIMIZEBOX = 0x00020000, 0x00010000
SWP_FRAMECHANGED, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x20, 0x2, 0x1, 0x4, 0x10
SM_CXSIZEFRAME, SM_CYSIZEFRAME, SM_CXPADDEDBORDER = 32, 33, 92
DWMWA_CLOAK, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWA_BORDER_COLOR = 13, 33, 34
DWMWCP_DONOTROUND, DWMWCP_ROUND, DWMWCP_ROUNDSMALL = 1, 2, 3
SC_RESTORE, SC_MOVE, SC_SIZE, SC_MINIMIZE, SC_MAXIMIZE, SC_CLOSE = 0xF120, 0xF010, 0xF000, 0xF020, 0xF030, 0xF060
MF_ENABLED, MF_GRAYED = 0x0, 0x1
TPM_RETURNCMD, TPM_RIGHTBUTTON = 0x0100, 0x0002

# Qt edges for each hit code (the non-Windows path)
_EDGES = {
    HTLEFT: Qt.LeftEdge, HTRIGHT: Qt.RightEdge, HTTOP: Qt.TopEdge, HTBOTTOM: Qt.BottomEdge,
    HTTOPLEFT: Qt.TopEdge | Qt.LeftEdge, HTTOPRIGHT: Qt.TopEdge | Qt.RightEdge,
    HTBOTTOMLEFT: Qt.BottomEdge | Qt.LeftEdge, HTBOTTOMRIGHT: Qt.BottomEdge | Qt.RightEdge,
}
_CURSORS = {
    HTLEFT: Qt.SizeHorCursor, HTRIGHT: Qt.SizeHorCursor, HTTOP: Qt.SizeVerCursor, HTBOTTOM: Qt.SizeVerCursor,
    HTTOPLEFT: Qt.SizeFDiagCursor, HTBOTTOMRIGHT: Qt.SizeFDiagCursor,
    HTTOPRIGHT: Qt.SizeBDiagCursor, HTBOTTOMLEFT: Qt.SizeBDiagCursor,
}


def edge_hit(rect, pos, grip=GRIP):
    """The resize hit code for global `pos` against the window rectangle `rect` (0 = none)."""
    if not rect.adjusted(-1, -1, 1, 1).contains(pos):
        return 0
    left = pos.x() - rect.left() < grip
    right = rect.right() - pos.x() < grip
    top = pos.y() - rect.top() < grip
    bottom = rect.bottom() - pos.y() < grip
    if top and left:
        return HTTOPLEFT
    if top and right:
        return HTTOPRIGHT
    if bottom and left:
        return HTBOTTOMLEFT
    if bottom and right:
        return HTBOTTOMRIGHT
    if left:
        return HTLEFT
    if right:
        return HTRIGHT
    if top:
        return HTTOP
    if bottom:
        return HTBOTTOM
    return 0


def corner_preference():
    """Windows 11 corner style that matches the theme's own radii."""
    radius = rpx("rpanel")
    if radius <= 4:
        return DWMWCP_DONOTROUND       # Japanese, Cyber Cyan: square, quiet edges
    if radius <= 8:
        return DWMWCP_ROUNDSMALL       # Emerald, Crimson Night
    return DWMWCP_ROUND                # Normal, Midnight Violet


# ---------------------------------------------------------------- Win32 helpers
class _MARGINS(ctypes.Structure):
    _fields_ = [("left", ctypes.c_int), ("right", ctypes.c_int), ("top", ctypes.c_int), ("bottom", ctypes.c_int)]


class _Win32:
    """Lazily loaded user32 / dwmapi (nothing is touched on other systems)."""

    def __init__(self):
        from ctypes import wintypes

        self.wt = wintypes
        self.user32 = ctypes.windll.user32
        try:
            self.dwm = ctypes.windll.dwmapi
        except OSError:
            self.dwm = None
        # 64-bit Windows has the *Ptr* functions; 32-bit Python only the plain ones
        self.get_long = getattr(self.user32, "GetWindowLongPtrW", None) or self.user32.GetWindowLongW
        self.set_long = getattr(self.user32, "SetWindowLongPtrW", None) or self.user32.SetWindowLongW
        self.get_long.restype = ctypes.c_ssize_t
        self.get_long.argtypes = [wintypes.HWND, ctypes.c_int]
        self.set_long.restype = ctypes.c_ssize_t
        self.set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        self.user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                             ctypes.c_int, ctypes.c_int, ctypes.c_uint]

    def msg(self, address):
        return self.wt.MSG.from_address(int(address))

    def add_frame_styles(self, hwnd):
        style = self.get_long(hwnd, GWL_STYLE)
        wanted = style | WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
        if wanted != style:
            self.set_long(hwnd, GWL_STYLE, wanted)
        self.user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                                 SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)

    def frame_thickness(self):
        pad = self.user32.GetSystemMetrics(SM_CXPADDEDBORDER)
        return (self.user32.GetSystemMetrics(SM_CXSIZEFRAME) + pad,
                self.user32.GetSystemMetrics(SM_CYSIZEFRAME) + pad)

    def shadow(self, hwnd):
        if self.dwm is not None:
            margins = _MARGINS(1, 1, 1, 1)   # 1 px of DWM frame under the client: the soft shadow
            self.dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))

    def set_attr(self, hwnd, attr, value):
        if self.dwm is None:
            return False
        data = ctypes.c_int(int(value))
        return self.dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(data), ctypes.sizeof(data)) == 0

    def system_menu(self, hwnd, maximized):
        """The native window menu at the cursor; returns the chosen SC_ command (0 = none)."""
        menu = self.user32.GetSystemMenu(hwnd, False)
        if not menu:
            return 0
        for cmd, enabled in ((SC_RESTORE, maximized), (SC_MOVE, not maximized), (SC_SIZE, not maximized),
                             (SC_MINIMIZE, True), (SC_MAXIMIZE, not maximized), (SC_CLOSE, True)):
            self.user32.EnableMenuItem(menu, cmd, MF_ENABLED if enabled else MF_GRAYED)
        point = self.wt.POINT()
        self.user32.GetCursorPos(ctypes.byref(point))
        return self.user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON, point.x, point.y, 0, hwnd, None)

    def post(self, hwnd, message, wparam, lparam=0):
        self.user32.PostMessageW(hwnd, message, wparam, lparam)


_WIN = None


def win32():
    global _WIN
    if _WIN is None and IS_WINDOWS:
        try:
            _WIN = _Win32()
        except Exception:
            _WIN = False
    return _WIN or None


# ---------------------------------------------------------------- window control buttons
class WindowControlButton(QAbstractButton):
    """Minimise / maximise-restore / close, painted to match the theme.

    Minimise and maximise get a soft glass highlight on hover; close turns Windows crimson
    (#e81123) with a white glyph. The glyphs are drawn as crisp 1 px lines at any DPI."""

    W, H = 38, 28

    def __init__(self, kind, tip, parent=None):
        super().__init__(parent)
        self.kind = kind               # "min", "max", "close"
        self.restore = False           # max button: show the restore glyph
        self.setToolTip(tip)
        self.setFixedSize(QSize(self.W, self.H))
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.ArrowCursor)
        self._hover = Glide(0.0, self)
        self._hover.changed.connect(lambda _v: self.update())

    def set_restore(self, on):
        on = bool(on)
        if on != self.restore:
            self.restore = on
            self.setToolTip("Restore Down" if on else "Maximize")
            self.update()

    def enterEvent(self, event):
        self._hover.to(1.0, Motion.FAST if Motion.enabled else 1)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover.to(0.0, Motion.BASE if Motion.enabled else 1)
        super().leaveEvent(event)

    def sizeHint(self):
        return QSize(self.W, self.H)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        h = self._hover.value
        pressed = self.isDown()
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        radius = min(rect.height() / 2.0, max(3.0, rpx("rbtn")))
        light = is_light()
        if h > 0.01 or pressed:
            if self.kind == "close":
                fill = QColor(WINDOW_CLOSE_RED)
                if pressed:
                    fill = fill.darker(118)
                fill.setAlphaF(min(1.0, h + (0.3 if pressed else 0.0)))
                p.setPen(Qt.NoPen)
                p.setBrush(fill)
                p.drawRoundedRect(rect, radius, radius)
            else:
                # glass: a translucent body with a brighter top edge
                base = QColor(0, 0, 0) if light else QColor(255, 255, 255)
                base.setAlphaF(0.16 if pressed else 0.10 * h)
                p.setPen(Qt.NoPen)
                p.setBrush(base)
                p.drawRoundedRect(rect, radius, radius)
                rim = QColor(0, 0, 0, int(40 * h)) if light else QColor(255, 255, 255, int(46 * h))
                p.setPen(QPen(rim, 1.0))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        # the glyph
        if self.kind == "close" and h > 0.5:
            ink = QColor(255, 255, 255)
        else:
            ink = col("text") if (h > 0.3 or pressed) else col("muted")
            if not self.isEnabled():
                ink = col("muted", 0.5)
        pen = QPen(ink, 1.15)
        pen.setCapStyle(Qt.SquareCap if self.kind != "close" else Qt.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        c = QPointF(rect.center().x(), rect.center().y())
        s = 5.0
        if self.kind == "min":
            p.drawLine(QPointF(c.x() - s, c.y() + 0.5), QPointF(c.x() + s, c.y() + 0.5))
        elif self.kind == "max":
            if self.restore:   # two overlapping windows
                p.drawRect(QRectF(c.x() - s, c.y() - s + 2.5, 2 * s - 2.5, 2 * s - 2.5))
                p.drawPolyline(QPointF(c.x() - s + 2.5, c.y() - s + 2.5), QPointF(c.x() - s + 2.5, c.y() - s),
                               QPointF(c.x() + s, c.y() - s), QPointF(c.x() + s, c.y() + s - 2.5),
                               QPointF(c.x() + s - 2.5, c.y() + s - 2.5))
            else:
                p.drawRect(QRectF(c.x() - s, c.y() - s, 2 * s, 2 * s))
        else:
            p.drawLine(QPointF(c.x() - s, c.y() - s), QPointF(c.x() + s, c.y() + s))
            p.drawLine(QPointF(c.x() + s, c.y() - s), QPointF(c.x() - s, c.y() + s))


# ---------------------------------------------------------------- title bar dragging
class TitleBarDrag(QObject):
    """Event filter for the header and the passive things in it (logo, name, title, empty
    space): drag moves the window, double-click maximises / restores, right-click opens the
    window menu. Buttons keep their own clicks (they never reach this filter)."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self._press = None        # global press position
        self._offset = None       # press position inside the window
        self._manual = False      # the platform has no system move: move by hand
        self.watched = set()

    def watch(self, widget):
        widget.installEventFilter(self)
        self.watched.add(widget)

    def _usable(self):
        w = self.window
        return not (w.isFullScreen() or getattr(w, "_mini", False))

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind not in (QEvent.MouseButtonPress, QEvent.MouseMove, QEvent.MouseButtonRelease,
                        QEvent.MouseButtonDblClick):
            return False
        if not self._usable():
            return False
        w = self.window
        if kind == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton:
            if obj is w.centralWidget() and not w.in_title_strip(event.globalPos()):
                return False
            self._press = None
            w.toggle_maximize()
            return True
        if kind == QEvent.MouseButtonPress:
            if obj is w.centralWidget() and not w.in_title_strip(event.globalPos()):
                return False
            if w.resize_hit(event.globalPos()):
                return False          # the edge band belongs to resizing
            if event.button() == Qt.RightButton:
                w.show_system_menu(event.globalPos())
                return True
            if event.button() == Qt.LeftButton:
                self._press = event.globalPos()
                self._offset = event.globalPos() - w.frameGeometry().topLeft()
                self._manual = False
                return True
            return False
        if kind == QEvent.MouseMove:
            if self._press is None or not (event.buttons() & Qt.LeftButton):
                return False
            if self._manual:
                w.move(event.globalPos() - self._offset)
                return True
            if (event.globalPos() - self._press).manhattanLength() < DRAG_START:
                return True
            self._begin_drag(event.globalPos())
            return True
        if kind == QEvent.MouseButtonRelease:
            was = self._press is not None
            self._press = None
            self._manual = False
            return was
        return False

    def _begin_drag(self, pos):
        w = self.window
        if w.isMaximized():
            # like Windows: the window restores under the cursor, keeping the cursor at the same
            # fraction of the title bar
            frac = (self._press.x() - w.frameGeometry().left()) / float(max(1, w.frameGeometry().width()))
            grab_y = self._press.y() - w.frameGeometry().top()
            normal = w.normalGeometry()          # the restore size: read it while still maximized
            if not normal.isValid() or normal.width() <= 0:
                normal = w.geometry()
            w.showNormal()
            x = int(pos.x() - frac * normal.width())
            w.setGeometry(x, pos.y() - grab_y, normal.width(), normal.height())
            self._offset = pos - QPoint(x, pos.y() - grab_y)
        self._press = pos
        handle = w.windowHandle()
        started = False
        try:
            started = bool(handle is not None and handle.startSystemMove())
        except Exception:
            started = False
        if started:
            self._press = None        # the native move loop owns the mouse now (Aero Snap included)
        else:
            self._manual = True       # no window manager move here: follow the mouse ourselves


# ---------------------------------------------------------------- resizing without native hit-tests
class EdgeResizer(QObject):
    """Non-Windows: the GRIP band around the window shows resize cursors and starts a system
    resize (Windows does all of this natively through WM_NCHITTEST)."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self._cursor = None

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind not in (QEvent.MouseMove, QEvent.MouseButtonPress, QEvent.Leave):
            return False
        if not isinstance(obj, QObject) or not hasattr(obj, "window"):
            return False
        try:
            if obj.window() is not self.window:
                return False
        except Exception:
            return False
        if kind == QEvent.Leave:
            self._set_cursor(None)
            return False
        hit = self.window.resize_hit(QCursor.pos())
        if kind == QEvent.MouseMove and not event.buttons():
            self._set_cursor(_CURSORS.get(hit))
            return False
        if kind == QEvent.MouseButtonPress and hit and event.button() == Qt.LeftButton:
            handle = self.window.windowHandle()
            if handle is not None:
                try:
                    if handle.startSystemResize(_EDGES[hit]):
                        return True
                except Exception:
                    pass
        return False

    def _set_cursor(self, shape):
        if shape == self._cursor:
            return
        if self._cursor is not None:
            QApplication.restoreOverrideCursor()
        self._cursor = shape
        if shape is not None:
            QApplication.setOverrideCursor(QCursor(shape))


# ---------------------------------------------------------------- the mixin
class FramelessMixin:
    """For VideoPlayer: frameless window flags from the first moment, the native frame on
    Windows, and the window control buttons' behaviour."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # before anything below creates a native window: the flags are there from the start
        self.setWindowFlags(FRAME_FLAGS)
        self._frame_cloaked = False
        self._title_drag = TitleBarDrag(self)
        self._edge_resizer = None
        if not IS_WINDOWS:
            self._edge_resizer = EdgeResizer(self)
            QApplication.instance().installEventFilter(self._edge_resizer)

    # -- wiring (called by BuildMixin once the header exists)
    def install_title_bar(self, header, passive):
        for widget in [header, self.centralWidget()] + list(passive):
            self._title_drag.watch(widget)
        self.centralWidget().setMouseTracking(True)
        self.min_button.clicked.connect(self.showMinimized)
        self.max_button.clicked.connect(self.toggle_maximize)
        self.close_button.clicked.connect(self.close)
        self._sync_window_controls()

    def in_title_strip(self, global_pos):
        """True in the strip at the top of the window that holds the header (its margins too)."""
        header = getattr(self, "header", None)
        if header is None or not header.isVisible():
            return False
        bottom = header.mapToGlobal(QPoint(0, header.height())).y()
        return self.frameGeometry().top() <= global_pos.y() <= bottom

    # -- state
    def frame_resizable(self):
        return not (self.isMaximized() or self.isFullScreen() or getattr(self, "_mini", False))

    def resize_hit(self, global_pos):
        if not self.frame_resizable():
            return 0
        return edge_hit(self.frameGeometry(), global_pos)

    def toggle_maximize(self):
        if self.isFullScreen() or getattr(self, "_mini", False):
            return
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _sync_window_controls(self):
        button = getattr(self, "max_button", None)
        if button is not None:
            button.set_restore(self.isMaximized())

    def show_system_menu(self, global_pos):
        api = win32()
        if api is None:
            return
        hwnd = int(self.winId())
        cmd = api.system_menu(hwnd, self.isMaximized())
        if cmd:
            api.post(hwnd, WM_SYSCOMMAND, cmd)

    # -- native frame (Windows)
    def apply_native_frame(self):
        api = win32()
        if api is None or self.isFullScreen() or getattr(self, "_mini", False):
            return
        hwnd = int(self.winId())
        try:
            api.add_frame_styles(hwnd)
            api.shadow(hwnd)
            self.sync_frame_theme()
        except Exception:
            pass

    def sync_frame_theme(self):
        """Corner style and border colour follow the theme (Windows 11; ignored by Windows 10)."""
        api = win32()
        if api is None:
            return
        hwnd = int(self.winId())
        api.set_attr(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, corner_preference())
        line = QColor(C["line"])
        api.set_attr(hwnd, DWMWA_BORDER_COLOR, line.red() | (line.green() << 8) | (line.blue() << 16))
        for name in ("min_button", "max_button", "close_button"):
            button = getattr(self, name, None)
            if button is not None:
                button.update()

    def _cloak(self, on):
        api = win32()
        if api is None:
            return
        try:
            api.set_attr(int(self.winId()), DWMWA_CLOAK, 1 if on else 0)
            self._frame_cloaked = on
        except Exception:
            pass

    # -- Qt events
    def showEvent(self, event):
        first = not getattr(self, "_frame_shown_once", False)
        if IS_WINDOWS:
            # flags may have changed (always on top, the mini player): put the native frame back
            self.apply_native_frame()
            if first:
                self._cloak(True)                       # invisible until the first frame is painted
                QTimer.singleShot(40, lambda: self._cloak(False))
                QTimer.singleShot(1500, lambda: self._frame_cloaked and self._cloak(False))
        self._frame_shown_once = True
        super().showEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            self._sync_window_controls()
            if IS_WINDOWS and not self.isFullScreen() and not self.isMinimized():
                QTimer.singleShot(0, self.apply_native_frame)

    def nativeEvent(self, event_type, message):
        if not IS_WINDOWS or bytes(event_type) != b"windows_generic_MSG":
            return super().nativeEvent(event_type, message)
        api = win32()
        if api is None:
            return super().nativeEvent(event_type, message)
        msg = api.msg(message.__int__())
        if msg.message == WM_NCCALCSIZE:
            if getattr(self, "_mini", False) and not self._has_frame_styles(api, msg.hWnd):
                return super().nativeEvent(event_type, message)
            if msg.wParam and self.isMaximized() and not self.isFullScreen():
                # a maximised thick-frame window hangs past the monitor by its frame: pull it in
                rect = ctypes.cast(msg.lParam, ctypes.POINTER(api.wt.RECT)).contents
                fx, fy = api.frame_thickness()
                rect.left += fx
                rect.top += fy
                rect.right -= fx
                rect.bottom -= fy
            return True, 0                     # the whole window is client area: no frame
        if msg.message == WM_NCHITTEST:
            hit = self.resize_hit(QCursor.pos())
            if hit:
                return True, hit
            return super().nativeEvent(event_type, message)
        if msg.message == WM_NCACTIVATE:
            return True, 1                     # no frame to repaint on (de)activation
        return super().nativeEvent(event_type, message)

    @staticmethod
    def _has_frame_styles(api, hwnd):
        return bool(api.get_long(hwnd, GWL_STYLE) & WS_THICKFRAME)


def video_surface_hit(surface, message):
    """For the native video surface's nativeEvent: in the window's resize band the surface steps
    aside (HTTRANSPARENT), so edge-to-edge video (cinema mode) can still be resized."""
    api = win32()
    if api is None:
        return None
    msg = api.msg(message.__int__())
    if msg.message != WM_NCHITTEST:
        return None
    window = surface.window()
    hit_fn = getattr(window, "resize_hit", None)
    if hit_fn is not None and hit_fn(QCursor.pos()):
        return True, HTTRANSPARENT
    return None
