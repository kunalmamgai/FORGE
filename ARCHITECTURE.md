# Forge Architecture

This document explains how `forge-locker` (`forge-vault`) ingests, indexes, ranks, verifies, and serves engineering memories locally.

---

## System Data Flow

```mermaid
flowchart LR
    Git["Git post-commit (--limit 5)"] --> Redact["SecretRedactor.redact()"]
    MCP["MCP propose_memory / CLI add"] --> Redact
    Redact --> Gate{"Human Approval Gate"}
    Gate -->|"status = draft"| Drafts["Drafts Queue + Duplicate Check"]
    Drafts -->|"confirm / bulk approve"| DB["SQLite Schema v4 (forge.db)"]
    Gate -->|"CLI add / git ingest"| DB
    DB --> FTS["memories_fts (FTS5 BM25)"]
    DB --> Vec["memories_vec (sqlite-vec)"]
    Repos["~/.forge/repos.json"] --> Stale["StaleCheckService (2s git / 30s TTL)"]
    FTS --> Rank["Hybrid Ranker (rrf_k=25 + weights)"]
    Vec --> Rank
    Stale --> Rank
    Rank --> Out["MCP Tools / CLI / Dashboard (127.0.0.1:8765)"]
```

---

## 1. Ingestion Pipeline

- **Git Hooks (`src/forge/ingest/hooks.py`, `git_ingest.py`):**
  - `forge-vault init` and `forge-vault hook install` write a non-blocking `.git/hooks/post-commit` script using LF (`\n`) endings and POSIX-normalized binary paths.
  - Commits spawn `forge-vault hook run . --detach` with a 60-second stale PID lock (`.git/forge-hook.lock`) and capped error log (`~/.forge/hook.log`, max 1 MB).
  - Each run scans `--limit 5` recent commits to capture rapid burst commits, skips merge/noise commits, sanitizes remote URLs (stripping embedded credentials and blocking `file:///` URIs via `repo:<name>`), and deduplicates atomically via `source_key`.
- **MCP Proposals (`src/forge/mcp_server/server.py`):**
  - `propose_memory` always inserts `status="draft"`, `entity_status="proposed"`, `source_type="mcp"`, defaults `outcome="solved"` when `fix` is non-empty, infers/canonicalizes `project` from artifacts when omitted, and deduplicates by `content_hash`.
- **Redaction (`src/forge/security/redactor.py`):**
  - `SecretRedactor.redact()` runs deterministically on every text field before SQLite persistence.

---

## 2. SQLite Schema v4 (`src/forge/db/engine.py`, `src/forge/db/models.py`)

All relational state, FTS5 full-text indexes, `sqlite-vec` embeddings, and search telemetry live in `~/.forge/forge.db` (plus `-wal`/`-shm`):

| Table | Purpose |
| :--- | :--- |
| `forge_meta` | Key-value schema version (`4`), embedding provider, model, and dimensions |
| `memories` | Core memory records (`status`, `visibility`, `type`, `outcome`, `source_key`, `content_hash`, `embedding_id`, `deleted_at`, `stale_acked_at`) |
| `artifacts` | Evidence items (`repo`, `commit`, `pr`, `file`, `url`, `note`) |
| `memory_artifacts` | Many-to-many join between memories and artifacts |
| `entities` | Graph nodes (`technology`, `project`, `skill`, etc.) unique on `(kind, canonical_name)` |
| `memory_entities` | Status-tracked edges between memories and entities |
| `memory_links` | Directed edges (`supersedes`, `relates_to`, `caused_by`) |
| `memory_embeddings` | Versioned embedding blobs with a `UNIQUE` constraint on `memory_id` |
| `memories_fts` | SQLite FTS5 virtual table (only `status="approved"` and non-deleted rows) |
| `memories_vec` | `sqlite-vec` `vec0` virtual table synced by `rowid` |
| `reviews` | Spaced-repetition review log |
| `search_logs` | Search telemetry (`query`, `caller`, `returned_memory_ids`, `top_score`, latency; skips blank/`*` wildcards) |

---

## 3. Hybrid Retrieval & Ranking (`src/forge/retrieval/search.py`, `src/forge/config.py`)

For each query, `HybridRetriever` merges keyword and semantic signals:

1. **Candidate Scoring:**
   - **FTS5 BM25** normalized via Reciprocal Rank Fusion (`rrf_k = 25`: `(k + 1) / (k + rank)`), weighted by `fts_weight = 1.0`.
   - **`sqlite-vec` cosine similarity** gated by `min_vector_similarity = 0.35`, normalized with the same `rrf_k = 25` curve and `vector_weight = 1.0`.
   - **Exact match boost** (`exact_match_boost = 1.5`) when a query matches a linked commit SHA prefix or filename.
2. **Signal Calibration (`type_multipliers`):**
   - `decision: 1.15`, `bug: 1.15`, `learning: 1.12`, `note: 1.00`, `commit: 0.60` (so auto-imported raw commits do not outrank curated human notes).
3. **Lifecycle Demotion:**
   - Memories targeted by an approved `supersedes` edge receive `superseded_multiplier = 0.50`, keeping historical context discoverable below current decisions.
4. **Near-Duplicate Flagging:**
   - Pending drafts are compared against approved memories using cosine similarity (`duplicate_similarity_threshold = 0.88`) with an offline fallback checking normalized title token Jaccard overlap (`>= 0.75`) and matching `(commit_sha, type)`.

---

## 4. Stale Artifact Detection (`src/forge/services/staleness.py`)

To avoid storing local `file:///` paths inside `forge.db`, local clone paths are stored separately in `~/.forge/repos.json` via `RepoRegistry` (`src/forge/services/repo_registry.py`):

- Each `file` artifact resolves against its registered repo root.
- Results are cached in memory (`ttl_seconds = 30.0`) keyed by `(repo_root, file_path, reference_ts)`, with a `git_timeout_seconds = 2.0` subprocess cap.
- Artifacts resolve to `fresh`, `modified` (newer commits after `occurred_at` / `stale_acked_at`), `deleted` (missing on disk), or `unverified` (repo not registered locally).

---

## 5. Non-Negotiable Engineering Invariants

1. **Foreign keys always enabled:** `PRAGMA foreign_keys = ON;` on every SQLAlchemy `connect` listener and `raw_connection()`.
2. **ORM-before-`raw_connection()` ordering:** Always commit and close any SQLAlchemy write session (`expire_on_commit=False`) before issuing raw SQLite writes to `memories_fts`, `memories_vec`, or `forge_meta`—avoiding `sqlite3.OperationalError: database is locked`.
3. **Explicit `vec0` replacement:** Upsert `memories_vec` via `DELETE` + `INSERT` by `rowid`, and clear `memories.embedding_id` before deleting `memory_embeddings` rows.
4. **Additive, idempotent migrations:** All schema updates go through `DatabaseManager._run_migrations()` with `PRAGMA table_info(...)` guards.
5. **Pre-persistence redaction & draft isolation:** Run `SecretRedactor.redact()` before DB writes; never index `status="draft"` or soft-deleted rows into FTS5 or `memories_vec`.
6. **100% offline tests & UI:** Tests use `FORGE_EMBEDDING_PROVIDER=none` or `DeterministicHashEmbedder` (no HuggingFace downloads), and the dashboard uses vanilla HTML/CSS/JS with zero external CDNs.
