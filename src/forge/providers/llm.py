"""Pluggable LLM synthesis providers with explicit cloud-consent gating."""

from __future__ import annotations

import os

import httpx


class NoLLMProvider:
    """Default zero-LLM mode; Forge performs deterministic evidence synthesis."""

    provider_name = "none"
    model_name = "none"
    is_cloud = False
    is_available = False

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        raise RuntimeError("No LLM provider configured; deterministic synthesis mode active.")


class OllamaLLMProvider:
    """Local Ollama chat completion provider."""

    provider_name = "ollama"
    is_cloud = False
    is_available = True

    def __init__(
        self,
        model_name: str = "llama3.1",
        base_url: str = "http://127.0.0.1:11434",
        timeout: float = 120.0,
        think: bool = False,
    ) -> None:
        self.model_name = model_name
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.think = think
        self._include_think = True

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        payload: dict = {
            "model": self.model_name,
            "stream": False,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if self._include_think:
            payload["think"] = self.think

        resp = httpx.post(
            f"{self.base_url}/api/chat",
            json=payload,
            timeout=self.timeout,
        )
        # Older or non-thinking Ollama models return HTTP 400 if `think` is provided
        if (
            resp.status_code == 400
            and self._include_think
            and not self.think
            and "think" in resp.text.lower()
        ):
            self._include_think = False
            payload.pop("think", None)
            resp = httpx.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=self.timeout,
            )

        resp.raise_for_status()
        data = resp.json()
        return str(data.get("message", {}).get("content", "")).strip()


class _CloudConsentMixin:
    """Enforces explicit user opt-in before transmitting any text to hosted LLMs."""

    is_cloud = True

    def __init__(self, allow_cloud: bool, api_key_env: str) -> None:
        self.allow_cloud = allow_cloud
        self.api_key_env = api_key_env

    @property
    def is_available(self) -> bool:
        return bool(self.allow_cloud and os.environ.get(self.api_key_env))

    def _require_consent_and_key(self) -> str:
        if not self.allow_cloud:
            raise PermissionError(
                "Cloud LLM usage is disabled by privacy settings. "
                "Set `llm.allow_cloud_llm = true` in config.toml or FORGE_ALLOW_CLOUD_LLM=1."
            )
        api_key = os.environ.get(self.api_key_env)
        if not api_key:
            raise RuntimeError(f"Missing API key in environment variable '{self.api_key_env}'.")
        return api_key


class OpenAICompatibleLLMProvider(_CloudConsentMixin):
    """OpenAI-compatible cloud chat completion provider."""

    provider_name = "openai"

    def __init__(
        self,
        model_name: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1",
        api_key_env: str = "OPENAI_API_KEY",
        allow_cloud: bool = False,
        timeout: float = 60.0,
    ) -> None:
        super().__init__(allow_cloud=allow_cloud, api_key_env=api_key_env or "OPENAI_API_KEY")
        self.model_name = model_name
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        api_key = self._require_consent_and_key()
        resp = httpx.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": self.model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.2,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        choices = resp.json()["choices"]
        return str(choices[0]["message"]["content"]).strip()


class AnthropicLLMProvider(_CloudConsentMixin):
    """Anthropic Messages API cloud LLM provider."""

    provider_name = "anthropic"

    def __init__(
        self,
        model_name: str = "claude-3-5-haiku-latest",
        api_key_env: str = "ANTHROPIC_API_KEY",
        allow_cloud: bool = False,
        timeout: float = 60.0,
    ) -> None:
        super().__init__(allow_cloud=allow_cloud, api_key_env=api_key_env or "ANTHROPIC_API_KEY")
        self.model_name = model_name
        self.timeout = timeout

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        api_key = self._require_consent_and_key()
        resp = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": self.model_name,
                "max_tokens": 1024,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        parts = resp.json().get("content", [])
        return "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()


class GeminiLLMProvider(_CloudConsentMixin):
    """Google Gemini REST cloud LLM provider."""

    provider_name = "gemini"

    def __init__(
        self,
        model_name: str = "gemini-2.5-flash",
        api_key_env: str = "GEMINI_API_KEY",
        allow_cloud: bool = False,
        timeout: float = 60.0,
    ) -> None:
        super().__init__(allow_cloud=allow_cloud, api_key_env=api_key_env or "GEMINI_API_KEY")
        self.model_name = model_name
        self.timeout = timeout

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        api_key = self._require_consent_and_key()
        resp = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model_name}:generateContent",
            params={"key": api_key},
            json={
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"parts": [{"text": user_prompt}]}],
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        candidates = resp.json().get("candidates", [])
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(p.get("text", "") for p in parts).strip()
