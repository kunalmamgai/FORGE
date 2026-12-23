"""SQLModel database schema for Forge's engineering evidence graph."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import Column, Text, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def new_id() -> str:
    """Generate a compact 12-character hex ID."""
    return uuid.uuid4().hex[:12]


class MemoryType(StrEnum):
    COMMIT = "commit"
    PR = "pr"
    BUG = "bug"
    DECISION = "decision"
    LEARNING = "learning"
    DSA_ATTEMPT = "dsa_attempt"
    INTERVIEW_NOTE = "interview_note"
    PROJECT_UPDATE = "project_update"


class SourceType(StrEnum):
    CLI = "cli"
    GIT = "git"
    GITHUB = "github"
    MARKDOWN = "markdown"
    BROWSER = "browser"
    MOBILE = "mobile"
    MCP = "mcp"


class MemoryStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    ARCHIVED = "archived"


class Visibility(StrEnum):
    SHAREABLE = "shareable"
    PRIVATE = "private"
    SENSITIVE = "sensitive"


class Outcome(StrEnum):
    SOLVED = "solved"
    PARTIAL = "partial"
    ONGOING = "ongoing"
    FAILED = "failed"
    ABANDONED = "abandoned"
    LEARNED = "learned"
    UNKNOWN = "unknown"


class ArtifactKind(StrEnum):
    REPO = "repo"
    COMMIT = "commit"
    PULL_REQUEST = "pull_request"
    ISSUE = "issue"
    FILE = "file"
    URL = "url"
    NOTE = "note"


class EntityKind(StrEnum):
    PERSON = "person"
    PROJECT = "project"
    TECHNOLOGY = "technology"
    SKILL = "skill"
    CONCEPT = "concept"
    COMPANY = "company"
    INTERVIEW_QUESTION = "interview_question"


class EntityRelation(StrEnum):
    USED = "used"
    FIXED = "fixed"
    LEARNED = "learned"
    FAILED_AT = "failed_at"
    REVIEWED = "reviewed"
    CONTRIBUTED_TO = "contributed_to"
    BLOCKED_BY = "blocked_by"


class EntityLinkStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class MemoryLinkType(StrEnum):
    SUPERSEDES = "supersedes"
    RELATES_TO = "relates_to"
    CAUSED_BY = "caused_by"


class ForgeMeta(SQLModel, table=True):
    """Key-value store for database metadata and active vector index parameters."""

    __tablename__ = "forge_meta"

    key: str = Field(primary_key=True)
    value: str = Field(default="")


class Memory(SQLModel, table=True):
    """A first-class engineering event with structured context and provenance."""

    __tablename__ = "memories"

    id: str = Field(default_factory=new_id, primary_key=True)
    type: str = Field(default=MemoryType.LEARNING.value, index=True)
    title: str = Field(index=True)
    project: str | None = Field(default=None, index=True)
    raw_content: str = Field(sa_column=Column(Text, nullable=False))
    normalized_text: str = Field(sa_column=Column(Text, nullable=False))
    summary: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    what_happened: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    fix: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    lesson: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    outcome: str = Field(default=Outcome.UNKNOWN.value, index=True)
    difficulty: int | None = Field(default=None, ge=1, le=5)
    occurred_at: datetime = Field(default_factory=utcnow, index=True)
    created_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)
    source_type: str = Field(default=SourceType.CLI.value, index=True)
    source_uri: str | None = Field(default=None)
    source_key: str | None = Field(default=None)
    content_hash: str = Field(index=True)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    status: str = Field(default=MemoryStatus.APPROVED.value, index=True)
    visibility: str = Field(default=Visibility.SHAREABLE.value, index=True)
    deleted_at: datetime | None = Field(default=None, index=True)
    tags_json: str = Field(default="[]", sa_column=Column(Text, nullable=False, default="[]"))
    embedding_id: str | None = Field(default=None)
    extraction_prompt_version: str | None = Field(default=None)

    @property
    def tags(self) -> list[str]:
        """Decode stored tags JSON array."""
        try:
            loaded = json.loads(self.tags_json)
            return [str(x) for x in loaded] if isinstance(loaded, list) else []
        except json.JSONDecodeError:
            return []

    def set_tags(self, tags: list[str]) -> None:
        """Normalize and store tags as JSON."""
        cleaned = sorted({t.strip() for t in tags if t and t.strip()}, key=str.lower)
        self.tags_json = json.dumps(cleaned)


class Artifact(SQLModel, table=True):
    """Source evidence artifact (repo, commit, PR, file, URL, note)."""

    __tablename__ = "artifacts"

    id: str = Field(default_factory=new_id, primary_key=True)
    kind: str = Field(index=True)
    external_id: str | None = Field(default=None, index=True)
    uri: str | None = Field(default=None, index=True)
    repo: str | None = Field(default=None, index=True)
    sha: str | None = Field(default=None, index=True)
    author: str | None = Field(default=None)
    timestamp: datetime | None = Field(default=None)
    metadata_json: str = Field(default="{}", sa_column=Column(Text, nullable=False, default="{}"))

    @property
    def metadata_dict(self) -> dict:
        """Decode artifact metadata JSON."""
        try:
            loaded = json.loads(self.metadata_json)
            return loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            return {}


class MemoryArtifact(SQLModel, table=True):
    """Many-to-many link between a Memory and its evidence Artifacts."""

    __tablename__ = "memory_artifacts"

    memory_id: str = Field(foreign_key="memories.id", primary_key=True, ondelete="CASCADE")
    artifact_id: str = Field(foreign_key="artifacts.id", primary_key=True, ondelete="CASCADE")
    role: str = Field(default="evidence")
    created_at: datetime = Field(default_factory=utcnow)


class Entity(SQLModel, table=True):
    """Graph node representing a technology, project, skill, concept, person, or question."""

    __tablename__ = "entities"
    __table_args__ = (UniqueConstraint("kind", "canonical_name", name="uq_entity_kind_canonical"),)

    id: str = Field(default_factory=new_id, primary_key=True)
    kind: str = Field(index=True)
    name: str = Field(index=True)
    canonical_name: str = Field(index=True)
    aliases_json: str = Field(default="[]", sa_column=Column(Text, nullable=False, default="[]"))
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    @property
    def aliases(self) -> list[str]:
        """Decode aliases JSON array."""
        try:
            loaded = json.loads(self.aliases_json)
            return [str(x) for x in loaded] if isinstance(loaded, list) else []
        except json.JSONDecodeError:
            return []


class MemoryEntity(SQLModel, table=True):
    """Typed, status-tracked edge between a Memory and an Entity."""

    __tablename__ = "memory_entities"

    memory_id: str = Field(foreign_key="memories.id", primary_key=True, ondelete="CASCADE")
    entity_id: str = Field(foreign_key="entities.id", primary_key=True, ondelete="CASCADE")
    relation: str = Field(default=EntityRelation.USED.value, primary_key=True)
    weight: float = Field(default=1.0)
    status: str = Field(default=EntityLinkStatus.CONFIRMED.value, index=True)
    source: str = Field(default="manual")


class Review(SQLModel, table=True):
    """Spaced-repetition review log for a Memory."""

    __tablename__ = "reviews"

    id: str = Field(default_factory=new_id, primary_key=True)
    memory_id: str = Field(foreign_key="memories.id", index=True, ondelete="CASCADE")
    reviewed_at: datetime = Field(default_factory=utcnow)
    recall_score: int = Field(ge=1, le=5)
    next_review_at: datetime
    interval_days: int = Field(ge=1)


class MemoryEmbedding(SQLModel, table=True):
    """Versioned embedding vector storage decoupled from raw Memory rows."""

    __tablename__ = "memory_embeddings"

    id: str = Field(default_factory=new_id, primary_key=True)
    memory_id: str = Field(foreign_key="memories.id", unique=True, index=True, ondelete="CASCADE")
    model_name: str = Field(index=True)
    vector_dim: int
    embedding_version: str = Field(default="v1")
    chunking_strategy: str = Field(default="whole_memory_v1")
    text_hash: str
    vector_blob: bytes
    created_at: datetime = Field(default_factory=utcnow)


class MemoryLink(SQLModel, table=True):
    """Directed edge between two Memories (supersedes, relates_to, caused_by)."""

    __tablename__ = "memory_links"

    source_id: str = Field(
        foreign_key="memories.id", primary_key=True, index=True, ondelete="CASCADE"
    )
    target_id: str = Field(
        foreign_key="memories.id", primary_key=True, index=True, ondelete="CASCADE"
    )
    link_type: str = Field(default=MemoryLinkType.RELATES_TO.value, primary_key=True)
    note: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(default_factory=utcnow)


class SearchLog(SQLModel, table=True):
    """Local-only search latency, caller, and result telemetry log."""

    __tablename__ = "search_logs"

    id: str = Field(default_factory=new_id, primary_key=True)
    query: str
    mode: str = Field(default="hybrid")
    caller: str = Field(default="unknown", index=True)
    latency_ms: float
    result_count: int
    top_result_has_evidence: bool = Field(default=False)
    returned_memory_ids: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    top_score: float | None = Field(default=None)
    created_at: datetime = Field(default_factory=utcnow, index=True)
