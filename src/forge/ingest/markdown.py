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


def _load_export_records(
    db: DatabaseManager,
    *,
    project: str | None = None,
    include_private: bool = False,
    include_sensitive: bool = False,
    include_drafts: bool = False,
) -> list[dict[str, Any]]:
    visibilities = _allowed_visibilities(include_private, include_sensitive)
    statuses = [MemoryStatus.APPROVED.value]
    if include_drafts:
        statuses.append(MemoryStatus.DRAFT.value)

    with Session(db.engine) as sess:
        stmt = (
            select(Memory)
            .where(
                Memory.visibility.in_(visibilities),
                Memory.status.in_(statuses),
            )
            .order_by(Memory.occurred_at.desc())
        )
        if project:
            stmt = stmt.where(Memory.project == project)
        memories = list(sess.exec(stmt).all())
        if not memories:
            return []

        ids = [m.id for m in memories]
        art_rows = sess.exec(
            select(MemoryArtifact.memory_id, Artifact)
            .join(Artifact, Artifact.id == MemoryArtifact.artifact_id)
            .where(MemoryArtifact.memory_id.in_(ids))
        ).all()
        ent_rows = sess.exec(
            select(MemoryEntity.memory_id, Entity, MemoryEntity)
            .join(Entity, Entity.id == MemoryEntity.entity_id)
            .where(
                MemoryEntity.memory_id.in_(ids),
                MemoryEntity.status == EntityLinkStatus.CONFIRMED.value,
            )
        ).all()

    art_map: dict[str, list[Artifact]] = {}
    for mid, art in art_rows:
        art_map.setdefault(mid, []).append(art)

    ent_map: dict[str, list[tuple[Entity, MemoryEntity]]] = {}
    for mid, ent, link in ent_rows:
        ent_map.setdefault(mid, []).append((ent, link))

    records: list[dict[str, Any]] = []
    for mem in memories:
        arts = art_map.get(mem.id, [])
        ents = ent_map.get(mem.id, [])
        techs = [ent.name for ent, _link in ents if ent.kind == EntityKind.TECHNOLOGY.value]
        ev_strings = [_format_artifact_citation(a) for a in arts]
        records.append(
            {
                "memory": mem,
                "artifacts": arts,
                "entities": ents,
                "technologies": techs,
                "evidence_strings": ev_strings,
            }
        )
    return records
