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
    if art.external_id and art.external_id.startswith(f"{art.kind}:"):
        return art.external_id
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
                Memory.deleted_at.is_(None),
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


def export_memories_markdown(
    db: DatabaseManager,
    *,
    output_path: Path | None = None,
    project: str | None = None,
    include_private: bool = False,
    include_sensitive: bool = False,
    include_drafts: bool = False,
) -> tuple[str, int]:
    """Export memories as Markdown (single bundle or per-memory files if output_path is a dir)."""
    records = _load_export_records(
        db,
        project=project,
        include_private=include_private,
        include_sensitive=include_sensitive,
        include_drafts=include_drafts,
    )
    rendered_docs: list[tuple[dict[str, Any], str]] = []
    for rec in records:
        mem: Memory = rec["memory"]
        md = render_memory_markdown(
            memory_id=mem.id,
            title=mem.title,
            memory_type=mem.type,
            project=mem.project,
            occurred_at=mem.occurred_at,
            outcome=mem.outcome,
            difficulty=mem.difficulty,
            visibility=mem.visibility,
            status=mem.status,
            tags=mem.tags,
            technologies=rec["technologies"],
            evidence_strings=rec["evidence_strings"],
            summary=mem.summary,
            what_happened=mem.what_happened,
            fix=mem.fix,
            lesson=mem.lesson,
            raw_content=mem.raw_content,
        )
        rendered_docs.append((rec, md))

    if output_path is not None:
        if output_path.suffix.lower() == ".md":
            output_path.parent.mkdir(parents=True, exist_ok=True)
            combined = "\n\n<!-- forge-memory-separator -->\n\n".join(md for _, md in rendered_docs)
            output_path.write_text(combined, encoding="utf-8")
        else:
            output_path.mkdir(parents=True, exist_ok=True)
            for rec, md in rendered_docs:
                mem = rec["memory"]
                fname = f"{mem.occurred_at.strftime('%Y-%m-%d')}_{mem.id}_{_slugify(mem.title)}.md"
                (output_path / fname).write_text(md, encoding="utf-8")

    bundle = "\n\n---\n\n".join(md for _, md in rendered_docs)
    return bundle, len(rendered_docs)


def export_memories_json(
    db: DatabaseManager,
    *,
    output_path: Path | None = None,
    project: str | None = None,
    include_private: bool = False,
    include_sensitive: bool = False,
    include_drafts: bool = False,
) -> tuple[str, int]:
    """Export memories, artifacts, and confirmed entities as structured JSON."""
    records = _load_export_records(
        db,
        project=project,
        include_private=include_private,
        include_sensitive=include_sensitive,
        include_drafts=include_drafts,
    )
    payload = []
    for rec in records:
        mem: Memory = rec["memory"]
        payload.append(
            {
                "id": mem.id,
                "type": mem.type,
                "title": mem.title,
                "project": mem.project,
                "occurred_at": mem.occurred_at.isoformat(),
                "created_at": mem.created_at.isoformat(),
                "outcome": mem.outcome,
                "difficulty": mem.difficulty,
                "visibility": mem.visibility,
                "status": mem.status,
                "tags": mem.tags,
                "summary": mem.summary,
                "what_happened": mem.what_happened,
                "fix": mem.fix,
                "lesson": mem.lesson,
                "raw_content": mem.raw_content,
                "artifacts": [
                    {
                        "id": a.id,
                        "kind": a.kind,
                        "repo": a.repo,
                        "sha": a.sha,
                        "external_id": a.external_id,
                        "uri": a.uri,
                        "author": a.author,
                    }
                    for a in rec["artifacts"]
                ],
                "entities": [
                    {
                        "id": e.id,
                        "kind": e.kind,
                        "name": e.name,
                        "relation": link.relation,
                        "weight": link.weight,
                    }
                    for e, link in rec["entities"]
                ],
            }
        )
    text = json.dumps({"memories": payload, "count": len(payload)}, indent=2)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(text, encoding="utf-8")
    return text, len(payload)


def import_markdown_path(path: Path) -> list[ParsedMemoryDraft]:
    """Read one Markdown file or recursively read `.md` files in a directory."""
    files = [path] if path.is_file() else sorted(path.rglob("*.md"))
    drafts: list[ParsedMemoryDraft] = []
    for fpath in files:
        content = fpath.read_text(encoding="utf-8")
        chunks = [c.strip() for c in content.split("<!-- forge-memory-separator -->") if c.strip()]
        for chunk in chunks:
            drafts.append(parse_markdown_memory(chunk, source_uri=fpath.resolve().as_uri()))
    return drafts
