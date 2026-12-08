"""Main application window with modern sidebar navigation for System Cleaner."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QThreadPool, Slot
from PySide6.QtGui import QCloseEvent, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.models import format_size
from core.quick_cleaner import is_running_as_admin, relaunch_as_admin
from db.database import MetadataDatabase
from ui.ai_settings_dialog import AISettingsDialog
from ui.auditor_tab import AuditorTab
from ui.dev_cleaner_tab import DevCleanerTab
from ui.media_cleaner_tab import MediaCleanerTab
from ui.quick_clean_tab import QuickCleanTab
from ui.widgets import render_svg_icon

APP_VERSION = "1.7.4"

_FROZEN_ROOT = getattr(sys, "_MEIPASS", None)
ASSETS_DIR = (
    (Path(_FROZEN_ROOT) / "assets")
    if _FROZEN_ROOT
    else (Path(__file__).resolve().parent.parent / "assets")
)
ASSETS_ICONS_DIR = ASSETS_DIR / "icons"


def _load_app_pixmap(filepath: Path, size: int = 36) -> QPixmap:
    """Load icon.ico via QPixmap or Pillow fallback so it works even without Qt ICO plugin."""
    if not filepath.is_file():
        return QPixmap()
    pix = QPixmap(str(filepath))
    if pix.isNull():
        try:
            from PIL import Image

            with Image.open(filepath) as img:
                rgba = img.convert("RGBA")
                data = rgba.tobytes("raw", "RGBA")
                qimg = QImage(
                    data,
                    rgba.width,
                    rgba.height,
                    rgba.width * 4,
                    QImage.Format_RGBA8888,
                ).copy()
                pix = QPixmap.fromImage(qimg)
        except Exception:
            return QPixmap()
    return pix.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)


class MainWindow(QMainWindow):
    """Top-level window coordinating sidebar navigation, tabs, and lifecycle cleanup."""

    def __init__(self, database: Optional[MetadataDatabase] = None) -> None:
        super().__init__()
        self._db = database if database is not None else MetadataDatabase()
        self._owns_db = database is None

        self.setWindowTitle(f"System Cleaner v{APP_VERSION}")
        self.resize(1360, 800)
        self.setMinimumSize(1080, 660)

        logo_ico = ASSETS_DIR / "icon.ico"
        logo_pix = _load_app_pixmap(logo_ico, 64)
        if not logo_pix.isNull():
            self.setWindowIcon(QIcon(logo_pix))
        elif logo_ico.is_file():
            self.setWindowIcon(QIcon(str(logo_ico)))

        self._build_ui()

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("CentralRoot")
        self.setCentralWidget(root)

        main_layout = QHBoxLayout(root)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Left Sidebar
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(230)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(16, 20, 16, 16)
        side_layout.setSpacing(14)

        # App Branding
        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        brand_pix = _load_app_pixmap(ASSETS_DIR / "icon.ico", 36)
        if not brand_pix.isNull():
            logo_widget = QLabel()
            logo_widget.setPixmap(brand_pix)
            logo_widget.setFixedSize(36, 36)
            brand_row.addWidget(logo_widget)

        brand_text = QVBoxLayout()
        brand_text.setSpacing(1)
        app_title = QLabel("System Cleaner")
        app_title.setObjectName("AppTitle")
        app_sub = QLabel(f"v{APP_VERSION}")
        app_sub.setObjectName("AppSubtitle")
        brand_text.addWidget(app_title)
        brand_text.addWidget(app_sub)
        brand_row.addLayout(brand_text, 1)
        side_layout.addLayout(brand_row)

        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("background-color: #313244; max-height: 1px;")
        side_layout.addWidget(sep)

        # Navigation Buttons
        nav_label = QLabel("WORKSPACE")
        nav_label.setStyleSheet("color: #6c7086; font-size: 10px; font-weight: 700; letter-spacing: 0.8px;")
        side_layout.addWidget(nav_label)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)

        self._nav_auditor = QPushButton("  Directory Auditor")
        self._nav_auditor.setObjectName("NavButton")
        self._nav_auditor.setCheckable(True)
        self._nav_auditor.setChecked(True)
        self._nav_auditor.setCursor(Qt.PointingHandCursor)

        self._nav_quick_clean = QPushButton("  Quick Temp Cleaner")
        self._nav_quick_clean.setObjectName("NavButton")
        self._nav_quick_clean.setCheckable(True)
        self._nav_quick_clean.setCursor(Qt.PointingHandCursor)

        self._nav_media_clean = QPushButton("  Media Cleaner")
        self._nav_media_clean.setObjectName("NavButton")
        self._nav_media_clean.setCheckable(True)
        self._nav_media_clean.setCursor(Qt.PointingHandCursor)

        self._nav_dev_clean = QPushButton("  Dev Cache Cleaner")
        self._nav_dev_clean.setObjectName("NavButton")
        self._nav_dev_clean.setCheckable(True)
        self._nav_dev_clean.setCursor(Qt.PointingHandCursor)

        self._nav_group.addButton(self._nav_auditor, 0)
        self._nav_group.addButton(self._nav_quick_clean, 1)
        self._nav_group.addButton(self._nav_media_clean, 2)
        self._nav_group.addButton(self._nav_dev_clean, 3)
        side_layout.addWidget(self._nav_auditor)
        side_layout.addWidget(self._nav_quick_clean)
        side_layout.addWidget(self._nav_media_clean)
        side_layout.addWidget(self._nav_dev_clean)

        side_layout.addStretch(1)

        # Sidebar Live Summary Card
        summary_card = QFrame()
        summary_card.setObjectName("SummaryChip")
        sum_layout = QVBoxLayout(summary_card)
        sum_layout.setContentsMargins(12, 10, 12, 10)
        sum_layout.setSpacing(6)

        sum_title = QLabel("SESSION SUMMARY")
        sum_title.setStyleSheet("color: #7f849c; font-size: 10px; font-weight: 700; letter-spacing: 0.6px;")
        self._sidebar_audited_lbl = QLabel("Audited: Not scanned")
        self._sidebar_audited_lbl.setObjectName("MutedLabel")
        self._sidebar_temp_lbl = QLabel("Temp Cache: Not scanned")
        self._sidebar_temp_lbl.setObjectName("MutedLabel")
        self._sidebar_media_lbl = QLabel("Media Waste: Not scanned")
        self._sidebar_media_lbl.setObjectName("MutedLabel")
        self._sidebar_dev_lbl = QLabel("Dev Cache: Not scanned")
        self._sidebar_dev_lbl.setObjectName("MutedLabel")

        sum_layout.addWidget(sum_title)
        sum_layout.addWidget(self._sidebar_audited_lbl)
        sum_layout.addWidget(self._sidebar_temp_lbl)
        sum_layout.addWidget(self._sidebar_media_lbl)
        sum_layout.addWidget(self._sidebar_dev_lbl)
        side_layout.addWidget(summary_card)

        # Privilege Badge + Sidebar Elevation Action
        elevated = is_running_as_admin()
        priv_pill = QLabel(
            "Running as Administrator" if elevated else "Standard Privileges"
        )
        priv_pill.setAlignment(Qt.AlignCenter)
        priv_pill.setProperty("pill", "active" if elevated else "danger")
        side_layout.addWidget(priv_pill)

        self._sidebar_elevate_btn = QPushButton("Restart as Administrator")
        self._sidebar_elevate_btn.setObjectName("GreenButton")
        self._sidebar_elevate_btn.setCursor(Qt.PointingHandCursor)
        self._sidebar_elevate_btn.setVisible(not elevated)
        self._sidebar_elevate_btn.clicked.connect(self._on_sidebar_elevate_clicked)
        side_layout.addWidget(self._sidebar_elevate_btn)

        self._sidebar_ai_btn = QPushButton("AI Settings")
        self._sidebar_ai_btn.setObjectName("PrimaryButton")
        self._sidebar_ai_btn.setCursor(Qt.PointingHandCursor)
        self._sidebar_ai_btn.clicked.connect(self._on_ai_settings_clicked)
        side_layout.addWidget(self._sidebar_ai_btn)

        main_layout.addWidget(sidebar)

        # Content Stack
        self._stack = QStackedWidget()
        self.auditor_tab = AuditorTab(self._db)
        self.quick_clean_tab = QuickCleanTab()
        self.media_cleaner_tab = MediaCleanerTab()
        self.dev_cleaner_tab = DevCleanerTab()
        self._stack.addWidget(self.auditor_tab)
        self._stack.addWidget(self.quick_clean_tab)
        self._stack.addWidget(self.media_cleaner_tab)
        self._stack.addWidget(self.dev_cleaner_tab)
        main_layout.addWidget(self._stack, 1)

        # Signals
        self._nav_group.idClicked.connect(self._on_tab_selected)
        self.auditor_tab.scan_summary_changed.connect(self._on_auditor_summary)
        self.quick_clean_tab.reclaimable_changed.connect(self._on_temp_summary)
        self.media_cleaner_tab.recoverable_changed.connect(self._on_media_summary)
        self.dev_cleaner_tab.reclaimable_changed.connect(self._on_dev_summary)

    def _on_ai_settings_clicked(self) -> None:
        dlg = AISettingsDialog(self)
        dlg.exec()

    def _on_sidebar_elevate_clicked(self) -> None:
        if relaunch_as_admin():
            QApplication.quit()
        else:
            QMessageBox.information(
                self,
                "Elevation Cancelled",
                "Administrator elevation was cancelled or could not be started.",
            )

    def _on_tab_selected(self, index: int) -> None:
        self._stack.setCurrentIndex(index)
        if index == 1:
            self.quick_clean_tab.ensure_initial_scan()

    @Slot(int, object)
    def _on_auditor_summary(self, count: int, total_bytes: int) -> None:
        if count == 0 and total_bytes == 0:
            self._sidebar_audited_lbl.setText("Audited: 0 folders")
        else:
            self._sidebar_audited_lbl.setText(
                f"Audited: {count} ({format_size(total_bytes)})"
            )

    @Slot(object)
    def _on_temp_summary(self, total_bytes: int) -> None:
        self._sidebar_temp_lbl.setText(f"Temp Cache: {format_size(total_bytes)}")

    @Slot(object)
    def _on_media_summary(self, total_bytes: int) -> None:
        self._sidebar_media_lbl.setText(f"Media Waste: {format_size(total_bytes)}")

    @Slot(object)
    def _on_dev_summary(self, total_bytes: int) -> None:
        self._sidebar_dev_lbl.setText(f"Dev Cache: {format_size(total_bytes)}")

    def closeEvent(self, event: QCloseEvent) -> None:
        self.auditor_tab.shutdown()
        self.quick_clean_tab.shutdown()
        self.media_cleaner_tab.shutdown()
        self.dev_cleaner_tab.shutdown()
        QThreadPool.globalInstance().waitForDone(2000)
        if self._owns_db:
            self._db.close()
        super().closeEvent(event)
