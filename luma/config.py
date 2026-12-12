"""Shared constants."""

SPEEDS = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0]
SUB_SIZES = [16, 20, 24, 28, 34, 42]
DEFAULT_SUB_SIZE = 2

REPEAT_OFF, REPEAT_ALL, REPEAT_ONE = 0, 1, 2
REPEAT_NAMES = {REPEAT_OFF: "off", REPEAT_ALL: "playlist", REPEAT_ONE: "current video"}

# how the picture is fitted into the window: (name, fills the window and crops the edges)
ASPECTS = [
    ("Fit", False),
    ("Fill", True),
]

# how a seek key moves the picture ripple and how long the volume HUD stays
SEEK_BIG_MS = 10000
SEEK_SMALL_MS = 5000
