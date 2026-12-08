"""Primary Auditor tab: multi-threaded scanning, sortable/filterable table, and details side panel."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Optional

from PIL import Image

from PySide6.QtCore import (
    QAbstractTableModel,
    QFileInfo,
    QModelIndex,
    QObject,
    QRectF,
    QRunnable,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QThread,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from core.matcher import FolderMatcher
from core.models import (
    APPDATA_AND_USER_LOCATIONS,
    AuditedFolder,
    FolderStatus,
    InstalledApp,
    TargetLocation,
    UserFolderMetadata,
    format_size,
    format_timestamp,
)
from core.quick_cleaner import (
    is_running_as_admin,
    relaunch_as_admin,
    requires_admin_for_path,
)
from core.registry_reader import collect_installed_apps
from core.scanner import (
    clear_app_caches,
    inspect_app_cache_targets,
    safe_send_to_recycle_bin,
    scan_single_folder,
    scan_target_directories,
)
from core.ai_config import AIConfig
from core.ai_providers import create_provider
from core.win_icon import apply_explorer_folder_icon, remove_explorer_folder_icon
from db.database import MetadataDatabase
from ui.ai_settings_dialog import AIExplanationDialog, AISettingsDialog
from ui.edit_dialog import EditFolderDialog
from ui.widgets import ElidedLabel, render_svg_icon

_FROZEN_ROOT = getattr(sys, "_MEIPASS", None)
ASSETS_ICONS_DIR = (
    (Path(_FROZEN_ROOT) / "assets" / "icons")
    if _FROZEN_ROOT
    else (Path(__file__).resolve().parent.parent / "assets" / "icons")
)


def _load_pixmap_fallback(filepath: str) -> QPixmap:
    """Decode ICO/raster image via Pillow when Qt imageformat plugins return null."""
    try:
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
            return QPixmap.fromImage(qimg)
    except Exception:
        return QPixmap()

_STATUS_COLORS: dict[FolderStatus, tuple[str, str, str]] = {
    FolderStatus.ACTIVE: ("#1d3b2f", "#346951", "#a6e3a1"),
    FolderStatus.SYSTEM_PROTECTED: ("#1b2c48", "#35588c", "#89b4fa"),
    FolderStatus.LIKELY_ORPHAN: ("#3d281c", "#754a30", "#fab387"),
    FolderStatus.UNKNOWN: ("#313244", "#4c4f69", "#a6adc8"),
    FolderStatus.CUSTOM_VERIFIED: ("#342349", "#63428c", "#cba6f7"),
}

_STATUS_PILL_ATTR: dict[FolderStatus, str] = {
    FolderStatus.ACTIVE: "active",
    FolderStatus.SYSTEM_PROTECTED: "system",
    FolderStatus.LIKELY_ORPHAN: "orphan",
    FolderStatus.UNKNOWN: "unknown",
    FolderStatus.CUSTOM_VERIFIED: "verified",
}

_STATUS_FALLBACK_SVG: dict[FolderStatus, str] = {
    FolderStatus.ACTIVE: "folder_active.svg",
    FolderStatus.SYSTEM_PROTECTED: "folder_system.svg",
    FolderStatus.LIKELY_ORPHAN: "folder_orphan.svg",
    FolderStatus.UNKNOWN: "folder_unknown.svg",
    FolderStatus.CUSTOM_VERIFIED: "folder_verified.svg",
}


class FolderIconCache:
    """Resolves and caches QIcons for custom logos, Windows executables, and fallback SVGs."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], QIcon] = {}
        self._file_provider = QFileIconProvider()
        self._fallback_icons: dict[FolderStatus, QIcon] = {}
        for status, filename in _STATUS_FALLBACK_SVG.items():
            svg_path = ASSETS_ICONS_DIR / filename
            if svg_path.is_file():
                rendered = render_svg_icon(str(svg_path))
                self._fallback_icons[status] = (
                    rendered if not rendered.isNull() else QIcon(str(svg_path))
                )
        default_svg = ASSETS_ICONS_DIR / "folder_default.svg"
        if default_svg.is_file():
            rendered_default = render_svg_icon(str(default_svg))
            self._default_icon = (
                rendered_default if not rendered_default.isNull() else QIcon(str(default_svg))
            )
        else:
            self._default_icon = QIcon()

    def get_icon(self, item: AuditedFolder) -> QIcon:
        eff_path = item.effective_icon_path
        cache_key = (eff_path.lower() if eff_path else "", item.status.value)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        icon: Optional[QIcon] = None
        if eff_path and os.path.isfile(eff_path):
            ext = Path(eff_path).suffix.lower()
            if ext == ".svg":
                candidate = render_svg_icon(eff_path)
                if candidate.isNull():
                    candidate = QIcon(eff_path)
                if not candidate.isNull():
                    icon = candidate
            elif ext in {".png", ".jpg", ".jpeg", ".ico", ".bmp", ".webp", ".gif"}:
                pix = QPixmap(eff_path)
                if pix.isNull():
                    pix = _load_pixmap_fallback(eff_path)
                if not pix.isNull():
                    icon = QIcon(pix)
                else:
                    candidate = QIcon(eff_path)
                    if not candidate.isNull():
                        icon = candidate
                    else:
                        extracted = self._file_provider.icon(QFileInfo(eff_path))
                        if not extracted.isNull():
                            icon = extracted
            else:
                extracted = self._file_provider.icon(QFileInfo(eff_path))
                if not extracted.isNull():
                    icon = extracted

        if icon is None or icon.isNull():
            icon = self._fallback_icons.get(item.status, self._default_icon)

        self._cache[cache_key] = icon
        return icon

    def invalidate_path(self, path: str) -> None:
        if not path:
            return
        lower = path.lower()
        for key in [k for k in self._cache if k[0] == lower]:
            self._cache.pop(key, None)


class AuditorTableModel(QAbstractTableModel):
    """Table model storing AuditedFolder items with numeric/timestamp sort roles."""

    COL_ICON = 0
    COL_NAME = 1
    COL_LOCATION = 2
    COL_SIZE = 3
    COL_MODIFIED = 4
    COL_LINKED_APP = 5
    COL_STATUS = 6

    HEADERS = (
        "Icon",
        "Folder Name / Custom Name",
        "Location",
        "Size",
        "Last Modified",
        "Linked App",
        "Status",
    )

    ITEM_ROLE = Qt.UserRole + 1

    def __init__(self, icon_cache: FolderIconCache, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._items: list[AuditedFolder] = []
        self._icon_cache = icon_cache

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._items)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.DisplayRole,
    ) -> object:
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> object:
        if not index.isValid() or not (0 <= index.row() < len(self._items)):
            return None

        item = self._items[index.row()]
        col = index.column()

        if role == self.ITEM_ROLE:
            return item

        if role == Qt.DecorationRole and col == self.COL_ICON:
            return self._icon_cache.get_icon(item)

        if role == Qt.DisplayRole:
            if col == self.COL_NAME:
                return item.display_name
            if col == self.COL_LOCATION:
                return item.location.value
            if col == self.COL_SIZE:
                return format_size(item.size_bytes)
            if col == self.COL_MODIFIED:
                ts_str = format_timestamp(item.last_modified)
                if item.last_modified > 0:
                    return f"{ts_str.split(' ')[0]}  ({item.days_inactive}d ago)"
                return "Unknown"
            if col == self.COL_LINKED_APP:
                return item.linked_app or "—"
            if col == self.COL_STATUS:
                return item.status.value
            return ""

        if role == Qt.UserRole:
            if col == self.COL_NAME:
                return item.display_name.lower()
            if col == self.COL_LOCATION:
                return item.location.value.lower()
            if col == self.COL_SIZE:
                return item.size_bytes
            if col == self.COL_MODIFIED:
                return item.last_modified
            if col == self.COL_LINKED_APP:
                return (item.linked_app or "").lower()
            if col == self.COL_STATUS:
                return item.status.value.lower()
            return ""

        if role == Qt.TextAlignmentRole:
            if col in (self.COL_ICON, self.COL_LOCATION, self.COL_STATUS):
                return int(Qt.AlignCenter)
            if col == self.COL_SIZE:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)

        if role == Qt.ToolTipRole:
            lines = [
                f"Folder: {item.actual_name}",
                f"Path: {item.folder_path}",
                f"Size: {format_size(item.size_bytes)} ({item.folder.file_count:,} files)",
                f"Modified: {format_timestamp(item.last_modified)}",
                f"Status: {item.status.value}",
            ]
            if item.linked_app:
                lines.append(f"Linked App: {item.linked_app}")
            if item.match_reason:
                lines.append(f"Reason: {item.match_reason}")
            return "\n".join(lines)

        return None

    def set_items(self, items: list[AuditedFolder]) -> None:
        self.beginResetModel()
        self._items = list(items)
        self.endResetModel()

    def item_at(self, row: int) -> Optional[AuditedFolder]:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def update_item(self, updated: AuditedFolder) -> int:
        for row, current in enumerate(self._items):
            if current.normalized_path == updated.normalized_path:
                self._items[row] = updated
                left = self.index(row, 0)
                right = self.index(row, self.columnCount() - 1)
                self.dataChanged.emit(left, right)
                return row
        return -1

    def remove_by_path(self, normalized_path: str) -> bool:
        for row, current in enumerate(self._items):
            if current.normalized_path == normalized_path:
                self.beginRemoveRows(QModelIndex(), row, row)
                self._items.pop(row)
                self.endRemoveRows()
                return True
        return False


class AuditorFilterProxyModel(QSortFilterProxyModel):
    """Proxy model handling search text, target location filter, status filter, and sorting."""

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._target_filter: Optional[set[TargetLocation]] = None
        self._status_filter: Optional[FolderStatus] = None
        self._search_text: str = ""
        self.setSortRole(Qt.UserRole)
        self.setDynamicSortFilter(True)

    @staticmethod
    def _coerce_targets(
        target: TargetLocation | str | frozenset[TargetLocation] | set[TargetLocation] | None,
    ) -> Optional[set[TargetLocation]]:
        if target is None:
            return None
        if isinstance(target, TargetLocation):
            return {target}
        if isinstance(target, str):
            return {TargetLocation(target)}
        return {t if isinstance(t, TargetLocation) else TargetLocation(t) for t in target}

    def set_filters(
        self,
        target: TargetLocation | str | frozenset[TargetLocation] | set[TargetLocation] | None,
        status: FolderStatus | str | None,
        search_text: str,
    ) -> None:
        coerced_target = self._coerce_targets(target)
        coerced_status = (
            FolderStatus(status) if isinstance(status, str) else status
        )
        if hasattr(self, "beginFilterChange"):
            self.beginFilterChange()
            self._target_filter = coerced_target
            self._status_filter = coerced_status
            self._search_text = search_text.strip().lower()
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self._target_filter = coerced_target
            self._status_filter = coerced_status
            self._search_text = search_text.strip().lower()
            self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        model = self.sourceModel()
        if not isinstance(model, AuditorTableModel):
            return True
        item = model.item_at(source_row)
        if item is None:
            return False

        if self._target_filter is not None and item.location not in self._target_filter:
            return False
        if self._status_filter is not None and item.status != self._status_filter:
            return False
        if self._search_text:
            haystack = " ".join(
                (
                    item.actual_name,
                    item.display_name,
                    item.linked_app,
                    item.publisher,
                    item.folder_path,
                    item.notes,
                    item.location.value,
                )
            ).lower()
            if self._search_text not in haystack:
                return False
        return True

    def filtered_summary(self) -> tuple[int, int, dict[FolderStatus, int]]:
        """Return (row_count, total_bytes, status_counts) across currently visible rows."""
        model = self.sourceModel()
        counts: dict[FolderStatus, int] = {st: 0 for st in FolderStatus}
        if not isinstance(model, AuditorTableModel):
            return 0, 0, counts

        total_bytes = 0
        visible = self.rowCount()
        for proxy_row in range(visible):
            src_row = self.mapToSource(self.index(proxy_row, 0)).row()
            item = model.item_at(src_row)
            if item is not None:
                total_bytes += item.size_bytes
                counts[item.status] = counts.get(item.status, 0) + 1
        return visible, total_bytes, counts


class FolderNameDelegate(QStyledItemDelegate):
    """Renders custom display name with muted actual folder subtitle when renamed."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        item = index.data(AuditorTableModel.ITEM_ROLE)
        if not isinstance(item, AuditedFolder) or item.display_name == item.actual_name:
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)

        painter.save()
        rect = opt.rect.adjusted(10, 4, -8, -4)
        top_rect = QRectF(rect.left(), rect.top(), rect.width(), rect.height() * 0.54)
        bot_rect = QRectF(
            rect.left(),
            rect.top() + rect.height() * 0.52,
            rect.width(),
            rect.height() * 0.48,
        )

        primary_font = QFont(opt.font)
        primary_font.setWeight(QFont.DemiBold)
        painter.setFont(primary_font)
        painter.setPen(QColor("#cdd6f4"))
        elided_main = painter.fontMetrics().elidedText(
            item.display_name, Qt.ElideRight, int(top_rect.width())
        )
        painter.drawText(top_rect, Qt.AlignLeft | Qt.AlignVCenter, elided_main)

        sub_font = QFont(opt.font)
        sub_font.setPointSizeF(max(8.0, opt.font.pointSizeF() - 1.5))
        painter.setFont(sub_font)
        painter.setPen(QColor("#9399b2"))
        elided_sub = painter.fontMetrics().elidedText(
            item.actual_name, Qt.ElideRight, int(bot_rect.width())
        )
        painter.drawText(bot_rect, Qt.AlignLeft | Qt.AlignVCenter, elided_sub)
        painter.restore()


class StatusBadgeDelegate(QStyledItemDelegate):
    """Paints rounded colored status pill badges inside the Status column."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        item = index.data(AuditorTableModel.ITEM_ROLE)
        if not isinstance(item, AuditedFolder):
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)

        bg_hex, border_hex, text_hex = _STATUS_COLORS.get(
            item.status, ("#313244", "#4c4f69", "#cdd6f4")
        )

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        pill_font = QFont(opt.font)
        pill_font.setPointSizeF(max(8.5, opt.font.pointSizeF() - 1.0))
        pill_font.setWeight(QFont.Bold)
        painter.setFont(pill_font)

        label = item.status.value
        metrics = painter.fontMetrics()
        text_width = metrics.horizontalAdvance(label)
        pill_width = min(opt.rect.width() - 12, text_width + 20)
        pill_height = 24
        pill_x = opt.rect.center().x() - pill_width / 2
        pill_y = opt.rect.center().y() - pill_height / 2
        pill_rect = QRectF(pill_x, pill_y, pill_width, pill_height)

        painter.setBrush(QColor(bg_hex))
        painter.setPen(QPen(QColor(border_hex), 1.0))
        painter.drawRoundedRect(pill_rect, 11.0, 11.0)

        painter.setPen(QColor(text_hex))
        painter.drawText(pill_rect, Qt.AlignCenter, label)
        painter.restore()


class _ScanSignals(QObject):
    progress = Signal(int, int, str)
    finished = Signal(object, object)  # list[AuditedFolder], list[InstalledApp]
    cancelled = Signal()
    error = Signal(str)


class _AuditorScanWorker(QRunnable):
    """Background worker executing Registry + Program scan + Directory scan + Fuzzy match."""

    def __init__(
        self,
        target_filter: TargetLocation | frozenset[TargetLocation] | None,
        metadata_snapshot: dict[str, UserFolderMetadata],
        cancel_event: threading.Event,
    ) -> None:
        super().__init__()
        self.signals = _ScanSignals()
        self._target_filter = target_filter
        self._metadata_snapshot = metadata_snapshot
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            self.signals.progress.emit(0, 0, "Collecting installed apps from Registry & Shortcuts...")
            apps = collect_installed_apps(
                cancel_event=self._cancel_event,
                progress_callback=lambda msg: self.signals.progress.emit(0, 0, msg),
            )
            if self._cancel_event.is_set():
                self.signals.cancelled.emit()
                return

            scanned = scan_target_directories(
                target_filter=self._target_filter,
                cancel_event=self._cancel_event,
                progress_callback=lambda done, total, name: self.signals.progress.emit(
                    done, total, f"Scanning {name}..."
                ),
            )
            if self._cancel_event.is_set():
                self.signals.cancelled.emit()
                return

            self.signals.progress.emit(len(scanned), len(scanned), "Matching folders against installed apps...")
            matcher = FolderMatcher(apps)
            audited = matcher.evaluate_all(scanned, metadata_map=self._metadata_snapshot)
            self.signals.finished.emit(audited, apps)
        except Exception:
            self.signals.error.emit(traceback.format_exc())


class _TrashSignals(QObject):
    finished = Signal(str, str)  # normalized_path, folder_name
    error = Signal(str)


class _TrashFolderWorker(QRunnable):
    """Background worker moving a single folder to Windows Recycle Bin via send2trash."""

    def __init__(
        self,
        folder_path: str,
        normalized_path: str,
        folder_name: str,
        whitelisted_paths: set[str],
    ) -> None:
        super().__init__()
        self.signals = _TrashSignals()
        self._folder_path = folder_path
        self._normalized_path = normalized_path
        self._folder_name = folder_name
        self._whitelisted_paths = whitelisted_paths

    def run(self) -> None:
        try:
            safe_send_to_recycle_bin(
                self._folder_path,
                user_whitelisted_paths=self._whitelisted_paths,
            )
            self.signals.finished.emit(self._normalized_path, self._folder_name)
        except Exception as exc:
            self.signals.error.emit(str(exc))


class _CacheInspectSignals(QObject):
    finished = Signal(object, object)  # AuditedFolder, list[tuple[str, str, int]]
    error = Signal(str)


class _CacheInspectWorker(QRunnable):
    """Background worker discovering disposable cache subfolders inside an app directory."""

    def __init__(self, item: AuditedFolder) -> None:
        super().__init__()
        self.signals = _CacheInspectSignals()
        self._item = item

    def run(self) -> None:
        try:
            targets = inspect_app_cache_targets(self._item.folder_path)
            self.signals.finished.emit(self._item, targets)
        except Exception as exc:
            self.signals.error.emit(str(exc))


class _CacheCleanSignals(QObject):
    finished = Signal(object, object, object, object)  # AuditedFolder, freed_bytes, deleted, skipped
    error = Signal(str)


class _CacheCleanWorker(QRunnable):
    """Background worker clearing app cache subfolders via send2trash and rescanning folder."""

    def __init__(
        self,
        item: AuditedFolder,
        cache_paths: list[str],
        whitelisted_paths: set[str],
    ) -> None:
        super().__init__()
        self.signals = _CacheCleanSignals()
        self._item = item
        self._cache_paths = cache_paths
        self._whitelisted_paths = whitelisted_paths

    def run(self) -> None:
        try:
            freed, deleted, skipped = clear_app_caches(
                self._item.folder_path,
                self._cache_paths,
                user_whitelisted_paths=self._whitelisted_paths,
            )
            rescanned = scan_single_folder(self._item.folder_path, self._item.location)
            updated_item = AuditedFolder(
                folder=rescanned,
                status=self._item.status,
                linked_app=self._item.linked_app,
                publisher=self._item.publisher,
                confidence=self._item.confidence,
                match_reason=self._item.match_reason,
                matched_icon_path=self._item.matched_icon_path,
                user_meta=self._item.user_meta,
                is_hardcoded_protected=self._item.is_hardcoded_protected,
                is_user_whitelisted=self._item.is_user_whitelisted,
                days_inactive=self._item.days_inactive,
            )
            self.signals.finished.emit(updated_item, freed, deleted, skipped)
        except Exception as exc:
            self.signals.error.emit(str(exc))


class _AIExplainWorker(QThread):
    finished_ok = Signal(str, str, str)
    failed = Signal(str)

    def __init__(self, config: AIConfig, item: AuditedFolder) -> None:
        super().__init__()
        self._config = config
        self._item = item

    def _sample_entries(self, path: str, limit: int = 25) -> str:
        try:
            entries = []
            with os.scandir(path) as it:
                for idx, entry in enumerate(it):
                    if idx >= limit:
                        entries.append("... (more items)")
                        break
                    kind = "DIR" if entry.is_dir(follow_symlinks=False) else "FILE"
                    entries.append(f"- [{kind}] {entry.name}")
            return "\n".join(entries) if entries else "(empty folder)"
        except Exception as e:
            return f"(could not list entries: {e})"

    def run(self) -> None:
        try:
            item = self._item
            sample = self._sample_entries(item.folder_path)
            system_prompt = (
                "You are a Windows system & application storage expert helping a user decide "
                "whether an unknown folder can be safely deleted. Be concise, practical, and accurate. "
                "Do not guess file contents you didn't see."
            )
            user_prompt = (
                f"Explain this Windows folder so the user can decide whether to keep or delete it:\n\n"
                f"Folder Name: {item.actual_name}\n"
                f"Full Path: {item.folder_path}\n"
                f"Location Category: {item.location.value}\n"
                f"Current Status: {item.status.value} ({item.match_reason})\n"
                f"Size: {format_size(item.size_bytes)} "
                f"({item.folder.file_count:,} files, {item.folder.dir_count:,} subfolders)\n"
                f"Last Modified: {format_timestamp(item.last_modified)} ({item.days_inactive} days ago)\n"
                f"Linked App: {item.linked_app or 'None detected'}\n\n"
                f"Top-level entries:\n{sample}\n\n"
                "Please answer clearly with these 4 sections:\n"
                "1. What this folder is (which app, tool, or Windows component creates it)\n"
                "2. Typical contents (based on the folder name and top-level entries)\n"
                "3. Where it is usually used\n"
                "4. Deletion safety (Safe / Caution / Unsafe — and what happens if deleted)"
            )
            provider = create_provider(self._config)
            reply = provider.chat(system_prompt, user_prompt)
            self.finished_ok.emit(item.display_name, item.folder_path, reply)
        except Exception as e:
            self.failed.emit(str(e))


class AuditorTab(QWidget):
    """Main tab housing the top toolbar, folder table, and folder details/edit side panel."""

    scan_summary_changed = Signal(int, object)  # folder_count, total_bytes (64-bit safe)

    def __init__(self, database: MetadataDatabase, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._db = database
        self._icon_cache = FolderIconCache()
        self._installed_apps: list[InstalledApp] = []
        self._active_cancel_event: Optional[threading.Event] = None
        self._is_scanning = False
        self._active_workers: set[QRunnable] = set()
        self._ai_worker: Optional[_AIExplainWorker] = None

        self._model = AuditorTableModel(self._icon_cache, self)
        self._proxy = AuditorFilterProxyModel(self)
        self._proxy.setSourceModel(self._model)

        self._build_ui()
        self._connect_signals()
        self._update_summary_ui()
        self._update_details_panel(None)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        # Header Row
        title_row = QHBoxLayout()
        header_col = QVBoxLayout()
        header_col.setSpacing(2)
        title = QLabel("Directory Auditor")
        title.setObjectName("SectionHeader")
        subtitle = QLabel(
            "Identify orphaned leftovers across Roaming, Local, LocalLow, and User Root safely."
        )
        subtitle.setObjectName("MutedLabel")
        header_col.addWidget(title)
        header_col.addWidget(subtitle)
        title_row.addLayout(header_col, 1)

        # Total Size Card
        total_card = QFrame()
        total_card.setObjectName("SummaryChip")
        total_layout = QHBoxLayout(total_card)
        total_layout.setContentsMargins(14, 8, 14, 8)
        total_layout.setSpacing(10)
        total_prefix = QLabel("Showing:")
        total_prefix.setObjectName("MutedLabel")
        self._total_size_label = QLabel("0 folders · 0 B")
        self._total_size_label.setObjectName("TotalSizeValue")
        total_layout.addWidget(total_prefix)
        total_layout.addWidget(self._total_size_label)
        title_row.addWidget(total_card)
        layout.addLayout(title_row)

        # Filter & Scan Toolbar
        toolbar_card = QFrame()
        toolbar_card.setObjectName("Card")
        toolbar = QHBoxLayout(toolbar_card)
        toolbar.setContentsMargins(12, 10, 12, 10)
        toolbar.setSpacing(10)

        self._scan_btn = QPushButton("Scan Folders")
        self._scan_btn.setObjectName("PrimaryButton")
        self._scan_btn.setMinimumWidth(122)
        self._scan_btn.setCursor(Qt.PointingHandCursor)
        toolbar.addWidget(self._scan_btn)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setObjectName("DangerButton")
        self._cancel_btn.setCursor(Qt.PointingHandCursor)
        self._cancel_btn.setVisible(False)
        toolbar.addWidget(self._cancel_btn)

        toolbar.addWidget(QLabel("Target:"))
        self._target_combo = QComboBox()
        self._target_combo.addItem("All Locations (Full Audit)", userData=None)
        self._target_combo.addItem("AppData & User Root", userData=APPDATA_AND_USER_LOCATIONS)
        for loc in TargetLocation:
            self._target_combo.addItem(loc.value, userData=loc)
        self._target_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self._target_combo.setMinimumContentsLength(22)
        self._target_combo.setMinimumWidth(195)
        toolbar.addWidget(self._target_combo)

        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Search folder name, linked app, path, or notes...")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMinimumWidth(180)
        toolbar.addWidget(self._search_input, 1)

        toolbar.addWidget(QLabel("Status:"))
        self._status_combo = QComboBox()
        self._status_combo.addItem("All Statuses", userData=None)
        for st in FolderStatus:
            self._status_combo.addItem(st.value, userData=st)
        self._status_combo.setMinimumWidth(155)
        toolbar.addWidget(self._status_combo)

        layout.addWidget(toolbar_card)

        # Status Breakdown Strip & Progress Strip
        stats_row = QHBoxLayout()
        stats_row.setSpacing(8)
        self._chip_labels: dict[FolderStatus, QLabel] = {}
        for st in (
            FolderStatus.ACTIVE,
            FolderStatus.LIKELY_ORPHAN,
            FolderStatus.UNKNOWN,
            FolderStatus.SYSTEM_PROTECTED,
            FolderStatus.CUSTOM_VERIFIED,
        ):
            chip = QLabel(f"{st.value}: 0")
            chip.setProperty("pill", _STATUS_PILL_ATTR[st])
            self._chip_labels[st] = chip
            stats_row.addWidget(chip)
        stats_row.addStretch(1)
        layout.addLayout(stats_row)

        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(False)
        layout.addWidget(self._progress_bar)

        # Main Split View: Table + Side Details Panel
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)

        # Table Container
        self._table = QTableView()
        self._table.setModel(self._proxy)
        self._table.setSortingEnabled(True)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setShowGrid(False)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(44)
        self._table.setIconSize(QSize(24, 24))
        self._table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._table.setItemDelegateForColumn(
            AuditorTableModel.COL_NAME, FolderNameDelegate(self._table)
        )
        self._table.setItemDelegateForColumn(
            AuditorTableModel.COL_STATUS, StatusBadgeDelegate(self._table)
        )

        header = self._table.horizontalHeader()
        header.setMinimumSectionSize(44)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(AuditorTableModel.COL_ICON, QHeaderView.Fixed)
        self._table.setColumnWidth(AuditorTableModel.COL_ICON, 46)
        header.setSectionResizeMode(AuditorTableModel.COL_NAME, QHeaderView.Stretch)
        header.setSectionResizeMode(AuditorTableModel.COL_LOCATION, QHeaderView.Interactive)
        self._table.setColumnWidth(AuditorTableModel.COL_LOCATION, 96)
        header.setSectionResizeMode(AuditorTableModel.COL_SIZE, QHeaderView.Interactive)
        self._table.setColumnWidth(AuditorTableModel.COL_SIZE, 110)
        header.setSectionResizeMode(AuditorTableModel.COL_MODIFIED, QHeaderView.Interactive)
        self._table.setColumnWidth(AuditorTableModel.COL_MODIFIED, 165)
        header.setSectionResizeMode(AuditorTableModel.COL_LINKED_APP, QHeaderView.Stretch)
        header.setSectionResizeMode(AuditorTableModel.COL_STATUS, QHeaderView.Fixed)
        self._table.setColumnWidth(AuditorTableModel.COL_STATUS, 148)

        # Sort by Size descending by default
        self._table.sortByColumn(AuditorTableModel.COL_SIZE, Qt.DescendingOrder)
        splitter.addWidget(self._table)

        # Right Details / Edit Side Panel
        details_frame = QFrame()
        details_frame.setObjectName("DetailsPanel")
        details_frame.setMinimumWidth(290)
        details_frame.setMaximumWidth(620)
        details_outer = QVBoxLayout(details_frame)
        details_outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)

        panel_body = QWidget()
        panel_body.setObjectName("ScrollBody")
        panel_body.setMinimumWidth(0)
        panel_layout = QVBoxLayout(panel_body)
        panel_layout.setContentsMargins(16, 16, 16, 16)
        panel_layout.setSpacing(12)

        # Panel Header
        panel_top = QHBoxLayout()
        panel_top.setSpacing(12)
        self._detail_icon = QLabel()
        self._detail_icon.setFixedSize(48, 48)
        self._detail_icon.setAlignment(Qt.AlignCenter)
        self._detail_icon.setStyleSheet(
            "background-color: #232334; border: 1px solid #3b3d54; border-radius: 10px;"
        )
        panel_top.addWidget(self._detail_icon)

        name_col = QVBoxLayout()
        name_col.setSpacing(3)
        self._detail_display_name = ElidedLabel("No folder selected", Qt.ElideRight)
        self._detail_display_name.setStyleSheet("font-size: 15px; font-weight: 700;")
        self._detail_actual_name = ElidedLabel(
            "Select a row to inspect details or identify.", Qt.ElideRight
        )
        self._detail_actual_name.setObjectName("MutedLabel")
        name_col.addWidget(self._detail_display_name)
        name_col.addWidget(self._detail_actual_name)
        panel_top.addLayout(name_col, 1)
        panel_layout.addLayout(panel_top)

        self._detail_status_pill = QLabel("Unknown")
        self._detail_status_pill.setProperty("pill", "unknown")
        self._detail_status_pill.setSizePolicy(
            self._detail_status_pill.sizePolicy().horizontalPolicy(),
            self._detail_status_pill.sizePolicy().verticalPolicy(),
        )
        pill_row = QHBoxLayout()
        pill_row.addWidget(self._detail_status_pill)
        pill_row.addStretch(1)
        panel_layout.addLayout(pill_row)

        self._detail_reason = QLabel("")
        self._detail_reason.setObjectName("MutedLabel")
        self._detail_reason.setWordWrap(True)
        panel_layout.addWidget(self._detail_reason)

        # Divider
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("background-color: #383a52; max-height: 1px;")
        panel_layout.addWidget(sep)

        # Metadata fields
        self._detail_path = self._add_detail_field(
            panel_layout, "Folder Path", elide_mode=Qt.ElideMiddle
        )
        self._detail_size = self._add_detail_field(panel_layout, "Total Size & Contents")
        self._detail_modified = self._add_detail_field(panel_layout, "Last Modified")
        self._detail_linked_app = self._add_detail_field(
            panel_layout, "Linked Application", elide_mode=Qt.ElideRight
        )
        self._detail_notes = self._add_detail_field(panel_layout, "Notes")

        panel_layout.addStretch(1)

        # Side Panel Quick Actions
        self._btn_explain_ai = QPushButton("Explain with AI")
        self._btn_explain_ai.setObjectName("PrimaryButton")
        self._btn_edit = QPushButton("Edit / Identify")
        self._btn_edit.setObjectName("PrimaryButton")
        self._btn_open_explorer = QPushButton("Open in Explorer")
        self._btn_open_explorer.setObjectName("YellowButton")
        self._btn_whitelist = QPushButton("Add to Whitelist")
        self._btn_whitelist.setObjectName("GreenButton")
        self._btn_clear_cache = QPushButton("Clear App Cache...")
        self._btn_clear_cache.setObjectName("WarningButton")
        self._btn_delete = QPushButton("Move to Recycle Bin")
        self._btn_delete.setObjectName("DangerButton")

        for btn in (
            self._btn_explain_ai,
            self._btn_edit,
            self._btn_open_explorer,
            self._btn_whitelist,
            self._btn_clear_cache,
            self._btn_delete,
        ):
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(34)

        panel_layout.addWidget(self._btn_explain_ai)
        panel_layout.addWidget(self._btn_edit)
        panel_layout.addWidget(self._btn_open_explorer)
        panel_layout.addWidget(self._btn_whitelist)
        panel_layout.addWidget(self._btn_clear_cache)
        panel_layout.addWidget(self._btn_delete)

        scroll.setWidget(panel_body)
        details_outer.addWidget(scroll)
        splitter.addWidget(details_frame)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([820, 320])
        self._splitter = splitter
        self._details_scroll = scroll

        layout.addWidget(splitter, 1)

        self._scan_status_label = ElidedLabel(
            "Click 'Scan Folders' to analyze your directories.", Qt.ElideRight
        )
        self._scan_status_label.setObjectName("MutedLabel")
        layout.addWidget(self._scan_status_label)

    @staticmethod
    def _add_detail_field(
        parent_layout: QVBoxLayout,
        label_text: str,
        elide_mode: Optional[Qt.TextElideMode] = None,
    ) -> QLabel:
        wrapper = QVBoxLayout()
        wrapper.setSpacing(2)
        caption = QLabel(label_text.upper())
        caption.setStyleSheet("color: #7f849c; font-size: 10px; font-weight: 700; letter-spacing: 0.6px;")
        if elide_mode is not None:
            value: QLabel = ElidedLabel("—", elide_mode=elide_mode)
        else:
            value = QLabel("—")
            value.setWordWrap(True)
        value.setStyleSheet("color: #cdd6f4; font-size: 12px;")
        wrapper.addWidget(caption)
        wrapper.addWidget(value)
        parent_layout.addLayout(wrapper)
        return value

    def _connect_signals(self) -> None:
        self._scan_btn.clicked.connect(self.start_scan)
        self._cancel_btn.clicked.connect(self.cancel_scan)
        self._target_combo.currentIndexChanged.connect(self._apply_filters)
        self._status_combo.currentIndexChanged.connect(self._apply_filters)
        self._search_input.textChanged.connect(self._apply_filters)

        self._table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self._table.doubleClicked.connect(self._on_row_double_clicked)
        self._table.customContextMenuRequested.connect(self._on_context_menu)

        self._btn_explain_ai.clicked.connect(lambda: self._explain_selected_with_ai())
        self._btn_edit.clicked.connect(lambda: self._edit_selected())
        self._btn_open_explorer.clicked.connect(lambda: self._open_selected_in_explorer())
        self._btn_whitelist.clicked.connect(lambda: self._toggle_selected_whitelist())
        self._btn_clear_cache.clicked.connect(lambda: self._clear_selected_cache())
        self._btn_delete.clicked.connect(lambda: self._delete_selected())

    def start_scan(self) -> None:
        """Launch background directory + registry + fuzzy matching scan."""
        if self._is_scanning:
            return

        self._is_scanning = True
        self._active_cancel_event = threading.Event()
        self._scan_btn.setEnabled(False)
        self._cancel_btn.setVisible(True)
        self._cancel_btn.setEnabled(True)
        self._progress_bar.setVisible(True)
        self._progress_bar.setRange(0, 0)  # Indeterminate during registry lookup
        self._scan_status_label.setText("Starting background scan...")

        target_filter = self._target_combo.currentData()
        metadata_snapshot = self._db.get_all_metadata()

        worker = _AuditorScanWorker(
            target_filter=target_filter,
            metadata_snapshot=metadata_snapshot,
            cancel_event=self._active_cancel_event,
        )
        self._active_workers.add(worker)
        worker.signals.progress.connect(self._on_scan_progress)
        worker.signals.finished.connect(
            lambda audited, apps, w=worker: self._on_scan_finished(audited, apps, w)
        )
        worker.signals.cancelled.connect(lambda w=worker: self._on_scan_cancelled(w))
        worker.signals.error.connect(lambda msg, w=worker: self._on_scan_error(msg, w))
        QThreadPool.globalInstance().start(worker)

    def cancel_scan(self) -> None:
        if self._active_cancel_event is not None:
            self._active_cancel_event.set()
            self._cancel_btn.setEnabled(False)
            self._scan_status_label.setText("Cancelling scan...")

    def _on_scan_progress(self, done: int, total: int, message: str) -> None:
        if total > 0:
            self._progress_bar.setRange(0, total)
            self._progress_bar.setValue(done)
            self._scan_status_label.setText(f"{message} ({done}/{total})")
        else:
            self._progress_bar.setRange(0, 0)
            self._scan_status_label.setText(message)

    def _finish_scan_ui_state(self, worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._is_scanning = False
        self._active_cancel_event = None
        self._scan_btn.setEnabled(True)
        self._cancel_btn.setVisible(False)
        self._progress_bar.setVisible(False)

    def _on_scan_finished(
        self,
        audited: list[AuditedFolder],
        apps: list[InstalledApp],
        worker: QRunnable,
    ) -> None:
        self._finish_scan_ui_state(worker)
        self._installed_apps = apps
        self._model.set_items(audited)
        self._apply_filters()
        self._table.sortByColumn(
            self._table.horizontalHeader().sortIndicatorSection(),
            self._table.horizontalHeader().sortIndicatorOrder(),
        )
        self._scan_status_label.setText(
            f"Scan complete: {len(audited)} folders analyzed against {len(apps)} installed apps."
        )
        self._update_details_panel(self._selected_item())

    def _on_scan_cancelled(self, worker: QRunnable) -> None:
        self._finish_scan_ui_state(worker)
        self._scan_status_label.setText("Scan cancelled.")

    def _on_scan_error(self, error_trace: str, worker: QRunnable) -> None:
        self._finish_scan_ui_state(worker)
        self._scan_status_label.setText("Scan failed.")
        QMessageBox.critical(
            self,
            "Scan Error",
            f"An error occurred during scanning:\n\n{error_trace}",
        )

    def _apply_filters(self) -> None:
        target = self._target_combo.currentData()
        status = self._status_combo.currentData()
        search = self._search_input.text()
        self._proxy.set_filters(target=target, status=status, search_text=search)
        self._update_summary_ui()

    def _update_summary_ui(self) -> None:
        count, total_bytes, status_counts = self._proxy.filtered_summary()
        noun = "folder" if count == 1 else "folders"
        self._total_size_label.setText(f"{count} {noun} · {format_size(total_bytes)}")
        for st, lbl in self._chip_labels.items():
            lbl.setText(f"{st.value}: {status_counts.get(st, 0)}")
        self.scan_summary_changed.emit(count, total_bytes)

    def _selected_item(self) -> Optional[AuditedFolder]:
        selection = self._table.selectionModel().selectedRows()
        if not selection:
            return None
        proxy_index = selection[0]
        src_index = self._proxy.mapToSource(proxy_index)
        return self._model.item_at(src_index.row())

    def _on_selection_changed(self) -> None:
        self._update_details_panel(self._selected_item())

    def _on_row_double_clicked(self, index: QModelIndex) -> None:
        if index.isValid():
            self._edit_selected()

    def _update_details_panel(self, item: Optional[AuditedFolder]) -> None:
        if item is None:
            self._detail_icon.clear()
            self._detail_display_name.setText("No folder selected")
            self._detail_actual_name.setText("Click any folder in the table to inspect or edit.")
            self._detail_status_pill.setText("Idle")
            self._detail_status_pill.setProperty("pill", "unknown")
            self._repolish(self._detail_status_pill)
            self._detail_reason.setText("")
            self._detail_path.setText("—")
            self._detail_size.setText("—")
            self._detail_modified.setText("—")
            self._detail_linked_app.setText("—")
            self._detail_notes.setText("—")
            self._btn_clear_cache.setText("Clear App Cache...")
            self._btn_clear_cache.setToolTip("")
            self._btn_delete.setText("Move to Recycle Bin")
            self._btn_delete.setToolTip("")
            for btn in (
                self._btn_explain_ai,
                self._btn_edit,
                self._btn_open_explorer,
                self._btn_whitelist,
                self._btn_clear_cache,
                self._btn_delete,
            ):
                btn.setEnabled(False)
            return

        icon = self._icon_cache.get_icon(item)
        self._detail_icon.setPixmap(icon.pixmap(36, 36))
        self._detail_display_name.setText(item.display_name)
        if item.display_name != item.actual_name:
            self._detail_actual_name.setText(f"Folder: {item.actual_name} ({item.location.value})")
        else:
            self._detail_actual_name.setText(f"Location: {item.location.value}")

        self._detail_status_pill.setText(item.status.value)
        self._detail_status_pill.setProperty("pill", _STATUS_PILL_ATTR[item.status])
        self._repolish(self._detail_status_pill)
        self._detail_reason.setText(item.match_reason)

        self._detail_path.setText(item.folder_path)
        self._detail_size.setText(
            f"{format_size(item.size_bytes)}  "
            f"({item.folder.file_count:,} files, {item.folder.dir_count:,} subfolders)"
        )
        self._detail_modified.setText(
            f"{format_timestamp(item.last_modified)} ({item.days_inactive} days ago)"
        )
        linked_str = item.linked_app or "None detected"
        if item.publisher and item.linked_app:
            linked_str = f"{item.linked_app} ({item.publisher})"
        elif item.publisher:
            linked_str = item.publisher
        self._detail_linked_app.setText(linked_str)
        self._detail_notes.setText(item.notes or "No notes added.")

        self._btn_explain_ai.setEnabled(
            self._ai_worker is None or not self._ai_worker.isRunning()
        )
        self._btn_edit.setEnabled(True)
        self._btn_open_explorer.setEnabled(True)

        if item.is_hardcoded_protected:
            self._btn_whitelist.setEnabled(False)
            self._btn_whitelist.setText("Hardcoded System Protection")
        elif item.is_user_whitelisted:
            self._btn_whitelist.setEnabled(True)
            self._btn_whitelist.setText("Remove from Whitelist")
        else:
            self._btn_whitelist.setEnabled(True)
            self._btn_whitelist.setText("Add to Whitelist")

        block_reason = self._action_block_reason(item)
        if block_reason == "protected":
            self._btn_clear_cache.setEnabled(False)
            self._btn_clear_cache.setText("Clear App Cache...")
            self._btn_clear_cache.setToolTip(
                "Cache cleanup is disabled for protected/whitelisted folders."
            )
            self._btn_delete.setEnabled(False)
            self._btn_delete.setText("Move to Recycle Bin")
            self._btn_delete.setToolTip(
                "Deletion is strictly disabled for protected/whitelisted folders."
            )
        elif block_reason == "admin":
            self._btn_clear_cache.setEnabled(False)
            self._btn_clear_cache.setText("Clear App Cache (Admin Required)")
            self._btn_clear_cache.setToolTip(
                "Administrator privileges are required to clean cache in this location. "
                "Click 'Restart as Administrator' in the sidebar."
            )
            self._btn_delete.setEnabled(False)
            self._btn_delete.setText("Move to Recycle Bin (Admin Required)")
            self._btn_delete.setToolTip(
                "Administrator privileges are required to delete folders in this location. "
                "Click 'Restart as Administrator' in the sidebar."
            )
        else:
            self._btn_clear_cache.setEnabled(True)
            self._btn_clear_cache.setText("Clear App Cache...")
            self._btn_clear_cache.setToolTip(
                "Clean disposable cache subfolders (e.g. Cache, Code Cache, GPUCache) while keeping logins/settings."
            )
            self._btn_delete.setEnabled(True)
            self._btn_delete.setText("Move to Recycle Bin")
            self._btn_delete.setToolTip("Move folder safely to Windows Recycle Bin.")

    @staticmethod
    def _action_block_reason(item: AuditedFolder) -> Optional[str]:
        """Return 'protected', 'admin', or None describing why destructive actions are disabled."""
        if item.is_protected:
            return "protected"
        if requires_admin_for_path(item.folder_path, item.location):
            return "admin"
        return None

    @staticmethod
    def _repolish(widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _on_context_menu(self, pos) -> None:
        index = self._table.indexAt(pos)
        if not index.isValid():
            return
        self._table.selectRow(index.row())
        item = self._selected_item()
        if item is None:
            return

        menu = QMenu(self)
        act_explain_ai = QAction("Explain with AI", self)
        act_open = QAction("Open in Explorer", self)
        act_edit = QAction("Edit / Identify", self)
        act_whitelist = QAction(
            "Remove from Whitelist" if item.is_user_whitelisted else "Add to Whitelist",
            self,
        )
        block_reason = self._action_block_reason(item)
        if block_reason == "protected":
            cache_text = "Clear App Cache (Protected)"
            del_text = "Move to Recycle Bin (Protected)"
        elif block_reason == "admin":
            cache_text = "Clear App Cache (Admin Required)"
            del_text = "Move to Recycle Bin (Admin Required)"
        else:
            cache_text = "Clear App Cache..."
            del_text = "Move to Recycle Bin"

        act_clear_cache = QAction(cache_text, self)
        act_delete = QAction(del_text, self)

        if item.is_hardcoded_protected:
            act_whitelist.setEnabled(False)
        if block_reason is not None:
            act_clear_cache.setEnabled(False)
            act_delete.setEnabled(False)

        act_explain_ai.triggered.connect(self._explain_selected_with_ai)
        act_open.triggered.connect(self._open_selected_in_explorer)
        act_edit.triggered.connect(self._edit_selected)
        act_whitelist.triggered.connect(self._toggle_selected_whitelist)
        act_clear_cache.triggered.connect(self._clear_selected_cache)
        act_delete.triggered.connect(self._delete_selected)

        menu.addAction(act_explain_ai)
        menu.addAction(act_open)
        menu.addAction(act_edit)
        menu.addSeparator()
        menu.addAction(act_whitelist)
        menu.addAction(act_clear_cache)
        menu.addAction(act_delete)
        menu.exec(self._table.viewport().mapToGlobal(pos))

    def _explain_selected_with_ai(self) -> None:
        item = self._selected_item()
        if item is None:
            return
        if self._ai_worker is not None and self._ai_worker.isRunning():
            return

        cfg = AIConfig.load()
        if not cfg.is_configured():
            reply = QMessageBox.question(
                self,
                "AI Assistant Not Configured",
                "No AI provider is configured yet. Would you like to open AI Settings now?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                if AISettingsDialog(self).exec():
                    cfg = AIConfig.load()
                else:
                    return
            else:
                return

        if not cfg.is_configured():
            return

        self._btn_explain_ai.setEnabled(False)
        self._btn_explain_ai.setText("Analyzing with AI...")
        self._scan_status_label.setText(f"Asking AI about '{item.actual_name}'...")

        self._ai_worker = _AIExplainWorker(cfg, item)
        self._ai_worker.finished_ok.connect(self._on_ai_explain_done)
        self._ai_worker.failed.connect(self._on_ai_explain_error)
        self._ai_worker.start()

    def _on_ai_explain_done(self, folder_name: str, folder_path: str, explanation: str) -> None:
        self._btn_explain_ai.setText("Explain with AI")
        self._btn_explain_ai.setEnabled(self._selected_item() is not None)
        self._scan_status_label.setText(f"AI analysis complete for '{folder_name}'.")
        dlg = AIExplanationDialog(folder_name, folder_path, explanation, self)
        dlg.exec()

    def _on_ai_explain_error(self, error_msg: str) -> None:
        self._btn_explain_ai.setText("Explain with AI")
        self._btn_explain_ai.setEnabled(self._selected_item() is not None)
        self._scan_status_label.setText("AI analysis failed.")
        reply = QMessageBox.warning(
            self,
            "AI Analysis Failed",
            f"Could not get an AI explanation:\n\n{error_msg}\n\nOpen AI Settings?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            AISettingsDialog(self).exec()

    def _open_selected_in_explorer(self) -> None:
        item = self._selected_item()
        if item is None:
            return
        if not os.path.exists(item.folder_path):
            QMessageBox.warning(
                self, "Folder Not Found", f"The folder no longer exists:\n{item.folder_path}"
            )
            return
        if os.name == "nt":
            os.startfile(item.folder_path)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", item.folder_path])

    def _re_evaluate_item(self, item: AuditedFolder, meta: Optional[UserFolderMetadata]) -> AuditedFolder:
        matcher = FolderMatcher(self._installed_apps)
        return matcher.evaluate_folder(item.folder, user_meta=meta)

    def _edit_selected(self) -> None:
        item = self._selected_item()
        if item is None:
            return

        app_names = [a.display_name for a in self._installed_apps if a.display_name]
        dialog = EditFolderDialog(
            audited_folder=item,
            installed_app_names=app_names,
            fallback_icon=self._icon_cache.get_icon(item),
            parent=self,
        )
        if dialog.exec() != EditFolderDialog.Accepted:
            return

        new_meta = dialog.result_metadata()
        if new_meta is None:
            return

        had_explorer_icon = bool(item.user_meta and item.user_meta.apply_explorer_icon)
        old_icon_path = item.user_meta.custom_icon_path if item.user_meta else ""

        if new_meta.apply_explorer_icon and new_meta.custom_icon_path:
            try:
                apply_explorer_folder_icon(item.folder_path, new_meta.custom_icon_path)
            except Exception as exc:
                QMessageBox.warning(
                    self,
                    "Windows Explorer Icon Warning",
                    f"Saved metadata in database, but could not update Windows Explorer icon:\n{exc}",
                )
                new_meta.apply_explorer_icon = False
        elif had_explorer_icon and not new_meta.apply_explorer_icon:
            remove_explorer_folder_icon(item.folder_path)

        if not new_meta.has_customization and not new_meta.is_whitelisted:
            self._db.delete_metadata(item.normalized_path)
            saved_meta: Optional[UserFolderMetadata] = None
        else:
            saved_meta = self._db.upsert_metadata(new_meta)

        self._icon_cache.invalidate_path(old_icon_path)
        if saved_meta is not None:
            self._icon_cache.invalidate_path(saved_meta.custom_icon_path)

        updated = self._re_evaluate_item(item, saved_meta)
        self._model.update_item(updated)
        self._apply_filters()
        self._update_details_panel(updated)

    def _toggle_selected_whitelist(self) -> None:
        item = self._selected_item()
        if item is None or item.is_hardcoded_protected:
            return

        new_state = not item.is_user_whitelisted
        saved_meta = self._db.set_whitelisted(item.normalized_path, new_state)
        updated = self._re_evaluate_item(item, saved_meta)
        self._model.update_item(updated)
        self._apply_filters()
        self._update_details_panel(updated)

    def _clear_selected_cache(self) -> None:
        item = self._selected_item()
        if item is None or self._action_block_reason(item) is not None:
            return

        self._scan_status_label.setText(f"Inspecting cache inside '{item.display_name}'...")
        worker = _CacheInspectWorker(item)
        self._active_workers.add(worker)
        worker.signals.finished.connect(
            lambda target_item, targets, w=worker: self._on_cache_inspect_finished(
                target_item, targets, w
            )
        )
        worker.signals.error.connect(lambda err, w=worker: self._on_trash_error(err, w))
        QThreadPool.globalInstance().start(worker)

    def _on_cache_inspect_finished(
        self,
        item: AuditedFolder,
        targets: list[tuple[str, str, int]],
        worker: QRunnable,
    ) -> None:
        self._active_workers.discard(worker)
        if not targets:
            self._scan_status_label.setText(f"No disposable cache folders found inside '{item.display_name}'.")
            QMessageBox.information(
                self,
                "No Cache Subfolders Found",
                (
                    f"No standard disposable cache folders (e.g. Cache, Code Cache, GPUCache, "
                    f"ShaderCache, TempState, Logs) were found inside:\n{item.folder_path}"
                ),
            )
            return

        total_cache_bytes = sum(sz for _, _, sz in targets)
        preview_lines = [
            f"• {rel}  ({format_size(sz)})"
            for rel, _, sz in targets[:10]
        ]
        if len(targets) > 10:
            preview_lines.append(f"• ... and {len(targets) - 10} more cache folders")

        reply = QMessageBox.question(
            self,
            "Confirm App Cache Cleanup",
            (
                f"Move disposable cache folders for '{item.display_name}' to the Windows Recycle Bin?\n\n"
                + "\n".join(preview_lines)
                + f"\n\nTotal Reclaimable Cache: {format_size(total_cache_bytes)}\n\n"
                "User logins, settings, and databases (e.g. LocalState, IndexedDB, Cookies) are preserved."
            ),
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if reply != QMessageBox.Yes:
            self._scan_status_label.setText("Cache cleanup cancelled.")
            return

        cache_paths = [full_p for _, full_p, _ in targets]
        whitelisted = self._db.get_whitelisted_paths()
        clean_worker = _CacheCleanWorker(item, cache_paths, whitelisted)
        self._active_workers.add(clean_worker)
        self._scan_status_label.setText(f"Clearing cache for '{item.display_name}'...")
        clean_worker.signals.finished.connect(
            lambda updated_item, freed, deleted, skipped, w=clean_worker: self._on_cache_clean_finished(
                updated_item, freed, deleted, skipped, w
            )
        )
        clean_worker.signals.error.connect(lambda err, w=clean_worker: self._on_trash_error(err, w))
        QThreadPool.globalInstance().start(clean_worker)

    def _on_cache_clean_finished(
        self,
        updated_item: AuditedFolder,
        freed_bytes: int,
        deleted_items: int,
        skipped_locked: int,
        worker: QRunnable,
    ) -> None:
        self._active_workers.discard(worker)
        self._model.update_item(updated_item)
        self._apply_filters()
        self._update_details_panel(self._selected_item())

        msg = (
            f"Cleared {format_size(freed_bytes)} cache from '{updated_item.display_name}' "
            f"({deleted_items} items moved to Recycle Bin)."
        )
        if skipped_locked > 0:
            msg += f" Skipped {skipped_locked} locked items."
        self._scan_status_label.setText(msg)

    def _delete_selected(self) -> None:
        item = self._selected_item()
        if item is None or self._action_block_reason(item) is not None:
            return

        reply = QMessageBox.question(
            self,
            "Confirm Move to Recycle Bin",
            (
                f"Move this folder to the Windows Recycle Bin?\n\n"
                f"Folder: {item.display_name}\n"
                f"Exact Path:\n{item.folder_path}\n\n"
                f"Total Size: {format_size(item.size_bytes)} "
                f"({item.folder.file_count:,} files)\n\n"
                "You can restore it later from the Recycle Bin if needed."
            ),
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if reply != QMessageBox.Yes:
            return

        whitelisted = self._db.get_whitelisted_paths()
        worker = _TrashFolderWorker(
            folder_path=item.folder_path,
            normalized_path=item.normalized_path,
            folder_name=item.display_name,
            whitelisted_paths=whitelisted,
        )
        self._active_workers.add(worker)
        self._scan_status_label.setText(f"Moving '{item.display_name}' to Recycle Bin...")
        worker.signals.finished.connect(
            lambda norm_path, name, w=worker: self._on_trash_finished(norm_path, name, w)
        )
        worker.signals.error.connect(lambda err, w=worker: self._on_trash_error(err, w))
        QThreadPool.globalInstance().start(worker)

    def _on_trash_finished(self, normalized_path: str, name: str, worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._model.remove_by_path(normalized_path)
        self._apply_filters()
        self._update_details_panel(self._selected_item())
        self._scan_status_label.setText(f"Moved '{name}' to Windows Recycle Bin.")

    def _on_trash_error(self, error_msg: str, worker: QRunnable) -> None:
        self._active_workers.discard(worker)
        self._scan_status_label.setText("Delete action failed.")
        lower_err = error_msg.lower()
        looks_like_access_denied = any(
            k in lower_err
            for k in (
                "access is denied",
                "permissionerror",
                "winerror 5",
                "-2147024891",
                "0x80070005",
                "-2144927711",
                "0x80270021",
            )
        )
        if looks_like_access_denied and not is_running_as_admin():
            reply = QMessageBox.question(
                self,
                "Administrator Privileges Required",
                (
                    "Windows denied permission to move this system-level folder "
                    "(e.g. inside ProgramData, Program Files, or C:\\).\n\n"
                    f"Details: {error_msg}\n\n"
                    "Restart the application as Administrator so you can move it to the Recycle Bin?"
                ),
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if reply == QMessageBox.Yes:
                if relaunch_as_admin():
                    QApplication.quit()
            return

        QMessageBox.critical(
            self,
            "Could Not Move to Recycle Bin",
            f"Unable to move folder to the Recycle Bin:\n\n{error_msg}",
        )

    def shutdown(self) -> None:
        """Cancel any active scan before application exit."""
        if self._active_cancel_event is not None:
            self._active_cancel_event.set()
