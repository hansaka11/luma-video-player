"""Keyboard bindings, kept in one table so the app and the help sheet cannot drift apart."""

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import QShortcut

# (key sequence, VideoPlayer method name, arguments...)
BINDINGS = [
    ("Ctrl+O", "open_file"),
    ("Ctrl+Shift+O", "open_folder"),
    ("Space", "toggle_playback"),
    ("F", "toggle_fullscreen"),
    ("Escape", "escape"),
    ("Left", "seek_by", -5000),
    ("Right", "seek_by", 5000),
    ("Shift+Left", "seek_by", -1000),
    ("Shift+Right", "seek_by", 1000),
    ("Ctrl+Left", "seek_by", -30000),
    ("Ctrl+Right", "seek_by", 30000),
    ("J", "seek_by", -10000),
    ("K", "seek_by", 10000),
    ("Home", "jump_to_fraction", 0.0),
    ("End", "seek_to_end"),
    ("Up", "nudge_volume", 5),
    ("Down", "nudge_volume", -5),
    ("M", "toggle_mute"),
    ("C", "toggle_subtitles"),
    ("Z", "change_sub_delay", -100),
    ("X", "change_sub_delay", 100),
    ("T", "cycle_theme"),
    ("H", "toggle_cinema"),
    ("A", "cycle_aspect"),
    ("B", "toggle_ab_loop"),
    ("N", "next_video"),
    ("P", "previous_video"),
    ("R", "cycle_repeat"),
    ("S", "toggle_shuffle"),
    ("L", "toggle_playlist"),
    ("]", "change_speed", 1),
    ("[", "change_speed", -1),
    ("Backspace", "reset_speed"),
    ("F1", "show_shortcuts"),
    ("?", "show_shortcuts"),
    ("Ctrl+S", "take_screenshot"),
    ("I", "toggle_mini_player"),
    ("Alt+M", "toggle_mini_player"),
    ("Ctrl+B", "add_bookmark"),
    ("Ctrl+Shift+B", "add_named_bookmark"),
    (".", "next_frame"),
    (",", "previous_frame"),
    ("Ctrl+0", "reset_zoom"),
    ("Ctrl+=", "zoom_in"),
    ("Ctrl++", "zoom_in"),
    ("Ctrl+-", "zoom_out"),
] + [(str(n), "jump_to_fraction", n / 10.0) for n in range(1, 10)] + [("0", "jump_to_fraction", 0.0)]

# the help sheet: two columns of (section, [(key caps, what it does), ...])
SHEET = [
    [
        ("Playback", [
            ("Space", "Play / pause"),
            ("J K", "Back / forward 10 s"),
            ("← →", "Back / forward 5 s"),
            ("Shift ← →", "Back / forward 1 s"),
            ("Ctrl ← →", "Back / forward 30 s"),
            ("0 – 9", "Jump to 0 – 90 % of the video"),
            ("Home End", "Go to the start / end"),
            ("[ ]", "Slower / faster"),
            ("Backspace", "Back to normal speed"),
            ("B", "Loop a section (press for A, then B)"),
            (", .", "Back / forward one frame"),
            ("Ctrl B", "Bookmark this scene (Shift: name it)"),
        ]),
        ("Playlist", [
            ("N P", "Next / previous video"),
            ("R", "Repeat: off, playlist, one video"),
            ("S", "Shuffle"),
            ("L", "Show the playlist"),
        ]),
    ],
    [
        ("Sound and subtitles", [
            ("↑ ↓", "Volume up / down"),
            ("M", "Mute"),
            ("C", "Subtitles on / off (or load a file)"),
            ("Z X", "Subtitles earlier / later"),
        ]),
        ("Window", [
            ("F", "Full screen (or double-click)"),
            ("Esc", "Leave full screen"),
            ("H", "Hide the interface"),
            ("I", "Mini player in the corner"),
            ("A", "Aspect: Fit, 16:9, 21:9, 4:3, Stretch"),
            ("Ctrl ± 0", "Zoom in / out, reset (or Ctrl + wheel)"),
            ("Ctrl S", "Screenshot of the frame"),
            ("T", "Switch theme"),
            ("Ctrl O", "Open videos"),
            ("Ctrl Shift O", "Add a folder"),
            ("F1", "This sheet"),
        ]),
    ],
]

SHEET_TIP = ("Mouse: click plays or pauses, the wheel changes the volume, Ctrl + wheel zooms "
             "(drag to pan), right-click opens every option.")


def bind_shortcuts(window):
    """Create an application-wide QShortcut for every binding and return them."""
    shortcuts = []
    for seq, name, *args in BINDINGS:
        shortcut = QShortcut(QKeySequence(seq), window)
        shortcut.setContext(Qt.ApplicationShortcut)
        method = getattr(window, name)
        shortcut.activated.connect(lambda m=method, a=tuple(args): m(*a))
        shortcuts.append(shortcut)
    return shortcuts
