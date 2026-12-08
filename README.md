# System Cleaner

<div align="center">

![Version](https://img.shields.io/badge/version-1.7.4-6c63ff?style=for-the-badge)
![Python](https://img.shields.io/badge/Python-3.10+-3776ab?style=for-the-badge&logo=python&logoColor=white)
![PySide6](https://img.shields.io/badge/PySide6-Qt6-06d6a0?style=for-the-badge)
![Platform](https://img.shields.io/badge/Platform-Windows-0078d4?style=for-the-badge&logo=windows)
![License](https://img.shields.io/badge/License-MIT-a78bfa?style=for-the-badge)

**Windows desktop suite for auditing application directories, cleaning temp/dev caches, and deduplicating media.**

</div>

---

## Overview

A modern, dark-mode Windows desktop suite built with **Python** and **PySide6** to audit application directories, clean Windows temporary caches, deduplicate media files, and safely wipe disposable project/build caches without touching original `Assets` or source code.

Unlike traditional junk cleaners that only look at predefined temp paths, **System Cleaner** measures every directory across 9 Windows storage roots, cross-references them against all installed applications (Registry, Microsoft Store/MSIX, Start Menu & Desktop shortcuts, Program directories, Windows `PATH` tools, and Unity Hub editors), checks true recursive file modification timestamps, and highlights forgotten multi-gigabyte leftovers safely.

---

## Key Features

### 1. Multi-Location Directory Auditor
- **9 Scan Targets + Quick Preset:**
  - `Roaming` (`%APPDATA%`)
  - `Local` (`%LOCALAPPDATA%`)
  - `LocalLow` (`%USERPROFILE%\AppData\LocalLow`)
  - `User Root` (`%USERPROFILE%` dot-folders & custom app folders, excluding standard profile folders and NTFS junctions)
  - `Store Packages` (`%LOCALAPPDATA%\Packages` — inspects Microsoft Store / MSIX app data such as WhatsApp & Unity Hub individually while locking `Microsoft.*` / `Windows.*` system packages)
  - `ProgramData` (`%ProgramData%`)
  - `Program Files` (`%ProgramFiles%`)
  - `Program Files (x86)` (`%ProgramFiles(x86)%`)
  - `Disk C:\` (top-level custom/leftover directories on `C:\`, excluding core Windows OS containers)
  - Quick preset filter: **AppData & User Root**
- **Fast Non-Blocking Scanning:** Uses multi-threaded `os.scandir()` traversal via `QThreadPool` / `ThreadPoolExecutor` with live progress, cancellation support, NTFS reparse-point/junction cycle protection, and recursive `Last Modified` calculation.

### 2. Multi-Layer App Discovery & Fuzzy Matching
- Collects installed application signals from:
  - Windows Registry `Uninstall` keys (`HKLM`, `WOW6432Node`, `HKCU`)
  - Windows `App Paths` registry keys
  - Microsoft Store / MSIX packages (`AppModel\Repository\Packages`)
  - Unity Hub installed editors (`%APPDATA%\UnityHub\editors-v2.json`)
  - `Program Files`, `Program Files (x86)`, and `%LOCALAPPDATA%\Programs`
  - Start Menu and Desktop `.lnk` shortcuts (including portable apps)
  - Windows User & System `PATH` directories (for portable/terminal CLI tools like `restic`, `uv`, `mongosh`, `composer`)
- Uses **`rapidfuzz`** with an **85% confidence threshold** and smart token normalization.
- **Status Classification Pills:**
  - **Active (Green):** High-confidence match (`>= 85%`) or path match with a currently installed application.
  - **System / Protected (Blue):** Hardcoded Windows/system folders or user-whitelisted folders. Bypasses fuzzy matching, blocks external icon inheritance, and strictly disables deletion.
  - **Likely Orphan (Orange):** No installed application match and inactive for `> 90` days.
  - **Unknown (Gray):** No strong match found, modified within `<= 90` days; ready for manual review.
  - **Custom / Verified (Purple):** Manually identified, renamed, or tagged by the user.

### 3. Persistent Customization & Windows Explorer Icons
- **Edit / Identify Modal:** Assign a custom display name, linked app (with autocomplete), manual status (`Auto`, `Active`, `Orphan`, `Ignore`, `System`, `Custom / Verified`), and notes—stored in local SQLite (`data/system_cleaner.db` in source mode or `%LOCALAPPDATA%\SystemCleaner\system_cleaner.db` in `SystemCleaner.exe`).
- **Custom Logo & Explorer Integration:** Attach any `.png`, `.jpg`, or `.ico` logo for the table and optionally convert it to a multi-resolution `.ico` via **Pillow** and apply it to Windows Explorer via a hidden `desktop.ini` (`attrib +r` / `attrib +s +h`).

### 4. Safety-First Architecture
- **Recycle Bin Only:** All deletions strictly use `send2trash`—never `shutil.rmtree` or permanent deletion.
- **Hardcoded + User Whitelists:** Critical Windows directories (`Microsoft`, `Windows`, `WindowsApps`, `Packages`, `Package Cache`, `SoftwareDistribution`, `Common Files`, `Windows NT`, etc.) and user-whitelisted folders are locked against deletion.
- **Confirmation & Privilege Awareness:** Displays exact folder path and total size before moving items to the Recycle Bin, and offers a **Restart as Administrator** UAC prompt when deleting system-level folders or cleaning protected locations.

### 5. Quick System Temp Cleaner (Secondary Tab)
- Calculates reclaimable sizes asynchronously and safely moves unlocked items to the Recycle Bin for:
  - **User Temp** (`%TEMP%`)
  - **Windows Temp** (`C:\Windows\Temp`)
  - **Windows Prefetch** (`C:\Windows\Prefetch`)
  - **Windows Recent Items** (`%APPDATA%\Microsoft\Windows\Recent` — `.lnk` shortcut history only, preserving pinned Jump Lists)
- Silently skips locked/in-use files and gracefully reports targets requiring Administrator elevation.

### 6. Media & Duplicate Cleaner (Third Tab)
- Integrated PySide6 edition styled cleanly to match **System Cleaner**'s dark slate UI:
  - **Exact Duplicates:** File-size pre-filtering followed by SHA-256 hashing across media or all file types.
  - **Similar Images:** Built-in 64-bit `pHash` (OpenCV DCT) and `dHash` (NumPy) perceptual similarity clustering with adjustable sensitivity threshold (`0–20`).
  - **Consolidate & Flatten:** Validates images (`Pillow`) and videos (`OpenCV`) and organizes valid media into `Cleaned_Media` while skipping corrupt files.
  - **Safe Batch Review:** Asynchronous image/video thumbnails, 25-group pagination, `Keep Newest` / `Keep Oldest` per group or across all groups, and Recycle Bin deletion via `send2trash`.

### 7. Dev & Project Cache Cleaner (Fourth Tab)
- Manual, project-scoped cleanup without scanning the whole PC:
  - Choose any single project folder (`Browse Project...`) and scan immediately.
  - Strictly skips and protects original **`Assets/`**, **`ProjectSettings/`**, **`Packages/`**, **`UserSettings/`**, **`src/`**, **`Source/`**, **`Content/`**, **`Resources/`**, and **`.git/`** directories during traversal and deletion.
  - Detects and safely recycles regeneratable caches across **Unity** (`Library`, `Temp`, `Logs`, `obj`), **Unreal Engine** (`Intermediate`, `DerivedDataCache`, `Saved/Logs`), **Android / Gradle & Capacitor** (`.gradle`, `build`, `.cxx`), **Expo / React Native** (`.expo`, `.metro-cache`), **Electron** (`.webpack`, `node_modules`), **Flutter** (`.dart_tool`), **Node.js** (`node_modules`, `.vite`, `.next`, `.turbo`), **Python** (`__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, optional `.venv`), **Rust** (`target`), **.NET / C#** (`bin`, `obj`, `.vs`), and **CMake** (`cmake-build-*`), including **multi-project monorepos** (`packages/*`, nested `android/`, etc.), while also surfacing optional build/output directories (`build`, `dist`, `out`, `htmlcov`) **unchecked by default** (`Review Before Clean`) for intentional user review.

---

## Project Architecture

```text
System-Cleaner/
├── main.py                      # Application entry point, QSS theme, global error hook
├── build.bat                    # PyInstaller one-file builder -> dist/SystemCleaner.exe
├── .gitignore                   # Git exclusions for build/dist/data/caches
├── README.md                    # Documentation & version history
├── requirements.txt             # Python dependencies
├── core/
│   ├── models.py                # Shared dataclasses, enums, formatting & safety rules
│   ├── scanner.py               # Multi-threaded os.scandir scanner & safe Recycle Bin deletion
│   ├── registry_reader.py       # Registry, MSIX/AppX, App Paths, Unity Hub, PATH & shortcut reader
│   ├── matcher.py               # rapidfuzz matching engine & confidence classification
│   ├── quick_cleaner.py         # Temp / Windows Temp / Prefetch cleaner & admin path checks
│   ├── media_cleaner.py         # Duplicate hashing, pHash/dHash similarity & media consolidation
│   ├── dev_cleaner.py           # Project-scoped dev/build cache scanner & safe cleaner
│   └── win_icon.py              # Custom logo storage, .ico conversion & desktop.ini writer
├── db/
│   └── database.py              # Thread-safe SQLite manager for metadata & whitelists
├── ui/
│   ├── main_window.py           # Main window with sidebar navigation & elevation button
│   ├── auditor_tab.py           # Filterable/sortable QTableView, delegates & details panel
│   ├── quick_clean_tab.py       # Secondary tab UI for temp/prefetch cleaning
│   ├── media_cleaner_tab.py     # Third tab UI for duplicate/similar media cleanup
│   ├── dev_cleaner_tab.py       # Fourth tab UI for manual project cache cleanup
│   ├── edit_dialog.py           # Edit / Identify modal with logo picker & autocomplete
│   ├── widgets.py               # Responsive ElidedLabel & SVG icon renderer
│   ├── assets/                  # UI chevron icons for dropdowns
│   └── styles.qss               # Dark slate theme (#1e1e2e / #2a2a3c / #cdd6f4)
├── assets/
│   └── icons/                   # App .ico/.svg icons & status fallback SVGs
└── tests/                       # Automated unit & PySide6 UI test suite
```

---

## Installation & Usage

### Prerequisites
- Windows 10 or Windows 11
- Python **3.10+** (3.11+ recommended)

### Setup
```powershell
pip install -r requirements.txt
```

### Run the Application
```powershell
python main.py
```

### Build Standalone `.exe`
```powershell
build.bat
```
Output executable: `dist\SystemCleaner.exe`

### Run Automated Tests
```powershell
pytest -v tests
```

---

## Version History

- **`v1.7.0`** *(2026-12-07)* — Added **Dev & Project Cache Cleaner** fourth tab: manually target a single project directory (Unity, Unreal, Android/Gradle, Flutter, Node.js, Python, Rust, .NET, CMake) and move regeneratable build/package caches to the Recycle Bin while strictly protecting original `Assets`, `Source`, `ProjectSettings`, `Packages`, and `.git` directories.

- **`v1.6.0`** *(2026-12-07)* — Unified internal, UI, database (`system_cleaner.db`), folder (`system_cleaner`), and standalone executable (`SystemCleaner.exe`) branding under **System Cleaner**; added `.gitignore` & PyInstaller `build.bat`; hardened `.svg`/`.ico` icon rendering in `.exe`; disabled delete/cache buttons automatically for admin-required paths when non-elevated; moved **Restart as Administrator** into the persistent sidebar; added downward chevron icons to all dropdowns.

- **`v1.5.0`** *(2026-12-07)* — Integrated **Media & Duplicate Cleaner** as a native PySide6 third tab (`Exact Duplicates`, `Similar Images` with built-in OpenCV/NumPy `pHash`/`dHash`, `Consolidate & Flatten`, async video/image thumbnails, pagination, and safe Recycle Bin cleanup).
- **`v1.4.0`** *(2026-12-07)* — Added **Store Packages** (`%LOCALAPPDATA%\Packages`) auditing with exact `PackageFamilyName` matching (e.g. WhatsApp, Unity Hub, Twinkle Tray) and built-in **Clear App Cache...** feature to safely clean WebView2/Electron/GPU/Shader caches (`Cache`, `Code Cache`, `Service Worker\CacheStorage`) via Recycle Bin while preserving `LocalState` and `IndexedDB` login sessions.
- **`v1.3.0`** *(2026-12-07)* — Added Windows User & System `PATH` executable discovery (`read_path_executables`) so portable terminal/CLI tools (e.g. `C:\Restic\restic.exe`, `.local\bin\uv.exe`) are detected automatically and linked as `Active`.
- **`v1.2.3`** *(2026-12-07)* — Styled non-admin privilege badges (`Standard Privileges` / `Standard User`) with high-visibility red danger pills.
- **`v1.2.2`** — Hardened fuzzy matcher: `System / Protected` and whitelisted folders now bypass matching and external icon inheritance completely; raised `rapidfuzz` threshold to `85%`; filtered generic subdirectory names (`Windows`, `Contents`, `Support Files`).
- **`v1.2.1`** — Fixed `QComboBox` string-enum coercion in `get_target_directories` and `AuditorFilterProxyModel` so all single-location scans and filters work properly.
- **`v1.2.0`** — Added `Disk C:\`, `ProgramData`, `Program Files`, and `Program Files (x86)` scan targets, `AppData & User Root` quick filter preset, expanded system safety whitelist, non-self-matching guard for `Program Files`, and UAC elevation prompt for protected deletions.
- **`v1.1.2`** — Styled `Add to Whitelist` action button in green (`#a6e3a1`).
- **`v1.1.1`** — Styled `Open in Explorer` action button in yellow (`#f9e2af`).
- **`v1.1.0`** — Added Microsoft Store / MSIX (`AppModel`) detection, `App Paths` registry scan, Desktop `.lnk` shortcut discovery (supporting portable apps), and Unity Hub `editors-v2.json` detection.
- **`v1.0.2`** — Fixed cascading transparent scroll container QSS overriding action buttons & hover states; added pointing-hand cursors and refined table column widths.
- **`v1.0.1`** — Fixed 32-bit integer overflow on PySide6 signals (`scan_summary_changed`, `reclaimable_changed`) for directories exceeding `2.14 GB`.
- **`v1.0.0`** — Initial working release: AppData & User Root auditor, SQLite persistence, custom logos + Explorer `desktop.ini` integration, Quick Temp Cleaner tab, and dark-mode PySide6 UI.
