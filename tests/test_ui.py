"""PySide6 UI smoke and interaction tests for MainWindow, AuditorTab, EditDialog, and QuickCleanTab."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.models import (
    APPDATA_AND_USER_LOCATIONS,
    AuditedFolder,
    FolderStatus,
    ScannedFolder,
    TargetLocation,
    UserStatusChoice,
    normalize_path,
)
from db.database import MetadataDatabase
from ui.auditor_tab import AuditorTableModel
from ui.edit_dialog import EditFolderDialog
from ui.main_window import MainWindow


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication([])
    return app


def test_main_window_table_sorting_filtering_and_protection() -> None:
    _get_app()
    db = MetadataDatabase(":memory:")
    win = MainWindow(database=db)
    tab = win.auditor_tab

    now = time.time()
    items = [
        AuditedFolder(
            folder=ScannedFolder(
                name="Discord",
                path=r"C:\Users\Demo\AppData\Roaming\Discord",
                normalized_path=normalize_path(r"C:\Users\Demo\AppData\Roaming\Discord"),
                location=TargetLocation.ROAMING,
                size_bytes=500_000,
                last_modified=now - 86400,
            ),
            status=FolderStatus.ACTIVE,
            linked_app="Discord",
        ),
        AuditedFolder(
            folder=ScannedFolder(
                name="Microsoft",
                path=r"C:\Users\Demo\AppData\Local\Microsoft",
                normalized_path=normalize_path(r"C:\Users\Demo\AppData\Local\Microsoft"),
                location=TargetLocation.LOCAL,
                size_bytes=2_000_000,
                last_modified=now,
            ),
            status=FolderStatus.SYSTEM_PROTECTED,
            is_hardcoded_protected=True,
        ),
        AuditedFolder(
            folder=ScannedFolder(
                name="StaleApp",
                path=r"C:\Users\Demo\AppData\LocalLow\StaleApp",
                normalized_path=normalize_path(r"C:\Users\Demo\AppData\LocalLow\StaleApp"),
                location=TargetLocation.LOCALLOW,
                size_bytes=900_000,
                last_modified=now - 150 * 86400,
            ),
            status=FolderStatus.LIKELY_ORPHAN,
            days_inactive=150,
        ),
    ]

    tab._model.set_items(items)
    tab._apply_filters()
    tab._table.sortByColumn(AuditorTableModel.COL_SIZE, Qt.DescendingOrder)

    # Verify default Size descending order: Microsoft (2MB), StaleApp (900KB), Discord (500KB)
    proxy = tab._proxy
    assert proxy.rowCount() == 3
    first_item = proxy.index(0, 0).data(AuditorTableModel.ITEM_ROLE)
    second_item = proxy.index(1, 0).data(AuditorTableModel.ITEM_ROLE)
    assert first_item.actual_name == "Microsoft"
    assert second_item.actual_name == "StaleApp"

    # Selecting protected Microsoft disables Delete and Clear Cache buttons
    tab._table.selectRow(0)
    assert tab._btn_delete.isEnabled() is False
    assert tab._btn_clear_cache.isEnabled() is False

    # Selecting Likely Orphan StaleApp enables Delete and Clear Cache buttons
    tab._table.selectRow(1)
    assert tab._btn_delete.isEnabled() is True
    assert tab._btn_clear_cache.isEnabled() is True

    # Filter by Status = Likely Orphan
    idx = tab._status_combo.findData(FolderStatus.LIKELY_ORPHAN)
    tab._status_combo.setCurrentIndex(idx)
    assert proxy.rowCount() == 1
    assert proxy.index(0, 0).data(AuditorTableModel.ITEM_ROLE).actual_name == "StaleApp"

    # Search filter
    tab._status_combo.setCurrentIndex(0)
    tab._search_input.setText("discord")
    assert proxy.rowCount() == 1
    assert proxy.index(0, 0).data(AuditorTableModel.ITEM_ROLE).actual_name == "Discord"

    # Target preset filter (AppData & User Root)
    tab._search_input.clear()
    preset_idx = tab._target_combo.findData(APPDATA_AND_USER_LOCATIONS)
    assert preset_idx >= 0
    tab._target_combo.setCurrentIndex(preset_idx)
    assert proxy.rowCount() == 3

    # Individual target filter (Qt returns str 'Local' from QComboBox.currentData())
    local_idx = tab._target_combo.findData(TargetLocation.LOCAL)
    assert local_idx >= 0
    tab._target_combo.setCurrentIndex(local_idx)
    assert proxy.rowCount() == 1
    assert proxy.index(0, 0).data(AuditorTableModel.ITEM_ROLE).actual_name == "Microsoft"

    win.close()
    db.close()


def test_details_panel_elides_long_names_with_width_and_no_hscroll() -> None:
    app = _get_app()
    db = MetadataDatabase(":memory:")
    win = MainWindow(database=db)
    tab = win.auditor_tab

    long_name = "5319275A.WhatsAppDesktop_cv1g1gvanyjgm_super_long_suffix"
    long_path = rf"C:\Users\Demo\AppData\Local\Packages\{long_name}"
    item = AuditedFolder(
        folder=ScannedFolder(
            name=long_name,
            path=long_path,
            normalized_path=normalize_path(long_path),
            location=TargetLocation.STORE_PACKAGES,
            size_bytes=800_000_000,
            last_modified=time.time(),
        ),
        status=FolderStatus.ACTIVE,
        linked_app="WhatsApp Desktop Long Application Title",
    )
    tab._model.set_items([item])
    tab._apply_filters()
    win.show()
    tab._table.selectRow(0)
    app.processEvents()

    # Narrow panel elides name with '...' and hides horizontal scrollbar
    tab._splitter.setSizes([1000, 300])
    app.processEvents()
    narrow_elided = tab._detail_display_name.elided_text()
    assert narrow_elided.endswith(("...", "\u2026"))
    assert len(narrow_elided) < len(long_name)
    assert tab._details_scroll.horizontalScrollBar().isVisible() is False

    # Widening panel reveals more of the name dynamically
    tab._splitter.setSizes([720, 560])
    app.processEvents()
    wide_elided = tab._detail_display_name.elided_text()
    assert len(wide_elided) > len(narrow_elided)

    win.close()
    db.close()


def test_scroll_containers_do_not_override_button_styles() -> None:
    _get_app()
    db = MetadataDatabase(":memory:")
    win = MainWindow(database=db)

    # Ensure scroll body widgets rely on #ScrollBody QSS selector rather than
    # cascading inline background:transparent down to child QPushButtons.
    auditor_body = win.auditor_tab.findChild(type(win.auditor_tab), "ScrollBody")
    assert auditor_body is None  # ScrollBody is a QWidget, not AuditorTab
    bodies = [w for w in win.findChildren(object) if getattr(w, "objectName", lambda: "")() == "ScrollBody"]
    assert len(bodies) == 4
    for body in bodies:
        assert body.styleSheet() == ""

    win.close()
    db.close()


def test_large_byte_signals_do_not_overflow_32bit_int() -> None:
    _get_app()
    db = MetadataDatabase(":memory:")
    win = MainWindow(database=db)
    large_bytes = 65_863_123_456  # > 2^31 - 1 (61+ GB)

    win.auditor_tab.scan_summary_changed.emit(108, large_bytes)
    assert "61.34 GB" in win._sidebar_audited_lbl.text()

    win.quick_clean_tab.reclaimable_changed.emit(large_bytes)
    assert "61.34 GB" in win._sidebar_temp_lbl.text()

    win.media_cleaner_tab.recoverable_changed.emit(large_bytes)
    assert "61.34 GB" in win._sidebar_media_lbl.text()

    win.dev_cleaner_tab.reclaimable_changed.emit(large_bytes)
    assert "61.34 GB" in win._sidebar_dev_lbl.text()

    win.close()
    db.close()


def test_edit_dialog_captures_user_metadata() -> None:
    _get_app()
    folder = ScannedFolder(
        name=".mystery",
        path=r"C:\Users\Demo\.mystery",
        normalized_path=normalize_path(r"C:\Users\Demo\.mystery"),
        location=TargetLocation.USER_ROOT,
        size_bytes=1234,
        last_modified=time.time(),
    )
    audited = AuditedFolder(folder=folder, status=FolderStatus.UNKNOWN)
    dlg = EditFolderDialog(audited, installed_app_names=["Cool App", "Other App"])
    dlg._custom_name_edit.setText("Cool App Cache")
    dlg._linked_app_edit.setText("Cool App")
    dlg._notes_edit.setPlainText("Safe to keep")
    idx = dlg._status_combo.findData(UserStatusChoice.VERIFIED.value)
    dlg._status_combo.setCurrentIndex(idx)
    dlg._on_save()

    meta = dlg.result_metadata()
    assert meta is not None
    assert meta.custom_name == "Cool App Cache"
    assert meta.linked_app == "Cool App"
    assert meta.notes == "Safe to keep"
    assert meta.status == UserStatusChoice.VERIFIED.value


def test_quick_clean_tab_background_scan() -> None:
    app = _get_app()
    db = MetadataDatabase(":memory:")
    win = MainWindow(database=db)

    # Switch to Quick Temp Cleaner tab and wait for background scan to finish
    win._nav_quick_clean.click()
    win._on_tab_selected(1)

    deadline = time.time() + 10.0
    while win.quick_clean_tab._is_busy and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)

    assert win.quick_clean_tab._is_busy is False
    assert len(win.quick_clean_tab._targets) == 4
    # User %TEMP% and Windows Recent cards should exist
    assert "user_temp" in win.quick_clean_tab._cards
    assert "windows_recent" in win.quick_clean_tab._cards

    win.close()
    db.close()


def test_media_cleaner_tab_scan_and_auto_keep_selection(tmp_path: Path) -> None:
    from PIL import Image

    app = _get_app()
    db = MetadataDatabase(":memory:")
    win = MainWindow(database=db)

    p1 = tmp_path / "img1.png"
    p2 = tmp_path / "img1_dup.png"
    Image.new("RGB", (64, 64), (50, 150, 240)).save(p1)
    p2.write_bytes(p1.read_bytes())

    win._nav_media_clean.click()
    win._on_tab_selected(2)
    tab = win.media_cleaner_tab
    tab._scan_folder = str(tmp_path)
    tab.start_scan()

    deadline = time.time() + 10.0
    while tab._is_busy and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()

    assert tab._is_busy is False
    assert len(tab._groups) == 1
    assert len(tab._page_cards) == 1

    tab._auto_keep_all(newest=True)
    assert len(tab._selected_paths) == 1
    assert "Send to Recycle Bin (1)" in tab._trash_btn.text()

    tab._deselect_all()
    assert len(tab._selected_paths) == 0
    assert "Send to Recycle Bin (0)" in tab._trash_btn.text()

    win.close()
    db.close()


def test_combobox_down_arrow_asset_and_qss_configured() -> None:
    from PySide6.QtCore import QDir, QFileInfo

    _get_app()
    assert QDir.searchPaths("assets")
    assert QFileInfo("assets:chevron_down.png").exists()
    qss = (APP_ROOT / "ui" / "styles.qss").read_text(encoding="utf-8")
    assert "QComboBox::down-arrow" in qss
    assert "assets:chevron_down.png" in qss


def test_admin_required_locations_disable_delete_buttons_when_standard_user() -> None:
    from unittest.mock import patch

    _get_app()
    db = MetadataDatabase(":memory:")
    now = time.time()

    with patch("core.quick_cleaner.is_running_as_admin", return_value=False):
        with patch("ui.main_window.is_running_as_admin", return_value=False):
            win = MainWindow(database=db)
            tab = win.auditor_tab
            prog_item = AuditedFolder(
                folder=ScannedFolder(
                    name="ProductData3",
                    path=r"C:\ProgramData\ProductData3",
                    normalized_path=normalize_path(r"C:\ProgramData\ProductData3"),
                    location=TargetLocation.PROGRAM_DATA,
                    size_bytes=324,
                    last_modified=now,
                ),
                status=FolderStatus.UNKNOWN,
            )
            user_item = AuditedFolder(
                folder=ScannedFolder(
                    name="StaleUserApp",
                    path=r"C:\Users\Demo\AppData\Local\StaleUserApp",
                    normalized_path=normalize_path(r"C:\Users\Demo\AppData\Local\StaleUserApp"),
                    location=TargetLocation.LOCAL,
                    size_bytes=1024,
                    last_modified=now,
                ),
                status=FolderStatus.LIKELY_ORPHAN,
            )
            tab._model.set_items([prog_item, user_item])
            tab._apply_filters()
            tab._table.selectRow(0)  # StaleUserApp (1024 B)
            assert tab._btn_delete.isEnabled() is True
            assert tab._btn_delete.text() == "Move to Recycle Bin"

            tab._table.selectRow(1)  # ProductData3 (ProgramData -> disabled)
            assert tab._btn_delete.isEnabled() is False
            assert tab._btn_clear_cache.isEnabled() is False
            assert "Admin Required" in tab._btn_delete.text()
            assert win._sidebar_elevate_btn.isHidden() is False
            assert not hasattr(win.quick_clean_tab, "_elevate_btn")
            assert not hasattr(win.quick_clean_tab, "_admin_pill")

            # Media Cleaner also disables Recycle Bin button for ProgramData targets
            m_tab = win.media_cleaner_tab
            m_tab._scan_folder = r"C:\ProgramData\SomeMedia"
            m_tab._selected_paths = {r"C:\ProgramData\SomeMedia\dup.png"}
            m_tab._update_trash_button()
            assert m_tab._trash_btn.isEnabled() is False
            assert "Admin Required" in m_tab._trash_btn.text()

            win.close()

    with patch("core.quick_cleaner.is_running_as_admin", return_value=True):
        with patch("ui.main_window.is_running_as_admin", return_value=True):
            win_admin = MainWindow(database=db)
            tab_admin = win_admin.auditor_tab
            tab_admin._model.set_items([prog_item])
            tab_admin._apply_filters()
            tab_admin._table.selectRow(0)
            assert tab_admin._btn_delete.isEnabled() is True
            assert tab_admin._btn_clear_cache.isEnabled() is True
            assert tab_admin._btn_delete.text() == "Move to Recycle Bin"
            assert win_admin._sidebar_elevate_btn.isHidden() is True
            win_admin.close()

    db.close()


def test_folder_icon_cache_svg_renderer_and_pillow_ico_fallback(tmp_path: Path) -> None:
    from unittest.mock import patch
    from PIL import Image
    from PySide6.QtGui import QPixmap
    from ui.auditor_tab import ASSETS_ICONS_DIR, FolderIconCache
    from ui.widgets import render_svg_icon

    _get_app()
    svg_icon = render_svg_icon(str(ASSETS_ICONS_DIR / "folder_system.svg"))
    assert not svg_icon.isNull()
    assert not svg_icon.pixmap(24, 24).isNull()

    ico_path = tmp_path / "sample.ico"
    Image.new("RGBA", (32, 32), (230, 60, 60, 255)).save(ico_path, format="ICO")

    cache = FolderIconCache()
    item = AuditedFolder(
        folder=ScannedFolder(
            name="AMD",
            path=r"C:\Users\Demo\AppData\Local\AMD",
            normalized_path=normalize_path(r"C:\Users\Demo\AppData\Local\AMD"),
            location=TargetLocation.LOCAL,
            size_bytes=512,
            last_modified=time.time(),
        ),
        status=FolderStatus.ACTIVE,
        linked_app="AMD Software",
        matched_icon_path=str(ico_path),
    )

    # Simulate broken Qt qico plugin by making QPixmap(filepath) return null
    orig_qpixmap = QPixmap

    def _null_path_qpixmap(*args, **kwargs):
        if args and isinstance(args[0], str) and args[0] == str(ico_path):
            return orig_qpixmap()
        return orig_qpixmap(*args, **kwargs)

    from unittest.mock import MagicMock

    mock_cls = MagicMock(side_effect=_null_path_qpixmap)
    mock_cls.fromImage = orig_qpixmap.fromImage

    with patch("ui.auditor_tab.QPixmap", mock_cls):
        resolved = cache.get_icon(item)
        assert not resolved.isNull()
        assert not resolved.pixmap(24, 24).isNull()


def test_dev_cleaner_tab_scan_and_safe_defaults(tmp_path: Path) -> None:
    app = _get_app()
    db = MetadataDatabase(":memory:")
    win = MainWindow(database=db)

    proj = tmp_path / "UnityDemo"
    (proj / "Assets" / "SubTemp").mkdir(parents=True)
    (proj / "Assets" / "SubTemp" / "keep.txt").write_bytes(b"original")
    (proj / "ProjectSettings").mkdir()
    (proj / "ProjectSettings" / "ProjectVersion.txt").write_text("6000.0")
    (proj / "Packages").mkdir()
    (proj / "Library").mkdir()
    (proj / "Library" / "cache.bin").write_bytes(b"c" * 1024)
    (proj / ".venv").mkdir()
    (proj / ".venv" / "pyvenv.cfg").write_text("home = C:\\Py\n")
    (proj / ".venv" / "pkg.bin").write_bytes(b"v" * 2048)

    win._nav_dev_clean.click()
    win._on_tab_selected(3)
    tab = win.dev_cleaner_tab
    tab.set_project_folder(str(proj))
    tab.start_scan()

    deadline = time.time() + 10.0
    while tab._is_busy and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()

    assert tab._is_busy is False
    assert "Unity" in tab._ecosystem_pill.text()
    assert len(tab._cards) == 2

    # Safe defaults: Library checked, .venv unchecked
    checked_names = {c.entry.name for c in tab._cards if c.checkbox.isChecked()}
    assert checked_names == {"Library"}
    assert "Clean Selected (1" in tab._clean_btn.text()

    tab._set_all_checked(True)
    assert len(tab._selected_entries()) == 2

    tab._select_safe_defaults()
    assert {e.name for e in tab._selected_entries()} == {"Library"}

    tab._set_all_checked(False)
    assert len(tab._selected_entries()) == 0
    assert tab._clean_btn.isEnabled() is False

    win.close()
    db.close()

