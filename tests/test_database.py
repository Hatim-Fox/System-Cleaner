"""Tests for MetadataDatabase SQLite persistence and normalization."""

from __future__ import annotations

import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.models import UserFolderMetadata, UserStatusChoice, normalize_path
from db.database import MetadataDatabase, _migrate_legacy_db_if_needed


def test_upsert_and_lookup_normalizes_paths(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    with MetadataDatabase(db_file) as db:
        meta = UserFolderMetadata(
            folder_path=r"C:\Users\Demo\AppData\Roaming\MyApp\\",
            custom_name="My Custom App",
            linked_app="MyApp Desktop",
            status=UserStatusChoice.VERIFIED.value,
            notes="Used for builds",
        )
        saved = db.upsert_metadata(meta)
        assert saved.folder_path == normalize_path(r"c:/users/demo/appdata/roaming/myapp")

        fetched = db.get_metadata(r"c:\users\demo\appdata\roaming\MyApp")
        assert fetched is not None
        assert fetched.custom_name == "My Custom App"
        assert fetched.linked_app == "MyApp Desktop"
        assert fetched.notes == "Used for builds"
        assert fetched.created_at != ""

        # Update preserves created_at
        created = fetched.created_at
        fetched.notes = "Updated note"
        updated = db.upsert_metadata(fetched)
        assert updated.created_at == created
        assert updated.notes == "Updated note"


def test_whitelist_toggle_and_delete(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    target = r"C:\Users\Demo\AppData\Local\SpecialCache"
    with MetadataDatabase(db_file) as db:
        db.set_whitelisted(target, True)
        assert db.is_whitelisted(target) is True
        assert normalize_path(target) in db.get_whitelisted_paths()

        db.set_whitelisted(target, False)
        assert db.is_whitelisted(target) is False
        assert normalize_path(target) not in db.get_whitelisted_paths()

        assert db.delete_metadata(target) is True
        assert db.get_metadata(target) is None


def test_legacy_auditor_db_migrates_cleanly(tmp_path: Path) -> None:
    legacy = tmp_path / "auditor.db"
    target = tmp_path / "system_cleaner.db"
    with MetadataDatabase(legacy) as old_db:
        old_db.upsert_metadata(
            UserFolderMetadata(
                folder_path=r"C:\Users\Demo\.gemini",
                linked_app="Antigravity IDE",
            )
        )

    assert legacy.is_file()
    assert not target.exists()
    _migrate_legacy_db_if_needed(target)
    assert target.is_file()
    with MetadataDatabase(target) as new_db:
        fetched = new_db.get_metadata(r"C:\Users\Demo\.gemini")
        assert fetched is not None
        assert fetched.linked_app == "Antigravity IDE"
