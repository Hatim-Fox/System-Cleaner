"""Secondary tab for safe one-click cleaning of User Temp, Windows Temp, and Prefetch."""

from __future__ import annotations

import os
import threading
import traceback
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.models import CleanResult, CleanTargetInfo, format_size
from core.quick_cleaner import (
    clean_target,
    get_default_clean_targets,
    is_running_as_admin,
    scan_clean_targets,
)


class _QuickScanSignals(QObject):
    finished = Signal(object)  # list[CleanTargetInfo]
    error = Signal(str)


class _QuickScanWorker(QRunnable):
    def __init__(self, targets: list[CleanTargetInfo], cancel_event: threading.Event) -> None:
        super().__init__()
        self.signals = _QuickScanSignals()
        self._targets = targets
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            scanned = scan_clean_targets(self._targets, cancel_event=self._cancel_event)
            self.signals.finished.emit(scanned)
        except Exception:
            self.signals.error.emit(traceback.format_exc())


class _QuickCleanSignals(QObject):
    progress = Signal(str)
    finished = Signal(object)  # list[CleanResult]
    error = Signal(str)


class _QuickCleanWorker(QRunnable):
    def __init__(self, targets: list[CleanTargetInfo], cancel_event: threading.Event) -> None:
        super().__init__()
        self.signals = _QuickCleanSignals()
        self._targets = targets
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            results: list[CleanResult] = []
            for target in self._targets:
                if self._cancel_event.is_set():
                    break
                res = clean_target(
                    target,
                    cancel_event=self._cancel_event,
                    progress_callback=lambda msg: self.signals.progress.emit(msg),
                )
                results.append(res)
            self.signals.finished.emit(results)
        except Exception:
            self.signals.error.emit(traceback.format_exc())


class _TargetCardWidget(QFrame):
    """Card displaying a single temporary/cache cleanup target and its reclaimable size."""

    def __init__(self, info: CleanTargetInfo, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("TargetCard")
        self.info = info

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(14)

        self.checkbox = QCheckBox()
        self.checkbox.setChecked(True)
        layout.addWidget(self.checkbox, 0, Qt.AlignTop)

        text_col = QVBoxLayout()
        text_col.setSpacing(4)

        top_line = QHBoxLayout()
        top_line.setSpacing(8)
        self.title_label = QLabel(info.title)
        self.title_label.setStyleSheet("font-size: 14px; font-weight: 700;")
        self.status_pill = QLabel("Pending")
        self.status_pill.setProperty("pill", "unknown")
        top_line.addWidget(self.title_label)
        top_line.addWidget(self.status_pill)
        top_line.addStretch(1)
        text_col.addLayout(top_line)

        self.path_label = QLabel(info.path)
        self.path_label.setObjectName("MutedLabel")
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        text_col.addWidget(self.path_label)

        self.desc_label = QLabel(info.description)
        self.desc_label.setWordWrap(True)
        self.desc_label.setStyleSheet("color: #bac2de; font-size: 12px;")
        text_col.addWidget(self.desc_label)
        layout.addLayout(text_col, 1)

        right_col = QVBoxLayout()
        right_col.setSpacing(6)
        right_col.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.size_label = QLabel("0 B")
        self.size_label.setStyleSheet("font-size: 16px; font-weight: 700; color: #89b4fa;")
        self.size_label.setAlignment(Qt.AlignRight)
        self.count_label = QLabel("0 items")
        self.count_label.setObjectName("MutedLabel")
        self.count_label.setAlignment(Qt.AlignRight)

        self.open_btn = QPushButton("Open Folder")
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.clicked.connect(self._open_folder)

        right_col.addWidget(self.size_label)
        right_col.addWidget(self.count_label)
        right_col.addWidget(self.open_btn)
        layout.addLayout(right_col)

        self.refresh_from_info(info)

    def refresh_from_info(self, info: CleanTargetInfo) -> None:
        self.info = info
        self.path_label.setText(info.path)
        self.size_label.setText(format_size(info.size_bytes) if info.accessible else "Locked")
        self.count_label.setText(
            f"{info.item_count:,} items" if info.accessible else info.status_message
        )

        if not os.path.exists(info.path):
            pill_type = "unknown"
            pill_text = "Not Found"
            self.checkbox.setChecked(False)
            self.checkbox.setEnabled(False)
            self.open_btn.setEnabled(False)
        elif not info.accessible:
            pill_type = "orphan"
            pill_text = "Admin Required" if info.requires_admin else "Restricted"
            self.checkbox.setChecked(False)
            self.checkbox.setEnabled(False)
            self.open_btn.setEnabled(True)
        elif info.item_count == 0:
            pill_type = "active"
            pill_text = "Clean"
            self.checkbox.setEnabled(True)
            self.open_btn.setEnabled(True)
        else:
            pill_type = "system"
            pill_text = "Ready"
            self.checkbox.setEnabled(True)
            self.open_btn.setEnabled(True)

        self.status_pill.setText(pill_text)
        self.status_pill.setProperty("pill", pill_type)
        self.status_pill.style().unpolish(self.status_pill)
        self.status_pill.style().polish(self.status_pill)

    def _open_folder(self) -> None:
        if os.path.isdir(self.info.path) and os.name == "nt":
            os.startfile(self.info.path)  # type: ignore[attr-defined]


class QuickCleanTab(QWidget):
    """Quick System Temp & Prefetch Cleaner tab."""

    reclaimable_changed = Signal(object)  # total reclaimable bytes (64-bit safe)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._targets: list[CleanTargetInfo] = get_default_clean_targets()
        self._cards: dict[str, _TargetCardWidget] = {}
        self._is_busy = False
        self._cancel_event: Optional[threading.Event] = None
        self._active_workers: set[QRunnable] = set()
        self._initial_scan_done = False

        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(14)

        # Header
        header_row = QHBoxLayout()
        header_col = QVBoxLayout()
        header_col.setSpacing(2)
        title = QLabel("Quick System Temp Cleaner")
        title.setObjectName("SectionHeader")
        subtitle = QLabel(
            "Safely move temporary and cache files to the Windows Recycle Bin while skipping locked files."
        )
        subtitle.setObjectName("MutedLabel")
        header_col.addWidget(title)
        header_col.addWidget(subtitle)
        header_row.addLayout(header_col, 1)

        # Reclaimable Total Chip
        total_chip = QFrame()
        total_chip.setObjectName("SummaryChip")
        chip_layout = QHBoxLayout(total_chip)
        chip_layout.setContentsMargins(14, 8, 14, 8)
        chip_layout.setSpacing(8)
        lbl = QLabel("Reclaimable:")
        lbl.setObjectName("MutedLabel")
        self._total_reclaimable_label = QLabel("0 B")
        self._total_reclaimable_label.setObjectName("TotalSizeValue")
        chip_layout.addWidget(lbl)
        chip_layout.addWidget(self._total_reclaimable_label)
        header_row.addWidget(total_chip)
        layout.addLayout(header_row)

        # Action Toolbar
        action_card = QFrame()
        action_card.setObjectName("Card")
        action_row = QHBoxLayout(action_card)
        action_row.setContentsMargins(14, 12, 14, 12)
        action_row.setSpacing(10)

        self._scan_btn = QPushButton("Scan Temp Locations")
        self._scan_btn.setObjectName("PrimaryButton")
        self._scan_btn.setCursor(Qt.PointingHandCursor)
        self._scan_btn.clicked.connect(self.start_scan)
        self._clean_btn = QPushButton("Clean Selected")
        self._clean_btn.setObjectName("YellowButton")
        self._clean_btn.setCursor(Qt.PointingHandCursor)
        self._clean_btn.clicked.connect(self._on_clean_clicked)

        action_row.addWidget(self._scan_btn)
        action_row.addWidget(self._clean_btn)
        action_row.addStretch(1)
        layout.addWidget(action_card)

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

        # Target Cards Scroll Area
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        cards_host = QWidget()
        cards_host.setObjectName("ScrollBody")
        cards_layout = QVBoxLayout(cards_host)
        cards_layout.setContentsMargins(0, 0, 0, 0)
        cards_layout.setSpacing(12)

        for info in self._targets:
            card = _TargetCardWidget(info)
            self._cards[info.target_id] = card
            cards_layout.addWidget(card)

        cards_layout.addStretch(1)
        scroll.setWidget(cards_host)
        layout.addWidget(scroll, 1)

        self._status_footer = QLabel("Click 'Scan Temp Locations' to calculate reclaimable space.")
        self._status_footer.setObjectName("MutedLabel")
        layout.addWidget(self._status_footer)

    def ensure_initial_scan(self) -> None:
        """Trigger a single automatic background scan when first viewed."""
        if not self._initial_scan_done and not self._is_busy:
            self._initial_scan_done = True
            self.start_scan()

    def start_scan(self) -> None:
        if self._is_busy:
            return
        self._is_busy = True
        self._cancel_event = threading.Event()
        self._scan_btn.setEnabled(False)
        self._clean_btn.setEnabled(False)
        self._progress_bar.setVisible(True)
        self._status_footer.setText("Calculating reclaimable sizes...")

        fresh_targets = get_default_clean_targets()
        worker = _QuickScanWorker(fresh_targets, self._cancel_event)
        self._active_workers.add(worker)
        worker.signals.finished.connect(lambda res, w=worker: self._on_scan_finished(res, w))
        worker.signals.error.connect(lambda err, w=worker: self._on_worker_error("Scan Error", err, w))
        QThreadPool.globalInstance().start(worker)

    def _on_scan_finished(self, targets: list[CleanTargetInfo], worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._is_busy = False
        self._cancel_event = None
        self._scan_btn.setEnabled(True)
        self._clean_btn.setEnabled(True)
        self._progress_bar.setVisible(False)
        self._targets = targets

        total_reclaimable = 0
        needs_admin = False
        for info in targets:
            card = self._cards.get(info.target_id)
            if card is not None:
                card.refresh_from_info(info)
            if info.accessible:
                total_reclaimable += info.size_bytes
            if info.requires_admin:
                needs_admin = True

        self._total_reclaimable_label.setText(format_size(total_reclaimable))
        self.reclaimable_changed.emit(total_reclaimable)

        if needs_admin and not is_running_as_admin():
            self._status_footer.setText(
                "Some protected targets (e.g. Windows Temp / Prefetch) require Administrator privileges and will be skipped safely."
            )
        else:
            self._status_footer.setText("Scan complete. Review selections and click 'Clean Selected'.")

    def _on_clean_clicked(self) -> None:
        if self._is_busy:
            return

        selected_targets: list[CleanTargetInfo] = []
        for info in self._targets:
            card = self._cards.get(info.target_id)
            if card is not None and card.checkbox.isChecked() and card.checkbox.isEnabled():
                selected_targets.append(info)

        if not selected_targets:
            QMessageBox.information(
                self,
                "Nothing Selected",
                "Select at least one accessible temporary location to clean.",
            )
            return

        total_est = sum(t.size_bytes for t in selected_targets)
        details = "\n".join(
            f"• {t.title} — {format_size(t.size_bytes)} ({t.path})"
            for t in selected_targets
        )
        reply = QMessageBox.question(
            self,
            "Confirm Quick Clean",
            (
                f"Move unlocked temporary files to the Windows Recycle Bin?\n\n"
                f"{details}\n\n"
                f"Estimated reclaimable space: {format_size(total_est)}\n"
                "Locked or currently in-use files will be silently skipped."
            ),
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if reply != QMessageBox.Yes:
            return

        self._is_busy = True
        self._cancel_event = threading.Event()
        self._scan_btn.setEnabled(False)
        self._clean_btn.setEnabled(False)
        self._progress_bar.setVisible(True)
        self._summary_banner.setVisible(False)
        self._status_footer.setText("Cleaning selected locations safely...")

        worker = _QuickCleanWorker(selected_targets, self._cancel_event)
        self._active_workers.add(worker)
        worker.signals.progress.connect(self._status_footer.setText)
        worker.signals.finished.connect(lambda res, w=worker: self._on_clean_finished(res, w))
        worker.signals.error.connect(lambda err, w=worker: self._on_worker_error("Clean Error", err, w))
        QThreadPool.globalInstance().start(worker)

    def _on_clean_finished(self, results: list[CleanResult], worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._is_busy = False
        self._cancel_event = None
        self._scan_btn.setEnabled(True)
        self._clean_btn.setEnabled(True)
        self._progress_bar.setVisible(False)

        total_freed = sum(r.freed_bytes for r in results)
        total_deleted = sum(r.deleted_items for r in results)
        total_skipped = sum(r.skipped_locked_items for r in results)
        admin_skipped = [r.title for r in results if r.skipped_requires_admin]

        lines = [
            f"Cleanup finished: Freed {format_size(total_freed)} across {total_deleted:,} items (moved to Recycle Bin)."
        ]
        if total_skipped > 0:
            lines.append(f"Silently skipped {total_skipped:,} locked/in-use items.")
        if admin_skipped:
            lines.append("Skipped (requires Administrator): " + ", ".join(admin_skipped))

        self._summary_label.setText("  ".join(lines))
        self._summary_banner.setVisible(True)
        self._status_footer.setText("Refreshing target sizes...")
        self.start_scan()

    def _on_worker_error(self, title: str, trace: str, worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._is_busy = False
        self._cancel_event = None
        self._scan_btn.setEnabled(True)
        self._clean_btn.setEnabled(True)
        self._progress_bar.setVisible(False)
        self._status_footer.setText("Operation failed.")
        QMessageBox.critical(self, title, trace)

    def shutdown(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
