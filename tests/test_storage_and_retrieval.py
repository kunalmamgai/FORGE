"""Tests for relational evidence graph, hybrid search, reindexing, and privacy gates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.conftest import DeterministicHashEmbedder
from typer.testing import CliRunner

from forge.cli import app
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


def test_type_multipliers_boost_decisions_and_bugs_over_commits_and_explain(
    forge_service: MemoryService, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    commit_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Redis cache pool config adjustment",
            raw_content="Updated Redis cache pool connection settings.",
            memory_type=MemoryType.COMMIT.value,
            project="cache-svc",
            occurred_at=now,
            importance=0.5,
            confidence=1.0,
        )
    ).hydrated.memory.id
    bug_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Redis cache pool timeout bug",
            raw_content="Fixed Redis cache pool timeout under load.",
            memory_type=MemoryType.BUG.value,
            project="cache-svc",
            occurred_at=now,
            importance=0.5,
            confidence=1.0,
        )
    ).hydrated.memory.id
    decision_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Redis cache pool sizing decision",
            raw_content="Chose bounded Redis cache pool sizing for latency stability.",
            memory_type=MemoryType.DECISION.value,
            project="cache-svc",
            occurred_at=now,
            importance=0.5,
            confidence=1.0,
        )
    ).hydrated.memory.id

    hits = forge_service.search("Redis cache pool", limit=5)
    assert {h.memory.id for h in hits[:2]} == {decision_id, bug_id}
    assert hits[2].memory.id == commit_id
    by_id = {h.memory.id: h for h in hits}
    assert by_id[decision_id].breakdown.type_multiplier == 1.15
    assert by_id[bug_id].breakdown.type_multiplier == 1.15
    assert by_id[commit_id].breakdown.type_multiplier == 0.60

    # Verify CLI --explain prints type multiplier alongside ranking breakdown
    runner = CliRunner()
    home = tmp_path / ".forge_explain"
    db_path = home / "forge.db"
    base = ["--home", str(home), "--db", str(db_path)]
    assert (
        runner.invoke(
            app, [*base, "init", "--skip-mcp", "--skip-hook", "--import-commits", "0"]
        ).exit_code
        == 0
    )
    cfg_file = home / "config.toml"
    cfg_file.write_text(
        cfg_file.read_text(encoding="utf-8").replace('provider = "fastembed"', 'provider = "none"'),
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            app,
            [
                *base,
                "add",
                "Router decision notes",
                "--title",
                "Router decision",
                "--type",
                "decision",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app,
            [*base, "add", "Router commit notes", "--title", "Router commit", "--type", "commit"],
        ).exit_code
        == 0
    )
    explain_res = runner.invoke(app, [*base, "search", "Router", "--explain"])
    assert explain_res.exit_code == 0
    assert "type=1.15" in explain_res.output
    assert "type=0.6" in explain_res.output


def test_ranking_calibration_exact_learning_beats_weaker_decision(
    forge_service: MemoryService,
) -> None:
    assert forge_service.config.retrieval.rrf_k == 25
    assert forge_service.config.retrieval.type_multipliers == {
        "decision": 1.15,
        "bug": 1.15,
        "learning": 1.12,
        "note": 1.00,
        "commit": 0.60,
    }
    now = datetime.now(UTC)

    class _UploadVecProvider:
        provider_name = "upload-vec"
        model_name = "upload-vec-4"
        is_available = True
        dimension = 4

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            vecs = []
            for txt in texts:
                if "resumable upload 308" in txt.lower():
                    vecs.append([0.98, 0.20, 0.0, 0.0])
                elif "instagram reels queue" in txt.lower():
                    vecs.append([0.72, 0.69, 0.0, 0.0])
                else:
                    vecs.append([0.65, 0.76, 0.0, 0.0])
            return vecs

        def embed_query(self, _query: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0]

    forge_service.embedding_provider = _UploadVecProvider()
    forge_service.retriever.embedding_provider = forge_service.embedding_provider

    learning_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="YouTube resumable upload 308 SSL retries",
            raw_content="Hardened YouTube resumable upload 308 SSL with build_http.",
            memory_type=MemoryType.LEARNING.value,
            occurred_at=now - timedelta(days=5),
            importance=0.5,
            confidence=1.0,
        )
    ).hydrated.memory.id
    decision_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Instagram Reels queue isolation decision",
            raw_content="Separated YouTube upload queue from Instagram runner.",
            memory_type=MemoryType.DECISION.value,
            occurred_at=now,
            importance=0.5,
            confidence=1.0,
        )
    ).hydrated.memory.id
    commit_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="chore: upload script tweak",
            raw_content="YouTube resumable upload 308 SSL minor cleanup.",
            memory_type=MemoryType.COMMIT.value,
            occurred_at=now,
            importance=0.45,
            confidence=0.95,
        )
    ).hydrated.memory.id

    hits = forge_service.search("YouTube resumable upload 308 SSL", limit=5)
    assert hits[0].memory.id == learning_id
    assert hits[1].memory.id == decision_id
    assert hits[2].memory.id == commit_id


def test_exact_sha_filename_and_vector_similarity_gating(
    forge_service: MemoryService, forge_config, tmp_path: Path
) -> None:
    now = datetime.now(UTC)
    commit_res = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Document initial portfolio system architecture",
            raw_content="Added system topology notes for the portfolio service.",
            memory_type=MemoryType.COMMIT.value,
            project="Personal_Portfolio",
            occurred_at=now - timedelta(days=10),
            importance=0.45,
            confidence=0.95,
            source_key="git:personal_portfolio:6063fa4a1b2c3d4e5f00112233445566778899aa",
            evidence=[
                parse_evidence_spec(
                    "commit:Personal_Portfolio@6063fa4a1b2c3d4e5f00112233445566778899aa",
                    "Personal_Portfolio",
                ),
                parse_evidence_spec("file:docs/ARCHITECTURE.md", "Personal_Portfolio"),
            ],
        )
    )
    target_id = commit_res.hydrated.memory.id

    other_proj_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Update service documentation in secondary repo",
            raw_content="Added secondary service onboarding notes.",
            memory_type=MemoryType.COMMIT.value,
            project="secondary-svc",
            occurred_at=now - timedelta(days=15),
            importance=0.40,
            confidence=0.95,
            evidence=[parse_evidence_spec("file:docs/ARCHITECTURE.md", "secondary-svc")],
        )
    ).hydrated.memory.id

    # Draft and soft-deleted memories referencing the same file/SHA must remain excluded
    forge_service.add_memory(
        ParsedMemoryDraft(
            title="Draft architecture commit",
            raw_content="Pending draft for 6063fa4 and ARCHITECTURE.md.",
            memory_type=MemoryType.COMMIT.value,
            project="Personal_Portfolio",
            evidence=[parse_evidence_spec("file:docs/ARCHITECTURE.md", "Personal_Portfolio")],
        ),
        status=MemoryStatus.DRAFT.value,
    )
    deleted_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Deleted architecture commit",
            raw_content="Archived commit mentioning docs/ARCHITECTURE.md.",
            memory_type=MemoryType.COMMIT.value,
            project="Personal_Portfolio",
            evidence=[parse_evidence_spec("file:docs/ARCHITECTURE.md", "Personal_Portfolio")],
        )
    ).hydrated.memory.id
    forge_service.delete_memory(deleted_id, hard=False)

    private_arch_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Private architecture draft commit",
            raw_content="Internal notes for docs/ARCHITECTURE.md.",
            memory_type=MemoryType.COMMIT.value,
            project="Personal_Portfolio",
            visibility=Visibility.PRIVATE.value,
            evidence=[parse_evidence_spec("file:docs/ARCHITECTURE.md", "Personal_Portfolio")],
        )
    ).hydrated.memory.id

    # High-importance unrelated recent decision (zero keyword overlap) must NOT hijack exact hits
    decision_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Adopt static edge caching for marketing landing pages",
            raw_content="Selected CDN edge cache headers and cache invalidation policy.",
            memory_type=MemoryType.DECISION.value,
            project="Personal_Portfolio",
            occurred_at=now,
            importance=0.95,
            confidence=1.0,
        )
    ).hydrated.memory.id

    sha_hits = forge_service.search("6063fa4", limit=5)
    assert sha_hits
    assert sha_hits[0].memory.id == target_id
    assert sha_hits[0].breakdown.exact_match_boost == 1.5
    assert sha_hits[0].breakdown.type_multiplier == 1.0
    assert all(h.memory.id != deleted_id for h in sha_hits)

    # Basename query matches nested file artifact path and obeys active project/visibility filters
    file_hits = forge_service.search(
        "ARCHITECTURE.md",
        limit=5,
        filters=SearchFilters(visibilities=(Visibility.SHAREABLE.value,)),
    )
    assert file_hits
    assert {h.memory.id for h in file_hits[:2]} == {target_id, other_proj_id}
    assert all(h.breakdown.exact_match_boost == 1.5 for h in file_hits[:2])
    assert all(h.breakdown.type_multiplier == 1.0 for h in file_hits[:2])
    assert all(h.memory.id not in {deleted_id, private_arch_id} for h in file_hits)

    portfolio_hits = forge_service.search(
        "ARCHITECTURE.md",
        limit=5,
        filters=SearchFilters(
            project="Personal_Portfolio",
            visibilities=(Visibility.SHAREABLE.value,),
        ),
    )
    assert [h.memory.id for h in portfolio_hits] == [target_id]

    proj_hits = forge_service.search(
        "ARCHITECTURE.md",
        limit=5,
        filters=SearchFilters(project="secondary-svc"),
    )
    assert [h.memory.id for h in proj_hits] == [other_proj_id]

    # Verify cosine-similarity gating & scaling prevent weak vector neighbors from inflating ~1.0
    class _ControlledVectorProvider:
        provider_name = "controlled-vec"
        model_name = "controlled-vec-4"
        is_available = True
        dimension = 4

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            vecs = []
            for txt in texts:
                if "edge caching" in txt.lower():
                    # cos([1,0,0,0], [0.20, 0.9798, 0, 0]) = 0.20 (< 0.35 floor)
                    vecs.append([0.20, 0.9797959, 0.0, 0.0])
                elif "secondary service" in txt.lower():
                    # cos([1,0,0,0], [0.40, 0.9165, 0, 0]) = 0.40 (>= 0.35, weak)
                    vecs.append([0.40, 0.9165151, 0.0, 0.0])
                else:
                    vecs.append([0.90, 0.4358899, 0.0, 0.0])
            return vecs

        def embed_query(self, _query: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0]

    vec_home = tmp_path / ".forge_vec"
    vec_cfg = forge_config.model_copy(
        update={"home_dir": vec_home, "db_path": vec_home / "forge.db"}
    )
    vec_cfg.ensure_dirs()
    vec_svc = MemoryService(vec_cfg)
    vec_svc.embedding_provider = _ControlledVectorProvider()
    vec_svc.retriever.embedding_provider = vec_svc.embedding_provider

    d_low = vec_svc.add_memory(
        ParsedMemoryDraft(
            title="Edge caching CDN note",
            raw_content="Low similarity vector item.",
            memory_type=MemoryType.DECISION.value,
            occurred_at=now,
            importance=0.9,
        )
    ).hydrated.memory.id
    d_weak = vec_svc.add_memory(
        ParsedMemoryDraft(
            title="Secondary service vector note",
            raw_content="Moderate-low similarity vector item.",
            memory_type=MemoryType.LEARNING.value,
            occurred_at=now,
        )
    ).hydrated.memory.id
    d_high = vec_svc.add_memory(
        ParsedMemoryDraft(
            title="Exact vector match item",
            raw_content="High similarity match.",
            memory_type=MemoryType.LEARNING.value,
            occurred_at=now,
        )
    ).hydrated.memory.id
    assert decision_id != d_low

    vec_hits = vec_svc.search("completely unmatched query", limit=5, mode="vector")
    vec_by_id = {h.memory.id: h for h in vec_hits}
    assert d_low not in vec_by_id  # Gated out by min_vector_similarity=0.35
    assert d_weak in vec_by_id
    assert vec_by_id[d_weak].breakdown.vec_similarity == 0.4
    assert vec_by_id[d_weak].breakdown.vec_score < 0.25  # Not inflated near 1.0
    assert vec_hits[0].memory.id == d_high

    # Verify CLI --explain prints sim= and exact= cleanly
    runner = CliRunner()
    home = tmp_path / ".forge_exact_explain"
    db_path = home / "forge.db"
    base = ["--home", str(home), "--db", str(db_path)]
    assert (
        runner.invoke(
            app, [*base, "init", "--skip-mcp", "--skip-hook", "--import-commits", "0"]
        ).exit_code
        == 0
    )
    cfg_file = home / "config.toml"
    cfg_file.write_text(
        cfg_file.read_text(encoding="utf-8").replace('provider = "fastembed"', 'provider = "none"'),
        encoding="utf-8",
    )
    assert (
        runner.invoke(
            app,
            [
                *base,
                "add",
                "Check portfolio doc change",
                "--title",
                "Architecture commit",
                "--type",
                "commit",
                "--evidence",
                "commit:6063fa4",
            ],
        ).exit_code
        == 0
    )
    res_ex = runner.invoke(app, [*base, "search", "6063fa4", "--explain"])
    assert res_ex.exit_code == 0
    assert "exact=1.5" in res_ex.output
    assert "type=1.0" in res_ex.output


def test_repair_index_and_idempotent_vector_persistence(
    forge_service: MemoryService, tmp_path: Path
) -> None:
    from sqlalchemy.exc import IntegrityError
    from sqlmodel import Session, select

    from forge.db.engine import pack_vector
    from forge.db.models import Memory, MemoryEmbedding

    m1 = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Primary SQLite WAL memory",
            raw_content="SQLite WAL mode keeps reads unblocked.",
            project="forge",
        )
    ).hydrated.memory.id
    m2 = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Missing vector backfill target",
            raw_content="Detached Python worker prevents terminal stalls.",
            project="forge",
        )
    ).hydrated.memory.id
    draft_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Pending draft should never stay indexed",
            raw_content="Draft body.",
            project="forge",
        ),
        status=MemoryStatus.DRAFT.value,
    ).hydrated.memory.id

    # Re-saving embedding for same memory_id must stay idempotent (1 row, no duplicate)
    m1_item = forge_service.get_memory(m1)
    assert m1_item is not None
    vec = forge_service.embedding_provider.embed_documents(["SQLite WAL mode"])[0]
    forge_service.db.save_embeddings_batch(
        [(m1, m1_item.memory.content_hash, vec)],
        model_name=forge_service.embedding_provider.model_name,
        embedding_version="v1",
        chunking_strategy="whole_memory_v1",
    )
    with Session(forge_service.db.engine) as sess:
        m1_embs = sess.exec(select(MemoryEmbedding).where(MemoryEmbedding.memory_id == m1)).all()
        assert len(m1_embs) == 1
        # Direct duplicate insert must be blocked by UNIQUE index
        sess.add(
            MemoryEmbedding(
                memory_id=m1,
                model_name="m",
                vector_dim=64,
                text_hash="h",
                vector_blob=pack_vector(vec),
            )
        )
        with pytest.raises(IntegrityError):
            sess.flush()
        sess.rollback()

    # Simulate drift: remove m2 embedding/vec, add orphan embedding/vec on draft + ghost ID
    with forge_service.db.session() as sess:
        db_m2 = sess.get(Memory, m2)
        assert db_m2 is not None
        db_m2.embedding_id = None
        sess.add(db_m2)
        sess.flush()
        for emb in sess.exec(select(MemoryEmbedding).where(MemoryEmbedding.memory_id == m2)).all():
            sess.delete(emb)

    forge_service.db.delete_vec_embedding(m2)
    draft_vec = forge_service.embedding_provider.embed_documents(["Draft body."])[0]
    forge_service.db.save_embeddings_batch(
        [(draft_id, "draft_hash", draft_vec)],
        model_name=forge_service.embedding_provider.model_name,
        embedding_version="v1",
        chunking_strategy="whole_memory_v1",
    )
    with forge_service.db.raw_connection() as conn:
        conn.execute(
            "INSERT INTO memories_vec(memory_id, embedding) VALUES (?, ?);",
            ("ghost_missing_mem", pack_vector(draft_vec)),
        )
        conn.commit()

    dry = forge_service.repair_index(dry_run=True)
    assert dry.dry_run is True
    assert dry.orphans_removed == 2
    assert dry.backfilled == 1
    assert dry.total_approved == 2
    assert dry.total_indexed == 1

    repaired = forge_service.repair_index(dry_run=False)
    assert repaired.dry_run is False
    assert repaired.orphans_removed == 2
    assert repaired.backfilled == 1
    assert repaired.total_approved == 2
    assert repaired.total_indexed == 2
    assert forge_service.db.list_vec_memory_ids() == {m1, m2}

    hits = forge_service.search("Detached Python worker", mode="vector", limit=5)
    assert [h.memory.id for h in hits] == [m2]

    # CLI `forge repair --dry-run` and `forge repair` run cleanly
    runner = CliRunner()
    cli_home = tmp_path / ".forge_repair_cli"
    cli_db = cli_home / "forge.db"
    assert (
        runner.invoke(
            app,
            [
                "--home",
                str(cli_home),
                "--db",
                str(cli_db),
                "init",
                "--skip-mcp",
                "--skip-hook",
                "--import-commits",
                "0",
            ],
        ).exit_code
        == 0
    )
    res_rep = runner.invoke(
        app, ["--home", str(cli_home), "--db", str(cli_db), "repair", "--dry-run"]
    )
    assert res_rep.exit_code == 0
    assert "Forge Index Repair" in res_rep.output


def test_search_telemetry_callers_wildcard_suppression_and_activity(
    forge_service: MemoryService,
) -> None:
    from fastapi.testclient import TestClient
    from sqlmodel import Session, select

    from forge.api.app import create_app
    from forge.db.models import SearchLog

    m_id = forge_service.add_memory(
        ParsedMemoryDraft(
            title="BullMQ worker Redis isolation",
            raw_content="Keep BullMQ worker Redis connection isolated from API client.",
            project="tableturn",
        )
    ).hydrated.memory.id

    # Empty, wildcard '*', and log_search=False must NOT pollute search_logs
    forge_service.search("", caller="web")
    forge_service.search("*", caller="web")
    forge_service.retriever.search("BullMQ worker", log_search=False, caller="eval")

    forge_service.search("BullMQ worker", caller="cli")
    client = TestClient(create_app(service=forge_service))
    assert client.get("/search", params={"q": "BullMQ"}).status_code == 200
    assert client.get("/search", params={"q": "*"}).status_code == 200
    assert client.get("/search", params={"q": ""}).status_code == 200

    with Session(forge_service.db.engine) as sess:
        logs = list(sess.exec(select(SearchLog).order_by(SearchLog.created_at.asc())).all())
    assert [(lg.query, lg.caller) for lg in logs] == [
        ("BullMQ worker", "cli"),
        ("BullMQ", "web"),
    ]
    assert all(lg.top_score is not None for lg in logs)
    assert all(m_id in (lg.returned_memory_ids or "") for lg in logs)

    # Deleting the returned memory must not break get_search_activity or `forge activity`
    forge_service.delete_memory(m_id, hard=False)
    # Seed a legacy '*' wildcard log row and verify get_search_activity excludes it cleanly
    with forge_service.db.session() as sess:
        sess.add(
            SearchLog(query="*", mode="hybrid", caller="unknown", latency_ms=10.0, result_count=5)
        )

    all_activity = forge_service.get_search_activity(limit=20)
    assert len(all_activity) == 2
    assert all(item.query != "*" for item in all_activity)
    with Session(forge_service.db.engine) as sess:
        assert sess.exec(select(SearchLog).where(SearchLog.query == "*")).first() is not None

    web_activity = forge_service.get_search_activity(caller="web", limit=10)
    assert len(web_activity) == 1
    assert web_activity[0].caller == "web"
    assert web_activity[0].returned_memories[0]["title"] == "[deleted]"

    runner = CliRunner()
    act_res = runner.invoke(
        app,
        [
            "--home",
            str(forge_service.config.home_dir),
            "--db",
            str(forge_service.db.db_path),
            "activity",
            "--caller",
            "cli",
        ],
        env={"COLUMNS": "200"},
    )
    assert act_res.exit_code == 0
    assert "BullMQ worker" in act_res.output
    assert "[deleted]" in act_res.output


def test_rrf_k_25_rank_2_normalization_score(forge_service: MemoryService) -> None:
    forge_service.add_memory(
        ParsedMemoryDraft(
            title="Redis queue backoff timeout guide",
            raw_content="Redis queue backoff Redis queue backoff worker timeout recovery.",
            memory_type=MemoryType.LEARNING.value,
            project="worker",
            evidence=[parse_evidence_spec("file:worker.ts", "worker")],
        )
    )
    forge_service.add_memory(
        ParsedMemoryDraft(
            title="Redis queue backoff secondary note",
            raw_content="Brief mention of Redis queue.",
            memory_type=MemoryType.LEARNING.value,
            project="worker",
            evidence=[parse_evidence_spec("file:other.ts", "worker")],
        )
    )

    assert forge_service.config.retrieval.rrf_k == 25
    hits = forge_service.search("Redis queue", mode="fts", caller="cli")
    assert len(hits) == 2
    assert hits[0].breakdown.fts_rank == 1
    assert hits[0].breakdown.fts_score == 1.0
    assert hits[1].breakdown.fts_rank == 2
    assert hits[1].breakdown.fts_score == round(26.0 / 27.0, 4)
    assert hits[1].breakdown.fts_score == pytest.approx(26.0 / 27.0, abs=1e-4)
