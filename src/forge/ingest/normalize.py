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


def normalize_memory_text(
    *,
    title: str,
    raw_content: str,
    project: str | None = None,
    summary: str | None = None,
    what_happened: str | None = None,
    fix: str | None = None,
    lesson: str | None = None,
    tags: list[str] | None = None,
    technologies: list[str] | None = None,
) -> str:
    """Produce canonical normalized text for hashing, search, and embedding."""
    sections = [title.strip()]
    if project:
        sections.append(f"Project: {project.strip()}")
    if summary:
        sections.append(f"Summary: {summary.strip()}")
    if what_happened:
        sections.append(f"What happened: {what_happened.strip()}")
    if fix:
        sections.append(f"Fix: {fix.strip()}")
    if lesson:
        sections.append(f"Lesson: {lesson.strip()}")
    if raw_content and raw_content.strip():
        sections.append(raw_content.strip())
    if technologies:
        sections.append("Technologies: " + ", ".join(t.strip() for t in technologies if t.strip()))
    if tags:
        sections.append("Tags: " + ", ".join(t.strip() for t in tags if t.strip()))
    joined = "\n".join(part for part in sections if part)
    return re.sub(r"\r\n?", "\n", joined).strip()


def compute_content_hash(normalized_text: str, project: str | None = None) -> str:
    """Compute SHA-256 deduplication hash for normalized memory content."""
    collapsed = re.sub(r"\s+", " ", normalized_text).strip().lower()
    proj = (project or "").strip().lower()
    payload = f"{proj}::{collapsed}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
