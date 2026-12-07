"""Fourth tab: manual project-scoped Dev & Package Cache Cleaner keeping original Assets untouched."""

from __future__ import annotations

import os
import threading
import traceback
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core.dev_cleaner import (
    DevCacheEntry,
    DevScanSummary,
    clean_dev_cache_entries,
    scan_project_caches,
    validate_project_folder,
)
from core.models import format_size
from core.quick_cleaner import requires_admin_for_path
from ui.widgets import ElidedLabel


class _DevScanSignals(QObject):
    progress = Signal(str)
    finished = Signal(object)  # DevScanSummary
    cancelled = Signal()
    error = Signal(str)


class _DevScanWorker(QRunnable):
    """Background worker scanning a single manually selected project directory."""

    def __init__(self, project_root: str, cancel_event: threading.Event) -> None:
        super().__init__()
        self.signals = _DevScanSignals()
        self._project_root = project_root
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            summary = scan_project_caches(
                self._project_root,
                cancel_event=self._cancel_event,
                progress_callback=lambda msg: self.signals.progress.emit(msg),
            )
            if self._cancel_event.is_set():
                self.signals.cancelled.emit()
                return
            self.signals.finished.emit(summary)
        except Exception:
            self.signals.error.emit(traceback.format_exc())


class _DevCleanSignals(QObject):
    finished = Signal(object, object, object, object)  # deleted, skipped, errors, freed_bytes
    error = Signal(str)


class _DevCleanWorker(QRunnable):
    """Background worker sending checked dev cache folders to the Windows Recycle Bin."""

    def __init__(
        self,
        project_root: str,
        entries: list[DevCacheEntry],
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self.signals = _DevCleanSignals()
        self._project_root = project_root
        self._entries = entries
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            deleted, skipped, errors, freed_bytes = clean_dev_cache_entries(
                self._project_root,
                self._entries,
                cancel_event=self._cancel_event,
            )
            self.signals.finished.emit(deleted, skipped, errors, freed_bytes)
        except Exception:
            self.signals.error.emit(traceback.format_exc())


class _DevCacheCardWidget(QFrame):
    """Card presenting a discovered cache directory with selection toggle and safety info."""

    def __init__(
        self,
        entry: DevCacheEntry,
        on_toggle_fn,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("TargetCard")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.entry = entry
        self._on_toggle = on_toggle_fn

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(14)

        self.checkbox = QCheckBox()
        blocked_admin = entry.requires_admin
        self.checkbox.setChecked(entry.default_selected and not blocked_admin)
        self.checkbox.setEnabled(not blocked_admin)
        self.checkbox.toggled.connect(lambda _checked: self._on_toggle())
        layout.addWidget(self.checkbox, 0, Qt.AlignTop)

        text_col = QVBoxLayout()
        text_col.setSpacing(4)

        top_line = QHBoxLayout()
        top_line.setSpacing(8)
        name_lbl = QLabel(entry.name)
        name_lbl.setStyleSheet("font-size: 14px; font-weight: 700; color: #cdd6f4;")
        top_line.addWidget(name_lbl)

        eco_pill = QLabel(entry.ecosystem)
        eco_pill.setProperty(
            "pill",
            "system" if entry.category == "cache" else ("verified" if entry.category == "dependencies" else "unknown"),
        )
        top_line.addWidget(eco_pill)

        if blocked_admin:
            admin_pill = QLabel("Admin Required")
            admin_pill.setProperty("pill", "orphan")
            top_line.addWidget(admin_pill)
        elif not entry.default_selected:
            note_pill = QLabel("Review Before Clean")
            note_pill.setProperty("pill", "orphan")
            top_line.addWidget(note_pill)

        top_line.addStretch(1)
        text_col.addLayout(top_line)

        rel_lbl = ElidedLabel(f".\\{entry.relative_path}", Qt.ElideMiddle)
        rel_lbl.setObjectName("MutedLabel")
        text_col.addWidget(rel_lbl)

        desc_lbl = QLabel(entry.description)
        desc_lbl.setWordWrap(True)
        desc_lbl.setStyleSheet("color: #bac2de; font-size: 12px;")
        text_col.addWidget(desc_lbl)
        layout.addLayout(text_col, 1)

        right_col = QVBoxLayout()
        right_col.setSpacing(6)
        right_col.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        size_lbl = QLabel(format_size(entry.size_bytes))
        size_lbl.setStyleSheet("font-size: 16px; font-weight: 700; color: #89b4fa;")
        size_lbl.setAlignment(Qt.AlignRight)

        count_lbl = QLabel(f"{entry.file_count:,} files")
        count_lbl.setObjectName("MutedLabel")
        count_lbl.setAlignment(Qt.AlignRight)

        open_btn = QPushButton("Open Folder")
        open_btn.setCursor(Qt.PointingHandCursor)
        open_btn.clicked.connect(self._open_folder)

        right_col.addWidget(size_lbl)
        right_col.addWidget(count_lbl)
        right_col.addWidget(open_btn)
        layout.addLayout(right_col)

    def _open_folder(self) -> None:
        if os.path.isdir(self.entry.path) and os.name == "nt":
            os.startfile(self.entry.path)  # type: ignore[attr-defined]


class DevCleanerTab(QWidget):
    """Manual project-scoped Dev & Package Cache Cleaner protecting original Assets and source."""

    reclaimable_changed = Signal(object)  # int bytes (64-bit safe)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._project_folder: str = ""
        self._summary: Optional[DevScanSummary] = None
        self._cards: list[_DevCacheCardWidget] = []
        self._is_busy = False
        self._cancel_event: Optional[threading.Event] = None
        self._active_workers: set[QRunnable] = set()

        self._build_ui()
        self._connect_signals()
        self._update_selection_state()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        # Header Row
        title_row = QHBoxLayout()
        header_col = QVBoxLayout()
        header_col.setSpacing(2)
        title = QLabel("Dev & Project Cache Cleaner")
        title.setObjectName("SectionHeader")
        subtitle = QLabel(
            "Choose a project folder manually to clean regeneratable caches while keeping Assets and source code untouched."
        )
        subtitle.setObjectName("MutedLabel")
        subtitle.setWordWrap(True)
        header_col.addWidget(title)
        header_col.addWidget(subtitle)
        title_row.addLayout(header_col, 1)

        rec_chip = QFrame()
        rec_chip.setObjectName("SummaryChip")
        rec_chip.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        rec_layout = QHBoxLayout(rec_chip)
        rec_layout.setSizeConstraint(QLayout.SetFixedSize)
        rec_layout.setContentsMargins(14, 8, 14, 8)
        rec_layout.setSpacing(8)
        rec_lbl = QLabel("Reclaimable:")
        rec_lbl.setObjectName("MutedLabel")
        self._header_reclaimable_lbl = QLabel("0 B")
        self._header_reclaimable_lbl.setObjectName("TotalSizeValue")
        self._header_reclaimable_lbl.setMinimumWidth(92)
        self._header_reclaimable_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        rec_layout.addWidget(rec_lbl)
        rec_layout.addWidget(self._header_reclaimable_lbl)
        title_row.addWidget(rec_chip)
        layout.addLayout(title_row)

        # Project Picker Card
        controls_card = QFrame()
        controls_card.setObjectName("Card")
        controls_row = QHBoxLayout(controls_card)
        controls_row.setContentsMargins(14, 12, 14, 12)
        controls_row.setSpacing(10)

        self._browse_btn = QPushButton("Browse Project...")
        self._browse_btn.setCursor(Qt.PointingHandCursor)
        controls_row.addWidget(self._browse_btn)

        self._folder_label = ElidedLabel("No project folder selected", Qt.ElideMiddle)
        self._folder_label.setObjectName("MutedLabel")
        controls_row.addWidget(self._folder_label, 1)

        self._scan_btn = QPushButton("Scan Project")
        self._scan_btn.setObjectName("PrimaryButton")
        self._scan_btn.setMinimumWidth(132)
        self._scan_btn.setCursor(Qt.PointingHandCursor)
        controls_row.addWidget(self._scan_btn)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setObjectName("DangerButton")
        self._cancel_btn.setCursor(Qt.PointingHandCursor)
        self._cancel_btn.setVisible(False)
        controls_row.addWidget(self._cancel_btn)

        layout.addWidget(controls_card)

        # Ecosystem & Batch Actions Strip
        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)

        self._ecosystem_pill = QLabel("Stack: Waiting")
        self._ecosystem_pill.setProperty("pill", "system")
        self._protected_pill = QLabel("Protected: Assets & Source")
        self._protected_pill.setProperty("pill", "active")
        actions_row.addWidget(self._ecosystem_pill)
        actions_row.addWidget(self._protected_pill)
        actions_row.addStretch(1)

        self._select_safe_btn = QPushButton("Select Safe Caches")
        self._select_safe_btn.setObjectName("GreenButton")
        self._select_safe_btn.setCursor(Qt.PointingHandCursor)
        self._select_all_btn = QPushButton("Select All")
        self._select_all_btn.setCursor(Qt.PointingHandCursor)
        self._deselect_all_btn = QPushButton("Deselect All")
        self._deselect_all_btn.setCursor(Qt.PointingHandCursor)
        self._clean_btn = QPushButton("Clean Selected (0)")
        self._clean_btn.setObjectName("DangerButton")
        self._clean_btn.setCursor(Qt.PointingHandCursor)

        for btn in (
            self._select_safe_btn,
            self._select_all_btn,
            self._deselect_all_btn,
            self._clean_btn,
        ):
            actions_row.addWidget(btn)

        layout.addLayout(actions_row)

        # Progress & Summary Banner
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 0)
        self._progress_bar.setVisible(False)
        layout.addWidget(self._progress_bar)

        self._summary_banner = QFrame()
        self._summary_banner.setObjectName("BannerCard")
        self._summary_banner.setVisible(False)
        banner_layout = QHBoxLayout(self._summary_banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)
        self._summary_label = QLabel("")
        self._summary_label.setWordWrap(True)
        banner_layout.addWidget(self._summary_label, 1)
        layout.addWidget(self._summary_banner)

        # Scrollable Cache Cards Host
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFrameShape(QFrame.NoFrame)

        self._cards_host = QWidget()
        self._cards_host.setObjectName("ScrollBody")
        self._cards_layout = QVBoxLayout(self._cards_host)
        self._cards_layout.setSizeConstraint(QLayout.SetMinimumSize)
        self._cards_layout.setContentsMargins(0, 0, 4, 0)
        self._cards_layout.setSpacing(10)

        self._render_empty_message(
            "Click 'Browse Project...' to choose one project directory (Unity, Unreal, Android/Gradle, Node.js, Python, Rust, .NET)."
        )

        self._scroll.setWidget(self._cards_host)
        layout.addWidget(self._scroll, 1)

        # Footer Status
        self._status_label = ElidedLabel(
            "Select a single project folder. Original Assets and source directories are strictly skipped.",
            Qt.ElideRight,
        )
        self._status_label.setObjectName("MutedLabel")
        layout.addWidget(self._status_label)

    def _connect_signals(self) -> None:
        self._browse_btn.clicked.connect(self._pick_project_folder)
        self._scan_btn.clicked.connect(self.start_scan)
        self._cancel_btn.clicked.connect(self.cancel_scan)
        self._select_safe_btn.clicked.connect(self._select_safe_defaults)
        self._select_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        self._deselect_all_btn.clicked.connect(lambda: self._set_all_checked(False))
        self._clean_btn.clicked.connect(self._on_clean_clicked)

    def _pick_project_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Project Folder", self._project_folder or ""
        )
        if not chosen:
            return
        valid, err = validate_project_folder(chosen)
        if not valid:
            QMessageBox.warning(self, "Invalid Project Folder", err)
            return
        self._project_folder = chosen
        self._folder_label.setText(chosen)
        self.start_scan()

    def set_project_folder(self, folder_path: str) -> None:
        """Set the project directory path and update label cleanly."""
        self._project_folder = folder_path
        self._folder_label.setText(folder_path or "No project folder selected")

    def start_scan(self) -> None:
        """Scan only the selected project folder on a background thread."""
        if self._is_busy:
            return
        if not self._project_folder:
            self._pick_project_folder()
            return
        valid, err = validate_project_folder(self._project_folder)
        if not valid:
            QMessageBox.warning(self, "Invalid Project Folder", err)
            return

        self._is_busy = True
        self._cancel_event = threading.Event()
        self._summary_banner.setVisible(False)
        self._scan_btn.setEnabled(False)
        self._browse_btn.setEnabled(False)
        self._cancel_btn.setVisible(True)
        self._progress_bar.setVisible(True)
        self._update_selection_state()
        self._render_empty_message("Inspecting project caches (Assets & source protected)...")
        self._status_label.setText(f"Scanning {self._project_folder}...")

        worker = _DevScanWorker(self._project_folder, self._cancel_event)
        self._active_workers.add(worker)
        worker.signals.progress.connect(lambda msg: self._status_label.setText(msg))
        worker.signals.finished.connect(lambda s, w=worker: self._on_scan_finished(s, w))
        worker.signals.cancelled.connect(lambda w=worker: self._on_scan_cancelled(w))
        worker.signals.error.connect(lambda err_t, w=worker: self._on_worker_error("Scan Error", err_t, w))
        QThreadPool.globalInstance().start(worker)

    def cancel_scan(self) -> None:
        """Signal any active scan/clean worker to abort promptly."""
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._status_label.setText("Cancelling...")

    def _finish_busy(self, worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._is_busy = False
        self._cancel_event = None
        self._scan_btn.setEnabled(True)
        self._browse_btn.setEnabled(True)
        self._cancel_btn.setVisible(False)
        self._progress_bar.setVisible(False)

    def _on_scan_finished(self, summary: DevScanSummary, worker: QRunnable) -> None:
        self._finish_busy(worker)
        self._summary = summary

        if summary.detected_ecosystems:
            eco_shown = ", ".join(summary.detected_ecosystems[:2])
            eco_suffix = (
                f" (+{len(summary.detected_ecosystems) - 2})"
                if len(summary.detected_ecosystems) > 2
                else ""
            )
            self._ecosystem_pill.setText(f"Stack: {eco_shown}{eco_suffix}")
            self._ecosystem_pill.setToolTip(
                "Detected project stack: " + ", ".join(summary.detected_ecosystems)
            )
        else:
            self._ecosystem_pill.setText("Stack: Custom Project")
            self._ecosystem_pill.setToolTip("")

        if summary.protected_dirs_found:
            shown = ", ".join(summary.protected_dirs_found[:2])
            suffix = f" (+{len(summary.protected_dirs_found) - 2})" if len(summary.protected_dirs_found) > 2 else ""
            self._protected_pill.setText(f"Protected: {shown}{suffix}")
            self._protected_pill.setToolTip(
                "Skipped and protected original folders: " + ", ".join(summary.protected_dirs_found)
            )
        else:
            self._protected_pill.setText("Protected: Assets & Source")
            self._protected_pill.setToolTip("Original Assets, src, Content, ProjectSettings, and .git are never touched.")

        self._clear_cards()
        if not summary.entries:
            self._render_empty_message(
                "No disposable build or dependency caches found in this project folder."
            )
            self._status_label.setText("Scan complete: Project caches are already clean.")
        else:
            for entry in summary.entries:
                card = _DevCacheCardWidget(entry, on_toggle_fn=self._update_selection_state)
                self._cards.append(card)
                self._cards_layout.addWidget(card)
            self._cards_layout.addStretch(1)
            self._status_label.setText(
                f"Found {len(summary.entries)} cache folder(s) totaling {format_size(summary.total_bytes)}. "
                "Original Assets and source files untouched."
            )

        self._update_selection_state()

    def _on_scan_cancelled(self, worker: QRunnable) -> None:
        self._finish_busy(worker)
        self._render_empty_message("Scan cancelled.")
        self._status_label.setText("Project scan cancelled.")
        self._update_selection_state()

    def _on_worker_error(self, title: str, trace: str, worker: QRunnable) -> None:
        self._finish_busy(worker)
        self._status_label.setText("Operation failed.")
        self._update_selection_state()
        QMessageBox.critical(self, title, trace)

    def _clear_cards(self) -> None:
        self._cards.clear()
        while self._cards_layout.count():
            item = self._cards_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _render_empty_message(self, text: str) -> None:
        self._clear_cards()
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setObjectName("MutedLabel")
        self._cards_layout.addStretch(1)
        self._cards_layout.addWidget(lbl)
        self._cards_layout.addStretch(1)

    def _select_safe_defaults(self) -> None:
        for card in self._cards:
            allowed = card.entry.default_selected and not card.entry.requires_admin
            card.checkbox.setChecked(allowed)
        self._update_selection_state()

    def _set_all_checked(self, checked: bool) -> None:
        for card in self._cards:
            if card.checkbox.isEnabled():
                card.checkbox.setChecked(checked)
        self._update_selection_state()

    def _selected_entries(self) -> list[DevCacheEntry]:
        return [c.entry for c in self._cards if c.checkbox.isEnabled() and c.checkbox.isChecked()]

    def _update_selection_state(self) -> None:
        has_cards = len(self._cards) > 0
        self._select_safe_btn.setEnabled(has_cards and not self._is_busy)
        self._select_all_btn.setEnabled(has_cards and not self._is_busy)
        self._deselect_all_btn.setEnabled(has_cards and not self._is_busy)

        selected = self._selected_entries()
        sel_bytes = sum(e.size_bytes for e in selected)
        total_bytes = self._summary.total_bytes if self._summary else 0

        self._header_reclaimable_lbl.setText(format_size(total_bytes))
        self.reclaimable_changed.emit(total_bytes)

        all_admin_blocked = has_cards and all(c.entry.requires_admin for c in self._cards)
        if all_admin_blocked or (self._project_folder and has_cards and requires_admin_for_path(self._project_folder)):
            self._clean_btn.setText("Clean Selected (Admin Required)")
            self._clean_btn.setEnabled(False)
            self._clean_btn.setToolTip(
                "Administrator privileges are required to delete files in this location. "
                "Click 'Restart as Administrator' in the sidebar."
            )
        else:
            self._clean_btn.setText(f"Clean Selected ({len(selected)} · {format_size(sel_bytes)})")
            self._clean_btn.setEnabled(len(selected) > 0 and not self._is_busy)
            self._clean_btn.setToolTip(
                "Move checked cache folders safely to the Windows Recycle Bin." if selected else ""
            )

    def _on_clean_clicked(self) -> None:
        selected = self._selected_entries()
        if not selected or self._is_busy:
            return
        if any(requires_admin_for_path(e.path) for e in selected):
            return

        total_bytes = sum(e.size_bytes for e in selected)
        preview = "\n".join(
            f"• .\\{e.relative_path}  ({e.ecosystem}, {format_size(e.size_bytes)})"
            for e in selected[:10]
        )
        if len(selected) > 10:
            preview += f"\n• ... and {len(selected) - 10} more cache folders"

        reply = QMessageBox.question(
            self,
            "Confirm Project Cache Cleanup",
            (
                f"Move {len(selected)} cache folder(s) ({format_size(total_bytes)}) "
                "to the Windows Recycle Bin?\n\n"
                f"{preview}\n\n"
                "Original Assets, Source, ProjectSettings, and configuration files are untouched."
            ),
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if reply != QMessageBox.Yes:
            return

        self._is_busy = True
        self._cancel_event = threading.Event()
        self._scan_btn.setEnabled(False)
        self._browse_btn.setEnabled(False)
        self._clean_btn.setEnabled(False)
        self._progress_bar.setVisible(True)
        self._status_label.setText(f"Moving {len(selected)} cache folder(s) to Recycle Bin...")

        worker = _DevCleanWorker(self._project_folder, selected, self._cancel_event)
        self._active_workers.add(worker)
        worker.signals.finished.connect(
            lambda d, s, e, freed, w=worker: self._on_clean_finished(d, s, e, freed, w)
        )
        worker.signals.error.connect(
            lambda err_t, w=worker: self._on_worker_error("Cleanup Error", err_t, w)
        )
        QThreadPool.globalInstance().start(worker)

    def _on_clean_finished(
        self,
        deleted: list[str],
        skipped: list[str],
        errors: list[str],
        freed_bytes: int,
        worker: QRunnable,
    ) -> None:
        self._finish_busy(worker)

        parts = [f"Moved {len(deleted)} cache folder(s) ({format_size(freed_bytes)}) to Recycle Bin."]
        if skipped:
            parts.append(f"Skipped {len(skipped)} protected/admin item(s).")
        if errors:
            parts.append(f"{len(errors)} error(s): {errors[0]}")

        self._summary_label.setText("  ".join(parts))
        self._summary_banner.setVisible(True)
        self._status_label.setText("Cleanup finished. Re-scanning project...")
        self.start_scan()

    def shutdown(self) -> None:
        """Cancel any active background scan/cleanup before application exit."""
        if self._cancel_event is not None:
            self._cancel_event.set()
