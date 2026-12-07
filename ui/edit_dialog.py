"""Modal dialog for identifying, renaming, tagging, and customizing a folder's logo."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.models import AuditedFolder, UserFolderMetadata, UserStatusChoice
from core.win_icon import store_custom_logo
from ui.widgets import ElidedLabel

_STATUS_OPTIONS: list[tuple[str, str]] = [
    ("Auto (Detect Automatically)", UserStatusChoice.AUTO.value),
    ("Active", UserStatusChoice.ACTIVE.value),
    ("Orphan", UserStatusChoice.ORPHAN.value),
    ("Ignore", UserStatusChoice.IGNORE.value),
    ("System", UserStatusChoice.SYSTEM.value),
    ("Custom / Verified", UserStatusChoice.VERIFIED.value),
]


class EditFolderDialog(QDialog):
    """Dialog allowing the user to assign custom name, linked app, status, notes, and logo."""

    def __init__(
        self,
        audited_folder: AuditedFolder,
        installed_app_names: Iterable[str] = (),
        fallback_icon: Optional[QIcon] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._audited = audited_folder
        self._fallback_icon = fallback_icon or QIcon()
        self._selected_icon_path: str = (
            audited_folder.user_meta.custom_icon_path
            if audited_folder.user_meta
            else ""
        )
        self._result_meta: Optional[UserFolderMetadata] = None

        self.setWindowTitle(f"Edit / Identify — {audited_folder.actual_name}")
        self.setMinimumWidth(520)
        self.setModal(True)

        self._build_ui(installed_app_names)
        self._populate_initial_values()

    def _build_ui(self, installed_app_names: Iterable[str]) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(20, 20, 20, 20)
        root_layout.setSpacing(14)

        # Folder Header Card
        header_card = QFrame()
        header_card.setObjectName("Card")
        header_layout = QHBoxLayout(header_card)
        header_layout.setContentsMargins(14, 12, 14, 12)
        header_layout.setSpacing(12)

        self._icon_preview = QLabel()
        self._icon_preview.setFixedSize(48, 48)
        self._icon_preview.setAlignment(Qt.AlignCenter)
        self._icon_preview.setStyleSheet(
            "background-color: #232334; border: 1px solid #3b3d54; border-radius: 8px;"
        )
        header_layout.addWidget(self._icon_preview)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        folder_title = ElidedLabel(self._audited.actual_name, Qt.ElideRight)
        folder_title.setStyleSheet("font-size: 15px; font-weight: 700;")
        path_lbl = ElidedLabel(self._audited.folder_path, Qt.ElideMiddle)
        path_lbl.setObjectName("MutedLabel")
        title_col.addWidget(folder_title)
        title_col.addWidget(path_lbl)
        header_layout.addLayout(title_col, 1)
        root_layout.addWidget(header_card)

        # Form Fields
        form_card = QFrame()
        form_card.setObjectName("Card")
        form_layout = QFormLayout(form_card)
        form_layout.setContentsMargins(16, 16, 16, 16)
        form_layout.setSpacing(12)
        form_layout.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self._custom_name_edit = QLineEdit()
        self._custom_name_edit.setPlaceholderText("e.g. Android Studio Gradle Cache")
        form_layout.addRow("Custom Display Name:", self._custom_name_edit)

        self._linked_app_edit = QLineEdit()
        self._linked_app_edit.setPlaceholderText("e.g. Visual Studio Code")
        app_names_sorted = sorted({n for n in installed_app_names if n}, key=str.lower)
        if app_names_sorted:
            completer = QCompleter(app_names_sorted, self)
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(Qt.MatchContains)
            self._linked_app_edit.setCompleter(completer)
        form_layout.addRow("Linked Application:", self._linked_app_edit)

        self._status_combo = QComboBox()
        for label, value in _STATUS_OPTIONS:
            self._status_combo.addItem(label, userData=value)
        if self._audited.is_hardcoded_protected:
            # Hardcoded system directories remain protected regardless
            self._status_combo.setEnabled(False)
            self._status_combo.setToolTip(
                "Critical system folders cannot be downgraded from System / Protected."
            )
        form_layout.addRow("Status:", self._status_combo)

        self._notes_edit = QPlainTextEdit()
        self._notes_edit.setPlaceholderText("Optional notes about why this folder exists or whether it is safe to delete...")
        self._notes_edit.setFixedHeight(85)
        form_layout.addRow("Notes:", self._notes_edit)

        # Custom Logo Picker
        icon_row_widget = QWidget()
        icon_row = QVBoxLayout(icon_row_widget)
        icon_row.setContentsMargins(0, 0, 0, 0)
        icon_row.setSpacing(8)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._pick_icon_btn = QPushButton("Choose Logo...")
        self._pick_icon_btn.setCursor(Qt.PointingHandCursor)
        self._pick_icon_btn.clicked.connect(self._on_pick_icon)
        self._clear_icon_btn = QPushButton("Clear Logo")
        self._clear_icon_btn.setCursor(Qt.PointingHandCursor)
        self._clear_icon_btn.clicked.connect(self._on_clear_icon)
        self._icon_path_label = QLabel("Default / Matched Icon")
        self._icon_path_label.setObjectName("MutedLabel")
        btn_row.addWidget(self._pick_icon_btn)
        btn_row.addWidget(self._clear_icon_btn)
        btn_row.addWidget(self._icon_path_label, 1)
        icon_row.addLayout(btn_row)

        self._explorer_icon_check = QCheckBox(
            "Also apply icon in Windows Explorer (writes hidden desktop.ini)"
        )
        icon_row.addWidget(self._explorer_icon_check)
        form_layout.addRow("Folder Logo / Icon:", icon_row_widget)

        root_layout.addWidget(form_card)

        # Action Buttons
        actions = QHBoxLayout()
        actions.setSpacing(10)
        self._reset_btn = QPushButton("Reset Customizations")
        self._reset_btn.setCursor(Qt.PointingHandCursor)
        self._reset_btn.clicked.connect(self._on_reset)
        actions.addWidget(self._reset_btn)
        actions.addStretch(1)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save Changes")
        save_btn.setObjectName("PrimaryButton")
        save_btn.setCursor(Qt.PointingHandCursor)
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._on_save)
        actions.addWidget(cancel_btn)
        actions.addWidget(save_btn)
        root_layout.addLayout(actions)

    def _populate_initial_values(self) -> None:
        meta = self._audited.user_meta
        if meta:
            self._custom_name_edit.setText(meta.custom_name)
            self._linked_app_edit.setText(meta.linked_app or self._audited.linked_app)
            self._notes_edit.setPlainText(meta.notes)
            self._explorer_icon_check.setChecked(meta.apply_explorer_icon)
            status_val = meta.status or (
                UserStatusChoice.SYSTEM.value if meta.is_whitelisted else UserStatusChoice.AUTO.value
            )
            idx = self._status_combo.findData(status_val)
            if idx >= 0:
                self._status_combo.setCurrentIndex(idx)
        else:
            self._linked_app_edit.setText(self._audited.linked_app)
            if self._audited.is_hardcoded_protected:
                idx = self._status_combo.findData(UserStatusChoice.SYSTEM.value)
                if idx >= 0:
                    self._status_combo.setCurrentIndex(idx)

        self._refresh_icon_preview()

    def _refresh_icon_preview(self) -> None:
        if self._selected_icon_path and os.path.isfile(self._selected_icon_path):
            pix = QPixmap(self._selected_icon_path)
            if not pix.isNull():
                scaled = pix.scaled(
                    QSize(38, 38), Qt.KeepAspectRatio, Qt.SmoothTransformation
                )
                self._icon_preview.setPixmap(scaled)
                self._icon_path_label.setText(Path(self._selected_icon_path).name)
                self._clear_icon_btn.setEnabled(True)
                self._explorer_icon_check.setEnabled(True)
                return

        # Fall back to table's matched/default icon
        if not self._fallback_icon.isNull():
            self._icon_preview.setPixmap(self._fallback_icon.pixmap(38, 38))
        else:
            self._icon_preview.clear()
        self._icon_path_label.setText("Default / Matched Icon")
        self._clear_icon_btn.setEnabled(False)
        self._explorer_icon_check.setEnabled(False)
        self._explorer_icon_check.setChecked(False)

    def _on_pick_icon(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Folder Logo / Icon",
            str(Path.home()),
            "Icon & Image Files (*.png *.jpg *.jpeg *.ico);;All Files (*.*)",
        )
        if not file_path:
            return
        self._selected_icon_path = file_path
        self._refresh_icon_preview()

    def _on_clear_icon(self) -> None:
        self._selected_icon_path = ""
        self._explorer_icon_check.setChecked(False)
        self._refresh_icon_preview()

    def _on_reset(self) -> None:
        self._custom_name_edit.clear()
        self._linked_app_edit.clear()
        self._notes_edit.clear()
        self._selected_icon_path = ""
        self._explorer_icon_check.setChecked(False)
        if not self._audited.is_hardcoded_protected:
            self._status_combo.setCurrentIndex(0)
        self._refresh_icon_preview()

    def _on_save(self) -> None:
        stored_icon = ""
        if self._selected_icon_path:
            try:
                stored_icon = str(store_custom_logo(self._selected_icon_path))
            except Exception as exc:
                QMessageBox.warning(
                    self,
                    "Icon Error",
                    f"Could not save custom logo image:\n{exc}",
                )
                return

        selected_status = str(self._status_combo.currentData() or UserStatusChoice.AUTO.value)
        if selected_status == UserStatusChoice.AUTO.value:
            selected_status = ""

        is_whitelisted = selected_status == UserStatusChoice.SYSTEM.value

        self._result_meta = UserFolderMetadata(
            folder_path=self._audited.normalized_path,
            custom_name=self._custom_name_edit.text().strip(),
            linked_app=self._linked_app_edit.text().strip(),
            status=selected_status,
            notes=self._notes_edit.toPlainText().strip(),
            custom_icon_path=stored_icon,
            apply_explorer_icon=bool(stored_icon and self._explorer_icon_check.isChecked()),
            is_whitelisted=is_whitelisted,
        )
        self.accept()

    def result_metadata(self) -> Optional[UserFolderMetadata]:
        """Return updated UserFolderMetadata after dialog acceptance."""
        return self._result_meta
