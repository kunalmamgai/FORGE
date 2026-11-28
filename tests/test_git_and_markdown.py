"""Tests for git history ingestion and lossless Markdown/JSON export/import."""

from __future__ import annotations

import subprocess
from pathlib import Path

from forge.db.models import MemoryType, Visibility
from forge.ingest.markdown import (
    export_memories_json,
    export_memories_markdown,
    import_markdown_path,
)
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.services.memory_service import MemoryService


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_git_ingest_filters_noise_redacts_secrets_and_deduplicates(
    forge_service: MemoryService, tmp_path: Path
) -> None:
    repo = tmp_path / "realtime-api"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Kunal Dev")
    _git(repo, "config", "user.email", "kunal@example.com")

    (repo / "app.py").write_text("print('hello')\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: initialize FastAPI service")

    (repo / "auth.py").write_text("TOKEN_TTL = 300\n", encoding="utf-8")
    _git(repo, "add", "auth.py")
    _git(
        repo,
        "commit",
        "-m",
        "fix(auth): prevent token leak",
        "-m",
        "Removed leaked key sk-proj-secretvalue1234567890123456 from logs.",
    )

    (repo / "README.md").write_text("# readme\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "wip temporary save")

    summary = forge_service.ingest_git(repo)
    assert summary.scanned_commits == 3
    assert summary.imported_count == 2
    assert summary.skipped_noise == 1
    assert summary.redactions_applied >= 1

    # Re-ingesting same repo deduplicates existing commits
    summary2 = forge_service.ingest_git(repo)
    assert summary2.imported_count == 0
    assert summary2.skipped_duplicates == 2

    hits = forge_service.search("prevent token leak")
    assert hits
    mem = hits[0].memory
    assert mem.title == "fix(auth): prevent token leak"
    assert mem.type == MemoryType.BUG.value
    assert "sk-proj-" not in mem.raw_content
    assert "[REDACTED:API_KEY]" in mem.raw_content
    assert any(a.kind == "commit" for a in hits[0].artifacts)
    assert any(a.kind == "file" and a.external_id == "auth.py" for a in hits[0].artifacts)
    assert any(e.name == "Python" for e, _ in hits[0].entities)


def test_markdown_roundtrip_and_visibility_filtering(
    forge_service: MemoryService, tmp_path: Path
) -> None:
    forge_service.add_memory(
        ParsedMemoryDraft(
            title="Fix race condition in queue worker",
            raw_content="Added idempotency keys.",
            memory_type=MemoryType.BUG.value,
            project="queue-service",
            what_happened="Duplicate messages processed concurrently.",
            fix="Enforced unique idempotency key per job.",
            lesson="Consumers must be idempotent.",
            technologies=["Python", "Redis"],
            tags=["concurrency"],
            evidence=[parse_evidence_spec("commit:91c3f2a", "queue-service")],
        )
    )
    forge_service.add_memory(
        ParsedMemoryDraft(
            title="Private interview debrief",
            raw_content="Notes for self.",
            visibility=Visibility.PRIVATE.value,
        )
    )
    forge_service.add_memory(
        ParsedMemoryDraft(
            title="Sensitive incident details",
            raw_content="Confidential customer impact.",
            visibility=Visibility.SENSITIVE.value,
        )
    )

    export_dir = tmp_path / "exported_md"
    _bundle, count = export_memories_markdown(forge_service.db, output_path=export_dir)
    assert count == 1  # Only shareable exported by default

    json_path = tmp_path / "export.json"
    _jtext, jcount = export_memories_json(
        forge_service.db, output_path=json_path, include_private=True
    )
    assert jcount == 2  # Shareable + private, still excludes sensitive

    # Import exported Markdown into a fresh Forge DB and verify lossless round-trip
    drafts = import_markdown_path(export_dir)
    assert len(drafts) == 1
    d = drafts[0]
    assert d.title == "Fix race condition in queue worker"
    assert d.project == "queue-service"
    assert "Redis" in d.technologies
    assert d.lesson == "Consumers must be idempotent."
    assert any(e.kind == "commit" and e.sha == "91c3f2a" for e in d.evidence)
