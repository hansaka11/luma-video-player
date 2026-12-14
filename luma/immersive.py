"""Full screen and 'hide the interface' mode, the floating control bar, and overlay placement."""

from PyQt5.QtCore import QEasingCurve, QPoint, QRect, Qt
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import QApplication

from .motion import Motion, clamp
from .overlay import FloatingBar, GlassMode

HIDE_STYLE = "QFrame#videoframe { border: none; border-radius: 0; }"

# While the control bar lives inside FloatingBar its solid theme panel (QFrame#bottom in theme.py)
# must disappear, or it would cover the custom-painted Liquid Glass capsule behind it. A widget's
# own style sheet outranks the inherited window sheet, so this wins even across theme switches.
FLOATING_BOTTOM_STYLE = (
    "QFrame#bottom { background: transparent; background-color: transparent; "
    "border: none; border-radius: 0px; }"
)


class ImmersiveMixin:
    """'Immersive' means the picture has the whole window: either full screen, or cinema mode
    (H). The header, status line and control bar fold away and the controls float over the
    picture, appearing when the mouse moves and fading again a moment later."""

    @property
    def immersive(self):
        return self._immersive

    # ------------------------------------------------------------ switching
    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.exit_fullscreen()
        else:
            self.enter_fullscreen()

    def enter_fullscreen(self):
        if self.isFullScreen():
            return
        self._was_maximized = self.isMaximized()
        self.showFullScreen()
        self._set_immersive(True)
        self.fullscreen_button.set_icon("exit_fullscreen")
        self.apply_sub_size()
        self._update_sub_clearance()

    def exit_fullscreen(self):
        if not self.isFullScreen():
            return
        if self._was_maximized:
            self.showMaximized()
        else:
            self.showNormal()
        if not self.cinema:
            self._set_immersive(False)
        self.fullscreen_button.set_icon("fullscreen")
        self.apply_sub_size()
        self._update_sub_clearance()

    def toggle_cinema(self):
        self.cinema = not self.cinema
        if self.cinema:
            self._set_immersive(True)
            self.toast("Interface hidden. Move the mouse to bring it back, press Ctrl+H to show it", "cinema")
        elif not self.isFullScreen():
            self._set_immersive(False)
            self.set_status(self.state_text())  # the "interface hidden" hint no longer applies
        self.update_playlist_ui()

    def escape(self):
        """Esc backs out one layer at a time: an open card first, then full screen, then cinema mode.
        (The shortcut claims the key before a popup can see it, so the popups are closed from here.)"""
        for popup in (self.shortcuts_sheet, self.playlist_popup, self.speed_popup):
            if popup.isVisible():
                popup.close_animated()
                return
        if self.isFullScreen():
            self.exit_fullscreen()
        elif self.cinema:
            self.toggle_cinema()

    def _wire_sub_lift(self):
        if getattr(self, "_sub_lift_wired", False):
            return
        fb = getattr(self, "float_bar", None)
        fx = getattr(self, "fx", None)
        if fb is None or fx is None or not hasattr(fb, "progress"):
            return
        fb.progress.connect(self._on_float_bar_progress)
        # the FX layer maps itself above everything when an effect starts (a new video's fade from
        # black, a toast ...): put the subtitles back on top right after
        fx.shown.connect(self._keep_subs_on_top)
        self._sub_lift_wired = True

    def _on_float_bar_progress(self, t):
        t = clamp(float(t))
        if abs(t - getattr(self, "_sub_lift_t", -1.0)) < 0.0005:
            return
        self._sub_lift_t = t
        self._update_sub_clearance()

    def _update_sub_clearance(self):
        strip = getattr(self, "sub_strip", None)
        if strip is not None and hasattr(strip, "reposition"):
            strip.reposition()

    def _keep_subs_on_top(self):
        strip = getattr(self, "sub_strip", None)
        if strip is not None and hasattr(strip, "keep_on_top"):
            strip.keep_on_top()

    def _refresh_glass(self):
        """Repaint the surfaces whose look depends on GlassMode (their caches key on it)."""
        for name in ("playlist_popup", "speed_popup", "shortcuts_sheet", "fx"):
            widget = getattr(self, name, None)
            if widget is not None and widget.isVisible():
                widget.update()
        bubble = getattr(getattr(self, "position_slider", None), "bubble", None)
        if bubble is not None and bubble.isVisible():
            bubble.update()

    def _set_immersive(self, on):
        if on == self._immersive:
            return
        self._wire_sub_lift()
        self._immersive = on
        GlassMode.set_immersive(on)
        self._refresh_glass()
        animate = self.isVisible() and not self.isFullScreen()
        self.speed_popup.hide()  # it was anchored to a button that is about to move
        if on:
            self.set_compact(True)
            self._dock_bar(True)
            self.stage_frame.setStyleSheet(HIDE_STYLE)
            self.apply_stage_clip()   # square frame, no masks: the video runs edge to edge
            self._last_mouse = QCursor.pos()
            self.mouse_poll.start()
            self.centralWidget().setCursor(Qt.BlankCursor)
        else:
            self.mouse_poll.stop()
            self.fs_timer.stop()
            self.float_bar.conceal(instant=True)
            self.mini_progress.conceal()
            self.fx.chrome.to(0.0, Motion.BASE)
            self.centralWidget().unsetCursor()
            self.set_compact(False)
            self._dock_bar(False)
            self.stage_frame.setStyleSheet("")
            self.apply_stage_clip()   # back to the themed rounded corners
        for wrap in (self.header_wrap, self.status_wrap, self.bottom_wrap):
            wrap.set_open(not on, animate)
        target = 0.0 if on else 1.0
        if animate:
            self.inset.to(target, Motion.SLOW, QEasingCurve.InOutCubic)
        else:
            self.inset.set(target)
        self._sub_lift_t = 1.0 if (on and self.current_index == -1) else 0.0
        self._update_sub_clearance()
        self.sync_overlays()
        if on:
            if self.current_index == -1:
                self.reveal_controls()
            else:
                self.mini_progress.reveal()

    def _apply_inset(self, k):
        left, top, right, bottom = self.MARGINS
        margins = (int(round(left * k)), int(round(top * k)), int(round(right * k)), int(round(bottom * k)))
        if margins != getattr(self, "_inset_margins", None):    # most frames of the glide round to the same pixels
            self._inset_margins = margins
            self.outer.setContentsMargins(*margins)

    def _dock_bar(self, floating):
        """Move the control bar between the window layout and the floating overlay window."""
        if floating:
            self.bottom_wrap.release()
            # transparent BEFORE it is re-parented, so the glass is never covered for even a frame
            self.bottom.setStyleSheet(FLOATING_BOTTOM_STYLE)
            self.bottom.setAutoFillBackground(False)
            # the seek bar normally paints its own solid panel backdrop (a repaint shortcut); over
            # glass that would show as a dark slab, so it draws see-through while docked
            self.position_slider.set_opaque(False)
            self.float_bar.layout().addWidget(self.bottom)
            self.bottom.show()
        else:
            self.float_bar.layout().removeWidget(self.bottom)
            self.bottom.setStyleSheet("")   # back to the solid theme panel from theme.py
            self.position_slider.set_opaque(True)
            self.bottom_wrap.adopt(self.bottom)

    # ------------------------------------------------------------ the floating bar
    def place_float_bar(self):
        """Centre the bar near the bottom edge; subtitles lift smoothly above it (in step with
        FloatingBar.progress), clearing both the glass card and the TimeBubble over the seek bar."""
        self._wire_sub_lift()
        pad = FloatingBar.PAD
        bar = self.float_bar
        central = self.centralWidget()
        self.bottom.layout().activate()
        width = max(400, min(900, central.width() - 40))
        bar.setFixedSize(width + 2 * pad, self.bottom.sizeHint().height() + 2 * pad)
        gap = 20
        origin = central.mapToGlobal(QPoint(0, 0))
        x = origin.x() + (central.width() - bar.width()) // 2
        y = origin.y() + central.height() - bar.height() - gap + pad
        bar.place(QPoint(x, y))
        self._update_sub_clearance()

    def reveal_controls(self):
        self.place_float_bar()
        self.float_bar.reveal()
        self.mini_progress.conceal()
        self.centralWidget().unsetCursor()
        if self.current_index != -1:
            self.fx.chrome.to(1.0, Motion.BASE)
        self._keep_subs_on_top()
        self.fs_timer.start()

    def restart_hide_timer(self):
        if self.float_bar.is_revealed():
            self.fs_timer.start()

    def bar_busy(self):
        """True while the controls are in use and must stay on screen."""
        if self.current_index == -1:
            return True
        if self.bottom.underMouse() or self.float_bar.underMouse():
            return True
        if QApplication.activePopupWidget() is not None:
            return True
        if self.playlist_popup.isVisible() or self.speed_popup.isVisible() or self.shortcuts_sheet.isVisible():
            return True
        return self.position_slider.isSliderDown() or self.volume_slider.isSliderDown()

    def hide_fs_controls(self):
        if not self._immersive:
            return
        if self.bar_busy():
            self.fs_timer.start()
            return
        self.float_bar.conceal()
        self.fx.chrome.to(0.0, Motion.BASE)
        self.mini_progress.reveal()
        self.centralWidget().setCursor(Qt.BlankCursor)

    def poll_mouse(self):
        # reads the real cursor position, so it works with any video backend (video surfaces eat mouse events)
        if not self._immersive:
            return
        pos = QCursor.pos()
        if (pos - self._last_mouse).manhattanLength() < 3:
            return
        self._last_mouse = pos
        if not self.frameGeometry().contains(pos):
            return
        self.reveal_controls()

    # ------------------------------------------------------------ overlay windows
    def overlay_area(self):
        central = self.centralWidget()
        return QRect(central.mapToGlobal(QPoint(0, 0)), central.size())

    def video_rect(self):
        """The visible picture's rectangle in the coordinates of the overlay (= the central widget),
        where the effects are centred. Before a video plays it is the whole stage."""
        central = self.centralWidget()
        if self.video_stack.currentWidget() is self.video_host:
            rect = self.video_host.visible_picture()
            return QRect(self.video_host.mapTo(central, rect.topLeft()), rect.size())
        return QRect(self.holder.mapTo(central, QPoint(0, 0)), self.holder.size())

    def sync_overlays(self):
        fx = getattr(self, "fx", None)
        if fx is not None and fx.isVisible():
            self.fx.sync()
        if self._immersive:
            self.mini_progress.place(self.overlay_area())
            if self.float_bar.is_revealed():
                self.place_float_bar()
        self._update_sub_clearance()