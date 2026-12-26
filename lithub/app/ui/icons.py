"""Small outline icons for the desktop shell. All coordinates use a 24-unit grid."""
from PySide6 import QtCore, QtGui


# Polylines and circular outlines. No icon fonts or resources to install.
_LINES = {
    "library": [(4, 4, 4, 20), (9, 4, 9, 20), (14, 5, 17, 4, 21, 19, 18, 20, 14, 5)],
    "clock": [(12, 7, 12, 12, 16, 14)],
    "download": [(12, 3, 12, 15), (7, 10, 12, 15, 17, 10), (4, 15, 4, 20, 20, 20, 20, 15)],
    "file": [(6, 3, 14, 3, 19, 8, 19, 21, 6, 21, 6, 3), (14, 3, 14, 8, 19, 8),
             (9, 12, 16, 12), (9, 16, 14, 16)],
    "tasks": [(7, 4, 4, 4, 4, 21, 20, 21, 20, 4, 17, 4), (8, 3, 16, 3, 16, 7, 8, 7, 8, 3),
              (8, 13, 11, 16, 16, 11)],
    "search": [(15, 15, 21, 21)],
    "folder": [(3, 5, 10, 5, 12, 8, 21, 8, 21, 19, 3, 19, 3, 5), (3, 10, 21, 10)],
    "filter": [(3, 5, 21, 5, 14, 13, 14, 18, 10, 20, 10, 13, 3, 5)],
    "chat": [(3, 4, 21, 4, 21, 17, 11, 17, 6, 21, 6, 17, 3, 17, 3, 4), (8, 9, 16, 9), (8, 13, 13, 13)],
    "settings": [(3, 7, 6, 7), (12, 7, 21, 7), (3, 17, 12, 17), (18, 17, 21, 17)],
    "left": [(3, 4, 21, 4, 21, 20, 3, 20, 3, 4), (9, 4, 9, 20)],
    "right": [(3, 4, 21, 4, 21, 20, 3, 20, 3, 4), (15, 4, 15, 20)],
    "refresh": [(4, 12, 5, 8, 8, 5, 12, 4, 16, 5, 20, 9), (20, 4, 20, 9, 15, 9),
                (20, 12, 19, 16, 16, 19, 12, 20, 8, 19, 4, 15), (4, 20, 4, 15, 9, 15)],
    "copy": [(9, 9, 20, 9, 20, 21, 9, 21, 9, 9), (5, 15, 4, 15, 4, 3, 15, 3, 15, 5)],
    "plus": [(5, 12, 19, 12), (12, 5, 12, 19)],
    "spark": [(11, 3, 13, 10, 20, 12, 13, 14, 11, 21, 9, 14, 2, 12, 9, 10, 11, 3),
              (19, 2, 19, 7), (16.5, 4.5, 21.5, 4.5)],
    "check": [(5, 12, 10, 17, 19, 7)],
}
_CIRCLES = {"clock": [(12, 12, 9)], "settings": [(9, 7, 3), (15, 17, 3)], "search": [(10, 10, 7)]}


def icon(name, color="#475f72"):
    if name == "more":
        circles = [(5, 12, 0.9), (12, 12, 0.9), (19, 12, 0.9)]
    else:
        circles = _CIRCLES.get(name, ())
    pixmap = QtGui.QPixmap(72, 72)
    pixmap.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(pixmap)
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.scale(3, 3)
        pen = QtGui.QPen(QtGui.QColor(color))
        pen.setWidthF(1.85)
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        for points in _LINES.get(name, ()):
            painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in
                                                  zip(points[::2], points[1::2])]))
        for x, y, radius in circles:
            painter.drawEllipse(QtCore.QPointF(x, y), radius, radius)
    finally:
        painter.end()
    pixmap.setDevicePixelRatio(3)
    return QtGui.QIcon(pixmap)
