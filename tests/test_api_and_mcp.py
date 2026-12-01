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
