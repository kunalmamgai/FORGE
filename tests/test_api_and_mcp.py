"""Tests for localhost-only FastAPI server, dashboard UI, CSRF JSON guard, and MCP tools."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from forge import __version__
from forge.api.app import create_app
from forge.config import ServerConfig
from forge.db.models import MemoryStatus, MemoryType, Outcome, Visibility
from forge.ingest.hooks import resolve_hook_log_path
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.mcp_server.server import create_mcp_server
from forge.services.memory_service import MemoryService


def _seed_for_interfaces(svc: MemoryService) -> dict[str, str]:
    pub = svc.add_memory(
        ParsedMemoryDraft(
            title="JWT refresh mutex fix",
            raw_content="Stopped reconnect storm by serializing refresh calls.",
            memory_type=MemoryType.BUG.value,
            project="realtime-dashboard",
            fix="Added single refresh mutex + exponential backoff.",
            lesson="Refresh auth tokens centrally.",
            outcome=Outcome.SOLVED.value,
            technologies=["FastAPI", "JWT"],
            evidence=[parse_evidence_spec("commit:3f8a2c1", "realtime-dashboard")],
        )
    ).hydrated.memory.id

    priv = svc.add_memory(
        ParsedMemoryDraft(
            title="Private compensation note",
            raw_content="Private salary number.",
            project="realtime-dashboard",
            visibility=Visibility.PRIVATE.value,
        )
    ).hydrated.memory.id

    sens = svc.add_memory(
        ParsedMemoryDraft(
            title="Sensitive security postmortem",
            raw_content="Sensitive client incident.",
            project="realtime-dashboard",
            visibility=Visibility.SENSITIVE.value,
        )
    ).hydrated.memory.id

    draft = svc.add_memory(
        ParsedMemoryDraft(
            title="Unconfirmed LLM draft on auth",
            raw_content="Needs review.",
            project="realtime-dashboard",
            technologies=["JWT"],
        ),
        status=MemoryStatus.DRAFT.value,
    ).hydrated.memory.id

    return {"public": pub, "private": priv, "sensitive": sens, "draft": draft}


def test_server_config_blocks_non_loopback_by_default() -> None:
    with pytest.raises(ValueError, match="Refusing non-loopback"):
        ServerConfig(host="0.0.0.0", port=8765)


def test_fastapi_dashboard_csrf_guard_and_endpoints(forge_service: MemoryService) -> None:
    ids = _seed_for_interfaces(forge_service)
    app = create_app(service=forge_service)
    client = TestClient(app)

    # Zero-CDN 4-tab obsidian dashboard renders cleanly and no wildcard CORS is present
    dash_res = client.get("/")
    assert dash_res.status_code == 200
    assert "FORGE" in dash_res.text
    for tab_text in (
        "Drafts &amp; Memories",
        "AI Activity Feed",
        "Vault Health &amp; Eval",
        "Repos, Hooks &amp; Entities",
        "forge.hookRepos.v1",
        "Bulk Approve",
        "Possible Duplicate",
        "Auto-imported commit",
        "Still Valid",
    ):
        assert tab_text in dash_res.text
    assert "https://cdn." not in dash_res.text
    assert "https://unpkg." not in dash_res.text
    assert "https://fonts." not in dash_res.text
    assert "access-control-allow-origin" not in {k.lower() for k in dash_res.headers}

    # Mutating endpoints strictly reject non-JSON payloads (415) and cross-origin headers (403)
    assert (
        client.post(
            f"/drafts/{ids['draft']}/confirm",
            data={"fake": "form"},
        ).status_code
        == 415
    )
    assert client.delete(f"/memories/{ids['public']}").status_code == 415
    assert (
        client.post(
            "/api/ops/repair",
            json={"dry_run": True},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/memories/{ids['public']}",
            json={"project": "hijack"},
            headers={"Referer": "https://evil.example/form.html"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/ops/repair",
            json={"dry_run": True},
            headers={"Origin": "null"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/ops/repair",
            json={"dry_run": True},
            headers={"Origin": "http://127.0.0.1:8765"},
        ).status_code
        == 200
    )

    health_res = client.get("/health")
    assert health_res.status_code == 200
    assert health_res.json()["version"] == __version__ == "0.4.0"
    assert client.get("/projects").json()["projects"][0]["project"] == "realtime-dashboard"
    assert client.get("/memories/" + ids["public"]).status_code == 200
    assert client.get("/memories/does-not-exist").status_code == 404

    search_res = client.get("/search", params={"q": "JWT refresh", "since": "7d"})
    assert search_res.status_code == 200
    assert search_res.json()["results"][0]["memory"]["id"] == ids["public"]
    assert client.get("/search", params={"q": "JWT", "since": "bad-date"}).status_code == 400

    ask_res = client.post("/ask", json={"question": "What happened with JWT?"})
    assert ask_res.status_code == 200
    assert ask_res.json()["mode"] == "no-llm"

    tl_res = client.get("/timeline/realtime-dashboard")
    assert tl_res.status_code == 200
    assert tl_res.json()["count"] >= 1

    skills_res = client.get("/skills")
    assert skills_res.status_code == 200
    assert any(s["name"] == "JWT" for s in skills_res.json()["skills"])

    # Confirm draft via REST with application/json
    confirm_res = client.post(f"/drafts/{ids['draft']}/confirm", json={})
    assert confirm_res.status_code == 200
    assert confirm_res.json()["status"] == "approved"

    # Update, link, unlink, and soft-delete via REST
    upd_res = client.put(
        f"/memories/{ids['draft']}",
        json={
            "title": "Confirmed auth decision",
            "raw_content": "Confirmed details.",
            "project": "realtime-dashboard",
        },
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["memory"]["title"] == "Confirmed auth decision"

    link_res = client.post(
        "/links",
        json={
            "source_id": ids["draft"],
            "target_id": ids["public"],
            "link_type": "relates_to",
        },
    )
    assert link_res.status_code == 200

    unlink_res = client.request(
        "DELETE",
        "/links",
        json={
            "source_id": ids["draft"],
            "target_id": ids["public"],
            "link_type": "relates_to",
        },
    )
    assert unlink_res.status_code == 200

    del_res = client.request("DELETE", f"/memories/{ids['draft']}", json={})
    assert del_res.status_code == 200
    assert client.get(f"/memories/{ids['draft']}").status_code == 404


@pytest.mark.asyncio
async def test_mcp_server_tools_and_visibility_enforcement(forge_service: MemoryService) -> None:
    ids = _seed_for_interfaces(forge_service)
    mcp = create_mcp_server(service=forge_service)

    tools = await mcp.list_tools()
    tool_map = {t.name: t for t in tools}
    assert set(tool_map) == {
        "search_memories",
        "get_memory",
        "get_project_timeline",
        "get_skill_profile",
        "find_related_failures",
        "propose_memory",
    }
    for name, tool in tool_map.items():
        assert tool.annotations is not None
        assert tool.annotations.destructive_hint is False
        if name == "propose_memory":
            assert tool.annotations.read_only_hint is False
        else:
            assert tool.annotations.read_only_hint is True

    def _decode(res: object) -> dict:
        structured = getattr(res, "structured_content", None)
        if isinstance(structured, dict):
            return structured
        content = getattr(res, "content", None)
        if content:
            return json.loads(content[0].text)
        raise AssertionError(f"Unexpected MCP call_tool result: {res!r}")

    search_payload = _decode(await mcp.call_tool("search_memories", {"query": "JWT refresh"}))
    returned_ids = {m["id"] for m in search_payload["memories"]}
    assert ids["public"] in returned_ids
    assert ids["private"] not in returned_ids
    assert ids["sensitive"] not in returned_ids
    assert ids["draft"] not in returned_ids
    assert search_payload["memories"][0]["citations"]

    for restricted_key in ("private", "sensitive", "draft"):
        blocked = _decode(await mcp.call_tool("get_memory", {"memory_id": ids[restricted_key]}))
        assert blocked["found"] is False

    allowed = _decode(await mcp.call_tool("get_memory", {"memory_id": ids["public"]}))
    assert allowed["found"] is True
    assert allowed["memory"]["id"] == ids["public"]

    timeline_payload = _decode(
        await mcp.call_tool("get_project_timeline", {"project": "realtime-dashboard"})
    )
    assert {m["id"] for m in timeline_payload["timeline"]} == {ids["public"]}

    skills_payload = _decode(await mcp.call_tool("get_skill_profile", {"skill": "FastAPI"}))
    assert skills_payload["count"] == 1
    assert skills_payload["skills"][0]["failure_count"] == 1

    failures_payload = _decode(await mcp.call_tool("find_related_failures", {"topic": "JWT"}))
    assert failures_payload["count"] >= 1
    assert failures_payload["failures"][0]["id"] == ids["public"]

    mcp_activity = forge_service.get_search_activity(caller="mcp", limit=10)
    assert [item.query for item in mcp_activity] == ["JWT", "JWT refresh"]
    assert all(item.caller == "mcp" for item in mcp_activity)
    assert all(item.top_score is not None for item in mcp_activity)
    assert all(
        any(m["id"] == ids["public"] for m in item.returned_memories) for item in mcp_activity
    )


def test_track_b_dashboard_api_endpoints_and_guards(
    forge_service: MemoryService,
    tmp_path: Path,
) -> None:
    m_old = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Legacy API pagination bug",
            raw_content="Offset pagination skipped rows under concurrent writes.",
            memory_type=MemoryType.BUG.value,
            project=None,
            technologies=["fastapi", "gemini-api"],
            evidence=[parse_evidence_spec("file:pagination.py")],
        )
    ).hydrated.memory.id
    m_new = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Keyset cursor pagination decision",
            raw_content="Switched API pagination to deterministic keyset cursors.",
            memory_type=MemoryType.DECISION.value,
            project="core-api",
            technologies=["FastAPI", "Gemini"],
            evidence=[parse_evidence_spec("file:cursor.py", "core-api")],
        )
    ).hydrated.memory.id
    m_draft = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Draft missing project assignment",
            raw_content="Unassigned draft waiting for review.",
            memory_type=MemoryType.LEARNING.value,
            project=None,
        ),
        status=MemoryStatus.DRAFT.value,
    ).hydrated.memory.id

    hook_log = resolve_hook_log_path(forge_service.config.resolved_home())
    hook_log.parent.mkdir(parents=True, exist_ok=True)
    hook_log.write_text("line 1 ok\nline 2 ok\n", encoding="utf-8")

    app = create_app(service=forge_service)
    client = TestClient(app)

    # Search with caller tracking + activity endpoint
    assert client.get("/search", params={"q": "pagination"}).status_code == 200
    act_res = client.get("/api/activity", params={"caller": "web", "limit": 10})
    assert act_res.status_code == 200
    act_data = act_res.json()
    assert act_data["count"] == 1
    assert act_data["activity"][0]["query"] == "pagination"
    assert act_data["activity"][0]["caller"] == "web"
    assert act_data["activity"][0]["returned_memories"]

    # Vault health endpoint
    vault_res = client.get("/api/health/vault")
    assert vault_res.status_code == 200
    vault = vault_res.json()
    assert vault["version"] == "0.4.0"
    assert vault["schema_version"] == "4"
    assert vault["approved"] == 2
    assert vault["drafts"] == 1
    assert vault["indexed_vectors"] == 2
    assert vault["vector_drift"] == 0
    assert vault["db_size_bytes"] > 0
    assert vault["hook_log_exists"] is True
    assert vault["hook_log_tail"] == ["line 1 ok", "line 2 ok"]

    # Repair & backup ops
    dry_rep = client.post("/api/ops/repair", json={"dry_run": True})
    assert dry_rep.status_code == 200
    assert dry_rep.json()["dry_run"] is True

    rep_res = client.post("/api/ops/repair", json={"dry_run": False})
    assert rep_res.status_code == 200
    assert rep_res.json()["total_approved"] == 2
    assert rep_res.json()["total_indexed"] == 2

    bkp_dir = tmp_path / "backups"
    bkp_res = client.post("/api/ops/backup", json={"out_dir": str(bkp_dir)})
    assert bkp_res.status_code == 200
    bkp_json = bkp_res.json()
    assert Path(bkp_json["sqlite_path"]).exists()
    assert bkp_json["memory_count"] == 3

    # Eval ops: missing path -> 404, directory -> 400, valid JSON -> hybrid + fts_only
    missing_eval = tmp_path / "missing.json"
    assert client.post("/api/ops/eval", json={"eval_path": str(missing_eval)}).status_code == 404
    assert client.post("/api/ops/eval", json={"eval_path": str(tmp_path)}).status_code == 400

    eval_file = tmp_path / "eval.json"
    eval_file.write_text(
        json.dumps([{"query": "keyset cursor pagination", "expected_memory_ids": [m_new]}]),
        encoding="utf-8",
    )
    eval_res = client.post("/api/ops/eval", json={"eval_path": str(eval_file), "compare_fts": True})
    assert eval_res.status_code == 200
    eval_data = eval_res.json()
    assert eval_data["hybrid"]["total_cases"] == 1
    assert eval_data["hybrid"]["hit_at_1"] == 1.0
    assert eval_data["fts_only"]["hit_at_1"] == 1.0
    assert client.get("/api/activity").json()["count"] == 1

    # PATCH memory: keep artifacts & sync approved vectors; never embed drafts
    patch_app = client.patch(f"/api/memories/{m_old}", json={"project": "core-api"})
    assert patch_app.status_code == 200
    assert patch_app.json()["memory"]["project"] == "core-api"
    assert patch_app.json()["memory"]["artifacts"]
    assert m_old in forge_service.db.list_vec_memory_ids()

    patch_draft = client.patch(f"/api/memories/{m_draft}", json={"project": "core-api"})
    assert patch_draft.status_code == 200
    assert patch_draft.json()["memory"]["project"] == "core-api"
    assert patch_draft.json()["memory"]["status"] == "draft"
    assert m_draft not in forge_service.db.list_vec_memory_ids()

    # Memory links: self-link -> 400, missing ID -> 404, duplicate -> idempotent 200
    assert (
        client.post(
            f"/api/memories/{m_new}/links",
            json={"target_id": m_new, "relation": "supersedes"},
        ).status_code
        == 400
    )
    assert (
        client.post(
            f"/api/memories/{m_new}/links",
            json={"target_id": "nonexistent1", "relation": "supersedes"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/memories/nonexistent2/links",
            json={"target_id": m_old, "relation": "supersedes"},
        ).status_code
        == 404
    )
    link1 = client.post(
        f"/api/memories/{m_new}/links",
        json={"target_id": m_old, "relation": "supersedes"},
    )
    assert link1.status_code == 200
    assert link1.json()["relation"] == "supersedes"
    link2 = client.post(
        f"/api/memories/{m_new}/links",
        json={"target_id": m_old, "relation": "supersedes"},
    )
    assert link2.status_code == 200
    assert m_new in client.get(f"/memories/{m_old}").json()["superseded_by"]

    # Entities listing & merge
    ent_res = client.get("/api/entities")
    assert ent_res.status_code == 200
    assert any(e["name"] == "gemini-api" for e in ent_res.json()["entities"])

    merge_res = client.post(
        "/api/entities/merge",
        json={"source": "gemini-api", "target": "Gemini", "kind": "technology"},
    )
    assert merge_res.status_code == 200
    assert merge_res.json()["target_name"] == "Gemini"
    merged_names = {e["name"] for e in client.get("/api/entities").json()["entities"]}
    assert "gemini-api" not in merged_names
    assert "Gemini" in merged_names

    # Hooks status & install guards + live temp git repo upgrade
    bad_repo_payload = {"repo_path": str(tmp_path / "missing_repo")}
    assert client.post("/api/hooks/install", json=bad_repo_payload).status_code == 400
    non_git_dir = tmp_path / "plain_dir"
    non_git_dir.mkdir()
    assert (
        client.post("/api/hooks/install", json={"repo_path": str(non_git_dir)}).status_code
        == 400
    )

    git_repo = tmp_path / "sample_repo"
    git_repo.mkdir()
    subprocess.run(["git", "init", str(git_repo)], check=True, capture_output=True)
    legacy_hook = git_repo / ".git" / "hooks" / "post-commit"
    legacy_hook.parent.mkdir(parents=True, exist_ok=True)
    legacy_hook.write_text(
        "#!/bin/sh\n# >>> forge-post-commit >>>\nforge hook run . &\n"
        "# <<< forge-post-commit <<<\n",
        encoding="utf-8",
    )

    st_before = client.get("/api/hooks/status", params={"paths": str(git_repo)})
    assert st_before.status_code == 200
    assert st_before.json()["repos"][0]["status"] == "legacy"

    inst_res = client.post("/api/hooks/install", json={"repo_path": str(git_repo)})
    assert inst_res.status_code == 200
    assert inst_res.json()["status"] == "detached"

    st_after = client.get("/api/hooks/status", params={"paths": str(git_repo)})
    assert st_after.status_code == 200
    assert st_after.json()["repos"][0]["status"] == "detached"
