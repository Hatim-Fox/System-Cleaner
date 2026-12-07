"""Multi-threaded directory scanner using os.scandir and safe Recycle Bin deletion."""

from __future__ import annotations

import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Optional

from send2trash import send2trash

from core.models import (
    DISK_C_EXCLUDED_FOLDERS,
    ScannedFolder,
    TargetLocation,
    USER_ROOT_EXCLUDED_FOLDERS,
    is_hardcoded_protected,
    normalize_path,
)

_FILE_ATTR_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


class ScanCancelledError(Exception):
    """Raised internally when a scan is cancelled by the user."""


def is_reparse_or_symlink(entry: os.DirEntry[str]) -> bool:
    """Return True if entry is a symlink or Windows NTFS junction/reparse point."""
    try:
        if entry.is_symlink():
            return True
        st = entry.stat(follow_symlinks=False)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & _FILE_ATTR_REPARSE_POINT)
    except OSError:
        return True


def _resolve_allowed_targets(
    target_filter: TargetLocation | str | set[TargetLocation] | frozenset[TargetLocation] | tuple[TargetLocation, ...] | None,
) -> Optional[set[TargetLocation]]:
    """Coerce single TargetLocation, str value (from Qt QComboBox), or collection into a set."""
    if target_filter is None:
        return None
    if isinstance(target_filter, TargetLocation):
        return {target_filter}
    if isinstance(target_filter, str):
        return {TargetLocation(target_filter)}
    return {
        loc if isinstance(loc, TargetLocation) else TargetLocation(loc)
        for loc in target_filter
    }


def get_target_directories(
    target_filter: TargetLocation | str | set[TargetLocation] | frozenset[TargetLocation] | tuple[TargetLocation, ...] | None = None,
) -> list[tuple[TargetLocation, Path]]:
    """Resolve target root directories on Windows from environment variables."""
    user_profile = os.environ.get("USERPROFILE", "")
    roaming = os.environ.get("APPDATA", "") or (
        str(Path(user_profile) / "AppData" / "Roaming") if user_profile else ""
    )
    local = os.environ.get("LOCALAPPDATA", "") or (
        str(Path(user_profile) / "AppData" / "Local") if user_profile else ""
    )
    locallow = str(Path(user_profile) / "AppData" / "LocalLow") if user_profile else ""
    store_packages = str(Path(local) / "Packages") if local else ""
    program_data = os.environ.get("ProgramData", "") or os.environ.get("ALLUSERSPROFILE", "")
    program_files = os.environ.get("ProgramFiles", "")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", "")
    system_drive = os.environ.get("SystemDrive", "C:")
    disk_c = f"{system_drive}\\" if len(system_drive) == 2 and system_drive[1] == ":" else system_drive

    mapping: list[tuple[TargetLocation, str]] = [
        (TargetLocation.ROAMING, roaming),
        (TargetLocation.LOCAL, local),
        (TargetLocation.LOCALLOW, locallow),
        (TargetLocation.USER_ROOT, user_profile),
        (TargetLocation.STORE_PACKAGES, store_packages),
        (TargetLocation.PROGRAM_DATA, program_data),
        (TargetLocation.PROGRAM_FILES, program_files),
        (TargetLocation.PROGRAM_FILES_X86, program_files_x86),
        (TargetLocation.DISK_C, disk_c),
    ]

    allowed = _resolve_allowed_targets(target_filter)

    results: list[tuple[TargetLocation, Path]] = []
    seen_roots: set[str] = set()
    for loc, raw_path in mapping:
        if allowed is not None and loc not in allowed:
            continue
        if raw_path and os.path.isdir(raw_path):
            norm_root = normalize_path(raw_path)
            if norm_root in seen_roots:
                continue
            seen_roots.add(norm_root)
            results.append((loc, Path(raw_path)))
    return results


def calculate_directory_stats(
    folder_path: str | Path,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, float, int, int, int]:
    """
    Calculate (size_bytes, max_mtime, file_count, dir_count, access_errors)
    recursively using os.scandir without following symlinks or NTFS junctions.
    """
    total_size = 0
    file_count = 0
    dir_count = 0
    access_errors = 0
    max_mtime = 0.0

    try:
        root_stat = os.stat(folder_path, follow_symlinks=False)
        max_mtime = float(root_stat.st_mtime)
    except OSError:
        access_errors += 1

    stack: list[str] = [os.fspath(folder_path)]
    iter_counter = 0

    while stack:
        if cancel_event and cancel_event.is_set():
            raise ScanCancelledError()
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    iter_counter += 1
                    if iter_counter % 256 == 0 and cancel_event and cancel_event.is_set():
                        raise ScanCancelledError()

                    if is_reparse_or_symlink(entry):
                        continue

                    try:
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime > max_mtime:
                            max_mtime = float(st.st_mtime)

                        if entry.is_dir(follow_symlinks=False):
                            dir_count += 1
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            file_count += 1
                            total_size += int(st.st_size)
                    except OSError:
                        access_errors += 1
                        continue
        except (PermissionError, OSError):
            access_errors += 1
            continue

    return total_size, max_mtime, file_count, dir_count, access_errors


def _discover_candidate_folders(
    roots: list[tuple[TargetLocation, Path]],
    cancel_event: Optional[threading.Event] = None,
) -> list[tuple[TargetLocation, str, str]]:
    """Enumerate immediate subdirectories in each configured root target."""
    candidates: list[tuple[TargetLocation, str, str]] = []
    scanning_store_packages = any(loc == TargetLocation.STORE_PACKAGES for loc, _ in roots)

    for location, root_path in roots:
        if cancel_event and cancel_event.is_set():
            break
        try:
            with os.scandir(root_path) as it:
                for entry in it:
                    if cancel_event and cancel_event.is_set():
                        break
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if is_reparse_or_symlink(entry):
                        continue

                    if location == TargetLocation.LOCAL and scanning_store_packages:
                        if entry.name.lower() == "packages":
                            continue
                    elif location == TargetLocation.USER_ROOT:
                        if entry.name.lower() in USER_ROOT_EXCLUDED_FOLDERS:
                            continue
                    elif location == TargetLocation.DISK_C:
                        if entry.name.lower() in DISK_C_EXCLUDED_FOLDERS:
                            continue

                    candidates.append((location, entry.name, entry.path))
        except (PermissionError, OSError):
            continue

    return candidates


def scan_single_folder(
    folder_path: str | Path,
    location: TargetLocation,
    cancel_event: Optional[threading.Event] = None,
) -> ScannedFolder:
    """Scan a single directory and return its ScannedFolder summary."""
    p = Path(folder_path)
    size_bytes, max_mtime, file_count, dir_count, access_errors = calculate_directory_stats(
        p, cancel_event=cancel_event
    )
    return ScannedFolder(
        name=p.name,
        path=str(p),
        normalized_path=normalize_path(p),
        location=location,
        size_bytes=size_bytes,
        last_modified=max_mtime,
        file_count=file_count,
        dir_count=dir_count,
        access_errors=access_errors,
    )


def scan_target_directories(
    target_filter: TargetLocation | set[TargetLocation] | frozenset[TargetLocation] | tuple[TargetLocation, ...] | None = None,
    roots_override: Optional[list[tuple[TargetLocation, Path]]] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    max_workers: Optional[int] = None,
) -> list[ScannedFolder]:
    """
    Scan target directories concurrently using ThreadPoolExecutor and os.scandir.

    Returns a list of ScannedFolder objects sorted by size descending.
    """
    roots = roots_override if roots_override is not None else get_target_directories(target_filter)
    candidates = _discover_candidate_folders(roots, cancel_event=cancel_event)

    total = len(candidates)
    if progress_callback:
        progress_callback(0, total, "Discovered folders, calculating sizes...")

    if total == 0 or (cancel_event and cancel_event.is_set()):
        return []

    worker_count = max_workers or min(8, max(4, (os.cpu_count() or 4)))
    results: list[ScannedFolder] = []
    completed = 0

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_map = {
            executor.submit(scan_single_folder, path, loc, cancel_event): (loc, name, path)
            for loc, name, path in candidates
        }
        for future in as_completed(future_map):
            loc, name, _path = future_map[future]
            if cancel_event and cancel_event.is_set():
                for pending in future_map:
                    pending.cancel()
                break
            try:
                scanned = future.result()
                results.append(scanned)
            except ScanCancelledError:
                break
            except Exception:
                # Never abort entire scan because of an unexpected folder error
                continue
            finally:
                completed += 1
                if progress_callback:
                    progress_callback(completed, total, name)

    results.sort(key=lambda item: item.size_bytes, reverse=True)
    return results


def safe_send_to_recycle_bin(
    folder_path: str | Path,
    user_whitelisted_paths: Optional[set[str]] = None,
) -> None:
    """
    Safely move a folder to the Windows Recycle Bin using send2trash.

    Raises PermissionError if the folder is protected or whitelisted,
    or FileNotFoundError if it does not exist.
    """
    p = Path(folder_path)
    norm = normalize_path(p)
    if not norm or not p.exists():
        raise FileNotFoundError(f"Folder does not exist: {folder_path}")

    if is_hardcoded_protected(p.name, p):
        raise PermissionError(f"Blocked deletion of critical system folder: {p}")

    if user_whitelisted_paths and norm in user_whitelisted_paths:
        raise PermissionError(f"Blocked deletion of whitelisted folder: {p}")

    # Extra guard: never delete a drive root
    if len(p.parts) <= 1:
        raise PermissionError(f"Refusing to delete drive root path: {p}")

    send2trash(str(p))


# Safe disposable cache folder names (never includes LocalState, IndexedDB, Cookies, or Local Storage)
_SAFE_CACHE_DIR_NAMES: frozenset[str] = frozenset(
    {
        "cache",
        "caches",
        "code cache",
        "gpucache",
        "gpupersistentcache",
        "dawncache",
        "dawngraphitecache",
        "dawnwebgpucache",
        "shadercache",
        "grshadercache",
        "crashpad",
        "crashreports",
        "browsermetrics",
        "tempstate",
        "inetcache",
        "cachestorage",
        "scriptcache",
        "logs",
        "log",
        "temp",
        "tmp",
    }
)

_CACHE_SEARCH_CONTAINERS: frozenset[str] = frozenset(
    {
        "localcache",
        "ebwebview",
        "default",
        "user data",
        "network",
        "ac",
        "service worker",
    }
)


def inspect_app_cache_targets(
    folder_path: str | Path,
    max_depth: int = 5,
) -> list[tuple[str, str, int]]:
    """
    Find safe disposable cache subdirectories inside an application folder.

    Preserves user state/login folders (LocalState, IndexedDB, Local Storage, Cookies).
    Returns list of (relative_path, full_path, size_bytes) sorted descending by size.
    """
    root = Path(folder_path)
    if not root.is_dir():
        return []

    found: list[tuple[str, str, int]] = []
    queue: list[tuple[str, int]] = [(str(root), 0)]

    while queue:
        current, depth = queue.pop(0)
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False) or is_reparse_or_symlink(entry):
                        continue
                    lower_name = entry.name.lower()
                    if lower_name in _SAFE_CACHE_DIR_NAMES:
                        size_bytes, _mtime, file_cnt, _dir_cnt, _err = calculate_directory_stats(
                            entry.path
                        )
                        if size_bytes > 0 or file_cnt > 0:
                            rel = os.path.relpath(entry.path, root)
                            found.append((rel, entry.path, size_bytes))
                        continue
                    if depth < max_depth and lower_name in _CACHE_SEARCH_CONTAINERS:
                        queue.append((entry.path, depth + 1))
        except OSError:
            continue

    found.sort(key=lambda x: x[2], reverse=True)
    return found


def _trash_cache_item_safely(item_path: str, is_dir: bool) -> tuple[int, int, int]:
    """Move cache folder/file to Recycle Bin, skipping locked files gracefully."""
    if not is_dir:
        try:
            size = int(os.stat(item_path, follow_symlinks=False).st_size)
        except OSError:
            size = 0
        try:
            send2trash(item_path)
            if not os.path.exists(item_path):
                return size, 1, 0
        except Exception:
            return 0, 0, 1
        return 0, 0, 1

    est_size, _mtime, _fc, _dc, _err = calculate_directory_stats(item_path)
    try:
        send2trash(item_path)
        if not os.path.exists(item_path):
            return est_size, 1, 0
    except Exception:
        pass

    freed = 0
    deleted = 0
    skipped = 0
    try:
        with os.scandir(item_path) as it:
            children = list(it)
    except OSError:
        return 0, 0, 1

    for child in children:
        if is_reparse_or_symlink(child):
            continue
        try:
            child_is_dir = child.is_dir(follow_symlinks=False)
        except OSError:
            skipped += 1
            continue
        cf, cd, cs = _trash_cache_item_safely(child.path, child_is_dir)
        freed += cf
        deleted += cd
        skipped += cs

    try:
        with os.scandir(item_path) as check_it:
            if not any(True for _ in check_it):
                send2trash(item_path)
    except Exception:
        pass

    return freed, deleted, skipped


def clear_app_caches(
    parent_folder_path: str | Path,
    cache_paths: list[str],
    user_whitelisted_paths: Optional[set[str]] = None,
) -> tuple[int, int, int]:
    """
    Safely move selected cache subdirectories inside parent_folder_path to Recycle Bin.

    Returns (freed_bytes, deleted_items, skipped_locked_items).
    """
    parent = Path(parent_folder_path)
    norm_parent = normalize_path(parent)
    if not norm_parent or not parent.is_dir():
        raise FileNotFoundError(f"Parent folder does not exist: {parent_folder_path}")

    if is_hardcoded_protected(parent.name, parent):
        raise PermissionError(f"Blocked cache cleanup on protected folder: {parent}")
    if user_whitelisted_paths and norm_parent in user_whitelisted_paths:
        raise PermissionError(f"Blocked cache cleanup on whitelisted folder: {parent}")

    total_freed = 0
    total_deleted = 0
    total_skipped = 0

    for raw_cache in cache_paths:
        norm_cache = normalize_path(raw_cache)
        if not norm_cache.startswith(norm_parent + os.sep):
            raise PermissionError(f"Cache path outside parent folder: {raw_cache}")
        if not os.path.isdir(raw_cache):
            continue
        freed, deleted, skipped = _trash_cache_item_safely(raw_cache, True)
        total_freed += freed
        total_deleted += deleted
        total_skipped += skipped

    return total_freed, total_deleted, total_skipped
