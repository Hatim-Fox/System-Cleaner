"""Reusable custom PySide6 widgets for responsive dark-mode layouts."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget


def render_svg_icon(svg_path: str) -> QIcon:
    """Render an SVG directly via QtSvg QSvgRenderer without external plugin DLLs."""
    try:
        renderer = QSvgRenderer(svg_path)
        if not renderer.isValid():
            return QIcon()
        icon = QIcon()
        for px_size in (24, 32, 48, 64):
            pm = QPixmap(px_size, px_size)
            pm.fill(Qt.transparent)
            painter = QPainter(pm)
            renderer.render(painter)
            painter.end()
            icon.addPixmap(pm)
        return icon
    except Exception:
        return QIcon()


class ElidedLabel(QLabel):
    """Single-line label that dynamically elides text with '...' to match its current width."""

    def __init__(
        self,
        text: str = "",
        elide_mode: Qt.TextElideMode = Qt.ElideRight,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(text, parent)
        self._full_text = text
        self._elide_mode = elide_mode
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)

    def full_text(self) -> str:
        """Return the underlying un-elided text."""
        return self._full_text

    def elided_text(self) -> str:
        """Return the text elided to fit the label's current pixel width."""
        avail = max(0, self.width() - 2)
        return self.fontMetrics().elidedText(self._full_text, self._elide_mode, avail)

    def setText(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text if text and text != "—" else "")
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        return QSize(min(220, fm.horizontalAdvance(self._full_text) + 4), fm.height() + 4)

    def minimumSizeHint(self) -> QSize:
        fm = self.fontMetrics()
        return QSize(24, fm.height() + 4)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setFont(self.font())
        self.style().drawItemText(
            painter,
            self.rect(),
            int(Qt.AlignLeft | Qt.AlignVCenter),
            self.palette(),
            self.isEnabled(),
            self.elided_text(),
            self.foregroundRole(),
        )
