"""Vector icons drawn in code on a 24x24 grid.

`paint_icon` draws straight onto any QPainter, so icons stay razor sharp at every
size and DPI and can animate (the play/pause morph, the speaker waves ...).
`make_icon` wraps the same drawing in a QIcon for menus.
"""

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import (
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QTransform,
)

from .motion import clamp, lerp, smoothstep

SPEAKER = [(4, 9), (8, 9), (13, 5), (13, 19), (8, 15), (4, 15)]

# play and pause are both drawn as two quads, so one icon can morph into the other
_PLAY_L = [(8.6, 5.0), (13.6, 8.3), (13.6, 15.7), (8.6, 19.0)]
_PLAY_R = [(13.6, 8.3), (19.2, 12.0), (19.2, 12.0), (13.6, 15.7)]
_PAUSE_L = [(6.6, 5.0), (10.2, 5.0), (10.2, 19.0), (6.6, 19.0)]
_PAUSE_R = [(13.8, 5.0), (17.4, 5.0), (17.4, 19.0), (13.8, 19.0)]


def _poly(points):
    return QPolygonF([QPointF(x, y) for x, y in points])


def _glyph(text, height, bold=True):
    """Text as a vector path of a given height, centred on the origin (sharp at any scale)."""
    font = QFont()
    font.setPixelSize(100)
    font.setBold(bold)
    path = QPainterPath()
    path.addText(0, 0, font, text)
    box = path.boundingRect()
    if box.height() <= 0:
        return path
    scale = height / box.height()
    path = QTransform().scale(scale, scale).map(path)
    box = path.boundingRect()
    path.translate(-box.center().x(), -box.center().y())
    return path


def paint_icon(p, name, rect, color, level=1.0, muted=0.0, morph=0.0):
    """Draw icon `name` into `rect`.

    level  - speaker loudness 0..1 (how many sound waves show)
    muted  - 0..1 cross-fade to the muted cross
    morph  - 0 = play, 1 = pause (for the 'playpause' icon)
    """
    color = QColor(color)
    if color.alpha() == 0:
        return
    rect = QRectF(rect)
    side = min(rect.width(), rect.height())
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.translate(rect.center().x() - side / 2.0, rect.center().y() - side / 2.0)
    p.scale(side / 24.0, side / 24.0)

    stroke = QPen(color, 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    soft = QPen(color, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

    def fill(*pts):
        p.setPen(soft)
        p.setBrush(color)
        p.drawPolygon(_poly(pts))

    def line(*pts):
        p.setPen(stroke)
        p.setBrush(Qt.NoBrush)
        p.drawPolyline(_poly(pts))

    def bar(x, y, w, h, r=1.6):
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawRoundedRect(QRectF(x, y, w, h), r, r)

    def faded(alpha, width=2.0):
        c = QColor(color)
        c.setAlphaF(clamp(alpha) * color.alphaF())
        return QPen(c, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)

    if name == "play":
        fill((8.6, 5.0), (19.2, 12.0), (8.6, 19.0))
    elif name == "pause":
        bar(6.6, 4.8, 3.6, 14.4)
        bar(13.8, 4.8, 3.6, 14.4)
    elif name == "playpause":
        p.setPen(soft)
        p.setBrush(color)
        for a, b in ((_PLAY_L, _PAUSE_L), (_PLAY_R, _PAUSE_R)):
            p.drawPolygon(_poly([(lerp(ax, bx, morph), lerp(ay, by, morph)) for (ax, ay), (bx, by) in zip(a, b)]))
    elif name == "stop":
        bar(6.5, 6.5, 11, 11, 2.2)
    elif name == "prev":
        bar(5.2, 5.0, 2.4, 14, 1.2)
        fill((19.0, 5.4), (19.0, 18.6), (9.4, 12.0))
    elif name == "next":
        bar(16.4, 5.0, 2.4, 14, 1.2)
        fill((5.0, 5.4), (5.0, 18.6), (14.6, 12.0))
    elif name in ("back10", "fwd10"):
        p.save()
        if name == "fwd10":  # the same arrow, mirrored
            p.translate(24, 0)
            p.scale(-1, 1)
        p.setPen(QPen(color, 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawArc(QRectF(4.5, 5.5, 15, 15), 150 * 16, 300 * 16)
        p.setPen(soft)
        p.setBrush(color)
        p.drawPolygon(_poly([(12.2, 2.5), (12.2, 8.5), (7.7, 5.5)]))
        p.restore()
        p.fillPath(_glyph("10", 6.6).translated(12, 13.2), color)
    elif name in ("volume", "mute"):
        if name == "mute":
            muted = 1.0
        p.setPen(soft)
        p.setBrush(color)
        p.drawPolygon(_poly(SPEAKER))
        p.setBrush(Qt.NoBrush)
        keep = 1.0 - muted
        waves = (
            (smoothstep(0.0, 0.12, level) * keep, QRectF(10, 8, 7, 8)),
            (smoothstep(0.38, 0.55, level) * keep, QRectF(8, 4, 13, 16)),
        )
        for alpha, arc in waves:
            if alpha > 0.01:
                p.setPen(faded(alpha))
                p.drawArc(arc, -55 * 16, 110 * 16)
        if muted > 0.01:
            p.setPen(faded(muted))
            p.drawLine(QPointF(16, 9), QPointF(22, 15))
            p.drawLine(QPointF(22, 9), QPointF(16, 15))
    elif name == "fullscreen":
        line((4.5, 9.5), (4.5, 4.5), (9.5, 4.5))
        line((14.5, 4.5), (19.5, 4.5), (19.5, 9.5))
        line((4.5, 14.5), (4.5, 19.5), (9.5, 19.5))
        line((19.5, 14.5), (19.5, 19.5), (14.5, 19.5))
    elif name == "exit_fullscreen":
        line((9.5, 4.5), (9.5, 9.5), (4.5, 9.5))
        line((14.5, 4.5), (14.5, 9.5), (19.5, 9.5))
        line((4.5, 14.5), (9.5, 14.5), (9.5, 19.5))
        line((19.5, 14.5), (14.5, 14.5), (14.5, 19.5))
    elif name in ("repeat", "repeat_one"):
        line((4, 12), (4, 9), (7, 7), (17, 7))
        fill((16, 3.5), (21, 7), (16, 10.5))
        line((20, 12), (20, 15), (17, 17), (7, 17))
        fill((8, 13.5), (3, 17), (8, 20.5))
        if name == "repeat_one":
            p.fillPath(_glyph("1", 5.4).translated(12, 12), color)
    elif name == "shuffle":
        p.setPen(stroke)
        p.setBrush(Qt.NoBrush)
        a = QPainterPath()
        a.moveTo(3.5, 7.5)
        a.lineTo(7, 7.5)
        a.cubicTo(11.5, 7.5, 12.5, 16.5, 17, 16.5)
        b = QPainterPath()
        b.moveTo(3.5, 16.5)
        b.lineTo(7, 16.5)
        b.cubicTo(11.5, 16.5, 12.5, 7.5, 17, 7.5)
        p.drawPath(a)
        p.drawPath(b)
        fill((16.6, 13.4), (21.2, 16.5), (16.6, 19.6))
        fill((16.6, 4.4), (21.2, 7.5), (16.6, 10.6))
    elif name == "playlist":
        line((4, 6), (20, 6))
        line((4, 12), (13, 12))
        line((4, 18), (13, 18))
        fill((16, 11), (21, 15), (16, 19))
    elif name in ("folder", "plus_folder"):
        shape = QPainterPath()
        shape.addPolygon(_poly([(3, 6), (9, 6), (11.5, 8.5), (21, 8.5), (21, 19), (3, 19)]))
        shape.closeSubpath()
        if name == "plus_folder":
            plus = QPainterPath()
            plus.setFillRule(Qt.WindingFill)  # the two bars overlap: union them, don't XOR them
            plus.addRoundedRect(QRectF(11.0, 10.9, 2.0, 6.2), 1.0, 1.0)
            plus.addRoundedRect(QRectF(8.9, 13.0, 6.2, 2.0), 1.0, 1.0)
            shape = shape.subtracted(plus)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(shape)
    elif name == "cc":
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(3, 5, 18, 14), 3.5, 3.5)
        p.drawArc(QRectF(6.5, 9.2, 4.6, 5.6), 45 * 16, 270 * 16)
        p.drawArc(QRectF(13, 9.2, 4.6, 5.6), 45 * 16, 270 * 16)
    elif name == "pin":
        fill((9, 3), (15, 3), (14, 10), (18, 14), (6, 14), (10, 10))
        line((12, 14), (12, 21))
    elif name == "more":
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        for x in (5.5, 12, 18.5):
            p.drawEllipse(QPointF(x, 12), 1.9, 1.9)
    elif name == "chevron_down":
        line((7, 9.5), (12, 14.5), (17, 9.5))
    elif name == "chevron_up":
        line((7, 14.5), (12, 9.5), (17, 14.5))
    elif name == "cinema":
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(3, 5, 18, 14), 3, 3)
        bar(7.2, 9.2, 9.6, 5.6, 1.4)
    elif name == "close":
        line((6.5, 6.5), (17.5, 17.5))
        line((17.5, 6.5), (6.5, 17.5))
    elif name == "check":
        line((5.5, 12.5), (10, 17), (18.5, 7.5))
    elif name == "plus":
        line((12, 5.5), (12, 18.5))
        line((5.5, 12), (18.5, 12))
    elif name == "pip":   # a small picture tucked into the corner of a big one
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(3, 5, 18, 14), 3, 3)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawRoundedRect(QRectF(11.5, 11.5, 7, 5), 1.5, 1.5)
    elif name == "expand":   # back to the big window: an arrow out of the corner
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(3, 5, 18, 14), 3, 3)
        line((8, 15), (15, 9))
        line((10.5, 9), (15, 9), (15, 13.5))
    elif name == "camera":
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(3, 7, 18, 12), 3, 3)
        p.drawEllipse(QPointF(12, 13), 3.4, 3.4)
        line((8.5, 7), (10, 4.5), (14, 4.5), (15.5, 7))
    elif name == "film":
        p.setPen(QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(4, 4, 16, 16), 2.5, 2.5)
        line((8.5, 4), (8.5, 20))
        line((15.5, 4), (15.5, 20))
        line((4, 9), (8.5, 9))
        line((4, 15), (8.5, 15))
        line((15.5, 9), (20, 9))
        line((15.5, 15), (20, 15))
    p.restore()


def make_icon(name, color, size=18, **kwargs):
    """A crisp QIcon (drawn at 2x) for menus and other places that need a real QIcon."""
    ratio = 2
    pm = QPixmap(size * ratio, size * ratio)
    pm.setDevicePixelRatio(ratio)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    paint_icon(p, name, QRectF(0, 0, size, size), color, **kwargs)
    p.end()
    return QIcon(pm)


def make_app_icon():
    """The window / taskbar icon: an amber rounded square with a play mark."""
    icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        grad = QLinearGradient(0, 0, 0, size)
        grad.setColorAt(0.0, QColor("#ffc566"))
        grad.setColorAt(1.0, QColor("#e08e1c"))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        radius = size * 0.24
        p.drawRoundedRect(QRectF(size * 0.04, size * 0.04, size * 0.92, size * 0.92), radius, radius)
        paint_icon(p, "play", QRectF(size * 0.27, size * 0.27, size * 0.46, size * 0.46), QColor("#2a1a05"))
        p.end()
        icon.addPixmap(pm)
    return icon
