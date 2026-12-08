"""
AI Configuration Manager for System Cleaner.
Persists optional AI provider settings to ai_config.json beside the app.
"""
from __future__ import annotations

import json
import os
import sys

if getattr(sys, "frozen", False):
    _APP_DIR = os.path.dirname(sys.executable)
else:
    _APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_CONFIG_PATH = os.path.join(_APP_DIR, "ai_config.json")

PROVIDER_LOCAL  = "local_api"      # Local AI (LM Studio / Ollama / Local API)
PROVIDER_OPENAI = "openai_compat"  # OpenAI / Groq / Compatible API
PROVIDER_GEMINI = "gemini"         # Google Gemini API


class AIConfig:
    """Holds and persists optional AI provider configuration."""

    def __init__(self) -> None:
        self.provider_type: str = PROVIDER_LOCAL
        self.api_key: str = ""
        self.base_url: str = "http://127.0.0.1:5050"
        self.model: str = ""

    def to_dict(self) -> dict:
        return {
            "provider_type": self.provider_type,
            "api_key": self.api_key,
            "base_url": self.base_url,
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AIConfig":
        cfg = cls()
        cfg.provider_type = data.get("provider_type", PROVIDER_LOCAL)
        cfg.api_key = data.get("api_key", "")
        cfg.base_url = data.get("base_url", "http://127.0.0.1:5050")
        cfg.model = data.get("model", "")
        return cfg

    @classmethod
    def exists(cls) -> bool:
        return os.path.isfile(_CONFIG_PATH)

    def save(self) -> None:
        try:
            with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(), f, indent=2)
        except Exception as e:
            print(f"[AIConfig] Could not save config: {e}")

    @classmethod
    def load(cls) -> "AIConfig":
        try:
            if os.path.isfile(_CONFIG_PATH):
                with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                    return cls.from_dict(json.load(f))
        except Exception as e:
            print(f"[AIConfig] Could not load config: {e}")
        return cls()

    def is_configured(self) -> bool:
        if self.provider_type == PROVIDER_LOCAL:
            return bool(self.base_url.strip())
        if self.provider_type == PROVIDER_OPENAI:
            return bool(self.api_key.strip() and self.base_url.strip())
        if self.provider_type == PROVIDER_GEMINI:
            return bool(self.api_key.strip())
        return False

    def display_name(self) -> str:
        return {
            PROVIDER_LOCAL: "Local AI",
            PROVIDER_OPENAI: "OpenAI Compatible",
            PROVIDER_GEMINI: "Google Gemini",
        }.get(self.provider_type, self.provider_type)
