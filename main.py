"""Application entry point for System Cleaner."""

from __future__ import annotations

import ctypes
import sys
import traceback
from pathlib import Path

# Ensure system_cleaner root (or PyInstaller _MEIPASS) is on sys.path regardless of launch cwd
APP_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from core.local_service import LocalServiceManager
from ui.main_window import MainWindow


def _set_windows_app_user_model_id() -> None:
    """Assign an explicit Windows AppUserModelID for clean taskbar grouping."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "SystemCleaner.App.1"
        )
    except Exception:
        pass


def _load_stylesheet() -> str:
    qss_path = APP_ROOT / "ui" / "styles.qss"
    if qss_path.is_file():
        return qss_path.read_text(encoding="utf-8")
    return ""


def _install_exception_hook() -> None:
    def _handle_exception(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        sys.stderr.write(details)
        app = QApplication.instance()
        if app is not None:
            QMessageBox.critical(
                None,
                "Unexpected Application Error",
                f"An unexpected error occurred:\n\n{exc_value}\n\n{details[:1200]}",
            )

    sys.excepthook = _handle_exception


def main() -> int:
    """Initialize QApplication, apply dark-mode theme, and launch MainWindow."""
    _set_windows_app_user_model_id()
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    local_service = LocalServiceManager()
    local_service.start()
    app.aboutToQuit.connect(local_service.stop)
    if getattr(sys, "frozen", False):
        bundled_plugins = APP_ROOT / "PySide6" / "plugins"
        if bundled_plugins.is_dir():
            QCoreApplication.addLibraryPath(str(bundled_plugins))
    app.setApplicationName("System Cleaner")
    app.setOrganizationName("SystemCleaner")
    app.setStyle("Fusion")

    stylesheet = _load_stylesheet()
    if stylesheet:
        app.setStyleSheet(stylesheet)

    _install_exception_hook()

    window = MainWindow()
    app.setWindowIcon(window.windowIcon())
    window.show()
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        try:
            hicon = ctypes.windll.shell32.ExtractIconW(0, sys.executable, 0)
            if hicon and hicon > 1:
                hwnd = int(window.winId())
                ctypes.windll.user32.SendMessageW(hwnd, 0x0080, 0, hicon)
                ctypes.windll.user32.SendMessageW(hwnd, 0x0080, 1, hicon)
        except Exception:
            pass
    exit_code = app.exec()
    local_service.stop()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
