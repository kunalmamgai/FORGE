"""Offline tests for Sprint 2: onboarding init, repo registry, staleness, and bulk review."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from typer.testing import CliRunner

from forge.api.app import create_app
from forge.cli import app
from forge.config import ForgeConfig
from forge.db.models import MemoryEmbedding, MemoryStatus, MemoryType, Outcome, SearchLog
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.mcp_server.server import create_mcp_server
from forge.providers.embeddings import NullEmbeddingProvider
from forge.services.memory_service import MemoryService
from forge.services.repo_registry import RepoRegistry
from forge.services.staleness import StaleCheckService

runner = CliRunner()


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout.strip()


def _decode_mcp(res: object) -> dict:
    structured = getattr(res, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    content = getattr(res, "content", None)
    if content:
        return json.loads(content[0].text)
    raise AssertionError(f"Unexpected MCP output: {res!r}")


def test_init_onboarding_mcp_wiring_hook_and_sample_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_user_home = tmp_path / "user_home"
    fake_user_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_user_home))
    monkeypatch.setenv("FORGE_EMBEDDING_PROVIDER", "none")

    ag_cfg = fake_user_home / ".gemini" / "antigravity" / "mcp_config.json"
    ag_cfg.parent.mkdir(parents=True)
    ag_cfg.write_text(
        json.dumps({"mcpServers": {"github": {"command": "npx", "args": ["-y", "gh"]}}}),
        encoding="utf-8",
    )
    cursor_cfg = fake_user_home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text("{malformed-json", encoding="utf-8")

    demo_repo = tmp_path / "checkout-service"
    demo_repo.mkdir()
    _git(demo_repo, "init")
    _git(demo_repo, "config", "user.name", "Kunal Dev")
    _git(demo_repo, "config", "user.email", "kunal@example.com")
    (demo_repo / "stripe_webhook.py").write_text("def handle(): pass\n", encoding="utf-8")
    _git(demo_repo, "add", "stripe_webhook.py")
    _git(demo_repo, "commit", "-m", "feat: add Stripe webhook verification")
    (demo_repo / "redis_lock.py").write_text("def lock(): pass\n", encoding="utf-8")
    _git(demo_repo, "add", "redis_lock.py")
    _git(demo_repo, "commit", "-m", "chore: add Redis distributed lock helper")
    (demo_repo / "tmp.txt").write_text("wip\n", encoding="utf-8")
    _git(demo_repo, "add", "tmp.txt")
    _git(demo_repo, "commit", "-m", "wip temp check")

    vault_home = tmp_path / ".forge_onboard"
    vault_db = vault_home / "forge.db"

    # Dry-run writes zero files
    dry_res = runner.invoke(
        app,
        [
            "--home",
            str(vault_home),
            "--db",
            str(vault_db),
            "init",
            "--repo",
            str(demo_repo),
            "--import-commits",
            "25",
            "--dry-run",
        ],
    )
    assert dry_res.exit_code == 0, dry_res.output
    assert "Dry Run" in dry_res.output
    assert not vault_db.exists()
    assert not (demo_repo / ".git" / "hooks" / "post-commit").exists()
    assert not list(ag_cfg.parent.glob("*.bak"))

    # Real one-command init
    real_res = runner.invoke(
        app,
        [
            "--home",
            str(vault_home),
            "--db",
            str(vault_db),
            "init",
            "--repo",
            str(demo_repo),
            "--import-commits",
            "25",
        ],
        env={"COLUMNS": "200"},
    )
    assert real_res.exit_code == 0, real_res.output
    assert "Auto-imported commit (low signal weight, 0.60x)" in real_res.output
    assert "Sample Search Demo" in real_res.output
    assert "serve" in real_res.output

    # Backup + safe MCP merge preserving existing server & leaving malformed JSON untouched
    baks = list(ag_cfg.parent.glob("mcp_config.json.*.bak"))
    assert len(baks) == 1
    ag_parsed = json.loads(ag_cfg.read_text(encoding="utf-8"))
    assert ag_parsed["mcpServers"]["github"]["command"] == "npx"
    assert "mcp" in ag_parsed["mcpServers"]["forge"]["args"]
    assert cursor_cfg.read_text(encoding="utf-8") == "{malformed-json"

    # Detached hook installed & repo registered in ~/.forge/repos.json without file:// in SQLite
    hook_path = demo_repo / ".git" / "hooks" / "post-commit"
    assert hook_path.exists()
    assert "hook run . --detach" in hook_path.read_text(encoding="utf-8")

    reg = RepoRegistry(vault_home)
    found_path = reg.find_repo_path("checkout-service")
    assert found_path is not None and found_path.resolve() == demo_repo.resolve()

    # Sample search must not pollute search_logs
    svc = MemoryService(ForgeConfig(home_dir=vault_home, db_path=vault_db))
    with Session(svc.db.engine) as sess:
        assert sess.exec(select(SearchLog)).all() == []


@pytest.mark.asyncio
async def test_staleness_detection_and_mcp_api_exposure(
    forge_service: MemoryService,
    tmp_path: Path,
) -> None:
    # 1) Unverified state when repo path is not registered
    unmapped_mem = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Unmapped repo note",
            raw_content="Reference untracked module.",
            project="unknown-repo",
            evidence=[parse_evidence_spec("file:unknown.py", "unknown-repo")],
        )
    ).hydrated
    assert (
        forge_service.stale_checker.check_memory(
            unmapped_mem.memory, unmapped_mem.artifacts
        ).status
        == "unverified"
    )

    # 2) Registered temp git repo -> fresh -> modified -> ack fresh -> deleted
    repo = tmp_path / "stale-app"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Kunal Dev")
    _git(repo, "config", "user.email", "kunal@example.com")
    target_file = repo / "app.py"
    target_file.write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: initial app.py")
    sha1 = _git(repo, "rev-parse", "HEAD")

    forge_service.repo_registry.register_repo(repo, name="stale-app")

    mem = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Initial app.py token verification design",
            raw_content="Implemented JWT token verification in app.py.",
            memory_type=MemoryType.BUG.value,
            project="stale-app",
            fix="Verified token claims before dispatch.",
            lesson="Check exp claim early.",
            outcome=Outcome.SOLVED.value,
            occurred_at=datetime.now(UTC) - timedelta(seconds=5),
            evidence=[
                parse_evidence_spec(f"commit:stale-app@{sha1}", "stale-app"),
                parse_evidence_spec("file:app.py", "stale-app"),
            ],
        )
    ).hydrated.memory

    fresh_checker = StaleCheckService(forge_service.config.resolved_home(), ttl_seconds=0.0)
    fresh_hydrated = forge_service.get_memory(mem.id)
    assert fresh_hydrated is not None
    assert fresh_checker.check_memory(mem, fresh_hydrated.artifacts).status == "fresh"
    assert fresh_hydrated.stale_warnings == []

    # Modify file and commit newer change
    target_file.write_text("print('v2')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "fix: modify app.py after memory")
    forge_service.stale_checker._cache.clear()

    mod_hits = forge_service.search("JWT token verification app.py", limit=5)
    assert mod_hits[0].memory.id == mem.id
    assert len(mod_hits[0].stale_warnings) == 1
    assert "[STALE] app.py modified 1 commit after this memory" in mod_hits[0].stale_warnings[0]

    # MCP search_memories, find_related_failures, and get_memory expose stale_warnings
    mcp = create_mcp_server(service=forge_service)
    mcp_search = _decode_mcp(
        await mcp.call_tool("search_memories", {"query": "token verification"})
    )
    assert mcp_search["memories"][0]["stale_warnings"]
    mcp_fail = _decode_mcp(await mcp.call_tool("find_related_failures", {"topic": "JWT token"}))
    assert mcp_fail["failures"][0]["stale_warnings"]
    mcp_get = _decode_mcp(await mcp.call_tool("get_memory", {"memory_id": mem.id}))
    assert mcp_get["memory"]["stale_warnings"]

    # CLI search & show display [STALE]
    cli_search = runner.invoke(
        app,
        [
            "--home",
            str(forge_service.config.home_dir),
            "--db",
            str(forge_service.db.db_path),
            "search",
            "JWT token verification",
        ],
        env={"COLUMNS": "200"},
    )
    assert "[STALE]" in cli_search.output
    cli_show = runner.invoke(
        app,
        [
            "--home",
            str(forge_service.config.home_dir),
            "--db",
            str(forge_service.db.db_path),
            "show",
            mem.id,
        ],
        env={"COLUMNS": "200"},
    )
    assert "[STALE]" in cli_show.output

    # API /search, /memories/{id}, /api/health/stale, and /ack-stale
    client = TestClient(create_app(service=forge_service))
    assert client.get(f"/memories/{mem.id}").json()["stale_warnings"]
    stale_health = client.get("/api/health/stale").json()
    assert stale_health["count"] == 1
    assert stale_health["stale_memories"][0]["status"] == "modified"

    ack_res = client.post(f"/api/memories/{mem.id}/ack-stale", json={})
    assert ack_res.status_code == 200
    assert client.get("/api/health/stale").json()["count"] == 0

    # Deleted file state
    _git(repo, "rm", "app.py")
    _git(repo, "commit", "-m", "chore: remove app.py")
    forge_service.stale_checker._cache.clear()
    deleted_health = client.get("/api/health/stale").json()
    assert deleted_health["count"] == 1
    assert deleted_health["stale_memories"][0]["status"] == "deleted"
    assert "file deleted" in deleted_health["stale_memories"][0]["warnings"][0]


@pytest.mark.asyncio
async def test_duplicate_detection_and_bulk_draft_review(
    forge_service: MemoryService,
    tmp_path: Path,
) -> None:
    approved_item = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Fix OAuth PKCE callback state mismatch",
            raw_content=(
                "Validated signed PKCE state cookie before exchanging OAuth authorization code."
            ),
            memory_type=MemoryType.BUG.value,
            project="auth-service",
            fix="Bound PKCE verifier state to HTTPOnly cookie.",
            outcome=Outcome.SOLVED.value,
            evidence=[parse_evidence_spec("commit:auth-service@a1b2c3d", "auth-service")],
        )
    ).hydrated
    approved_id = approved_item.memory.id

    # 1) MCP propose_memory with overlapping title triggers potential_duplicates non-blockingly
    mcp = create_mcp_server(service=forge_service)
    propose_res = await mcp.call_tool(
        "propose_memory",
        {
            "title": "OAuth PKCE callback state mismatch fix",
            "memory_type": "bug",
            "project": "auth-service",
            "what_happened": "PKCE state cookie failed verification on retry.",
            "fix": "Validate signed PKCE state cookie.",
            "artifacts": ["commit:auth-service@a1b2c3d"],
        },
    )
    prop_data = _decode_mcp(propose_res)
    dup_draft_id = prop_data["memory_id"]
    assert prop_data["status"] == "draft"
    assert any(d["id"] == approved_id for d in prop_data["potential_duplicates"])
    assert "possible duplicate" in prop_data["message"].lower()

    # 2) Controlled vector-similarity duplicate check even with completely different title words
    class _FixedVecProvider:
        provider_name = "fixed-test"
        model_name = "fixed-test-4"

        @property
        def dimension(self) -> int:
            return 4

        @property
        def is_available(self) -> bool:
            return True

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            out: list[list[float]] = []
            for t in texts:
                low = t.lower()
                if "vector-twin" in low:
                    out.append([1.0, 0.0, 0.0, 0.0])
                elif "distinct-alpha" in low:
                    out.append([0.0, 1.0, 0.0, 0.0])
                else:
                    out.append([0.0, 0.0, 1.0, 0.0])
            return out

        def embed_query(self, text: str) -> list[float]:
            return self.embed_documents([text])[0]

    vec_home = tmp_path / ".forge_dup_vec"
    vec_svc = MemoryService(
        ForgeConfig(home_dir=vec_home, db_path=vec_home / "forge.db")
    )
    vec_svc.embedding_provider = _FixedVecProvider()
    vec_svc.retriever.embedding_provider = vec_svc.embedding_provider
    v_app = vec_svc.add_memory(
        ParsedMemoryDraft(
            title="Primary queue drain guard",
            raw_content="vector-twin primary architecture",
            memory_type=MemoryType.DECISION.value,
            project="workers",
        )
    ).hydrated.memory.id
    v_draft = vec_svc.add_memory(
        ParsedMemoryDraft(
            title="Completely unrelated phrasing here",
            raw_content="vector-twin secondary note",
            memory_type=MemoryType.LEARNING.value,
            project="workers",
        ),
        status=MemoryStatus.DRAFT.value,
    ).hydrated
    v_dups = vec_svc.find_potential_duplicates(v_draft)
    assert any(d["id"] == v_app and "vector similarity" in d["reason"] for d in v_dups)

    # 3) FTS5-only mode fallback matches identical commit SHA + type even with distinct title
    fts_home = tmp_path / ".forge_dup_fts"
    fts_svc = MemoryService(ForgeConfig(home_dir=fts_home, db_path=fts_home / "forge.db"))
    fts_svc.embedding_provider = NullEmbeddingProvider()
    fts_base = fts_svc.add_memory(
        ParsedMemoryDraft(
            title="Initial commit title one",
            raw_content="First body.",
            memory_type=MemoryType.BUG.value,
            project="core",
            evidence=[parse_evidence_spec("commit:core@deadbeef", "core")],
        )
    ).hydrated.memory.id
    fts_draft = fts_svc.add_memory(
        ParsedMemoryDraft(
            title="Different wording completely",
            raw_content="Second body.",
            memory_type=MemoryType.BUG.value,
            project="core",
            evidence=[parse_evidence_spec("commit:core@deadbeef", "core")],
        ),
        status=MemoryStatus.DRAFT.value,
    ).hydrated
    fts_dups = fts_svc.find_potential_duplicates(fts_draft)
    assert any(d["id"] == fts_base and "identical commit SHA" in d["reason"] for d in fts_dups)

    # 4) Distinct drafts + bulk approve/reject HTTP endpoint + CLI drafts warning
    d_keep = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Unique Drizzle migration checklist",
            raw_content="Always verify SQL migrations offline before applying.",
            project="billing",
        ),
        status=MemoryStatus.DRAFT.value,
    ).hydrated.memory.id
    d_reject = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Obsolete temporary debug scratchpad",
            raw_content="Noisy scratchpad draft to reject.",
            project="billing",
        ),
        status=MemoryStatus.DRAFT.value,
    ).hydrated.memory.id

    cli_drafts = runner.invoke(
        app,
        [
            "--home",
            str(forge_service.config.home_dir),
            "--db",
            str(forge_service.db.db_path),
            "drafts",
        ],
    )
    assert cli_drafts.exit_code == 0
    assert "Possible duplicate:" in cli_drafts.output

    client = TestClient(create_app(service=forge_service))
    drafts_json = client.get("/drafts").json()
    flagged = next(d for d in drafts_json["drafts"] if d["id"] == dup_draft_id)
    assert any(m["id"] == approved_id for m in flagged["potential_duplicates"])

    # CSRF & validation guards on /api/drafts/bulk
    assert client.post("/api/drafts/bulk", data={"memory_ids": "bad"}).status_code == 415
    assert (
        client.post(
            "/api/drafts/bulk",
            json={"memory_ids": [d_keep], "action": "approve"},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/drafts/bulk",
            json={"memory_ids": [d_keep], "action": "invalid"},
        ).status_code
        == 400
    )

    # Bulk approve valid draft + skip bogus ID; batch embeds and indexes vectors
    app_res = client.post(
        "/api/drafts/bulk",
        json={"memory_ids": [d_keep, "missing001"], "action": "approve"},
    )
    assert app_res.status_code == 200
    app_payload = app_res.json()
    assert app_payload["processed"] == [d_keep]
    assert app_payload["skipped"] == ["missing001"]
    assert d_keep in forge_service.db.list_vec_memory_ids()
    with Session(forge_service.db.engine) as sess:
        emb_row = sess.exec(
            select(MemoryEmbedding).where(MemoryEmbedding.memory_id == d_keep)
        ).first()
        assert emb_row is not None

    # Bulk reject cleans drafts without stray vectors
    rej_res = client.post(
        "/api/drafts/bulk",
        json={"memory_ids": [d_reject, dup_draft_id], "action": "reject"},
    )
    assert rej_res.status_code == 200
    assert rej_res.json()["processed"] == [d_reject, dup_draft_id]
    vec_ids = forge_service.db.list_vec_memory_ids()
    assert d_reject not in vec_ids
    assert dup_draft_id not in vec_ids
