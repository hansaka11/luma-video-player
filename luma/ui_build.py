"""Builds the window's widgets, applies themes and opens the small panels (playlist, speed, help)."""

import time

from PyQt5.QtCore import QPoint, QSize, Qt
from PyQt5.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt5.QtWidgets import QAction, QApplication, QHBoxLayout, QFrame, QLabel, QSizePolicy, QStackedLayout, QVBoxLayout, QWidget

from .config import SPEEDS
from .frameless import WindowControlButton
from .icons import make_icon
from .keys import SHEET, SHEET_TIP
from .layout import Collapsible
from .menus import make_menu, popup_above, populate_main_menu, populate_subtitle_menu
from .motion import Motion
from .overlay import FloatingSubtitleOverlay
from .popups import PlaylistPopup, ShortcutsSheet, SpeedPopup
from .stage import AudioStage, EmptyState, StageFrame, StageHolder, VideoHost
from .theme import C, THEMES, build_style
from .util import format_time
from .widgets import (
    ClickLabel,
    ElideLabel,
    IconButton,
    PlayButton,
    SeekBar,
    VolumeSlider,
)


def _make_theme_swatch_icon(hex_color, active=False):
    """Theme menu එකේ එක් එක් theme එක ඉදිරියෙන් පෙන්වන color dot icon එක."""
    pix = QPixmap(16, 16)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    c = QColor(hex_color)
    p.setBrush(c)
    p.setPen(QColor("#FFFFFF") if active else Qt.NoPen)
    p.drawEllipse(3, 3, 10, 10)
    p.end()
    return QIcon(pix)


class ThemeMenuButton(IconButton):
    """Top bar එකේ ඉඩ ඉතිරි කරමින් Theme selector menu එක විවෘත කරන බොත්තම."""

    def __init__(self, parent=None):
        super().__init__(
            None,
            "Select theme (T cycles theme)",
            size=None,
            kind="pill",
            text="Normal",
            trailing="chevron_down",
        )
        self.setFixedHeight(26)

    def refresh_metrics(self):
        self.updateGeometry()

    def set_current(self, name, animate=False):
        self.setText(str(name))
        self.updateGeometry()


class BuildMixin:
    MARGINS = (12, 8, 12, 6)

    # ------------------------------------------------------------ construction
    def build_ui(self):
        root = QWidget()
        root.setObjectName("root")
        self.outer = QVBoxLayout(root)
        self.outer.setContentsMargins(*self.MARGINS)
        self.outer.setSpacing(0)

        # The fold-away wrappers are born inside `root` (still hidden), never as parentless widgets:
        # a parentless widget is a top-level window, and showing one maps a bordered native window
        # titled "Luma Player" for a moment before the main window opens.
        self.header = self._build_header()
        self.header_wrap = Collapsible(self.header, 0, 6, root)
        self.outer.addWidget(self.header_wrap)

        self.outer.addWidget(self._build_stage(), 1)

        self.bottom = self._build_controls()
        self.bottom_wrap = Collapsible(self.bottom, 6, 0, root)
        self.outer.addWidget(self.bottom_wrap)

        self.status_bar = self._build_status()
        self.status_wrap = Collapsible(self.status_bar, 3, 0, root)
        self.outer.addWidget(self.status_wrap)
        self.setCentralWidget(root)
        self.install_title_bar(self.header, self._title_passive)

        self.playlist_popup = self._build_playlist_popup()
        self.speed_popup = SpeedPopup(self, SPEEDS)
        self.speed_popup.chosen.connect(self.set_speed)
        self.speed_popup.closed.connect(lambda: self.speed_button.set_checked_silently(False))
        self.shortcuts_sheet = ShortcutsSheet(self, SHEET, SHEET_TIP)
        self.shortcuts_sheet.closed.connect(lambda: self.fx.dim(0.0, 200))

    def _build_header(self):
        header = QFrame()
        header.setObjectName("header")
        header.setFixedHeight(40)
        layout = QHBoxLayout(header)
        layout.setContentsMargins(10, 0, 6, 0)
        layout.setSpacing(8)

        self.logo = QLabel()
        self.logo.setObjectName("logo")
        self.logo.setFixedSize(24, 24)
        self.logo.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.logo)
        brand = QLabel("Luma Player")
        brand.setObjectName("brand")
        layout.addWidget(brand)

        self.now_playing = ElideLabel("Nothing playing")
        self.now_playing.setObjectName("muted")
        self.now_playing.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.now_playing.setContentsMargins(8, 0, 0, 0)
        layout.addWidget(self.now_playing, 1)

        self.theme_switch = ThemeMenuButton()
        self.theme_switch.clicked.connect(self.show_theme_menu)
        layout.addWidget(self.theme_switch)

        self.playlist_button = IconButton(
            "playlist", "Show the playlist (Ctrl+L)", size=None, kind="pill", text="Playlist", trailing="chevron_down", icon_px=15)
        self.playlist_button.setCheckable(True)
        self.playlist_button.setFixedHeight(26)
        self.playlist_button.clicked.connect(self.toggle_playlist)
        layout.addWidget(self.playlist_button)

        self.folder_button = IconButton("plus_folder", "Add a folder of videos or audio (Ctrl+Shift+O)", size=(26, 26), icon_px=15, idle="muted")
        self.folder_button.clicked.connect(self.open_folder)
        layout.addWidget(self.folder_button)

        self.pin_button = IconButton("pin", "Keep this window above other windows", size=(26, 26), icon_px=15, idle="muted")
        self.pin_button.setCheckable(True)
        self.pin_button.toggled.connect(self._pin_toggled)
        layout.addWidget(self.pin_button)

        self.open_button = IconButton("folder", "Choose video or audio files (Ctrl+O)", size=None, kind="primary", text="Open media", icon_px=15)
        self.open_button.setFixedHeight(26)
        self.open_button.clicked.connect(self.open_file)
        layout.addWidget(self.open_button)

        # the window's own controls: this header is the title bar (see frameless.py)
        self.title_rule = QFrame()
        self.title_rule.setObjectName("title_rule")
        self.title_rule.setFixedSize(1, 18)
        layout.addSpacing(2)
        layout.addWidget(self.title_rule)
        controls = QHBoxLayout()
        controls.setSpacing(2)
        controls.setContentsMargins(0, 0, 0, 0)
        self.min_button = WindowControlButton("min", "Minimize")
        self.max_button = WindowControlButton("max", "Maximize")
        self.close_button = WindowControlButton("close", "Close")
        for button in (self.min_button, self.max_button, self.close_button):
            controls.addWidget(button)
        layout.addLayout(controls)
        self._title_passive = [self.logo, brand, self.now_playing]
        return header

    def _build_stage(self):
        frame = StageFrame()
        self.stage_frame = frame
        box = QVBoxLayout(frame)
        box.setContentsMargins(2, 2, 2, 2)
        box.setSpacing(0)
        # StageHolder can round its corners (a mask) so nothing square pokes past the frame
        self.holder = StageHolder()
        self.video_stack = QStackedLayout(self.holder)
        self.video_stack.setContentsMargins(0, 0, 0, 0)
        self.empty_state = EmptyState()
        self.empty_state.open_files.connect(self.open_file)
        self.empty_state.open_folder.connect(self.open_folder)
        self.empty_state.play_recent.connect(self.open_recent)
        self.empty_state.setContextMenuPolicy(Qt.CustomContextMenu)
        self.empty_state.customContextMenuRequested.connect(lambda pos: self.show_main_menu(self.empty_state.mapToGlobal(pos)))
        self.video_host = VideoHost(self.video_widget)
        self.audio_stage = AudioStage()
        self.video_stack.addWidget(self.empty_state)
        self.video_stack.addWidget(self.video_host)
        self.video_stack.addWidget(self.audio_stage)
        self.video_stack.setCurrentWidget(self.empty_state)
        box.addWidget(self.holder, 1)

        # Floating click-through subtitle overlay. It is a top-level see-through window laid over
        # the picture, NOT a widget in this layout, so it can never squeeze or shift the video.
        # It stays unmapped (no native window) until the first cue has to be shown.
        self.sub_strip = FloatingSubtitleOverlay(self)
        return frame

    def _build_playlist_popup(self):
        popup = PlaylistPopup(self)
        popup.play_requested.connect(self.play_from_list)
        popup.context_requested.connect(self.show_item_menu)
        popup.clear_requested.connect(self.clear_playlist)
        popup.shuffle_toggled.connect(self.set_shuffle)
        popup.reordered.connect(self.on_reordered)
        popup.closed.connect(lambda: self.playlist_button.set_checked_silently(False))
        return popup

    def _build_controls(self):
        bottom = QFrame()
        bottom.setObjectName("bottom")
        layout = self.bottom_layout = QVBoxLayout(bottom)
        layout.setContentsMargins(14, 7, 14, 7)
        layout.setSpacing(2)

        timeline = QHBoxLayout()
        timeline.setSpacing(8)
        self.current_time = QLabel("00:00")
        self.current_time.setObjectName("time")
        self.current_time.setMinimumWidth(46)
        self.current_time.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.position_slider = SeekBar(format_time)
        self.position_slider.setRange(0, 0)
        self.position_slider.sliderMoved.connect(lambda value: self.set_position(value, user=True))
        self.position_slider.wheelStep.connect(lambda steps: self.seek_by(steps * 5000))
        self.duration_time = ClickLabel("00:00")
        self.duration_time.setObjectName("time")
        self.duration_time.setMinimumWidth(46)
        self.duration_time.setToolTip("Click to switch between the total and the time remaining")
        self.duration_time.clicked.connect(self.toggle_remaining)
        timeline.addWidget(self.current_time)
        timeline.addWidget(self.position_slider, 1)
        timeline.addWidget(self.duration_time)
        layout.addLayout(timeline)

        row = QHBoxLayout()
        row.setSpacing(2)
        self.prev_button = IconButton("prev", "Previous video (P)", size=(30, 30), icon_px=16)
        self.prev_button.clicked.connect(self.previous_video)
        self.skip_back = IconButton("back10", "Back 10 seconds (J)", size=(30, 30), icon_px=16)
        self.skip_back.clicked.connect(lambda: self.seek_by(-10000))
        self.play_button = PlayButton("Play or pause (Space)")
        self.play_button.set_diameter(40)
        self.play_button.clicked.connect(self.toggle_playback)
        self.skip_fwd = IconButton("fwd10", "Forward 10 seconds (K)", size=(30, 30), icon_px=16)
        self.skip_fwd.clicked.connect(lambda: self.seek_by(10000))
        self.next_button = IconButton("next", "Next video (N)", size=(30, 30), icon_px=16)
        self.next_button.clicked.connect(self.next_video)
        self.stop_button = IconButton("stop", "Stop", size=(30, 30), icon_px=15)
        self.stop_button.clicked.connect(self.stop_playback)
        for widget in (self.prev_button, self.skip_back, self.play_button, self.skip_fwd, self.next_button, self.stop_button):
            row.addWidget(widget)
        row.addStretch(1)

        self.loop_chip = IconButton(None, "A–B loop is on. Click to clear it (B)", size=None, kind="pill", text="A–B")
        self.loop_chip.setFixedHeight(26)
        self.loop_chip.clicked.connect(self.clear_ab_loop)
        self.loop_chip.hide()
        self.speed_button = IconButton(None, "Playback speed (< and >)", size=None, kind="pill", text="1×", trailing="chevron_up")
        self.speed_button.setFixedHeight(26)
        self.speed_button.setCheckable(True)
        self.speed_button.clicked.connect(self.toggle_speed_popup)
        self.repeat_button = IconButton("repeat", "Repeat: off (R)", size=(30, 30), icon_px=16, idle="muted")
        self.repeat_button.clicked.connect(self.cycle_repeat)
        self.shuffle_button = IconButton("shuffle", "Shuffle (S)", size=(30, 30), icon_px=16, idle="muted")
        self.shuffle_button.setCheckable(True)
        self.shuffle_button.clicked.connect(lambda: self.set_shuffle(self.shuffle_button.isChecked()))
        self.subtitle_button = IconButton("cc", "Subtitles (C)", size=(30, 30), icon_px=16, idle="muted")
        self.subtitle_button.clicked.connect(self.show_subtitle_menu)
        for widget in (self.loop_chip, self.speed_button, self.repeat_button, self.shuffle_button, self.subtitle_button):
            row.addWidget(widget)
        row.addSpacing(8)

        self.volume_button = IconButton("volume", "Mute or restore volume (M)", size=(30, 30), icon_px=16)
        self.volume_button.clicked.connect(self.toggle_mute)
        self.volume_slider = VolumeSlider()
        self.volume_slider.setToolTip("Volume (↑ and ↓, or the mouse wheel)")
        self.volume_slider.setRange(0, 100)
        self.volume_slider.valueChanged.connect(self.set_volume)
        self.volume_slider.wheelStep.connect(lambda steps: self.nudge_volume(steps * 5))
        self.volume_value = QLabel("65%")
        self.volume_value.setObjectName("time")
        self.volume_value.setMinimumWidth(36)
        row.addWidget(self.volume_button)
        row.addWidget(self.volume_slider)
        row.addWidget(self.volume_value)
        row.addSpacing(8)

        self.mini_button = IconButton("pip", "Mini player: a small window in the corner (I)", size=(30, 30), icon_px=16)
        self.mini_button.clicked.connect(self.toggle_mini_player)
        self.fullscreen_button = IconButton("fullscreen", "Full screen (F)", size=(30, 30), icon_px=16)
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        self.more_button = IconButton("more", "More options (or right-click the picture)", size=(30, 30), icon_px=16)
        self.more_button.clicked.connect(lambda: self.show_main_menu())
        row.addWidget(self.mini_button)
        row.addWidget(self.fullscreen_button)
        row.addWidget(self.more_button)
        layout.addLayout(row)
        # hidden in the small full screen bar
        self.compact_hidden = [self.stop_button, self.repeat_button, self.shuffle_button, self.volume_value]
        return bottom

    def _build_status(self):
        bar = QWidget()
        bar.setFixedHeight(18)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(14)
        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("status")
        self.info_label = QLabel("")
        self.info_label.setObjectName("info")
        self.hint_label = ClickLabel("F1  ·  Keyboard shortcuts")
        self.hint_label.setObjectName("hint")
        self.hint_label.clicked.connect(self.show_shortcuts)
        # the sleep timer's countdown (hidden while no timer is set; click it for the presets)
        self.sleep_label = ClickLabel("")
        self.sleep_label.setObjectName("info")
        self.sleep_label.setToolTip("Sleep timer: click to change or switch it off")
        self.sleep_label.hide()
        layout.addWidget(self.status_label)
        layout.addWidget(self.info_label)
        layout.addStretch()
        layout.addWidget(self.sleep_label)
        layout.addWidget(self.hint_label)
        return bar

    def set_compact(self, on):
        """The small control bar used when the interface is hidden: only the essentials."""
        for widget in self.compact_hidden:
            widget.setVisible(not on)
        self.play_button.set_diameter(34 if on else 40)
        self.bottom_layout.setContentsMargins(*((12, 5, 12, 5) if on else (14, 7, 14, 7)))
        self.bottom.layout().activate()

    # ------------------------------------------------------------ themes
    def show_theme_menu(self):
        menu = make_menu(self)
        for name, palette in THEMES.items():
            is_active = (name == self.theme_name)
            label = f"✓  {name}" if is_active else f"    {name}"
            act = QAction(_make_theme_swatch_icon(palette["accent"], active=is_active), label, menu)
            act.triggered.connect(lambda checked=False, n=name: self.apply_theme(n))
            menu.addAction(act)
        pos = self.theme_switch.mapToGlobal(QPoint(0, self.theme_switch.height() + 6))
        menu.exec_(pos)

    def apply_theme(self, name, save=True, animate=True):
        if name not in THEMES:
            name = "Normal"
        old = None
        if animate and name != self.theme_name and Motion.enabled and self.isVisible() and not self.isMinimized():
            old = self.centralWidget().grab()  # the old look, faded out over the new one
        self.theme_name = name
        C.update(THEMES[name])
        self.setStyleSheet(build_style())
        self.refresh_theme()
        if old is not None:
            self.fx.crossfade(old)
        if save:
            self.settings.setValue("theme", name)
            self.toast("%s theme" % name)

    def cycle_theme(self):
        names = list(THEMES)
        self.apply_theme(names[(names.index(self.theme_name) + 1) % len(names)])

    def refresh_theme(self):
        self.sync_frame_theme()      # Windows 11 corners / border colour, window control buttons
        seal = bool(C.get("seal"))
        glyph = str(C.get("glyph", "") or "")
        self.logo.clear()
        if glyph:
            self.logo.setText(glyph)
        elif seal:
            self.logo.setText("光")
        else:
            self.logo.setPixmap(make_icon("play", C["ink"]).pixmap(12, 12))

        self.theme_switch.refresh_metrics()
        self.theme_switch.set_current(self.theme_name, animate=self.isVisible())
        self.empty_state.set_theme(seal)
        for wrap in (self.header_wrap, self.status_wrap):
            wrap.refit()
        self.bottom_wrap.refit()

        # Custom-painted elements instantly adopt the new theme's corner geometry and borders
        for widget in (
            self.header,
            self.bottom,
            self.stage_frame,
            self.play_button,
            self.position_slider,
            self.volume_slider,
            self.theme_switch,
            self.playlist_button,
            self.open_button,
            self.speed_button,
            self.sub_strip,
            self.audio_stage,
        ):
            widget.update()

        self.playlist_popup.list.viewport().update()
        self.apply_stage_clip()   # the new theme may have a different corner radius
        self.update()

    def apply_stage_clip(self):
        """Clip the picture to the stage frame's rounded inner edge in the normal window, and
        drop every clip in full screen / cinema mode so the video runs edge to edge.

        Two masks are needed: the holder's clips the painted views (welcome screen, audio stage,
        visualizer); the native video surface gets its own window region from VideoHost, because
        a native window ignores both style sheets and the masks of non-native parents. Both are
        rebuilt only on resize, theme switch or mode change, never per frame."""
        # full screen, cinema mode and the borderless mini player all run the picture edge to edge
        immersive = bool(getattr(self, "_immersive", False)) or bool(getattr(self, "_mini", False))
        self.stage_frame.set_square(immersive)
        radius = 0.0 if immersive else self.stage_frame.inner_radius()
        self.holder.set_corner_radius(radius)
        self.video_host.set_corner_radius(radius)

    # ------------------------------------------------------------ small panels
    def _pin_toggled(self, on):
        self.pin_button.set_icon("pin")
        self.setWindowFlag(Qt.WindowStaysOnTopHint, on)
        self.show()

    def toggle_pin(self):
        self.pin_button.setChecked(not self.pin_button.isChecked())

    def toggle_playlist(self):
        popup = self.playlist_popup
        if popup.isVisible():
            popup.close_animated()
            return
        if time.monotonic() - popup.closed_at < 0.25:
            self.playlist_button.set_checked_silently(False)  # the same click already closed it
            return
        width = PlaylistPopup.WIDTH
        height = min(470, max(250, self.height() - 150))
        central = self.centralWidget()
        if self.immersive:
            pos = central.mapToGlobal(QPoint(central.width() - width - 28, 28))
        else:
            button = self.playlist_button
            pos = button.mapToGlobal(QPoint(button.width() - width, button.height() + 8))
        popup.open_at(pos, QSize(width, height))
        self.playlist_button.set_checked_silently(True)
        if 0 <= self.current_index < popup.list.count():
            popup.list.scrollToItem(popup.list.item(self.current_index))

    def toggle_speed_popup(self):
        popup = self.speed_popup
        if popup.isVisible():
            popup.close_animated()
            return
        if time.monotonic() - popup.closed_at < 0.25:
            self.speed_button.set_checked_silently(False)
            return
        popup.set_current(self.speed)
        popup.frame.layout().activate()
        size = popup.frame.sizeHint()
        button = self.speed_button
        top_left = button.mapToGlobal(QPoint(button.width() // 2 - size.width() // 2, -size.height() - 12))
        screen = QApplication.screenAt(button.mapToGlobal(QPoint(0, 0))) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        top_left.setX(max(area.left() + 8, min(top_left.x(), area.right() - size.width() - 8)))
        popup.open_at(top_left, size)
        self.speed_button.set_checked_silently(True)

    def show_shortcuts(self):
        sheet = self.shortcuts_sheet
        if sheet.isVisible():
            sheet.close_animated()
            return
        central = self.centralWidget()
        area = central.rect()
        area.moveTopLeft(central.mapToGlobal(QPoint(0, 0)))
        self.fx.dim(1.0, 220)
        sheet.open_centered(area)

    def show_main_menu(self, global_pos=None):
        menu = make_menu(self)
        populate_main_menu(self, menu)
        if global_pos is None:
            popup_above(menu, self.more_button, "right")
        else:
            menu.exec_(global_pos)

    def show_subtitle_menu(self):
        menu = make_menu(self)
        populate_subtitle_menu(self, menu)
        popup_above(menu, self.subtitle_button, "left")

    def show_item_menu(self, row, global_pos):
        from .menus import populate_item_menu

        menu = make_menu(self.playlist_popup)
        populate_item_menu(self, menu, row)
        menu.exec_(global_pos)