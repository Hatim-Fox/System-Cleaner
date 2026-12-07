"""Media & Duplicate Cleaner tab ported to PySide6 with modern dark-mode design."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from core.media_cleaner import (
    MediaFileInfo,
    calculate_recoverable_space,
    collect_media_files,
    consolidate_media,
    find_exact_duplicates,
    find_similar_images,
    load_thumbnail_image,
    trash_media_files,
)
from core.models import format_size
from core.quick_cleaner import requires_admin_for_path
from ui.widgets import ElidedLabel

PAGE_SIZE = 25


def _open_externally(path: str, parent: Optional[QWidget] = None) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as exc:
        QMessageBox.critical(parent, "Open Error", f"Cannot open file:\n{exc}")


def _reveal_in_explorer(path: str, parent: Optional[QWidget] = None) -> None:
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
    except Exception as exc:
        QMessageBox.critical(parent, "Explorer Error", f"Cannot reveal file:\n{exc}")


class _ThumbSignals(QObject):
    ready = Signal(str, object)  # path, QImage | None


class _MediaThumbWorker(QRunnable):
    """Background worker loading image/video thumbnails as thread-safe QImage."""

    def __init__(self, filepath: str) -> None:
        super().__init__()
        self.signals = _ThumbSignals()
        self._filepath = filepath

    def run(self) -> None:
        qimg: Optional[QImage] = None
        try:
            pil_img = load_thumbnail_image(self._filepath, max_size=(56, 56))
            if pil_img is not None:
                raw = pil_img.tobytes("raw", "RGBA")
                w, h = pil_img.size
                qimg = QImage(raw, w, h, w * 4, QImage.Format_RGBA8888).copy()
        except Exception:
            qimg = None
        self.signals.ready.emit(self._filepath, qimg)


class _MediaScanSignals(QObject):
    progress = Signal(int, int, str)
    finished_groups = Signal(object, str)  # list[list[MediaFileInfo]], mode
    finished_consolidate = Signal(object)  # dict[str, int]
    cancelled = Signal()
    error = Signal(str)


class _MediaScanWorker(QRunnable):
    """Background worker executing exact duplicate, similar image, or consolidate scan."""

    def __init__(
        self,
        folder: str,
        mode: str,
        scan_all: bool,
        hash_type: str,
        threshold: int,
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self.signals = _MediaScanSignals()
        self._folder = folder
        self._mode = mode
        self._scan_all = scan_all
        self._hash_type = hash_type
        self._threshold = threshold
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            def _prog(cur: int, total: int, name: str) -> None:
                self.signals.progress.emit(cur, total, name)

            if self._mode == "consolidate":
                self.signals.progress.emit(0, 0, "Consolidating valid media files...")
                stats = consolidate_media(
                    src_dir=self._folder,
                    progress_callback=_prog,
                    cancel_event=self._cancel_event,
                )
                if self._cancel_event.is_set():
                    self.signals.cancelled.emit()
                    return
                self.signals.finished_consolidate.emit(stats)
                return

            self.signals.progress.emit(0, 0, "Collecting files...")
            files = collect_media_files(
                self._folder,
                scan_all=(self._scan_all and self._mode == "exact"),
                cancel_event=self._cancel_event,
            )
            if self._cancel_event.is_set():
                self.signals.cancelled.emit()
                return

            if self._mode == "exact":
                groups = find_exact_duplicates(
                    files, progress_callback=_prog, cancel_event=self._cancel_event
                )
            else:
                groups = find_similar_images(
                    files,
                    threshold=self._threshold,
                    hash_type=self._hash_type.lower(),
                    progress_callback=_prog,
                    cancel_event=self._cancel_event,
                )

            if self._cancel_event.is_set():
                self.signals.cancelled.emit()
                return
            self.signals.finished_groups.emit(groups, self._mode)
        except Exception:
            self.signals.error.emit(traceback.format_exc())


class _MediaTrashSignals(QObject):
    finished = Signal(object, object, object)  # deleted, missing, errors


class _MediaTrashWorker(QRunnable):
    """Background worker sending selected media files to the Windows Recycle Bin."""

    def __init__(self, paths: list[str]) -> None:
        super().__init__()
        self.signals = _MediaTrashSignals()
        self._paths = paths

    def run(self) -> None:
        deleted, missing, errors = trash_media_files(self._paths)
        self.signals.finished.emit(deleted, missing, errors)


class _MediaFileRow(QFrame):
    """Row widget displaying a file thumbnail, elided name/path, metadata, and quick actions."""

    def __init__(
        self,
        info: MediaFileInfo,
        selected: bool,
        thumb_cache: dict[str, Optional[QPixmap]],
        request_thumb_fn,
        on_toggle_fn,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("MediaFileRow")
        self.info = info
        self._on_toggle = on_toggle_fn

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(10)

        self.checkbox = QCheckBox()
        self.checkbox.setChecked(selected)
        self.checkbox.toggled.connect(self._handle_toggled)
        layout.addWidget(self.checkbox)

        self._thumb_label = QLabel("...")
        self._thumb_label.setFixedSize(56, 56)
        self._thumb_label.setAlignment(Qt.AlignCenter)
        self._thumb_label.setStyleSheet(
            "background-color: #181825; border: 1px solid #313244; border-radius: 6px; color: #7f849c; font-size: 11px;"
        )
        layout.addWidget(self._thumb_label)

        text_col = QVBoxLayout()
        text_col.setSpacing(2)
        name_lbl = ElidedLabel(info.name, Qt.ElideRight)
        name_lbl.setStyleSheet("font-size: 13px; font-weight: 700; color: #cdd6f4;")
        dir_lbl = ElidedLabel(os.path.dirname(info.path), Qt.ElideMiddle)
        dir_lbl.setObjectName("MutedLabel")
        meta_lbl = ElidedLabel(
            f"{info.size_str}  ·  {info.modified.strftime('%Y-%m-%d %H:%M')}",
            Qt.ElideRight,
        )
        meta_lbl.setStyleSheet("font-size: 11px; color: #a6adc8;")
        text_col.addWidget(name_lbl)
        text_col.addWidget(dir_lbl)
        text_col.addWidget(meta_lbl)
        layout.addLayout(text_col, 1)

        open_btn = QPushButton("Open")
        open_btn.setCursor(Qt.PointingHandCursor)
        open_btn.clicked.connect(lambda: _open_externally(info.path, self))
        reveal_btn = QPushButton("Reveal")
        reveal_btn.setObjectName("YellowButton")
        reveal_btn.setCursor(Qt.PointingHandCursor)
        reveal_btn.clicked.connect(lambda: _reveal_in_explorer(info.path, self))
        layout.addWidget(open_btn)
        layout.addWidget(reveal_btn)

        if info.is_image or info.is_video:
            if info.path in thumb_cache:
                self.apply_pixmap(thumb_cache[info.path])
            else:
                request_thumb_fn(info.path, self)
        else:
            self._thumb_label.setText(info.extension.lstrip(".").upper() or "FILE")

        self.set_visual_selected(selected)

    def apply_pixmap(self, pix: Optional[QPixmap]) -> None:
        if pix is not None and not pix.isNull():
            self._thumb_label.setText("")
            self._thumb_label.setPixmap(
                pix.scaled(52, 52, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            )
        else:
            self._thumb_label.setText(
                self.info.extension.lstrip(".").upper() or "N/A"
            )

    def _handle_toggled(self, checked: bool) -> None:
        self.set_visual_selected(checked)
        self._on_toggle(self.info, checked)

    def set_checked_quietly(self, checked: bool) -> None:
        self.checkbox.blockSignals(True)
        self.checkbox.setChecked(checked)
        self.checkbox.blockSignals(False)
        self.set_visual_selected(checked)

    def set_visual_selected(self, selected: bool) -> None:
        self.setProperty("rowState", "trash" if selected else "keep")
        self.style().unpolish(self)
        self.style().polish(self)


class _MediaGroupCard(QFrame):
    """Card grouping duplicate/similar files with quick Keep Newest / Keep Oldest controls."""

    def __init__(
        self,
        files: list[MediaFileInfo],
        selected_paths: set[str],
        thumb_cache: dict[str, Optional[QPixmap]],
        request_thumb_fn,
        on_toggle_fn,
        on_keep_fn,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("MediaGroupCard")
        self.files = files
        self.rows: list[_MediaFileRow] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 8)
        outer.setSpacing(6)

        # Group Header
        hdr = QFrame()
        hdr.setObjectName("MediaGroupHeader")
        hdr_layout = QHBoxLayout(hdr)
        hdr_layout.setContentsMargins(12, 8, 12, 8)
        hdr_layout.setSpacing(10)

        copies_pill = QLabel(f"{len(files)} copies")
        copies_pill.setProperty("pill", "verified")
        hdr_layout.addWidget(copies_pill)

        total_sz = sum(f.size for f in files)
        waste_sz = sum(sorted(f.size for f in files)[:-1])
        info_lbl = QLabel(
            f"Total: {format_size(total_sz)}  ·  Waste: {format_size(waste_sz)}"
        )
        info_lbl.setObjectName("MutedLabel")
        hdr_layout.addWidget(info_lbl, 1)

        keep_new_btn = QPushButton("Keep Newest")
        keep_new_btn.setObjectName("GreenButton")
        keep_new_btn.setCursor(Qt.PointingHandCursor)
        keep_new_btn.clicked.connect(lambda: on_keep_fn(self, files, True))

        keep_old_btn = QPushButton("Keep Oldest")
        keep_old_btn.setCursor(Qt.PointingHandCursor)
        keep_old_btn.clicked.connect(lambda: on_keep_fn(self, files, False))

        hdr_layout.addWidget(keep_new_btn)
        hdr_layout.addWidget(keep_old_btn)
        outer.addWidget(hdr)

        for info in files:
            row = _MediaFileRow(
                info=info,
                selected=(info.path in selected_paths),
                thumb_cache=thumb_cache,
                request_thumb_fn=request_thumb_fn,
                on_toggle_fn=on_toggle_fn,
            )
            self.rows.append(row)
            row_wrap = QHBoxLayout()
            row_wrap.setContentsMargins(8, 0, 8, 0)
            row_wrap.addWidget(row)
            outer.addLayout(row_wrap)


class MediaCleanerTab(QWidget):
    """PySide6 tab integrating exact duplicates, similar image hashing, and consolidation."""

    recoverable_changed = Signal(object)  # int bytes (64-bit safe)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._scan_folder: str = ""
        self._groups: list[list[MediaFileInfo]] = []
        self._selected_paths: set[str] = set()
        self._current_page: int = 1
        self._page_cards: list[_MediaGroupCard] = []

        self._thumb_cache: dict[str, Optional[QPixmap]] = {}
        self._pending_thumb_rows: dict[str, list[_MediaFileRow]] = {}
        self._active_workers: set[QRunnable] = set()
        self._cancel_event: Optional[threading.Event] = None
        self._is_busy = False

        self._build_ui()
        self._connect_signals()
        self._on_mode_changed()
        self._update_stats()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        # Header Row
        title_row = QHBoxLayout()
        header_col = QVBoxLayout()
        header_col.setSpacing(2)
        title = QLabel("Media & Duplicate Cleaner")
        title.setObjectName("SectionHeader")
        subtitle = QLabel(
            "Find byte-exact duplicates, visually similar images (pHash/dHash), or consolidate valid media."
        )
        subtitle.setObjectName("MutedLabel")
        header_col.addWidget(title)
        header_col.addWidget(subtitle)
        title_row.addLayout(header_col, 1)

        rec_chip = QFrame()
        rec_chip.setObjectName("SummaryChip")
        rec_layout = QHBoxLayout(rec_chip)
        rec_layout.setContentsMargins(14, 8, 14, 8)
        rec_layout.setSpacing(8)
        rec_lbl = QLabel("Recoverable:")
        rec_lbl.setObjectName("MutedLabel")
        self._header_recoverable_lbl = QLabel("0 B")
        self._header_recoverable_lbl.setObjectName("TotalSizeValue")
        rec_layout.addWidget(rec_lbl)
        rec_layout.addWidget(self._header_recoverable_lbl)
        title_row.addWidget(rec_chip)
        layout.addLayout(title_row)

        # Controls Card
        controls_card = QFrame()
        controls_card.setObjectName("Card")
        controls_vbox = QVBoxLayout(controls_card)
        controls_vbox.setContentsMargins(14, 12, 14, 12)
        controls_vbox.setSpacing(10)

        top_controls = QHBoxLayout()
        top_controls.setSpacing(10)

        self._browse_btn = QPushButton("Browse Folder...")
        self._browse_btn.setCursor(Qt.PointingHandCursor)
        top_controls.addWidget(self._browse_btn)

        self._folder_label = ElidedLabel("No folder selected", Qt.ElideMiddle)
        self._folder_label.setObjectName("MutedLabel")
        top_controls.addWidget(self._folder_label, 1)

        top_controls.addWidget(QLabel("Mode:"))
        self._mode_combo = QComboBox()
        self._mode_combo.addItem("Exact Duplicates", userData="exact")
        self._mode_combo.addItem("Similar Images", userData="similar")
        self._mode_combo.addItem("Consolidate & Flatten", userData="consolidate")
        self._mode_combo.setMinimumWidth(180)
        top_controls.addWidget(self._mode_combo)

        self._scan_all_check = QCheckBox("Scan all file types")
        top_controls.addWidget(self._scan_all_check)

        self._scan_btn = QPushButton("Start Scan")
        self._scan_btn.setObjectName("PrimaryButton")
        self._scan_btn.setMinimumWidth(138)
        self._scan_btn.setCursor(Qt.PointingHandCursor)
        top_controls.addWidget(self._scan_btn)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setObjectName("DangerButton")
        self._cancel_btn.setCursor(Qt.PointingHandCursor)
        self._cancel_btn.setVisible(False)
        top_controls.addWidget(self._cancel_btn)

        controls_vbox.addLayout(top_controls)

        # Similar Images sub-toolbar
        self._similar_bar = QWidget()
        sim_layout = QHBoxLayout(self._similar_bar)
        sim_layout.setContentsMargins(0, 2, 0, 0)
        sim_layout.setSpacing(12)

        sim_layout.addWidget(QLabel("Algorithm:"))
        self._hash_combo = QComboBox()
        self._hash_combo.addItem("pHash (Perceptual DCT)", userData="phash")
        self._hash_combo.addItem("dHash (Gradient Difference)", userData="dhash")
        self._hash_combo.setMinimumWidth(205)
        sim_layout.addWidget(self._hash_combo)

        self._thresh_label = QLabel("Sensitivity Threshold: 10")
        self._thresh_label.setObjectName("MutedLabel")
        sim_layout.addWidget(self._thresh_label)

        self._thresh_slider = QSlider(Qt.Horizontal)
        self._thresh_slider.setRange(0, 20)
        self._thresh_slider.setValue(10)
        self._thresh_slider.setMinimumWidth(180)
        self._thresh_slider.setMaximumWidth(280)
        sim_layout.addWidget(self._thresh_slider)
        sim_layout.addStretch(1)

        controls_vbox.addWidget(self._similar_bar)
        layout.addWidget(controls_card)

        # Stats + Batch Selection Row
        actions_row = QHBoxLayout()
        actions_row.setSpacing(8)

        self._pill_groups = QLabel("Groups: 0")
        self._pill_groups.setProperty("pill", "system")
        self._pill_files = QLabel("Duplicates: 0")
        self._pill_files.setProperty("pill", "verified")
        actions_row.addWidget(self._pill_groups)
        actions_row.addWidget(self._pill_files)
        actions_row.addStretch(1)

        self._keep_newest_all_btn = QPushButton("Keep Newest — All")
        self._keep_newest_all_btn.setObjectName("GreenButton")
        self._keep_newest_all_btn.setCursor(Qt.PointingHandCursor)
        self._keep_oldest_all_btn = QPushButton("Keep Oldest — All")
        self._keep_oldest_all_btn.setObjectName("YellowButton")
        self._keep_oldest_all_btn.setCursor(Qt.PointingHandCursor)
        self._deselect_all_btn = QPushButton("Deselect All")
        self._deselect_all_btn.setCursor(Qt.PointingHandCursor)
        self._trash_btn = QPushButton("Send to Recycle Bin (0)")
        self._trash_btn.setObjectName("DangerButton")
        self._trash_btn.setCursor(Qt.PointingHandCursor)

        for btn in (
            self._keep_newest_all_btn,
            self._keep_oldest_all_btn,
            self._deselect_all_btn,
            self._trash_btn,
        ):
            actions_row.addWidget(btn)

        layout.addLayout(actions_row)

        # Progress Bar
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(False)
        layout.addWidget(self._progress_bar)

        # Paginated Results Scroll Area
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFrameShape(QFrame.NoFrame)

        self._results_host = QWidget()
        self._results_host.setObjectName("ScrollBody")
        self._results_layout = QVBoxLayout(self._results_host)
        self._results_layout.setContentsMargins(0, 0, 4, 0)
        self._results_layout.setSpacing(10)

        self._placeholder_label = QLabel(
            "Select a folder, choose a scan mode, and click Start Scan."
        )
        self._placeholder_label.setAlignment(Qt.AlignCenter)
        self._placeholder_label.setObjectName("MutedLabel")
        self._results_layout.addStretch(1)
        self._results_layout.addWidget(self._placeholder_label)
        self._results_layout.addStretch(1)

        self._scroll.setWidget(self._results_host)
        layout.addWidget(self._scroll, 1)

        # Bottom Pagination & Status Footer
        footer_row = QHBoxLayout()
        footer_row.setSpacing(10)

        self._status_label = ElidedLabel(
            "Select a folder and click Start Scan.", Qt.ElideRight
        )
        self._status_label.setObjectName("MutedLabel")
        footer_row.addWidget(self._status_label, 1)

        self._prev_btn = QPushButton("< Prev")
        self._prev_btn.setCursor(Qt.PointingHandCursor)
        self._page_label = QLabel("Page 1 of 1")
        self._page_label.setObjectName("MutedLabel")
        self._jump_input = QLineEdit()
        self._jump_input.setFixedWidth(48)
        self._jump_input.setAlignment(Qt.AlignCenter)
        self._jump_input.setPlaceholderText("#")
        self._go_btn = QPushButton("Go")
        self._go_btn.setCursor(Qt.PointingHandCursor)
        self._next_btn = QPushButton("Next >")
        self._next_btn.setCursor(Qt.PointingHandCursor)

        footer_row.addWidget(self._prev_btn)
        footer_row.addWidget(self._page_label)
        footer_row.addWidget(self._jump_input)
        footer_row.addWidget(self._go_btn)
        footer_row.addWidget(self._next_btn)
        layout.addLayout(footer_row)

        self._update_pagination_controls()

    def _connect_signals(self) -> None:
        self._browse_btn.clicked.connect(self._pick_folder)
        self._mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self._thresh_slider.valueChanged.connect(
            lambda v: self._thresh_label.setText(f"Sensitivity Threshold: {v}")
        )
        self._scan_btn.clicked.connect(self.start_scan)
        self._cancel_btn.clicked.connect(self.cancel_scan)

        self._keep_newest_all_btn.clicked.connect(lambda: self._auto_keep_all(newest=True))
        self._keep_oldest_all_btn.clicked.connect(lambda: self._auto_keep_all(newest=False))
        self._deselect_all_btn.clicked.connect(self._deselect_all)
        self._trash_btn.clicked.connect(self._trash_selected)

        self._prev_btn.clicked.connect(lambda: self._go_page(-1))
        self._next_btn.clicked.connect(lambda: self._go_page(1))
        self._go_btn.clicked.connect(self._jump_page)
        self._jump_input.returnPressed.connect(self._jump_page)

    def _pick_folder(self) -> None:
        start_dir = self._scan_folder or str(Path.home())
        folder = QFileDialog.getExistingDirectory(
            self, "Select Media Folder to Scan", start_dir
        )
        if folder:
            self._scan_folder = folder
            self._folder_label.setText(folder)
            self._folder_label.setStyleSheet("color: #cdd6f4; font-size: 12px;")

    def _on_mode_changed(self) -> None:
        mode = str(self._mode_combo.currentData() or "exact")
        self._similar_bar.setVisible(mode == "similar")
        self._scan_all_check.setEnabled(mode == "exact")
        if mode != "exact":
            self._scan_all_check.setChecked(False)
        if not self._is_busy:
            self._scan_btn.setText(
                "Start Consolidation" if mode == "consolidate" else "Start Scan"
            )

    def start_scan(self) -> None:
        if self._is_busy:
            return
        if not self._scan_folder or not os.path.isdir(self._scan_folder):
            QMessageBox.warning(
                self, "No Folder Selected", "Please browse and select a valid folder first."
            )
            return

        mode = str(self._mode_combo.currentData() or "exact")
        hash_type = str(self._hash_combo.currentData() or "phash")
        threshold = int(self._thresh_slider.value())
        scan_all = bool(self._scan_all_check.isChecked())

        self._groups = []
        self._selected_paths.clear()
        self._current_page = 1
        self._update_stats()
        self._render_empty_message("Scanning files...")

        self._is_busy = True
        self._cancel_event = threading.Event()
        self._scan_btn.setEnabled(False)
        self._browse_btn.setEnabled(False)
        self._cancel_btn.setVisible(True)
        self._cancel_btn.setEnabled(True)
        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 0)
        self._status_label.setText("Starting media scan...")

        worker = _MediaScanWorker(
            folder=self._scan_folder,
            mode=mode,
            scan_all=scan_all,
            hash_type=hash_type,
            threshold=threshold,
            cancel_event=self._cancel_event,
        )
        self._active_workers.add(worker)
        worker.signals.progress.connect(self._on_scan_progress)
        worker.signals.finished_groups.connect(
            lambda grps, m, w=worker: self._on_scan_finished(grps, m, w)
        )
        worker.signals.finished_consolidate.connect(
            lambda stats, w=worker: self._on_consolidate_finished(stats, w)
        )
        worker.signals.cancelled.connect(lambda w=worker: self._on_scan_cancelled(w))
        worker.signals.error.connect(lambda msg, w=worker: self._on_scan_error(msg, w))
        QThreadPool.globalInstance().start(worker)

    def cancel_scan(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._cancel_btn.setEnabled(False)
            self._status_label.setText("Cancelling scan...")

    def _on_scan_progress(self, cur: int, total: int, name: str) -> None:
        if total > 0:
            self._progress_bar.setRange(0, total)
            self._progress_bar.setValue(cur)
            self._status_label.setText(f"[{cur}/{total}] {name}")
        else:
            self._progress_bar.setRange(0, 0)
            self._status_label.setText(name)

    def _finish_busy_state(self, worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._is_busy = False
        self._cancel_event = None
        self._scan_btn.setEnabled(True)
        self._browse_btn.setEnabled(True)
        self._cancel_btn.setVisible(False)
        self._progress_bar.setVisible(False)

    def _on_scan_finished(
        self, groups: list[list[MediaFileInfo]], mode: str, worker: QRunnable
    ) -> None:
        self._finish_busy_state(worker)
        self._groups = groups
        self._current_page = 1
        self._update_stats()
        self._show_current_page()
        waste = calculate_recoverable_space(groups)
        self._status_label.setText(
            f"Done ({mode}): {len(groups)} group(s) found · {format_size(waste)} recoverable."
        )

    def _on_consolidate_finished(self, stats: dict[str, int], worker: QRunnable) -> None:
        self._finish_busy_state(worker)
        self._render_empty_message(
            f"Moved {stats['moved']} valid files to Cleaned_Media ({format_size(stats['bytes_moved'])})."
        )
        self._status_label.setText(
            f"Consolidation complete: {stats['moved']} moved, {stats['failed']} skipped."
        )
        QMessageBox.information(
            self,
            "Consolidation Complete",
            (
                f"Valid media files moved: {stats['moved']}\n"
                f"Corrupt or unreadable skipped: {stats['failed']}\n"
                f"Data organized: {format_size(stats['bytes_moved'])}\n\n"
                f"Destination: {os.path.join(self._scan_folder, 'Cleaned_Media')}"
            ),
        )

    def _on_scan_cancelled(self, worker: QRunnable) -> None:
        self._finish_busy_state(worker)
        self._render_empty_message("Scan cancelled.")
        self._status_label.setText("Scan cancelled.")

    def _on_scan_error(self, trace: str, worker: QRunnable) -> None:
        self._finish_busy_state(worker)
        self._status_label.setText("Media scan failed.")
        QMessageBox.critical(self, "Media Cleaner Error", trace)

    def _clear_results_widgets(self) -> None:
        self._page_cards.clear()
        self._pending_thumb_rows.clear()
        while self._results_layout.count():
            item = self._results_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif item.layout() is not None:
                while item.layout().count():
                    sub = item.layout().takeAt(0)
                    if sub.widget() is not None:
                        sw = sub.widget()
                        sw.hide()
                        sw.setParent(None)
                        sw.deleteLater()

    def _render_empty_message(self, text: str) -> None:
        self._clear_results_widgets()
        lbl = QLabel(text)
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setObjectName("MutedLabel")
        self._results_layout.addStretch(1)
        self._results_layout.addWidget(lbl)
        self._results_layout.addStretch(1)
        self._update_pagination_controls()

    def _request_thumbnail(self, filepath: str, row: _MediaFileRow) -> None:
        if filepath in self._pending_thumb_rows:
            self._pending_thumb_rows[filepath].append(row)
            return
        self._pending_thumb_rows[filepath] = [row]
        worker = _MediaThumbWorker(filepath)
        self._active_workers.add(worker)
        worker.signals.ready.connect(
            lambda p, qimg, w=worker: self._on_thumbnail_ready(p, qimg, w)
        )
        QThreadPool.globalInstance().start(worker)

    def _on_thumbnail_ready(
        self, filepath: str, qimg: Optional[QImage], worker: QRunnable
    ) -> None:
        self._active_workers.discard(worker)
        pix = QPixmap.fromImage(qimg) if qimg is not None and not qimg.isNull() else None
        self._thumb_cache[filepath] = pix
        rows = self._pending_thumb_rows.pop(filepath, [])
        for row in rows:
            try:
                if row in [r for card in self._page_cards for r in card.rows]:
                    row.apply_pixmap(pix)
            except RuntimeError:
                continue

    def _show_current_page(self) -> None:
        if not self._groups:
            self._render_empty_message("No duplicate or similar files found.")
            return

        total_pages = max(1, -(-len(self._groups) // PAGE_SIZE))
        self._current_page = max(1, min(self._current_page, total_pages))
        start = (self._current_page - 1) * PAGE_SIZE
        page_groups = self._groups[start : start + PAGE_SIZE]

        self._clear_results_widgets()
        for grp in page_groups:
            card = _MediaGroupCard(
                files=grp,
                selected_paths=self._selected_paths,
                thumb_cache=self._thumb_cache,
                request_thumb_fn=self._request_thumbnail,
                on_toggle_fn=self._on_file_toggled,
                on_keep_fn=self._keep_one_in_group,
            )
            self._page_cards.append(card)
            self._results_layout.addWidget(card)
        self._results_layout.addStretch(1)
        self._scroll.verticalScrollBar().setValue(0)
        self._update_pagination_controls()

    def _update_pagination_controls(self) -> None:
        total_pages = max(1, -(-len(self._groups) // PAGE_SIZE))
        self._page_label.setText(f"Page {self._current_page} of {total_pages}")
        self._prev_btn.setEnabled(self._current_page > 1)
        self._next_btn.setEnabled(self._current_page < total_pages)
        self._jump_input.setEnabled(total_pages > 1)
        self._go_btn.setEnabled(total_pages > 1)

    def _go_page(self, delta: int) -> None:
        total_pages = max(1, -(-len(self._groups) // PAGE_SIZE))
        new_page = max(1, min(total_pages, self._current_page + delta))
        if new_page != self._current_page:
            self._current_page = new_page
            self._show_current_page()

    def _jump_page(self) -> None:
        try:
            page = int(self._jump_input.text().strip())
        except ValueError:
            return
        total_pages = max(1, -(-len(self._groups) // PAGE_SIZE))
        self._current_page = max(1, min(total_pages, page))
        self._show_current_page()

    def _on_file_toggled(self, info: MediaFileInfo, checked: bool) -> None:
        if checked:
            self._selected_paths.add(info.path)
        else:
            self._selected_paths.discard(info.path)
        self._update_trash_button()

    def _keep_one_in_group(
        self, card: _MediaGroupCard, files: list[MediaFileInfo], newest: bool
    ) -> None:
        keeper = sorted(files, key=lambda f: f.created, reverse=newest)[0]
        for row in card.rows:
            should_trash = row.info.path != keeper.path
            if should_trash:
                self._selected_paths.add(row.info.path)
            else:
                self._selected_paths.discard(row.info.path)
            row.set_checked_quietly(should_trash)
        self._update_trash_button()

    def _auto_keep_all(self, newest: bool) -> None:
        self._selected_paths.clear()
        for grp in self._groups:
            if len(grp) < 2:
                continue
            keeper = sorted(grp, key=lambda f: f.created, reverse=newest)[0]
            for f in grp:
                if f.path != keeper.path:
                    self._selected_paths.add(f.path)

        for card in self._page_cards:
            for row in card.rows:
                row.set_checked_quietly(row.info.path in self._selected_paths)

        self._update_trash_button()
        label = "newest" if newest else "oldest"
        self._status_label.setText(
            f"Selected {len(self._selected_paths)} duplicate(s) across all groups (keeping {label})."
        )

    def _deselect_all(self) -> None:
        self._selected_paths.clear()
        for card in self._page_cards:
            for row in card.rows:
                row.set_checked_quietly(False)
        self._update_trash_button()
        self._status_label.setText("All selections cleared.")

    def _requires_admin_for_selection(self) -> bool:
        if any(requires_admin_for_path(p) for p in self._selected_paths):
            return True
        if self._groups and self._scan_folder and requires_admin_for_path(self._scan_folder):
            return True
        return False

    def _update_trash_button(self) -> None:
        n = len(self._selected_paths)
        if self._requires_admin_for_selection():
            self._trash_btn.setText("Send to Recycle Bin (Admin Required)")
            self._trash_btn.setEnabled(False)
            self._trash_btn.setToolTip(
                "Administrator privileges are required to delete files from this location. "
                "Click 'Restart as Administrator' in the sidebar."
            )
        else:
            self._trash_btn.setText(f"Send to Recycle Bin ({n})")
            self._trash_btn.setEnabled(n > 0 and not self._is_busy)
            self._trash_btn.setToolTip(
                "Move selected duplicate files safely to Windows Recycle Bin." if n > 0 else ""
            )

    def _update_stats(self) -> None:
        g_count = len(self._groups)
        f_count = sum(len(g) for g in self._groups)
        waste = calculate_recoverable_space(self._groups)
        self._pill_groups.setText(f"Groups: {g_count}")
        self._pill_files.setText(f"Duplicates: {f_count}")
        self._header_recoverable_lbl.setText(format_size(waste))
        has_groups = g_count > 0
        self._keep_newest_all_btn.setEnabled(has_groups and not self._is_busy)
        self._keep_oldest_all_btn.setEnabled(has_groups and not self._is_busy)
        self._deselect_all_btn.setEnabled(has_groups and not self._is_busy)
        self._update_trash_button()
        self.recoverable_changed.emit(waste)

    def _trash_selected(self) -> None:
        if not self._selected_paths or self._is_busy or self._requires_admin_for_selection():
            return
        paths = list(self._selected_paths)
        est_bytes = 0
        seen_norms = set()
        for grp in self._groups:
            for f in grp:
                norm = os.path.normpath(f.path)
                if f.path in self._selected_paths and norm not in seen_norms:
                    seen_norms.add(norm)
                    est_bytes += f.size

        reply = QMessageBox.question(
            self,
            "Confirm Move to Recycle Bin",
            (
                f"Move {len(paths)} selected duplicate file(s) ({format_size(est_bytes)}) "
                "to the Windows Recycle Bin?\n\n"
                "You can restore deleted files from the Recycle Bin if needed."
            ),
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if reply != QMessageBox.Yes:
            return

        self._is_busy = True
        self._scan_btn.setEnabled(False)
        self._trash_btn.setEnabled(False)
        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 0)
        self._status_label.setText(f"Moving {len(paths)} file(s) to Recycle Bin...")

        worker = _MediaTrashWorker(paths)
        self._active_workers.add(worker)
        worker.signals.finished.connect(
            lambda deleted, missing, errors, w=worker: self._on_trash_finished(
                deleted, missing, errors, w
            )
        )
        QThreadPool.globalInstance().start(worker)

    def _on_trash_finished(
        self,
        deleted: set[str],
        missing: list[str],
        errors: list[str],
        worker: QRunnable,
    ) -> None:
        self._active_workers.discard(worker)
        self._is_busy = False
        self._scan_btn.setEnabled(True)
        self._progress_bar.setVisible(False)

        self._selected_paths -= deleted
        deleted_norms = {os.path.normcase(os.path.normpath(p)) for p in deleted}

        updated_groups: list[list[MediaFileInfo]] = []
        for grp in self._groups:
            remaining = [
                f
                for f in grp
                if os.path.normcase(os.path.normpath(f.path)) not in deleted_norms
            ]
            if len(remaining) > 1:
                updated_groups.append(remaining)
        self._groups = updated_groups

        self._update_stats()
        self._show_current_page()

        trashed = len(deleted) - len(missing)
        self._status_label.setText(f"Moved {trashed} file(s) to Windows Recycle Bin.")
        if errors:
            preview = "\n".join(errors[:20])
            if len(errors) > 20:
                preview += f"\n... and {len(errors) - 20} more."
            QMessageBox.warning(
                self,
                "Some Files Could Not Be Deleted",
                f"{len(errors)} file(s) failed:\n\n{preview}",
            )

    def shutdown(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
