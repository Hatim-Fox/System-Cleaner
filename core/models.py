"""Shared data models, enums, formatting helpers, and safety constants."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Optional


class TargetLocation(str, Enum):
    """Supported root scan locations."""

    ROAMING = "Roaming"
    LOCAL = "Local"
    LOCALLOW = "LocalLow"
    USER_ROOT = "User Root"
    STORE_PACKAGES = "Store Packages"
    PROGRAM_DATA = "ProgramData"
    PROGRAM_FILES = "Program Files"
    PROGRAM_FILES_X86 = "Program Files (x86)"
    DISK_C = "Disk C:\\"


APPDATA_AND_USER_LOCATIONS: frozenset[TargetLocation] = frozenset(
    {
        TargetLocation.ROAMING,
        TargetLocation.LOCAL,
        TargetLocation.LOCALLOW,
        TargetLocation.USER_ROOT,
    }
)


class FolderStatus(str, Enum):
    """Badge status assigned to an audited folder."""

    ACTIVE = "Active"
    SYSTEM_PROTECTED = "System / Protected"
    LIKELY_ORPHAN = "Likely Orphan"
    UNKNOWN = "Unknown"
    CUSTOM_VERIFIED = "Custom / Verified"


class UserStatusChoice(str, Enum):
    """Manual status choices exposed in the Edit / Identify dialog."""

    AUTO = "Auto"
    ACTIVE = "Active"
    ORPHAN = "Orphan"
    IGNORE = "Ignore"
    SYSTEM = "System"
    VERIFIED = "Custom / Verified"


# Strictly protected Windows / OS directories (case-insensitive folder names)
HARDCODED_PROTECTED_FOLDERS: frozenset[str] = frozenset(
    {
        "microsoft",
        "windows",
        "packages",
        "package cache",
        "temp",
        "elevateddiagnostics",
        "connecteddevicesplatform",
        "d3dscache",
        "programs",
        "publishers",
        "comms",
        "diagnostics",
        "virtualstore",
        "peerdistrepub",
        "placeholdertilelogofolder",
        "cryptneturlcache",
        "history",
        "temporary internet files",
        "webcache",
        "windowsapps",
        "modifiablewindowsapps",
        "appdata",
        "application data",
        "local settings",
        "start menu",
        "templates",
        "sendto",
        "recent",
        "nethood",
        "printhood",
        "cookies",
        "my documents",
        "speech",
        "tiledata",
        # Critical C:\, ProgramData, and Program Files system folders
        "$recycle.bin",
        "system volume information",
        "boot",
        "recovery",
        "$winreagent",
        "config.msi",
        "perflogs",
        "documents and settings",
        "users",
        "programdata",
        "program files",
        "program files (x86)",
        "softwaredistribution",
        "usoprivate",
        "usoshared",
        "regid.1991-06.com.microsoft",
        "windows master store",
        "whesvc",
        "common files",
        "windows defender",
        "windows defender advanced threat protection",
        "windows nt",
        "windows mail",
        "windows media player",
        "windows multimedia platform",
        "windows photo viewer",
        "windows portable devices",
        "windows sidebar",
        "windowspowershell",
        "internet explorer",
        "msbuild",
        "reference assemblies",
        "uninstall information",
        "installshield installation information",
        "microsoft.net",
        "microsoft gameinput",
        "wsl",
    }
)

# Standard Windows root directories excluded when scanning C:\ directly
DISK_C_EXCLUDED_FOLDERS: frozenset[str] = frozenset(
    {
        "$recycle.bin",
        "$winreagent",
        "boot",
        "config.msi",
        "documents and settings",
        "msocache",
        "onedrivetemp",
        "perflogs",
        "program files",
        "program files (x86)",
        "programdata",
        "recovery",
        "system volume information",
        "users",
        "windows",
    }
)

# Standard Windows profile directories excluded when scanning %USERPROFILE%
USER_ROOT_EXCLUDED_FOLDERS: frozenset[str] = frozenset(
    {
        "appdata",
        "application data",
        "contacts",
        "cookies",
        "desktop",
        "documents",
        "downloads",
        "favorites",
        "links",
        "local settings",
        "music",
        "my documents",
        "nethood",
        "onedrive",
        "pictures",
        "printhood",
        "recent",
        "saved games",
        "searches",
        "sendto",
        "start menu",
        "templates",
        "videos",
        "3d objects",
        "tracing",
    }
)

ORPHAN_INACTIVITY_DAYS = 90
ACTIVE_CONFIDENCE_THRESHOLD = 85.0

_STORE_SYSTEM_PREFIXES: tuple[str, ...] = (
    "microsoft.",
    "microsoftwindows.",
    "microsoftcorporationii.",
    "windows.",
    "windows_",
    "cr.sb.",
    "sandbox.",
)
_STORE_SYSTEM_EXACT: frozenset[str] = frozenset({"activesync"})
_GUID_PREFIX_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:_|$)",
    re.IGNORECASE,
)


def normalize_path(path: str | Path) -> str:
    """Return a consistent normalized path string suitable for dictionary/DB keys."""
    raw = os.fspath(path).strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(os.path.abspath(raw)))


def is_hardcoded_protected(folder_name: str, folder_path: str | Path = "") -> bool:
    """Return True if a folder is strictly protected by built-in safety rules."""
    name_lower = folder_name.strip().lower()
    if name_lower in HARDCODED_PROTECTED_FOLDERS:
        return True

    if name_lower.startswith(_STORE_SYSTEM_PREFIXES) or name_lower in _STORE_SYSTEM_EXACT:
        return True
    if _GUID_PREFIX_RE.match(name_lower):
        # System GUID UWP packages inside AppData\Local\Packages
        if folder_path and "\\appdata\\local\\packages\\" in normalize_path(folder_path):
            return True

    if folder_path:
        norm = normalize_path(folder_path)
        for env_var in (
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "WINDIR",
            "SystemRoot",
            "ProgramData",
            "ProgramFiles",
            "ProgramFiles(x86)",
            "SystemDrive",
        ):
            env_val = os.environ.get(env_var)
            if env_val and norm == normalize_path(env_val + ("\\" if len(env_val) == 2 else "")):
                return True
        user_profile = os.environ.get("USERPROFILE")
        if user_profile:
            locallow = normalize_path(Path(user_profile) / "AppData" / "LocalLow")
            appdata_root = normalize_path(Path(user_profile) / "AppData")
            users_root = normalize_path(Path(user_profile).parent)
            if norm in (locallow, appdata_root, users_root):
                return True
        if len(Path(norm).parts) <= 1:
            return True
    return False


def format_size(num_bytes: int) -> str:
    """Format byte size into a compact, readable B/KB/MB/GB/TB string."""
    if num_bytes < 0:
        num_bytes = 0
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(num_bytes)
    for unit in units[:-1]:
        if value < 1024.0:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} {units[-1]}"


def format_timestamp(timestamp: Optional[float]) -> str:
    """Format a POSIX timestamp to local YYYY-MM-DD HH:MM."""
    if not timestamp or timestamp <= 0:
        return "Unknown"
    dt = datetime.fromtimestamp(timestamp)
    return dt.strftime("%Y-%m-%d %H:%M")


def days_since_timestamp(timestamp: Optional[float], now: Optional[float] = None) -> int:
    """Return whole days elapsed since timestamp."""
    if not timestamp or timestamp <= 0:
        return 0
    ref = now if now is not None else datetime.now(timezone.utc).timestamp()
    delta = max(0.0, ref - timestamp)
    return int(delta // 86400)


@dataclass(slots=True)
class InstalledApp:
    """Represents an installed application discovered via Registry, Program Dirs, or Shortcuts."""

    display_name: str
    publisher: str = ""
    install_location: str = ""
    icon_path: str = ""
    uninstall_string: str = ""
    executable_name: str = ""
    install_folder_name: str = ""
    package_family_name: str = ""
    package_name: str = ""
    source: str = "registry"  # registry | msix | unity_hub | start_menu | path | program_files


@dataclass(slots=True)
class UserFolderMetadata:
    """Persisted user customization and whitelist record stored in SQLite."""

    folder_path: str  # Normalized path key
    custom_name: str = ""
    linked_app: str = ""
    status: str = ""  # Empty or one of UserStatusChoice values
    notes: str = ""
    custom_icon_path: str = ""
    apply_explorer_icon: bool = False
    is_whitelisted: bool = False
    created_at: str = ""
    updated_at: str = ""

    @property
    def has_customization(self) -> bool:
        """Return True if the user added identifying metadata beyond defaults."""
        return bool(
            self.custom_name.strip()
            or self.linked_app.strip()
            or self.notes.strip()
            or self.custom_icon_path.strip()
            or (self.status and self.status != UserStatusChoice.AUTO.value)
        )


@dataclass(slots=True)
class ScannedFolder:
    """Raw directory scan entry with calculated size and modification metadata."""

    name: str
    path: str
    normalized_path: str
    location: TargetLocation
    size_bytes: int
    last_modified: float
    file_count: int = 0
    dir_count: int = 0
    access_errors: int = 0


@dataclass(slots=True)
class AuditedFolder:
    """Combined scan, matching, and user customization record shown in the Auditor table."""

    folder: ScannedFolder
    status: FolderStatus
    linked_app: str = ""
    publisher: str = ""
    confidence: float = 0.0
    match_reason: str = ""
    matched_icon_path: str = ""
    user_meta: Optional[UserFolderMetadata] = None
    is_hardcoded_protected: bool = False
    is_user_whitelisted: bool = False
    days_inactive: int = 0

    @property
    def display_name(self) -> str:
        """Return custom user name if set, otherwise actual folder name."""
        if self.user_meta and self.user_meta.custom_name.strip():
            return self.user_meta.custom_name.strip()
        return self.folder.name

    @property
    def actual_name(self) -> str:
        return self.folder.name

    @property
    def folder_path(self) -> str:
        return self.folder.path

    @property
    def normalized_path(self) -> str:
        return self.folder.normalized_path

    @property
    def size_bytes(self) -> int:
        return self.folder.size_bytes

    @property
    def last_modified(self) -> float:
        return self.folder.last_modified

    @property
    def location(self) -> TargetLocation:
        return self.folder.location

    @property
    def effective_icon_path(self) -> str:
        """Prefer user custom logo, falling back to matched app icon."""
        if self.user_meta and self.user_meta.custom_icon_path.strip():
            return self.user_meta.custom_icon_path.strip()
        return self.matched_icon_path

    @property
    def is_protected(self) -> bool:
        """Return True if deletion must be strictly disabled."""
        return (
            self.is_hardcoded_protected
            or self.is_user_whitelisted
            or self.status == FolderStatus.SYSTEM_PROTECTED
        )

    @property
    def notes(self) -> str:
        return self.user_meta.notes if self.user_meta else ""


@dataclass(slots=True)
class CleanTargetInfo:
    """Represents a Windows temporary/cache cleanup target and its scan summary."""

    target_id: str
    title: str
    path: str
    description: str
    size_bytes: int = 0
    item_count: int = 0
    accessible: bool = True
    requires_admin: bool = False
    status_message: str = "Not scanned yet"


@dataclass(slots=True)
class CleanResult:
    """Outcome summary of cleaning a single cleanup target."""

    target_id: str
    title: str
    path: str
    freed_bytes: int = 0
    deleted_items: int = 0
    skipped_locked_items: int = 0
    skipped_requires_admin: bool = False
    errors: list[str] = field(default_factory=list)
