"""Tests for git history ingestion and lossless Markdown/JSON export/import."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from typer.testing import CliRunner

from forge.cli import app
from forge.config import ForgeConfig
from forge.db.models import (
    Entity,
    EntityKind,
    Memory,
    MemoryEntity,
    MemoryStatus,
    MemoryType,
    Visibility,
)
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


def test_atomic_source_key_dedup_integrity_error_and_soft_delete_release(
    forge_service: MemoryService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "Concurrent-Repo"
    repo.mkdir()
    for args in (
        ("init",),
        ("config", "user.name", "Kunal Dev"),
        ("config", "user.email", "kunal@example.com"),
    ):
        _git(repo, *args)

    (repo / "main.py").write_text("print(1)\n", encoding="utf-8")
    _git(repo, "add", "main.py")
    _git(repo, "commit", "-m", "feat: first commit")

    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    expected_key = f"git:concurrent-repo:{sha}"

    first = forge_service.ingest_git(repo)
    assert first.imported_count == 1
    first_mem = forge_service.get_memory(first.imported_ids[0])
    assert first_mem is not None
    assert first_mem.memory.source_key == expected_key

    # Active partial unique index must reject raw duplicate source_key at SQLite level
    with pytest.raises(IntegrityError):
        with forge_service.db.session() as sess:
            sess.add(
                Memory(
                    type=MemoryType.COMMIT.value,
                    title="dup",
                    raw_content="dup",
                    normalized_text="dup",
                    content_hash="dup_hash",
                    source_key=expected_key,
                    status=MemoryStatus.APPROVED.value,
                )
            )

    # Simulate a TOCTOU race where pre-check misses but IntegrityError fires on insert
    (repo / "worker.py").write_text("print(2)\n", encoding="utf-8")
    _git(repo, "add", "worker.py")
    _git(repo, "commit", "-m", "feat: worker commit")
    worker_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    forge_service.add_memory(
        ParsedMemoryDraft(
            title="Already inserted concurrently",
            raw_content="race",
            project="Concurrent-Repo",
            source_key=f"git:concurrent-repo:{worker_sha}",
        )
    )
    monkeypatch.setattr(Session, "exec", _wrap_exec_miss_source_key(Session.exec))
    race_summary = forge_service.ingest_git(repo)
    assert race_summary.imported_count == 0
    assert race_summary.skipped_duplicates == 2

    # Soft-deleting frees source_key in partial unique index so re-adding succeeds cleanly
    forge_service.delete_memory(first.imported_ids[0], hard=False)
    readded = forge_service.add_memory(
        ParsedMemoryDraft(
            title="Re-ingested after soft delete",
            raw_content="restored",
            project="Concurrent-Repo",
            source_key=expected_key,
        )
    )
    assert readded.deduplicated is False


def _wrap_exec_miss_source_key(orig_exec):
    def _wrapped(self, stmt, *args, **kwargs):
        res = orig_exec(self, stmt, *args, **kwargs)
        sql_text = str(stmt)
        if "memories.source_key" in sql_text:

            class _EmptyFirst:
                @staticmethod
                def first():
                    return None

            return _EmptyFirst()
        return res

    return _wrapped


def test_framework_detection_no_overtagging_aliases_and_entity_merge(
    forge_service: MemoryService, tmp_path: Path
) -> None:
    repo = tmp_path / "fullstack-app"
    repo.mkdir()
    for args in (
        ("init",),
        ("config", "user.name", "Kunal Dev"),
        ("config", "user.email", "kunal@example.com"),
    ):
        _git(repo, *args)

    # Root manifests
    (repo / "package.json").write_text(
        json.dumps(
            {
                "name": "web",
                "dependencies": {
                    "next": "15.0.0",
                    "gsap": "3.12.0",
                    "lenis": "1.1.0",
                    "tailwindcss": "3.4.0",
                },
            }
        ),
        encoding="utf-8",
    )
    (repo / "requirements.txt").write_text("fastapi==0.115.0\nredis>=5.0\n", encoding="utf-8")
    _git(repo, "add", "package.json", "requirements.txt")
    _git(repo, "commit", "-m", "chore: initialize package.json and requirements.txt")

    (repo / "next.config.ts").write_text("export default {};\n", encoding="utf-8")
    (repo / "tailwind.config.js").write_text("module.exports = {};\n", encoding="utf-8")
    _git(repo, "add", "next.config.ts", "tailwind.config.js")
    _git(repo, "commit", "-m", "chore: configure Next and Tailwind")

    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
    _git(repo, "add", ".github/workflows/ci.yml")
    _git(repo, "commit", "-m", "ci: add workflow")

    (repo / "src").mkdir()
    (repo / "src" / "hero.tsx").write_text("export const Hero = () => null;\n", encoding="utf-8")
    _git(repo, "add", "src/hero.tsx")
    _git(repo, "commit", "-m", "feat(hero): animate scroll reveal using GSAP")

    # Unrelated commit must NOT be over-tagged with Next.js/GSAP/Lenis/FastAPI/Redis
    (repo / "README.md").write_text("# App Docs\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "docs: update contribution guidelines")

    summary = forge_service.ingest_git(repo)
    assert summary.imported_count == 5

    by_title = {}
    for mid in summary.imported_ids:
        item = forge_service.get_memory(mid)
        assert item is not None
        tech_names = {e.name for e, _ in item.entities if e.kind == EntityKind.TECHNOLOGY.value}
        by_title[item.memory.title] = tech_names

    assert {"Next.js", "GSAP", "Lenis", "Tailwind CSS", "FastAPI", "Redis"}.issubset(
        by_title["chore: initialize package.json and requirements.txt"]
    )
    assert {"Next.js", "Tailwind CSS"}.issubset(by_title["chore: configure Next and Tailwind"])
    assert {"GitHub Actions", "YAML"}.issubset(by_title["ci: add workflow"])
    assert "GSAP" in by_title["feat(hero): animate scroll reveal using GSAP"]
    assert "Lenis" not in by_title["feat(hero): animate scroll reveal using GSAP"]
    assert "FastAPI" not in by_title["feat(hero): animate scroll reveal using GSAP"]
    assert by_title["docs: update contribution guidelines"] == set()

    # Alias canonicalization across CLI/service + custom [entities.aliases]
    alias_home = tmp_path / ".forge_alias"
    cfg = ForgeConfig(home_dir=alias_home, db_path=alias_home / "forge.db")
    cfg.embedding.provider = "none"
    cfg.entities.aliases = {"k8s": "Kubernetes"}
    alias_svc = MemoryService(cfg)
    a1 = alias_svc.add_memory(
        ParsedMemoryDraft(
            title="Alias A",
            raw_content="Used nextjs and postgres",
            technologies=["nextjs", "pg", "k8s"],
        )
    )
    a2 = alias_svc.add_memory(
        ParsedMemoryDraft(
            title="Alias B",
            raw_content="Used Next.js and PostgreSQL",
            technologies=["Next.js", "PostgreSQL"],
        )
    )
    t1 = {e.name for e, _ in a1.hydrated.entities if e.kind == EntityKind.TECHNOLOGY.value}
    t2 = {e.name for e, _ in a2.hydrated.entities if e.kind == EntityKind.TECHNOLOGY.value}
    assert t1 == {"Next.js", "PostgreSQL", "Kubernetes"}
    assert t2 == {"Next.js", "PostgreSQL"}

    # Merge split legacy entity rows without PK collisions and refresh FTS5
    with alias_svc.db.session() as sess:
        legacy_ent = Entity(
            kind=EntityKind.TECHNOLOGY.value,
            name="legacy-next",
            canonical_name="legacy-next",
        )
        sess.add(legacy_ent)
        sess.flush()
        target_ent = sess.exec(
            select(Entity).where(
                Entity.kind == EntityKind.TECHNOLOGY.value, Entity.canonical_name == "next.js"
            )
        ).first()
        assert target_ent is not None
        # Both legacy-next and Next.js attached to a1 (collision), and only legacy-next on extra mem
        sess.add(
            MemoryEntity(
                memory_id=a1.hydrated.memory.id,
                entity_id=legacy_ent.id,
                relation="used",
                weight=2.0,
            )
        )
    m_only = alias_svc.add_memory(
        ParsedMemoryDraft(title="Only legacy", raw_content="Migrated app router", project="web")
    ).hydrated.memory.id
    with alias_svc.db.session() as sess:
        legacy_row = sess.exec(
            select(Entity).where(Entity.canonical_name == "legacy-next")
        ).first()
        assert legacy_row is not None
        sess.add(MemoryEntity(memory_id=m_only, entity_id=legacy_row.id, relation="used"))

    merge_res = alias_svc.merge_entities("legacy-next", "Next.js")
    assert merge_res.merged_links == 1
    assert merge_res.deduplicated_links == 1
    assert merge_res.reindexed_memories == 2
    assert alias_svc.search("Next.js", mode="fts")  # FTS5 synced for merged memories
    runner = CliRunner()
    err_res = runner.invoke(
        app,
        [
            "--home",
            str(cfg.home_dir),
            "--db",
            str(cfg.db_path),
            "entity",
            "merge",
            "legacy-next",
            "Next.js",
        ],
    )
    assert err_res.exit_code == 1  # Already removed by merge


def test_wal_safe_backup_and_sensitive_exclusion(tmp_path: Path) -> None:
    home = tmp_path / ".forge_bk"
    db_path = home / "forge.db"
    cfg = ForgeConfig(home_dir=home, db_path=db_path)
    cfg.embedding.provider = "none"
    svc = MemoryService(cfg)

    svc.add_memory(
        ParsedMemoryDraft(
            title="Public caching decision",
            raw_content="Shareable architecture note.",
            visibility=Visibility.SHAREABLE.value,
        )
    )
    svc.add_memory(
        ParsedMemoryDraft(
            title="Private career note",
            raw_content="Private interview prep.",
            visibility=Visibility.PRIVATE.value,
        )
    )
    svc.add_memory(
        ParsedMemoryDraft(
            title="Sensitive secret note",
            raw_content="Confidential customer incident.",
            visibility=Visibility.SENSITIVE.value,
        )
    )

    # Hold an open WAL reader connection simultaneously during backup
    backup_dir_1 = tmp_path / "backup_default"
    runner = CliRunner()
    with closing(sqlite3.connect(db_path)) as open_conn:
        open_conn.execute("SELECT COUNT(*) FROM memories;").fetchone()
        res = runner.invoke(
            app,
            ["--home", str(home), "--db", str(db_path), "backup", "--out", str(backup_dir_1)],
        )
        assert res.exit_code == 0, res.output

    db_files = list(backup_dir_1.glob("forge-backup-*.db"))
    assert len(db_files) == 1
    with closing(sqlite3.connect(db_files[0])) as snap:
        assert snap.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert snap.execute("SELECT COUNT(*) FROM memories;").fetchone()[0] == 3

    md_texts = "\n".join(
        p.read_text(encoding="utf-8") for p in (backup_dir_1 / "markdown").glob("*.md")
    )
    assert "Public caching decision" in md_texts
    assert "Private career note" in md_texts
    assert "Sensitive secret note" not in md_texts

    backup_dir_2 = tmp_path / "backup_sensitive"
    res2 = runner.invoke(
        app,
        [
            "--home",
            str(home),
            "--db",
            str(db_path),
            "backup",
            "--out",
            str(backup_dir_2),
            "--include-sensitive",
        ],
    )
    assert res2.exit_code == 0, res2.output
    md_texts_2 = "\n".join(
        p.read_text(encoding="utf-8") for p in (backup_dir_2 / "markdown").glob("*.md")
    )
    assert "Sensitive secret note" in md_texts_2


def test_git_ingest_sanitizes_remotes_and_blocks_local_file_uris(
    forge_service: MemoryService, tmp_path: Path
) -> None:
    def _init_with_commit(name: str, remote_url: str | None) -> Path:
        repo = tmp_path / name
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Kunal Dev")
        _git(repo, "config", "user.email", "kunal@example.com")
        if remote_url is not None:
            _git(repo, "remote", "add", "origin", remote_url)
        (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", f"feat: init {name}")
        return repo

    local_repo = _init_with_commit("local-only-app", None)
    s_local = forge_service.ingest_git(local_repo)
    assert s_local.imported_count == 1
    mem_local = forge_service.get_memory(s_local.imported_ids[0])
    assert mem_local is not None
    repo_arts_local = [a for a in mem_local.artifacts if a.kind == "repo"]
    assert len(repo_arts_local) == 1
    assert repo_arts_local[0].uri is None
    assert repo_arts_local[0].external_id == "repo:local-only-app"
    assert all(not (a.uri or "").startswith("file:") for a in mem_local.artifacts)
    assert "repo:local-only-app" in mem_local.citation_strings()

    https_repo = _init_with_commit(
        "https-token-app",
        "https://x-access-token:ghp_secretTokenValue123456@github.com/acme/demo-app.git",
    )
    s_https = forge_service.ingest_git(https_repo)
    mem_https = forge_service.get_memory(s_https.imported_ids[0])
    assert mem_https is not None
    repo_art_https = next(a for a in mem_https.artifacts if a.kind == "repo")
    assert repo_art_https.uri == "https://github.com/acme/demo-app.git"
    assert "ghp_secretTokenValue" not in (repo_art_https.uri or "")

    ssh_repo = _init_with_commit("scp-ssh-app", "git@github.com:acme/ssh-repo.git")
    s_ssh = forge_service.ingest_git(ssh_repo)
    mem_ssh = forge_service.get_memory(s_ssh.imported_ids[0])
    assert mem_ssh is not None
    repo_art_ssh = next(a for a in mem_ssh.artifacts if a.kind == "repo")
    assert repo_art_ssh.uri == "git@github.com:acme/ssh-repo.git"

    file_remote_repo = _init_with_commit("file-remote-app", tmp_path.resolve().as_uri())
    s_file = forge_service.ingest_git(file_remote_repo)
    mem_file = forge_service.get_memory(s_file.imported_ids[0])
    assert mem_file is not None
    repo_art_file = next(a for a in mem_file.artifacts if a.kind == "repo")
    assert repo_art_file.uri is None
    assert repo_art_file.external_id == "repo:file-remote-app"
