"""Application service coordinating storage, redaction, retrieval, and synthesis."""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from sqlmodel import Session, or_, select

from forge.config import ForgeConfig
from forge.db.engine import DatabaseManager, unpack_vector
from forge.db.models import (
    Artifact,
    Entity,
    EntityKind,
    EntityLinkStatus,
    EntityRelation,
    Memory,
    MemoryArtifact,
    MemoryEmbedding,
    MemoryEntity,
    MemoryLink,
    MemoryLinkType,
    MemoryStatus,
    MemoryType,
    Outcome,
    Review,
    SearchLog,
    Visibility,
)
from forge.ingest.git_ingest import GitIngestSummary, ingest_git_repo
from forge.ingest.markdown import _format_artifact_citation
from forge.ingest.normalize import (
    EvidenceSpec,
    ParsedMemoryDraft,
    compute_content_hash,
    normalize_memory_text,
)
from forge.providers.factory import (
    build_embedding_provider,
    build_llm_provider,
    build_reranker_provider,
)
from forge.retrieval.search import HybridRetriever, SearchFilters, SearchHit
from forge.security.redactor import SecretRedactor


@dataclass
class HydratedMemory:
    """A Memory paired with its Artifacts, Entity edges, and MemoryLinks."""

    memory: Memory
    artifacts: list[Artifact] = field(default_factory=list)
    entities: list[tuple[Entity, MemoryEntity]] = field(default_factory=list)
    links: list[MemoryLink] = field(default_factory=list)

    @property
    def superseded_by(self) -> list[str]:
        """Return memory IDs that supersede this memory."""
        return [
            link.source_id
            for link in self.links
            if link.target_id == self.memory.id
            and link.link_type == MemoryLinkType.SUPERSEDES.value
        ]

    def citation_strings(self) -> list[str]:
        """Human-readable source citations for this memory."""
        cites = [_format_artifact_citation(a) for a in self.artifacts]
        if not cites and self.memory.source_uri:
            cites.append(self.memory.source_uri)
        return cites


@dataclass
class AddMemoryResult:
    """Outcome of ingesting a memory into Forge."""

    hydrated: HydratedMemory
    redacted_counts: dict[str, int] = field(default_factory=dict)
    deduplicated: bool = False


@dataclass
class SkillSummary:
    """Aggregated skill/technology profile with evidence and weak-area metrics."""

    name: str
    kind: str
    memory_count: int
    failure_count: int
    solved_count: int
    projects: list[str]
    last_used_at: datetime | None
    evidence_citations: list[str]
    weakness_score: float


@dataclass
class AskResponse:
    """Evidence-grounded answer returned by `forge ask`."""

    question: str
    answer: str
    mode: str  # "no-llm" | "<provider>:<model>"
    citations: list[dict]
    hits: list[SearchHit]
    evidence_coverage_pct: float


@dataclass
class ReindexSummary:
    """Report from `forge reindex`."""

    model_name: str
    vector_dim: int
    total_memories: int
    reembedded_count: int
    skipped_cached: int
    fts_rebuilt: int


@dataclass
class ForgeStats:
    """Operational and coverage metrics for Forge."""

    total_memories: int
    approved_memories: int
    draft_memories: int
    total_artifacts: int
    total_entities: int
    memories_with_evidence: int
    evidence_coverage_pct: float
    projects_count: int
    skills_count: int
    active_embedding_model: str
    indexed_vectors: int
    search_count: int
    p50_latency_ms: float
    p95_latency_ms: float
    active_days: int


class MemoryService:
    """Facade owning all Forge database, retrieval, ingestion, and AI operations."""
    def __init__(self, config: ForgeConfig) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.db = DatabaseManager(config.resolved_db_path())
        self.redactor = SecretRedactor(
            enabled=config.redaction.enabled,
            allowlist=config.redaction.allowlist,
        )
        self.embedding_provider = build_embedding_provider(config)
        self.llm_provider = build_llm_provider(config)
        self.reranker_provider = build_reranker_provider(config)
        self.retriever = HybridRetriever(
            db=self.db,
            embedding_provider=self.embedding_provider,
            retrieval_config=config.retrieval,
            reranker=self.reranker_provider,
        )
    def _get_or_create_artifact(self, sess: Session, spec: EvidenceSpec) -> Artifact:
        return self.db.get_or_create_artifact(
            sess,
            kind=spec.kind,
            repo=spec.repo,
            sha=spec.sha,
            external_id=spec.external_id,
            uri=spec.uri,
            metadata_json=json.dumps(spec.metadata),
        )
    def _get_or_create_entity(self, sess: Session, kind: str, name: str) -> Entity:
        return self.db.get_or_create_entity(sess, kind, name)
