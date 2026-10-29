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
        with Session(self.engine) as sess:
            try:
                yield sess
                sess.commit()
            except Exception:
                sess.rollback()
                raise
    def initialize(self) -> None:
        """Create relational tables, run additive migrations, and ensure FTS5 exists."""
        SQLModel.metadata.create_all(self.engine)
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
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_memories_deleted_at ON memories (deleted_at);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_memory_links_source_id ON memory_links (source_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_memory_links_target_id ON memory_links (target_id);"
            )
            conn.execute(
                """
                INSERT INTO forge_meta(key, value) VALUES ('schema_version', '2')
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
