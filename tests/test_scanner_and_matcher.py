"""Tests for directory scanner, safety whitelist, and fuzzy matcher."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.matcher import FolderMatcher
from core.registry_reader import (
    _find_appx_manifest_logo,
    _find_primary_exe,
    _infer_folder_and_exe,
    read_path_executables,
    read_unity_hub_editors,
)
from core.models import (
    FolderStatus,
    InstalledApp,
    ScannedFolder,
    TargetLocation,
    UserFolderMetadata,
    UserStatusChoice,
    normalize_path,
)
from core.scanner import (
    calculate_directory_stats,
    clear_app_caches,
    get_target_directories,
    inspect_app_cache_targets,
    safe_send_to_recycle_bin,
    scan_target_directories,
)


def test_scan_user_root_excludes_standard_folders(tmp_path: Path) -> None:
    # Simulate %USERPROFILE% with standard folders + dot-folder + custom app folder
    for std in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music", "AppData"):
        (tmp_path / std).mkdir()
        (tmp_path / std / "file.txt").write_bytes(b"12345")

    dot_folder = tmp_path / ".customtool"
    dot_folder.mkdir()
    (dot_folder / "sub").mkdir()
    (dot_folder / "sub" / "cache.bin").write_bytes(b"x" * 2048)

    app_folder = tmp_path / "MyGame"
    app_folder.mkdir()
    (app_folder / "save.dat").write_bytes(b"y" * 512)

    scanned = scan_target_directories(
        roots_override=[(TargetLocation.USER_ROOT, tmp_path)]
    )
    names = {f.name for f in scanned}
    assert names == {".customtool", "MyGame"}
    by_name = {f.name: f for f in scanned}
    assert by_name[".customtool"].size_bytes == 2048
    assert by_name[".customtool"].file_count == 1
    assert by_name[".customtool"].dir_count == 1
    assert by_name["MyGame"].size_bytes == 512


def test_calculate_stats_cancellation(tmp_path: Path) -> None:
    d = tmp_path / "big"
    d.mkdir()
    (d / "a.bin").write_bytes(b"abc")
    ev = threading.Event()
    ev.set()
    with pytest.raises(Exception):
        calculate_directory_stats(d, cancel_event=ev)


def test_safe_send_to_recycle_bin_blocks_protected_and_whitelisted(tmp_path: Path) -> None:
    protected = tmp_path / "Microsoft"
    protected.mkdir()
    with pytest.raises(PermissionError):
        safe_send_to_recycle_bin(protected)

    whitelisted = tmp_path / "KeepMe"
    whitelisted.mkdir()
    with pytest.raises(PermissionError):
        safe_send_to_recycle_bin(whitelisted, user_whitelisted_paths={normalize_path(whitelisted)})

    deletable = tmp_path / "OldLeftover"
    deletable.mkdir()
    with patch("core.scanner.send2trash") as mock_trash:
        safe_send_to_recycle_bin(deletable, user_whitelisted_paths=set())
        mock_trash.assert_called_once_with(str(deletable))


def test_matcher_classification_statuses() -> None:
    now = time.time()
    installed = [
        InstalledApp(display_name="OBS Studio", publisher="OBS Project", source="registry"),
        InstalledApp(display_name="Android Studio", publisher="Google LLC", source="registry"),
        InstalledApp(display_name="MongoDB 9.0.2", publisher="MongoDB Inc.", source="registry"),
    ]
    matcher = FolderMatcher(installed_apps=installed)

    def _make_folder(name: str, age_days: int, loc: TargetLocation = TargetLocation.ROAMING) -> ScannedFolder:
        p = f"C:\\Users\\Test\\AppData\\Roaming\\{name}"
        return ScannedFolder(
            name=name,
            path=p,
            normalized_path=normalize_path(p),
            location=loc,
            size_bytes=1024,
            last_modified=now - (age_days * 86400),
        )

    # 1. Active fuzzy match
    obs = matcher.evaluate_folder(_make_folder("obs-studio", 150), now_timestamp=now)
    assert obs.status == FolderStatus.ACTIVE
    assert obs.linked_app == "OBS Studio"

    # 2. Alias match (.gradle -> Android Studio)
    gradle = matcher.evaluate_folder(
        _make_folder(".gradle", 10, TargetLocation.USER_ROOT), now_timestamp=now
    )
    assert gradle.status == FolderStatus.ACTIVE
    assert gradle.linked_app == "Android Studio"

    # 3. Hardcoded system protected
    ms = matcher.evaluate_folder(_make_folder("ElevatedDiagnostics", 300), now_timestamp=now)
    assert ms.status == FolderStatus.SYSTEM_PROTECTED
    assert ms.is_protected is True

    # 4. Likely Orphan (> 90 days, no match)
    orphan = matcher.evaluate_folder(_make_folder("OldDeletedEditor", 120), now_timestamp=now)
    assert orphan.status == FolderStatus.LIKELY_ORPHAN
    assert orphan.is_protected is False

    # 5. Unknown (<= 90 days, no match)
    unknown = matcher.evaluate_folder(_make_folder("MysteryTool", 14), now_timestamp=now)
    assert unknown.status == FolderStatus.UNKNOWN

    # 6. Short / generic name should not false-match MongoDB
    short_f = matcher.evaluate_folder(_make_folder("db", 5), now_timestamp=now)
    assert short_f.status == FolderStatus.UNKNOWN

    # 7. Custom / Verified user tag
    custom_folder = _make_folder("MysteryTool2", 200)
    meta = UserFolderMetadata(
        folder_path=custom_folder.normalized_path,
        custom_name="Internal Dev Tool",
        linked_app="CustomCLI",
        status=UserStatusChoice.IGNORE.value,
    )
    verified = matcher.evaluate_folder(custom_folder, user_meta=meta, now_timestamp=now)
    assert verified.status == FolderStatus.CUSTOM_VERIFIED
    assert verified.display_name == "Internal Dev Tool"
    assert verified.linked_app == "CustomCLI"


def test_unity_hub_editors_json_and_matching(tmp_path: Path) -> None:
    fake_exe = tmp_path / "Editor" / "Unity.exe"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"")

    hub_dir = tmp_path / "UnityHub"
    hub_dir.mkdir()
    (hub_dir / "editors-v2.json").write_text(
        (
            '{"schema_version":"2","data":[{"version":"2022.3.62f3",'
            f'"location":["{str(fake_exe).replace(chr(92), chr(92)*2)}"],'
            '"productName":"Unity 2022.3 LTS",'
            f'"folderPath":"{str(tmp_path).replace(chr(92), chr(92)*2)}"'
            "}]}"
        ),
        encoding="utf-8",
    )

    editors = read_unity_hub_editors(hub_dir)
    assert len(editors) == 1
    assert editors[0].display_name == "Unity 2022.3 LTS"
    assert editors[0].executable_name == "Unity"

    unity_hub_app = InstalledApp(
        display_name="Unity Hub",
        publisher="UnityTechnologies",
        source="msix",
    )
    matcher = FolderMatcher([unity_hub_app, *editors])
    now = time.time()

    for fname, loc in [
        ("Unity", TargetLocation.LOCAL),
        ("UnityHub", TargetLocation.ROAMING),
        ("unityhub-updater", TargetLocation.LOCAL),
        ("UnityMCP", TargetLocation.ROAMING),
        (".unity", TargetLocation.USER_ROOT),
    ]:
        sf = ScannedFolder(
            name=fname,
            path=f"C:\\Users\\Demo\\{fname}",
            normalized_path=normalize_path(f"C:\\Users\\Demo\\{fname}"),
            location=loc,
            size_bytes=4096,
            last_modified=now - 200 * 86400,
        )
        res = matcher.evaluate_folder(sf, now_timestamp=now)
        assert res.status == FolderStatus.ACTIVE, f"Expected {fname} to be Active"


def test_disk_c_excludes_os_containers_and_program_files_no_self_match(tmp_path: Path) -> None:
    # Simulate C:\ root containing OS containers + custom leftover folder
    for os_dir in ("Windows", "Users", "Program Files", "Program Files (x86)", "ProgramData", "$Recycle.Bin"):
        (tmp_path / os_dir).mkdir()
    custom_c = tmp_path / "OldInstallerDump"
    custom_c.mkdir()
    (custom_c / "dump.bin").write_bytes(b"z" * 1024)

    scanned_c = scan_target_directories(
        roots_override=[(TargetLocation.DISK_C, tmp_path)]
    )
    assert [f.name for f in scanned_c] == ["OldInstallerDump"]

    # Ensure C:\Program Files\OldLeftover does not self-match a program_files discovery entry
    pf_folder = ScannedFolder(
        name="OldLeftover",
        path=r"C:\Program Files\OldLeftover",
        normalized_path=normalize_path(r"C:\Program Files\OldLeftover"),
        location=TargetLocation.PROGRAM_FILES,
        size_bytes=4096,
        last_modified=time.time() - 120 * 86400,
    )
    self_entry = InstalledApp(
        display_name="OldLeftover",
        install_location=r"C:\Program Files\OldLeftover",
        source="program_files",
    )
    matcher = FolderMatcher([self_entry])
    evaluated = matcher.evaluate_folder(pf_folder)
    assert evaluated.status == FolderStatus.LIKELY_ORPHAN

    # Ensure critical root paths cannot be trashed while custom C:\ folder can
    with pytest.raises(PermissionError):
        safe_send_to_recycle_bin(tmp_path / "Windows")
    with patch("core.scanner.send2trash") as mock_trash:
        safe_send_to_recycle_bin(custom_c)
        mock_trash.assert_called_once_with(str(custom_c))


def test_get_target_directories_accepts_str_enum_values_from_qt() -> None:
    # Qt QComboBox returns plain str instead of str-Enum subclass
    roaming_dirs = get_target_directories("Roaming")
    assert len(roaming_dirs) == 1
    assert roaming_dirs[0][0] == TargetLocation.ROAMING

    disk_c_dirs = get_target_directories("Disk C:\\")
    assert len(disk_c_dirs) == 1
    assert disk_c_dirs[0][0] == TargetLocation.DISK_C


def test_system_protected_and_whitelisted_skip_fuzzy_matching_and_icons() -> None:
    now = time.time()
    twinkle = InstalledApp(
        display_name="Twinkle Tray",
        install_location=r"C:\Program Files\WindowsApps\TwinkleTray",
        icon_path=r"C:\Program Files\WindowsApps\TwinkleTray\Twinkle Tray.exe",
        executable_name="Twinkle Tray",
        source="msix",
    )
    illustrator = InstalledApp(
        display_name="Illustrator",
        install_location=r"C:\Program Files\Adobe\Adobe Illustrator 2023\Support Files\Contents\Windows",
        icon_path=r"C:\Program Files\Adobe\Adobe Illustrator 2023\Support Files\Contents\Windows\Illustrator.exe",
        executable_name="Illustrator",
        install_folder_name="Windows",
        source="registry",
    )
    matcher = FolderMatcher([twinkle, illustrator])
    assert matcher._active_threshold == 85.0

    # 1. Hardcoded WindowsApps skips install-location matching & icon inheritance
    winapps = ScannedFolder(
        name="WindowsApps",
        path=r"C:\Program Files\WindowsApps",
        normalized_path=normalize_path(r"C:\Program Files\WindowsApps"),
        location=TargetLocation.PROGRAM_FILES,
        size_bytes=10_000,
        last_modified=now,
    )
    res_winapps = matcher.evaluate_folder(winapps, now_timestamp=now)
    assert res_winapps.status == FolderStatus.SYSTEM_PROTECTED
    assert res_winapps.linked_app == ""
    assert res_winapps.effective_icon_path == ""

    # 2. Hardcoded Windows NT skips fuzzy matching & icon inheritance
    winnt = ScannedFolder(
        name="Windows NT",
        path=r"C:\Program Files\Windows NT",
        normalized_path=normalize_path(r"C:\Program Files\Windows NT"),
        location=TargetLocation.PROGRAM_FILES,
        size_bytes=5_000,
        last_modified=now,
    )
    res_winnt = matcher.evaluate_folder(winnt, now_timestamp=now)
    assert res_winnt.status == FolderStatus.SYSTEM_PROTECTED
    assert res_winnt.linked_app == ""
    assert res_winnt.effective_icon_path == ""

    # 3. User-whitelisted folder also skips fuzzy matching & external icon
    custom_wl = ScannedFolder(
        name="Twinkle Tray",
        path=r"C:\Users\Demo\AppData\Roaming\Twinkle Tray",
        normalized_path=normalize_path(r"C:\Users\Demo\AppData\Roaming\Twinkle Tray"),
        location=TargetLocation.ROAMING,
        size_bytes=2000,
        last_modified=now,
    )
    meta = UserFolderMetadata(
        folder_path=custom_wl.normalized_path,
        is_whitelisted=True,
    )
    res_wl = matcher.evaluate_folder(custom_wl, user_meta=meta, now_timestamp=now)
    assert res_wl.status == FolderStatus.SYSTEM_PROTECTED
    assert res_wl.linked_app == ""
    assert res_wl.effective_icon_path == ""

    # 4. Non-protected folder named "WindowsExtra" must not match Illustrator via "Windows"
    win_extra = ScannedFolder(
        name="WindowsExtra",
        path=r"C:\Users\Demo\AppData\Local\WindowsExtra",
        normalized_path=normalize_path(r"C:\Users\Demo\AppData\Local\WindowsExtra"),
        location=TargetLocation.LOCAL,
        size_bytes=500,
        last_modified=now,
    )
    res_extra = matcher.evaluate_folder(win_extra, now_timestamp=now)
    assert res_extra.status == FolderStatus.UNKNOWN
    assert res_extra.linked_app == ""


def test_path_executables_detect_portable_cli_tools(tmp_path: Path) -> None:
    restic_dir = tmp_path / "Restic"
    restic_dir.mkdir()
    (restic_dir / "restic.exe").write_bytes(b"")

    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "uv.exe").write_bytes(b"")

    win_sys = Path(r"C:\Windows\System32")
    apps = read_path_executables(path_entries=[str(restic_dir), str(local_bin), str(win_sys)])
    names = {a.display_name.lower() for a in apps}
    assert "restic" in names
    assert "uv" in names

    matcher = FolderMatcher(apps)
    now = time.time()

    restic_folder = ScannedFolder(
        name="Restic",
        path=str(restic_dir),
        normalized_path=normalize_path(restic_dir),
        location=TargetLocation.DISK_C,
        size_bytes=50_000_000,
        last_modified=now - 180 * 86400,
    )
    res_restic = matcher.evaluate_folder(restic_folder, now_timestamp=now)
    assert res_restic.status == FolderStatus.ACTIVE
    assert res_restic.linked_app.lower() == "restic"

    uv_appdata = ScannedFolder(
        name="uv",
        path=r"C:\Users\Demo\AppData\Local\uv",
        normalized_path=normalize_path(r"C:\Users\Demo\AppData\Local\uv"),
        location=TargetLocation.LOCAL,
        size_bytes=10_000,
        last_modified=now - 150 * 86400,
    )
    res_uv = matcher.evaluate_folder(uv_appdata, now_timestamp=now)
    assert res_uv.status == FolderStatus.ACTIVE
    assert res_uv.linked_app.lower() == "uv"


def test_store_packages_matching_dedup_and_safe_cache_cleanup(tmp_path: Path) -> None:
    # 1. Verify Local\Packages is skipped when Store Packages is scanned together
    local_root = tmp_path / "Local"
    pkgs_root = local_root / "Packages"
    wa_dir = pkgs_root / "5319275A.WhatsAppDesktop_cv1g1gvanyjgm"
    ms_dir = pkgs_root / "Microsoft.WindowsStore_8wekyb3d8bbwe"
    other_local = local_root / "CustomLocalApp"
    for d in (wa_dir, ms_dir, other_local):
        d.mkdir(parents=True)

    # Create realistic WhatsApp data + cache structure
    wa_sessions = wa_dir / "LocalState" / "sessions"
    wa_sessions.mkdir(parents=True)
    (wa_sessions / "auth.db").write_bytes(b"s" * 256)

    wa_eb = wa_dir / "LocalCache" / "EBWebView" / "Default"
    (wa_eb / "IndexedDB").mkdir(parents=True)
    (wa_eb / "IndexedDB" / "chat.db").write_bytes(b"d" * 512)
    (wa_eb / "Cache").mkdir(parents=True)
    (wa_eb / "Cache" / "img.bin").write_bytes(b"c" * 4096)
    (wa_eb / "Code Cache").mkdir(parents=True)
    (wa_eb / "Code Cache" / "wasm.bin").write_bytes(b"j" * 2048)
    (wa_eb / "Service Worker" / "CacheStorage").mkdir(parents=True)
    (wa_eb / "Service Worker" / "CacheStorage" / "sw.bin").write_bytes(b"w" * 1024)

    scanned_both = scan_target_directories(
        roots_override=[
            (TargetLocation.LOCAL, local_root),
            (TargetLocation.STORE_PACKAGES, pkgs_root),
        ]
    )
    scanned_names = {(f.location, f.name) for f in scanned_both}
    assert (TargetLocation.LOCAL, "Packages") not in scanned_names
    assert (TargetLocation.LOCAL, "CustomLocalApp") in scanned_names
    assert (TargetLocation.STORE_PACKAGES, "5319275A.WhatsAppDesktop_cv1g1gvanyjgm") in scanned_names
    assert (TargetLocation.STORE_PACKAGES, "Microsoft.WindowsStore_8wekyb3d8bbwe") in scanned_names

    # 2. Match WhatsApp package deterministically via PackageFamilyName; protect Microsoft.*
    wa_app = InstalledApp(
        display_name="WhatsApp",
        package_family_name="5319275A.WhatsAppDesktop_cv1g1gvanyjgm",
        package_name="5319275A.WhatsAppDesktop",
        source="msix",
    )
    matcher = FolderMatcher([wa_app])
    evaluated = {f.folder.name: f for f in matcher.evaluate_all(scanned_both)}
    assert evaluated["5319275A.WhatsAppDesktop_cv1g1gvanyjgm"].status == FolderStatus.ACTIVE
    assert evaluated["5319275A.WhatsAppDesktop_cv1g1gvanyjgm"].linked_app == "WhatsApp"
    assert evaluated["Microsoft.WindowsStore_8wekyb3d8bbwe"].status == FolderStatus.SYSTEM_PROTECTED
    assert evaluated["Microsoft.WindowsStore_8wekyb3d8bbwe"].is_protected is True

    # 3. Inspect and clear only disposable caches while keeping sessions & IndexedDB intact
    caches = inspect_app_cache_targets(wa_dir)
    cache_rels = {rel.replace("/", "\\") for rel, _, _ in caches}
    assert r"LocalCache\EBWebView\Default\Cache" in cache_rels
    assert r"LocalCache\EBWebView\Default\Code Cache" in cache_rels
    assert r"LocalCache\EBWebView\Default\Service Worker\CacheStorage" in cache_rels
    assert all("LocalState" not in rel and "IndexedDB" not in rel for rel, _, _ in caches)

    def _fake_trash(path_str: str) -> None:
        import shutil
        p = Path(path_str)
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()

    with patch("core.scanner.send2trash", side_effect=_fake_trash):
        freed, deleted, skipped = clear_app_caches(wa_dir, [full for _, full, _ in caches])

    assert freed == 4096 + 2048 + 1024
    assert deleted == 3
    assert skipped == 0
    assert (wa_sessions / "auth.db").exists()
    assert (wa_eb / "IndexedDB" / "chat.db").exists()


def test_appx_manifest_logo_and_primary_exe_ranking(tmp_path: Path) -> None:
    # 1. AppxManifest.xml prioritizes Square44x44Logo altform-unplated MRT PNG
    pkg_dir = tmp_path / "WhatsAppPkg"
    assets = pkg_dir / "Assets"
    assets.mkdir(parents=True)
    (assets / "StoreLogo.png").write_bytes(b"png")
    unplated = assets / "AppList.targetsize-48_altform-unplated.png"
    unplated.write_bytes(b"png")
    (assets / "AppList.targetsize-48_altform-lightunplated.png").write_bytes(b"png")
    (pkg_dir / "AppxManifest.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
        <Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
                 xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10">
          <Properties><Logo>Assets\\StoreLogo.png</Logo></Properties>
          <Applications>
            <Application Id="App">
              <uap:VisualElements DisplayName="WhatsApp" Square44x44Logo="Assets\\AppList.png" />
            </Application>
          </Applications>
        </Package>""",
        encoding="utf-8",
    )
    resolved_logo = _find_appx_manifest_logo(str(pkg_dir))
    assert Path(resolved_logo) == unplated

    # 2. _find_primary_exe prefers main app executable over 7z/Rar/createdump helpers
    app_dir = tmp_path / "WinRAR"
    app_dir.mkdir()
    (app_dir / "Rar.exe").write_bytes(b"")
    (app_dir / "createdump.exe").write_bytes(b"")
    main_exe = app_dir / "WinRAR.exe"
    main_exe.write_bytes(b"")
    assert Path(_find_primary_exe(str(app_dir), hint_name="WinRAR")) == main_exe


def test_authoritative_app_beats_path_cli_shim() -> None:
    now = time.time()
    unity_cli = InstalledApp(
        display_name="unity",
        install_location=r"C:\Users\Demo\AppData\Local\Unity\bin",
        icon_path=r"C:\Users\Demo\AppData\Local\Unity\bin\unity.exe",
        executable_name="unity",
        install_folder_name="Unity",
        source="path",
    )
    unity_editor = InstalledApp(
        display_name="Unity 2022.3 LTS",
        publisher="Unity Technologies",
        install_location=r"D:\Game Engines\2022.3.62f3",
        icon_path=r"D:\Game Engines\2022.3.62f3\Editor\Unity.exe",
        executable_name="Unity",
        install_folder_name="Unity",
        source="unity_hub",
    )
    matcher = FolderMatcher([unity_cli, unity_editor])
    folder = ScannedFolder(
        name="Unity",
        path=r"C:\Users\Demo\AppData\Local\Unity",
        normalized_path=normalize_path(r"C:\Users\Demo\AppData\Local\Unity"),
        location=TargetLocation.LOCAL,
        size_bytes=4_000_000,
        last_modified=now,
    )
    res = matcher.evaluate_folder(folder, now_timestamp=now)
    assert res.status == FolderStatus.ACTIVE
    assert res.linked_app == "Unity 2022.3 LTS"
    assert res.effective_icon_path == unity_editor.icon_path


def test_steam_folder_matches_steam_not_installed_steam_game() -> None:
    folder_name, exe_stem = _infer_folder_and_exe(
        r"E:\SteamLibrary\steamapps\common\Call of Duty HQ",
        r"C:\Program Files (x86)\Steam\steam\games\cod.ico",
        r'"C:\Program Files (x86)\Steam\steam.exe" steam://uninstall/1938090',
    )
    assert folder_name == "Call of Duty HQ"
    assert exe_stem == ""

    cod = InstalledApp(
        display_name="Call of Duty®",
        publisher="Treyarch",
        install_location=r"E:\SteamLibrary\steamapps\common\Call of Duty HQ",
        icon_path=r"C:\Program Files (x86)\Steam\steam\games\cod.ico",
        executable_name=exe_stem,
        install_folder_name=folder_name,
        source="registry",
    )
    steam = InstalledApp(
        display_name="Steam",
        publisher="Valve Corporation",
        install_location=r"C:\Program Files (x86)\Steam",
        icon_path=r"C:\Program Files (x86)\Steam\Steam.exe",
        executable_name="Steam",
        install_folder_name="Steam",
        source="registry",
    )
    matcher = FolderMatcher([cod, steam])
    now = time.time()

    local_steam = ScannedFolder(
        name="Steam",
        path=r"C:\Users\Demo\AppData\Local\Steam",
        normalized_path=normalize_path(r"C:\Users\Demo\AppData\Local\Steam"),
        location=TargetLocation.LOCAL,
        size_bytes=133_000_000,
        last_modified=now,
    )
    res_local = matcher.evaluate_folder(local_steam, now_timestamp=now)
    assert res_local.linked_app == "Steam"
    assert res_local.effective_icon_path == steam.icon_path

    pf_steam = ScannedFolder(
        name="Steam",
        path=r"C:\Program Files (x86)\Steam",
        normalized_path=normalize_path(r"C:\Program Files (x86)\Steam"),
        location=TargetLocation.PROGRAM_FILES_X86,
        size_bytes=1_100_000_000,
        last_modified=now,
    )
    res_pf = matcher.evaluate_folder(pf_steam, now_timestamp=now)
    assert res_pf.linked_app == "Steam"


def test_find_primary_exe_skips_directx_redist_for_epic_games(tmp_path: Path) -> None:
    epic_root = tmp_path / "Epic Games"
    dx_dir = epic_root / "DirectXRedist"
    dx_dir.mkdir(parents=True)
    (dx_dir / "DXSETUP.exe").write_bytes(b"")

    win64 = epic_root / "Launcher" / "Portal" / "Binaries" / "Win64"
    win64.mkdir(parents=True)
    launcher_exe = win64 / "EpicGamesLauncher.exe"
    launcher_exe.write_bytes(b"")

    found = _find_primary_exe(str(epic_root), max_depth=4, hint_name="Epic Games")
    assert Path(found) == launcher_exe

