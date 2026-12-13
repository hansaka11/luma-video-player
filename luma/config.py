"""Shared constants."""

SPEEDS = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0]
SUB_SIZES = [16, 20, 24, 28, 34, 42]
DEFAULT_SUB_SIZE = 2

REPEAT_OFF, REPEAT_ALL, REPEAT_ONE = 0, 1, 2
REPEAT_NAMES = {REPEAT_OFF: "off", REPEAT_ALL: "playlist", REPEAT_ONE: "current video"}

# how the picture is fitted into the window: (menu name, kind, forced ratio)
#   fit     - the whole picture, bars where the shapes differ (mpv letterboxes)
#   fill    - fills the window, the edges that do not fit are cut off
#   ratio   - shown as if it had this shape (16:9, 4:3), fitted with bars
#   crop    - a band of this shape is cut out of the picture and fitted (21:9 removes the
#             black bars baked into "scope" films, and fills an ultrawide screen)
#   stretch - fills the window exactly, the shape is not kept
# The order of the first two never changes: older settings saved the index (0 Fit, 1 Fill).
ASPECTS = [
    ("Auto (Fit)", "fit", None),
    ("Fill (Crop)", "fill", None),
    ("16:9", "ratio", 16.0 / 9.0),
    ("21:9 (Ultrawide Fill)", "crop", 21.0 / 9.0),
    ("4:3", "ratio", 4.0 / 3.0),
    ("Stretch", "stretch", None),
]
# what A steps through (Fill stays in the Picture menu)
ASPECT_CYCLE = (0, 2, 3, 4, 5)

# zoom (Ctrl + wheel) and frame stepping
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 1.0, 3.0, 1.12
FRAME_MS_DEFAULT = 42

# how a seek key moves the picture ripple and how long the volume HUD stays
SEEK_BIG_MS = 10000
SEEK_SMALL_MS = 5000
