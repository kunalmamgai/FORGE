"""Localhost-only FastAPI REST server and local web dashboard for Forge."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from forge import __version__
from forge.config import ForgeConfig, load_config
from forge.db.models import Memory, MemoryStatus, MemoryType, Outcome, SourceType, Visibility
from forge.ingest.hooks import (
    inspect_git_hook,
    install_git_hook,
    normalize_hook_repo_path,
    resolve_hook_log_path,
)
from forge.ingest.markdown import export_memories_json, export_memories_markdown
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.providers.embeddings import NullEmbeddingProvider
from forge.retrieval.search import HybridRetriever, SearchFilters, parse_time_filter
from forge.services.eval import EvalReport, run_eval_file
from forge.services.memory_service import _UNSET, HydratedMemory, MemoryService

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class MemoryPayloadRequest(BaseModel):
    """Payload to create or replace a memory via the local REST API."""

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


class MemoryPatchRequest(BaseModel):
    """Partial update payload for `PATCH /api/memories/{memory_id}`."""

    title: str | None = None
    raw_content: str | None = None
    type: str | None = None
    project: str | None = None
    summary: str | None = None
    what_happened: str | None = None
    fix: str | None = None
    lesson: str | None = None
    outcome: str | None = None
    difficulty: int | None = Field(default=None, ge=1, le=5)
    visibility: str | None = None
    tags: list[str] | None = None
    technologies: list[str] | None = None
    evidence: list[str] | None = None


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


class MemoryLinkCreateRequest(BaseModel):
    """Payload for `POST /api/memories/{memory_id}/links`."""

    target_id: str
    relation: str = "relates_to"
    note: str | None = None


class RepairRequest(BaseModel):
    """Payload for `POST /api/ops/repair`."""

    dry_run: bool = False


class BackupRequest(BaseModel):
    """Payload for `POST /api/ops/backup`."""

    out_dir: str | None = None
    include_sensitive: bool = False


class EvalRequest(BaseModel):
    """Payload for `POST /api/ops/eval`."""

    eval_path: str | None = None
    compare_fts: bool = True


class HookInstallRequest(BaseModel):
    """Payload for `POST /api/hooks/install`."""

    repo_path: str
    project: str | None = None


class EntityMergeRequest(BaseModel):
    """Payload for `POST /api/entities/merge`."""

    source: str
    target: str
    kind: str = "technology"


class BulkDraftReviewRequest(BaseModel):
    """Payload for `POST /api/drafts/bulk`."""

    memory_ids: list[str]
    action: str


def _is_allowed_loopback_origin(header_value: str) -> bool:
    cleaned = header_value.strip()
    if not cleaned or cleaned.lower() == "null":
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in _LOOPBACK_HOSTS


def _parse_optional_time(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    try:
        return parse_time_filter(value, end_of_day=end_of_day)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _read_hook_log_tail(log_path: Path, max_lines: int = 30) -> tuple[bool, list[str]]:
    if not log_path.exists() or not log_path.is_file():
        return False, []
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return True, lines[-max_lines:]


def _latest_backup_info(backup_dir: Path) -> tuple[str | None, str | None, int | None]:
    if not backup_dir.exists() or not backup_dir.is_dir():
        return None, None, None
    snapshots = [p for p in backup_dir.glob("forge-backup-*.db") if p.is_file()]
    if not snapshots:
        return None, None, None
    newest = max(snapshots, key=lambda p: (p.stat().st_mtime, p.name))
    st = newest.stat()
    stamp = datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat()
    return stamp, newest.name, st.st_size


def _serialize_eval_report(report: EvalReport) -> dict[str, Any]:
    misses = [
        {
            "query": c.query,
            "matched_rank": c.matched_rank,
            "expected_ids": c.expected_ids,
            "top_hit_id": c.top_hit_id,
            "top_hit_title": c.top_hit_title,
        }
        for c in report.cases
        if c.matched_rank != 1
    ]
    return {
        "total_cases": report.total_cases,
        "hit_at_1": report.hit_at_1,
        "hit_at_5": report.hit_at_5,
        "hit_at_10": report.hit_at_10,
        "mrr": report.mrr,
        "evidence_rate": report.evidence_rate,
        "p50_latency_ms": report.p50_latency_ms,
        "p95_latency_ms": report.p95_latency_ms,
        "misses": misses,
    }


def _serialize_hydrated(
    item: HydratedMemory,
    *,
    superseded_by_override: list[str] | None = None,
    stale_warnings_override: list[str] | None = None,
) -> dict[str, Any]:
    mem = item.memory
    sup_by = superseded_by_override if superseded_by_override is not None else item.superseded_by
    stale_list = (
        stale_warnings_override if stale_warnings_override is not None else item.stale_warnings
    )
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
        "auto_imported_commit": mem.type == MemoryType.COMMIT.value,
        "tags": mem.tags,
        "citations": item.citation_strings(),
        "superseded_by": sup_by,
        "stale_warnings": stale_list,
        "potential_duplicates": item.potential_duplicates,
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
    async def require_json_and_loopback_origin(request: Request, call_next):
        """Restrict mutating routes to same-machine origins and `application/json` payloads."""
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            for hdr_name in ("origin", "referer"):
                hdr_val = request.headers.get(hdr_name)
                if hdr_val is not None and not _is_allowed_loopback_origin(hdr_val):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Cross-origin requests are restricted to localhost."},
                    )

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

    @app.patch("/api/memories/{memory_id}")
    def patch_memory(memory_id: str, req: MemoryPatchRequest) -> dict[str, Any]:
        fields = req.model_fields_set
        existing = svc.get_memory(memory_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"Memory '{memory_id}' not found")

        eff_project = (
            req.project.strip() or None
            if ("project" in fields and isinstance(req.project, str))
            else (None if "project" in fields else existing.memory.project)
        )
        ev_arg: Any = _UNSET
        if "evidence" in fields:
            ev_arg = [
                parse_evidence_spec(ev, default_project=eff_project)
                for ev in (req.evidence or [])
                if ev and ev.strip()
            ]
        try:
            res = svc.patch_memory(
                memory_id,
                title=req.title if "title" in fields else _UNSET,
                raw_content=req.raw_content if "raw_content" in fields else _UNSET,
                memory_type=req.type if "type" in fields else _UNSET,
                project=req.project if "project" in fields else _UNSET,
                summary=req.summary if "summary" in fields else _UNSET,
                what_happened=req.what_happened if "what_happened" in fields else _UNSET,
                fix=req.fix if "fix" in fields else _UNSET,
                lesson=req.lesson if "lesson" in fields else _UNSET,
                outcome=req.outcome if "outcome" in fields else _UNSET,
                difficulty=req.difficulty if "difficulty" in fields else _UNSET,
                visibility=req.visibility if "visibility" in fields else _UNSET,
                tags=req.tags if "tags" in fields else _UNSET,
                technologies=req.technologies if "technologies" in fields else _UNSET,
                evidence=ev_arg,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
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

    @app.post("/api/memories/{memory_id}/links")
    def create_memory_link(memory_id: str, req: MemoryLinkCreateRequest) -> dict[str, Any]:
        relation = (req.relation or "").strip().lower()
        if relation not in {"supersedes", "relates_to"}:
            raise HTTPException(
                status_code=400,
                detail="Relation must be either 'supersedes' or 'relates_to'.",
            )
        target_id = req.target_id.strip()
        if not target_id:
            raise HTTPException(status_code=400, detail="target_id is required.")
        try:
            link = svc.link_memories(memory_id, target_id, relation, note=req.note)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "source_id": link.source_id,
            "target_id": link.target_id,
            "relation": link.link_type,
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
        status: str | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
        mode: str = Query(default="hybrid"),
        include_private: bool = Query(default=True),
    ) -> dict[str, Any]:
        since_dt = _parse_optional_time(since)
        until_dt = _parse_optional_time(until, end_of_day=True)
        norm_status = (status or MemoryStatus.APPROVED.value).strip().lower()
        if norm_status == "approved":
            statuses: tuple[str, ...] = (MemoryStatus.APPROVED.value,)
        elif norm_status == "draft":
            statuses = (MemoryStatus.DRAFT.value,)
        elif norm_status == "all":
            statuses = (MemoryStatus.APPROVED.value, MemoryStatus.DRAFT.value)
        else:
            raise HTTPException(
                status_code=400,
                detail="Invalid status filter. Use 'approved', 'draft', or 'all'.",
            )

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
            statuses=statuses,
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
                        stale_warnings_override=hit.stale_warnings,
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

    @app.post("/api/drafts/bulk")
    def bulk_drafts(req: BulkDraftReviewRequest) -> dict[str, Any]:
        try:
            res = svc.bulk_review_drafts(req.memory_ids, action=req.action)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return asdict(res)

    @app.post("/api/memories/{memory_id}/ack-stale")
    def ack_stale_memory(memory_id: str) -> dict[str, str]:
        try:
            stamp = svc.acknowledge_stale_memory(memory_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"id": memory_id, "acknowledged_at": stamp, "status": "fresh"}

    @app.get("/api/health/stale")
    def api_health_stale() -> dict[str, Any]:
        items = svc.get_stale_memories()
        return {"count": len(items), "stale_memories": items}

    @app.get("/api/activity")
    def api_activity(
        caller: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        norm_caller = caller.strip().lower() if caller and caller.strip() else None
        items = svc.get_search_activity(caller=norm_caller, limit=limit)
        return {
            "count": len(items),
            "activity": [
                {
                    "id": item.id,
                    "query": item.query,
                    "mode": item.mode,
                    "caller": item.caller,
                    "latency_ms": item.latency_ms,
                    "result_count": item.result_count,
                    "top_score": item.top_score,
                    "top_result_has_evidence": item.top_result_has_evidence,
                    "created_at": item.created_at.isoformat(),
                    "returned_memories": item.returned_memories,
                }
                for item in items
            ],
        }

    @app.get("/api/health/vault")
    def api_health_vault() -> dict[str, Any]:
        s = svc.get_stats()
        db_file = svc.db.db_path
        wal_file = Path(f"{db_file}-wal")
        db_size = db_file.stat().st_size if db_file.exists() else 0
        wal_size = wal_file.stat().st_size if wal_file.exists() else 0

        backup_dir = (Path.home() / "forge-backups").resolve()
        last_backup_at, last_backup_file, last_backup_bytes = _latest_backup_info(backup_dir)

        hook_log_path = resolve_hook_log_path(svc.config.resolved_home())
        hook_log_exists, hook_log_tail = _read_hook_log_tail(hook_log_path, max_lines=30)

        return {
            "version": __version__,
            "schema_version": svc.db.get_meta("schema_version") or "unknown",
            "total_memories": s.total_memories,
            "approved": s.approved_memories,
            "drafts": s.draft_memories,
            "indexed_vectors": s.indexed_vectors,
            "vector_drift": s.approved_memories - s.indexed_vectors,
            "total_artifacts": s.total_artifacts,
            "total_entities": s.total_entities,
            "evidence_coverage_pct": s.evidence_coverage_pct,
            "projects_count": s.projects_count,
            "skills_count": s.skills_count,
            "active_days": s.active_days,
            "search_count": s.search_count,
            "p50_latency_ms": s.p50_latency_ms,
            "p95_latency_ms": s.p95_latency_ms,
            "active_embedding_model": s.active_embedding_model,
            "vec_enabled": svc.db.vec_enabled,
            "db_path": str(db_file),
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "backup_dir": str(backup_dir),
            "last_backup_at": last_backup_at,
            "last_backup_file": last_backup_file,
            "last_backup_bytes": last_backup_bytes,
            "hook_log_path": str(hook_log_path),
            "hook_log_exists": hook_log_exists,
            "hook_log_tail": hook_log_tail,
        }

    @app.post("/api/ops/repair")
    def api_ops_repair(req: RepairRequest) -> dict[str, Any]:
        return asdict(svc.repair_index(dry_run=req.dry_run))

    @app.post("/api/ops/backup")
    def api_ops_backup(req: BackupRequest) -> dict[str, Any]:
        out_dir = (
            Path(req.out_dir.strip()).expanduser()
            if req.out_dir and req.out_dir.strip()
            else (Path.home() / "forge-backups")
        )
        summary = svc.create_backup(out_dir, include_sensitive=req.include_sensitive)
        return {
            "sqlite_path": str(summary.sqlite_path),
            "filename": summary.sqlite_path.name,
            "markdown_dir": str(summary.markdown_dir),
            "size_bytes": summary.size_bytes,
            "memory_count": summary.memory_count,
            "exported_markdown_count": summary.exported_markdown_count,
        }

    @app.post("/api/ops/eval")
    def api_ops_eval(req: EvalRequest) -> dict[str, Any]:
        target = (
            Path(req.eval_path.strip()).expanduser()
            if req.eval_path and req.eval_path.strip()
            else (svc.config.resolved_home() / "eval_questions.json")
        )
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"Eval dataset not found: {target}")
        if not target.is_file():
            raise HTTPException(status_code=400, detail=f"Eval path is not a file: {target}")

        try:
            hybrid_report = run_eval_file(svc.retriever, target)
            fts_payload: dict[str, Any] | None = None
            if req.compare_fts:
                fts_retriever = HybridRetriever(
                    svc.db,
                    NullEmbeddingProvider(),
                    svc.config.retrieval,
                    entity_aliases=svc.config.entities.aliases,
                )
                fts_payload = _serialize_eval_report(run_eval_file(fts_retriever, target))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid eval dataset: {exc}") from exc

        return {
            "eval_path": str(target.resolve()),
            "hybrid": _serialize_eval_report(hybrid_report),
            "fts_only": fts_payload,
        }

    @app.get("/api/hooks/status")
    def api_hooks_status(paths: list[str] | None = Query(default=None)) -> dict[str, Any]:
        reg_entries = svc.repo_registry.list_repos()
        registered_paths = [e.path for e in reg_entries]
        raw_paths: list[str] = []
        seen_low: set[str] = set()

        def _append_path(raw_val: str) -> None:
            cleaned = raw_val.strip()
            if cleaned and cleaned.lower() not in seen_low:
                seen_low.add(cleaned.lower())
                raw_paths.append(cleaned)

        for rp in registered_paths:
            _append_path(rp)
        for entry in paths or []:
            for part in entry.split(","):
                _append_path(part)

        repos: list[dict[str, Any]] = []
        for raw_p in raw_paths:
            st = inspect_git_hook(raw_p)
            repos.append(
                {
                    "input_path": raw_p,
                    "repo_path": str(st.repo_path),
                    "repo_root": str(st.repo_root) if st.repo_root else None,
                    "hook_path": str(st.hook_path) if st.hook_path else None,
                    "status": st.status,
                    "stale_lock": st.stale_lock,
                    "has_other_hooks": st.has_other_hooks,
                    "command_preview": st.command_preview,
                    "error": st.error,
                }
            )

        hook_log_path = resolve_hook_log_path(svc.config.resolved_home())
        hook_log_exists, hook_log_tail = _read_hook_log_tail(hook_log_path, max_lines=30)
        return {
            "count": len(repos),
            "repos": repos,
            "registered_paths": registered_paths,
            "hook_log_path": str(hook_log_path),
            "hook_log_exists": hook_log_exists,
            "hook_log_tail": hook_log_tail,
        }

    @app.post("/api/hooks/install")
    def api_hooks_install(req: HookInstallRequest) -> dict[str, Any]:
        raw_path = (req.repo_path or "").strip()
        if not raw_path:
            raise HTTPException(status_code=400, detail="repo_path is required.")
        resolved = normalize_hook_repo_path(raw_path)
        if not resolved.exists() or not resolved.is_dir() or not (resolved / ".git").exists():
            raise HTTPException(
                status_code=400,
                detail=f"repo_path must be an existing directory containing .git: {resolved}",
            )
        proj_override = req.project.strip() or None if req.project else None
        try:
            res = install_git_hook(
                resolved,
                project=proj_override,
                home_dir=svc.config.resolved_home(),
                db_path=svc.db.db_path,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        svc.repo_registry.register_repo(res.repo_root, name=proj_override)
        inspected = inspect_git_hook(res.repo_root)
        return {
            "installed": res.installed,
            "status": inspected.status,
            "repo_root": str(res.repo_root),
            "hook_path": str(res.hook_path),
            "preserved_existing": res.preserved_existing,
            "command_preview": res.command_preview,
        }

    @app.get("/api/entities")
    def api_entities(kind: str | None = Query(default=None)) -> dict[str, Any]:
        items = svc.list_entities(kind=kind.strip() or None if kind else None)
        return {
            "count": len(items),
            "entities": [asdict(item) for item in items],
        }

    @app.post("/api/entities/merge")
    def api_entities_merge(req: EntityMergeRequest) -> dict[str, Any]:
        try:
            res = svc.merge_entities(req.source, req.target, kind=req.kind)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return asdict(res)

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
