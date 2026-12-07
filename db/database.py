"""SQLite persistence manager for folder metadata, custom icons, and whitelists."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from core.models import UserFolderMetadata, normalize_path

def _default_db_path() -> Path:
    if getattr(sys, "frozen", False):
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "SystemCleaner" / "system_cleaner.db"
    return Path(__file__).resolve().parent.parent / "data" / "system_cleaner.db"


def _migrate_legacy_db_if_needed(target_path: Path) -> None:
    """Copy legacy auditor.db to system_cleaner.db on first launch if target does not exist."""
    if target_path.exists():
        return
    legacy = target_path.with_name("auditor.db")
    if not legacy.is_file():
        return
    target_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(legacy, target_path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{legacy}{suffix}")
        if sidecar.is_file():
            shutil.copy2(sidecar, Path(f"{target_path}{suffix}"))


DEFAULT_DB_PATH = _default_db_path()


class MetadataDatabase:
    """Thread-safe SQLite store keyed by normalized folder_path."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        if db_path is None:
            resolved_path = DEFAULT_DB_PATH
            _migrate_legacy_db_if_needed(resolved_path)
        elif str(db_path) == ":memory:":
            resolved_path = None
        else:
            resolved_path = Path(db_path)

        if resolved_path is not None:
            resolved_path.parent.mkdir(parents=True, exist_ok=True)
            conn_target = str(resolved_path)
        else:
            conn_target = ":memory:"

        self._db_path = conn_target
        self._conn = sqlite3.connect(conn_target, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            if self._db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS folder_metadata (
                    folder_path TEXT PRIMARY KEY,
                    custom_name TEXT NOT NULL DEFAULT '',
                    linked_app TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    custom_icon_path TEXT NOT NULL DEFAULT '',
                    apply_explorer_icon INTEGER NOT NULL DEFAULT 0,
                    is_whitelisted INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_folder_metadata_whitelisted
                ON folder_metadata (is_whitelisted);
                """
            )
            self._conn.commit()

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _row_to_model(row: sqlite3.Row) -> UserFolderMetadata:
        return UserFolderMetadata(
            folder_path=row["folder_path"],
            custom_name=row["custom_name"] or "",
            linked_app=row["linked_app"] or "",
            status=row["status"] or "",
            notes=row["notes"] or "",
            custom_icon_path=row["custom_icon_path"] or "",
            apply_explorer_icon=bool(row["apply_explorer_icon"]),
            is_whitelisted=bool(row["is_whitelisted"]),
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )

    def get_metadata(self, folder_path: str) -> Optional[UserFolderMetadata]:
        """Fetch metadata for a single folder path."""
        key = normalize_path(folder_path)
        if not key:
            return None
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM folder_metadata WHERE folder_path = ?",
                (key,),
            )
            row = cur.fetchone()
            return self._row_to_model(row) if row else None

    def get_all_metadata(self) -> dict[str, UserFolderMetadata]:
        """Return all stored folder metadata keyed by normalized folder_path."""
        with self._lock:
            cur = self._conn.execute("SELECT * FROM folder_metadata")
            return {row["folder_path"]: self._row_to_model(row) for row in cur.fetchall()}

    def upsert_metadata(self, meta: UserFolderMetadata) -> UserFolderMetadata:
        """Insert or update metadata for a folder path."""
        key = normalize_path(meta.folder_path)
        if not key:
            raise ValueError("folder_path cannot be empty")

        now = self._now_iso()
        with self._lock:
            existing = self.get_metadata(key)
            created_at = existing.created_at if existing and existing.created_at else (meta.created_at or now)
            self._conn.execute(
                """
                INSERT INTO folder_metadata (
                    folder_path, custom_name, linked_app, status, notes,
                    custom_icon_path, apply_explorer_icon, is_whitelisted,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(folder_path) DO UPDATE SET
                    custom_name = excluded.custom_name,
                    linked_app = excluded.linked_app,
                    status = excluded.status,
                    notes = excluded.notes,
                    custom_icon_path = excluded.custom_icon_path,
                    apply_explorer_icon = excluded.apply_explorer_icon,
                    is_whitelisted = excluded.is_whitelisted,
                    updated_at = excluded.updated_at;
                """,
                (
                    key,
                    meta.custom_name.strip(),
                    meta.linked_app.strip(),
                    meta.status.strip(),
                    meta.notes.strip(),
                    meta.custom_icon_path.strip(),
                    int(bool(meta.apply_explorer_icon)),
                    int(bool(meta.is_whitelisted)),
                    created_at,
                    now,
                ),
            )
            self._conn.commit()
            saved = self.get_metadata(key)
            assert saved is not None
            return saved

    def set_whitelisted(self, folder_path: str, whitelisted: bool) -> UserFolderMetadata:
        """Toggle user whitelist flag for a folder while preserving existing metadata."""
        key = normalize_path(folder_path)
        if not key:
            raise ValueError("folder_path cannot be empty")

        with self._lock:
            existing = self.get_metadata(key)
            if existing is None:
                existing = UserFolderMetadata(folder_path=key, is_whitelisted=whitelisted)
            else:
                existing.is_whitelisted = whitelisted
            return self.upsert_metadata(existing)

    def get_whitelisted_paths(self) -> set[str]:
        """Return set of all user-whitelisted normalized folder paths."""
        with self._lock:
            cur = self._conn.execute(
                "SELECT folder_path FROM folder_metadata WHERE is_whitelisted = 1"
            )
            return {row["folder_path"] for row in cur.fetchall()}

    def is_whitelisted(self, folder_path: str) -> bool:
        """Return True if folder_path is explicitly whitelisted by the user."""
        key = normalize_path(folder_path)
        if not key:
            return False
        with self._lock:
            cur = self._conn.execute(
                "SELECT is_whitelisted FROM folder_metadata WHERE folder_path = ?",
                (key,),
            )
            row = cur.fetchone()
            return bool(row and row["is_whitelisted"])

    def delete_metadata(self, folder_path: str) -> bool:
        """Remove stored metadata for a folder path."""
        key = normalize_path(folder_path)
        if not key:
            return False
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM folder_metadata WHERE folder_path = ?",
                (key,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        """Close underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "MetadataDatabase":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
