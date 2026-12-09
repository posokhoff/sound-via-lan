"""Shared tray / window icon helpers."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap


def make_app_icon(accent: str = "#2F6FED") -> QIcon:
    """Draw a simple speaker-like icon without external assets."""
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor(accent))
    p.setPen(Qt.PenStyle.NoPen)
    # Body
    p.drawRoundedRect(10, 22, 18, 20, 3, 3)
    # Horn
    from PySide6.QtGui import QPolygon
    from PySide6.QtCore import QPoint

    horn = QPolygon(
        [
            QPoint(28, 18),
            QPoint(48, 10),
            QPoint(48, 54),
            QPoint(28, 46),
        ]
    )
    p.drawPolygon(horn)
    # Waves
    p.setPen(QColor(accent))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawArc(46, 20, 12, 24, -60 * 16, 120 * 16)
    p.end()
    return QIcon(pm)


def make_status_icon(connected: bool | None) -> QIcon:
    """Tray badge: green=ok, red=lost, gray=idle."""
    if connected is True:
        color = "#2E7D32"
    elif connected is False:
        color = "#C62828"
    else:
        color = "#757575"
    return make_app_icon(color)
