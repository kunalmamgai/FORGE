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
