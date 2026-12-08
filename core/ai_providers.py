"""
AI Provider implementations for System Cleaner (stdlib-only, zero extra deps).

Supports three backends:
  - LocalAIAPIProvider   -> /v1/chat/completions (LM Studio / Ollama / Local API) with /api/chat fallback
  - OpenAICompatProvider -> OpenAI / Groq / Compatible API
  - GeminiProvider       -> Google Gemini REST API
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod

from core.ai_config import AIConfig, PROVIDER_GEMINI, PROVIDER_LOCAL, PROVIDER_OPENAI


class BaseAIProvider(ABC):
    """Abstract base for all AI providers."""

    @abstractmethod
    def chat(self, system_prompt: str, user_message: str) -> str:
        """Send a prompt and return the text response."""

    @abstractmethod
    def test_connection(self) -> tuple[bool, str]:
        """Return (success, message)."""


def _clean_base_url(url: str, fallback: str) -> str:
    cleaned = (url or fallback).strip().rstrip("/")
    if cleaned.endswith("/v1"):
        cleaned = cleaned[:-3]
    return cleaned


class LocalAIAPIProvider(BaseAIProvider):
    """Connects to any Local AI server (LM Studio, Ollama, or Local API)."""

    def __init__(self, base_url: str = "http://127.0.0.1:5050", model: str = "") -> None:
        self.base_url = _clean_base_url(base_url, "http://127.0.0.1:5050")
        self.model = (model or "local-model").strip()

    def _chat_openai_compat(self, system_prompt: str, user_message: str) -> str:
        payload = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "temperature": 0.2,
            "max_tokens": 2048,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]

    def _chat_legacy(self, system_prompt: str, user_message: str) -> str:
        combined = f"[SYSTEM CONTEXT]\n{system_prompt}\n\n[USER COMMAND]\n{user_message}"
        payload = json.dumps({"message": combined}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("response", "")

    def chat(self, system_prompt: str, user_message: str) -> str:
        try:
            return self._chat_openai_compat(system_prompt, user_message)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return self._chat_legacy(system_prompt, user_message)
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Local AI error {e.code}: {body}")
        except urllib.error.URLError as e:
            raise ConnectionError(f"Cannot reach Local AI at {self.base_url}: {e}")

    def test_connection(self) -> tuple[bool, str]:
        try:
            req = urllib.request.Request(f"{self.base_url}/v1/models")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    return True, f"Connected to Local AI at {self.base_url}"
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return False, f"Local AI returned HTTP {e.code}"
        except Exception:
            pass

        try:
            req = urllib.request.Request(f"{self.base_url}/api/status")
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("status") == "ok":
                    if data.get("controller_ready", False):
                        return True, f"Connected to Local AI at {self.base_url}"
                    return False, "Local AI server is running but not ready yet."
        except Exception as e:
            return False, f"Cannot connect to Local AI at {self.base_url}: {e}"
        return False, "Unexpected response from Local AI server."


class OpenAICompatProvider(BaseAIProvider):
    """Works with any OpenAI-compatible /v1/chat/completions endpoint."""

    DEFAULT_BASE_URL = "https://api.openai.com"

    def __init__(self, api_key: str, base_url: str = "", model: str = "gpt-4o-mini") -> None:
        self.api_key = api_key
        self.base_url = _clean_base_url(base_url, self.DEFAULT_BASE_URL)
        self.model = (model or "gpt-4o-mini").strip()

    def _post(self, messages: list[dict], timeout: int = 120) -> str:
        payload = json.dumps({
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": 2048,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"API error {e.code}: {body}")
        except urllib.error.URLError as e:
            raise ConnectionError(f"Cannot reach {self.base_url}: {e}")

    def chat(self, system_prompt: str, user_message: str) -> str:
        return self._post([
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ])

    def test_connection(self) -> tuple[bool, str]:
        try:
            self._post([{"role": "user", "content": "Reply with: OK"}], timeout=15)
            return True, f"Connected to {self.base_url} (model: {self.model})"
        except Exception as e:
            return False, str(e)


class GeminiProvider(BaseAIProvider):
    """Google Gemini via REST API (no extra SDK required)."""

    def __init__(self, api_key: str, model: str = "gemini-1.5-flash") -> None:
        self.api_key = api_key
        self.model = (model or "gemini-1.5-flash").strip()

    def _generate(self, text: str, timeout: int = 120) -> str:
        query = urllib.parse.urlencode({"key": self.api_key})
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(self.model)}:generateContent?{query}"
        )
        payload = json.dumps({
            "contents": [{"parts": [{"text": text}]}]
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Gemini error {e.code}: {body}")
        except urllib.error.URLError as e:
            raise ConnectionError(f"Cannot reach Gemini API: {e}")

    def chat(self, system_prompt: str, user_message: str) -> str:
        return self._generate(f"[SYSTEM]\n{system_prompt}\n\n[USER]\n{user_message}")

    def test_connection(self) -> tuple[bool, str]:
        try:
            self._generate("Reply with: OK", timeout=15)
            return True, f"Connected to Google Gemini (model: {self.model})"
        except Exception as e:
            return False, str(e)


def create_provider(config: AIConfig) -> BaseAIProvider:
    """Create the appropriate provider from an AIConfig instance."""
    if config.provider_type == PROVIDER_LOCAL:
        return LocalAIAPIProvider(base_url=config.base_url, model=config.model)
    if config.provider_type == PROVIDER_OPENAI:
        return OpenAICompatProvider(
            api_key=config.api_key,
            base_url=config.base_url,
            model=config.model,
        )
    if config.provider_type == PROVIDER_GEMINI:
        return GeminiProvider(
            api_key=config.api_key,
            model=config.model,
        )
    raise ValueError(f"Unknown provider type: {config.provider_type}")
