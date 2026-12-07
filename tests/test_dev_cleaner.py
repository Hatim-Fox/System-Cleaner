"""Unit tests for manual project-scoped Dev & Package Cache Cleaner."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.dev_cleaner import (
    DevCacheEntry,
    clean_dev_cache_entries,
    scan_project_caches,
    validate_project_folder,
)


def test_unity_project_scan_protects_assets_and_config(tmp_path: Path) -> None:
    proj = tmp_path / "MyUnityGame"
    (proj / "Assets" / "Scripts").mkdir(parents=True)
    (proj / "Assets" / "SomePlugin" / "Temp").mkdir(parents=True)
    (proj / "Assets" / "SomePlugin" / "Temp" / "keep.asset").write_bytes(b"a" * 50)
    (proj / "Assets" / "Player.cs").write_bytes(b"class Player {}")

    (proj / "ProjectSettings").mkdir()
    (proj / "ProjectSettings" / "ProjectVersion.txt").write_text("6000.0")
    (proj / "Packages").mkdir()
    (proj / "Packages" / "manifest.json").write_text("{}")

    (proj / "Library" / "ShaderCache").mkdir(parents=True)
    (proj / "Library" / "ShaderCache" / "s.bin").write_bytes(b"s" * 2048)
    (proj / "Temp").mkdir()
    (proj / "Temp" / "UnityLockfile").write_bytes(b"x" * 200)
    (proj / "Logs").mkdir()
    (proj / "Logs" / "AssetImportWorker.log").write_bytes(b"l" * 100)
    (proj / "obj").mkdir()
    (proj / "obj" / "Assembly-CSharp.csproj").write_bytes(b"o" * 300)

    summary = scan_project_caches(proj)
    assert "Unity" in summary.detected_ecosystems
    names = {e.name for e in summary.entries}
    assert {"Library", "Temp", "Logs", "obj"} <= names
    # Nothing inside Assets/, ProjectSettings/, or Packages/ may ever appear
    for entry in summary.entries:
        rel_lower = entry.relative_path.lower().replace("\\", "/")
        assert not rel_lower.startswith("assets")
        assert not rel_lower.startswith("projectsettings")
        assert not rel_lower.startswith("packages")
    assert set(summary.protected_dirs_found) >= {"Assets", "ProjectSettings", "Packages"}
    assert summary.total_bytes == 2648


def test_mixed_node_python_and_context_guards(tmp_path: Path) -> None:
    proj = tmp_path / "FullStackApp"
    (proj / "src" / "obj").mkdir(parents=True)
    (proj / "src" / "obj" / "keep.ts").write_bytes(b"x" * 100)
    (proj / ".git" / "objects").mkdir(parents=True)
    (proj / ".git" / "objects" / "pack.idx").write_bytes(b"g" * 100)

    (proj / "package.json").write_text('{"name":"app"}')
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / "node_modules" / "pkg" / "index.js").write_bytes(b"n" * 1500)
    (proj / ".vite").mkdir()
    (proj / ".vite" / "deps.json").write_bytes(b"v" * 250)

    (proj / "requirements.txt").write_text("pytest\n")
    (proj / "__pycache__").mkdir()
    (proj / "__pycache__" / "app.cpython-310.pyc").write_bytes(b"p" * 400)
    (proj / ".venv").mkdir()
    (proj / ".venv" / "pyvenv.cfg").write_text("home = C:\\Python310\n")
    (proj / ".venv" / "lib.bin").write_bytes(b"e" * 3000)

    # Unrelated generic folders without matching ecosystem markers must be ignored
    (proj / "Library").mkdir()
    (proj / "Library" / "MyEbooks.pdf").write_bytes(b"b" * 900)
    (proj / "bin").mkdir()
    (proj / "bin" / "custom_assets.dat").write_bytes(b"c" * 900)

    summary = scan_project_caches(proj)
    by_name = {e.name: e for e in summary.entries}
    assert set(by_name.keys()) == {"node_modules", ".vite", "__pycache__", ".venv"}
    assert by_name["node_modules"].default_selected is True
    assert by_name[".vite"].default_selected is True
    assert by_name["__pycache__"].default_selected is True
    assert by_name[".venv"].default_selected is False


def test_validate_project_folder_blocks_system_roots(tmp_path: Path) -> None:
    ok, _ = validate_project_folder(tmp_path)
    assert ok is True

    if os.name == "nt":
        for bad in (r"C:\\", os.environ.get("SystemRoot", r"C:\Windows"), os.environ.get("USERPROFILE", "")):
            if bad and os.path.isdir(bad):
                valid, msg = validate_project_folder(bad)
                assert valid is False
                assert "cannot be scanned" in msg.lower()


def test_clean_dev_cache_entries_blocks_assets_and_uses_send2trash(tmp_path: Path) -> None:
    proj = tmp_path / "Game"
    assets_dir = proj / "Assets"
    temp_dir = proj / "Temp"
    assets_dir.mkdir(parents=True)
    temp_dir.mkdir(parents=True)
    (assets_dir / "hero.png").write_bytes(b"hero")
    (temp_dir / "scratch.tmp").write_bytes(b"123456")

    fake_protected = DevCacheEntry(
        cache_id="a",
        name="Assets",
        path=str(assets_dir),
        relative_path="Assets",
        ecosystem="Unity",
        category="cache",
        description="Should be blocked",
        size_bytes=4,
        file_count=1,
    )
    valid_temp = DevCacheEntry(
        cache_id="t",
        name="Temp",
        path=str(temp_dir),
        relative_path="Temp",
        ecosystem="Unity",
        category="cache",
        description="Safe scratch",
        size_bytes=6,
        file_count=1,
    )

    trashed: list[str] = []

    def _fake_trash(p: str) -> None:
        trashed.append(p)

    with patch("core.dev_cleaner.send2trash", side_effect=_fake_trash):
        deleted, skipped, errors, freed = clean_dev_cache_entries(
            proj, [fake_protected, valid_temp]
        )

    assert deleted == [str(temp_dir)]
    assert len(skipped) == 1
    assert "Assets" in skipped[0]
    assert errors == []
    assert freed == 6
    assert trashed == [str(temp_dir)]


def test_react_project_ignores_custom_library_cache_and_build_folders(tmp_path: Path) -> None:
    proj = tmp_path / "MyReactApp"
    proj.mkdir(parents=True)
    (proj / "package.json").write_text('{"name":"my-react-app","dependencies":{"react":"^18.0.0"}}')
    # Even if React has assets/, Library/, Packages/, Cache/, Cach/, Temp/, build/, Intermediate/
    (proj / "assets" / "logo.png").parent.mkdir(parents=True)
    (proj / "assets" / "logo.png").write_bytes(b"png")
    (proj / "src" / "App.tsx").parent.mkdir(parents=True)
    (proj / "src" / "App.tsx").write_bytes(b"export default function App() {}")

    for user_dir in ("Library", "Packages", "Cache", "Cach", "Temp", "build", "Intermediate"):
        d = proj / user_dir
        d.mkdir(parents=True)
        (d / "user_data.json").write_bytes(b"keep-me" * 20)

    # Real Node.js caches alongside the custom user folders
    (proj / "node_modules" / "react").mkdir(parents=True)
    (proj / "node_modules" / "react" / "index.js").write_bytes(b"r" * 500)
    (proj / ".vite").mkdir()
    (proj / ".vite" / "deps.json").write_bytes(b"v" * 200)

    summary = scan_project_caches(proj)
    assert summary.detected_ecosystems == ["Node.js"]
    by_name = {e.name: e for e in summary.entries}
    # Custom Library, Cache, Cach, Temp, Packages, Intermediate must be completely ignored;
    # optional React 'build' is shown ONLY as unchecked (default_selected=False).
    assert set(by_name.keys()) == {"node_modules", ".vite", "build"}
    assert by_name["node_modules"].default_selected is True
    assert by_name[".vite"].default_selected is True
    assert by_name["build"].default_selected is False


def test_monorepo_website_with_nested_capacitor_android_electron_and_expo(tmp_path: Path) -> None:
    proj = tmp_path / "ServicePlatform"
    proj.mkdir()
    (proj / "package.json").write_text('{"name":"service-web","dependencies":{"@capacitor/core":"^6.0"}}')
    (proj / "capacitor.config.ts").write_text("export default {};")
    (proj / "node_modules" / "web").mkdir(parents=True)
    (proj / "node_modules" / "web" / "a.js").write_bytes(b"w" * 300)
    (proj / ".vite").mkdir()
    (proj / ".vite" / "v.bin").write_bytes(b"v" * 100)
    # Website build/dist output must NOT be deleted when top-level is Node (not Gradle)
    (proj / "build").mkdir()
    (proj / "build" / "bundle.js").write_bytes(b"keep-web-build")

    # Nested Capacitor / Android Studio directory
    android = proj / "android"
    android.mkdir()
    (android / "build.gradle").write_text("// root gradle")
    (android / "settings.gradle").write_text("include ':app'")
    (android / ".gradle").mkdir()
    (android / ".gradle" / "g.bin").write_bytes(b"g" * 400)
    (android / "build").mkdir()
    (android / "build" / "tmp.jar").write_bytes(b"j" * 150)
    (android / "app" / "build").mkdir(parents=True)
    (android / "app" / "build" / "inter.dex").write_bytes(b"d" * 500)
    (android / "app" / "src" / "main" / "assets").mkdir(parents=True)
    (android / "app" / "src" / "main" / "assets" / "index.html").write_bytes(b"keep")

    # Nested monorepo packages/ -> Electron & Expo apps
    electron_dir = proj / "packages" / "desktop-electron"
    electron_dir.mkdir(parents=True)
    (electron_dir / "package.json").write_text('{"name":"desktop","devDependencies":{"electron":"^30.0"}}')
    (electron_dir / ".webpack").mkdir()
    (electron_dir / ".webpack" / "main.js").write_bytes(b"e" * 200)
    (electron_dir / "dist").mkdir()
    (electron_dir / "dist" / "Setup.exe").write_bytes(b"keep-installer")

    expo_dir = proj / "packages" / "mobile-expo"
    expo_dir.mkdir(parents=True)
    (expo_dir / "package.json").write_text('{"name":"mobile","dependencies":{"expo":"^51.0"}}')
    (expo_dir / ".expo").mkdir()
    (expo_dir / ".expo" / "packager.json").write_bytes(b"x" * 120)
    (expo_dir / ".metro-cache").mkdir()
    (expo_dir / ".metro-cache" / "cache.bin").write_bytes(b"m" * 180)
    (expo_dir / "node_modules" / "expo").mkdir(parents=True)
    (expo_dir / "node_modules" / "expo" / "index.js").write_bytes(b"k" * 220)

    summary = scan_project_caches(proj)
    by_rel = {e.relative_path.replace("\\", "/"): e for e in summary.entries}
    assert set(by_rel.keys()) == {
        "node_modules",
        ".vite",
        "build",
        "android/.gradle",
        "android/build",
        "android/app/build",
        "packages/desktop-electron/.webpack",
        "packages/desktop-electron/dist",
        "packages/mobile-expo/.expo",
        "packages/mobile-expo/.metro-cache",
        "packages/mobile-expo/node_modules",
    }
    # Optional web build/ and Electron dist/ are unchecked by default, while android/build is a safe Gradle cache
    assert by_rel["build"].default_selected is False
    assert by_rel["packages/desktop-electron/dist"].default_selected is False
    assert by_rel["android/build"].default_selected is True
    assert by_rel["android/app/build"].default_selected is True
    assert set(summary.detected_ecosystems) >= {
        "Node.js",
        "Capacitor",
        "Android / Gradle",
        "Electron",
        "Expo",
        "Expo / React Native",
    }

    # Verify nested Expo/Gradle entries inside packages/ can be cleaned while web assets stay safe
    expo_entry = next(e for e in summary.entries if e.relative_path.replace("\\", "/") == "packages/mobile-expo/.expo")
    with patch("core.dev_cleaner.send2trash") as mock_trash:
        deleted, skipped, errors, _ = clean_dev_cache_entries(proj, [expo_entry])
    assert deleted == [expo_entry.path]
    assert skipped == []
    assert errors == []
    mock_trash.assert_called_once_with(expo_entry.path)


def test_python_pyinstaller_project_shows_build_and_dist_unchecked(tmp_path: Path) -> None:
    proj = tmp_path / "MyPythonApp"
    proj.mkdir()
    (proj / "main.py").write_text("print('hi')")
    (proj / "requirements.txt").write_text("PySide6\n")
    (proj / "App.spec").write_text("# spec")
    (proj / "__pycache__").mkdir()
    (proj / "__pycache__" / "main.cpython-310.pyc").write_bytes(b"p" * 100)
    (proj / ".pytest_cache").mkdir()
    (proj / ".pytest_cache" / "state.bin").write_bytes(b"t" * 50)
    (proj / "build" / "App").mkdir(parents=True)
    (proj / "build" / "App" / "App.pkg").write_bytes(b"b" * 5000)
    (proj / "dist").mkdir()
    (proj / "dist" / "App.exe").write_bytes(b"e" * 8000)

    summary = scan_project_caches(proj)
    by_name = {e.name: e for e in summary.entries}
    assert set(by_name.keys()) == {"__pycache__", ".pytest_cache", "build", "dist"}
    assert by_name["__pycache__"].default_selected is True
    assert by_name[".pytest_cache"].default_selected is True
    assert by_name["build"].default_selected is False
    assert by_name["dist"].default_selected is False
