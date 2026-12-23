"""Tests for localhost-only FastAPI server, dashboard UI, CSRF JSON guard, and MCP tools."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from forge.api.app import create_app
from forge.config import ServerConfig
from forge.db.models import MemoryStatus, MemoryType, Outcome, Visibility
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

    # Zero-CDN dashboard renders cleanly and no wildcard CORS is present
    dash_res = client.get("/")
    assert dash_res.status_code == 200
    assert "Forge" in dash_res.text
    assert "https://cdn." not in dash_res.text
    assert "access-control-allow-origin" not in {k.lower() for k in dash_res.headers}

    # Mutating endpoints strictly reject non-JSON payloads (415)
    assert (
        client.post(
            f"/drafts/{ids['draft']}/confirm",
            data={"fake": "form"},
        ).status_code
        == 415
    )
    assert client.delete(f"/memories/{ids['public']}").status_code == 415

    assert client.get("/health").status_code == 200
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
