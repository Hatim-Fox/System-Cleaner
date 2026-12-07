"""Collects installed Windows applications from Registry, Program directories, and Start Menu shortcuts."""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Iterable, Optional

from core.models import InstalledApp

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

try:
    import pythoncom
    import win32com.client
except ImportError:  # pragma: no cover - optional dependency
    pythoncom = None  # type: ignore[assignment]
    win32com = None  # type: ignore[assignment]


PROGRAM_DIR_EXCLUSIONS: frozenset[str] = frozenset(
    {
        "common",
        "common files",
        "windowsapps",
        "uninstall information",
        "windows defender",
        "windows defender advanced threat protection",
        "internet explorer",
        "windows nt",
        "reference assemblies",
        "msbuild",
        "modifiablewindowsapps",
        "windows mail",
        "windows media player",
        "windows multimedia platform",
        "windows photo viewer",
        "windows portable devices",
        "windowspowershell",
        "packagemanagement",
        "dotnet",
    }
)

SHORTCUT_SKIP_KEYWORDS: tuple[str, ...] = (
    "uninstall",
    "readme",
    "license",
    "release notes",
    "changelog",
    "manual",
    "documentation",
    "help",
    "website",
)

IGNORED_EXE_PREFIXES: tuple[str, ...] = (
    "unins",
    "uninstall",
    "setup",
    "update",
    "updater",
    "crash",
    "createdump",
    "dbus-daemon",
    "7z",
    "vc_redist",
    "vcredist",
    "dxsetup",
    "directx",
)

_SKIP_SEARCH_SUBDIRS: frozenset[str] = frozenset(
    {
        "locales",
        "resources",
        "cache",
        "logs",
        "directxredist",
        "redist",
        "_commonredist",
        "gameinputredist",
        "vcredist",
        "extras",
    }
)

_HELPER_EXE_HINTS: tuple[str, ...] = (
    "helper",
    "service",
    "serv",
    "daemon",
    "runtime",
    "cli",
    "cmd",
    "server",
    "updater",
    "installer",
    "bootstrapper",
)

_APPX_NOISE_PREFIXES: tuple[str, ...] = (
    "microsoft.net.",
    "microsoft.vclibs",
    "microsoft.ui.xaml",
    "microsoft.windowsappruntime",
    "microsoft.services.store",
    "microsoft.languageexperiencepack",
    "microsoft.directxruntime",
    "microsoft.advertising",
    "microsoft.aifabric",
    "microsoft.ink.",
    "microsoft.win32webviewhost",
)

_ICON_INDEX_RE = re.compile(r",\s*-?\d+\s*$")
_QUOTED_PATH_RE = re.compile(r'^"([^"]+)"')


def _is_reparse_point(entry: os.DirEntry[str]) -> bool:
    try:
        st = entry.stat(follow_symlinks=False)
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))
    except OSError:
        return True


def clean_icon_or_exe_path(raw_value: str) -> str:
    """Extract clean file path from DisplayIcon or UninstallString values."""
    if not raw_value:
        return ""
    text = raw_value.strip()
    if not text:
        return ""

    # Strip trailing icon index such as ",0" or ",-101"
    text = _ICON_INDEX_RE.sub("", text).strip()

    quoted = _QUOTED_PATH_RE.match(text)
    if quoted:
        candidate = quoted.group(1).strip()
    else:
        # Handle unquoted paths that may contain arguments like `C:\App\unins.exe /SILENT`
        lowered = text.lower()
        exe_pos = lowered.find(".exe")
        ico_pos = lowered.find(".ico")
        split_pos = -1
        if exe_pos != -1:
            split_pos = exe_pos + 4
        elif ico_pos != -1:
            split_pos = ico_pos + 4
        candidate = text[:split_pos].strip() if split_pos != -1 else text.strip().strip('"')

    expanded = os.path.expandvars(candidate)
    if os.path.exists(expanded):
        return expanded
    return ""


_GENERIC_SUBDIR_NAMES: frozenset[str] = frozenset(
    {
        "bin",
        "app",
        "x64",
        "x86",
        "win64",
        "win32",
        "win",
        "windows",
        "resources",
        "contents",
        "support files",
        "common",
        "editor",
        "program",
        "release",
        "debug",
    }
)


_LAUNCHER_URL_PROTOCOLS: tuple[str, ...] = (
    "steam://",
    "uplay://",
    "com.epicgames.launcher://",
    "battlenet://",
    "origin://",
    "ea://",
)


def _infer_folder_and_exe(
    install_location: str,
    icon_path: str,
    uninstall_string: str,
) -> tuple[str, str]:
    """Infer install folder name and executable stem from available paths."""
    folder_name = ""
    exe_stem = ""

    if install_location:
        cleaned_dir = os.path.expandvars(install_location.strip().strip('"').rstrip("\\/"))
        if cleaned_dir:
            p_loc = Path(cleaned_dir)
            for candidate_part in (p_loc, p_loc.parent, p_loc.parent.parent):
                if candidate_part.name and candidate_part.name.lower() not in _GENERIC_SUBDIR_NAMES:
                    folder_name = candidate_part.name
                    break

    uninst_lower = (uninstall_string or "").lower()
    uninst_candidate = (
        ""
        if any(proto in uninst_lower for proto in _LAUNCHER_URL_PROTOCOLS)
        else clean_icon_or_exe_path(uninstall_string)
    )

    for candidate in (icon_path, uninst_candidate):
        if not candidate:
            continue
        p = Path(candidate)
        if not exe_stem and p.suffix.lower() == ".exe":
            stem = p.stem
            if not stem.lower().startswith(IGNORED_EXE_PREFIXES):
                exe_stem = stem
        if not folder_name:
            for parent in (p.parent, p.parent.parent, p.parent.parent.parent):
                if parent.name and parent.name.lower() not in _GENERIC_SUBDIR_NAMES:
                    folder_name = parent.name
                    break

    return folder_name, exe_stem


def _read_reg_str(key: object, value_name: str) -> str:
    if winreg is None:
        return ""
    try:
        val, reg_type = winreg.QueryValueEx(key, value_name)
        if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(val, str):
            return os.path.expandvars(val.strip()) if reg_type == winreg.REG_EXPAND_SZ else val.strip()
    except OSError:
        return ""
    return ""


def read_registry_apps(cancel_event: Optional[threading.Event] = None) -> list[InstalledApp]:
    """Scan HKLM, WOW6432Node, and HKCU Uninstall registry hives for installed applications."""
    if winreg is None:
        return []

    wow64_64 = getattr(winreg, "KEY_WOW64_64KEY", 0)
    registry_targets: list[tuple[int, str, int]] = [
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            winreg.KEY_READ | wow64_64,
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
            winreg.KEY_READ,
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            winreg.KEY_READ,
        ),
    ]

    apps: list[InstalledApp] = []
    for root_hive, subkey_path, access_mask in registry_targets:
        if cancel_event and cancel_event.is_set():
            break
        try:
            uninstall_key = winreg.OpenKey(root_hive, subkey_path, 0, access_mask)
        except OSError:
            continue

        with uninstall_key:
            index = 0
            while True:
                if cancel_event and cancel_event.is_set():
                    break
                try:
                    subkey_name = winreg.EnumKey(uninstall_key, index)
                    index += 1
                except OSError:
                    break

                try:
                    app_key = winreg.OpenKey(uninstall_key, subkey_name, 0, access_mask)
                except OSError:
                    continue

                with app_key:
                    display_name = _read_reg_str(app_key, "DisplayName")
                    if not display_name:
                        continue
                    release_type = _read_reg_str(app_key, "ReleaseType").lower()
                    if release_type in {"update", "hotfix", "security update"}:
                        continue

                    publisher = _read_reg_str(app_key, "Publisher")
                    install_location = _read_reg_str(app_key, "InstallLocation")
                    raw_icon = _read_reg_str(app_key, "DisplayIcon")
                    uninstall_str = _read_reg_str(app_key, "UninstallString")

                    icon_path = clean_icon_or_exe_path(raw_icon)
                    if icon_path and Path(icon_path).suffix.lower() == ".exe":
                        if Path(icon_path).stem.lower().startswith(IGNORED_EXE_PREFIXES):
                            icon_path = ""
                    folder_name, exe_stem = _infer_folder_and_exe(
                        install_location, icon_path, uninstall_str
                    )

                    if not icon_path:
                        fallback_exe = clean_icon_or_exe_path(uninstall_str)
                        if fallback_exe and not Path(fallback_exe).stem.lower().startswith(IGNORED_EXE_PREFIXES):
                            icon_path = fallback_exe

                    apps.append(
                        InstalledApp(
                            display_name=display_name,
                            publisher=publisher,
                            install_location=install_location,
                            icon_path=icon_path,
                            uninstall_string=uninstall_str,
                            executable_name=exe_stem,
                            install_folder_name=folder_name,
                            source="registry",
                        )
                    )
    return apps


def _find_primary_exe(
    folder_path: str,
    max_depth: int = 2,
    hint_name: str = "",
) -> str:
    """Locate the most representative main executable inside a program directory."""
    hint_clean = re.sub(r"[^a-z0-9]+", "", (hint_name or Path(folder_path).name).lower())
    hint_tokens = {
        tok
        for tok in re.split(r"[^a-z0-9]+", (hint_name or Path(folder_path).name).lower())
        if len(tok) >= 3
    }

    candidates: list[tuple[int, str]] = []
    queue: list[tuple[str, int]] = [(folder_path, 0)]

    while queue:
        current, depth = queue.pop(0)
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if entry.is_symlink() or _is_reparse_point(entry):
                        continue
                    if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".exe"):
                        stem_lower = Path(entry.name).stem.lower()
                        if stem_lower.startswith(IGNORED_EXE_PREFIXES) or stem_lower in {"rar", "unrar"}:
                            continue

                        stem_clean = re.sub(r"[^a-z0-9]+", "", stem_lower)
                        score = 10 - depth * 3
                        if hint_clean and stem_clean == hint_clean:
                            score += 60
                        elif hint_clean and (hint_clean in stem_clean or stem_clean in hint_clean):
                            score += 35
                        elif hint_tokens and any(tok in stem_lower for tok in hint_tokens):
                            score += 20
                        if any(h in stem_lower for h in _HELPER_EXE_HINTS):
                            score -= 18
                        candidates.append((score, entry.path))
                    elif depth < max_depth and entry.is_dir(follow_symlinks=False):
                        if entry.name.lower() not in _SKIP_SEARCH_SUBDIRS:
                            queue.append((entry.path, depth + 1))
        except OSError:
            continue

    if candidates:
        candidates.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1].lower()))
        return candidates[0][1]
    return ""


def _resolve_mrt_asset_path(pkg_root: Path, rel_logo: str) -> str:
    """Resolve an AppxManifest logo path including Windows MRT scale/targetsize qualifiers."""
    if not rel_logo:
        return ""
    candidate = pkg_root / rel_logo
    if candidate.is_file():
        return str(candidate)

    parent = candidate.parent
    if not parent.is_dir():
        return ""

    stem_lower = candidate.stem.lower()
    scored: list[tuple[int, str]] = []
    try:
        with os.scandir(parent) as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=False):
                    continue
                name_lower = entry.name.lower()
                if not name_lower.endswith((".png", ".ico")):
                    continue
                if not (name_lower.startswith(stem_lower + ".") or name_lower == candidate.name.lower()):
                    continue

                score = 0
                if "altform-unplated" in name_lower and "lightunplated" not in name_lower:
                    score += 35
                if "lightunplated" in name_lower or "theme-light" in name_lower or "contrast-" in name_lower:
                    score -= 40
                if "targetsize-48" in name_lower:
                    score += 25
                elif "targetsize-32" in name_lower or "targetsize-64" in name_lower:
                    score += 20
                elif "scale-200" in name_lower:
                    score += 18
                elif "scale-100" in name_lower:
                    score += 14
                elif "targetsize-256" in name_lower:
                    score += 12
                scored.append((score, entry.path))
    except OSError:
        return ""

    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1].lower()))
    return scored[0][1]


def _find_appx_manifest_logo(pkg_root: str) -> str:
    """Extract the application PNG/ICO icon declared inside an MSIX AppxManifest.xml."""
    if not pkg_root:
        return ""
    root_path = Path(pkg_root)
    manifest = root_path / "AppxManifest.xml"
    if not manifest.is_file():
        return ""

    try:
        tree = ET.parse(manifest)
        xml_root = tree.getroot()
    except Exception:
        return ""

    sq44_candidates: list[str] = []
    sq150_candidates: list[str] = []
    logo_candidates: list[str] = []
    for elem in xml_root.iter():
        tag = elem.tag.split("}")[-1]
        if tag == "VisualElements":
            v44 = (elem.attrib.get("Square44x44Logo") or "").strip()
            v150 = (elem.attrib.get("Square150x150Logo") or "").strip()
            if v44:
                sq44_candidates.append(v44)
            if v150:
                sq150_candidates.append(v150)
        elif tag == "Logo" and elem.text:
            val = elem.text.strip()
            if val:
                logo_candidates.append(val)

    for rel in (*sq44_candidates, *sq150_candidates, *logo_candidates):
        resolved = _resolve_mrt_asset_path(root_path, rel)
        if resolved:
            return resolved
    return ""


def read_program_directories(
    program_roots: Optional[Iterable[str]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[InstalledApp]:
    """Collect application names from Program Files, Program Files (x86), and LocalAppData\\Programs."""
    if program_roots is None:
        candidates = [
            os.environ.get("ProgramFiles", ""),
            os.environ.get("ProgramFiles(x86)", ""),
            str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs")
            if os.environ.get("LOCALAPPDATA")
            else "",
        ]
        roots = [p for p in candidates if p and os.path.isdir(p)]
    else:
        roots = [p for p in program_roots if p and os.path.isdir(p)]

    apps: list[InstalledApp] = []
    seen_paths: set[str] = set()

    for root in roots:
        if cancel_event and cancel_event.is_set():
            break
        norm_root = os.path.normcase(os.path.abspath(root))
        if norm_root in seen_paths:
            continue
        seen_paths.add(norm_root)

        try:
            with os.scandir(root) as it:
                for entry in it:
                    if cancel_event and cancel_event.is_set():
                        break
                    if not entry.is_dir(follow_symlinks=False) or _is_reparse_point(entry):
                        continue
                    if entry.name.lower() in PROGRAM_DIR_EXCLUSIONS:
                        continue

                    primary_exe = _find_primary_exe(entry.path, max_depth=1, hint_name=entry.name)
                    if not primary_exe:
                        primary_exe = _find_primary_exe(entry.path, max_depth=4, hint_name=entry.name)
                    exe_stem = Path(primary_exe).stem if primary_exe else ""

                    apps.append(
                        InstalledApp(
                            display_name=entry.name,
                            install_location=entry.path,
                            icon_path=primary_exe,
                            executable_name=exe_stem,
                            install_folder_name=entry.name,
                            source="program_files",
                        )
                    )

                    # Also inspect 1-level nested folders for vendor directories (e.g. Google/Chrome)
                    if not _find_primary_exe(entry.path, max_depth=1, hint_name=entry.name):
                        try:
                            with os.scandir(entry.path) as sub_it:
                                for sub in sub_it:
                                    if cancel_event and cancel_event.is_set():
                                        break
                                    if not sub.is_dir(follow_symlinks=False) or _is_reparse_point(sub):
                                        continue
                                    if sub.name.lower() in _SKIP_SEARCH_SUBDIRS:
                                        continue
                                    sub_exe = _find_primary_exe(
                                        sub.path, max_depth=2, hint_name=sub.name
                                    )
                                    sub_stem = Path(sub_exe).stem if sub_exe else ""
                                    apps.append(
                                        InstalledApp(
                                            display_name=sub.name,
                                            publisher=entry.name,
                                            install_location=sub.path,
                                            icon_path=sub_exe,
                                            executable_name=sub_stem,
                                            install_folder_name=sub.name,
                                            source="program_files",
                                        )
                                    )
                        except OSError:
                            continue
        except OSError:
            continue

    return apps


def _resolve_lnk_shortcut(lnk_path: str, shell_obj: object | None) -> tuple[str, str]:
    """Resolve target path and icon path of a Windows .lnk file using WScript.Shell."""
    if shell_obj is None:
        return "", ""
    shortcut = None
    try:
        shortcut = shell_obj.CreateShortcut(lnk_path)
        target = (getattr(shortcut, "Targetpath", "") or "").strip()
        raw_icon = (getattr(shortcut, "IconLocation", "") or "").strip()
        icon_path = clean_icon_or_exe_path(raw_icon)
        if not icon_path and target and os.path.exists(target):
            icon_path = target
        return target, icon_path
    except Exception:
        return "", ""
    finally:
        shortcut = None


def read_start_menu_shortcuts(
    shortcut_roots: Optional[Iterable[str]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[InstalledApp]:
    """Collect installed app hints from Start Menu and Desktop .lnk shortcuts."""
    if shortcut_roots is None:
        start_menu_candidates = [
            str(Path(os.environ.get("ProgramData", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
            if os.environ.get("ProgramData")
            else "",
            str(Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
            if os.environ.get("APPDATA")
            else "",
        ]
        desktop_candidates = [
            str(Path(os.environ.get("USERPROFILE", "")) / "Desktop")
            if os.environ.get("USERPROFILE")
            else "",
            str(Path(os.environ.get("PUBLIC", "")) / "Desktop")
            if os.environ.get("PUBLIC")
            else "",
        ]
        roots_with_depth: list[tuple[str, int]] = [
            (p, 4) for p in start_menu_candidates if p and os.path.isdir(p)
        ] + [
            (p, 0) for p in desktop_candidates if p and os.path.isdir(p)
        ]
    else:
        roots_with_depth = [(p, 4) for p in shortcut_roots if p and os.path.isdir(p)]

    apps: list[InstalledApp] = []
    com_initialized = False
    shell_obj = None

    if win32com is not None and pythoncom is not None:
        try:
            pythoncom.CoInitialize()
            com_initialized = True
            shell_obj = win32com.client.Dispatch("WScript.Shell")
        except Exception:
            shell_obj = None

    try:
        for root, max_depth in roots_with_depth:
            if cancel_event and cancel_event.is_set():
                break
            queue: list[tuple[str, int]] = [(root, 0)]
            while queue:
                if cancel_event and cancel_event.is_set():
                    break
                current, depth = queue.pop(0)
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            if cancel_event and cancel_event.is_set():
                                break
                            if entry.is_symlink() or _is_reparse_point(entry):
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if depth < max_depth:
                                    queue.append((entry.path, depth + 1))
                            elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".lnk"):
                                stem = Path(entry.name).stem.strip()
                                lower_stem = stem.lower()
                                if not stem or any(k in lower_stem for k in SHORTCUT_SKIP_KEYWORDS):
                                    continue

                                target, icon_path = _resolve_lnk_shortcut(entry.path, shell_obj)
                                target_folder = ""
                                exe_stem = ""
                                if target:
                                    target_p = Path(target)
                                    exe_stem = target_p.stem if target_p.suffix.lower() == ".exe" else ""
                                    if target_p.parent.name.lower() not in {"bin", "app", "x64", "win64"}:
                                        target_folder = target_p.parent.name
                                    elif target_p.parent.parent.name:
                                        target_folder = target_p.parent.parent.name

                                apps.append(
                                    InstalledApp(
                                        display_name=stem,
                                        install_location=str(Path(target).parent) if target else "",
                                        icon_path=icon_path,
                                        executable_name=exe_stem,
                                        install_folder_name=target_folder,
                                        source="start_menu",
                                    )
                                )
                except OSError:
                    continue
    finally:
        shell_obj = None
        if com_initialized and pythoncom is not None:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass

    return apps


def read_appx_packages(cancel_event: Optional[threading.Event] = None) -> list[InstalledApp]:
    """Read installed Microsoft Store / MSIX packages from the Windows AppModel registry."""
    if winreg is None:
        return []

    subkey = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    try:
        root_key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ)
    except OSError:
        return []

    apps: list[InstalledApp] = []
    with root_key:
        index = 0
        while True:
            if cancel_event and cancel_event.is_set():
                break
            try:
                pkg_name = winreg.EnumKey(root_key, index)
                index += 1
            except OSError:
                break

            pkg_lower = pkg_name.lower()
            if pkg_lower.startswith(_APPX_NOISE_PREFIXES):
                continue

            try:
                pkg_key = winreg.OpenKey(root_key, pkg_name, 0, winreg.KEY_READ)
            except OSError:
                continue

            with pkg_key:
                display_name = _read_reg_str(pkg_key, "DisplayName")
                if not display_name or display_name.startswith("@{") or "ms-resource:" in display_name:
                    continue

                pkg_root = _read_reg_str(pkg_key, "PackageRootFolder")
                pkg_id = _read_reg_str(pkg_key, "PackageID") or pkg_name
                pkg_name_part = pkg_id.split("_", 1)[0] if "_" in pkg_id else ""
                pkg_pub_id = pkg_id.rsplit("__", 1)[-1] if "__" in pkg_id else ""
                pkg_family_name = (
                    f"{pkg_name_part}_{pkg_pub_id}"
                    if pkg_name_part and pkg_pub_id
                    else ""
                )

                publisher_hint = pkg_name.split(".", 1)[0] if "." in pkg_name else ""
                if publisher_hint and publisher_hint[0].isdigit():
                    # Strip Store numeric publisher prefixes like "5319275A.WhatsAppDesktop"
                    publisher_hint = ""

                primary_exe = ""
                exe_stem = ""
                icon_path = ""
                if pkg_root and os.path.isdir(pkg_root):
                    manifest_logo = _find_appx_manifest_logo(pkg_root)
                    primary_exe = _find_primary_exe(
                        pkg_root, max_depth=2, hint_name=display_name
                    )
                    exe_stem = Path(primary_exe).stem if primary_exe else ""
                    icon_path = manifest_logo or primary_exe

                apps.append(
                    InstalledApp(
                        display_name=display_name,
                        publisher=publisher_hint,
                        install_location=pkg_root,
                        icon_path=icon_path,
                        executable_name=exe_stem,
                        install_folder_name=pkg_family_name or display_name,
                        package_family_name=pkg_family_name,
                        package_name=pkg_name_part,
                        source="msix",
                    )
                )
    return apps


def read_app_paths_registry(cancel_event: Optional[threading.Event] = None) -> list[InstalledApp]:
    """Read registered executables from Windows App Paths registry keys."""
    if winreg is None:
        return []

    wow64_64 = getattr(winreg, "KEY_WOW64_64KEY", 0)
    targets = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths", winreg.KEY_READ | wow64_64),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths", winreg.KEY_READ),
    ]

    apps: list[InstalledApp] = []
    for hive, subkey, mask in targets:
        if cancel_event and cancel_event.is_set():
            break
        try:
            root_key = winreg.OpenKey(hive, subkey, 0, mask)
        except OSError:
            continue

        with root_key:
            index = 0
            while True:
                if cancel_event and cancel_event.is_set():
                    break
                try:
                    exe_key_name = winreg.EnumKey(root_key, index)
                    index += 1
                except OSError:
                    break

                try:
                    app_key = winreg.OpenKey(root_key, exe_key_name, 0, mask)
                except OSError:
                    continue

                with app_key:
                    raw_exe = _read_reg_str(app_key, "")
                    exe_path = clean_icon_or_exe_path(raw_exe)
                    if not exe_path or not exe_path.lower().endswith(".exe"):
                        continue
                    stem = Path(exe_path).stem
                    if stem.lower().startswith(IGNORED_EXE_PREFIXES):
                        continue
                    # Skip built-in System32 executables
                    if "\\windows\\system32\\" in exe_path.lower():
                        continue
                    folder_name, _ = _infer_folder_and_exe("", exe_path, "")
                    apps.append(
                        InstalledApp(
                            display_name=stem,
                            install_location=str(Path(exe_path).parent),
                            icon_path=exe_path,
                            executable_name=stem,
                            install_folder_name=folder_name or stem,
                            source="registry",
                        )
                    )
    return apps


def read_unity_hub_editors(
    unity_hub_dir: Optional[Path] = None,
) -> list[InstalledApp]:
    """Read Unity Editor installations registered in Unity Hub's editors-v2.json."""
    base_dir = unity_hub_dir
    if base_dir is None:
        appdata = os.environ.get("APPDATA", "")
        if not appdata:
            return []
        base_dir = Path(appdata) / "UnityHub"

    editors_json = base_dir / "editors-v2.json"
    if not editors_json.is_file():
        return []

    apps: list[InstalledApp] = []
    try:
        payload = json.loads(editors_json.read_text(encoding="utf-8", errors="ignore"))
        entries = payload.get("data", []) if isinstance(payload, dict) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            product_name = str(entry.get("productName") or "").strip()
            version = str(entry.get("version") or "").strip()
            folder_path = str(entry.get("folderPath") or "").strip()
            locations = entry.get("location") or []
            exe_path = ""
            if isinstance(locations, list) and locations:
                candidate = str(locations[0]).strip()
                if os.path.isfile(candidate):
                    exe_path = candidate

            display = product_name or (f"Unity {version}" if version else "Unity")
            if not exe_path and not os.path.isdir(folder_path):
                continue

            apps.append(
                InstalledApp(
                    display_name=display,
                    publisher="Unity Technologies",
                    install_location=folder_path or (str(Path(exe_path).parent) if exe_path else ""),
                    icon_path=exe_path,
                    executable_name=Path(exe_path).stem if exe_path else "Unity",
                    install_folder_name="Unity",
                    source="unity_hub",
                )
            )
    except Exception:
        return []

    return apps


_PATH_SKIP_SUBSTRINGS: tuple[str, ...] = (
    "\\windowsapps",
    "\\scripts",
    "\\node_modules\\.bin",
    "\\vendor\\bin",
    "\\.venv\\",
    "\\venv\\",
)


def _read_env_path_from_registry() -> list[str]:
    """Read User and System PATH directories from Windows Registry."""
    if winreg is None:
        return []
    entries: list[str] = []
    targets = (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
    )
    for hive, subkey in targets:
        try:
            key = winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ)
        except OSError:
            continue
        with key:
            raw = _read_reg_str(key, "Path")
            if raw:
                for part in raw.split(os.pathsep):
                    expanded = os.path.expandvars(part.strip().strip('"'))
                    if expanded:
                        entries.append(expanded)
    return entries


def read_path_executables(
    path_entries: Optional[Iterable[str]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[InstalledApp]:
    """
    Collect portable and CLI executables from directories listed on Windows PATH
    (e.g. C:\\Restic\\restic.exe, %USERPROFILE%\\.local\\bin\\uv.exe).
    """
    if path_entries is None:
        raw_dirs: list[str] = []
        raw_dirs.extend(_read_env_path_from_registry())
        for part in os.environ.get("PATH", "").split(os.pathsep):
            cleaned = os.path.expandvars(part.strip().strip('"'))
            if cleaned:
                raw_dirs.append(cleaned)
    else:
        raw_dirs = [os.path.expandvars(p.strip().strip('"')) for p in path_entries if p.strip()]

    win_root = os.path.normcase(
        os.path.normpath(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows")
    )

    apps: list[InstalledApp] = []
    seen_dirs: set[str] = set()

    for dir_str in raw_dirs:
        if cancel_event and cancel_event.is_set():
            break
        norm_dir = os.path.normcase(os.path.normpath(os.path.abspath(dir_str)))
        if norm_dir in seen_dirs:
            continue
        seen_dirs.add(norm_dir)

        if norm_dir == win_root or norm_dir.startswith(win_root + os.sep):
            continue
        if any(skip in norm_dir for skip in _PATH_SKIP_SUBSTRINGS):
            continue
        if not os.path.isdir(dir_str):
            continue

        exe_files: list[Path] = []
        cmd_files: list[Path] = []
        try:
            with os.scandir(dir_str) as it:
                for entry in it:
                    if cancel_event and cancel_event.is_set():
                        break
                    if entry.is_symlink() or _is_reparse_point(entry):
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    lower_name = entry.name.lower()
                    p = Path(entry.path)
                    if p.stem.lower().startswith(IGNORED_EXE_PREFIXES):
                        continue
                    if lower_name.endswith(".exe"):
                        exe_files.append(p)
                    elif lower_name.endswith((".cmd", ".bat")):
                        cmd_files.append(p)
        except OSError:
            continue

        folder_hint, _ = _infer_folder_and_exe(dir_str, "", "")
        if len(exe_files) > 20:
            # Large compiler/toolchain bin directory: register toolchain folder once
            if folder_hint:
                apps.append(
                    InstalledApp(
                        display_name=folder_hint,
                        install_location=dir_str,
                        icon_path=str(exe_files[0]),
                        executable_name=exe_files[0].stem,
                        install_folder_name=folder_hint,
                        source="path",
                    )
                )
            continue

        candidates = exe_files if exe_files else cmd_files
        for bin_path in candidates:
            stem = bin_path.stem
            if not stem:
                continue
            apps.append(
                InstalledApp(
                    display_name=stem,
                    install_location=dir_str,
                    icon_path=str(bin_path) if bin_path.suffix.lower() == ".exe" else "",
                    executable_name=stem,
                    install_folder_name=folder_hint or stem,
                    source="path",
                )
            )

    return apps


def _deduplicate_and_merge(apps: list[InstalledApp]) -> list[InstalledApp]:
    """Merge duplicate app records across Registry, MSIX, Program Files, Shortcuts, and PATH."""
    by_key: dict[str, InstalledApp] = {}
    priority = {
        "registry": 5,
        "msix": 4,
        "unity_hub": 3,
        "start_menu": 2,
        "path": 2,
        "program_files": 1,
    }
    _image_exts = (".png", ".ico", ".jpg", ".jpeg", ".svg")

    for app in apps:
        key = app.display_name.strip().lower()
        if not key:
            continue
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = app
            continue

        # Enrich existing entry with missing metadata; prefer explicit PNG/ICO logos over .exe
        if not existing.publisher and app.publisher:
            existing.publisher = app.publisher
        if not existing.install_location and app.install_location:
            existing.install_location = app.install_location
        if app.icon_path:
            existing_is_ignored = bool(
                existing.icon_path
                and Path(existing.icon_path).suffix.lower() == ".exe"
                and Path(existing.icon_path).stem.lower().startswith(IGNORED_EXE_PREFIXES)
            )
            if not existing.icon_path or existing_is_ignored:
                existing.icon_path = app.icon_path
            elif (
                app.icon_path.lower().endswith(_image_exts)
                and not existing.icon_path.lower().endswith(_image_exts)
            ):
                existing.icon_path = app.icon_path
        if not existing.executable_name and app.executable_name:
            existing.executable_name = app.executable_name
        if not existing.install_folder_name and app.install_folder_name:
            existing.install_folder_name = app.install_folder_name
        if not existing.package_family_name and app.package_family_name:
            existing.package_family_name = app.package_family_name
        if not existing.package_name and app.package_name:
            existing.package_name = app.package_name
        if priority.get(app.source, 0) > priority.get(existing.source, 0):
            existing.source = app.source

    # Post-merge icon fallback for Registry/MSIX entries lacking DisplayIcon and shortcut target
    merged = list(by_key.values())
    for app in merged:
        if not app.icon_path and app.install_location and os.path.isdir(app.install_location):
            app.icon_path = _find_primary_exe(
                app.install_location, max_depth=4, hint_name=app.display_name
            )
    return merged


def collect_installed_apps(
    cancel_event: Optional[threading.Event] = None,
    progress_callback: Optional[Callable[[str], None]] = None,
) -> list[InstalledApp]:
    """Collect and merge installed application signals from all Windows sources."""
    collected: list[InstalledApp] = []

    if progress_callback:
        progress_callback("Reading Windows Registry & Store apps...")
    collected.extend(read_registry_apps(cancel_event=cancel_event))
    if not (cancel_event and cancel_event.is_set()):
        collected.extend(read_appx_packages(cancel_event=cancel_event))
    if not (cancel_event and cancel_event.is_set()):
        collected.extend(read_app_paths_registry(cancel_event=cancel_event))
    if not (cancel_event and cancel_event.is_set()):
        collected.extend(read_unity_hub_editors())

    if cancel_event and cancel_event.is_set():
        return _deduplicate_and_merge(collected)

    if progress_callback:
        progress_callback("Scanning Program Files & Local Programs...")
    collected.extend(read_program_directories(cancel_event=cancel_event))

    if cancel_event and cancel_event.is_set():
        return _deduplicate_and_merge(collected)

    if progress_callback:
        progress_callback("Inspecting Start Menu & Desktop shortcuts...")
    collected.extend(read_start_menu_shortcuts(cancel_event=cancel_event))

    if cancel_event and cancel_event.is_set():
        return _deduplicate_and_merge(collected)

    if progress_callback:
        progress_callback("Inspecting Windows PATH executables...")
    collected.extend(read_path_executables(cancel_event=cancel_event))

    return _deduplicate_and_merge(collected)
