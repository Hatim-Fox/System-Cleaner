"""Safe temporary and cache cleaning for %TEMP%, Windows Temp, and Windows Prefetch."""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional

from send2trash import send2trash

from core.models import CleanResult, CleanTargetInfo, TargetLocation, normalize_path
from core.scanner import is_reparse_or_symlink

_SKIP_FILE_NAMES: frozenset[str] = frozenset({"desktop.ini"})
_RECENT_SKIP_DIRS: frozenset[str] = frozenset(
    {"automaticdestinations", "customdestinations"}
)

ADMIN_REQUIRED_LOCATIONS: frozenset[TargetLocation] = frozenset(
    {
        TargetLocation.PROGRAM_DATA,
        TargetLocation.PROGRAM_FILES,
        TargetLocation.PROGRAM_FILES_X86,
        TargetLocation.DISK_C,
    }
)


def _get_admin_protected_roots() -> tuple[str, ...]:
    """Return normalized Windows directories that require Administrator privileges."""
    if os.name != "nt":
        return ()
    candidates = (
        os.environ.get("ProgramData") or os.environ.get("ALLUSERSPROFILE") or r"C:\ProgramData",
        os.environ.get("ProgramFiles") or r"C:\Program Files",
        os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
        os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows",
    )
    roots: list[str] = []
    for raw in candidates:
        if raw:
            norm = normalize_path(raw)
            if norm not in roots:
                roots.append(norm)
    return tuple(roots)


def requires_admin_for_path(
    path: str,
    location: Optional[TargetLocation] = None,
) -> bool:
    """Return True when modifying or deleting *path* requires Administrator privileges."""
    if is_running_as_admin():
        return False
    if location is not None and location in ADMIN_REQUIRED_LOCATIONS:
        return True
    if not path or os.name != "nt":
        return False

    norm = normalize_path(path)
    for root in _get_admin_protected_roots():
        if norm == root or norm.startswith(root + "\\"):
            return True

    sys_drive = (os.environ.get("SystemDrive") or "C:").rstrip("\\/").lower()
    users_dir = f"{sys_drive}\\users"
    try:
        parent_norm = normalize_path(str(Path(norm).parent))
    except OSError:
        return False
    return parent_norm == f"{sys_drive}\\" and norm != users_dir


def is_running_as_admin() -> bool:
    """Return True if the current process has Windows Administrator privileges."""
    if os.name != "nt":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin(script_path: str | Path | None = None) -> bool:
    """Prompt UAC elevation to restart the application as Administrator."""
    if os.name != "nt":
        return False
    if script_path is None and getattr(sys, "frozen", False):
        exe_path = str(Path(sys.executable).resolve())
        params = ""
        work_dir = str(Path(exe_path).parent)
    else:
        target_script = (
            str(Path(script_path).resolve())
            if script_path
            else str(Path(sys.argv[0]).resolve())
        )
        exe_path = sys.executable
        params = f'"{target_script}"'
        work_dir = str(Path(target_script).parent)
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            exe_path,
            params,
            work_dir,
            1,
        )
        return int(ret) > 32
    except Exception:
        return False


def get_default_clean_targets() -> list[CleanTargetInfo]:
    """Return the four standard Windows cleanup target definitions."""
    user_temp = os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    win_temp = str(Path(system_root) / "Temp")
    prefetch = str(Path(system_root) / "Prefetch")
    roaming = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    recent_dir = str(Path(roaming) / "Microsoft" / "Windows" / "Recent")

    return [
        CleanTargetInfo(
            target_id="user_temp",
            title="User Temporary Files (%TEMP%)",
            path=user_temp,
            description="Per-user temporary installer, extractor, and application scratch files.",
        ),
        CleanTargetInfo(
            target_id="windows_temp",
            title=r"Windows Temporary Files (C:\Windows\Temp)",
            path=win_temp,
            description="System-wide temporary files created by Windows services and installers.",
        ),
        CleanTargetInfo(
            target_id="windows_prefetch",
            title=r"Windows Prefetch (C:\Windows\Prefetch)",
            description="Boot/app launch prefetch trace cache (requires Administrator privileges).",
            path=prefetch,
        ),
        CleanTargetInfo(
            target_id="windows_recent",
            title=r"Windows Recent Items (Recent)",
            path=recent_dir,
            description=(
                "Recently opened file/folder shortcut history (.lnk only; preserves pinned "
                "Jump Lists in AutomaticDestinations and CustomDestinations)."
            ),
        ),
    ]


def _scan_target_entries(
    root_path: str,
    cancel_event: Optional[threading.Event] = None,
    recent_lnk_only: bool = False,
) -> tuple[int, int, bool]:
    """
    Scan target directory using os.scandir.

    Returns (size_bytes, top_and_nested_file_count, accessible).
    """
    if not os.path.isdir(root_path):
        return 0, 0, False

    try:
        with os.scandir(root_path) as root_it:
            top_entries = list(root_it)
    except PermissionError:
        return 0, 0, False
    except OSError:
        return 0, 0, False

    total_size = 0
    item_count = 0
    stack: list[str] = []

    for entry in top_entries:
        if cancel_event and cancel_event.is_set():
            break
        name_lower = entry.name.lower()
        if name_lower in _SKIP_FILE_NAMES:
            continue
        if is_reparse_or_symlink(entry):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                if recent_lnk_only or name_lower in _RECENT_SKIP_DIRS:
                    continue
                item_count += 1
                stack.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
                if recent_lnk_only and not name_lower.endswith(".lnk"):
                    continue
                item_count += 1
                total_size += int(entry.stat(follow_symlinks=False).st_size)
        except OSError:
            continue

    while stack:
        if cancel_event and cancel_event.is_set():
            break
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if cancel_event and cancel_event.is_set():
                        break
                    if is_reparse_or_symlink(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total_size += int(entry.stat(follow_symlinks=False).st_size)
                    except OSError:
                        continue
        except OSError:
            continue

    return total_size, item_count, True


def scan_clean_targets(
    targets: Optional[list[CleanTargetInfo]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[CleanTargetInfo]:
    """Calculate reclaimable sizes and accessibility status for all Quick Clean targets."""
    items = targets if targets is not None else get_default_clean_targets()
    admin = is_running_as_admin()

    for target in items:
        if cancel_event and cancel_event.is_set():
            break
        if not os.path.exists(target.path):
            target.size_bytes = 0
            target.item_count = 0
            target.accessible = False
            target.requires_admin = False
            target.status_message = "Directory not found on this system"
            continue

        size_bytes, count, accessible = _scan_target_entries(
            target.path,
            cancel_event=cancel_event,
            recent_lnk_only=(target.target_id == "windows_recent"),
        )
        target.size_bytes = size_bytes
        target.item_count = count
        target.accessible = accessible
        if not accessible:
            target.requires_admin = not admin
            target.status_message = (
                "Requires Administrator privileges"
                if not admin
                else "Access denied by Windows"
            )
        elif count == 0:
            target.requires_admin = False
            target.status_message = "Already clean (0 items)"
        else:
            target.requires_admin = False
            target.status_message = f"Ready ({count} items)"

    return items


def _entry_size(path: str, is_dir: bool) -> int:
    """Compute exact byte size of a file or directory using os.scandir."""
    if not is_dir:
        try:
            return int(os.stat(path, follow_symlinks=False).st_size)
        except OSError:
            return 0

    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if is_reparse_or_symlink(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += int(entry.stat(follow_symlinks=False).st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _trash_item_safely(item_path: str, is_dir: bool) -> tuple[int, int, int]:
    """
    Move an item to the Recycle Bin using send2trash.

    If a directory contains locked files inside it, descend and trash unlocked
    children individually, silently skipping locked ones.
    Returns (freed_bytes, deleted_count, skipped_locked_count).
    """
    est_size = _entry_size(item_path, is_dir)
    try:
        send2trash(item_path)
        if not os.path.exists(item_path):
            return est_size, 1, 0
    except Exception:
        if not is_dir:
            return 0, 0, 1

    if not is_dir:
        return 0, 0, 1

    # Directory could not be trashed wholesale (e.g. a file inside is locked):
    # descend and trash unlocked files/subfolders individually.
    freed = 0
    deleted = 0
    skipped = 0
    try:
        with os.scandir(item_path) as it:
            children = list(it)
    except OSError:
        return 0, 0, 1

    for child in children:
        if child.name.lower() in _SKIP_FILE_NAMES or is_reparse_or_symlink(child):
            continue
        try:
            child_is_dir = child.is_dir(follow_symlinks=False)
        except OSError:
            skipped += 1
            continue
        c_freed, c_del, c_skip = _trash_item_safely(child.path, child_is_dir)
        freed += c_freed
        deleted += c_del
        skipped += c_skip

    # Try removing now-empty subfolder via send2trash
    try:
        with os.scandir(item_path) as check_it:
            has_remaining = any(True for _ in check_it)
        if not has_remaining:
            send2trash(item_path)
    except Exception:
        pass

    return freed, deleted, skipped


def clean_target(
    target: CleanTargetInfo,
    cancel_event: Optional[threading.Event] = None,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> CleanResult:
    """
    Safely clean items inside a target directory using send2trash.

    Skips locked/in-use files silently and gracefully skips targets lacking permissions.
    """
    result = CleanResult(
        target_id=target.target_id,
        title=target.title,
        path=target.path,
    )

    if not os.path.isdir(target.path):
        return result

    try:
        with os.scandir(target.path) as it:
            entries = list(it)
    except PermissionError:
        result.skipped_requires_admin = True
        return result
    except OSError as exc:
        result.errors.append(str(exc))
        return result

    recent_only = target.target_id == "windows_recent"
    for entry in entries:
        if cancel_event and cancel_event.is_set():
            break
        name_lower = entry.name.lower()
        if name_lower in _SKIP_FILE_NAMES:
            continue
        if is_reparse_or_symlink(entry):
            continue

        try:
            entry_is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            result.skipped_locked_items += 1
            continue

        if recent_only:
            if entry_is_dir or name_lower in _RECENT_SKIP_DIRS or not name_lower.endswith(".lnk"):
                continue

        if progress_callback:
            progress_callback(f"Cleaning {target.title}: {entry.name}")

        freed, deleted, skipped = _trash_item_safely(entry.path, entry_is_dir)
        result.freed_bytes += freed
        result.deleted_items += deleted
        result.skipped_locked_items += skipped

    return result
