# Adopting or Extending Forge's Architecture

This guide is for engineers who want to customize Forge, integrate it into internal developer tooling, or adapt its local-first SQLite + FTS5 + vector graph architecture in their own systems.

---

## 1. Module-by-Module Code Map

```text
src/forge/
├── config.py                  # Pydantic config models (ForgeConfig), TOML load/save, FORGE_* overrides
├── cli.py                     # Typer + Rich CLI & `forge hook` subcommands (`forge = "forge.cli:main"`)
├── db/
│   ├── models.py              # SQLModel tables, StrEnums, tags/metadata helpers, ON DELETE CASCADE FKs
│   └── engine.py              # DatabaseManager: WAL/FK PRAGMAs, migrations, FTS5 & sqlite-vec sync
├── security/
│   └── redactor.py            # SecretRedactor: regex rules + Shannon entropy token masking
├── ingest/
│   ├── normalize.py           # ParsedMemoryDraft, EvidenceSpec parsing, SHA-256 content_hash, Markdown YAML
│   ├── git_ingest.py          # git log parser, noise filters, SHA dedup, tech inference, secret redaction
│   ├── hooks.py               # LF/POSIX Git Bash post-commit hook installer + 60s stale lock guard
│   └── markdown.py            # Markdown/JSON exporters and multi-chunk Markdown importer
├── providers/
│   ├── base.py                # Runtime-checkable Protocols: EmbeddingProvider, LLMProvider, RerankerProvider
│   ├── embeddings.py          # FastEmbed, Ollama, OpenAI, SentenceTransformer, Null providers
│   ├── llm.py                 # NoLLM, Ollama, OpenAI, Anthropic, Gemini (with _CloudConsentMixin)
│   ├── reranker.py            # NoRerankerProvider baseline
│   └── factory.py             # Config-driven provider factory functions
├── retrieval/
│   └── search.py              # HybridRetriever, parse_time_filter, build_fts_query, RRF + supersedes scoring
├── services/
│   ├── memory_service.py      # MemoryService facade (CRUD, drafts, links, ask, timeline, skills, reindex, stats)
│   └── eval.py                # run_eval_file benchmark runner (Hit@5, Hit@10, MRR, p50/p95 latency)
├── api/
│   ├── app.py                 # FastAPI app, JSON CSRF middleware, REST routes, static dashboard serving
│   └── static/index.html      # Zero-CDN single-file web UI
└── mcp_server/
    └── server.py              # MCP stdio server enforcing approved+shareable reads & draft-only proposals
```

---

## 2. Storage, Transaction & Sync Pattern (`db/engine.py`)

Forge stores both structured graph relations and search indexes inside a single SQLite file while keeping relational writes transactional and search indexes crash-consistent.

### SQLite Connection Invariants

1. **WAL, Foreign Keys & Timeouts on Every Connection:**
   - SQLAlchemy's `connect` listener executes `PRAGMA journal_mode=WAL;`, `PRAGMA foreign_keys=ON;`, `PRAGMA synchronous=NORMAL;`, and `PRAGMA busy_timeout=5000;`, then loads the `sqlite-vec` extension (`_try_load_vec`).
   - Direct `DatabaseManager.raw_connection()` calls execute `PRAGMA foreign_keys=ON;` and `PRAGMA busy_timeout=5000;` and load `sqlite-vec` as well.
   - `PRAGMA foreign_keys=ON` is essential so `forge delete <id> --hard` cascades deletes across `memory_artifacts`, `memory_entities`, `memory_embeddings`, `memory_links`, and `reviews`.
2. **`expire_on_commit=False` on Sessions:**
   - `DatabaseManager.session()` uses `Session(self.engine, expire_on_commit=False)` so callers can read fields like `mem.id` safely after the context commits.
3. **Never Nest `raw_connection()` Writes Inside Open ORM Transactions:**
   - Virtual tables (`memories_fts` via FTS5 and `memories_vec` via `sqlite-vec` `vec0`) are managed over `sqlite3` `raw_connection()`, whereas relational models (`Memory`, `Artifact`, `MemoryEntity`, etc.) are committed through SQLAlchemy/SQLModel sessions (`with self.db.session(): ...`).
   - All `raw_connection()` mutations (`sync_memory_fts`, `delete_memory_fts`, `upsert_vec_embeddings_batch`, `delete_vec_embedding`, `clear_active_embeddings`) **must run strictly after** the `with self.db.session():` block exits and commits. Executing raw SQLite writes while a SQLAlchemy write transaction holds a write lock causes `sqlite3.OperationalError: database is locked`.
4. **Vector Dimension Portability:**
   - Actual float32 vectors and model metadata (`model_name`, `vector_dim`, `embedding_version`, `chunking_strategy`, `text_hash`, `vector_blob`) live in the relational `memory_embeddings` table.
   - `memories_vec` is treated as an active disposable index backed by `forge_meta.active_vector_dim` and `active_embedding_model`. When you switch to a model with a different dimensionality and run `forge reindex`, Forge drops and recreates `memories_vec` with `float[<new_dim>]` without touching your memories.

### Additive, Idempotent Migrations

`DatabaseManager._run_migrations()` upgrades existing databases (e.g., v0.1.0 -> v0.2.0) in place without data loss:
1. `SQLModel.metadata.create_all(self.engine)` creates any brand-new tables (such as `memory_links`).
2. `_run_migrations()` inspects existing tables using `PRAGMA table_info(memories)`—for example adding `deleted_at DATETIME` only if missing—creates idempotent indexes with `CREATE INDEX IF NOT EXISTS ...`, and upserts `forge_meta.schema_version = '2'`.

---

## 3. Extensibility Guide

### Adding a Custom Embedding, LLM, or Reranker Adapter (`src/forge/providers/`)

Forge binds providers via Python `Protocol` contracts (`src/forge/providers/base.py`):

#### Custom `EmbeddingProvider`

Implement `provider_name`, `model_name`, `is_available`, `@property def dimension -> int`, `embed_documents(self, texts: list[str]) -> list[list[float]]`, and `embed_query(self, query: str) -> list[float]`:

```python
class MyCustomEmbedder:
    provider_name = "my-embedder"
    is_available = True

    def __init__(self, model_name: str = "custom-v1") -> None:
        self.model_name = model_name

    @property
    def dimension(self) -> int:
        return 384

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        ...

    def embed_query(self, query: str) -> list[float]:
        ...
```

To expose it in `config.toml` and `FORGE_EMBEDDING_PROVIDER`:
1. Add your provider literal to `EmbeddingConfig.provider` in `src/forge/config.py`.
2. Return your class in `build_embedding_provider(config)` in `src/forge/providers/factory.py`.

#### Custom `LLMProvider`

Implement `provider_name`, `model_name`, `is_cloud: bool`, `is_available: bool`, and `generate(self, system_prompt: str, user_prompt: str) -> str`.

> **Security:** If your adapter transmits data outside localhost, set `is_cloud = True` (or inherit `_CloudConsentMixin` in `src/forge/providers/llm.py`) so `MemoryService.ask()` automatically enforces `llm.allow_cloud_llm = true` and excludes `private` and `sensitive` memories.

#### Custom `RerankerProvider`

Implement `provider_name` and `rerank(self, query: str, documents: list[tuple[str, str]]) -> list[tuple[str, float]]` (returning `(memory_id, score)` sorted descending), then return an instance from `build_reranker_provider()` in `src/forge/providers/factory.py`. `HybridRetriever.search()` automatically reranks the top `max(limit * 2, 10)` candidates when `reranker.provider_name != "none"`.

---

### Adding a New Ingestion Source (`src/forge/ingest/`)

The cleanest way to add a new importer (for example GitHub PR JSON dumps, Jira tickets, or browser history) is to normalize items into `ParsedMemoryDraft` (`src/forge/ingest/normalize.py`) and pass them into `MemoryService.add_memory()`:

```python
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.services.memory_service import MemoryService

draft = ParsedMemoryDraft(
    title="Fix payment retry idempotency key collision",
    raw_content="Full raw payload or summary...",
    memory_type="pr",
    project="checkout-api",
    what_happened="Retries reused stale client keys across hourly batches.",
    fix="Scoped idempotency keys by batch UUID.",
    lesson="Include request scope in idempotency hashes.",
    outcome="solved",
    source_type="github",
    source_uri="https://github.com/org/checkout-api/pull/104",
    visibility="shareable",
    technologies=["Python", "PostgreSQL"],
    tags=["payments", "idempotency"],
    evidence=[parse_evidence_spec("https://github.com/org/checkout-api/pull/104")],
)

result = service.add_memory(draft)
```

Routing through `MemoryService.add_memory()` automatically handles:
- `SecretRedactor` scanning across all text fields,
- Canonical normalization (`normalize_memory_text`) & SHA-256 deduplication (`content_hash`),
- `Artifact` and `Entity` upsert + edge linking,
- `memories_fts` indexing and `memories_vec` embedding (for `approved` rows).

---

## 4. Verification & Testing Checklist

Forge's test suite (`tests/`) runs **100% offline**—every fixture uses `DeterministicHashEmbedder` or `embedding.provider = "none"` so tests never trigger network model downloads.

Run checks from the repository root with your virtual environment active:

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\ruff.exe check src tests
.\.venv\Scripts\pytest.exe -v
```

**macOS / Linux:**
```bash
.venv/bin/ruff check src tests
.venv/bin/pytest -v
```

### Engineering & Testing Conventions (`AGENTS.md`)
- Target **Python 3.11 syntax** (do not place backslashes inside f-string `{...}` expressions).
- Write `$EDITOR` interactions using `click.edit(...)` (`typer` in use does not expose `typer.edit`).
- Use `client.request("DELETE", url, json={})` rather than `client.delete(..., json={})` in `httpx` / FastAPI `TestClient` tests so the strict `Content-Type: application/json` guard passes on `DELETE` endpoints.
- Keep new unit/integration tests completely offline using `forge_config` / `forge_service` from `tests/conftest.py`.

---

**Next:** [Troubleshooting & FAQ ->](./06-troubleshooting.md)
