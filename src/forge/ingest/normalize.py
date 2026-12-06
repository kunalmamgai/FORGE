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
    source_key: str | None = None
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


def render_editor_template(
    *,
    memory_type: str = MemoryType.BUG.value,
    project: str | None = None,
) -> str:
    """Generate a structured YAML-frontmatter Markdown template for `$EDITOR`."""
    frontmatter = {
        "type": memory_type,
        "title": "",
        "project": project or "",
        "technologies": [],
        "tags": [],
        "outcome": Outcome.SOLVED.value,
        "difficulty": 3,
        "visibility": Visibility.SHAREABLE.value,
        "evidence": ["commit:", "file:"],
    }
    dumped = yaml.safe_dump(frontmatter, sort_keys=False).strip()
    return f"---\n{dumped}\n---\n\n## What happened\n\n## Fix\n\n## Lesson\n\n## Notes\n"


def render_memory_markdown(
    *,
    memory_id: str,
    title: str,
    memory_type: str,
    project: str | None,
    occurred_at: datetime,
    outcome: str,
    difficulty: int | None,
    visibility: str,
    status: str,
    tags: list[str],
    technologies: list[str],
    evidence_strings: list[str],
    summary: str | None,
    what_happened: str | None,
    fix: str | None,
    lesson: str | None,
    raw_content: str,
    include_empty_sections: bool = False,
) -> str:
    """Serialize a Memory into lossless YAML-frontmatter Markdown."""
    frontmatter: dict[str, Any] = {
        "id": memory_id,
        "type": memory_type,
        "title": title,
        "project": project or "",
        "occurred_at": occurred_at.isoformat(),
        "outcome": outcome,
        "visibility": visibility,
        "status": status,
        "tags": tags,
        "technologies": technologies,
        "evidence": evidence_strings,
    }
    if difficulty is not None:
        frontmatter["difficulty"] = difficulty
    if summary:
        frontmatter["summary"] = summary

    dumped = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    parts = [f"---\n{dumped}\n---\n", f"# {title}\n"]
    if what_happened or include_empty_sections:
        parts.append(f"## What happened\n{(what_happened or '').strip()}\n")
    if fix or include_empty_sections:
        parts.append(f"## Fix\n{(fix or '').strip()}\n")
    if lesson or include_empty_sections:
        parts.append(f"## Lesson\n{(lesson or '').strip()}\n")
    if (raw_content and raw_content.strip()) or include_empty_sections:
        parts.append(f"## Notes\n{(raw_content or '').strip()}\n")
    if evidence_strings:
        ev_lines = "\n".join(f"- {ev}" for ev in evidence_strings)
        parts.append(f"## Evidence\n{ev_lines}\n")
    return "\n".join(parts)


_SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


def _split_markdown_sections(body: str) -> dict[str, str]:
    matches = list(_SECTION_HEADING_RE.finditer(body))
    if not matches:
        return {"notes": body.strip()}
    sections: dict[str, str] = {}
    preamble = body[: matches[0].start()].strip()
    if preamble:
        # Strip top-level `# Title` heading if repeated in body
        preamble_lines = [ln for ln in preamble.splitlines() if not ln.startswith("# ")]
        leftover = "\n".join(preamble_lines).strip()
        if leftover:
            sections["notes"] = leftover

    for idx, match in enumerate(matches):
        name = match.group(1).strip().lower()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        content = body[start:end].strip()
        if content:
            sections[name] = content
    return sections


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def parse_markdown_memory(text: str, source_uri: str | None = None) -> ParsedMemoryDraft:
    """Parse a YAML-frontmatter Markdown document into a ParsedMemoryDraft."""
    stripped = text.lstrip("\ufeff \t\r\n")
    meta: dict[str, Any] = {}
    body = text.strip()

    if stripped.startswith("---"):
        parts = stripped.split("---", 2)
        if len(parts) == 3:
            loaded = yaml.safe_load(parts[1]) or {}
            if isinstance(loaded, dict):
                meta = loaded
            body = parts[2].strip()

    sections = _split_markdown_sections(body)
    what_happened = sections.get("what happened") or sections.get("context")
    fix = sections.get("fix") or sections.get("resolution")
    lesson = sections.get("lesson") or sections.get("reflection")
    notes = sections.get("notes") or sections.get("raw notes") or ""

    title = str(meta.get("title") or "").strip()
    if not title:
        for line in body.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
    if not title:
        first_line = (
            (what_happened or notes or body).splitlines()[0]
            if (what_happened or notes or body)
            else "Untitled memory"
        )
        title = first_line[:90].strip()

    project = str(meta.get("project") or "").strip() or None
    tags = [str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()]
    technologies = [str(t).strip() for t in (meta.get("technologies") or []) if str(t).strip()]

    raw_ev = meta.get("evidence") or []
    evidence: list[EvidenceSpec] = []
    for item in raw_ev:
        item_str = str(item).strip()
        if not item_str or item_str.endswith(":"):
            continue
        evidence.append(parse_evidence_spec(item_str, default_project=project))

    raw_diff = meta.get("difficulty")
    difficulty: int | None = None
    if raw_diff is not None and str(raw_diff).strip() != "":
        try:
            difficulty = max(1, min(5, int(raw_diff)))
        except ValueError:
            difficulty = None

    raw_parts = [p for p in (notes, what_happened, fix, lesson) if p]
    raw_content = notes or "\n\n".join(raw_parts) or title

    return ParsedMemoryDraft(
        title=title,
        raw_content=raw_content,
        memory_type=str(meta.get("type") or MemoryType.LEARNING.value),
        project=project,
        summary=str(meta.get("summary")).strip() if meta.get("summary") else None,
        what_happened=what_happened,
        fix=fix,
        lesson=lesson,
        outcome=str(meta.get("outcome") or Outcome.UNKNOWN.value),
        difficulty=difficulty,
        occurred_at=_coerce_datetime(meta.get("occurred_at") or meta.get("date")),
        source_type=SourceType.MARKDOWN.value if source_uri else SourceType.CLI.value,
        source_uri=source_uri,
        visibility=str(meta.get("visibility") or Visibility.SHAREABLE.value),
        tags=tags,
        technologies=technologies,
        evidence=evidence,
    )
