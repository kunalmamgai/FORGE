# Troubleshooting & FAQ

This guide covers common issues when installing Forge, running in offline environments, configuring Windows git hooks, using `$EDITOR`, or calling the local REST API and MCP server.

---

### 1. Offline environments or `fastembed` / HuggingFace download errors

**Symptom:** `forge add`, `forge search`, or `forge reindex` hangs or fails trying to fetch `BAAI/bge-small-en-v1.5` in an air-gapped/proxy-restricted environment.

**Fix:** Switch `[embedding]` in `~/.forge/config.toml` (or via environment variable) to `"none"` for pure FTS5 keyword + metadata retrieval, or point to a local Ollama instance:

```toml
[embedding]
provider = "none"
```

Or per shell session:

```bash
export FORGE_EMBEDDING_PROVIDER=none   # PowerShell: $env:FORGE_EMBEDDING_PROVIDER = "none"
```

> **Note:** By default `embedding.fallback_to_fts_on_error = true`, so `forge add` and `forge search` fall back gracefully to FTS5 if vector embedding fails—unless the embedding call hangs on network timeout before raising.

---

### 2. Switching embedding providers returns 0 vector hits or fails dimension checks

**Symptom:** You changed `embedding.provider` from `"fastembed"` to `"ollama"` or `"sentence-transformers"`, and vector search misses older memories (or complains about model/dimension mismatch).

**Cause & Fix:**
1. Make sure **both** `embedding.provider` and `embedding.model` are updated in `~/.forge/config.toml` (leaving `model = "BAAI/bge-small-en-v1.5"` when using `ollama` or `openai` will send the wrong model name).
2. Run `forge reindex` so Forge clears `memories_vec` and recreates the `vec0` virtual table at the new `active_vector_dim` while updating `active_embedding_model`.

---

### 3. `forge init` reports `sqlite-vec: unavailable (fallback mode)`

**Symptom:** `forge init` runs cleanly, but `sqlite-vec` shows `unavailable (fallback mode)`.

**Explanation:** `sqlite_vec` could not load into SQLite in the current environment (`_try_load_vec` caught an error). Forge still functions normally:
- Embeddings remain saved in the relational `memory_embeddings` table as `float32` BLOBs.
- `HybridRetriever._vector_search` automatically falls back to computing exact cosine similarity in NumPy (`cos >= 0.08`) against `MemoryEmbedding` rows, and FTS5 remains fully active.

---

### 4. Windows Git Bash hook does not run or `git commit` ignores `forge`

**Symptom:** Commits succeed, but `forge search` does not show newly committed changes after `forge hook install .`.

**Checklist:**
1. **Verify hook file & paths:** Open `.git/hooks/post-commit` and check the `# >>> forge-post-commit >>>` block. `forge hook install` embeds the POSIX path to your Python environment's `forge.exe` (e.g., `/c/Users/.../.venv/Scripts/forge.exe`), uses LF (`\n`) line endings, and redirects output with `</dev/null >/dev/null 2>&1 &`.
2. **Custom `--home` or `--db` vaults:** If you use a non-default vault (`FORGE_HOME`), run `forge --home <path> --db <path> hook install .` so `--home` and `--db` are baked into the hook command (git hooks may execute outside the shell where env vars were exported).
3. **Stale `.git/forge-hook.lock`:** Forge skips starting a second background worker if `.git/forge-hook.lock` is younger than 60 seconds and its PID is alive; locks older than 60s (or with dead PIDs) are cleaned up automatically on the next commit. You can safely delete `.git/forge-hook.lock` manually if testing rapidly within 60s.
4. **Embedding errors in background:** Check whether `embedding.provider = "fastembed"` is waiting on network inside the background hook; if offline, set `provider = "none"` or pre-warm the model once by running `forge add --from-git . --limit 1` interactively.
5. **Noise commit skipped:** Commits starting with `wip`, `fixup!`, `squash!`, `typo`, `lint`, `format`, `fmt`, merge commits, or subjects shorter than 4 characters are intentionally skipped by `[git]` noise filters. Run `forge add --from-git . --limit 1 --all` to test manually.

---

### 5. `forge add` or `forge edit` says `Aborted: no changes made` / `$EDITOR` opens and exits immediately

**Symptom:** Running `forge add` (with no arguments) or `forge edit <id>` immediately cancels without saving changes, or `$EDITOR` fails to open.

**Causes & Fixes:**
1. **VS Code / GUI editor returns immediately without blocking:** Add `--wait` to your `$EDITOR` variable so the process blocks until you save and close the temporary `.md` buffer:
   - **Windows (PowerShell):** `$env:EDITOR = "code --wait"`
   - **macOS / Linux:** `export EDITOR="code --wait"` (or `vim`, `nano`)
2. **No edits saved:** Leaving the template/memory text identical to what was opened (or saving an empty file in `forge edit`) is intentionally treated as a clean cancel so timestamps (`updated_at`) and embeddings are never mutated by accident.

---

### 6. HTTP `415 Unsupported Media Type` on `POST`, `PUT`, or `DELETE` API calls

**Symptom:** Calling `/drafts/<id>/confirm`, `/memories/<id>`, or `/links` via `curl` or a script fails with:
`{"detail": "Mutating endpoints strictly require Content-Type: application/json"}`

**Fix:** As a CSRF defense on localhost, Forge's FastAPI middleware requires `Content-Type: application/json` on **all** `POST`, `PUT`, `PATCH`, and `DELETE` routes—even requests with no parameters.
- `curl`: always include `-H "Content-Type: application/json" -d "{}"` (even for `DELETE /memories/<id>` or `POST /drafts/<id>/confirm`).
- `httpx` / Python `TestClient`: use `client.request("DELETE", url, json={})` rather than `client.delete(url)` because `client.delete` does not accept `json=` in all versions and omits the JSON content-type header.

---

### 7. `PermissionError` / HTTP `403` when running `forge ask` or `POST /ask`

**Symptom:** `Cloud LLM calls require explicit opt-in (llm.allow_cloud_llm = true).`

**Fix:** If `llm.provider` is set to `"openai"`, `"anthropic"`, or `"gemini"`, set `allow_cloud_llm = true` under `[llm]` in `~/.forge/config.toml` (or export `FORGE_ALLOW_CLOUD_LLM=1`) and make sure the corresponding API key environment variable (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY`) is set. To keep everything local and offline, set `llm.provider = "none"` or `"ollama"`.

---

### 8. `ValueError: Refusing non-loopback host` when running `forge serve`

**Symptom:** `forge serve --host 0.0.0.0` raises a validation error.

**Fix:** `ServerConfig` restricts binding to `"127.0.0.1"`, `"localhost"`, or `"::1"` by default so other hosts on the network cannot access your unauthenticated local dashboard. Only override this on trusted isolated networks by setting `FORGE_ALLOW_NON_LOCALHOST=1`.

---

### 9. Claude Desktop / Cursor MCP cannot see a newly created memory

**Check these 3 causes in order:**
1. **It is still a `draft`:** Memories submitted via MCP `propose_memory` are always created with `status="draft"` and remain unindexed and invisible to MCP read tools until approved. Run `forge drafts` followed by `forge confirm <memory_id>` (or confirm in the dashboard at `http://127.0.0.1:8765/`).
2. **Visibility is `private` or `sensitive`:** All 5 MCP read tools filter strictly to `visibility == "shareable"`. Inspect with `forge show <id>` and edit with `forge edit <id>` if you intentionally want to make it `shareable`.
3. **Client pointing to wrong `--home` / `--db`:** Verify your MCP JSON config passes the same `--home` / `--db` flags (or `FORGE_HOME` / `FORGE_DB` in `"env"`) that your CLI uses.

---

### 10. `ValueError: would create a transitive supersedes cycle` or wrong `superseded_by` direction

**Symptom:** `forge link <A> <B> --type supersedes` fails with a cycle error, or the older decision ranks higher than the newer one.

**Fix:** Recall the link direction in Forge: **`<source_id> supersedes <target_id>`** (`forge link <newer_id> <older_id> --type supersedes`).
- `<newer_id>` is the replacement decision (keeps full search weight).
- `<older_id>` gets `superseded_by = [<newer_id>]` and receives `superseded_multiplier` (`0.5`).
- If you linked them backwards, run `forge unlink <older_id> <newer_id> --type supersedes` and re-link in the right order. Transitive cycles (`A -> B -> C -> A`) are always rejected by BFS validation.

---

### 11. `sqlite3.OperationalError: database is locked` when writing custom scripts

**Cause:** Opening a SQLAlchemy write session (`with db.session() as sess:`) and calling `db.sync_memory_fts()`, `db.save_embeddings_batch()`, or another `db.raw_connection()` writer **before** exiting the `with` block causes two connections to compete for SQLite's single writer lock.

**Fix:** Always commit/exit the `with db.session():` context first, then call `sync_memory_fts` or vector upsert helpers outside it (see [Architecture & Extending Forge](./05-architecture-and-extending.md)).
