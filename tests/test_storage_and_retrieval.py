"""Tests for relational evidence graph, hybrid search, reindexing, and privacy gates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.conftest import DeterministicHashEmbedder

from forge.db.models import EntityLinkStatus, MemoryStatus, MemoryType, Outcome, Visibility
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.providers.factory import build_llm_provider
from forge.providers.llm import OllamaLLMProvider, OpenAICompatibleLLMProvider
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


def test_draft_confirm_reject_and_reindex_model_churn(forge_service: MemoryService) -> None:
    draft_res = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Proposed Kafka consumer offset race note",
            raw_content="AI suggested link to distributed systems concept.",
            memory_type=MemoryType.BUG.value,
            project="orders-worker",
            technologies=["Kafka"],
            evidence=[parse_evidence_spec("commit:91c3f2a", "orders-worker")],
        ),
        status=MemoryStatus.DRAFT.value,
        entity_status=EntityLinkStatus.PROPOSED.value,
        entity_source="llm",
    )
    did = draft_res.hydrated.memory.id

    # Draft must not appear in approved search before confirmation
    assert forge_service.search("Kafka consumer offset") == []
    assert len(forge_service.list_drafts()) == 1

    confirmed = forge_service.confirm_draft(did)
    assert confirmed.memory.status == MemoryStatus.APPROVED.value
    assert all(link.status == EntityLinkStatus.CONFIRMED.value for _, link in confirmed.entities)

    hits = forge_service.search("Kafka consumer offset")
    assert [h.memory.id for h in hits] == [did]

    # Switch embedding model & dimension and verify clean reindex
    forge_service.embedding_provider = DeterministicHashEmbedder(model_name="test-hash-96", dim=96)
    forge_service.retriever.embedding_provider = forge_service.embedding_provider
    summary = forge_service.reindex_embeddings()
    assert summary.model_name == "test-hash-96"
    assert summary.vector_dim == 96
    assert summary.reembedded_count == 1
    assert forge_service.db.get_meta("active_vector_dim") == "96"

    # Rejecting archives and removes from search indexes
    forge_service.reject_draft(did)
    assert forge_service.search("Kafka consumer offset") == []


def test_cloud_llm_requires_explicit_consent(
    forge_service: MemoryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_auth_memories(forge_service)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-fake-key")
    forge_service.config.llm.provider = "openai"
    forge_service.config.llm.allow_cloud_llm = False
    forge_service.llm_provider = OpenAICompatibleLLMProvider(allow_cloud=False)

    with pytest.raises(PermissionError, match="allow_cloud_llm"):
        forge_service.ask("Summarize my auth bugs")


def test_ollama_llm_provider_defaults_think_false_and_falls_back(
    forge_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}: {self.text}")

        def json(self) -> dict:
            return self._payload

    def _fake_post(_url: str, json: dict, timeout: float) -> _FakeResp:  # noqa: A002
        calls.append(dict(json))
        if "think" in json:
            return _FakeResp(400, text="model does not support think")
        return _FakeResp(200, payload={"message": {"content": "Grounded answer"}})

    monkeypatch.setattr("forge.providers.llm.httpx.post", _fake_post)

    forge_config.llm.provider = "ollama"
    forge_config.llm.model = "llama3.1"
    provider = build_llm_provider(forge_config)
    assert isinstance(provider, OllamaLLMProvider)
    assert provider.think is False

    # First call sends think=False, retries without think on 400, and caches capability
    out1 = provider.generate("sys", "usr")
    out2 = provider.generate("sys", "usr")
    assert out1 == "Grounded answer"
    assert out2 == "Grounded answer"
    assert [("think" in c) for c in calls] == [True, False, False]
