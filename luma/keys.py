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
    ("G", "sub_delay_earlier"),
    ("H", "sub_delay_later"),
    ("Shift+G", "sub_delay_earlier_big"),
    ("Shift+H", "sub_delay_later_big"),
    ("T", "cycle_theme"),
    ("Ctrl+H", "toggle_cinema"),
    ("A", "cycle_aspect"),
    ("B", "toggle_ab_loop"),
    ("N", "next_video"),
    ("P", "previous_video"),
    ("R", "cycle_repeat"),
    ("S", "toggle_shuffle"),
    ("Ctrl+L", "toggle_playlist"),
    ("L", "toggle_lyrics"),
    ("[", "mark_loop_a"),
    ("]", "mark_loop_b"),
    ("\\", "clear_loop_key"),
    (">", "change_speed", 1),
    ("<", "change_speed", -1),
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

# the help sheet (F1 / ?): columns of (section, [(key caps, what it does), ...]); key caps are
# separated by spaces. Every binding above, and the few shortcuts that live elsewhere (Ctrl+Y and
# Ctrl+U in window.py, E for the equalizer, Ctrl+F in the playlist, Enter on the resume prompt),
# appears here: tests check that nothing is missing.
SHEET = [
    [
        ("Playback", [
            ("Space", "Play / pause"),
            ("← →", "Back / forward 5 s"),
            ("Shift ← →", "Back / forward 1 s"),
            ("Ctrl ← →", "Back / forward 30 s"),
            ("J K", "Back / forward 10 s"),
            (", .", "One frame back / forward (pauses)"),
            ("0 – 9", "Jump to 0 – 90 % of the video"),
            ("Home End", "Go to the start / end"),
            ("< >", "Slower / faster"),
            ("Backspace", "Normal speed"),
            ("[ ] \\", "Loop: set A, set B, clear"),
            ("B", "Loop with one key: A, B, clear"),
        ]),
    ],
    [
        ("Video & View", [
            ("F", "Full screen (or double-click)"),
            ("Esc", "Leave full screen, close a panel"),
            ("A", "Aspect: Auto, 16:9, 21:9, 4:3, Stretch"),
            ("Ctrl Wheel", "Zoom the picture (drag to pan)"),
            ("Ctrl + −", "Zoom in / out"),
            ("Ctrl 0", "Reset zoom and pan"),
            ("Ctrl S", "Screenshot of the frame"),
            ("I", "Mini player (also Alt + M)"),
            ("Ctrl H", "Hide the interface"),
            ("T", "Next theme"),
        ]),
        ("Window & Tools", [
            ("Ctrl O", "Open files"),
            ("Ctrl Shift O", "Add a folder"),
            ("Ctrl Y", "YouTube search and links"),
            ("Ctrl U", "Check for updates"),
            ("F1 ?", "This sheet"),
        ]),
    ],
    [
        ("Subtitles & Audio", [
            ("C", "Subtitles on / off (or load a file)"),
            ("G H", "Subtitles 0.1 s earlier / later"),
            ("Shift G H", "Subtitles 0.5 s earlier / later"),
            ("↑ ↓", "Volume up / down"),
            ("M", "Mute / unmute"),
            ("E", "Equalizer"),
            ("L", "Synced lyrics on / off (music)"),
        ]),
        ("Playlists & Bookmarks", [
            ("N P", "Next / previous"),
            ("R", "Repeat: off, playlist, one"),
            ("S", "Shuffle"),
            ("Ctrl L", "Playlist (Ctrl + F searches it)"),
            ("Ctrl B", "Bookmark this scene"),
            ("Ctrl Shift B", "Bookmark it with a name"),
        ]),
    ],
]

SHEET_TIP = ("Mouse: click plays or pauses, double-click goes full screen, the wheel changes the volume, "
             "Ctrl + wheel zooms. Z / X also nudge subtitles, Enter accepts the Resume prompt.")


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
