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
        timeout: float = 60.0,
    ) -> None:
        self.model_name = model_name
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        resp = httpx.post(
            f"{self.base_url}/api/chat",
            json={
                "model": self.model_name,
                "stream": False,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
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
