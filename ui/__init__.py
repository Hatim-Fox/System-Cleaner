"""PySide6 user interface components."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QDir

_FROZEN_ROOT = getattr(sys, "_MEIPASS", None)
_ASSETS_DIR = (
    (Path(_FROZEN_ROOT) / "ui" / "assets")
    if _FROZEN_ROOT
    else (Path(__file__).resolve().parent / "assets")
)


def register_ui_assets() -> None:
    """Register the `assets:` Qt search prefix so QSS icon paths resolve from any cwd."""
    if _ASSETS_DIR.is_dir():
        QDir.addSearchPath("assets", str(_ASSETS_DIR))


register_ui_assets()
