# Forge Project Engineering Rules

## Storage, Transactions & Migrations
- Keep `PRAGMA foreign_keys = ON;` enabled on every SQLite connection (`connect` listener and `raw_connection()`) so `ON DELETE CASCADE` fires during `--hard` deletes.
- Keep `expire_on_commit=False` on SQLAlchemy sessions returned by `DatabaseManager.session()`.
- Never execute `raw_connection()` (`memories_fts`, `memories_vec`, `forge_meta`) writes inside an open SQLAlchemy `with self.db.session()` write transaction; commit the ORM session first to avoid `sqlite3.OperationalError: database is locked`.
- All schema changes to existing tables must be additive and idempotent inside `DatabaseManager._run_migrations()` using `PRAGMA table_info(...)` checks.

## Privacy, Draft Lifecycle & Local API Security
- Run `SecretRedactor.redact()` on all text fields before writing to SQLite.
- Never index `status="draft"` or `deleted_at IS NOT NULL` rows into `memories_fts` or `memories_vec`.
- MCP read tools (`search_memories`, `get_memory`, `get_project_timeline`, `get_skill_profile`, `find_related_failures`) must strictly restrict to `status="approved"` and `visibility="shareable"`.
- MCP `propose_memory` must always store `status="draft"`, `entity_status="proposed"`, `source_type="mcp"`, and deduplicate by `content_hash`.
- Bind the FastAPI server to loopback (`127.0.0.1` / `localhost` / `::1`) without wildcard CORS, and require `Content-Type: application/json` on all `POST`, `PUT`, `PATCH`, and `DELETE` endpoints.
- Keep cloud LLM adapters opt-in (`allow_cloud_llm = true`) and exclude `private` and `sensitive` memories from cloud LLM prompts.

## Python 3.11, Dependencies & Cross-Platform Compatibility
- Target Python 3.11 syntax (never place backslashes inside f-string `{...}` expressions).
- Use `click.edit(...)` for `$EDITOR` launches (`typer` 0.29.3 does not export `typer.edit`); treat unmodified or empty editor output as a clean no-op.
- Use `mcp.server.mcpserver.MCPServer` with snake_case `ToolAnnotations(read_only_hint=..., destructive_hint=...)` for `mcp>=2.3.0`.
- Write git hooks with LF (`\n`) line endings, POSIX-normalized executable paths, stream redirection (`</dev/null >/dev/null 2>&1 &`), and a 60s stale-lock check on `.git/forge-hook.lock`.

## Testing & Verification
- Keep `pytest` 100% offline using `DeterministicHashEmbedder` or `embedding.provider = "none"` (never trigger HuggingFace model downloads in tests).
- Use `client.request("DELETE", url, json={})` rather than `client.delete(..., json={})` in `httpx` `TestClient` tests so the strict `Content-Type: application/json` guard succeeds.
- Run `ruff check src tests` and `pytest -v` from the project virtual environment after edits.
