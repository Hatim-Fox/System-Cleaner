"""Core engine for duplicate media detection, perceptual image similarity, and consolidation."""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

import cv2
import numpy as np
from PIL import Image
from send2trash import send2trash

from core.models import format_size
from core.scanner import is_reparse_or_symlink

try:  # pragma: no cover - optional HEIC support
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass

IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".heic", ".bmp", ".gif", ".tiff"}
)
VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mov", ".mkv", ".avi", ".wmv", ".flv", ".m4v"}
)
ALL_MEDIA_EXTENSIONS: frozenset[str] = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS


@dataclass(slots=True)
class MediaFileInfo:
    """Metadata and hash payload for a scanned media or general file."""

    path: str
    name: str
    size: int
    size_str: str
    modified: datetime
    created: datetime
    extension: str
    is_image: bool
    is_video: bool
    file_hash: str = ""
    img_hash: Optional[int] = None


def get_media_file_info(filepath: str | Path) -> MediaFileInfo:
    """Collect stat and media type metadata for a single file."""
    p = Path(filepath)
    st = os.stat(p, follow_symlinks=False)
    ext = p.suffix.lower()
    return MediaFileInfo(
        path=str(p),
        name=p.name,
        size=int(st.st_size),
        size_str=format_size(int(st.st_size)),
        modified=datetime.fromtimestamp(st.st_mtime),
        created=datetime.fromtimestamp(st.st_ctime),
        extension=ext,
        is_image=ext in IMAGE_EXTENSIONS,
        is_video=ext in VIDEO_EXTENSIONS,
    )


def sha256_hash(
    filepath: str,
    chunk_size: int = 65536,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[str]:
    """Compute SHA-256 hex digest of a file, returning None on read error or cancellation."""
    h = hashlib.sha256()
    try:
        with open(filepath, "rb") as fh:
            while True:
                if cancel_event and cancel_event.is_set():
                    return None
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def collect_media_files(
    folder: str | Path,
    scan_all: bool = False,
    cancel_event: Optional[threading.Event] = None,
) -> list[str]:
    """
    Recursively collect target files under folder using os.scandir.

    Skips hidden entries and symlinks/NTFS reparse points.
    """
    root_str = os.fspath(folder)
    if not os.path.isdir(root_str):
        return []

    collected: list[str] = []
    stack: list[str] = [root_str]

    while stack:
        if cancel_event and cancel_event.is_set():
            break
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if cancel_event and cancel_event.is_set():
                        break
                    if entry.name.startswith(".") or is_reparse_or_symlink(entry):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            if scan_all or Path(entry.name).suffix.lower() in ALL_MEDIA_EXTENSIONS:
                                collected.append(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue

    return collected


def find_exact_duplicates(
    files: list[str],
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[list[MediaFileInfo]]:
    """
    Find byte-identical duplicate files using file-size pre-filtering followed by SHA-256.

    Returns groups sorted by recoverable space descending.
    """
    by_size: dict[int, list[str]] = defaultdict(list)
    for filepath in files:
        if cancel_event and cancel_event.is_set():
            return []
        try:
            sz = int(os.stat(filepath, follow_symlinks=False).st_size)
            by_size[sz].append(filepath)
        except OSError:
            continue

    candidates = [fp for group in by_size.values() if len(group) > 1 for fp in group]
    total = len(candidates)
    if progress_callback:
        progress_callback(0, max(1, total), "Hashing candidate duplicates...")

    by_hash: dict[str, list[MediaFileInfo]] = defaultdict(list)
    for idx, filepath in enumerate(candidates):
        if cancel_event and cancel_event.is_set():
            break
        if progress_callback:
            progress_callback(idx + 1, total, os.path.basename(filepath))

        digest = sha256_hash(filepath, cancel_event=cancel_event)
        if not digest:
            continue
        try:
            info = get_media_file_info(filepath)
            info.file_hash = digest
            by_hash[digest].append(info)
        except OSError:
            continue

    groups = [grp for grp in by_hash.values() if len(grp) > 1]
    groups.sort(key=lambda grp: sum(sorted(f.size for f in grp)[:-1]), reverse=True)
    return groups


def _bool_array_to_int64(bits: np.ndarray) -> int:
    """Pack a flat 64-element boolean numpy array into a 64-bit integer."""
    flat = bits.astype(np.uint8).ravel()[:64]
    val = 0
    for bit in flat:
        val = (val << 1) | int(bit)
    return val


def hamming_distance(hash_a: int, hash_b: int) -> int:
    """Return Hamming distance between two 64-bit integer hashes."""
    xor = hash_a ^ hash_b
    if hasattr(xor, "bit_count"):
        return xor.bit_count()
    return bin(xor).count("1")


def compute_phash(filepath: str) -> Optional[int]:
    """Compute 64-bit DCT perceptual hash (pHash) of an image using Pillow and OpenCV."""
    try:
        with Image.open(filepath) as img:
            gray = img.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
            pixels = np.asarray(gray, dtype=np.float32)
        dct_matrix = cv2.dct(pixels)
        low_freq = dct_matrix[:8, :8]
        # Exclude DC coefficient [0,0] when computing median for brightness invariance
        ac_coeffs = low_freq.ravel()[1:]
        median_val = float(np.median(ac_coeffs))
        return _bool_array_to_int64(low_freq > median_val)
    except Exception:
        return None


def compute_dhash(filepath: str) -> Optional[int]:
    """Compute 64-bit gradient difference hash (dHash) of an image using Pillow and NumPy."""
    try:
        with Image.open(filepath) as img:
            gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = np.asarray(gray, dtype=np.int16)
        diff = pixels[:, 1:] > pixels[:, :-1]
        return _bool_array_to_int64(diff)
    except Exception:
        return None


def find_similar_images(
    files: list[str],
    threshold: int = 10,
    hash_type: str = "phash",
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[list[MediaFileInfo]]:
    """
    Find visually similar images using perceptual hashing (pHash or dHash).

    threshold: maximum Hamming distance (0 = identical, 20 = loose similarity).
    """
    image_files = [f for f in files if Path(f).suffix.lower() in IMAGE_EXTENSIONS]
    total = len(image_files)
    compute_fn = compute_phash if hash_type.lower() == "phash" else compute_dhash

    hashed_items: list[MediaFileInfo] = []
    for idx, filepath in enumerate(image_files):
        if cancel_event and cancel_event.is_set():
            break
        if progress_callback:
            progress_callback(idx + 1, total, os.path.basename(filepath))

        img_hash = compute_fn(filepath)
        if img_hash is None:
            continue
        try:
            info = get_media_file_info(filepath)
            info.img_hash = img_hash
            hashed_items.append(info)
        except OSError:
            continue

    used: set[int] = set()
    groups: list[list[MediaFileInfo]] = []

    for i, item_a in enumerate(hashed_items):
        if cancel_event and cancel_event.is_set():
            break
        if i in used or item_a.img_hash is None:
            continue
        group = [item_a]
        used.add(i)
        for j in range(i + 1, len(hashed_items)):
            if j in used:
                continue
            item_b = hashed_items[j]
            if item_b.img_hash is None:
                continue
            if hamming_distance(item_a.img_hash, item_b.img_hash) <= threshold:
                group.append(item_b)
                used.add(j)
        if len(group) > 1:
            groups.append(group)

    groups.sort(key=lambda grp: sum(sorted(f.size for f in grp)[:-1]), reverse=True)
    return groups


def calculate_recoverable_space(groups: Iterable[list[MediaFileInfo]]) -> int:
    """Return total reclaimable bytes across groups when keeping one copy per group."""
    total = 0
    for group in groups:
        if len(group) > 1:
            sizes = sorted(f.size for f in group)
            total += sum(sizes[:-1])
    return total


def _is_valid_media_file(filepath: str) -> bool:
    """Verify image integrity via Pillow or first frame readability via OpenCV."""
    ext = Path(filepath).suffix.lower()
    try:
        if ext in IMAGE_EXTENSIONS:
            with Image.open(filepath) as img:
                img.verify()
            return True
        if ext in VIDEO_EXTENSIONS:
            cap = cv2.VideoCapture(filepath)
            try:
                ok, _frame = cap.read()
                return bool(ok)
            finally:
                cap.release()
    except Exception:
        return False
    return False


def consolidate_media(
    src_dir: str | Path,
    dest_dir: Optional[str | Path] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> dict[str, int]:
    """
    Validate media files under src_dir and move valid ones into dest_dir (default: Cleaned_Media).

    Corrupt or unreadable files are skipped cleanly; collisions are renamed `name (1).ext`.
    """
    src_path = Path(src_dir)
    target_dir = Path(dest_dir) if dest_dir is not None else src_path / "Cleaned_Media"
    files = collect_media_files(src_path, scan_all=False, cancel_event=cancel_event)
    total = len(files)

    target_dir.mkdir(parents=True, exist_ok=True)
    dest_norm = os.path.normcase(os.path.normpath(os.path.abspath(target_dir)))

    stats = {"moved": 0, "failed": 0, "bytes_moved": 0}

    for idx, filepath in enumerate(files):
        if cancel_event and cancel_event.is_set():
            break
        filename = os.path.basename(filepath)
        if progress_callback:
            progress_callback(idx + 1, total, filename)

        parent_norm = os.path.normcase(os.path.normpath(os.path.abspath(os.path.dirname(filepath))))
        if parent_norm == dest_norm:
            continue

        if not _is_valid_media_file(filepath):
            stats["failed"] += 1
            continue

        stem, ext = os.path.splitext(filename)
        dest_name = filename
        counter = 1
        while (target_dir / dest_name).exists():
            dest_name = f"{stem} ({counter}){ext}"
            counter += 1

        dest_file = target_dir / dest_name
        try:
            size = int(os.path.getsize(filepath))
            shutil.move(filepath, str(dest_file))
            stats["moved"] += 1
            stats["bytes_moved"] += size
        except Exception:
            stats["failed"] += 1

    return stats


def trash_media_files(paths: Iterable[str]) -> tuple[set[str], list[str], list[str]]:
    """
    Safely move selected media files to the Windows Recycle Bin using send2trash.

    Returns (deleted_paths, already_missing_names, error_messages).
    """
    deleted: set[str] = set()
    missing: list[str] = []
    errors: list[str] = []

    for raw_path in paths:
        norm = os.path.normpath(raw_path)
        if not os.path.exists(norm):
            missing.append(os.path.basename(norm))
            deleted.add(raw_path)
            continue
        try:
            send2trash(norm)
            deleted.add(raw_path)
        except Exception as exc:
            errors.append(f"{os.path.basename(norm)}: {exc}")

    return deleted, missing, errors


def load_thumbnail_image(
    filepath: str,
    max_size: tuple[int, int] = (64, 64),
) -> Optional[Image.Image]:
    """Load an image or video first-frame thumbnail as an RGBA PIL Image, or None on failure."""
    ext = Path(filepath).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        try:
            with Image.open(filepath) as img:
                thumb = img.copy()
                thumb.thumbnail(max_size, Image.Resampling.LANCZOS)
                if thumb.mode != "RGBA":
                    thumb = thumb.convert("RGBA")
                return thumb
        except Exception:
            pass

    if ext in VIDEO_EXTENSIONS or ext not in IMAGE_EXTENSIONS:
        try:
            cap = cv2.VideoCapture(filepath)
            try:
                ok, frame = cap.read()
            finally:
                cap.release()
            if ok and frame is not None:
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                thumb = Image.fromarray(rgb).convert("RGBA")
                thumb.thumbnail(max_size, Image.Resampling.LANCZOS)
                return thumb
        except Exception:
            pass

    return None
