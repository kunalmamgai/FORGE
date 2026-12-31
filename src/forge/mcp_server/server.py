"""Read-only Model Context Protocol (MCP) stdio server for Forge."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from sqlmodel import Session, select

from forge import __version__
from forge.config import ForgeConfig, load_config
from forge.db.models import (
    ArtifactKind,
    Entity,
    EntityKind,
    EntityLinkStatus,
    Memory,
    MemoryStatus,
    MemoryType,
    Outcome,
    SourceType,
    Visibility,
)
from forge.ingest.markdown import _format_artifact_citation
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.retrieval.search import SearchFilters, SearchHit
from forge.services.memory_service import HydratedMemory, MemoryService

MCP_ALLOWED_VISIBILITIES: tuple[str, ...] = (Visibility.SHAREABLE.value,)
MCP_ALLOWED_STATUSES: tuple[str, ...] = (MemoryStatus.APPROVED.value,)

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_PROPOSE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _format_hydrated_for_mcp(item: HydratedMemory) -> dict[str, Any]:
    mem = item.memory
    return {
        "id": mem.id,
        "type": mem.type,
        "title": mem.title,
        "project": mem.project,
        "occurred_at": mem.occurred_at.date().isoformat(),
        "outcome": mem.outcome,
        "difficulty": mem.difficulty,
        "summary": mem.summary,
        "what_happened": mem.what_happened,
        "fix": mem.fix,
        "lesson": mem.lesson,
        "raw_content": mem.raw_content,
        "tags": mem.tags,
        "citations": item.citation_strings(),
        "superseded_by": item.superseded_by,
        "stale_warnings": item.stale_warnings,
        "artifacts": [
            {
                "kind": a.kind,
                "repo": a.repo,
                "sha": a.sha,
                "external_id": a.external_id,
                "uri": a.uri,
            }
            for a in item.artifacts
        ],
        "entities": [
            {"kind": ent.kind, "name": ent.name, "relation": link.relation}
            for ent, link in item.entities
        ],
    }


def _format_hit_for_mcp(hit: SearchHit) -> dict[str, Any]:
    mem = hit.memory
    citations = [_format_artifact_citation(a) for a in hit.artifacts]
    if not citations and mem.source_uri:
        citations = [mem.source_uri]
    return {
        "id": mem.id,
        "type": mem.type,
        "title": mem.title,
        "project": mem.project,
        "occurred_at": mem.occurred_at.date().isoformat(),
        "outcome": mem.outcome,
        "score": hit.score,
        "summary": mem.summary,
        "what_happened": mem.what_happened,
        "fix": mem.fix,
        "lesson": mem.lesson,
        "tags": mem.tags,
        "citations": citations,
        "superseded_by": hit.superseded_by,
        "stale_warnings": hit.stale_warnings,
        "entities": [
            {"kind": ent.kind, "name": ent.name, "relation": link.relation}
            for ent, link in hit.entities
        ],
    }


def _resolve_propose_project(
    svc: MemoryService,
    raw_project: str | None,
    artifacts: list[str] | None,
) -> str | None:
    """Normalize explicit project or infer from `repo:`/`commit:` with canonical casing."""
    candidate = raw_project.strip() if raw_project and raw_project.strip() else None
    if candidate is None:
        for raw_ev in artifacts or []:
            ev_text = str(raw_ev).strip()
            if not ev_text:
                continue
            spec = parse_evidence_spec(ev_text, default_project=None)
            if (
                spec.kind in {ArtifactKind.COMMIT.value, ArtifactKind.REPO.value}
                and spec.repo
                and spec.repo.strip()
            ):
                candidate = spec.repo.strip()
                break
    if candidate is None:
        return None

    low = candidate.lower()
    with Session(svc.db.engine) as sess:
        existing_ent = sess.exec(
            select(Entity).where(
                Entity.kind == EntityKind.PROJECT.value,
                Entity.canonical_name == low,
            )
        ).first()
        if existing_ent is not None:
            return existing_ent.name
        existing_projects = sess.exec(
            select(Memory.project).where(
                Memory.deleted_at.is_(None),
                Memory.project.is_not(None),
            )
        ).all()
        for proj in existing_projects:
            if proj and proj.strip().lower() == low:
                return proj.strip()
    return candidate


def create_mcp_server(
    service: MemoryService | None = None,
    config: ForgeConfig | None = None,
) -> MCPServer:
    """Create a read-only Forge MCP server enforcing `approved` + `shareable` access."""
    svc = service or MemoryService(config or load_config())
    mcp = MCPServer(
        "forge",
        title="Forge Engineering Memory",
        description="Evidence-linked engineering memory graph with draft-only MCP proposals.",
        instructions=(
            "Use the read-only tools to inspect approved engineering history, past bugs, "
            "architecture decisions, and skill evidence. Always cite returned memory IDs and "
            "source artifacts. When capturing a new engineering insight or fix via propose_memory, "
            "it enters as a draft awaiting explicit user confirmation."
        ),
        version=__version__,
    )

    @mcp.tool(name="search_memories", annotations=_READ_ONLY_ANNOTATIONS)
    def search_memories(
        query: str,
        project: str | None = None,
        memory_type: str | None = None,
        tech: str | None = None,
        outcome: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        """Search approved, shareable engineering memories via hybrid retrieval."""
        clamped_limit = max(1, min(limit, 25))
        filters = SearchFilters(
            project=project,
            memory_type=memory_type,
            tech=tech,
            outcome=outcome,
            statuses=MCP_ALLOWED_STATUSES,
            visibilities=MCP_ALLOWED_VISIBILITIES,
        )
        hits = svc.search(
            query,
            limit=clamped_limit,
            filters=filters,
            mode="hybrid",
            caller="mcp",
        )
        return {
            "query": query,
            "count": len(hits),
            "memories": [_format_hit_for_mcp(h) for h in hits],
        }

    @mcp.tool(name="get_memory", annotations=_READ_ONLY_ANNOTATIONS)
    def get_memory(memory_id: str) -> dict[str, Any]:
        """Fetch full details, reflection, and source artifacts for one shareable memory ID."""
        item = svc.get_memory(
            memory_id,
            allowed_visibilities=MCP_ALLOWED_VISIBILITIES,
            allowed_statuses=MCP_ALLOWED_STATUSES,
            include_proposed_entities=False,
        )
        if item is None:
            return {
                "found": False,
                "error": (
                    f"Memory '{memory_id}' not found or restricted by visibility/status policy."
                ),
            }
        return {"found": True, "memory": _format_hydrated_for_mcp(item)}

    @mcp.tool(name="get_project_timeline", annotations=_READ_ONLY_ANNOTATIONS)
    def get_project_timeline(project: str, limit: int = 25) -> dict[str, Any]:
        """Retrieve chronological build, bug, and decision memories for a project."""
        clamped_limit = max(1, min(limit, 100))
        items = svc.get_project_timeline(
            project,
            visibilities=MCP_ALLOWED_VISIBILITIES,
            limit=clamped_limit,
        )
        return {
            "project": project,
            "count": len(items),
            "timeline": [_format_hydrated_for_mcp(item) for item in items],
        }

    @mcp.tool(name="get_skill_profile", annotations=_READ_ONLY_ANNOTATIONS)
    def get_skill_profile(skill: str | None = None, weak_only: bool = False) -> dict[str, Any]:
        """Inspect verified technology/skill usage, failure counts, and supporting evidence."""
        items = svc.get_skill_profile(
            skill=skill,
            weak_only=weak_only,
            visibilities=MCP_ALLOWED_VISIBILITIES,
        )
        return {
            "count": len(items),
            "skills": [
                {
                    "name": s.name,
                    "kind": s.kind,
                    "memory_count": s.memory_count,
                    "failure_count": s.failure_count,
                    "solved_count": s.solved_count,
                    "projects": s.projects,
                    "last_used_at": s.last_used_at.date().isoformat() if s.last_used_at else None,
                    "weakness_score": s.weakness_score,
                    "evidence_citations": s.evidence_citations,
                }
                for s in items
            ],
        }

    @mcp.tool(name="find_related_failures", annotations=_READ_ONLY_ANNOTATIONS)
    def find_related_failures(topic: str, limit: int = 8) -> dict[str, Any]:
        """Find past bugs, failed approaches, and lessons learned related to a topic."""
        clamped_limit = max(1, min(limit, 25))
        hits = svc.find_related_failures(
            topic,
            limit=clamped_limit,
            visibilities=MCP_ALLOWED_VISIBILITIES,
            caller="mcp",
        )
        return {
            "topic": topic,
            "count": len(hits),
            "failures": [_format_hit_for_mcp(h) for h in hits],
        }

    @mcp.tool(name="propose_memory", annotations=_PROPOSE_ANNOTATIONS)
    def propose_memory(
        title: str,
        memory_type: str = MemoryType.LEARNING.value,
        project: str | None = None,
        what_happened: str | None = None,
        fix: str | None = None,
        lesson: str | None = None,
        outcome: str | None = None,
        artifacts: list[str] | None = None,
        technologies: list[str] | None = None,
        tags: list[str] | None = None,
        raw_content: str | None = None,
    ) -> dict[str, Any]:
        """Submit a structured engineering memory draft for human review (`status='draft'`)."""
        valid_types = {t.value for t in MemoryType}
        resolved_type = memory_type if memory_type in valid_types else MemoryType.LEARNING.value
        valid_outcomes = {o.value for o in Outcome}
        norm_outcome = outcome.strip().lower() if outcome and outcome.strip() else ""
        if norm_outcome in valid_outcomes:
            resolved_outcome = norm_outcome
        elif fix and fix.strip():
            resolved_outcome = Outcome.SOLVED.value
        else:
            resolved_outcome = Outcome.UNKNOWN.value

        resolved_project = _resolve_propose_project(svc, project, artifacts)
        ev_specs = [
            parse_evidence_spec(str(ev), default_project=resolved_project)
            for ev in (artifacts or [])
            if str(ev).strip()
        ]
        if resolved_project:
            for spec in ev_specs:
                if spec.repo and spec.repo.strip().lower() == resolved_project.lower():
                    spec.repo = resolved_project
        resolved_raw = raw_content.strip() if raw_content and raw_content.strip() else title.strip()

        draft = ParsedMemoryDraft(
            title=title.strip(),
            raw_content=resolved_raw,
            memory_type=resolved_type,
            project=resolved_project,
            what_happened=what_happened,
            fix=fix,
            lesson=lesson,
            outcome=resolved_outcome,
            source_type=SourceType.MCP.value,
            visibility=Visibility.SHAREABLE.value,
            tags=[str(t).strip() for t in (tags or []) if str(t).strip()],
            technologies=[str(t).strip() for t in (technologies or []) if str(t).strip()],
            evidence=ev_specs,
        )
        res = svc.add_memory(
            draft,
            status=MemoryStatus.DRAFT.value,
            entity_status=EntityLinkStatus.PROPOSED.value,
            entity_source="mcp",
            deduplicate=True,
        )
        mem = res.hydrated.memory
        potential_dups = svc.find_potential_duplicates(res.hydrated)
        if res.deduplicated:
            msg = f"Existing {mem.status} memory matched by content hash."
        else:
            msg = (
                f"Draft created. Confirm with `forge-vault confirm {mem.id}` "
                "to make it searchable."
            )
            if potential_dups:
                top_dup = potential_dups[0]
                msg += (
                    f" Note: {len(potential_dups)} possible duplicate(s) detected "
                    f"(closest: {top_dup['id']} '{top_dup['title']}')."
                )
        return {
            "memory_id": mem.id,
            "status": mem.status,
            "outcome": mem.outcome,
            "deduplicated": res.deduplicated,
            "redacted_counts": res.redacted_counts,
            "potential_duplicates": potential_dups,
            "message": msg,
        }

    return mcp
