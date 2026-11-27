"""Shared pytest fixtures including a deterministic offline embedding provider."""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path

import pytest

from forge.config import ForgeConfig
from forge.services.memory_service import MemoryService


class DeterministicHashEmbedder:
    """Fast, offline 64-dim bag-of-trigrams/words embedding provider for tests."""

    provider_name = "test-hash"
    is_available = True

    def __init__(self, model_name: str = "test-hash-64", dim: int = 64) -> None:
        self.model_name = model_name
        self._dim = dim

    @property
    def dimension(self) -> int:
        return self._dim

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self._dim
        tokens = re.findall(r"[a-z0-9_]+", text.lower())
        if not tokens:
            vec[0] = 1.0
            return vec
        for tok in tokens:
            h = int.from_bytes(
                hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest(), "little"
            )
            vec[h % self._dim] += 1.0
            if len(tok) >= 4:
                for i in range(len(tok) - 2):
                    tri = tok[i : i + 3]
                    th = int.from_bytes(
                        hashlib.blake2b(tri.encode("utf-8"), digest_size=4).digest(), "little"
                    )
                    vec[th % self._dim] += 0.5
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return self._embed_one(query)


@pytest.fixture
def forge_config(tmp_path: Path) -> ForgeConfig:
    """Isolated ForgeConfig stored under pytest temporary directory."""
    home = tmp_path / ".forge"
    cfg = ForgeConfig(home_dir=home, db_path=home / "forge.db")
    cfg.embedding.provider = "none"
    cfg.ensure_dirs()
    return cfg


@pytest.fixture
def forge_service(forge_config: ForgeConfig) -> MemoryService:
    """MemoryService wired with real SQLite + FTS5 + sqlite-vec + DeterministicHashEmbedder."""
    svc = MemoryService(forge_config)
    svc.embedding_provider = DeterministicHashEmbedder()
    svc.retriever.embedding_provider = svc.embedding_provider
    return svc
