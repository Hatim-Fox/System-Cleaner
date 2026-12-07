"""Tests for win_icon conversion / desktop.ini and quick_cleaner safe cleaning."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

from PIL import Image

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.models import CleanTargetInfo, TargetLocation
from core.quick_cleaner import (
    clean_target,
    requires_admin_for_path,
    scan_clean_targets,
)
from core.win_icon import (
    apply_explorer_folder_icon,
    convert_to_ico,
    remove_explorer_folder_icon,
    store_custom_logo,
)


def test_store_convert_and_apply_explorer_icon(tmp_path: Path) -> None:
    src_png = tmp_path / "logo.png"
    img = Image.new("RGBA", (120, 60), (90, 140, 250, 255))
    img.save(src_png, format="PNG")

    custom_dir = tmp_path / "custom_icons"
    stored = store_custom_logo(src_png, dest_dir=custom_dir)
    assert stored.is_file()

    ico_path = convert_to_ico(stored, ico_dir=custom_dir)
    assert ico_path.is_file()
    with Image.open(ico_path) as ico_img:
        assert ico_img.format == "ICO"

    target_folder = tmp_path / "TargetApp"
    target_folder.mkdir()

    # Apply Explorer icon twice to test overwriting existing hidden/system desktop.ini
    apply_explorer_folder_icon(target_folder, stored, ico_dir=custom_dir)
    apply_explorer_folder_icon(target_folder, stored, ico_dir=custom_dir)

    desktop_ini = target_folder / "desktop.ini"
    assert desktop_ini.exists()
    content = desktop_ini.read_text(encoding="utf-16")
    assert "[.ShellClassInfo]" in content
    assert f"IconResource={ico_path},0" in content

    assert remove_explorer_folder_icon(target_folder) is True
    assert not desktop_ini.exists()


def test_quick_cleaner_scans_and_skips_locked_safely(tmp_path: Path) -> None:
    temp_dir = tmp_path / "mock_temp"
    temp_dir.mkdir()
    unlocked_file = temp_dir / "old.tmp"
    unlocked_file.write_bytes(b"a" * 1000)

    nested = temp_dir / "folder_with_lock"
    nested.mkdir()
    nested_unlocked = nested / "ok.log"
    nested_locked = nested / "locked.log"
    nested_unlocked.write_bytes(b"b" * 500)
    nested_locked.write_bytes(b"c" * 300)

    missing_dir = tmp_path / "does_not_exist"

    targets = [
        CleanTargetInfo("t1", "Mock Temp", str(temp_dir), "Mock"),
        CleanTargetInfo("t2", "Missing", str(missing_dir), "Missing"),
    ]
    scanned = scan_clean_targets(targets)
    assert scanned[0].accessible is True
    assert scanned[0].size_bytes == 1800
    assert scanned[0].item_count == 2
    assert scanned[1].accessible is False

    # Simulate send2trash deleting unlocked items but raising PermissionError on locked item/dir
    trashed_paths: list[str] = []

    def fake_send2trash(path_str: str) -> None:
        p = Path(path_str)
        if p == nested or p == nested_locked:
            raise PermissionError("File is locked by another process")
        trashed_paths.append(path_str)
        if p.is_file():
            p.unlink()
        elif p.is_dir():
            p.rmdir()

    with patch("core.quick_cleaner.send2trash", side_effect=fake_send2trash):
        res = clean_target(scanned[0])

    assert res.freed_bytes == 1500
    assert res.deleted_items == 2
    assert res.skipped_locked_items == 1
    assert not unlocked_file.exists()
    assert not nested_unlocked.exists()
    assert nested_locked.exists()


def test_requires_admin_for_path_handles_system_and_user_locations() -> None:
    with patch("core.quick_cleaner.is_running_as_admin", return_value=False):
        assert requires_admin_for_path(r"C:\ProgramData\ProductData3") is True
        assert requires_admin_for_path(r"C:\Program Files\SomeApp") is True
        assert requires_admin_for_path(r"C:\Program Files (x86)\LegacyApp") is True
        assert requires_admin_for_path(r"C:\Windows\Temp\foo") is True
        assert requires_admin_for_path(r"C:\Games", TargetLocation.DISK_C) is True
        assert requires_admin_for_path(
            r"D:\SomeCustomPlace", TargetLocation.PROGRAM_DATA
        ) is True
        assert requires_admin_for_path(
            r"C:\Users\Demo\AppData\Local\SomeApp", TargetLocation.LOCAL
        ) is False

    with patch("core.quick_cleaner.is_running_as_admin", return_value=True):
        assert requires_admin_for_path(r"C:\ProgramData\ProductData3") is False
        assert requires_admin_for_path(
            r"C:\Program Files\SomeApp", TargetLocation.PROGRAM_FILES
        ) is False


def test_quick_cleaner_recent_only_cleans_lnk_and_preserves_jump_lists(tmp_path: Path) -> None:
    recent_dir = tmp_path / "Recent"
    auto_dest = recent_dir / "AutomaticDestinations"
    custom_dest = recent_dir / "CustomDestinations"
    auto_dest.mkdir(parents=True)
    custom_dest.mkdir(parents=True)

    (auto_dest / "pinned.automaticDestinations-ms").write_bytes(b"pinned1" * 10)
    (custom_dest / "pinned.customDestinations-ms").write_bytes(b"pinned2" * 10)
    (recent_dir / "desktop.ini").write_bytes(b"ini")
    lnk1 = recent_dir / "report.docx.lnk"
    lnk2 = recent_dir / "project.lnk"
    lnk1.write_bytes(b"lnk" * 100)
    lnk2.write_bytes(b"lnk" * 50)

    target = CleanTargetInfo("windows_recent", "Windows Recent Items", str(recent_dir), "Recent")
    scanned = scan_clean_targets([target])[0]
    assert scanned.accessible is True
    assert scanned.item_count == 2
    assert scanned.size_bytes == 450

    def _fake_trash(p: str) -> None:
        Path(p).unlink()

    with patch("core.quick_cleaner.send2trash", side_effect=_fake_trash):
        res = clean_target(scanned)

    assert res.deleted_items == 2
    assert res.freed_bytes == 450
    assert not lnk1.exists()
    assert not lnk2.exists()
    assert (recent_dir / "desktop.ini").exists()
    assert (auto_dest / "pinned.automaticDestinations-ms").exists()
    assert (custom_dest / "pinned.customDestinations-ms").exists()
