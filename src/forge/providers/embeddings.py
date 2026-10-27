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


class FastEmbedProvider:
    """Local ONNX embedding provider powered by fastembed (lazy-loaded)."""

    provider_name = "fastembed"
    is_available = True

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5") -> None:
        self.model_name = model_name
        self._model = None
        self._dim: int | None = None

    def _ensure_model(self):
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    @property
    def dimension(self) -> int:
        if self._dim is None:
            probe = self.embed_query("dimension probe")
            self._dim = len(probe)
        return self._dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._ensure_model()
        vectors = [vec.tolist() for vec in model.embed(texts)]
        if vectors and self._dim is None:
            self._dim = len(vectors[0])
        return vectors

    def embed_query(self, query: str) -> list[float]:
        model = self._ensure_model()
        vecs = list(model.embed([query]))
        if not vecs:
            return []
        vec = vecs[0].tolist()
        if self._dim is None:
            self._dim = len(vec)
        return vec


class OllamaEmbeddingProvider:
    """Local Ollama HTTP embedding provider."""

    provider_name = "ollama"
    is_available = True

    def __init__(
        self,
        model_name: str = "nomic-embed-text",
        base_url: str = "http://127.0.0.1:11434",
        timeout: float = 30.0,
    ) -> None:
        self.model_name = model_name
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._dim: int | None = None

    @property
    def dimension(self) -> int:
        if self._dim is None:
            probe = self.embed_query("dimension probe")
            self._dim = len(probe)
        return self._dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        resp = httpx.post(
            f"{self.base_url}/api/embed",
            json={"model": self.model_name, "input": texts},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        embeddings = data.get("embeddings") or []
        if embeddings and self._dim is None:
            self._dim = len(embeddings[0])
        return [[float(x) for x in vec] for vec in embeddings]

    def embed_query(self, query: str) -> list[float]:
        vecs = self.embed_documents([query])
        return vecs[0] if vecs else []
