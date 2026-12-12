"""The menus: everything in one place, reachable from the right-click menu or the ... button."""

import os
from functools import partial

from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QIcon, QPixmap
from PyQt5.QtWidgets import QMenu

from .config import ASPECTS, REPEAT_NAMES, SPEEDS
from .icons import make_icon
from .motion import Motion
from .theme import C, THEMES


def make_menu(parent):
    """A menu with real rounded corners (translucent frameless window)."""
    menu = QMenu(parent)
    menu.setAttribute(Qt.WA_TranslucentBackground)
    menu.setWindowFlags(menu.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
    return menu


def _blank():
    pm = QPixmap(18, 18)
    pm.fill(Qt.transparent)
    return QIcon(pm)


def add_item(menu, text, callback, hint="", checked=None, enabled=True):
    """One menu row. A tick sits in the left gutter when `checked`; `hint` is the right-hand key."""
    label = text.replace("&", "&&") + ("\t" + hint if hint else "")
    action = menu.addAction(label)
    action.setIcon(make_icon("check", C["accent"]) if checked else _blank())
    action.setEnabled(enabled)
    action.triggered.connect(lambda _=False, cb=callback: cb())
    return action


def add_submenu(menu, text):
    sub = make_menu(menu)
    sub.setTitle(text)
    menu.addMenu(sub)
    sub.menuAction().setIcon(_blank())
    return sub


def popup_above(menu, widget, align="left"):
    """Open `menu` just above `widget` (the controls sit at the bottom of the window)."""
    size = menu.sizeHint()
    x = widget.width() - size.width() if align == "right" else 0
    menu.exec_(widget.mapToGlobal(QPoint(x, 0)) - QPoint(0, size.height() + 8))


def populate_subtitle_menu(p, menu):
    has = p.track is not None
    head = menu.addAction(p.sub_name or "No subtitles loaded")
    head.setIcon(_blank())
    head.setEnabled(False)
    menu.addSeparator()
    add_item(menu, "Load subtitle file…", p.load_subtitle_dialog)
    add_item(menu, "Show subtitles", p.toggle_subtitles, "C", checked=has and p.subs_enabled, enabled=has)
    menu.addSeparator()
    add_item(menu, "Show earlier (−0.5 s)", partial(p.change_sub_delay, -500), enabled=has)
    add_item(menu, "Show later (+0.5 s)", partial(p.change_sub_delay, 500), enabled=has)
    add_item(menu, "Reset timing", partial(p.change_sub_delay, None), enabled=has)
    add_item(menu, "Bigger text", partial(p.change_sub_size, 1), enabled=has)
    add_item(menu, "Smaller text", partial(p.change_sub_size, -1), enabled=has)
    menu.addSeparator()
    add_item(menu, "Remove subtitles", p.clear_subtitles, enabled=has)


def populate_main_menu(p, menu):
    playing = p.is_playing()
    add_item(menu, "Pause" if playing else "Play", p.toggle_playback, "Space")
    menu.addSeparator()
    add_item(menu, "Open media…", p.open_file, "Ctrl+O")
    add_item(menu, "Add a folder…", p.open_folder, "Ctrl+Shift+O")
    recent = add_submenu(menu, "Open recent")
    paths = p.library.recent_existing()[:8]
    if paths:
        for path in paths:
            add_item(recent, os.path.basename(path), partial(p.open_recent, path))
        recent.addSeparator()
        add_item(recent, "Clear this list", p.clear_recent)
    else:
        add_item(recent, "Nothing here yet", lambda: None, enabled=False)
    menu.addSeparator()
    populate_subtitle_menu(p, add_submenu(menu, "Subtitles"))
    speed = add_submenu(menu, "Playback speed")
    for rate in SPEEDS:
        add_item(speed, "%g×" % rate, partial(p.set_speed, rate), checked=abs(rate - p.speed) < 1e-6)
    picture = add_submenu(menu, "Picture")
    for index, (name, _) in enumerate(ASPECTS):
        add_item(picture, name, partial(p.set_aspect, index), checked=index == p.aspect_idx, hint="A" if index == 0 else "")
    repeat = add_submenu(menu, "Repeat")
    for mode, label in REPEAT_NAMES.items():
        add_item(repeat, label.capitalize(), partial(p.set_repeat, mode), checked=mode == p.repeat_mode, hint="R" if mode == 0 else "")
    add_item(menu, "Shuffle", p.toggle_shuffle, "S", checked=p.shuffle)
    add_item(menu, "Loop a section (A–B)", p.toggle_ab_loop, "B", checked=p.loop_a is not None)
    menu.addSeparator()
    add_item(menu, "Hide the interface", p.toggle_cinema, "H", checked=p.cinema)
    add_item(menu, "Always on top", p.toggle_pin, checked=p.pin_button.isChecked())
    theme = add_submenu(menu, "Theme")
    for name in THEMES:
        add_item(theme, name, partial(p.apply_theme, name), checked=name == p.theme_name, hint="T" if name == "Normal" else "")
    add_item(menu, "Smooth animations", p.toggle_animations, checked=Motion.enabled)
    add_item(menu, "Resume where I left off", p.toggle_resume, checked=p.resume_enabled)
    menu.addSeparator()
    add_item(menu, "Keyboard shortcuts", p.show_shortcuts, "F1")


def populate_item_menu(p, menu, row):
    add_item(menu, "Play", partial(p.play_from_list, row))
    add_item(menu, "Show in folder", partial(p.reveal_in_folder, row))
    menu.addSeparator()
    add_item(menu, "Remove from playlist", partial(p.remove_at, row))
