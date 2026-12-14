"""Palettes, colour helpers and the Qt style sheet.

Plain widgets (labels, frames, menus, scroll bars) are styled with QSS built from
the active palette. Everything that animates is custom painted and reads the same
palette through `col()` at paint time, so one theme switch restyles both.
"""

from PyQt5.QtGui import QColor, QFont

from .motion import clamp

# ---------------------------------------------------------------- fonts
SANS = (
    '"Segoe UI Variable Text", "Segoe UI", "Inter", "SF Pro Text", "Helvetica Neue", '
    '"Noto Sans", "Nirmala UI", sans-serif'
)
MONO = '"Cascadia Mono", "Consolas", "JetBrains Mono", "Courier New", monospace'
JP_SANS = (
    '"Yu Gothic UI", "Hiragino Sans", "Noto Sans JP", "Noto Sans CJK JP", "Meiryo UI", '
    '"Segoe UI", "Nirmala UI", sans-serif'
)
JP_SERIF = (
    '"Yu Mincho", "Hiragino Mincho ProN", "Noto Serif JP", "Noto Serif CJK JP", "MS Mincho", '
    "Georgia, serif"
)
# Latin first, then the Sinhala / Indic faces Windows ships (Nirmala UI, Iskoola Pota) so complex
# scripts fall back to a font that really has their vowel signs and stacked diacritics.
SUBTITLE_FONT = (
    '"Segoe UI", "Nirmala UI", "Iskoola Pota", "Noto Sans Sinhala", "Inter", "Helvetica Neue", '
    '"Noto Sans", "Yu Gothic UI", sans-serif'
)

# ---------------------------------------------------------------- themes
THEMES = {
    # Projector room: ink-blue blacks, warm off-white text, amber lamp accent.
    "Normal": {
        "bg": "#0c0d12", "panel": "#14161d", "raised": "#1c1f29", "line": "#272b37",
        "text": "#ece9e2", "muted": "#8b8f9c", "accent": "#f2a93b", "acchov": "#ffbd5c",
        "ink": "#1a1206", "hover": "#262a36", "border2": "#353a49", "stage": "#050608",
        "tint": "rgba(242, 169, 59, 0.16)", "handle": "#ece9e2", "handleb": "#f2a93b",
        "font": SANS, "brandfont": SANS, "timefont": SANS, "brandsize": "14px",
        "rpanel": "12px", "rbottom": "16px", "rbtn": "10px", "rvideo": "14px", "rlogo": "8px",
        "headeredge": "1px solid #272b37", "bottomedge": "1px solid #272b37",
        "seal": False, "glyph": "", "vis_style": "classic",
    },
    # Washi paper, sumi ink, vermilion (shu) seal. Square, quiet, thin lines.
    "Japanese": {
        "bg": "#ebe4d2", "panel": "#f6f1e4", "raised": "#ece4d0", "line": "#cdc2a6",
        "text": "#1f1b17", "muted": "#7b705e", "accent": "#c2352b", "acchov": "#d6463a",
        "ink": "#fbf6ea", "hover": "#e2d8c0", "border2": "#b8ab8c", "stage": "#14120f",
        "tint": "rgba(194, 53, 43, 0.12)", "handle": "#c2352b", "handleb": "#f6f1e4",
        "font": JP_SANS, "brandfont": JP_SERIF, "timefont": JP_SANS, "brandsize": "16px",
        "rpanel": "4px", "rbottom": "6px", "rbtn": "3px", "rvideo": "2px", "rlogo": "3px",
        "headeredge": "2px solid #c2352b", "bottomedge": "2px solid #c2352b",
        "seal": True, "glyph": "光", "vis_style": "zen",
    },
    # Sci-Fi Tactical HUD: sharp edges, glowing cyan borders, monospace readouts.
    "Cyber Cyan": {
        "bg": "#080c12", "panel": "#0f1520", "raised": "#161f2e", "line": "#202d42",
        "text": "#e6f1ff", "muted": "#7f92b0", "accent": "#00d4ff", "acchov": "#47e1ff",
        "ink": "#041821", "hover": "#1d293d", "border2": "#2c3d59", "stage": "#04060a",
        "tint": "rgba(0, 212, 255, 0.16)", "handle": "#e6f1ff", "handleb": "#00d4ff",
        "font": SANS, "brandfont": SANS, "timefont": MONO, "brandsize": "14px",
        "rpanel": "5px", "rbottom": "6px", "rbtn": "4px", "rvideo": "4px", "rlogo": "4px",
        "headeredge": "2px solid #00d4ff", "bottomedge": "2px solid #00d4ff",
        "seal": False, "glyph": "◈", "vis_style": "hud",
    },
    # Pro Audio Studio: rack-mount edges, emerald accents, monospace timecode.
    "Emerald": {
        "bg": "#090f0d", "panel": "#101916", "raised": "#172420", "line": "#22352f",
        "text": "#e6f2ed", "muted": "#829b91", "accent": "#10b981", "acchov": "#34d399",
        "ink": "#041c13", "hover": "#1e2f29", "border2": "#2d463e", "stage": "#040806",
        "tint": "rgba(16, 185, 129, 0.16)", "handle": "#e6f2ed", "handleb": "#10b981",
        "font": SANS, "brandfont": SANS, "timefont": MONO, "brandsize": "14px",
        "rpanel": "8px", "rbottom": "10px", "rbtn": "6px", "rvideo": "8px", "rlogo": "6px",
        "headeredge": "2px solid #10b981", "bottomedge": "1px solid #22352f",
        "seal": False, "glyph": "ılı", "vis_style": "studio",
    },
    # Ambient Lounge: ultra-rounded organic pill curves, velvet violet glow.
    "Midnight Violet": {
        "bg": "#0c0a14", "panel": "#141122", "raised": "#1d1830", "line": "#2b2447",
        "text": "#efeaff", "muted": "#9289b5", "accent": "#a855f7", "acchov": "#c084fc",
        "ink": "#180629", "hover": "#26203f", "border2": "#3a315e", "stage": "#06050a",
        "tint": "rgba(168, 85, 247, 0.17)", "handle": "#efeaff", "handleb": "#a855f7",
        "font": SANS, "brandfont": SANS, "timefont": SANS, "brandsize": "14px",
        "rpanel": "18px", "rbottom": "22px", "rbtn": "13px", "rvideo": "18px", "rlogo": "12px",
        "headeredge": "1px solid #3a315e", "bottomedge": "1px solid #3a315e",
        "seal": False, "glyph": "✦", "vis_style": "ambient",
    },
    # Motorsport Telemetry: carbon dark, ruby-crimson racing strips, monospace telemetry.
    "Crimson Night": {
        "bg": "#0f090b", "panel": "#181013", "raised": "#24171c", "line": "#362229",
        "text": "#f5e9ec", "muted": "#a38790", "accent": "#f43f5e", "acchov": "#fb7185",
        "ink": "#24040a", "hover": "#2e1d24", "border2": "#4a2e38", "stage": "#070405",
        "tint": "rgba(244, 63, 94, 0.16)", "handle": "#f5e9ec", "handleb": "#f43f5e",
        "font": SANS, "brandfont": SANS, "timefont": MONO, "brandsize": "14px",
        "rpanel": "6px", "rbottom": "8px", "rbtn": "5px", "rvideo": "6px", "rlogo": "5px",
        "headeredge": "2px solid #f43f5e", "bottomedge": "2px solid #f43f5e",
        "seal": False, "glyph": "❯❯", "vis_style": "racing",
    },
}
# "border" is the general outline colour other modules (the YouTube dialog's filter pills) ask
# for; it is the same as border2. The style sheet replaces @border2 before @border (longest name
# first), so the alias cannot clash with the template.
for _palette in THEMES.values():
    _palette.setdefault("border", _palette["border2"])

C = dict(THEMES["Normal"])  # the active palette; widgets read from here at paint time


# ---------------------------------------------------------------- colour helpers
def col(key, alpha=1.0):
    """A palette colour as a QColor, optionally with its own alpha (0..1)."""
    c = QColor(C[key])
    c.setAlphaF(clamp(alpha))
    return c


def mix(a, b, t):
    """Blend two QColors (alpha included). t=0 gives a, t=1 gives b."""
    t = clamp(t)
    return QColor.fromRgbF(
        a.redF() + (b.redF() - a.redF()) * t,
        a.greenF() + (b.greenF() - a.greenF()) * t,
        a.blueF() + (b.blueF() - a.blueF()) * t,
        a.alphaF() + (b.alphaF() - a.alphaF()) * t,
    )


def with_alpha(color, alpha):
    c = QColor(color)
    c.setAlphaF(clamp(alpha))
    return c


# the close button's hover fill: Windows' own crimson, the same in every theme
WINDOW_CLOSE_RED = "#e81123"


def is_light():
    """True for paper-like palettes (the Japanese theme): glass turns frosted milk instead of smoke."""
    return QColor(C["panel"]).lightnessF() > 0.55


# ---------------------------------------------------------------- Liquid Glass tuning
# Base tint of the smoked obsidian glass, and how opaque each floating surface is over the video.
# Lower = more of the picture glows through; these sit in the 140..165 band so text stays crisp.
GLASS_SMOKE = (14, 17, 24)
GLASS_MILK = (248, 246, 240)
GLASS_ALPHA = {
    "bar": 146,      # FloatingBar capsule
    "hud": 152,      # volume / toast pills
    "bubble": 158,   # TimeBubble over the seek bar
    "title": 140,    # full screen title capsule
    "popup": 165,    # playlist / speed / shortcuts when opened in full screen
    "panel": 198,    # the same popups in the normal window (over the interface, not the video)
}


def rpx(key):
    """A corner radius from the palette ('12px') as a number."""
    return float(str(C[key]).replace("px", ""))


_FONTS = {}


def ui_font(pixel_size, weight=QFont.DemiBold, brand=False):
    """A QFont that follows the active theme's font stack (for custom-painted text).

    Paint code asks for the same few fonts on every frame, so they are built once per
    (stack, size, weight) and handed out as cheap implicitly-shared copies."""
    stack = C["brandfont" if brand else "font"]
    key = (stack, int(pixel_size), int(weight))
    font = _FONTS.get(key)
    if font is None:
        families = [f.strip().strip('"') for f in stack.split(",")]
        font = QFont()
        font.setFamilies([f for f in families if f and f not in ("sans-serif", "serif", "monospace")])
        font.setPixelSize(int(pixel_size))
        font.setWeight(weight)
        if len(_FONTS) > 96:
            _FONTS.clear()
        _FONTS[key] = font
    return QFont(font)


# ---------------------------------------------------------------- style sheet
STYLE_TEMPLATE = """
QMainWindow, QWidget#root { background: @bg; color: @text; }
QWidget { font-family: @font; font-size: 13px; }
QLabel { background: transparent; color: @text; }
QLabel#brand { font-family: @brandfont; font-size: @brandsize; font-weight: 700; }
QLabel#muted, QLabel#time, QLabel#hint, QLabel#status, QLabel#count, QLabel#info { color: @muted; }
QLabel#time { font-family: @timefont; font-size: 12px; font-weight: 600; }
QLabel#panel_title { font-family: @brandfont; font-size: 14px; font-weight: 700; }
QLabel#logo {
    background: @accent; border-radius: @rlogo; color: @ink;
    font-family: @brandfont; font-size: 14px; font-weight: 700;
}
QLabel#empty { color: @muted; font-size: 13px; }
QLabel#stage_title { color: #ece9e2; font-size: 24px; font-weight: 600; }
QLabel#stage_sub { color: #a9a49a; font-size: 13px; }
QLabel#stage_jp { color: #d9cfb8; font-family: @brandfont; font-size: 16px; }
QLabel#stage_head { color: #8d887e; font-size: 11px; font-weight: 700; }

QFrame#title_rule { background: @line; border: none; }
QFrame#header {
    background: @panel; border: 1px solid @line; border-bottom: @headeredge; border-radius: @rpanel;
}
QFrame#bottom {
    background: @panel; border: 1px solid @line; border-top: @bottomedge; border-radius: @rbottom;
}
QFrame#dropdown { background: @panel; border: 1px solid @border2; border-radius: @rpanel; }
/* StageFrame paints its own antialiased background and rim; the transparent border only keeps
   its 1 px frame width, so the picture sits exactly where it always has. */
QFrame#videoframe { background: transparent; border: 1px solid transparent; border-radius: @rvideo; }

QPushButton {
    background: @raised; color: @text; border: 1px solid @line;
    border-radius: @rbtn; padding: 8px 14px; font-weight: 600;
}
QPushButton:hover { background: @hover; border-color: @border2; }
QPushButton:pressed { background: @panel; }

QComboBox {
    background: @raised; color: @text; border: 1px solid @line;
    border-radius: @rbtn; padding: 7px 12px; min-width: 52px; font-weight: 600;
}
QComboBox:hover { border-color: @border2; }
QComboBox QAbstractItemView {
    background: @panel; color: @text; border: 1px solid @line; outline: 0;
    selection-background-color: @accent; selection-color: @ink;
}

QListWidget { background: transparent; border: none; outline: 0; }

QScrollBar:vertical { background: transparent; width: 8px; margin: 2px; }
QScrollBar::handle:vertical { background: @line; border-radius: 3px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: @border2; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }

QMenu { background: @panel; border: 1px solid @border2; border-radius: @rpanel; padding: 6px; }
QMenu::item { padding: 8px 20px 8px 8px; border-radius: @rbtn; color: @text; margin: 1px 0; }
QMenu::item:selected { background: @tint; }
QMenu::item:disabled { color: @muted; }
QMenu::icon { padding-left: 6px; }
QMenu::separator { height: 1px; background: @line; margin: 6px 8px; }
QToolTip { background: @raised; color: @text; border: 1px solid @border2; padding: 5px 8px; }
"""


def build_style():
    """Fill the template with the active palette (longest names first so @handleb never eats @handle)."""
    style = STYLE_TEMPLATE
    for key in sorted(C, key=len, reverse=True):
        style = style.replace("@" + key, str(C[key]))
    return style