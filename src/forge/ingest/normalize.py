"""Text normalization, evidence spec parsing, and YAML-frontmatter Markdown helpers."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import yaml

from forge.db.models import ArtifactKind, MemoryType, Outcome, SourceType, Visibility


@dataclass
class EvidenceSpec:
    """Parsed evidence reference prior to Artifact persistence."""

    kind: str
    external_id: str | None = None
    uri: str | None = None
    repo: str | None = None
    sha: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedMemoryDraft:
    """Structured memory payload ready for ingestion."""

    title: str
    raw_content: str
    memory_type: str = MemoryType.LEARNING.value
    project: str | None = None
    summary: str | None = None
    what_happened: str | None = None
    fix: str | None = None
    lesson: str | None = None
    outcome: str = Outcome.UNKNOWN.value
    difficulty: int | None = None
    occurred_at: datetime | None = None
    source_type: str = SourceType.CLI.value
    source_uri: str | None = None
    visibility: str = Visibility.SHAREABLE.value
    confidence: float = 1.0
    importance: float = 0.5
    tags: list[str] = field(default_factory=list)
    technologies: list[str] = field(default_factory=list)
    evidence: list[EvidenceSpec] = field(default_factory=list)
