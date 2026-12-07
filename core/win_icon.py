"""Custom logo storage, PNG/JPG to ICO conversion, and Windows Explorer desktop.ini icon manager."""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from PIL import Image

def _default_custom_icons_dir() -> Path:
    if getattr(sys, "frozen", False):
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "SystemCleaner" / "custom_icons"
    return Path(__file__).resolve().parent.parent / "assets" / "icons" / "custom"


CUSTOM_ICONS_DIR = _default_custom_icons_dir()
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_ICO_SIZES: list[tuple[int, int]] = [
    (16, 16),
    (24, 24),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
]


def _file_sha1(file_path: Path) -> str:
    h = hashlib.sha1()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:12]


def store_custom_logo(
    source_image_path: str | Path,
    dest_dir: Optional[Path] = None,
) -> Path:
    """Copy a user-chosen PNG/JPG/ICO image into assets/icons/custom for durable persistence."""
    src = Path(source_image_path)
    if not src.is_file():
        raise FileNotFoundError(f"Selected icon file not found: {source_image_path}")

    target_dir = dest_dir or CUSTOM_ICONS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    # If already stored inside target_dir, reuse it directly
    try:
        if src.resolve().parent == target_dir.resolve():
            return src.resolve()
    except OSError:
        pass

    digest = _file_sha1(src)
    safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in src.stem)[:40]
    safe_stem = safe_stem or "custom_icon"
    ext = src.suffix.lower() or ".png"
    dest_path = target_dir / f"{safe_stem}_{digest}{ext}"
    if not dest_path.exists():
        shutil.copy2(src, dest_path)
    return dest_path


def convert_to_ico(
    image_path: str | Path,
    output_ico_path: Optional[str | Path] = None,
    ico_dir: Optional[Path] = None,
) -> Path:
    """
    Convert a PNG/JPG/ICO image into a multi-resolution Windows .ico file using Pillow.

    Preserves aspect ratio on a square RGBA canvas.
    """
    src = Path(image_path)
    if not src.is_file():
        raise FileNotFoundError(f"Icon image does not exist: {image_path}")

    target_dir = ico_dir or CUSTOM_ICONS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    if output_ico_path is None:
        digest = _file_sha1(src)
        safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in src.stem)[:40]
        safe_stem = safe_stem or "folder_icon"
        out_path = target_dir / f"{safe_stem}_{digest}.ico"
    else:
        out_path = Path(output_ico_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

    if src.suffix.lower() == ".ico" and src.resolve() == out_path.resolve():
        return out_path

    if src.suffix.lower() == ".ico":
        shutil.copy2(src, out_path)
        return out_path

    with Image.open(src) as img:
        rgba = img.convert("RGBA")
        # Fit into a 256x256 transparent square preserving aspect ratio
        max_dim = max(rgba.width, rgba.height, 256)
        rgba.thumbnail((256, 256), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
        offset_x = (256 - rgba.width) // 2
        offset_y = (256 - rgba.height) // 2
        canvas.paste(rgba, (offset_x, offset_y), rgba)
        _ = max_dim  # keep readability clear
        canvas.save(out_path, format="ICO", sizes=_ICO_SIZES)

    return out_path


def _run_attrib(args: list[str]) -> None:
    """Run Windows attrib command silently without flashing a console window."""
    if os.name != "nt":
        return
    subprocess.run(
        ["attrib", *args],
        check=True,
        capture_output=True,
        text=True,
        creationflags=_CREATE_NO_WINDOW,
    )


def _notify_explorer_dir_updated(folder_path: Path) -> None:
    """Ask Windows Shell / Explorer to refresh directory metadata."""
    if os.name != "nt":
        return
    try:
        SHCNE_UPDATEDIR = 0x00001000
        SHCNF_PATHW = 0x0005
        ctypes.windll.shell32.SHChangeNotify(
            SHCNE_UPDATEDIR,
            SHCNF_PATHW,
            str(folder_path),
            None,
        )
    except Exception:
        pass


def apply_explorer_folder_icon(
    folder_path: str | Path,
    image_path: str | Path,
    ico_dir: Optional[Path] = None,
) -> Path:
    """
    Convert image_path to .ico, write hidden desktop.ini inside folder_path,
    and set Windows attributes (+r on folder, +s +h on desktop.ini).

    Returns the path to the generated .ico file.
    """
    folder = Path(folder_path)
    if not folder.is_dir():
        raise NotADirectoryError(f"Target folder does not exist: {folder_path}")

    ico_path = convert_to_ico(image_path, ico_dir=ico_dir)
    desktop_ini = folder / "desktop.ini"

    # Clear system/hidden/readonly attributes before overwriting existing desktop.ini
    if desktop_ini.exists():
        try:
            _run_attrib(["-s", "-h", "-r", str(desktop_ini)])
        except Exception:
            pass

    ini_content = (
        "[.ShellClassInfo]\r\n"
        f"IconResource={ico_path},0\r\n"
        f"IconFile={ico_path}\r\n"
        "IconIndex=0\r\n"
    )
    # UTF-16 with BOM is supported natively by Windows desktop.ini parser for Unicode paths
    desktop_ini.write_text(ini_content, encoding="utf-16")

    _run_attrib(["+s", "+h", str(desktop_ini)])
    _run_attrib(["+r", str(folder)])
    _notify_explorer_dir_updated(folder)
    return ico_path


def remove_explorer_folder_icon(folder_path: str | Path) -> bool:
    """Remove custom desktop.ini Explorer icon from folder_path if present."""
    folder = Path(folder_path)
    desktop_ini = folder / "desktop.ini"
    if not folder.is_dir() or not desktop_ini.exists():
        return False

    try:
        _run_attrib(["-s", "-h", "-r", str(desktop_ini)])
    except Exception:
        pass

    try:
        desktop_ini.unlink()
    except OSError:
        return False

    try:
        _run_attrib(["-r", str(folder)])
    except Exception:
        pass
    _notify_explorer_dir_updated(folder)
    return True
