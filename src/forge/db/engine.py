"""SQLite, FTS5, and sqlite-vec database initialization and low-level helpers."""

from __future__ import annotations

import json
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine, select

from forge.config import canonicalize_entity_name
from forge.db.models import (
    Artifact,
    Entity,
    EntityLinkStatus,
    ForgeMeta,
    Memory,
    MemoryArtifact,
    MemoryEmbedding,
    MemoryEntity,
)

try:
    import sqlite_vec  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    sqlite_vec = None


def pack_vector(vec: list[float]) -> bytes:
    """Serialize float vector into little-endian float32 bytes."""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes) -> list[float]:
    """Deserialize little-endian float32 bytes into Python floats."""
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


class DatabaseManager:
    """Manages SQLite engine, FTS5 virtual table, and sqlite-vec vector table."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.vec_enabled = False
        self.engine: Engine = create_engine(
            f"sqlite:///{self.db_path.as_posix()}",
            connect_args={"check_same_thread": False, "timeout": 15.0},
        )
        self._register_sqlite_listeners()
        self.initialize()

    def _register_sqlite_listeners(self) -> None:
        @event.listens_for(self.engine, "connect")
        def _on_connect(dbapi_conn: sqlite3.Connection, _record: object) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.close()
            self._try_load_vec(dbapi_conn)

    def _try_load_vec(self, conn: sqlite3.Connection) -> bool:
        if sqlite_vec is None:
            return False
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            self.vec_enabled = True
            return True
        except Exception:
            try:
                conn.enable_load_extension(False)
            except Exception:
                pass
            return False

    def raw_connection(self) -> sqlite3.Connection:
        """Open a direct sqlite3 connection configured with foreign keys and sqlite-vec."""
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        self._try_load_vec(conn)
        return conn

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Yield a SQLModel session with automatic commit/rollback on exit."""
        with Session(self.engine, expire_on_commit=False) as sess:
            try:
                yield sess
                sess.commit()
            except Exception:
                sess.rollback()
                raise

    def initialize(self) -> None:
        """Create relational tables, run additive migrations, and ensure FTS5 exists."""
        SQLModel.metadata.create_all(self.engine)
        self._run_migrations()
        with self.raw_connection() as conn:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    title,
                    project,
                    summary,
                    body,
                    lesson,
                    tags,
                    entities,
                    artifacts,
                    tokenize='porter unicode61'
                );
                """
            )
            conn.commit()

    def _run_migrations(self) -> None:
        """Apply idempotent, zero-data-loss schema migrations for existing SQLite DBs."""
        with self.raw_connection() as conn:
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(memories);").fetchall()}
            if "deleted_at" not in cols:
                conn.execute("ALTER TABLE memories ADD COLUMN deleted_at DATETIME;")
            if "source_key" not in cols:
                conn.execute("ALTER TABLE memories ADD COLUMN source_key TEXT;")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_memories_deleted_at ON memories (deleted_at);"
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_memories_active_source_key
                ON memories (source_key)
                WHERE source_key IS NOT NULL AND deleted_at IS NULL;
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_memory_links_source_id ON memory_links (source_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_memory_links_target_id ON memory_links (target_id);"
            )
            conn.execute(
                """
                INSERT INTO forge_meta(key, value) VALUES ('schema_version', '3')
                ON CONFLICT(key) DO UPDATE SET value = excluded.value;
                """
            )
            conn.commit()

    def get_meta(self, key: str) -> str | None:
        """Read a key from forge_meta."""
        with Session(self.engine) as sess:
            row = sess.get(ForgeMeta, key)
            return row.value if row else None

    def set_meta(self, key: str, value: str) -> None:
        """Upsert a key into forge_meta."""
        with self.session() as sess:
            row = sess.get(ForgeMeta, key)
            if row is None:
                sess.add(ForgeMeta(key=key, value=value))
            else:
                row.value = value
                sess.add(row)

    def ensure_vec_table(self, vector_dim: int, recreate: bool = False) -> bool:
        """Ensure `memories_vec` exists with the target dimension."""
        if vector_dim <= 0:
            return False
        with self.raw_connection() as conn:
            if not self.vec_enabled:
                return False
            row = conn.execute(
                "SELECT value FROM forge_meta WHERE key = 'active_vector_dim';"
            ).fetchone()
            existing_dim = row["value"] if row else None
            if recreate or (existing_dim is not None and int(existing_dim) != vector_dim):
                conn.execute("DROP TABLE IF EXISTS memories_vec;")
            conn.execute(
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_vec USING vec0(
                    memory_id text primary key,
                    embedding float[{int(vector_dim)}] distance_metric=cosine
                );
                """
            )
            conn.execute(
                """
                INSERT INTO forge_meta(key, value) VALUES ('active_vector_dim', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value;
                """,
                (str(vector_dim),),
            )
            conn.commit()
        return True

    def upsert_vec_embedding(self, memory_id: str, vector: list[float]) -> bool:
        """Insert or replace a single memory vector inside `memories_vec`."""
        return self.upsert_vec_embeddings_batch([(memory_id, vector)])

    def upsert_vec_embeddings_batch(self, items: list[tuple[str, list[float]]]) -> bool:
        """Insert or replace multiple memory vectors in a single transaction."""
        valid = [(mid, vec) for mid, vec in items if vec]
        if not valid:
            return False
        dim = len(valid[0][1])
        if not self.ensure_vec_table(dim):
            return False
        with self.raw_connection() as conn:
            if not self.vec_enabled:
                return False
            for memory_id, vec in valid:
                conn.execute("DELETE FROM memories_vec WHERE memory_id = ?;", (memory_id,))
                conn.execute(
                    "INSERT INTO memories_vec(memory_id, embedding) VALUES (?, ?);",
                    (memory_id, pack_vector(vec)),
                )
            conn.commit()
        return True

    def save_embeddings_batch(
        self,
        items: list[tuple[str, str, list[float]]],
        *,
        model_name: str,
        embedding_version: str,
        chunking_strategy: str,
    ) -> int:
        """Persist MemoryEmbedding rows, update Memory.embedding_id, and sync `memories_vec`."""
        valid = [(mid, thash, vec) for mid, thash, vec in items if vec]
        if not valid:
            return 0
        dim = len(valid[0][2])
        with self.session() as sess:
            for mid, thash, vec in valid:
                emb_row = MemoryEmbedding(
                    memory_id=mid,
                    model_name=model_name,
                    vector_dim=dim,
                    embedding_version=embedding_version,
                    chunking_strategy=chunking_strategy,
                    text_hash=thash,
                    vector_blob=pack_vector(vec),
                )
                sess.add(emb_row)
                sess.flush()
                db_mem = sess.get(Memory, mid)
                if db_mem is not None:
                    db_mem.embedding_id = emb_row.id
                    sess.add(db_mem)

        self.set_meta("active_embedding_model", model_name)
        self.set_meta("active_embedding_version", embedding_version)
        self.upsert_vec_embeddings_batch([(mid, vec) for mid, _thash, vec in valid])
        return len(valid)

    @staticmethod
    def get_or_create_artifact(
        sess: Session,
        *,
        kind: str,
        repo: str | None = None,
        sha: str | None = None,
        external_id: str | None = None,
        uri: str | None = None,
        author: str | None = None,
        timestamp: datetime | None = None,
        metadata_json: str = "{}",
    ) -> Artifact:
        """Fetch an existing matching Artifact or create and flush a new one."""
        stmt = select(Artifact).where(Artifact.kind == kind)
        if sha and repo:
            stmt = stmt.where(Artifact.repo == repo, Artifact.sha == sha)
        elif external_id and repo:
            stmt = stmt.where(Artifact.repo == repo, Artifact.external_id == external_id)
        elif uri:
            stmt = stmt.where(Artifact.uri == uri)
        elif external_id:
            stmt = stmt.where(Artifact.external_id == external_id)
        existing = sess.exec(stmt).first()
        if existing is not None:
            return existing
        art = Artifact(
            kind=kind,
            repo=repo,
            sha=sha,
            external_id=external_id,
            uri=uri,
            author=author,
            timestamp=timestamp,
            metadata_json=metadata_json,
        )
        sess.add(art)
        sess.flush()
        return art

    @staticmethod
    def get_or_create_entity(
        sess: Session,
        kind: str,
        name: str,
        *,
        aliases: dict[str, str] | None = None,
    ) -> Entity:
        """Fetch an existing Entity by `(kind, canonical_name)` or create a new one."""
        resolved_name = canonicalize_entity_name(name, kind=kind, aliases=aliases)
        canonical = resolved_name.lower()
        existing = sess.exec(
            select(Entity).where(Entity.kind == kind, Entity.canonical_name == canonical)
        ).first()
        if existing is not None:
            return existing
        ent = Entity(kind=kind, name=resolved_name, canonical_name=canonical)
        sess.add(ent)
        sess.flush()
        return ent

    def delete_vec_embedding(self, memory_id: str) -> None:
        """Delete a memory vector if `memories_vec` exists."""
        with self.raw_connection() as conn:
            if not self.vec_enabled:
                return
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_vec';"
            ).fetchone()
            if exists:
                conn.execute("DELETE FROM memories_vec WHERE memory_id = ?;", (memory_id,))
                conn.commit()

    def sync_memory_fts(self, memory_id: str) -> None:
        """Refresh the FTS5 index document for a single Memory and its linked graph nodes."""
        with Session(self.engine) as sess:
            mem = sess.get(Memory, memory_id)
            if mem is None or mem.deleted_at is not None:
                self.delete_memory_fts(memory_id)
                return

            entity_names = [
                row.name
                for row in sess.exec(
                    select(Entity)
                    .join(MemoryEntity, MemoryEntity.entity_id == Entity.id)
                    .where(
                        MemoryEntity.memory_id == memory_id,
                        MemoryEntity.status == EntityLinkStatus.CONFIRMED.value,
                    )
                ).all()
            ]
            artifacts = sess.exec(
                select(Artifact)
                .join(MemoryArtifact, MemoryArtifact.artifact_id == Artifact.id)
                .where(MemoryArtifact.memory_id == memory_id)
            ).all()

        artifact_terms: list[str] = []
        for art in artifacts:
            for val in (art.kind, art.repo, art.sha, art.external_id, art.uri):
                if val:
                    artifact_terms.append(val)

        body_parts = [p for p in (mem.what_happened, mem.fix, mem.raw_content) if p]
        tags_text = " ".join(json.loads(mem.tags_json)) if mem.tags_json else ""

        with self.raw_connection() as conn:
            conn.execute("DELETE FROM memories_fts WHERE memory_id = ?;", (memory_id,))
            conn.execute(
                """
                INSERT INTO memories_fts(
                    memory_id, title, project, summary, body, lesson, tags, entities, artifacts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    mem.id,
                    mem.title or "",
                    mem.project or "",
                    mem.summary or "",
                    "\n".join(body_parts),
                    mem.lesson or "",
                    tags_text,
                    " ".join(entity_names),
                    " ".join(artifact_terms),
                ),
            )
            conn.commit()

    def delete_memory_fts(self, memory_id: str) -> None:
        """Remove a memory document from FTS5."""
        with self.raw_connection() as conn:
            conn.execute("DELETE FROM memories_fts WHERE memory_id = ?;", (memory_id,))
            conn.commit()

    def rebuild_fts(self) -> int:
        """Rebuild the entire FTS5 index from active non-deleted relational rows."""
        with self.raw_connection() as conn:
            conn.execute("DELETE FROM memories_fts;")
            conn.commit()
        with Session(self.engine) as sess:
            ids = list(
                sess.exec(
                    select(Memory.id).where(
                        Memory.deleted_at.is_(None),
                        Memory.status == "approved",
                    )
                ).all()
            )
        for mid in ids:
            self.sync_memory_fts(mid)
        return len(ids)

    def clear_active_embeddings(self) -> None:
        """Drop `memories_vec` prior to a full reindex."""
        with self.raw_connection() as conn:
            conn.execute("DROP TABLE IF EXISTS memories_vec;")
            conn.commit()

    def count_embeddings(self, model_name: str | None = None) -> int:
        """Count stored MemoryEmbedding rows, optionally filtered by model."""
        with Session(self.engine) as sess:
            stmt = select(MemoryEmbedding)
            if model_name:
                stmt = stmt.where(MemoryEmbedding.model_name == model_name)
            return len(sess.exec(stmt).all())
