# Luma Player 🎬

Luma Player is a sleek, lightweight media player built with Python, PyQt5 and libmpv (`python-mpv`). Everything is animated, nothing gets in your way, and every action has a key, a click and a menu entry, so it is easy to pick up and quick to use every day.

Developed by Hansaka Nethmina.

## ✨ Features

**Easy to use**
* **Drop anything.** Drag videos, music, folders or subtitle files onto the window. Hold `Shift` while dropping to add to the playlist without interrupting what is playing.
* **Resume where you left off.** Reopen a video and it carries on from where you stopped (for videos longer than 30 seconds). The start screen lists *Continue watching* with a progress line, and the playlist shows how far you got in each video.
* **Press `F1` or `?` any time** for a one-page keyboard cheat sheet. Every button has a tooltip with its key.
* **One-click everything.** Click the picture to play or pause, double-click for full screen, scroll to change the volume, right-click for every option.
* **Remembers your setup:** theme, volume, repeat, shuffle, picture mode, subtitle size, equalizer, window size and position.
* **Open from the command line:** `python player.py movie.mp4 "D:\Series"`.

**Playback**
* Plays practically any video or audio file, because libmpv does the decoding (`.mp4 .mkv .avi .mov .webm .flv .ts` … and `.mp3 .flac .wav .ogg .m4a .opus` …).
* **Speed** 0.25× to 3× from a popover or with `[` and `]`. `Backspace` returns to normal.
* **A–B loop:** press `B` for the start, again for the end, a third time to clear.
* **Playlist:** drag rows to reorder, right-click for *Play / Show in folder / Remove*. **Repeat** (off, playlist, one video) and **Shuffle** that never repeats until everything has played.
* **Picture:** *Fit* (letterbox) or *Fill* (crop to cover the window).
* **Cinema mode** (`H`) hides the interface in a normal window; **full screen** (`F`) adds an auto-hiding floating control bar and a hairline progress strip.
* **Always on top** pin, and the screen stays awake while a video plays (Windows).
* Click the duration label to switch between total time and time remaining.

**YouTube** (`Ctrl+Y`, or the *▶ YouTube* button)
* Search in any language (සිංහල, English, தமிழ், 日本語 …) or paste a video / playlist link. Results load with skeleton placeholders, thumbnails fade in, and a click on a thumbnail (or `Enter` on a row) plays it.
* **Play** a result now or **+ Queue** it. Pick the quality: 1080p, 720p, 480p, best, or *Audio only* to listen with the visualizer.
* Needs `yt-dlp` (it is in `requirements.txt`).

**Audio**
* **10-band equalizer** (`E`, or the *EQ* button) with preamp, stereo width and a compressor. Presets: Flat, Bass Boost, Super Bass & Clarity, Vocal / Podcast, Pop, Rock, Electronic / EDM, Classical, Jazz and Cinema / Movie, plus your own. The curve glides between presets, and dragging a band is smooth because updates reach mpv at a steady rate.
* **Beat-synced visualizer** for music: a spectrum that follows the song, bass pulses, and a different look for every theme (classic, zen, HUD, studio, ambient and racing).

**Subtitles**
* `.srt`, `.vtt`, `.ass` and `.ssa`, picked up automatically when they sit next to the video (`Movie.srt`, `Movie.en.srt`).
* Italic, bold, underline and colour tags are kept; positioning codes are cleaned away. Long lines shrink to fit instead of running off the screen.
* Reads UTF-8, UTF-16 and legacy encodings (install `charset-normalizer` for the widest range). Sinhala, Tamil, Japanese and other scripts render with a suitable font.
* Delay (`Z` / `X`, 100 ms steps) and text size from the subtitle menu.

**Themes** (`T` cycles through them, or use the switch in the header)
* **Normal:** a projector-room look with ink-blue blacks and amber lamp accents.
* **Japanese:** washi paper, sumi ink and a vermilion hanko seal.
* **Cyber Cyan**, **Emerald**, **Midnight Violet** and **Crimson Night**, each with its own accent and visualizer style.

**Updates**
* Checks for a new release in the background (`Ctrl+U` checks on demand). A banner slides in with *What's New*, *Download Update* and *Skip This Version*.
* Set `GITHUB_REPO` in `luma/updater.py` to your own `owner/repository`; until then the checker stays switched off.

**Motion**
* Every animation is driven by one shared 60 Hz clock and uses springs and cubic-bezier curves that depend on time, not on the frame rate, so motion looks the same on a 60 Hz and a 144 Hz display and a dropped frame never makes anything jump.
* Hover glows and press squeezes on the buttons, a time bubble that trails the pointer along the seek bar, fluid volume and seek scrubbing, theme cross-fades, popups that fade and settle into place, a floating control bar and progress strip in full screen, an animated equalizer curve, a playlist whose highlight glides between rows and flashes the one that starts playing, and results that ripple in on the YouTube search.
* Idle means idle: nothing animates while nothing changes, and hidden or covered views stop their timers.
* Prefer it calm? Turn off *Smooth animations* in the menu. Every effect then jumps straight to its end state.

## 🚀 Install and run

You need Python 3.8 or newer.

```bash
pip install -r requirements.txt
python player.py                    # start empty, then drop videos in
python player.py movie.mp4 more.mkv # or open files and folders directly
```

libmpv is not a pip package:

* **Windows:** get `libmpv-2.dll` (the `mpv-dev` archive of the Windows mpv builds contains it) and put it in the same folder as `player.py`. The player finds it there.
* **Linux:** `sudo apt install libmpv2` (or your distribution's equivalent).
* **macOS:** `brew install mpv`.

## ⌨️ Keyboard shortcuts

Press **`F1`** or **`?`** in the player for the same list.

| Key | Action |
| :--- | :--- |
| `Space` | Play / pause |
| `←` / `→` | Back / forward 5 s |
| `J` / `K` | Back / forward 10 s |
| `Shift` + `←` / `→` | Back / forward 1 s |
| `Ctrl` + `←` / `→` | Back / forward 30 s |
| `0` – `9` | Jump to 0 % – 90 % of the video |
| `Home` / `End` | Go to the start / end |
| `[` / `]` | Slower / faster |
| `Backspace` | Back to normal speed |
| `B` | Loop a section: press for A, again for B, again to clear |
| `↑` / `↓` | Volume up / down |
| `M` | Mute |
| `C` | Subtitles on / off (or load a file) |
| `Z` / `X` | Subtitles earlier / later |
| `N` / `P` | Next / previous video |
| `R` | Repeat: off, playlist, one video |
| `S` | Shuffle |
| `L` | Show the playlist |
| `F` | Full screen |
| `Esc` | Close a card, leave full screen, leave cinema mode |
| `H` | Hide / show the interface (cinema mode) |
| `A` | Picture: fit or fill |
| `T` | Switch theme |
| `E` | Equalizer |
| `Ctrl` + `Y` | YouTube search and streaming |
| `Ctrl` + `U` | Check for updates |
| `Ctrl` + `O` | Open media |
| `Ctrl` + `Shift` + `O` | Add a folder |
| `F1` or `?` | Keyboard shortcuts |

## 🖱️ Mouse

| Action | Result |
| :--- | :--- |
| Click the picture | Play / pause |
| Double-click the picture | Full screen |
| Scroll over the picture | Volume |
| Right-click the picture | Menu with every option |
| Click or drag the seek bar | Jump or scrub (hover to see the time) |
| Click the duration label | Total time ⇄ time remaining |
| Drag playlist rows | Reorder |
| Move the mouse in full screen | Bring back the controls (they hide again after a moment) |

## 🗂️ Project layout

```
player.py            entry point: python player.py [files or folders]
requirements.txt
luma/
  window.py          the main window and the mpv backend: wiring, settings, drag and drop
  ui_build.py        builds the header, stage, control bar and status line
  playback.py        playlist, transport, seeking, speed, A-B loop, resume
  immersive.py       full screen, cinema mode and the floating control bar
  subs_mixin.py      subtitle loading, timing and size
  overlay.py         the see-through windows over the picture: feedback pulses, ripples, toasts
  widgets.py         buttons, sliders, seek bar, theme switch (all custom painted)
  popups.py          playlist, speed popover, keyboard sheet
  stage.py           video surface, Fit/Fill, the start screen, the audio stage
  visualizer.py      audio analysis and the beat-synced visualizer
  equalizer.py       the 10-band equalizer dialog and its mpv filter chain
  youtube.py         YouTube search, thumbnails and streaming dialog
  updater.py         update checker, banner and release-notes dialog
  layout.py          foldable panels, subtitle strip, start-up fade
  menus.py  keys.py  context menus and the one key table
  subtitles.py       SRT / VTT / ASS parsing (no Qt, easy to test)
  store.py  util.py  resume positions and recent files, small helpers, background-worker base
  theme.py  icons.py  motion.py  config.py
                     palettes, icons, the animation engine, constants
```

Settings are stored with `QSettings` (the registry on Windows, `~/.config/LumaPlayer` on Linux). *Open recent → Clear this list* wipes the watch history.

## 📄 License

Use it, change it, share it.
