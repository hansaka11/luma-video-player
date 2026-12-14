<div align="center">

# Luma Player

**A fast, low-footprint media player for Windows, with a Liquid Glass interface.**

Built with Python, PyQt5, libmpv and yt-dlp. It plays practically any video or music file, streams and searches YouTube, and stays light enough for older PCs.

[Download](https://github.com/hansaka11/luma-video-player/releases/latest) · [Features](#-features) · [Shortcuts](#%EF%B8%8F-keyboard-shortcuts) · [Build from source](#-build-from-source)

![Python](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![PyQt5](https://img.shields.io/badge/UI-PyQt5-41CD52?logo=qt&logoColor=white)
![libmpv](https://img.shields.io/badge/Playback-libmpv-6E2C8E)
![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows&logoColor=white)

</div>

---

## 📸 Screenshots

| Player | Seek bar preview | Audio visualizer |
| :---: | :---: | :---: |
| ![The main player window](docs/screenshots/player-main.png) | ![Frame preview over the seek bar](docs/screenshots/seek-preview.png) | ![Beat-synced visualizer with synced lyrics](docs/screenshots/audio-visualizer.png) |

---

## ✨ Features

### Liquid Glass UI and themes
- **Frameless window** with a custom glass title bar merged into the header. It keeps native Windows behaviour: Aero Snap, `Win` + arrow keys, double-click to maximise and drag-to-restore.
- **Translucent glass overlays** for the full screen controls, the time bubble, toasts, menus and panels, with spring-based motion that looks the same at 60 Hz and 144 Hz.
- **Ambient Cinema Glow:** the colours at the picture's edges spill softly around the video, Ambilight-style. Turn it on in the menu. It switches itself off in full screen.
- **Six themes:** Normal, Japanese, Cyber Cyan, Emerald, Midnight Violet and Crimson Night (`T` cycles through them).
- **Continue Watching home screen:** your recent local files and YouTube videos as cards with thumbnails and progress. Click one to resume.

### YouTube integration
- **Built-in search** in any language, with **All / Music / Videos** filters, or paste a video or playlist link (`Ctrl+Y`).
- **Clean titles** everywhere instead of raw URLs. **Chapters** appear on the seek bar.
- **Captions:** English captions (uploaded, else auto-generated) load in the background.
- **Clipboard detection:** copy a YouTube link and Luma offers to play or queue it.
- **Offline save:** *Save MP3* and *Save MP4* on every search result download in the background to `Music\Luma Downloads` or `Videos\Luma Downloads`, with live progress.
- Quality from 480p to best, or *Audio Only (Music)* for songs with the visualizer.

### Pro video playback
- Plays practically anything libmpv can decode: `.mp4 .mkv .avi .mov .webm .flv .wmv .ts` … and `.mp3 .flac .wav .m4a .ogg .opus` …
- **Seek bar thumbnail previews** for every video format and direct video URLs. Frames come from ffmpeg (or a hidden libmpv when ffmpeg is missing) and are cached. YouTube uses its storyboards. Audio files show just the time.
- **HDR tone mapping** (BT.2390) for HDR videos on SDR screens.
- **Picture adjustments:** brightness, contrast and saturation sliders.
- **Aspect and zoom:** Auto, 16:9, 21:9 ultrawide crop, 4:3 and Stretch (`A`), plus `Ctrl` + wheel zoom and drag to pan.
- **Frame-by-frame stepping** (`,` and `.`), **A–B loop** (`[`, `]`, `\`), **scene bookmarks** (`Ctrl+B`) and **screenshots** of the exact frame (`Ctrl+S`).
- **Smart resume:** asks, resumes automatically or always starts over (your choice). It works for YouTube too.
- **Series queue:** opening an episode queues the next ones from the same folder.
- **Playlists:** search, drag to reorder, save and load `.json` or `.m3u` playlists, repeat and shuffle.
- **Subtitles:** `.srt .vtt .ass .ssa` found automatically next to the video, live delay adjustment (`G`, `H`) and adjustable text size. Sinhala, Tamil and Japanese render with a suitable font.

### Audio and visualizer
- **Beat-synced visualizer** driven by the real audio: 24 bands, automatic gain and bass-beat detection. Three styles (radial, spectrum bars, aurora wave), with a different look for each theme.
- **10-band equalizer** (`E`) with preamp, presets and **Night Mode (dialogue boost)** for late-night films.
- **Smooth Track Fade:** the ending item fades out and the next one fades in. **Sleep Timer:** 15–60 minutes, or the end of the video or playlist.
- **Synced lyrics** (`L`, off by default): karaoke-style glowing lines over the visualizer, from an `.lrc` file next to the song or from YouTube captions.

### Windows desktop polish
- **Single instance:** opening files from Explorer while Luma is running adds them to the open player, which plays them and comes to the front, even from the tray.
- **Mini player** (`I` or `Alt+M`): a small borderless, always-on-top window in the corner of the screen.
- **Taskbar thumbnail buttons** (previous, play/pause, next) and **minimise to the system tray** for background listening.
- **In-app updater:** downloads the new installer with a progress bar, then installs it silently on restart or on exit. No browser needed.
- Keeps the screen awake while a video plays, and remembers your theme, volume, layout, equalizer and window position.

---

## ⌨️ Keyboard shortcuts

Press **`F1`** or **`?`** in the player for the same list.

**Playback**

| Key | Action |
| :--- | :--- |
| `Space` | Play / pause |
| `←` / `→` | Back / forward 5 s |
| `Shift` + `←` / `→` | Back / forward 1 s |
| `Ctrl` + `←` / `→` | Back / forward 30 s |
| `J` / `K` | Back / forward 10 s |
| `,` / `.` | One frame back / forward (pauses) |
| `0` – `9` | Jump to 0 % – 90 % of the video |
| `Home` / `End` | Go to the start / end |
| `<` / `>` | Slower / faster |
| `Backspace` | Normal speed |
| `[` / `]` / `\` | A–B loop: set A, set B, clear |
| `B` | A–B loop with one key: A, then B, then clear |

**Video & view**

| Key | Action |
| :--- | :--- |
| `F` or double-click | Full screen |
| `Esc` | Leave full screen, close a panel |
| `A` | Aspect: Auto, 16:9, 21:9, 4:3, Stretch |
| `Ctrl` + mouse wheel | Zoom the picture (drag to pan) |
| `Ctrl` + `+` / `-` | Zoom in / out |
| `Ctrl` + `0` | Reset zoom and pan |
| `Ctrl` + `S` | Screenshot of the current frame |
| `I` or `Alt` + `M` | Mini player |
| `Ctrl` + `H` | Hide the interface |
| `T` | Next theme |

**Subtitles & audio**

| Key | Action |
| :--- | :--- |
| `C` | Subtitles on / off (or load a file) |
| `G` / `H` | Subtitles 0.1 s earlier / later (`Z` / `X` work too) |
| `Shift` + `G` / `H` | Subtitles 0.5 s earlier / later |
| `↑` / `↓` | Volume up / down |
| `M` | Mute / unmute |
| `E` | Equalizer |
| `L` | Synced lyrics on / off |

**Playlists & bookmarks**

| Key | Action |
| :--- | :--- |
| `N` / `P` | Next / previous |
| `R` | Repeat: off, playlist, one |
| `S` | Shuffle |
| `Ctrl` + `L` | Playlist (`Ctrl` + `F` searches it) |
| `Ctrl` + `B` | Bookmark this scene |
| `Ctrl` + `Shift` + `B` | Bookmark it with a name |

**Window & tools**

| Key | Action |
| :--- | :--- |
| `Ctrl` + `O` | Open files |
| `Ctrl` + `Shift` + `O` | Add a folder |
| `Ctrl` + `Y` | YouTube search and links |
| `Ctrl` + `U` | Check for updates |
| `Enter` | Accept the *Resume?* prompt |
| `F1` or `?` | Keyboard shortcuts |

### 🖱️ Mouse

| Action | Result |
| :--- | :--- |
| Click the picture | Play / pause |
| Double-click the picture | Full screen |
| Scroll over the picture | Volume |
| `Ctrl` + scroll, then drag | Zoom and pan |
| Right-click the picture | Menu with every option |
| Hover the seek bar | Frame preview, chapter and time |
| Click the duration label | Total time ⇄ time remaining |
| Drop files, folders or subtitles on the window | Open them (hold `Shift` to add without interrupting) |

---

## 📥 Install

1. Download **`LumaPlayer_Setup.exe`** from the [latest release](https://github.com/hansaka11/luma-video-player/releases/latest).
2. Run it. Windows SmartScreen may warn about an unsigned app: choose *More info → Run anyway*.
3. Start Luma Player from the Start menu, then drop in videos or press `Ctrl+O`. If the installer registered file types, double-clicking a video opens it in Luma (in the window that is already open, if there is one).

Luma checks for new releases in the background and updates itself from inside the app.

---

## 🛠 Build from source

### Requirements
- Windows 10 or 11 (Linux and macOS work for development, but the desktop extras are Windows-only)
- Python 3.8 or newer
- **libmpv**: `libmpv-2.dll` from the `mpv-dev` archive of a Windows mpv build, placed next to `player.py`
- *Optional:* **ffmpeg** (`ffmpeg.exe` next to `player.py` or on the `PATH`) for MP3 conversion of downloads and the fastest seek previews. Without it, downloads keep the original audio format and previews come from libmpv.

### Run it

```bash
git clone https://github.com/hansaka11/luma-video-player.git
cd luma-video-player
python -m venv venv
venv\Scripts\activate          # Linux / macOS: source venv/bin/activate
pip install -r requirements.txt
python player.py               # or: python player.py movie.mkv "D:\Series"
```

On Linux install libmpv with your package manager (`sudo apt install libmpv2`); on macOS use `brew install mpv`.

### Package it

**1. PyInstaller:** builds the app folder from the included `LumaPlayer.spec`. It bundles `libmpv-2.dll`, `yt-dlp.exe` and the icon. Add `ffmpeg.exe` to `binaries` if you want to ship it.

```bash
pip install pyinstaller
pyinstaller LumaPlayer.spec    # -> dist\LumaPlayer\LumaPlayer.exe
```

**2. Inno Setup:** wraps `dist\LumaPlayer\` into the installer. Keep these in your `.iss` script so the in-app updater works:

- Name the output **`LumaPlayer_Setup.exe`**. The updater picks the release asset whose name contains *setup*, and runs it with `/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS`.
- Keep the same `AppId` in every release, so an update replaces the installed version.
- Optionally register *Open with* entries for video and audio types. Single-instance mode then sends every opened file to the running player.

**3. Release:** create a GitHub release tagged with the version (for example `v2.0.4`, matching `__version__` in `luma/__init__.py`). Attach `LumaPlayer_Setup.exe`, and running copies of Luma will offer the update.

---

## 🗂 Project layout

```
player.py            entry point: single-instance check, then the player
LumaPlayer.spec      PyInstaller build
requirements.txt
luma/
  window.py          the main window and the libmpv backend: wiring, settings, drag and drop
  instance.py        start-up: the QApplication and single-instance mode (QLocalServer)
  ui_build.py        header, stage, control bar and status line
  frameless.py       the custom glass title bar, window controls, resizing and Aero Snap
  playback.py        playlist, transport, seeking, speed, A-B loop, resume
  premium.py         seek previews, ambient glow, HDR, home hub, lyrics, YouTube saves
  power.py           clipboard links, series queue, bookmarks, frame step, tray, taskbar buttons
  features.py        mini player, sleep timer, screenshots, picture adjust, YouTube captions
  thumbs.py          seek bar frames (ffmpeg, cached, throttled)
  framegrab.py       hidden libmpv frame grabber, YouTube storyboards, home thumbnails
  visualizer.py      the beat-synced visualizer       audiotap.py    real-time audio bands
  equalizer.py       10-band equalizer and its mpv filter chain
  youtube.py         YouTube search, filters and results   streams.py   titles, chapters, links
  downloads.py       offline MP3 / MP4 saves              updater.py   update check and installer
  lyrics.py          .lrc parsing and the lyrics overlay   ambient.py   ambient cinema glow
  home.py            Continue Watching hub                playlists.py playlist files and series
  overlay.py         floating windows: time bubble / preview card, toasts, full screen bar
  widgets.py         custom-painted buttons and sliders, the seek bar
  popups.py          playlist, speed popover, shortcut sheet
  stage.py           video surface, aspect and zoom, the start screen, the audio stage
  subtitles.py  subs_mixin.py  immersive.py  layout.py  menus.py  keys.py
  store.py  util.py  theme.py  icons.py  motion.py  config.py
```

Settings are stored with `QSettings` (the registry on Windows).

---

## 📄 License

Use it, change it, share it.

<div align="center">

Made by **Hansaka Nethmina** · Co-Founder of Zagan Interactive

Free code signing provided by [SignPath.io](https://signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

</div>
