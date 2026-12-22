"""Tests for MCP `propose_memory` draft enforcement, redaction, and deduplication."""

from __future__ import annotations

import json

import pytest

from forge.db.models import MemoryStatus, SourceType
from forge.mcp_server.server import create_mcp_server
from forge.services.memory_service import MemoryService


def _decode(res: object) -> dict:
    structured = getattr(res, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    content = getattr(res, "content", None)
    if content:
        return json.loads(content[0].text)
    raise AssertionError(f"Unexpected MCP call_tool result: {res!r}")


@pytest.mark.asyncio
async def test_mcp_propose_memory_draft_redaction_and_deduplication(
    forge_service: MemoryService,
) -> None:
    mcp = create_mcp_server(service=forge_service)

    proposal_args = {
        "title": "Fix Redis pool exhaustion under burst traffic",
        "memory_type": "bug",
        "project": "worker-api",
        "what_happened": (
            "Connections leaked when API key sk-proj-abcdefghijklmnopqrstuvwxyz123456 failed."
        ),
        "fix": "Configured max_connections=50 with async context manager cleanup.",
        "lesson": "Always bound Redis connection pools and close on exception paths.",
        "artifacts": ["commit:77aa88b", "file:src/cache.py"],
        "technologies": ["Redis", "Python"],
        "tags": ["concurrency", "redis"],
    }

    res1 = _decode(await mcp.call_tool("propose_memory", proposal_args))
    assert res1["status"] == MemoryStatus.DRAFT.value
    assert res1["deduplicated"] is False
    assert res1["redacted_counts"].get("API_KEY") == 1
    draft_id = res1["memory_id"]

    # Stored row must be draft, source=mcp, and redacted in SQLite
    stored = forge_service.get_memory(draft_id)
    assert stored is not None
    assert stored.memory.status == MemoryStatus.DRAFT.value
    assert stored.memory.source_type == SourceType.MCP.value
    assert "sk-proj-" not in stored.memory.raw_content
    assert "[REDACTED:API_KEY]" in (stored.memory.what_happened or "")

    # Draft must be invisible to all read MCP tools and search until confirmed
    assert _decode(await mcp.call_tool("search_memories", {"query": "Redis pool"}))["count"] == 0
    assert _decode(await mcp.call_tool("get_memory", {"memory_id": draft_id}))["found"] is False
    assert (
        _decode(await mcp.call_tool("get_project_timeline", {"project": "worker-api"}))["count"]
        == 0
    )
    assert (
        _decode(await mcp.call_tool("find_related_failures", {"topic": "Redis pool"}))["count"] == 0
    )
    assert forge_service.search("Redis pool") == []

    # Submitting the same proposal again deduplicates to the existing draft
    res2 = _decode(await mcp.call_tool("propose_memory", proposal_args))
    assert res2["deduplicated"] is True
    assert res2["memory_id"] == draft_id
    assert res2["status"] == MemoryStatus.DRAFT.value

    # Confirm via service/CLI -> now visible via MCP read tools & deduplicates as approved
    forge_service.confirm_draft(draft_id)
    search_after = _decode(await mcp.call_tool("search_memories", {"query": "Redis pool"}))
    assert search_after["count"] == 1
    assert search_after["memories"][0]["id"] == draft_id
    assert "commit:worker-api@77aa88b" in search_after["memories"][0]["citations"]

    res3 = _decode(await mcp.call_tool("propose_memory", proposal_args))
    assert res3["deduplicated"] is True
    assert res3["memory_id"] == draft_id
    assert res3["status"] == MemoryStatus.APPROVED.value


@pytest.mark.asyncio
async def test_mcp_propose_memory_outcome_defaults_and_overrides(
    forge_service: MemoryService,
) -> None:
    mcp = create_mcp_server(service=forge_service)

    # Fix present + outcome omitted -> defaults to "solved"
    with_fix = _decode(
        await mcp.call_tool(
            "propose_memory",
            {
                "title": "Resolve Windows detached hook termination",
                "memory_type": "bug",
                "project": "forge",
                "fix": "Spawned child process with DETACHED_PROCESS flags.",
            },
        )
    )
    assert with_fix["outcome"] == "solved"
    stored_fix = forge_service.get_memory(with_fix["memory_id"])
    assert stored_fix is not None
    assert stored_fix.memory.outcome == "solved"

    # No fix + outcome omitted -> defaults to "unknown"
    no_fix = _decode(
        await mcp.call_tool(
            "propose_memory",
            {
                "title": "Investigate intermittent CI flakiness",
                "memory_type": "learning",
                "project": "forge",
            },
        )
    )
    assert no_fix["outcome"] == "unknown"

    # Explicit outcome="partial" overrides the fix-based default cleanly
    explicit_partial = _decode(
        await mcp.call_tool(
            "propose_memory",
            {
                "title": "Mitigated memory spike in batch embedder",
                "memory_type": "bug",
                "project": "forge",
                "fix": "Added chunked batching while investigating peak RSS.",
                "outcome": "partial",
            },
        )
    )
    assert explicit_partial["outcome"] == "partial"
    stored_partial = forge_service.get_memory(explicit_partial["memory_id"])
    assert stored_partial is not None
    assert stored_partial.memory.outcome == "partial"
