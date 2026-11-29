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
