"""Pluggable AI provider interfaces for Forge."""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Protocol for text embedding providers."""

    provider_name: str
    model_name: str
    is_available: bool

    @property
    def dimension(self) -> int:
        """Vector dimensionality produced by this embedding model."""
        ...

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of memory texts."""
        ...

    def embed_query(self, query: str) -> list[float]:
        """Embed a single search query."""
        ...


@runtime_checkable
class LLMProvider(Protocol):
    """Protocol for optional LLM synthesis and extraction providers."""

    provider_name: str
    model_name: str
    is_cloud: bool
    is_available: bool

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        """Generate a response from system + user prompts."""
        ...


@runtime_checkable
class RerankerProvider(Protocol):
    """Protocol for optional second-stage search rerankers."""

    provider_name: str

    def rerank(self, query: str, documents: list[tuple[str, str]]) -> list[tuple[str, float]]:
        """Return `(memory_id, score)` pairs sorted descending by relevance."""
        ...
