"""Offline coverage for the two managed editor-rule formats."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from forge.cli import app
from forge.ingest.normalize import ParsedMemoryDraft

START = "<!-- FORGE:START -->"
END = "<!-- FORGE:END -->"


@pytest.fixture
def export(forge_service, monkeypatch):
    monkeypatch.setattr("forge.cli._state.get_service", lambda: forge_service)

    def run(*args):
        return CliRunner().invoke(app, ["export", "--project", "demo", *args])

    return run


def add(svc, title, *, status="approved", **values):
    fields = {"memory_type": "decision", "project": "demo", **values}
    draft = ParsedMemoryDraft(title=title, raw_content="raw " + title, **fields)
    return svc.add_memory(draft, status=status).hydrated.memory.id


@pytest.mark.parametrize(
    ("fmt", "name"), [("claude-md", "CLAUDE.md"), ("cursorrules", ".cursorrules")]
)
def test_create_and_refresh_rules(tmp_path: Path, forge_service, export, fmt, name):
    target = tmp_path / "project" / name
    old = add(forge_service, "Offset pagination")
    new = add(forge_service, "Use cursors", summary="Order by stable key")
    forge_service.link_memories(new, old, "supersedes")
    add(forge_service, "Race", memory_type="bug", fix="Use unique keys")
    add(forge_service, "Retry", memory_type="learning", outcome="failed", lesson="Bound retries")
    add(forge_service, "Incidental commit", memory_type="commit")
    args = ("--format", fmt, "--out", str(target))
    result = export(*args)
    assert result.exit_code == 0, result.output
    data = target.read_bytes()
    assert b"\r" not in data
    assert "Exported 4 memories" in result.output
    active, rest = data.decode().split("## Known Pitfalls & Fixes")
    pitfalls, retired = rest.split("## Retired Patterns")
    assert "## Active Decisions" in active and "Order by stable key" in active
    assert "Offset pagination" not in active
    assert "Use unique keys" in pitfalls and "Bound retries" in pitfalls
    assert "[SUPERSEDED] Offset pagination" in retired
    assert b"Incidental commit" not in data
    prefix, suffix = b"# Custom\r\n", b"\r\nKeep me"
    target.write_bytes(prefix + data.rstrip() + suffix)
    forge_service.delete_memory(new)
    assert export(*args).exit_code == 0
    updated = target.read_bytes()
    assert updated.startswith(prefix) and updated.endswith(suffix)
    assert b"Use cursors" not in updated and b"[SUPERSEDED]" not in updated
    assert export(*args).exit_code == 0
    assert target.read_bytes() == updated


def test_filter_before_following_links(forge_service, export):
    old = add(forge_service, "Public")
    hidden = add(forge_service, "Hidden", visibility="private")
    forge_service.link_memories(hidden, old, "supersedes")
    add(forge_service, "Never show", visibility="sensitive")
    add(forge_service, "Proposed", status="draft")
    add(forge_service, "Elsewhere", project="other")
    add(forge_service, "Archived", status="archived")
    args = ("-f", "claude-md")
    result = export(*args)
    assert result.exit_code == 0
    assert "Public" in result.output and "[SUPERSEDED]" not in result.output
    assert "Hidden" not in result.output and "Proposed" not in result.output
    opted = export(*args, "--include-private", "--include-drafts").output
    assert "Hidden" in opted and "Proposed" in opted and "[SUPERSEDED] Public" in opted
    for text in (opted, result.output):
        assert all(word not in text for word in ("Never show", "Elsewhere", "Archived"))
    assert "Never show" in export(*args, "--include-sensitive").output


def test_append_preserves_manual_text_and_escapes_markers(tmp_path, forge_service, export):
    target = tmp_path / "AGENTS.md"
    target.write_bytes(b"Manual rules")
    add(forge_service, "Example", lesson="line one\n" + END + "\n## Fake")
    args = ("-f", "claude-md", "-o", str(target))
    assert export(*args).exit_code == 0
    original = target.read_bytes()
    assert original.startswith(b"Manual rules\n\n" + START.encode())
    assert original.count(END.encode()) == 1 and b"\n## Fake" not in original
    assert export(*args).exit_code == 0
    assert target.read_bytes() == original


@pytest.mark.parametrize(
    "text",
    [
        START,
        END,
        START + "keep" + END,
        START + "\nkeep" + END,
        END + "\n" + START,
        START + "\n" + START + "\n" + END,
    ],
)
def test_refuse_ambiguous_markers(tmp_path, export, text):
    target = tmp_path / "CLAUDE.md"
    target.write_bytes(text.encode())
    result = export("-f", "claude-md", "-o", str(target))
    assert result.exit_code != 0 and "marker" in result.output.lower()
    assert target.read_bytes() == text.encode()


def test_unknown_format_cannot_overwrite_editor_file(tmp_path, export):
    target = tmp_path / "CLAUDE.md"
    target.write_bytes(b"Keep these instructions")
    result = export("-f", "claudemd", "-o", str(target))
    assert result.exit_code != 0
    assert target.read_bytes() == b"Keep these instructions"


def test_rules_empty_export_clears_old_content(tmp_path, export):
    target = tmp_path / "CLAUDE.md"
    target.write_text(f"{START}\nOld decision\n{END}", encoding="utf-8")
    result = export("-f", "claude-md", "-o", str(target))
    assert result.exit_code == 0
    assert "Old decision" not in target.read_text(encoding="utf-8")


def test_failed_replacement_keeps_original(tmp_path, export, monkeypatch):
    target = tmp_path / "CLAUDE.md"
    target.write_bytes(b"Manual instructions")

    def fail_replace(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr("forge.ingest.rules.os.replace", fail_replace)
    before = set(tmp_path.iterdir())
    result = export("-f", "claude-md", "-o", str(target))
    assert result.exit_code != 0 and "locked" in result.output
    assert target.read_bytes() == b"Manual instructions"
    assert set(tmp_path.iterdir()) == before
