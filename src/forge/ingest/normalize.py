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


def parse_evidence_spec(raw: str, default_project: str | None = None) -> EvidenceSpec:
    """Parse an evidence string such as `commit:3f8a2c1`, `pr:#42`, `file:app.py`, or URL."""
    spec = raw.strip()
    low = spec.lower()
    if low.startswith(("http://", "https://")):
        pr_match = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", spec)
        if pr_match:
            return EvidenceSpec(
                kind=ArtifactKind.PULL_REQUEST.value,
                repo=pr_match.group(1),
                external_id=f"#{pr_match.group(2)}",
                uri=spec,
            )
        issue_match = re.search(r"github\.com/([^/]+/[^/]+)/issues/(\d+)", spec)
        if issue_match:
            return EvidenceSpec(
                kind=ArtifactKind.ISSUE.value,
                repo=issue_match.group(1),
                external_id=f"#{issue_match.group(2)}",
                uri=spec,
            )
        commit_match = re.search(r"github\.com/([^/]+/[^/]+)/commit/([0-9a-fA-F]{7,40})", spec)
        if commit_match:
            return EvidenceSpec(
                kind=ArtifactKind.COMMIT.value,
                repo=commit_match.group(1),
                sha=commit_match.group(2),
                external_id=commit_match.group(2)[:7],
                uri=spec,
            )
        return EvidenceSpec(kind=ArtifactKind.URL.value, uri=spec)

    if ":" in spec:
        prefix, value = spec.split(":", 1)
        p_low = prefix.strip().lower()
        val = value.strip()
        if p_low in {"commit", "sha"}:
            repo = default_project
            sha = val
            if "@" in val:
                repo, sha = val.split("@", 1)
            return EvidenceSpec(
                kind=ArtifactKind.COMMIT.value,
                repo=repo,
                sha=sha,
                external_id=sha[:7],
            )
        if p_low in {"pr", "pull_request"}:
            return EvidenceSpec(
                kind=ArtifactKind.PULL_REQUEST.value,
                repo=default_project,
                external_id=val if val.startswith("#") else f"#{val}",
            )
        if p_low == "issue":
            return EvidenceSpec(
                kind=ArtifactKind.ISSUE.value,
                repo=default_project,
                external_id=val if val.startswith("#") else f"#{val}",
            )
        if p_low == "file":
            return EvidenceSpec(
                kind=ArtifactKind.FILE.value,
                repo=default_project,
                external_id=val,
                uri=val,
            )
        if p_low == "repo":
            return EvidenceSpec(
                kind=ArtifactKind.REPO.value,
                repo=val,
                external_id=val,
            )
        if p_low == "note":
            return EvidenceSpec(
                kind=ArtifactKind.NOTE.value,
                external_id=val,
            )
        if p_low == "url":
            return EvidenceSpec(kind=ArtifactKind.URL.value, uri=val)

    return EvidenceSpec(kind=ArtifactKind.NOTE.value, external_id=spec)
