"""Tests for relational evidence graph, hybrid search, reindexing, and privacy gates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.conftest import DeterministicHashEmbedder

from forge.db.models import EntityLinkStatus, MemoryStatus, MemoryType, Outcome, Visibility
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.providers.llm import OpenAICompatibleLLMProvider
from forge.retrieval.search import SearchFilters
from forge.services.memory_service import MemoryService


def _seed_auth_memories(svc: MemoryService) -> tuple[str, str, str]:
    r1 = svc.add_memory(
        ParsedMemoryDraft(
            title="WebSocket reconnect storm after auth token refresh",
            raw_content="Client closed socket and reconnected immediately during JWT refresh.",
            memory_type=MemoryType.BUG.value,
            project="realtime-dashboard",
            what_happened=(
                "Client refreshed token every 5 minutes causing 40+ simultaneous connections."
            ),
            fix="Added exponential backoff and a single refresh mutex.",
            lesson=(
                "Treat authentication refresh as a distributed-systems event, "
                "not a frontend detail."
            ),
            outcome=Outcome.SOLVED.value,
            difficulty=4,
            occurred_at=datetime.now(UTC) - timedelta(days=5),
            tags=["auth", "websocket"],
            technologies=["FastAPI", "WebSocket", "React", "JWT"],
            evidence=[
                parse_evidence_spec("commit:3f8a2c1", "realtime-dashboard"),
                parse_evidence_spec("pr:#42", "realtime-dashboard"),
                parse_evidence_spec("note:2026-11-18"),
            ],
        )
    )
    r2 = svc.add_memory(
        ParsedMemoryDraft(
            title="OAuth state mismatch on callback redirect",
            raw_content="Multi-worker session cache missed OAuth state parameter.",
            memory_type=MemoryType.BUG.value,
            project="hackathon-project",
            fix="Moved OAuth state store to Redis with short TTL.",
            lesson=(
                "Store ephemeral OAuth state outside process memory when running multiple workers."
            ),
            outcome=Outcome.SOLVED.value,
            occurred_at=datetime.now(UTC) - timedelta(days=30),
            technologies=["Python", "OAuth"],
            evidence=[parse_evidence_spec("pr:#11", "hackathon-project")],
        )
    )
    r3 = svc.add_memory(
        ParsedMemoryDraft(
            title="Personal salary negotiation reflection",
            raw_content="Private notes on auth startup compensation offer.",
            memory_type=MemoryType.INTERVIEW_NOTE.value,
            project="career",
            visibility=Visibility.PRIVATE.value,
            occurred_at=datetime.now(UTC) - timedelta(days=2),
        )
    )
    return r1.hydrated.memory.id, r2.hydrated.memory.id, r3.hydrated.memory.id


def test_evidence_graph_hybrid_search_and_no_llm_ask(forge_service: MemoryService) -> None:
    id1, id2, id3 = _seed_auth_memories(forge_service)

    assert forge_service.db.vec_enabled is True
    mem1 = forge_service.get_memory(id1)
    assert mem1 is not None
    assert len(mem1.artifacts) == 3
    assert any(e.name == "FastAPI" for e, _ in mem1.entities)

    # Hybrid search finds WebSocket JWT bug at top with evidence
    hits = forge_service.search("websocket reconnect JWT refresh", limit=5)
    assert hits
    assert hits[0].memory.id == id1
    assert hits[0].breakdown.fts_rank is not None
    assert hits[0].breakdown.vec_rank is not None

    # Metadata filter narrows to hackathon-project
    filtered = forge_service.search(
        "auth",
        filters=SearchFilters(project="hackathon-project"),
    )
    assert [h.memory.id for h in filtered] == [id2]

    # Deterministic no-LLM ask includes citations and excludes private when requested
    ask_resp = forge_service.ask("What did I learn about auth?", include_private=False)
    assert ask_resp.mode == "no-llm"
    assert id1 in ask_resp.answer
    assert id3 not in ask_resp.answer
    assert "commit:realtime-dashboard@3f8a2c1" in ask_resp.answer
    assert ask_resp.evidence_coverage_pct == 100.0
