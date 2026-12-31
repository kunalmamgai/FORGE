"""Tests for edit, soft/hard delete, MemoryLink cycles, superseded demotion, and time filters."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, select
from typer.testing import CliRunner

from forge.cli import app
from forge.db.models import (
    Memory,
    MemoryArtifact,
    MemoryEmbedding,
    MemoryEntity,
    MemoryLink,
    MemoryLinkType,
    MemoryStatus,
    MemoryType,
    Outcome,
)
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.retrieval.search import SearchFilters, parse_time_filter
from forge.services.memory_service import MemoryService

runner = CliRunner()


def test_parse_time_filter_supports_relative_and_iso() -> None:
    ref = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    assert parse_time_filter("7d", now=ref) == ref - timedelta(days=7)
    assert parse_time_filter("30d", now=ref) == ref - timedelta(days=30)
    assert parse_time_filter("6m", now=ref) == ref - timedelta(days=180)
    assert parse_time_filter("24h", now=ref) == ref - timedelta(hours=24)

    start_day = parse_time_filter("2026-11-18", end_of_day=False)
    end_day = parse_time_filter("2026-11-18", end_of_day=True)
    assert start_day == datetime(2026, 11, 18, 0, 0, 0, tzinfo=UTC)
    assert end_day == datetime(2026, 11, 18, 23, 59, 59, 999999, tzinfo=UTC)

    with pytest.raises(ValueError, match="Invalid time filter"):
        parse_time_filter("not-a-date")


def test_update_memory_redacts_keeps_drafts_unindexed_and_skips_unchanged_reembed(
    forge_service: MemoryService,
) -> None:
    draft_res = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Initial draft auth note",
            raw_content="Draft content",
            project="auth-svc",
            technologies=["Python"],
        ),
        status=MemoryStatus.DRAFT.value,
    )
    did = draft_res.hydrated.memory.id
    assert forge_service.search("Initial draft auth") == []

    # Updating a draft must redact secrets AND still NOT index into FTS5/vec
    upd = forge_service.update_memory(
        did,
        ParsedMemoryDraft(
            title="Updated draft auth note",
            raw_content="Token sk-proj-secretvalue1234567890123456 leaked",
            project="auth-svc",
            technologies=["FastAPI"],
            evidence=[parse_evidence_spec("commit:1234567", "auth-svc")],
        ),
    )
    assert upd.redacted_counts.get("API_KEY") == 1
    assert "[REDACTED:API_KEY]" in upd.hydrated.memory.raw_content
    assert forge_service.search("Updated draft auth") == []

    # Confirm makes it searchable
    confirmed = forge_service.confirm_draft(did)
    emb_id_before = confirmed.memory.embedding_id
    assert emb_id_before is not None
    assert len(forge_service.search("Updated draft auth")) == 1

    # Updating metadata/evidence without changing normalized text/hash preserves embedding_id
    upd2 = forge_service.update_memory(
        did,
        ParsedMemoryDraft(
            title="Updated draft auth note",
            raw_content=confirmed.memory.raw_content,
            project="auth-svc",
            outcome=Outcome.SOLVED.value,
            technologies=["FastAPI"],
            evidence=[
                parse_evidence_spec("commit:1234567", "auth-svc"),
                parse_evidence_spec("pr:#99", "auth-svc"),
            ],
        ),
    )
    assert upd2.hydrated.memory.embedding_id == emb_id_before
    assert len(upd2.hydrated.artifacts) == 2


def test_soft_delete_and_hard_delete_cascade(forge_service: MemoryService) -> None:
    m1 = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Old cache approach",
            raw_content="Used in-memory dict cache.",
            project="api",
            technologies=["Python"],
            evidence=[parse_evidence_spec("commit:aa00112", "api")],
        )
    ).hydrated.memory.id
    m2 = forge_service.add_memory(
        ParsedMemoryDraft(
            title="New Redis cache approach",
            raw_content="Switched to Redis.",
            project="api",
        )
    ).hydrated.memory.id
    forge_service.link_memories(m2, m1, MemoryLinkType.SUPERSEDES.value)
    forge_service.record_review(m1, 4)

    # Soft delete hides m1 from search, get_memory, timeline, and stats, but preserves row
    forge_service.delete_memory(m1, hard=False)
    assert forge_service.get_memory(m1) is None
    assert m1 not in {h.memory.id for h in forge_service.search("Old cache approach")}
    assert m1 not in {h.memory.id for h in forge_service.search("in-memory dict")}
    assert forge_service.search("in-memory dict", mode="fts") == []
    with Session(forge_service.db.engine) as sess:
        row = sess.get(Memory, m1)
        assert row is not None
        assert row.deleted_at is not None
        assert row.status == MemoryStatus.ARCHIVED.value

    # Hard delete removes row and triggers SQLite ON DELETE CASCADE on all child tables
    forge_service.delete_memory(m1, hard=True)
    with Session(forge_service.db.engine) as sess:
        assert sess.get(Memory, m1) is None
        assert sess.exec(select(MemoryArtifact).where(MemoryArtifact.memory_id == m1)).all() == []
        assert sess.exec(select(MemoryEntity).where(MemoryEntity.memory_id == m1)).all() == []
        assert sess.exec(select(MemoryEmbedding).where(MemoryEmbedding.memory_id == m1)).all() == []
        assert sess.exec(select(MemoryLink).where(MemoryLink.target_id == m1)).all() == []


def test_links_cycle_detection_and_superseded_demotion(forge_service: MemoryService) -> None:
    now = datetime.now(UTC)
    m_a = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Auth v1: store JWT in localStorage",
            raw_content="Auth v1 JWT storage decision.",
            memory_type=MemoryType.DECISION.value,
            project="auth",
            occurred_at=now - timedelta(days=40),
            evidence=[parse_evidence_spec("commit:1111111", "auth")],
        )
    ).hydrated.memory.id
    m_b = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Auth v2: store JWT in httpOnly cookie",
            raw_content="Auth v2 JWT storage decision.",
            memory_type=MemoryType.DECISION.value,
            project="auth",
            occurred_at=now - timedelta(days=10),
            evidence=[parse_evidence_spec("commit:2222222", "auth")],
        )
    ).hydrated.memory.id
    m_c = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Auth v3: JWT rotation with httpOnly cookie",
            raw_content="Auth v3 JWT storage decision.",
            memory_type=MemoryType.DECISION.value,
            project="auth",
            occurred_at=now - timedelta(days=1),
            evidence=[parse_evidence_spec("commit:3333333", "auth")],
        )
    ).hydrated.memory.id

    forge_service.link_memories(m_b, m_a, MemoryLinkType.SUPERSEDES.value)
    forge_service.link_memories(m_c, m_b, MemoryLinkType.SUPERSEDES.value)

    # Transitive cycle A -> C -> B -> A must be rejected
    with pytest.raises(ValueError, match="transitive supersedes cycle"):
        forge_service.link_memories(m_a, m_c, MemoryLinkType.SUPERSEDES.value)

    hits = forge_service.search("JWT storage decision", limit=5)
    assert hits[0].memory.id == m_c
    assert hits[0].superseded_by == []
    a_hit = next(h for h in hits if h.memory.id == m_a)
    assert a_hit.superseded_by == [m_b]
    assert (
        a_hit.breakdown.superseded_penalty == forge_service.config.retrieval.superseded_multiplier
    )

    ask_resp = forge_service.ask("Which JWT storage decision should I use?")
    assert f"[SUPERSEDED BY {m_b}]" in ask_resp.answer

    # Time window filters (since=15d excludes m_a at 40d)
    recent_hits = forge_service.search(
        "JWT storage decision",
        filters=SearchFilters(since=parse_time_filter("15d")),
    )
    assert m_a not in {h.memory.id for h in recent_hits}
    assert m_c in {h.memory.id for h in recent_hits}

    # Unlink restores non-superseded status
    forge_service.unlink_memories(m_b, m_a, MemoryLinkType.SUPERSEDES.value)
    hydrated_a = forge_service.get_memory(m_a)
    assert hydrated_a is not None
    assert hydrated_a.superseded_by == []


def test_cli_edit_noop_and_lifecycle_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_dir = tmp_path / ".forge_life"
    db_path = home_dir / "forge.db"
    base = ["--home", str(home_dir), "--db", str(db_path)]

    assert (
        runner.invoke(
            app, [*base, "init", "--skip-mcp", "--skip-hook", "--import-commits", "0"]
        ).exit_code
        == 0
    )
    cfg_file = home_dir / "config.toml"
    cfg_file.write_text(
        cfg_file.read_text(encoding="utf-8").replace('provider = "fastembed"', 'provider = "none"'),
        encoding="utf-8",
    )

    res1 = runner.invoke(
        app,
        [*base, "add", "First cache note", "--title", "Old cache", "--project", "app"],
    )
    assert res1.exit_code == 0
    res2 = runner.invoke(
        app,
        [*base, "add", "Second cache note", "--title", "New cache", "--project", "app"],
    )
    assert res2.exit_code == 0

    listed = json.loads(runner.invoke(app, [*base, "search", "cache", "--json"]).output)
    ids_by_title = {item["title"]: item["id"] for item in listed}
    old_id = ids_by_title["Old cache"]
    new_id = ids_by_title["New cache"]

    # No-op edit (returning identical text) must NOT bump updated_at
    from forge.config import load_config

    svc_check = MemoryService(load_config(home_dir=home_dir, db_path=db_path))
    before_item = svc_check.get_memory(old_id)
    assert before_item is not None
    before_updated = before_item.memory.updated_at

    monkeypatch.setattr("click.edit", lambda text, extension=".md": text)
    edit_noop = runner.invoke(app, [*base, "edit", old_id])
    assert edit_noop.exit_code == 0
    assert "No changes made" in edit_noop.output
    after_noop = svc_check.get_memory(old_id)
    assert after_noop is not None
    assert after_noop.memory.updated_at == before_updated

    # Actual edit updates title
    monkeypatch.setattr(
        "click.edit",
        lambda text, extension=".md": text.replace("Old cache", "Old cache revised"),
    )
    edit_real = runner.invoke(app, [*base, "edit", old_id])
    assert edit_real.exit_code == 0
    assert "Updated memory" in edit_real.output

    # Link -> show -> search --explain -> unlink -> soft delete
    assert (
        runner.invoke(app, [*base, "link", new_id, old_id, "--type", "supersedes"]).exit_code == 0
    )
    show_out = runner.invoke(app, [*base, "show", old_id]).output
    assert f"Superseded by: {new_id}" in show_out

    search_out = runner.invoke(app, [*base, "search", "cache", "--explain", "--since", "7d"]).output
    assert "SUPERSEDED" in search_out

    assert (
        runner.invoke(app, [*base, "unlink", new_id, old_id, "--type", "supersedes"]).exit_code == 0
    )
    assert runner.invoke(app, [*base, "delete", old_id]).exit_code == 0
    assert runner.invoke(app, [*base, "show", old_id]).exit_code == 1
