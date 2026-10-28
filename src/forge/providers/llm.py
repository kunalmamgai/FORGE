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
