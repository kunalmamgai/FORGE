"""Pluggable embedding provider implementations."""

from __future__ import annotations

import os

import httpx


class NullEmbeddingProvider:
    """Explicit no-embedding adapter for pure FTS5/metadata operation."""

    provider_name = "none"
    model_name = "none"
    is_available = False

    @property
    def dimension(self) -> int:
        return 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return []

    def embed_query(self, query: str) -> list[float]:
        return []
