"""Application service coordinating storage, redaction, retrieval, and synthesis."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import deque
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, or_, select

from forge.config import ForgeConfig, canonicalize_entity_name
from forge.db.engine import DatabaseManager, unpack_vector
from forge.db.models import (
    Artifact,
    ArtifactKind,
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
from forge.ingest.markdown import _format_artifact_citation, export_memories_markdown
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
from forge.services.repo_registry import RepoRegistry
from forge.services.staleness import StaleCheckService

_TITLE_TOKEN_RE = re.compile(r"[a-z0-9]+")


@dataclass
class HydratedMemory:
    """A Memory paired with its Artifacts, Entity edges, and MemoryLinks."""

    memory: Memory
    artifacts: list[Artifact] = field(default_factory=list)
    entities: list[tuple[Entity, MemoryEntity]] = field(default_factory=list)
    links: list[MemoryLink] = field(default_factory=list)
    stale_warnings: list[str] = field(default_factory=list)
    potential_duplicates: list[dict[str, Any]] = field(default_factory=list)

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


@dataclass
class MergeEntitiesResult:
    """Summary of merging two graph entities."""

    kind: str
    source_name: str
    target_name: str
    merged_links: int
    deduplicated_links: int
    reindexed_memories: int


@dataclass
class BackupSummary:
    """Result from `forge backup`."""

    sqlite_path: Path
    markdown_dir: Path
    memory_count: int
    exported_markdown_count: int
    size_bytes: int


@dataclass
class RepairIndexSummary:
    """Structured result from `MemoryService.repair_index()`."""

    duplicates_removed: int
    orphans_removed: int
    backfilled: int
    total_approved: int
    total_indexed: int
    dry_run: bool = False


@dataclass
class SearchActivityItem:
    """Hydrated search log entry with resolved returned memory summaries."""

    id: str
    query: str
    mode: str
    caller: str
    latency_ms: float
    result_count: int
    top_score: float | None
    top_result_has_evidence: bool
    created_at: datetime
    returned_memories: list[dict[str, str | None]] = field(default_factory=list)


@dataclass
class EntityListItem:
    """Graph entity with associated active memory count."""

    id: str
    kind: str
    name: str
    canonical_name: str
    aliases: list[str]
    memory_count: int


@dataclass
class BulkReviewResult:
    """Summary of bulk draft confirmation or rejection."""

    action: str
    processed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


_UNSET = object()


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
            entity_aliases=config.entities.aliases,
        )
        resolved_home = config.resolved_home()
        self.repo_registry = RepoRegistry(resolved_home)
        self.stale_checker = StaleCheckService(resolved_home)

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
        return self.db.get_or_create_entity(
            sess,
            kind,
            name,
            aliases=self.config.entities.aliases,
        )

    def add_memory(
        self,
        draft: ParsedMemoryDraft,
        *,
        status: str = MemoryStatus.APPROVED.value,
        entity_status: str = EntityLinkStatus.CONFIRMED.value,
        entity_source: str = "manual",
        deduplicate: bool = True,
    ) -> AddMemoryResult:
        """Redact, normalize, persist, link artifacts/entities, and index a Memory."""
        red_counts: dict[str, int] = {}

        def _redact_field(value: str | None) -> str | None:
            if value is None:
                return None
            res = self.redactor.redact(value)
            for k, v in res.redacted_counts.items():
                red_counts[k] = red_counts.get(k, 0) + v
            return res.text

        title = _redact_field(draft.title) or "Untitled memory"
        raw_content = _redact_field(draft.raw_content) or title
        summary = _redact_field(draft.summary)
        what_happened = _redact_field(draft.what_happened)
        fix = _redact_field(draft.fix)
        lesson = _redact_field(draft.lesson)

        normalized = normalize_memory_text(
            title=title,
            raw_content=raw_content,
            project=draft.project,
            summary=summary,
            what_happened=what_happened,
            fix=fix,
            lesson=lesson,
            tags=draft.tags,
            technologies=draft.technologies,
        )
        c_hash = compute_content_hash(normalized, draft.project)

        if deduplicate:
            with Session(self.db.engine) as sess:
                existing = None
                if draft.source_key:
                    existing = sess.exec(
                        select(Memory).where(
                            Memory.source_key == draft.source_key,
                            Memory.deleted_at.is_(None),
                        )
                    ).first()
                if existing is None:
                    existing = sess.exec(
                        select(Memory).where(
                            Memory.content_hash == c_hash,
                            Memory.status != MemoryStatus.ARCHIVED.value,
                            Memory.deleted_at.is_(None),
                        )
                    ).first()
                if existing is not None:
                    hydrated = self.get_memory(existing.id)
                    assert hydrated is not None
                    return AddMemoryResult(
                        hydrated=hydrated,
                        redacted_counts=red_counts,
                        deduplicated=True,
                    )

        occurred_at = draft.occurred_at or datetime.now(UTC)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=UTC)

        try:
            with self.db.session() as sess:
                mem = Memory(
                    type=draft.memory_type,
                    title=title,
                    project=draft.project.strip() if draft.project else None,
                    raw_content=raw_content,
                    normalized_text=normalized,
                    summary=summary,
                    what_happened=what_happened,
                    fix=fix,
                    lesson=lesson,
                    outcome=draft.outcome,
                    difficulty=draft.difficulty,
                    occurred_at=occurred_at,
                    source_type=draft.source_type,
                    source_uri=draft.source_uri,
                    source_key=draft.source_key,
                    content_hash=c_hash,
                    confidence=draft.confidence,
                    importance=draft.importance,
                    status=status,
                    visibility=draft.visibility,
                )
                mem.set_tags(draft.tags)
                sess.add(mem)
                sess.flush()

                self._sync_memory_relations(
                    sess,
                    mem=mem,
                    evidence=draft.evidence,
                    technologies=draft.technologies,
                    entity_status=entity_status,
                    entity_source=entity_source,
                    replace=False,
                )
                mem_id = mem.id
        except IntegrityError:
            if draft.source_key:
                with Session(self.db.engine) as sess:
                    existing = sess.exec(
                        select(Memory).where(
                            Memory.source_key == draft.source_key,
                            Memory.deleted_at.is_(None),
                        )
                    ).first()
                    if existing is not None:
                        hydrated = self.get_memory(existing.id)
                        assert hydrated is not None
                        return AddMemoryResult(
                            hydrated=hydrated,
                            redacted_counts=red_counts,
                            deduplicated=True,
                        )
            raise

        if status == MemoryStatus.APPROVED.value:
            self.db.sync_memory_fts(mem_id)
            self._embed_single_memory(mem_id, normalized, c_hash)
        else:
            self.db.delete_memory_fts(mem_id)
            self.db.delete_vec_embedding(mem_id)

        hydrated = self.get_memory(mem_id)
        assert hydrated is not None
        return AddMemoryResult(hydrated=hydrated, redacted_counts=red_counts, deduplicated=False)

    def _sync_memory_relations(
        self,
        sess: Session,
        *,
        mem: Memory,
        evidence: list[EvidenceSpec],
        technologies: list[str],
        entity_status: str,
        entity_source: str,
        replace: bool,
    ) -> None:
        """Link artifacts and project/technology entities for a Memory."""
        if replace:
            for old_art in sess.exec(
                select(MemoryArtifact).where(MemoryArtifact.memory_id == mem.id)
            ).all():
                sess.delete(old_art)
            for old_ent in sess.exec(
                select(MemoryEntity).where(MemoryEntity.memory_id == mem.id)
            ).all():
                sess.delete(old_ent)
            sess.flush()

        for spec in evidence:
            art = self._get_or_create_artifact(sess, spec)
            if sess.get(MemoryArtifact, (mem.id, art.id)) is None:
                sess.add(MemoryArtifact(memory_id=mem.id, artifact_id=art.id, role="evidence"))

        if mem.project:
            proj_ent = self._get_or_create_entity(sess, EntityKind.PROJECT.value, mem.project)
            if (
                sess.get(
                    MemoryEntity,
                    (mem.id, proj_ent.id, EntityRelation.CONTRIBUTED_TO.value),
                )
                is None
            ):
                sess.add(
                    MemoryEntity(
                        memory_id=mem.id,
                        entity_id=proj_ent.id,
                        relation=EntityRelation.CONTRIBUTED_TO.value,
                        status=entity_status,
                        source=entity_source,
                    )
                )

        tech_relation = (
            EntityRelation.FIXED.value
            if mem.type == MemoryType.BUG.value
            else EntityRelation.USED.value
        )
        for tech in technologies:
            cleaned = tech.strip()
            if not cleaned:
                continue
            t_ent = self._get_or_create_entity(sess, EntityKind.TECHNOLOGY.value, cleaned)
            if sess.get(MemoryEntity, (mem.id, t_ent.id, tech_relation)) is None:
                sess.add(
                    MemoryEntity(
                        memory_id=mem.id,
                        entity_id=t_ent.id,
                        relation=tech_relation,
                        status=entity_status,
                        source=entity_source,
                    )
                )

    def update_memory(
        self,
        memory_id: str,
        draft: ParsedMemoryDraft,
        *,
        entity_source: str = "manual",
    ) -> AddMemoryResult:
        """Redact, update an existing Memory, and conditionally refresh indexes."""
        red_counts: dict[str, int] = {}

        def _redact_field(value: str | None) -> str | None:
            if value is None:
                return None
            res = self.redactor.redact(value)
            for k, v in res.redacted_counts.items():
                red_counts[k] = red_counts.get(k, 0) + v
            return res.text

        title = _redact_field(draft.title) or "Untitled memory"
        raw_content = _redact_field(draft.raw_content) or title
        summary = _redact_field(draft.summary)
        what_happened = _redact_field(draft.what_happened)
        fix = _redact_field(draft.fix)
        lesson = _redact_field(draft.lesson)

        normalized = normalize_memory_text(
            title=title,
            raw_content=raw_content,
            project=draft.project,
            summary=summary,
            what_happened=what_happened,
            fix=fix,
            lesson=lesson,
            tags=draft.tags,
            technologies=draft.technologies,
        )
        c_hash = compute_content_hash(normalized, draft.project)

        with self.db.session() as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None or mem.deleted_at is not None:
                raise KeyError(f"Memory '{memory_id}' not found.")

            old_hash = mem.content_hash
            missing_embedding = mem.embedding_id is None

            mem.type = draft.memory_type
            mem.title = title
            mem.project = draft.project.strip() if draft.project else None
            mem.raw_content = raw_content
            mem.normalized_text = normalized
            mem.summary = summary
            mem.what_happened = what_happened
            mem.fix = fix
            mem.lesson = lesson
            mem.outcome = draft.outcome
            mem.difficulty = draft.difficulty
            if draft.occurred_at is not None:
                occ = draft.occurred_at
                mem.occurred_at = occ if occ.tzinfo else occ.replace(tzinfo=UTC)
            mem.visibility = draft.visibility
            mem.content_hash = c_hash
            mem.updated_at = datetime.now(UTC)
            mem.set_tags(draft.tags)
            if old_hash != c_hash:
                mem.embedding_id = None
            sess.add(mem)
            sess.flush()

            entity_status = (
                EntityLinkStatus.PROPOSED.value
                if mem.status == MemoryStatus.DRAFT.value
                else EntityLinkStatus.CONFIRMED.value
            )
            self._sync_memory_relations(
                sess,
                mem=mem,
                evidence=draft.evidence,
                technologies=draft.technologies,
                entity_status=entity_status,
                entity_source=entity_source,
                replace=True,
            )
            mem_status = mem.status

        if mem_status == MemoryStatus.APPROVED.value:
            self.db.sync_memory_fts(memory_id)
            if old_hash != c_hash or missing_embedding:
                self._embed_single_memory(memory_id, normalized, c_hash)
        else:
            self.db.delete_memory_fts(memory_id)
            self.db.delete_vec_embedding(memory_id)

        hydrated = self.get_memory(memory_id)
        assert hydrated is not None
        return AddMemoryResult(hydrated=hydrated, redacted_counts=red_counts, deduplicated=False)

    def patch_memory(
        self,
        memory_id: str,
        *,
        title: Any = _UNSET,
        raw_content: Any = _UNSET,
        memory_type: Any = _UNSET,
        project: Any = _UNSET,
        summary: Any = _UNSET,
        what_happened: Any = _UNSET,
        fix: Any = _UNSET,
        lesson: Any = _UNSET,
        outcome: Any = _UNSET,
        difficulty: Any = _UNSET,
        visibility: Any = _UNSET,
        tags: Any = _UNSET,
        technologies: Any = _UNSET,
        evidence: Any = _UNSET,
        entity_source: str = "manual",
    ) -> AddMemoryResult:
        """Apply partial edits to a Memory, redact, and sync indexes when approved."""
        red_counts: dict[str, int] = {}

        def _redact_field(value: str | None) -> str | None:
            if value is None:
                return None
            res = self.redactor.redact(value)
            for k, v in res.redacted_counts.items():
                red_counts[k] = red_counts.get(k, 0) + v
            return res.text

        if memory_type is not _UNSET and memory_type not in {t.value for t in MemoryType}:
            raise ValueError(f"Invalid memory type '{memory_type}'.")
        if outcome is not _UNSET and outcome not in {o.value for o in Outcome}:
            raise ValueError(f"Invalid outcome '{outcome}'.")
        if visibility is not _UNSET and visibility not in {v.value for v in Visibility}:
            raise ValueError(f"Invalid visibility '{visibility}'.")

        with self.db.session() as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None or mem.deleted_at is not None:
                raise KeyError(f"Memory '{memory_id}' not found.")

            old_hash = mem.content_hash
            missing_embedding = mem.embedding_id is None
            entity_status = (
                EntityLinkStatus.PROPOSED.value
                if mem.status == MemoryStatus.DRAFT.value
                else EntityLinkStatus.CONFIRMED.value
            )

            if title is not _UNSET:
                cleaned_title = _redact_field(str(title).strip()) if title is not None else ""
                if not cleaned_title:
                    raise ValueError("Title cannot be empty.")
                mem.title = cleaned_title
            if raw_content is not _UNSET:
                cleaned_raw = (
                    _redact_field(str(raw_content).strip()) if raw_content is not None else ""
                )
                mem.raw_content = cleaned_raw or mem.title
            if memory_type is not _UNSET and memory_type is not None:
                mem.type = str(memory_type)
            if project is not _UNSET:
                mem.project = project.strip() or None if isinstance(project, str) else None
            if summary is not _UNSET:
                mem.summary = _redact_field(summary)
            if what_happened is not _UNSET:
                mem.what_happened = _redact_field(what_happened)
            if fix is not _UNSET:
                mem.fix = _redact_field(fix)
            if lesson is not _UNSET:
                mem.lesson = _redact_field(lesson)
            if outcome is not _UNSET and outcome is not None:
                mem.outcome = str(outcome)
            if difficulty is not _UNSET:
                mem.difficulty = difficulty
            if visibility is not _UNSET and visibility is not None:
                mem.visibility = str(visibility)
            if tags is not _UNSET:
                mem.set_tags(list(tags or []))

            if project is not _UNSET:
                proj_links = list(
                    sess.exec(
                        select(MemoryEntity)
                        .join(Entity, Entity.id == MemoryEntity.entity_id)
                        .where(
                            MemoryEntity.memory_id == mem.id,
                            Entity.kind == EntityKind.PROJECT.value,
                            MemoryEntity.relation == EntityRelation.CONTRIBUTED_TO.value,
                        )
                    ).all()
                )
                for old_proj_link in proj_links:
                    sess.delete(old_proj_link)
                sess.flush()
                if mem.project:
                    proj_ent = self._get_or_create_entity(
                        sess, EntityKind.PROJECT.value, mem.project
                    )
                    if (
                        sess.get(
                            MemoryEntity,
                            (mem.id, proj_ent.id, EntityRelation.CONTRIBUTED_TO.value),
                        )
                        is None
                    ):
                        sess.add(
                            MemoryEntity(
                                memory_id=mem.id,
                                entity_id=proj_ent.id,
                                relation=EntityRelation.CONTRIBUTED_TO.value,
                                status=entity_status,
                                source=entity_source,
                            )
                        )

            if evidence is not _UNSET:
                for old_art in sess.exec(
                    select(MemoryArtifact).where(MemoryArtifact.memory_id == mem.id)
                ).all():
                    sess.delete(old_art)
                sess.flush()
                for spec in evidence or []:
                    art = self._get_or_create_artifact(sess, spec)
                    if sess.get(MemoryArtifact, (mem.id, art.id)) is None:
                        sess.add(
                            MemoryArtifact(memory_id=mem.id, artifact_id=art.id, role="evidence")
                        )

            if technologies is not _UNSET:
                tech_links = list(
                    sess.exec(
                        select(MemoryEntity)
                        .join(Entity, Entity.id == MemoryEntity.entity_id)
                        .where(
                            MemoryEntity.memory_id == mem.id,
                            Entity.kind == EntityKind.TECHNOLOGY.value,
                        )
                    ).all()
                )
                for old_t in tech_links:
                    sess.delete(old_t)
                sess.flush()
                tech_relation = (
                    EntityRelation.FIXED.value
                    if mem.type == MemoryType.BUG.value
                    else EntityRelation.USED.value
                )
                for tech in technologies or []:
                    cleaned = str(tech).strip()
                    if not cleaned:
                        continue
                    t_ent = self._get_or_create_entity(sess, EntityKind.TECHNOLOGY.value, cleaned)
                    if sess.get(MemoryEntity, (mem.id, t_ent.id, tech_relation)) is None:
                        sess.add(
                            MemoryEntity(
                                memory_id=mem.id,
                                entity_id=t_ent.id,
                                relation=tech_relation,
                                status=entity_status,
                                source=entity_source,
                            )
                        )
                tech_names = [str(t).strip() for t in (technologies or []) if str(t).strip()]
            else:
                tech_names = list(
                    sess.exec(
                        select(Entity.name)
                        .join(MemoryEntity, MemoryEntity.entity_id == Entity.id)
                        .where(
                            MemoryEntity.memory_id == mem.id,
                            Entity.kind == EntityKind.TECHNOLOGY.value,
                        )
                    ).all()
                )

            normalized = normalize_memory_text(
                title=mem.title,
                raw_content=mem.raw_content,
                project=mem.project,
                summary=mem.summary,
                what_happened=mem.what_happened,
                fix=mem.fix,
                lesson=mem.lesson,
                tags=mem.tags,
                technologies=tech_names,
            )
            c_hash = compute_content_hash(normalized, mem.project)
            mem.normalized_text = normalized
            mem.content_hash = c_hash
            mem.updated_at = datetime.now(UTC)
            if old_hash != c_hash or mem.status != MemoryStatus.APPROVED.value:
                mem.embedding_id = None
            sess.add(mem)
            mem_status = mem.status

        # Only sync FTS5 and memories_vec after ORM commit, and never embed drafts.
        if mem_status == MemoryStatus.APPROVED.value:
            self.db.sync_memory_fts(memory_id)
            if old_hash != c_hash or missing_embedding:
                self._embed_single_memory(memory_id, normalized, c_hash)
        else:
            self.db.delete_memory_fts(memory_id)
            self.db.delete_vec_embedding(memory_id)

        hydrated = self.get_memory(memory_id)
        assert hydrated is not None
        return AddMemoryResult(hydrated=hydrated, redacted_counts=red_counts, deduplicated=False)

    def delete_memory(self, memory_id: str, *, hard: bool = False) -> None:
        """Soft-delete (default) or permanently hard-delete a Memory and its indexes."""
        with self.db.session() as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None or (not hard and mem.deleted_at is not None):
                raise KeyError(f"Memory '{memory_id}' not found.")
            if hard:
                mem.embedding_id = None
                sess.add(mem)
                sess.flush()
                sess.delete(mem)
            else:
                now = datetime.now(UTC)
                mem.deleted_at = now
                mem.status = MemoryStatus.ARCHIVED.value
                mem.embedding_id = None
                mem.updated_at = now
                sess.add(mem)
                sess.flush()
                for emb in sess.exec(
                    select(MemoryEmbedding).where(MemoryEmbedding.memory_id == memory_id)
                ).all():
                    sess.delete(emb)

        self.db.delete_memory_fts(memory_id)
        self.db.delete_vec_embedding(memory_id)

    def link_memories(
        self,
        source_id: str,
        target_id: str,
        link_type: str = MemoryLinkType.RELATES_TO.value,
        *,
        note: str | None = None,
    ) -> MemoryLink:
        """Create a directed MemoryLink (`supersedes`, `relates_to`, `caused_by`)."""
        valid_types = {t.value for t in MemoryLinkType}
        if link_type not in valid_types:
            raise ValueError(
                f"Invalid link type '{link_type}'. Choose from: {', '.join(sorted(valid_types))}."
            )
        if source_id == target_id:
            raise ValueError("Cannot link a memory to itself.")

        with self.db.session() as sess:
            src = sess.get(Memory, source_id)
            tgt = sess.get(Memory, target_id)
            if src is None or src.deleted_at is not None:
                raise KeyError(f"Source memory '{source_id}' not found.")
            if tgt is None or tgt.deleted_at is not None:
                raise KeyError(f"Target memory '{target_id}' not found.")

            if link_type == MemoryLinkType.SUPERSEDES.value:
                queue = deque([target_id])
                visited = {target_id}
                while queue:
                    curr = queue.popleft()
                    if curr == source_id:
                        raise ValueError(
                            f"Cannot create supersedes link '{source_id}' -> '{target_id}': "
                            "would create a transitive supersedes cycle."
                        )
                    next_targets = sess.exec(
                        select(MemoryLink.target_id).where(
                            MemoryLink.source_id == curr,
                            MemoryLink.link_type == MemoryLinkType.SUPERSEDES.value,
                        )
                    ).all()
                    for nxt in next_targets:
                        if nxt not in visited:
                            visited.add(nxt)
                            queue.append(nxt)

            existing = sess.get(MemoryLink, (source_id, target_id, link_type))
            if existing is not None:
                if note is not None:
                    existing.note = note
                    sess.add(existing)
                sess.flush()
                sess.refresh(existing)
                return existing

            link = MemoryLink(
                source_id=source_id,
                target_id=target_id,
                link_type=link_type,
                note=note,
            )
            sess.add(link)
            sess.flush()
            sess.refresh(link)
            return link

    def unlink_memories(
        self,
        source_id: str,
        target_id: str,
        link_type: str,
    ) -> None:
        """Delete an existing directed MemoryLink."""
        with self.db.session() as sess:
            link = sess.get(MemoryLink, (source_id, target_id, link_type))
            if link is None:
                raise KeyError(f"Link '{source_id}' -[{link_type}]-> '{target_id}' not found.")
            sess.delete(link)

    def _embed_single_memory(self, memory_id: str, normalized_text: str, text_hash: str) -> bool:
        if not self.embedding_provider.is_available:
            return False
        try:
            vectors = self.embedding_provider.embed_documents([normalized_text])
            if not vectors or not vectors[0]:
                return False
            vec = vectors[0]
        except Exception:
            if self.config.embedding.fallback_to_fts_on_error:
                return False
            raise

        self.db.save_embeddings_batch(
            [(memory_id, text_hash, vec)],
            model_name=self.embedding_provider.model_name,
            embedding_version=self.config.embedding.version,
            chunking_strategy=self.config.embedding.chunking_strategy,
        )
        return True

    def ingest_git(
        self,
        repo_path: Path,
        *,
        project: str | None = None,
        limit: int | None = None,
        since: str | None = None,
        include_all: bool = False,
        visibility: str = Visibility.SHAREABLE.value,
    ) -> GitIngestSummary:
        """Ingest local git commits into Forge."""
        return ingest_git_repo(
            db=self.db,
            redactor=self.redactor,
            git_config=self.config.git,
            embedding_provider=self.embedding_provider,
            repo_path=repo_path,
            project=project,
            limit=limit,
            since=since,
            include_all=include_all,
            visibility=visibility,
            embedding_version=self.config.embedding.version,
            chunking_strategy=self.config.embedding.chunking_strategy,
            entity_aliases=self.config.entities.aliases,
        )

    def get_memory(
        self,
        memory_id: str,
        *,
        allowed_visibilities: tuple[str, ...] | None = None,
        allowed_statuses: tuple[str, ...] | None = None,
        include_proposed_entities: bool = True,
        include_deleted: bool = False,
    ) -> HydratedMemory | None:
        """Retrieve a single Memory with its Artifacts, Entity links, and MemoryLinks."""
        with Session(self.db.engine) as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None:
                return None
            if not include_deleted and mem.deleted_at is not None:
                return None
            if allowed_visibilities is not None and mem.visibility not in allowed_visibilities:
                return None
            if allowed_statuses is not None and mem.status not in allowed_statuses:
                return None

            arts = list(
                sess.exec(
                    select(Artifact)
                    .join(MemoryArtifact, MemoryArtifact.artifact_id == Artifact.id)
                    .where(MemoryArtifact.memory_id == memory_id)
                ).all()
            )
            ent_stmt = (
                select(Entity, MemoryEntity)
                .join(MemoryEntity, MemoryEntity.entity_id == Entity.id)
                .where(MemoryEntity.memory_id == memory_id)
            )
            if not include_proposed_entities:
                ent_stmt = ent_stmt.where(MemoryEntity.status == EntityLinkStatus.CONFIRMED.value)
            ents = list(sess.exec(ent_stmt).all())

            raw_links = list(
                sess.exec(
                    select(MemoryLink).where(
                        or_(
                            MemoryLink.source_id == memory_id,
                            MemoryLink.target_id == memory_id,
                        )
                    )
                ).all()
            )
            peer_ids = {
                lk.target_id if lk.source_id == memory_id else lk.source_id for lk in raw_links
            }
            active_peers: set[str] = set()
            if peer_ids:
                active_peers = set(
                    sess.exec(
                        select(Memory.id).where(
                            Memory.id.in_(list(peer_ids)),
                            Memory.deleted_at.is_(None),
                            Memory.status == MemoryStatus.APPROVED.value,
                        )
                    ).all()
                )
            links = [
                lk
                for lk in raw_links
                if (lk.target_id if lk.source_id == memory_id else lk.source_id) in active_peers
            ]

        hydrated = HydratedMemory(memory=mem, artifacts=arts, entities=ents, links=links)
        hydrated.stale_warnings = self.stale_checker.check_memory(mem, arts).warnings
        return hydrated

    def find_potential_duplicates(
        self,
        target: HydratedMemory,
        *,
        similarity_threshold: float | None = None,
        title_overlap_threshold: float = 0.75,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Detect likely duplicate approved or draft memories using vectors + heuristics."""
        sim_thresh = (
            float(similarity_threshold)
            if similarity_threshold is not None
            else float(self.config.retrieval.duplicate_similarity_threshold)
        )
        target_mem = target.memory
        target_tokens = set(_TITLE_TOKEN_RE.findall(target_mem.title.lower()))
        target_commit_shas = {
            a.sha.lower()
            for a in target.artifacts
            if a.kind == ArtifactKind.COMMIT.value and a.sha
        }

        with Session(self.db.engine) as sess:
            candidates = list(
                sess.exec(
                    select(Memory).where(
                        Memory.deleted_at.is_(None),
                        Memory.status.in_([MemoryStatus.APPROVED.value, MemoryStatus.DRAFT.value]),
                        Memory.id != target_mem.id,
                    )
                ).all()
            )
            if not candidates:
                return []

            cand_ids = {c.id for c in candidates}
            sha_by_mid: dict[str, set[str]] = {}
            if target_commit_shas:
                commit_rows = sess.exec(
                    select(MemoryArtifact.memory_id, Artifact.sha)
                    .join(Artifact, Artifact.id == MemoryArtifact.artifact_id)
                    .where(
                        MemoryArtifact.memory_id.in_(list(cand_ids)),
                        Artifact.kind == ArtifactKind.COMMIT.value,
                        Artifact.sha.is_not(None),
                    )
                ).all()
                for mid, sha in commit_rows:
                    if sha:
                        sha_by_mid.setdefault(mid, set()).add(sha.lower())

            emb_rows = list(
                sess.exec(
                    select(MemoryEmbedding).where(
                        MemoryEmbedding.memory_id.in_(list(cand_ids | {target_mem.id}))
                    )
                ).all()
            )

        vec_by_mid: dict[str, np.ndarray] = {}
        for row in emb_rows:
            arr = np.asarray(unpack_vector(row.vector_blob), dtype=np.float32)
            if arr.size:
                vec_by_mid[row.memory_id] = arr

        if self.embedding_provider.is_available:
            to_embed_ids: list[str] = []
            to_embed_texts: list[str] = []
            if target_mem.id not in vec_by_mid:
                to_embed_ids.append(target_mem.id)
                to_embed_texts.append(target_mem.normalized_text)
            for cand in candidates:
                if cand.id not in vec_by_mid and len(to_embed_ids) < 25:
                    to_embed_ids.append(cand.id)
                    to_embed_texts.append(cand.normalized_text)
            if to_embed_texts:
                try:
                    embs = self.embedding_provider.embed_documents(to_embed_texts)
                    for mid, raw_v in zip(to_embed_ids, embs, strict=True):
                        arr = np.asarray(raw_v, dtype=np.float32)
                        if arr.size:
                            vec_by_mid[mid] = arr
                except Exception:
                    if not self.config.embedding.fallback_to_fts_on_error:
                        raise

        target_vec = vec_by_mid.get(target_mem.id)
        target_norm = float(np.linalg.norm(target_vec)) if target_vec is not None else 0.0

        matches: list[dict[str, Any]] = []
        for cand in candidates:
            reasons: list[str] = []
            best_score = 0.0

            if (
                target_commit_shas
                and cand.type == target_mem.type
                and (target_commit_shas & sha_by_mid.get(cand.id, set()))
            ):
                reasons.append("identical commit SHA & type")
                best_score = max(best_score, 1.0)

            if target_tokens:
                cand_tokens = set(_TITLE_TOKEN_RE.findall(cand.title.lower()))
                if cand_tokens:
                    union = target_tokens | cand_tokens
                    jaccard = len(target_tokens & cand_tokens) / len(union)
                    if jaccard >= title_overlap_threshold:
                        reasons.append(f"title overlap ({jaccard:.0%})")
                        best_score = max(best_score, jaccard)

            if target_vec is not None and target_norm > 0.0 and cand.id in vec_by_mid:
                cand_vec = vec_by_mid[cand.id]
                cand_norm = float(np.linalg.norm(cand_vec))
                if cand_vec.shape == target_vec.shape and cand_norm > 0.0:
                    cos = float(np.dot(target_vec, cand_vec) / (target_norm * cand_norm))
                    if cos >= sim_thresh:
                        reasons.append(f"vector similarity ({cos:.2f})")
                        best_score = max(best_score, cos)

            if reasons:
                matches.append(
                    {
                        "id": cand.id,
                        "title": cand.title,
                        "status": cand.status,
                        "similarity": round(best_score, 4),
                        "reason": "; ".join(reasons),
                    }
                )

        matches.sort(key=lambda m: (-float(m["similarity"]), 0 if m["status"] == "approved" else 1))
        return matches[:limit]

    def list_drafts(self, *, include_duplicates: bool = True) -> list[HydratedMemory]:
        """Return all active memories in `draft` status or with proposed entity edges."""
        with Session(self.db.engine) as sess:
            draft_ids = set(
                sess.exec(
                    select(Memory.id).where(
                        Memory.status == MemoryStatus.DRAFT.value,
                        Memory.deleted_at.is_(None),
                    )
                ).all()
            )
            proposed_ids = set(
                sess.exec(
                    select(MemoryEntity.memory_id)
                    .join(Memory, Memory.id == MemoryEntity.memory_id)
                    .where(
                        MemoryEntity.status == EntityLinkStatus.PROPOSED.value,
                        Memory.deleted_at.is_(None),
                        Memory.status != MemoryStatus.ARCHIVED.value,
                    )
                ).all()
            )
        results: list[HydratedMemory] = []
        for mid in sorted(draft_ids | proposed_ids):
            item = self.get_memory(mid)
            if item is not None:
                if include_duplicates:
                    item.potential_duplicates = self.find_potential_duplicates(item)
                results.append(item)
        return results

    def bulk_review_drafts(
        self,
        memory_ids: list[str],
        *,
        action: str,
        confirm_entities: bool = True,
    ) -> BulkReviewResult:
        """Approve or reject multiple pending drafts in one ORM transaction + batch index sync."""
        norm_action = (action or "").strip().lower()
        if norm_action not in {"approve", "reject"}:
            raise ValueError("Bulk review action must be 'approve' or 'reject'.")

        ordered_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in memory_ids:
            cleaned = str(raw_id or "").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered_ids.append(cleaned)

        processed: list[str] = []
        skipped: list[str] = []
        approved_payloads: list[tuple[str, str, str]] = []
        now = datetime.now(UTC)

        with self.db.session() as sess:
            for mid in ordered_ids:
                mem = sess.get(Memory, mid)
                if (
                    mem is None
                    or mem.deleted_at is not None
                    or mem.status != MemoryStatus.DRAFT.value
                ):
                    skipped.append(mid)
                    continue

                if norm_action == "approve":
                    mem.status = MemoryStatus.APPROVED.value
                    mem.updated_at = now
                    sess.add(mem)
                    if confirm_entities:
                        links = sess.exec(
                            select(MemoryEntity).where(
                                MemoryEntity.memory_id == mid,
                                MemoryEntity.status == EntityLinkStatus.PROPOSED.value,
                            )
                        ).all()
                        for link in links:
                            link.status = EntityLinkStatus.CONFIRMED.value
                            sess.add(link)
                    approved_payloads.append((mid, mem.content_hash, mem.normalized_text))
                else:
                    mem.status = MemoryStatus.ARCHIVED.value
                    mem.embedding_id = None
                    mem.updated_at = now
                    sess.add(mem)
                    sess.flush()
                    for emb in sess.exec(
                        select(MemoryEmbedding).where(MemoryEmbedding.memory_id == mid)
                    ).all():
                        sess.delete(emb)
                    links = sess.exec(
                        select(MemoryEntity).where(
                            MemoryEntity.memory_id == mid,
                            MemoryEntity.status == EntityLinkStatus.PROPOSED.value,
                        )
                    ).all()
                    for link in links:
                        link.status = EntityLinkStatus.REJECTED.value
                        sess.add(link)
                processed.append(mid)

        # Post-commit FTS5 and sqlite-vec synchronization outside ORM write session.
        if norm_action == "approve" and processed:
            for mid, _c_hash, _norm in approved_payloads:
                self.db.sync_memory_fts(mid)
            if self.embedding_provider.is_available:
                try:
                    texts = [norm for _mid, _c_hash, norm in approved_payloads]
                    vectors = self.embedding_provider.embed_documents(texts)
                    if vectors and len(vectors) == len(approved_payloads):
                        batch = [
                            (mid, c_hash, vec)
                            for (mid, c_hash, _norm), vec in zip(
                                approved_payloads, vectors, strict=True
                            )
                        ]
                        self.db.save_embeddings_batch(
                            batch,
                            model_name=self.embedding_provider.model_name,
                            embedding_version=self.config.embedding.version,
                            chunking_strategy=self.config.embedding.chunking_strategy,
                        )
                except Exception:
                    if not self.config.embedding.fallback_to_fts_on_error:
                        raise
        elif norm_action == "reject" and processed:
            for mid in processed:
                self.db.delete_memory_fts(mid)
            self.db.delete_vec_embeddings_batch(processed)

        return BulkReviewResult(action=norm_action, processed=processed, skipped=skipped)

    def confirm_draft(self, memory_id: str, *, confirm_entities: bool = True) -> HydratedMemory:
        """Approve a draft memory and optionally confirm its proposed entity links."""
        with self.db.session() as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None or mem.deleted_at is not None:
                raise KeyError(f"Memory '{memory_id}' not found.")
            mem.status = MemoryStatus.APPROVED.value
            mem.updated_at = datetime.now(UTC)
            sess.add(mem)
            if confirm_entities:
                links = sess.exec(
                    select(MemoryEntity).where(
                        MemoryEntity.memory_id == memory_id,
                        MemoryEntity.status == EntityLinkStatus.PROPOSED.value,
                    )
                ).all()
                for link in links:
                    link.status = EntityLinkStatus.CONFIRMED.value
                    sess.add(link)
            norm = mem.normalized_text
            c_hash = mem.content_hash

        self.db.sync_memory_fts(memory_id)
        self._embed_single_memory(memory_id, norm, c_hash)
        hydrated = self.get_memory(memory_id)
        assert hydrated is not None
        return hydrated

    def reject_draft(self, memory_id: str) -> None:
        """Archive a draft memory and reject any proposed entity edges."""
        with self.db.session() as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None or mem.deleted_at is not None:
                raise KeyError(f"Memory '{memory_id}' not found.")
            mem.status = MemoryStatus.ARCHIVED.value
            mem.embedding_id = None
            mem.updated_at = datetime.now(UTC)
            sess.add(mem)
            sess.flush()
            for emb in sess.exec(
                select(MemoryEmbedding).where(MemoryEmbedding.memory_id == memory_id)
            ).all():
                sess.delete(emb)
            links = sess.exec(
                select(MemoryEntity).where(
                    MemoryEntity.memory_id == memory_id,
                    MemoryEntity.status == EntityLinkStatus.PROPOSED.value,
                )
            ).all()
            for link in links:
                link.status = EntityLinkStatus.REJECTED.value
                sess.add(link)
        self.db.delete_memory_fts(memory_id)
        self.db.delete_vec_embedding(memory_id)

    def record_review(self, memory_id: str, recall_score: int) -> Review:
        """Record a spaced-repetition review event using SM-2-style interval scaling."""
        score = max(1, min(5, recall_score))
        with self.db.session() as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None:
                raise KeyError(f"Memory '{memory_id}' not found.")
            prev = sess.exec(
                select(Review)
                .where(Review.memory_id == memory_id)
                .order_by(Review.reviewed_at.desc())
            ).first()
            if score < 3:
                next_interval = 1
            elif prev is None:
                next_interval = 3
            else:
                next_interval = max(2, int(round(prev.interval_days * (1.3 + 0.3 * (score - 3)))))
            now = datetime.now(UTC)
            review = Review(
                memory_id=memory_id,
                reviewed_at=now,
                recall_score=score,
                interval_days=next_interval,
                next_review_at=now + timedelta(days=next_interval),
            )
            sess.add(review)
            sess.flush()
            return review

    def _attach_stale_to_hits(self, hits: list[SearchHit]) -> list[SearchHit]:
        for hit in hits:
            hit.stale_warnings = self.stale_checker.check_memory(hit.memory, hit.artifacts).warnings
        return hits

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: SearchFilters | None = None,
        mode: str = "hybrid",
        caller: str = "unknown",
    ) -> list[SearchHit]:
        """Run hybrid retrieval."""
        hits = self.retriever.search(query, limit=limit, filters=filters, mode=mode, caller=caller)
        return self._attach_stale_to_hits(hits)

    def acknowledge_stale_memory(self, memory_id: str) -> str:
        """Record a 'Still Valid' baseline timestamp clearing `modified` warnings."""
        if self.get_memory(memory_id) is None:
            raise KeyError(f"Memory '{memory_id}' not found.")
        return self.stale_checker.acknowledge_memory(memory_id)

    def get_stale_memories(self) -> list[dict[str, Any]]:
        """Inspect approved active memories with linked files and return any flagged stale."""
        with Session(self.db.engine) as sess:
            rows = sess.exec(
                select(MemoryArtifact.memory_id, Memory, Artifact)
                .join(Memory, Memory.id == MemoryArtifact.memory_id)
                .join(Artifact, Artifact.id == MemoryArtifact.artifact_id)
                .where(
                    Memory.status == MemoryStatus.APPROVED.value,
                    Memory.deleted_at.is_(None),
                    Artifact.kind.in_([ArtifactKind.FILE.value, ArtifactKind.COMMIT.value]),
                )
            ).all()

        mem_map: dict[str, Memory] = {}
        arts_by_mid: dict[str, list[Artifact]] = {}
        for mid, mem, art in rows:
            mem_map[mid] = mem
            arts_by_mid.setdefault(mid, []).append(art)

        stale_items: list[dict[str, Any]] = []
        for mid, mem in mem_map.items():
            arts = arts_by_mid.get(mid, [])
            if not any(a.kind == ArtifactKind.FILE.value for a in arts):
                continue
            report = self.stale_checker.check_memory(mem, arts)
            if report.status in {"modified", "deleted"}:
                stale_items.append(
                    {
                        "id": mem.id,
                        "title": mem.title,
                        "type": mem.type,
                        "project": mem.project,
                        "status": report.status,
                        "warnings": report.warnings,
                        "artifacts": [asdict(a) for a in report.artifacts],
                    }
                )
        stale_items.sort(key=lambda x: (0 if x["status"] == "deleted" else 1, x["title"].lower()))
        return stale_items

    def get_project_timeline(
        self,
        project: str,
        *,
        visibilities: tuple[str, ...] = (
            Visibility.SHAREABLE.value,
            Visibility.PRIVATE.value,
        ),
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
    ) -> list[HydratedMemory]:
        """Return chronological engineering memories for a project."""
        proj_low = project.strip().lower()
        with Session(self.db.engine) as sess:
            stmt = select(Memory).where(
                Memory.status == MemoryStatus.APPROVED.value,
                Memory.deleted_at.is_(None),
                Memory.visibility.in_(list(visibilities)),
            )
            if since is not None:
                stmt = stmt.where(
                    Memory.occurred_at >= (since if since.tzinfo else since.replace(tzinfo=UTC))
                )
            if until is not None:
                stmt = stmt.where(
                    Memory.occurred_at <= (until if until.tzinfo else until.replace(tzinfo=UTC))
                )
            rows = sess.exec(stmt.order_by(Memory.occurred_at.asc())).all()
            matching_ids = [
                m.id for m in rows if m.project and m.project.strip().lower() == proj_low
            ][:limit]

        results: list[HydratedMemory] = []
        for mid in matching_ids:
            item = self.get_memory(mid, include_proposed_entities=False)
            if item is not None:
                results.append(item)
        return results

    def get_skill_profile(
        self,
        *,
        skill: str | None = None,
        weak_only: bool = False,
        visibilities: tuple[str, ...] = (
            Visibility.SHAREABLE.value,
            Visibility.PRIVATE.value,
        ),
    ) -> list[SkillSummary]:
        """Aggregate confirmed technology/skill/concept usage and failure patterns."""
        target_kinds = {
            EntityKind.TECHNOLOGY.value,
            EntityKind.SKILL.value,
            EntityKind.CONCEPT.value,
        }
        with Session(self.db.engine) as sess:
            rows = sess.exec(
                select(Entity, MemoryEntity, Memory)
                .join(MemoryEntity, MemoryEntity.entity_id == Entity.id)
                .join(Memory, Memory.id == MemoryEntity.memory_id)
                .where(
                    Entity.kind.in_(list(target_kinds)),
                    MemoryEntity.status == EntityLinkStatus.CONFIRMED.value,
                    Memory.status == MemoryStatus.APPROVED.value,
                    Memory.deleted_at.is_(None),
                    Memory.visibility.in_(list(visibilities)),
                )
            ).all()

            art_rows = sess.exec(
                select(MemoryArtifact.memory_id, Artifact).join(
                    Artifact, Artifact.id == MemoryArtifact.artifact_id
                )
            ).all()

        art_map: dict[str, list[Artifact]] = {}
        for mid, art in art_rows:
            art_map.setdefault(mid, []).append(art)

        buckets: dict[str, dict] = {}
        skill_low = (
            canonicalize_entity_name(skill, aliases=self.config.entities.aliases).lower()
            if skill
            else None
        )

        for ent, link, mem in rows:
            if (
                skill_low
                and ent.canonical_name != skill_low
                and skill_low not in ent.canonical_name
            ):
                continue
            bucket = buckets.setdefault(
                ent.id,
                {
                    "name": ent.name,
                    "kind": ent.kind,
                    "memory_ids": set(),
                    "failure_ids": set(),
                    "solved_ids": set(),
                    "projects": set(),
                    "last_used": None,
                    "citations": [],
                },
            )
            bucket["memory_ids"].add(mem.id)
            if (
                mem.type == MemoryType.BUG.value
                or mem.outcome == Outcome.FAILED.value
                or link.relation == EntityRelation.FAILED_AT.value
            ):
                bucket["failure_ids"].add(mem.id)
            if mem.outcome in {Outcome.SOLVED.value, Outcome.LEARNED.value}:
                bucket["solved_ids"].add(mem.id)
            if mem.project:
                bucket["projects"].add(mem.project)
            occ = mem.occurred_at if mem.occurred_at.tzinfo else mem.occurred_at.replace(tzinfo=UTC)
            if bucket["last_used"] is None or occ > bucket["last_used"]:
                bucket["last_used"] = occ
            for art in art_map.get(mem.id, []):
                cite = _format_artifact_citation(art)
                if cite not in bucket["citations"]:
                    bucket["citations"].append(cite)

        now = datetime.now(UTC)
        summaries: list[SkillSummary] = []
        for b in buckets.values():
            total = len(b["memory_ids"])
            fails = len(b["failure_ids"])
            solved = len(b["solved_ids"])
            last_used: datetime | None = b["last_used"]
            age_days = ((now - last_used).total_seconds() / 86400.0) if last_used else 365.0
            failure_ratio = fails / max(total, 1)
            shallow_penalty = max(0.0, (3 - total) / 3.0)
            staleness = min(age_days / 180.0, 1.0)
            weakness = round(0.5 * failure_ratio + 0.3 * shallow_penalty + 0.2 * staleness, 3)

            if weak_only and not (fails > 0 or total <= 2 or age_days > 90):
                continue

            summaries.append(
                SkillSummary(
                    name=b["name"],
                    kind=b["kind"],
                    memory_count=total,
                    failure_count=fails,
                    solved_count=solved,
                    projects=sorted(b["projects"]),
                    last_used_at=last_used,
                    evidence_citations=b["citations"][:5],
                    weakness_score=weakness,
                )
            )

        if weak_only:
            summaries.sort(key=lambda s: (s.weakness_score, s.failure_count), reverse=True)
        else:
            summaries.sort(key=lambda s: (s.memory_count, s.solved_count), reverse=True)
        return summaries

    def find_related_failures(
        self,
        topic: str,
        *,
        limit: int = 8,
        visibilities: tuple[str, ...] = (
            Visibility.SHAREABLE.value,
            Visibility.PRIVATE.value,
        ),
        caller: str = "unknown",
    ) -> list[SearchHit]:
        """Retrieve past bugs, failed approaches, and lessons relevant to a topic."""
        candidates = self.retriever.search(
            topic,
            limit=max(limit * 3, 20),
            filters=SearchFilters(visibilities=visibilities),
            mode="hybrid",
            caller=caller,
        )
        failures = [
            hit
            for hit in candidates
            if hit.memory.type == MemoryType.BUG.value
            or hit.memory.outcome in {Outcome.FAILED.value, Outcome.ABANDONED.value}
            or bool(hit.memory.lesson)
            or bool(hit.memory.fix)
        ]
        picked = failures[:limit] if failures else candidates[:limit]
        return self._attach_stale_to_hits(picked)

    def ask(
        self,
        question: str,
        *,
        limit: int = 6,
        project: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_private: bool = True,
        caller: str = "unknown",
    ) -> AskResponse:
        """Answer a question grounded strictly in retrieved memories and cited artifacts."""
        if self.llm_provider.is_cloud:
            if not self.config.llm.allow_cloud_llm:
                raise PermissionError(
                    "Cloud LLM calls require explicit opt-in (`llm.allow_cloud_llm = true`)."
                )
            allowed_vis: tuple[str, ...] = (Visibility.SHAREABLE.value,)
        elif include_private:
            allowed_vis = (Visibility.SHAREABLE.value, Visibility.PRIVATE.value)
        else:
            allowed_vis = (Visibility.SHAREABLE.value,)

        hits = self.retriever.search(
            question,
            limit=limit,
            filters=SearchFilters(
                project=project,
                since=since,
                until=until,
                visibilities=allowed_vis,
            ),
            mode="hybrid",
            caller=caller,
        )

        citations: list[dict] = []
        for hit in hits:
            ev = [_format_artifact_citation(a) for a in hit.artifacts]
            if not ev and hit.memory.source_uri:
                ev = [hit.memory.source_uri]
            citations.append(
                {
                    "memory_id": hit.memory.id,
                    "title": hit.memory.title,
                    "type": hit.memory.type,
                    "project": hit.memory.project,
                    "occurred_at": hit.memory.occurred_at.date().isoformat(),
                    "evidence": ev,
                    "superseded_by": hit.superseded_by,
                }
            )

        with_evidence = sum(1 for c in citations if c["evidence"])
        coverage = round((with_evidence / len(citations)) * 100.0, 1) if citations else 0.0

        if not hits:
            return AskResponse(
                question=question,
                answer="No matching memories found in Forge for this query.",
                mode="no-llm"
                if not self.llm_provider.is_available
                else f"{self.llm_provider.provider_name}:{self.llm_provider.model_name}",
                citations=[],
                hits=[],
                evidence_coverage_pct=0.0,
            )

        if not self.llm_provider.is_available:
            answer = self._synthesize_no_llm(question, hits, citations)
            return AskResponse(
                question=question,
                answer=answer,
                mode="no-llm",
                citations=citations,
                hits=hits,
                evidence_coverage_pct=coverage,
            )

        context_blocks: list[str] = []
        for idx, (hit, cite) in enumerate(zip(hits, citations, strict=True), start=1):
            mem = hit.memory
            ev_str = ", ".join(cite["evidence"]) if cite["evidence"] else "no external artifact"
            block = (
                f"[{idx}] id={mem.id} | {mem.type} | {mem.title} | "
                f"project={mem.project or '-'} | date={cite['occurred_at']} | evidence={ev_str}\n"
            )
            if cite.get("superseded_by"):
                block += f"SUPERSEDED_BY: {', '.join(cite['superseded_by'])}\n"
            block += f"What happened/Notes: {mem.what_happened or mem.raw_content}\n"
            if mem.fix:
                block += f"Fix: {mem.fix}\n"
            if mem.lesson:
                block += f"Lesson: {mem.lesson}\n"
            context_blocks.append(block)

        system_prompt = (
            "You are Forge, a strict evidence-grounded engineering memory assistant. "
            "Answer ONLY using the provided engineering memories. Never invent commits, projects, "
            "or facts. Cite memory IDs and artifact references inline "
            "like [id:abc123 | commit:3f8a2c1]."
        )
        user_prompt = f"Question: {question}\n\nRetrieved memories:\n\n" + "\n---\n".join(
            context_blocks
        )
        generated = self.llm_provider.generate(system_prompt, user_prompt)
        return AskResponse(
            question=question,
            answer=generated,
            mode=f"{self.llm_provider.provider_name}:{self.llm_provider.model_name}",
            citations=citations,
            hits=hits,
            evidence_coverage_pct=coverage,
        )

    @staticmethod
    def _synthesize_no_llm(question: str, hits: list[SearchHit], citations: list[dict]) -> str:
        lines = [
            f'Deterministic evidence summary for: "{question}" (no-LLM mode)',
            "",
            "Relevant memories:",
        ]
        lessons: list[str] = []
        checklist: list[str] = []

        for idx, (hit, cite) in enumerate(zip(hits, citations, strict=True), start=1):
            mem = hit.memory
            ev = ", ".join(cite["evidence"]) if cite["evidence"] else "no linked artifact"
            proj = mem.project or "general"
            sup_tag = (
                f" [SUPERSEDED BY {', '.join(cite['superseded_by'])}]"
                if cite.get("superseded_by")
                else ""
            )
            lines.append(
                f"{idx}. [{mem.type}] {mem.title} — {proj} ({cite['occurred_at']}) "
                f"[id:{mem.id} | evidence: {ev}]{sup_tag}"
            )
            if mem.lesson:
                lessons.append(f"- {mem.lesson} (from {mem.id}: {ev})")
            if mem.fix:
                checklist.append(f"- {mem.fix} (from {mem.id})")

        if lessons:
            lines.extend(["", "Key lessons recorded:", *lessons])
        if checklist:
            lines.extend(["", "Previous fixes & actions:", *checklist])
        return "\n".join(lines)

    def reindex_embeddings(self, *, force: bool = False) -> ReindexSummary:
        """Rebuild FTS5 and re-embed approved memories using the current EmbeddingProvider."""
        fts_count = self.db.rebuild_fts()
        model_name = self.embedding_provider.model_name
        emb_ver = self.config.embedding.version
        chunk_strat = self.config.embedding.chunking_strategy

        with Session(self.db.engine) as sess:
            memories = list(
                sess.exec(
                    select(Memory).where(
                        Memory.status == MemoryStatus.APPROVED.value,
                        Memory.deleted_at.is_(None),
                    )
                ).all()
            )
            existing_embs = list(sess.exec(select(MemoryEmbedding)).all())

            cached_map: dict[tuple[str, str], tuple[str, bytes]] = {}
            for emb in existing_embs:
                if (
                    emb.model_name == model_name
                    and emb.embedding_version == emb_ver
                    and emb.chunking_strategy == chunk_strat
                ):
                    cached_map[(emb.memory_id, emb.text_hash)] = (emb.id, emb.vector_blob)

            to_embed: list[tuple[str, str, str]] = []
            reused: list[tuple[str, str, str | None, list[float]]] = []
            for mem in memories:
                cached = cached_map.get((mem.id, mem.content_hash))
                if not force and cached is not None:
                    emb_id, blob = cached
                    reused.append((mem.id, emb_id, mem.embedding_id, unpack_vector(blob)))
                else:
                    to_embed.append((mem.id, mem.content_hash, mem.normalized_text))
            total_count = len(memories)

        if not self.embedding_provider.is_available:
            return ReindexSummary(
                model_name="none",
                vector_dim=0,
                total_memories=total_count,
                reembedded_count=0,
                skipped_cached=0,
                fts_rebuilt=fts_count,
            )

        self.db.clear_active_embeddings()
        dim = 0

        if reused:
            dim = len(reused[0][3])
            with self.db.session() as sess:
                for mid, emb_id, current_emb_id, _vec in reused:
                    if current_emb_id != emb_id:
                        db_mem = sess.get(Memory, mid)
                        if db_mem is not None:
                            db_mem.embedding_id = emb_id
                            sess.add(db_mem)
            self.db.upsert_vec_embeddings_batch([(mid, vec) for mid, _eid, _ceid, vec in reused])

        if to_embed:
            vectors = self.embedding_provider.embed_documents(
                [norm for _mid, _th, norm in to_embed]
            )
            if vectors and len(vectors) == len(to_embed):
                dim = len(vectors[0])
                batch = [
                    (mid, thash, vec)
                    for (mid, thash, _norm), vec in zip(to_embed, vectors, strict=True)
                ]
                self.db.save_embeddings_batch(
                    batch,
                    model_name=model_name,
                    embedding_version=emb_ver,
                    chunking_strategy=chunk_strat,
                )

        self.db.set_meta("active_embedding_model", model_name)
        self.db.set_meta("active_embedding_version", emb_ver)
        return ReindexSummary(
            model_name=model_name,
            vector_dim=dim,
            total_memories=total_count,
            reembedded_count=len(to_embed),
            skipped_cached=len(reused),
            fts_rebuilt=fts_count,
        )

    def get_stats(self) -> ForgeStats:
        """Compute local-only usage, coverage, and search latency statistics."""
        with Session(self.db.engine) as sess:
            memories = list(sess.exec(select(Memory).where(Memory.deleted_at.is_(None))).all())
            artifacts = list(sess.exec(select(Artifact)).all())
            entities = list(sess.exec(select(Entity)).all())
            linked_mem_ids = set(sess.exec(select(MemoryArtifact.memory_id)).all())
            logs = list(sess.exec(select(SearchLog)).all())

        approved = [m for m in memories if m.status == MemoryStatus.APPROVED.value]
        drafts = [m for m in memories if m.status == MemoryStatus.DRAFT.value]
        with_ev = sum(1 for m in approved if m.id in linked_mem_ids)
        coverage = round((with_ev / len(approved)) * 100.0, 1) if approved else 0.0
        projects = {m.project.lower() for m in approved if m.project}
        skills = {
            e.id
            for e in entities
            if e.kind
            in {EntityKind.TECHNOLOGY.value, EntityKind.SKILL.value, EntityKind.CONCEPT.value}
        }
        active_days = {m.created_at.date() for m in memories} | {
            log.created_at.date() for log in logs
        }
        latencies = [log.latency_ms for log in logs]
        p50 = float(np.percentile(latencies, 50)) if latencies else 0.0
        p95 = float(np.percentile(latencies, 95)) if latencies else 0.0
        active_model = (
            self.db.get_meta("active_embedding_model") or self.embedding_provider.model_name
        )
        vec_count = self.db.count_embeddings(active_model if active_model != "none" else None)

        return ForgeStats(
            total_memories=len(memories),
            approved_memories=len(approved),
            draft_memories=len(drafts),
            total_artifacts=len(artifacts),
            total_entities=len(entities),
            memories_with_evidence=with_ev,
            evidence_coverage_pct=coverage,
            projects_count=len(projects),
            skills_count=len(skills),
            active_embedding_model=active_model,
            indexed_vectors=vec_count,
            search_count=len(logs),
            p50_latency_ms=round(p50, 3),
            p95_latency_ms=round(p95, 3),
            active_days=len(active_days),
        )

    def merge_entities(
        self,
        from_name: str,
        to_name: str,
        *,
        kind: str = EntityKind.TECHNOLOGY.value,
    ) -> MergeEntitiesResult:
        """Merge a duplicate Entity into its canonical target and refresh FTS5."""
        raw_from = from_name.strip().lower()
        target_display = canonicalize_entity_name(
            to_name,
            kind=kind,
            aliases=self.config.entities.aliases,
        )
        if not raw_from or not target_display:
            raise ValueError("Both source and target entity names must be non-empty.")
        target_canonical = target_display.lower()

        affected_ids: set[str] = set()
        merged_links = 0
        deduplicated_links = 0

        with self.db.session() as sess:
            source = sess.exec(
                select(Entity).where(Entity.kind == kind, Entity.canonical_name == raw_from)
            ).first()
            if source is None:
                from_canonical = canonicalize_entity_name(
                    from_name,
                    kind=kind,
                    aliases=self.config.entities.aliases,
                ).lower()
                source = sess.exec(
                    select(Entity).where(
                        Entity.kind == kind, Entity.canonical_name == from_canonical
                    )
                ).first()
            if source is None:
                raise KeyError(f"Entity '{from_name}' (kind={kind}) not found.")

            source_label = source.name
            target = sess.exec(
                select(Entity).where(
                    Entity.kind == kind, Entity.canonical_name == target_canonical
                )
            ).first()

            if target is not None and target.id == source.id:
                source.name = target_display
                sess.add(source)
                affected_ids.update(
                    sess.exec(
                        select(MemoryEntity.memory_id).where(MemoryEntity.entity_id == source.id)
                    ).all()
                )
            else:
                if target is None:
                    target = Entity(
                        kind=kind,
                        name=target_display,
                        canonical_name=target_canonical,
                    )
                    sess.add(target)
                    sess.flush()

                combined_aliases = sorted(
                    {*target.aliases, *source.aliases, source.name} - {target.name},
                    key=str.lower,
                )
                target.aliases_json = json.dumps(combined_aliases)
                sess.add(target)

                src_links = list(
                    sess.exec(
                        select(MemoryEntity).where(MemoryEntity.entity_id == source.id)
                    ).all()
                )
                for src_link in src_links:
                    affected_ids.add(src_link.memory_id)
                    existing = sess.get(
                        MemoryEntity,
                        (src_link.memory_id, target.id, src_link.relation),
                    )
                    if existing is not None:
                        existing.weight = max(existing.weight, src_link.weight)
                        if src_link.status == EntityLinkStatus.CONFIRMED.value:
                            existing.status = EntityLinkStatus.CONFIRMED.value
                        sess.add(existing)
                        sess.delete(src_link)
                        deduplicated_links += 1
                    else:
                        sess.add(
                            MemoryEntity(
                                memory_id=src_link.memory_id,
                                entity_id=target.id,
                                relation=src_link.relation,
                                weight=src_link.weight,
                                status=src_link.status,
                                source=src_link.source,
                            )
                        )
                        sess.delete(src_link)
                        merged_links += 1

                sess.flush()
                sess.delete(source)

        reindexed = 0
        if affected_ids:
            with Session(self.db.engine) as sess:
                approved_ids = list(
                    sess.exec(
                        select(Memory.id).where(
                            Memory.id.in_(list(affected_ids)),
                            Memory.status == MemoryStatus.APPROVED.value,
                            Memory.deleted_at.is_(None),
                        )
                    ).all()
                )
            for mid in approved_ids:
                self.db.sync_memory_fts(mid)
                reindexed += 1

        return MergeEntitiesResult(
            kind=kind,
            source_name=source_label,
            target_name=target_display,
            merged_links=merged_links,
            deduplicated_links=deduplicated_links,
            reindexed_memories=reindexed,
        )

    def create_backup(
        self,
        out_dir: Path,
        *,
        include_sensitive: bool = False,
    ) -> BackupSummary:
        """Create a WAL-safe SQLite snapshot and companion Markdown export."""
        resolved_out = out_dir.expanduser().resolve()
        resolved_out.mkdir(parents=True, exist_ok=True)

        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        sqlite_path = resolved_out / f"forge-backup-{stamp}.db"
        suffix = 1
        while sqlite_path.exists():
            sqlite_path = resolved_out / f"forge-backup-{stamp}-{suffix}.db"
            suffix += 1

        with (
            closing(self.db.raw_connection()) as src_conn,
            closing(sqlite3.connect(sqlite_path)) as dst_conn,
        ):
            src_conn.backup(dst_conn)
            dst_conn.commit()

        with closing(sqlite3.connect(sqlite_path)) as snap_conn:
            active_count = int(
                snap_conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE deleted_at IS NULL;"
                ).fetchone()[0]
            )

        markdown_dir = resolved_out / "markdown"
        _bundle, md_count = export_memories_markdown(
            self.db,
            output_path=markdown_dir,
            include_private=True,
            include_sensitive=include_sensitive,
            include_drafts=True,
        )

        return BackupSummary(
            sqlite_path=sqlite_path,
            markdown_dir=markdown_dir,
            memory_count=active_count,
            exported_markdown_count=md_count,
            size_bytes=sqlite_path.stat().st_size,
        )

    def repair_index(self, *, dry_run: bool = False) -> RepairIndexSummary:
        """Deduplicate embeddings, purge orphan/non-approved vectors, and backfill missing ones."""
        with Session(self.db.engine) as sess:
            all_memories = list(sess.exec(select(Memory)).all())
            all_embs = list(sess.exec(select(MemoryEmbedding)).all())

        vec_ids = self.db.list_vec_memory_ids()
        approved_map = {
            m.id: m
            for m in all_memories
            if m.status == MemoryStatus.APPROVED.value and m.deleted_at is None
        }
        mem_by_id = {m.id: m for m in all_memories}

        embs_by_mid: dict[str, list[MemoryEmbedding]] = {}
        for emb in all_embs:
            embs_by_mid.setdefault(emb.memory_id, []).append(emb)

        duplicate_emb_ids: list[str] = []
        orphan_emb_ids: list[str] = []
        orphan_emb_mids: set[str] = set()
        kept_valid_by_mid: dict[str, MemoryEmbedding] = {}

        for mid, rows in embs_by_mid.items():
            ordered = sorted(rows, key=lambda r: (r.created_at, r.id), reverse=True)
            if mid not in approved_map:
                orphan_emb_mids.add(mid)
                orphan_emb_ids.extend(r.id for r in ordered)
                continue

            mem = approved_map[mid]
            kept = next((r for r in ordered if r.id == mem.embedding_id), ordered[0])
            kept_valid_by_mid[mid] = kept
            for r in ordered:
                if r.id != kept.id:
                    duplicate_emb_ids.append(r.id)

        orphan_vec_mids = {vid for vid in vec_ids if vid not in kept_valid_by_mid}
        orphans_removed = len(orphan_emb_mids | orphan_vec_mids)
        duplicates_removed = len(duplicate_emb_ids)

        provider_ok = self.embedding_provider.is_available
        active_model = self.embedding_provider.model_name if provider_ok else None
        active_dim = self.embedding_provider.dimension if provider_ok else None
        emb_ver = self.config.embedding.version
        chunk_strat = self.config.embedding.chunking_strategy

        need_embed: list[Memory] = []
        vec_only_sync: list[tuple[str, list[float]]] = []
        pointer_repairs: dict[str, str | None] = {}

        for mid, mem in mem_by_id.items():
            if mid not in approved_map and mem.embedding_id is not None:
                pointer_repairs[mid] = None

        for mid, mem in approved_map.items():
            kept = kept_valid_by_mid.get(mid)
            if kept is None:
                if mem.embedding_id is not None:
                    pointer_repairs[mid] = None
                if provider_ok:
                    need_embed.append(mem)
                continue

            stale_for_model = bool(
                provider_ok
                and (
                    kept.model_name != active_model
                    or (active_dim and kept.vector_dim != active_dim)
                    or kept.text_hash != mem.content_hash
                )
            )
            if stale_for_model:
                need_embed.append(mem)
                continue

            if mem.embedding_id != kept.id:
                pointer_repairs[mid] = kept.id
            if self.db.vec_enabled and mid not in vec_ids:
                vec_only_sync.append((mid, unpack_vector(kept.vector_blob)))

        def _is_currently_indexed(mid: str) -> bool:
            if mid not in kept_valid_by_mid:
                return False
            return (mid in vec_ids) if self.db.vec_enabled else True

        current_indexed = sum(1 for mid in approved_map if _is_currently_indexed(mid))
        planned_backfill = len({m.id for m in need_embed} | {mid for mid, _ in vec_only_sync})

        if dry_run:
            return RepairIndexSummary(
                duplicates_removed=duplicates_removed,
                orphans_removed=orphans_removed,
                backfilled=planned_backfill,
                total_approved=len(approved_map),
                total_indexed=current_indexed,
                dry_run=True,
            )

        # Phase 1 (ORM): clear/update Memory.embedding_id before deleting MemoryEmbedding rows.
        if pointer_repairs or duplicate_emb_ids or orphan_emb_ids:
            with self.db.session() as sess:
                for mid, target_emb_id in pointer_repairs.items():
                    db_mem = sess.get(Memory, mid)
                    if db_mem is not None and db_mem.embedding_id != target_emb_id:
                        db_mem.embedding_id = target_emb_id
                        sess.add(db_mem)
                for mid, kept in kept_valid_by_mid.items():
                    db_mem = sess.get(Memory, mid)
                    if db_mem is not None and db_mem.embedding_id != kept.id:
                        db_mem.embedding_id = kept.id
                        sess.add(db_mem)
                sess.flush()

                for eid in [*duplicate_emb_ids, *orphan_emb_ids]:
                    emb_obj = sess.get(MemoryEmbedding, eid)
                    if emb_obj is not None:
                        sess.delete(emb_obj)

        # Phase 2 (raw connection after ORM commit): prune orphans and sync vec0.
        if orphan_vec_mids:
            self.db.delete_vec_embeddings_batch(list(orphan_vec_mids))
        if vec_only_sync:
            self.db.upsert_vec_embeddings_batch(vec_only_sync)

        # Phase 3: embed missing/stale approved memories and sync FTS5.
        actual_backfilled = len(vec_only_sync)
        if need_embed and provider_ok:
            try:
                texts = [m.normalized_text for m in need_embed]
                vectors = self.embedding_provider.embed_documents(texts)
                if vectors and len(vectors) == len(need_embed):
                    batch = [
                        (m.id, m.content_hash, vec)
                        for m, vec in zip(need_embed, vectors, strict=True)
                    ]
                    self.db.save_embeddings_batch(
                        batch,
                        model_name=self.embedding_provider.model_name,
                        embedding_version=emb_ver,
                        chunking_strategy=chunk_strat,
                    )
                    for m in need_embed:
                        self.db.sync_memory_fts(m.id)
                    actual_backfilled = len(
                        {m.id for m in need_embed} | {mid for mid, _ in vec_only_sync}
                    )
            except Exception:
                if not self.config.embedding.fallback_to_fts_on_error:
                    raise

        with Session(self.db.engine) as sess:
            final_emb_mids = set(
                sess.exec(
                    select(MemoryEmbedding.memory_id).where(
                        MemoryEmbedding.memory_id.in_(list(approved_map.keys()))
                    )
                ).all()
                if approved_map
                else []
            )
        final_vec_ids = self.db.list_vec_memory_ids()
        if self.db.vec_enabled:
            total_indexed = len(final_emb_mids & final_vec_ids)
        else:
            total_indexed = len(final_emb_mids)

        return RepairIndexSummary(
            duplicates_removed=duplicates_removed,
            orphans_removed=orphans_removed,
            backfilled=actual_backfilled,
            total_approved=len(approved_map),
            total_indexed=total_indexed,
            dry_run=False,
        )

    def get_search_activity(
        self,
        *,
        caller: str | None = None,
        limit: int = 20,
    ) -> list[SearchActivityItem]:
        """Return recent logged searches with resolved metadata for returned memory IDs."""
        clamped_limit = max(1, min(limit, 200))
        norm_caller = caller.strip().lower() if caller and caller.strip() else None
        with Session(self.db.engine) as sess:
            stmt = (
                select(SearchLog)
                .where(SearchLog.query != "*", SearchLog.query != "")
                .order_by(SearchLog.created_at.desc())
            )
            if norm_caller:
                stmt = stmt.where(SearchLog.caller == norm_caller)
            logs = list(sess.exec(stmt.limit(clamped_limit)).all())

            parsed_ids_by_log: dict[str, list[str]] = {}
            all_mem_ids: set[str] = set()
            for log in logs:
                ids: list[str] = []
                if log.returned_memory_ids:
                    try:
                        loaded = json.loads(log.returned_memory_ids)
                        if isinstance(loaded, list):
                            ids = [str(x) for x in loaded if x]
                    except json.JSONDecodeError:
                        ids = []
                parsed_ids_by_log[log.id] = ids
                all_mem_ids.update(ids)

            mem_map: dict[str, Memory] = {}
            if all_mem_ids:
                mem_rows = sess.exec(
                    select(Memory).where(Memory.id.in_(list(all_mem_ids)))
                ).all()
                mem_map = {m.id: m for m in mem_rows}

        items: list[SearchActivityItem] = []
        for log in logs:
            resolved: list[dict[str, str | None]] = []
            for mid in parsed_ids_by_log.get(log.id, []):
                mem = mem_map.get(mid)
                if mem is None or mem.deleted_at is not None:
                    resolved.append(
                        {
                            "id": mid,
                            "title": "[deleted]",
                            "type": None,
                            "project": None,
                        }
                    )
                else:
                    resolved.append(
                        {
                            "id": mem.id,
                            "title": mem.title,
                            "type": mem.type,
                            "project": mem.project,
                        }
                    )
            items.append(
                SearchActivityItem(
                    id=log.id,
                    query=log.query,
                    mode=log.mode,
                    caller=(log.caller or "unknown"),
                    latency_ms=log.latency_ms,
                    result_count=log.result_count,
                    top_score=log.top_score,
                    top_result_has_evidence=log.top_result_has_evidence,
                    created_at=log.created_at,
                    returned_memories=resolved,
                )
            )
        return items

    def list_entities(self, *, kind: str | None = None) -> list[EntityListItem]:
        """List graph entities with their distinct active non-deleted memory counts."""
        with Session(self.db.engine) as sess:
            ent_stmt = select(Entity)
            if kind:
                ent_stmt = ent_stmt.where(Entity.kind == kind)
            entities = list(sess.exec(ent_stmt).all())
            links = list(
                sess.exec(
                    select(MemoryEntity.entity_id, MemoryEntity.memory_id)
                    .join(Memory, Memory.id == MemoryEntity.memory_id)
                    .where(Memory.deleted_at.is_(None))
                ).all()
            )
        mem_ids_by_ent: dict[str, set[str]] = {}
        for eid, mid in links:
            mem_ids_by_ent.setdefault(eid, set()).add(mid)

        results = [
            EntityListItem(
                id=ent.id,
                kind=ent.kind,
                name=ent.name,
                canonical_name=ent.canonical_name,
                aliases=ent.aliases,
                memory_count=len(mem_ids_by_ent.get(ent.id, set())),
            )
            for ent in entities
        ]
        results.sort(key=lambda item: (-item.memory_count, item.kind, item.name.lower()))
        return results
