"""Tests for zero-data-loss SQLite migration from v0.1.0 to v0.2.0."""

from __future__ import annotations

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from sqlmodel import Session, select
from tests.conftest import DeterministicHashEmbedder

from forge.config import ForgeConfig
from forge.db.engine import DatabaseManager
from forge.db.models import Memory, MemoryLink, MemoryLinkType
from forge.ingest.normalize import ParsedMemoryDraft
from forge.services.memory_service import MemoryService


def _build_v01_database(db_path: Path) -> None:
    """Create a realistic v0.1.0 Forge SQLite DB missing `deleted_at` and `memory_links`."""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE forge_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE memories (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            title TEXT NOT NULL,
            project TEXT,
            raw_content TEXT NOT NULL,
            normalized_text TEXT NOT NULL,
            summary TEXT,
            what_happened TEXT,
            fix TEXT,
            lesson TEXT,
            outcome TEXT NOT NULL,
            difficulty INTEGER,
            occurred_at DATETIME NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            source_type TEXT NOT NULL,
            source_uri TEXT,
            content_hash TEXT NOT NULL,
            confidence REAL NOT NULL,
            importance REAL NOT NULL,
            status TEXT NOT NULL,
            visibility TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            embedding_id TEXT,
            extraction_prompt_version TEXT
        );
        CREATE TABLE artifacts (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            external_id TEXT,
            uri TEXT,
            repo TEXT,
            sha TEXT,
            author TEXT,
            timestamp DATETIME,
            metadata_json TEXT NOT NULL
        );
        CREATE TABLE memory_artifacts (
            memory_id TEXT NOT NULL,
            artifact_id TEXT NOT NULL,
            role TEXT NOT NULL,
            created_at DATETIME NOT NULL,
            PRIMARY KEY (memory_id, artifact_id)
        );
        CREATE TABLE entities (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            canonical_name TEXT NOT NULL,
            aliases_json TEXT NOT NULL,
            description TEXT
        );
        CREATE TABLE memory_entities (
            memory_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            relation TEXT NOT NULL,
            weight REAL NOT NULL,
            status TEXT NOT NULL,
            source TEXT NOT NULL,
            PRIMARY KEY (memory_id, entity_id, relation)
        );
        CREATE TABLE reviews (
            id TEXT PRIMARY KEY,
            memory_id TEXT NOT NULL,
            reviewed_at DATETIME NOT NULL,
            recall_score INTEGER NOT NULL,
            next_review_at DATETIME NOT NULL,
            interval_days INTEGER NOT NULL
        );
        CREATE TABLE memory_embeddings (
            id TEXT PRIMARY KEY,
            memory_id TEXT NOT NULL,
            model_name TEXT NOT NULL,
            vector_dim INTEGER NOT NULL,
            embedding_version TEXT NOT NULL,
            chunking_strategy TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            vector_blob BLOB NOT NULL,
            created_at DATETIME NOT NULL
        );
        CREATE TABLE search_logs (
            id TEXT PRIMARY KEY,
            query TEXT NOT NULL,
            mode TEXT NOT NULL,
            latency_ms REAL NOT NULL,
            result_count INTEGER NOT NULL,
            top_result_has_evidence INTEGER NOT NULL,
            created_at DATETIME NOT NULL
        );
        CREATE VIRTUAL TABLE memories_fts USING fts5(
            memory_id UNINDEXED, title, project, summary, body, lesson, tags, entities, artifacts,
            tokenize='porter unicode61'
        );
        INSERT INTO memories VALUES (
            'v01mem000001', 'decision', 'Use SQLite WAL mode', 'forge-core',
            'Switched SQLite to WAL mode for concurrent reads.',
            'Use SQLite WAL mode\nProject: forge-core\nSwitched SQLite to WAL mode.',
            'Use SQLite WAL mode', NULL, 'Enabled PRAGMA journal_mode=WAL',
            'WAL eliminates reader-writer blocks.', 'solved', 2,
            '2026-10-01T10:00:00+00:00', '2026-10-01T10:00:00+00:00',
            '2026-10-01T10:00:00+00:00', 'cli', NULL, 'hash_v01_01',
            1.0, 0.7, 'approved', 'shareable', '["sqlite"]', NULL, NULL
        );
        INSERT INTO artifacts VALUES (
            'v01art000001', 'commit', 'abc1234', NULL, 'forge-core',
            'abc1234', 'Kunal', '2026-10-01T10:00:00+00:00', '{}'
        );
        INSERT INTO memory_artifacts VALUES (
            'v01mem000001', 'v01art000001', 'evidence', '2026-10-01T10:00:00+00:00'
        );
        INSERT INTO memories_fts VALUES (
            'v01mem000001', 'Use SQLite WAL mode', 'forge-core', 'Use SQLite WAL mode',
            'Switched SQLite to WAL mode for concurrent reads.',
            'WAL eliminates reader-writer blocks.', 'sqlite', '', 'abc1234'
        );
        """
    )
    conn.commit()
    conn.close()


def test_v01_to_v02_migration_preserves_data_and_is_idempotent(tmp_path: Path) -> None:
    home = tmp_path / ".forge_v01"
    home.mkdir()
    db_path = home / "forge.db"
    _build_v01_database(db_path)

    # First startup migrates v0.1.0 -> v0.3.0
    db = DatabaseManager(db_path)
    assert db.get_meta("schema_version") == "3"

    with db.raw_connection() as conn:
        mem_cols = {row["name"] for row in conn.execute("PRAGMA table_info(memories);").fetchall()}
        assert "deleted_at" in mem_cols
        assert "source_key" in mem_cols
        indexes = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index';").fetchall()
        }
        assert "ux_memories_active_source_key" in indexes
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        assert "memory_links" in tables

    with Session(db.engine) as sess:
        existing = sess.get(Memory, "v01mem000001")
        assert existing is not None
        assert existing.title == "Use SQLite WAL mode"
        assert existing.deleted_at is None

    # Idempotent second startup and full v0.2.0 service operation
    cfg = ForgeConfig(home_dir=home, db_path=db_path)
    cfg.embedding.provider = "none"
    svc = MemoryService(cfg)
    svc.embedding_provider = DeterministicHashEmbedder()
    svc.retriever.embedding_provider = svc.embedding_provider

    hits = svc.search("SQLite WAL mode")
    assert hits and hits[0].memory.id == "v01mem000001"
    assert len(hits[0].artifacts) == 1

    # Can link new memory to migrated v0.1.0 memory
    new_mem = svc.add_memory(
        ParsedMemoryDraft(
            title="Use SQLite WAL + busy_timeout=5000",
            raw_content="Added busy_timeout alongside WAL.",
            project="forge-core",
        )
    ).hydrated.memory.id
    svc.link_memories(new_mem, "v01mem000001", MemoryLinkType.SUPERSEDES.value)
    with Session(svc.db.engine) as sess:
        links = list(sess.exec(select(MemoryLink)).all())
        assert len(links) == 1


def test_v02_to_v03_migration_adds_source_key_index_and_keeps_legacy_git_dedup(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "legacy-repo"
    repo.mkdir()
    for args in (
        ("init",),
        ("config", "user.name", "Kunal Dev"),
        ("config", "user.email", "kunal@example.com"),
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "feat: initial v02 commit"],
        check=True,
        capture_output=True,
    )
    legacy_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    home = tmp_path / ".forge_v02"
    home.mkdir()
    db_path = home / "forge.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            f"""
            CREATE TABLE forge_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO forge_meta VALUES ('schema_version', '2');
            CREATE TABLE memories (
                id TEXT PRIMARY KEY, type TEXT NOT NULL, title TEXT NOT NULL, project TEXT,
                raw_content TEXT NOT NULL, normalized_text TEXT NOT NULL, summary TEXT,
                what_happened TEXT, fix TEXT, lesson TEXT, outcome TEXT NOT NULL,
                difficulty INTEGER, occurred_at DATETIME NOT NULL, created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL, source_type TEXT NOT NULL, source_uri TEXT,
                content_hash TEXT NOT NULL, confidence REAL NOT NULL, importance REAL NOT NULL,
                status TEXT NOT NULL, visibility TEXT NOT NULL, deleted_at DATETIME,
                tags_json TEXT NOT NULL, embedding_id TEXT, extraction_prompt_version TEXT
            );
            CREATE TABLE artifacts (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, external_id TEXT, uri TEXT,
                repo TEXT, sha TEXT, author TEXT, timestamp DATETIME, metadata_json TEXT NOT NULL
            );
            CREATE TABLE memory_artifacts (
                memory_id TEXT NOT NULL, artifact_id TEXT NOT NULL, role TEXT NOT NULL,
                created_at DATETIME NOT NULL, PRIMARY KEY (memory_id, artifact_id)
            );
            CREATE TABLE entities (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
                canonical_name TEXT NOT NULL, aliases_json TEXT NOT NULL, description TEXT
            );
            CREATE TABLE memory_entities (
                memory_id TEXT NOT NULL, entity_id TEXT NOT NULL, relation TEXT NOT NULL,
                weight REAL NOT NULL, status TEXT NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY (memory_id, entity_id, relation)
            );
            CREATE TABLE reviews (
                id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, reviewed_at DATETIME NOT NULL,
                recall_score INTEGER NOT NULL, next_review_at DATETIME NOT NULL,
                interval_days INTEGER NOT NULL
            );
            CREATE TABLE memory_embeddings (
                id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, model_name TEXT NOT NULL,
                vector_dim INTEGER NOT NULL, embedding_version TEXT NOT NULL,
                chunking_strategy TEXT NOT NULL, text_hash TEXT NOT NULL,
                vector_blob BLOB NOT NULL, created_at DATETIME NOT NULL
            );
            CREATE TABLE memory_links (
                source_id TEXT NOT NULL, target_id TEXT NOT NULL, link_type TEXT NOT NULL,
                note TEXT, created_at DATETIME NOT NULL,
                PRIMARY KEY (source_id, target_id, link_type)
            );
            CREATE TABLE search_logs (
                id TEXT PRIMARY KEY, query TEXT NOT NULL, mode TEXT NOT NULL,
                latency_ms REAL NOT NULL, result_count INTEGER NOT NULL,
                top_result_has_evidence INTEGER NOT NULL, created_at DATETIME NOT NULL
            );
            INSERT INTO memories VALUES (
                'v02mem000001', 'commit', 'feat: initial v02 commit', 'legacy-repo',
                'Commit {legacy_sha[:7]}', 'feat: initial v02 commit', 'feat: initial v02 commit',
                NULL, NULL, NULL, 'solved', NULL, '2026-12-01T10:00:00+00:00',
                '2026-12-01T10:00:00+00:00', '2026-12-01T10:00:00+00:00', 'git',
                'git://legacy-repo@{legacy_sha[:7]}', 'hash_v02', 0.95, 0.45,
                'approved', 'shareable', NULL, '["git"]', NULL, NULL
            );
            INSERT INTO artifacts VALUES (
                'v02art000001', 'commit', '{legacy_sha[:7]}', NULL, 'legacy-repo',
                '{legacy_sha}', 'Kunal Dev', '2026-12-01T10:00:00+00:00', '{{}}'
            );
            INSERT INTO memory_artifacts VALUES (
                'v02mem000001', 'v02art000001', 'source', '2026-12-01T10:00:00+00:00'
            );
            """
        )
        conn.commit()

    cfg = ForgeConfig(home_dir=home, db_path=db_path)
    cfg.embedding.provider = "none"
    svc = MemoryService(cfg)
    assert svc.db.get_meta("schema_version") == "3"

    # Legacy commit has source_key=NULL and is deduplicated via (repo, sha) fallback
    (repo / "next.config.ts").write_text("export default {};\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "next.config.ts"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "chore: configure next config"],
        check=True,
        capture_output=True,
    )
    summary = svc.ingest_git(repo)
    assert summary.scanned_commits == 2
    assert summary.skipped_duplicates == 1
    assert summary.imported_count == 1
    new_mem = svc.get_memory(summary.imported_ids[0])
    assert new_mem is not None
    assert new_mem.memory.source_key is not None
    assert new_mem.memory.source_key.startswith("git:legacy-repo:")
