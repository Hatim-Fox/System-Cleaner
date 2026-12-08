@echo off
setlocal
cd /d "%~dp0"

echo =======================================================
echo Building SystemCleaner.exe (One-File Standalone App)
echo =======================================================

echo.
echo [1/3] Ensuring dependencies and PyInstaller are installed...
python -m pip install -r requirements.txt pyinstaller
if errorlevel 1 (
    echo [ERROR] Dependency installation failed.
    if /i "%~1" neq "--no-pause" pause
    exit /b 1
)

echo.
echo [2/3] Cleaning previous build artifacts...
if exist "build" rmdir /s /q "build"
if exist "dist\SystemCleaner.exe" del /f /q "dist\SystemCleaner.exe"

echo.
echo [2.5/3] Incrementing version...
python scripts\bump_version.py ui\main_window.py --pattern "APP_VERSION\s*=\s*\"(\d+)\.(\d+)\.(\d+)\""
python scripts\bump_version.py README.md --pattern "version-(\d+)\.(\d+)\.(\d+)"

echo.
echo [3/3] Packaging SystemCleaner.exe...
python -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name "SystemCleaner" ^
    --icon="assets\icon.ico" ^
    --paths "." ^
    --add-data "ui\styles.qss;ui" ^
    --add-data "ui\assets;ui\assets" ^
    --add-data "assets\icon.ico;assets" ^
    --add-data "assets\icons;assets\icons" ^
    --hidden-import "PySide6.QtSvg" ^
    --hidden-import "PySide6.QtSvgWidgets" ^
    "main.py"

if errorlevel 1 (
    echo.
    echo [ERROR] Build failed. Review PyInstaller output above.
    if /i "%~1" neq "--no-pause" pause
    exit /b 1
)

echo.
echo =======================================================
echo [SUCCESS] Standalone executable ready at:
echo "%~dp0dist\SystemCleaner.exe"
echo =======================================================
if /i "%~1" neq "--no-pause" pause
