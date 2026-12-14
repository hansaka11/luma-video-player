"""The menus: everything in one place, reachable from the right-click menu or the ... button."""

import os
from functools import partial

from PyQt5.QtCore import QPoint, Qt
from PyQt5.QtGui import QIcon, QPixmap
from PyQt5.QtWidgets import QMenu, QSystemTrayIcon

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


def populate_embedded_subtitles(p, menu):
    """mpv's own subtitle tracks (embedded in an .mkv, or picked up next to the file)."""
    tracks = p.media_player.subtitleTracks()
    add_item(menu, "Off", partial(p.select_embedded_subtitle, None), checked=p._embedded_sid is None)
    if not tracks:
        add_item(menu, "This video has no embedded subtitles", lambda: None, enabled=False)
        return
    menu.addSeparator()
    for index, track in enumerate(tracks, 1):
        add_item(menu, p.track_label(track, index), partial(p.select_embedded_subtitle, track["id"]),
                 checked=track["id"] == p._embedded_sid)


def populate_audio_tracks(p, menu):
    tracks = p.media_player.audioTracks()
    if not tracks:
        add_item(menu, "No audio track", lambda: None, enabled=False)
        return
    for index, track in enumerate(tracks, 1):
        add_item(menu, p.track_label(track, index), partial(p.select_audio_track, track["id"]),
                 checked=track["selected"])


def populate_sleep_menu(p, menu):
    from .features import SLEEP_CHOICES   # local import: features imports this module's neighbours

    current = p._sleep_mode
    if current is not None:
        head = menu.addAction("Pausing in %s" % p.sleep_remaining_text())
        head.setIcon(_blank())
        head.setEnabled(False)
        menu.addSeparator()
    for choice, label in SLEEP_CHOICES:
        add_item(menu, label, partial(p.set_sleep_timer, choice), checked=current == choice)
    add_item(menu, "Off", partial(p.set_sleep_timer, None), checked=current is None)
    menu.addSeparator()
    add_item(menu, "Close Luma when it ends", p.toggle_sleep_close, checked=p.sleep_close)


def populate_subtitle_menu(p, menu):
    has = p.track is not None
    head = menu.addAction(p.sub_name or "No subtitles loaded")
    head.setIcon(_blank())
    head.setEnabled(False)
    menu.addSeparator()
    add_item(menu, "Load subtitle file…", p.load_subtitle_dialog)
    add_item(menu, "Show subtitles", p.toggle_subtitles, "C", checked=has and p.subs_enabled, enabled=has)
    populate_embedded_subtitles(p, add_submenu(menu, "Embedded subtitles"))
    menu.addSeparator()
    shifted = has or p._embedded_sub_active()
    delay = "  ·  now %+.1f s" % (p.sub_delay / 1000.0) if p.sub_delay else ""
    add_item(menu, "Earlier (−0.1 s)", p.sub_delay_earlier, "G", enabled=shifted)
    add_item(menu, "Later (+0.1 s)", p.sub_delay_later, "H", enabled=shifted)
    add_item(menu, "Earlier (−0.5 s)", p.sub_delay_earlier_big, "Shift+G", enabled=shifted)
    add_item(menu, "Later (+0.5 s)", p.sub_delay_later_big, "Shift+H", enabled=shifted)
    add_item(menu, "Reset Subtitle Delay" + delay, p.reset_sub_delay, enabled=shifted and p.sub_delay != 0)
    add_item(menu, "Bigger text", partial(p.change_sub_size, 1), enabled=has)
    add_item(menu, "Smaller text", partial(p.change_sub_size, -1), enabled=has)
    menu.addSeparator()
    add_item(menu, "Remove subtitles", p.clear_subtitles, enabled=has)


def populate_sound_menu(p, menu):
    add_item(menu, "Equalizer…", p.toggle_equalizer)
    add_item(menu, "Night Mode (Dialogue Boost)", p.toggle_night_mode, checked=p.night_mode_on())
    add_item(menu, "Smooth Track Fade", p.toggle_track_fade, checked=p.track_fade)
    menu.addSeparator()
    add_item(menu, "Synced Lyrics (music)", p.toggle_lyrics, "L", checked=p.lyrics_on)


def populate_bookmarks_menu(p, menu):
    from .util import format_time

    has_media = bool(p._media_key())
    add_item(menu, "Bookmark this scene", p.add_bookmark, "Ctrl+B", enabled=has_media)
    add_item(menu, "Bookmark with a name…", p.add_named_bookmark, "Ctrl+Shift+B", enabled=has_media)
    marks = p.bookmarks()
    if not marks:
        menu.addSeparator()
        add_item(menu, "No bookmarks in this video yet", lambda: None, enabled=False)
        return
    menu.addSeparator()
    for ms, label in marks:
        add_item(menu, "%s   %s" % (format_time(ms), label), partial(p.jump_to_bookmark, ms))
    menu.addSeparator()
    remove = add_submenu(menu, "Delete a bookmark")
    for ms, label in marks:
        add_item(remove, "%s   %s" % (format_time(ms), label), partial(p.delete_bookmark, ms))
    add_item(menu, "Clear all bookmarks", p.clear_bookmarks)


def populate_main_menu(p, menu):
    playing = p.is_playing()
    has_video = bool(p.media_player._active_file) and not p.media_player.isAudioOnly()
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
    populate_audio_tracks(p, add_submenu(menu, "Audio track"))
    populate_sound_menu(p, add_submenu(menu, "Sound"))
    speed = add_submenu(menu, "Playback speed")
    for rate in SPEEDS:
        add_item(speed, "%g×" % rate, partial(p.set_speed, rate), checked=abs(rate - p.speed) < 1e-6)
    picture = add_submenu(menu, "Picture")
    for index, (name, _kind, _ratio) in enumerate(ASPECTS):
        add_item(picture, name, partial(p.set_aspect, index), checked=index == p.aspect_idx, hint="A" if index == 0 else "")
    picture.addSeparator()
    zoomed = p.video_host.zoom() > 1.0
    add_item(picture, "Zoom in", p.zoom_in, "Ctrl+Wheel")
    add_item(picture, "Zoom out", p.zoom_out, enabled=zoomed)
    add_item(picture, "Reset zoom (%.1f×)" % p.video_host.zoom() if zoomed else "Reset zoom", p.reset_zoom, "Ctrl+0", enabled=zoomed)
    picture.addSeparator()
    add_item(picture, "Next frame", p.next_frame, ".", enabled=has_video)
    add_item(picture, "Previous frame", p.previous_frame, ",", enabled=has_video)
    picture.addSeparator()
    add_item(picture, "Brightness, contrast, saturation…", p.show_picture_adjust)
    add_item(picture, "HDR Tone Mapping (BT.2390)", p.toggle_hdr_tone_mapping, checked=p.hdr_tone)
    add_item(menu, "Take screenshot", p.take_screenshot, "Ctrl+S")
    add_item(menu, "Open screenshots folder", p.open_captures_folder)
    repeat = add_submenu(menu, "Repeat")
    for mode, label in REPEAT_NAMES.items():
        add_item(repeat, label.capitalize(), partial(p.set_repeat, mode), checked=mode == p.repeat_mode, hint="R" if mode == 0 else "")
    add_item(menu, "Shuffle", p.toggle_shuffle, "S", checked=p.shuffle)
    loop = add_submenu(menu, "Loop a section (A–B)" + ("  ·  on" if p.loop_b is not None else ""))
    has_media = bool(p.media_player._active_file)
    add_item(loop, "Set Loop A here", p.mark_loop_a, "[", checked=p.loop_a is not None, enabled=has_media)
    add_item(loop, "Set Loop B here", p.mark_loop_b, "]", checked=p.loop_b is not None, enabled=has_media and p.loop_a is not None)
    add_item(loop, "Clear the loop", p.clear_loop_key, "\\", enabled=p.loop_a is not None)
    add_item(loop, "A, then B, then clear", p.toggle_ab_loop, "B", enabled=has_media)
    marks = p.bookmarks()
    populate_bookmarks_menu(p, add_submenu(menu, "Bookmarks" + ("  ·  %d" % len(marks) if marks else "")))
    populate_sleep_menu(p, add_submenu(menu, "Sleep timer" + ("  ·  %s" % p.sleep_remaining_text() if p._sleep_mode is not None else "")))
    menu.addSeparator()
    add_item(menu, "Mini player", p.toggle_mini_player, "I", checked=p._mini)
    add_item(menu, "Hide the interface", p.toggle_cinema, "Ctrl+H", checked=p.cinema)
    add_item(menu, "Ambient Cinema Glow", p.toggle_ambient_glow, checked=p.ambient_on)
    add_item(menu, "Always on top", p.toggle_pin, checked=p.pin_button.isChecked())
    theme = add_submenu(menu, "Theme")
    for name in THEMES:
        add_item(theme, name, partial(p.apply_theme, name), checked=name == p.theme_name, hint="T" if name == "Normal" else "")
    from .features import RESUME_MODES, VIS_MODES

    visual = add_submenu(menu, "Visualizer style")
    for key, label in VIS_MODES:
        add_item(visual, label, partial(p.set_visualizer_mode, key), checked=key == p.vis_mode)
    add_item(menu, "Smooth animations", p.toggle_animations, checked=Motion.enabled)
    options = add_submenu(menu, "Player options")
    add_item(options, "Queue the next episodes automatically", p.toggle_series_queue, checked=p.series_queue)
    add_item(options, "Offer YouTube links from the clipboard", p.toggle_clipboard_watch, checked=p.clipboard_watch)
    add_item(options, "Minimize to the system tray", p.toggle_tray_minimize, checked=p.tray_minimize,
             enabled=QSystemTrayIcon.isSystemTrayAvailable())
    resume = add_submenu(menu, "Resume playback")
    current = p.resume_mode if p.resume_enabled else "off"
    for key, label in RESUME_MODES:
        add_item(resume, label, partial(p.set_resume_mode, key), checked=key == current)
    resume.addSeparator()
    add_item(resume, "Only videos longer than 5 minutes", lambda: None, enabled=False)
    menu.addSeparator()
    add_item(menu, "Keyboard shortcuts", p.show_shortcuts, "F1")


def populate_item_menu(p, menu, row):
    add_item(menu, "Play", partial(p.play_from_list, row))
    add_item(menu, "Show in folder", partial(p.reveal_in_folder, row))
    menu.addSeparator()
    add_item(menu, "Remove from playlist", partial(p.remove_at, row))
