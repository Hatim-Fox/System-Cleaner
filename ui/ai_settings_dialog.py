"""AI Settings and Folder Explanation dialogs for System Cleaner."""
from __future__ import annotations

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)

from core.ai_config import AIConfig, PROVIDER_GEMINI, PROVIDER_LOCAL, PROVIDER_OPENAI
from core.ai_providers import create_provider


class _TestWorker(QThread):
    finished = Signal(bool, str)

    def __init__(self, config: AIConfig) -> None:
        super().__init__()
        self.config = config

    def run(self) -> None:
        try:
            provider = create_provider(self.config)
            ok, msg = provider.test_connection()
            self.finished.emit(ok, msg)
        except Exception as e:
            self.finished.emit(False, str(e))


class AISettingsDialog(QDialog):
    """Optional AI Assistant configuration dialog."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("AI Assistant Settings")
        self.resize(470, 360)
        self.config = AIConfig.load()
        self._test_worker = None
        self._build_ui()
        self._load_config()
        self._on_provider_changed()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(14)

        title = QLabel("AI Assistant Configuration (Optional)")
        title.setStyleSheet("font-size: 15px; font-weight: 700; color: #cdd6f4;")
        subtitle = QLabel(
            "Configure a Local AI or cloud API to explain unknown folders and deletion safety."
        )
        subtitle.setWordWrap(True)
        subtitle.setObjectName("MutedLabel")
        layout.addWidget(title)
        layout.addWidget(subtitle)

        div = QFrame()
        div.setFrameShape(QFrame.HLine)
        div.setStyleSheet("background-color: #313244; max-height: 1px;")
        layout.addWidget(div)

        form = QFormLayout()
        form.setSpacing(10)

        self._provider_cb = QComboBox()
        self._provider_cb.addItem("Local AI (LM Studio / Ollama / Local API)", PROVIDER_LOCAL)
        self._provider_cb.addItem("OpenAI / Groq / Compatible API", PROVIDER_OPENAI)
        self._provider_cb.addItem("Google Gemini API", PROVIDER_GEMINI)
        self._provider_cb.currentIndexChanged.connect(self._on_provider_changed)
        form.addRow("Provider:", self._provider_cb)

        self._base_url_edit = QLineEdit()
        self._base_url_edit.setPlaceholderText("http://127.0.0.1:5050 or http://127.0.0.1:1234")
        form.addRow("Base URL:", self._base_url_edit)

        self._api_key_edit = QLineEdit()
        self._api_key_edit.setEchoMode(QLineEdit.Password)
        self._api_key_edit.setPlaceholderText("sk-... or Gemini API key")
        form.addRow("API Key:", self._api_key_edit)

        self._model_edit = QLineEdit()
        self._model_edit.setPlaceholderText("Optional for Local AI")
        form.addRow("Model:", self._model_edit)

        layout.addLayout(form)
        layout.addStretch(1)

        self._test_btn = QPushButton("Test Connection")
        self._test_btn.setCursor(Qt.PointingHandCursor)
        self._test_btn.clicked.connect(self._test_connection)
        layout.addWidget(self._test_btn)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save Settings")
        save_btn.setObjectName("PrimaryButton")
        save_btn.clicked.connect(self._save_config)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def _load_config(self) -> None:
        idx = self._provider_cb.findData(self.config.provider_type)
        if idx >= 0:
            self._provider_cb.setCurrentIndex(idx)
        self._base_url_edit.setText(self.config.base_url)
        self._api_key_edit.setText(self.config.api_key)
        self._model_edit.setText(self.config.model)

    def _on_provider_changed(self) -> None:
        provider = self._provider_cb.currentData()
        if provider == PROVIDER_LOCAL:
            self._base_url_edit.setEnabled(True)
            if not self._base_url_edit.text().strip():
                self._base_url_edit.setText("http://127.0.0.1:5050")
            self._api_key_edit.setEnabled(False)
            self._api_key_edit.clear()
            self._model_edit.setEnabled(True)
            self._model_edit.setPlaceholderText("Optional (e.g. local-model or llama3)")
        elif provider == PROVIDER_OPENAI:
            self._base_url_edit.setEnabled(True)
            if not self._base_url_edit.text().strip() or "5050" in self._base_url_edit.text():
                self._base_url_edit.setText("https://api.openai.com")
            self._api_key_edit.setEnabled(True)
            self._model_edit.setEnabled(True)
            if not self._model_edit.text().strip():
                self._model_edit.setText("gpt-4o-mini")
        elif provider == PROVIDER_GEMINI:
            self._base_url_edit.setEnabled(False)
            self._base_url_edit.clear()
            self._api_key_edit.setEnabled(True)
            self._model_edit.setEnabled(True)
            if not self._model_edit.text().strip():
                self._model_edit.setText("gemini-1.5-flash")

    def _sync_from_ui(self) -> None:
        self.config.provider_type = self._provider_cb.currentData()
        self.config.base_url = self._base_url_edit.text().strip()
        self.config.api_key = self._api_key_edit.text().strip()
        self.config.model = self._model_edit.text().strip()

    def _test_connection(self) -> None:
        self._sync_from_ui()
        self._test_btn.setEnabled(False)
        self._test_btn.setText("Testing...")
        self._test_worker = _TestWorker(self.config)
        self._test_worker.finished.connect(self._on_test_finished)
        self._test_worker.start()

    def _on_test_finished(self, ok: bool, msg: str) -> None:
        self._test_btn.setEnabled(True)
        self._test_btn.setText("Test Connection")
        if ok:
            QMessageBox.information(self, "Connection Test", msg)
        else:
            QMessageBox.warning(self, "Connection Test Failed", msg)

    def _save_config(self) -> None:
        self._sync_from_ui()
        self.config.save()
        self.accept()


class AIExplanationDialog(QDialog):
    """Displays the AI folder analysis and deletion-safety assessment."""

    def __init__(self, folder_name: str, folder_path: str, explanation: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"AI Folder Analysis — {folder_name}")
        self.resize(620, 460)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        header = QLabel(folder_name)
        header.setStyleSheet("font-size: 16px; font-weight: 700; color: #cdd6f4;")
        path_lbl = QLabel(folder_path)
        path_lbl.setWordWrap(True)
        path_lbl.setObjectName("MutedLabel")

        text_box = QTextEdit()
        text_box.setReadOnly(True)
        text_box.setPlainText(explanation)
        text_box.setStyleSheet(
            "background-color: #181825; color: #cdd6f4; border: 1px solid #313244; "
            "border-radius: 6px; padding: 10px; font-size: 13px; line-height: 1.5;"
        )

        close_row = QHBoxLayout()
        close_row.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.setObjectName("PrimaryButton")
        close_btn.clicked.connect(self.accept)
        close_row.addWidget(close_btn)

        layout.addWidget(header)
        layout.addWidget(path_lbl)
        layout.addWidget(text_box, 1)
        layout.addLayout(close_row)
