"""Hybrid search (FTS5 + sqlite-vec/numpy + RRF + recency + importance)."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np
from sqlmodel import Session, select

from forge.config import RetrievalConfig
from forge.db.engine import DatabaseManager, pack_vector, unpack_vector
from forge.db.models import (
    Artifact,
    Entity,
    EntityLinkStatus,
    Memory,
    MemoryArtifact,
    MemoryEmbedding,
    MemoryEntity,
    MemoryStatus,
    SearchLog,
    Visibility,
)
from forge.providers.base import EmbeddingProvider, RerankerProvider

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+")
_RELATIVE_TIME_RE = re.compile(r"^\s*(\d+)\s*(min|h|d|w|mo|m|y)\s*$", re.IGNORECASE)
_ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def build_fts_query(raw_query: str) -> str:
    """Convert an arbitrary user query into a safe FTS5 MATCH expression."""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _FTS_TOKEN_RE.findall(raw_query):
        cleaned = match.strip(".-/")
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in seen:
            continue
        seen.add(low)
        escaped = cleaned.replace('"', '""')
        if len(cleaned) >= 3 and cleaned.isalnum():
            tokens.append(f'"{escaped}"*')
        else:
            tokens.append(f'"{escaped}"')
    return " OR ".join(tokens)


@dataclass
class SearchFilters:
    """Metadata and privacy filters applied to search queries."""

    project: str | None = None
    memory_type: str | None = None
    tech: str | None = None
    outcome: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    statuses: tuple[str, ...] = (MemoryStatus.APPROVED.value,)
    visibilities: tuple[str, ...] = (
        Visibility.SHAREABLE.value,
        Visibility.PRIVATE.value,
        Visibility.SENSITIVE.value,
    )
    require_evidence: bool = False


@dataclass
class ScoreBreakdown:
    """Detailed ranking contribution breakdown for `--explain`."""
    fts_rank: int | None = None
    vec_rank: int | None = None
    fts_score: float = 0.0
    vec_score: float = 0.0
    recency_score: float = 0.0
    importance_score: float = 0.0
    rerank_score: float | None = None
    final_score: float = 0.0


@dataclass
class SearchHit:
    """A single hydrated search result with linked artifacts and entities."""
    memory: Memory
    artifacts: list[Artifact] = field(default_factory=list)
    entities: list[tuple[Entity, MemoryEntity]] = field(default_factory=list)
    score: float = 0.0
    breakdown: ScoreBreakdown = field(default_factory=ScoreBreakdown)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class HybridRetriever:
    """Executes FTS5 + vector hybrid search with metadata filtering and logging."""
    def __init__(
        self,
        db: DatabaseManager,
        embedding_provider: EmbeddingProvider,
        retrieval_config: RetrievalConfig,
        reranker: RerankerProvider | None = None,
    ) -> None:
        self.db = db
        self.embedding_provider = embedding_provider
        self.config = retrieval_config
        self.reranker = reranker
