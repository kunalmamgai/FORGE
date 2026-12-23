"""Localhost-only FastAPI REST server and local web dashboard for Forge."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from forge import __version__
from forge.config import ForgeConfig, load_config
from forge.db.models import Memory, MemoryStatus, MemoryType, Outcome, SourceType, Visibility
from forge.ingest.markdown import export_memories_json, export_memories_markdown
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.retrieval.search import SearchFilters, parse_time_filter
from forge.services.memory_service import HydratedMemory, MemoryService

_STATIC_DIR = Path(__file__).resolve().parent / "static"


class MemoryPayloadRequest(BaseModel):
    """Payload to create or update a memory via the local REST API."""

    title: str
    raw_content: str
    type: str = MemoryType.LEARNING.value
    project: str | None = None
    summary: str | None = None
    what_happened: str | None = None
    fix: str | None = None
    lesson: str | None = None
    outcome: str = Outcome.UNKNOWN.value
    difficulty: int | None = Field(default=None, ge=1, le=5)
    occurred_at: datetime | None = None
    visibility: str = Visibility.SHAREABLE.value
    tags: list[str] = Field(default_factory=list)
    technologies: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)


class AskRequest(BaseModel):
    """Payload for `/ask`."""

    question: str
    project: str | None = None
    since: str | None = None
    until: str | None = None
    limit: int = Field(default=6, ge=1, le=30)


class LinkRequest(BaseModel):
    """Payload to create or remove a MemoryLink."""

    source_id: str
    target_id: str
    link_type: str = "relates_to"
    note: str | None = None


def _parse_optional_time(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    try:
        return parse_time_filter(value, end_of_day=end_of_day)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _serialize_hydrated(
    item: HydratedMemory,
    *,
    superseded_by_override: list[str] | None = None,
) -> dict[str, Any]:
    mem = item.memory
    sup_by = superseded_by_override if superseded_by_override is not None else item.superseded_by
    return {
        "id": mem.id,
        "type": mem.type,
        "title": mem.title,
        "project": mem.project,
        "summary": mem.summary,
        "what_happened": mem.what_happened,
        "fix": mem.fix,
        "lesson": mem.lesson,
        "raw_content": mem.raw_content,
        "outcome": mem.outcome,
        "difficulty": mem.difficulty,
        "occurred_at": mem.occurred_at.isoformat(),
        "created_at": mem.created_at.isoformat(),
        "updated_at": mem.updated_at.isoformat(),
        "source_type": mem.source_type,
        "source_uri": mem.source_uri,
        "status": mem.status,
        "visibility": mem.visibility,
        "tags": mem.tags,
        "citations": item.citation_strings(),
        "superseded_by": sup_by,
        "links": [
            {
                "source_id": lk.source_id,
                "target_id": lk.target_id,
                "link_type": lk.link_type,
                "note": lk.note,
            }
            for lk in item.links
        ],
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
            for a in item.artifacts
        ],
        "entities": [
            {
                "id": ent.id,
                "kind": ent.kind,
                "name": ent.name,
                "relation": link.relation,
                "status": link.status,
            }
            for ent, link in item.entities
        ],
    }


def _to_draft(req: MemoryPayloadRequest) -> ParsedMemoryDraft:
    evidence_specs = [parse_evidence_spec(ev, default_project=req.project) for ev in req.evidence]
    return ParsedMemoryDraft(
        title=req.title,
        raw_content=req.raw_content,
        memory_type=req.type,
        project=req.project,
        summary=req.summary,
        what_happened=req.what_happened,
        fix=req.fix,
        lesson=req.lesson,
        outcome=req.outcome,
        difficulty=req.difficulty,
        occurred_at=req.occurred_at,
        source_type=SourceType.CLI.value,
        visibility=req.visibility,
        tags=req.tags,
        technologies=req.technologies,
        evidence=evidence_specs,
    )


def create_app(
    service: MemoryService | None = None,
    config: ForgeConfig | None = None,
) -> FastAPI:
    """Build the Forge FastAPI application bound to localhost (no wildcard CORS)."""
    svc = service or MemoryService(config or load_config())
    app = FastAPI(
        title="Forge Engineering Memory API",
        version=__version__,
        description="Local-first, evidence-linked personal engineering memory graph.",
    )
    app.state.service = svc

    @app.middleware("http")
    async def require_json_on_mutations(request: Request, call_next):
        """Reject non-JSON mutating requests to guard localhost against browser form/CORS CSRF."""
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return JSONResponse(
                    status_code=415,
                    content={
                        "detail": (
                            "Mutating endpoints strictly require Content-Type: application/json"
                        )
                    },
                )
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        html_path = _STATIC_DIR / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "db_path": str(svc.db.db_path),
            "vec_enabled": svc.db.vec_enabled,
            "embedding_provider": svc.embedding_provider.provider_name,
            "embedding_model": svc.embedding_provider.model_name,
            "llm_provider": svc.llm_provider.provider_name,
        }

    @app.get("/stats")
    def stats() -> dict[str, Any]:
        return asdict(svc.get_stats())

    @app.get("/projects")
    def projects() -> dict[str, Any]:
        with Session(svc.db.engine) as sess:
            rows = sess.exec(
                select(Memory.project).where(
                    Memory.status == MemoryStatus.APPROVED.value,
                    Memory.deleted_at.is_(None),
                )
            ).all()
        counts: dict[str, int] = {}
        for proj in rows:
            if proj:
                counts[proj] = counts.get(proj, 0) + 1
        items = [{"project": p, "count": c} for p, c in sorted(counts.items())]
        return {"count": len(items), "projects": items}

    @app.post("/memories")
    def create_memory(req: MemoryPayloadRequest) -> dict[str, Any]:
        res = svc.add_memory(_to_draft(req))
        return {
            "deduplicated": res.deduplicated,
            "redacted_counts": res.redacted_counts,
            "memory": _serialize_hydrated(res.hydrated),
        }

    @app.get("/memories/{memory_id}")
    def get_memory(memory_id: str) -> dict[str, Any]:
        item = svc.get_memory(memory_id)
        if item is None:
            raise HTTPException(status_code=404, detail=f"Memory '{memory_id}' not found")
        return _serialize_hydrated(item)

    @app.put("/memories/{memory_id}")
    def update_memory(memory_id: str, req: MemoryPayloadRequest) -> dict[str, Any]:
        try:
            res = svc.update_memory(memory_id, _to_draft(req))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "redacted_counts": res.redacted_counts,
            "memory": _serialize_hydrated(res.hydrated),
        }

    @app.delete("/memories/{memory_id}")
    def delete_memory(memory_id: str, hard: bool = Query(default=False)) -> dict[str, str]:
        try:
            svc.delete_memory(memory_id, hard=hard)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "deleted" if hard else "archived", "id": memory_id}

    @app.post("/links")
    def create_link(req: LinkRequest) -> dict[str, Any]:
        try:
            link = svc.link_memories(req.source_id, req.target_id, req.link_type, note=req.note)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "source_id": link.source_id,
            "target_id": link.target_id,
            "link_type": link.link_type,
            "note": link.note,
        }

    @app.delete("/links")
    def delete_link(req: LinkRequest) -> dict[str, str]:
        try:
            svc.unlink_memories(req.source_id, req.target_id, req.link_type)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "status": "unlinked",
            "source_id": req.source_id,
            "target_id": req.target_id,
            "link_type": req.link_type,
        }

    @app.get("/search")
    def search(
        q: str = Query(default=""),
        limit: int = Query(default=10, ge=1, le=50),
        project: str | None = Query(default=None),
        memory_type: str | None = Query(default=None, alias="type"),
        tech: str | None = Query(default=None),
        outcome: str | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
        mode: str = Query(default="hybrid"),
        include_private: bool = Query(default=True),
    ) -> dict[str, Any]:
        since_dt = _parse_optional_time(since)
        until_dt = _parse_optional_time(until, end_of_day=True)
        vis = (
            (Visibility.SHAREABLE.value, Visibility.PRIVATE.value)
            if include_private
            else (Visibility.SHAREABLE.value,)
        )
        filters = SearchFilters(
            project=project,
            memory_type=memory_type,
            tech=tech,
            outcome=outcome,
            since=since_dt,
            until=until_dt,
            statuses=(MemoryStatus.APPROVED.value,),
            visibilities=vis,
        )
        hits = svc.search(q, limit=limit, filters=filters, mode=mode, caller="web")
        return {
            "query": q,
            "count": len(hits),
            "results": [
                {
                    "score": hit.score,
                    "breakdown": asdict(hit.breakdown),
                    "memory": _serialize_hydrated(
                        HydratedMemory(
                            memory=hit.memory,
                            artifacts=hit.artifacts,
                            entities=hit.entities,
                        ),
                        superseded_by_override=hit.superseded_by,
                    ),
                }
                for hit in hits
            ],
        }

    @app.post("/ask")
    def ask(req: AskRequest) -> dict[str, Any]:
        since_dt = _parse_optional_time(req.since)
        until_dt = _parse_optional_time(req.until, end_of_day=True)
        try:
            resp = svc.ask(
                req.question,
                limit=req.limit,
                project=req.project,
                since=since_dt,
                until=until_dt,
                caller="web",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "question": resp.question,
            "mode": resp.mode,
            "answer": resp.answer,
            "evidence_coverage_pct": resp.evidence_coverage_pct,
            "citations": resp.citations,
        }

    @app.get("/timeline/{project}")
    def timeline(
        project: str,
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        since_dt = _parse_optional_time(since)
        until_dt = _parse_optional_time(until, end_of_day=True)
        items = svc.get_project_timeline(project, since=since_dt, until=until_dt, limit=limit)
        return {
            "project": project,
            "count": len(items),
            "events": [_serialize_hydrated(item) for item in items],
        }

    @app.get("/skills")
    def skills(
        skill: str | None = Query(default=None),
        weak_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        items = svc.get_skill_profile(skill=skill, weak_only=weak_only)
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
                    "last_used_at": s.last_used_at.isoformat() if s.last_used_at else None,
                    "evidence_citations": s.evidence_citations,
                    "weakness_score": s.weakness_score,
                }
                for s in items
            ],
        }

    @app.get("/drafts")
    def drafts() -> dict[str, Any]:
        items = svc.list_drafts()
        return {"count": len(items), "drafts": [_serialize_hydrated(i) for i in items]}

    @app.post("/drafts/{memory_id}/confirm")
    def confirm_draft(memory_id: str) -> dict[str, Any]:
        try:
            item = svc.confirm_draft(memory_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _serialize_hydrated(item)

    @app.post("/drafts/{memory_id}/reject")
    def reject_draft(memory_id: str) -> dict[str, str]:
        try:
            svc.reject_draft(memory_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "archived", "id": memory_id}

    @app.get("/export")
    def export(
        fmt: str = Query(default="markdown", alias="format"),
        project: str | None = Query(default=None),
        include_private: bool = Query(default=False),
    ):
        if fmt == "json":
            text, _count = export_memories_json(
                svc.db, project=project, include_private=include_private
            )
            return PlainTextResponse(text, media_type="application/json")
        text, _count = export_memories_markdown(
            svc.db, project=project, include_private=include_private
        )
        return PlainTextResponse(text, media_type="text/markdown")

    return app
