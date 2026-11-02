"""Markdown and JSON export and Markdown import helpers."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from forge.db.engine import DatabaseManager
from forge.db.models import (
    Artifact,
    Entity,
    EntityKind,
    EntityLinkStatus,
    Memory,
    MemoryArtifact,
    MemoryEntity,
    MemoryStatus,
    Visibility,
)
from forge.ingest.normalize import ParsedMemoryDraft, parse_markdown_memory, render_memory_markdown


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return slug[:48] or "memory"


def _format_artifact_citation(art: Artifact) -> str:
    if art.kind == "commit" and art.sha:
        prefix = f"{art.repo}@" if art.repo else ""
        return f"commit:{prefix}{art.sha[:7]}"
    if art.kind in {"pull_request", "issue"} and art.external_id:
        return art.uri or f"{art.kind}:{art.external_id}"
    if art.kind == "file" and (art.external_id or art.uri):
        return f"file:{art.external_id or art.uri}"
    if art.uri:
        return art.uri
    return f"{art.kind}:{art.external_id or art.id}"


def _allowed_visibilities(include_private: bool, include_sensitive: bool) -> list[str]:
    vis = [Visibility.SHAREABLE.value]
    if include_private:
        vis.append(Visibility.PRIVATE.value)
    if include_sensitive:
        vis.append(Visibility.SENSITIVE.value)
    return vis
