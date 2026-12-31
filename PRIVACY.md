# Forge Privacy, Local Storage & Trust Model

Forge (`forge-vault`) is designed to keep your engineering history local to your machine with explicit boundaries around storage, network access, AI tools, and secret redaction.

---

## 1. Exact Local Storage Map

Unless overridden via `FORGE_HOME`, `FORGE_DB`, `--home`, or `--db`, Forge stores everything locally under your user directory:

| Location | Contents & Purpose |
| :--- | :--- |
| `~/.forge/forge.db` | Primary SQLite database storing memories, graph entities, artifacts, links, embeddings, FTS5 full-text index, `memories_vec` vectors, and search telemetry (`search_logs`). |
| `~/.forge/forge.db-wal`, `~/.forge/forge.db-shm` | SQLite Write-Ahead Log and shared-memory files created while connections are active. |
| `~/.forge/config.toml` | Local settings for embedding/LLM providers, ranking weights, redaction allowlist, entity aliases, and localhost server host/port. |
| `~/.forge/hook.log` | Timestamped stderr/error log written by detached git `post-commit` workers, automatically capped at `1,048,576` bytes (1 MB). |
| `~/forge-backups/` | Target directory used by `forge-vault backup` and the dashboard **Backup Now** button for WAL-safe SQLite snapshots (`forge-backup-YYYYMMDD-HHMMSS.db`) and companion Markdown exports (`markdown/`). |
| Browser `localStorage` (`forge.hookRepos.v1`) | Stores only the list of local Git repository paths you add in **Tab 4 (Repos, Hooks & Entities)** of the localhost dashboard so you do not have to re-enter them across reloads. |

---

## 2. One-Time Embedding Model Download vs. Air-Gapped Mode

- **Default hybrid search (`embedding.provider = "fastembed"`):** On the first run that computes embeddings, `fastembed` downloads `BAAI/bge-small-en-v1.5` (~130 MB) once into the local cache directory for offline local ONNX inference. Subsequent searches and ingestion use that local model without network calls.
- **100% air-gapped / zero-download mode:** Set `FORGE_EMBEDDING_PROVIDER=none` in your environment (or `provider = "none"` under `[embedding]` in `~/.forge/config.toml`) to run in FTS5 keyword + BM25 + artifact exact-match mode with zero model downloads.
- **Optional LLM synthesis (`forge-vault ask`):** Defaults to local/disabled behavior (`allow_cloud_llm = false`). Cloud LLM adapters are strictly opt-in (`FORGE_ALLOW_CLOUD_LLM=1` / `allow_cloud_llm = true`), and `private` and `sensitive` memories are never sent to cloud LLM prompts.

---

## 3. Local Security Boundaries

- **Loopback-only HTTP server:** `forge-vault serve` refuses non-loopback hosts (`127.0.0.1`, `localhost`, `::1`) by default (`FORGE_ALLOW_NON_LOCALHOST=1` required otherwise) and emits no wildcard CORS headers.
- **CSRF protection on mutations:** Every `POST`, `PUT`, `PATCH`, and `DELETE` route rejects non-JSON requests (`415 Unsupported Media Type`) and rejects requests carrying non-loopback or `null` `Origin` / `Referer` headers (`403 Forbidden`).
- **Offline dashboard:** The web UI renders with system fonts and vanilla CSS/JavaScript—zero external CDNs, telemetry scripts, or third-party font/icon requests.
- **Sanitized Git repository artifacts:** During git ingestion, embedded credentials (`https://user:token@github.com/...`) are stripped from remote URLs, and local `file:///` remotes are blocked and normalized to `repo:<name>` so local directory layouts are not leaked as URIs.
- **Human-gated MCP writes:** AI agents calling `propose_memory` can only create unapproved drafts (`status = "draft"`, `entity_status = "proposed"`). Unapproved drafts are excluded from FTS5, `memories_vec`, and all read-only MCP tools (`search_memories`, `get_memory`, `get_project_timeline`, `get_skill_profile`, `find_related_failures`, which strictly enforce `status = "approved"` and `visibility = "shareable"`).

---

## 4. Secret Redaction & Honest Limitations

Before writing text fields to SQLite, `SecretRedactor` runs deterministically across titles, raw content, summaries, incident notes, fixes, lessons, and git commit messages. Recognized matches are replaced with explicit markers such as:

- `[REDACTED:PRIVATE_KEY]` (`-----BEGIN ... PRIVATE KEY-----` blocks)
- `[REDACTED:API_KEY]`, `[REDACTED:GITHUB_TOKEN]`, `[REDACTED:AWS_ACCESS_KEY]`, `[REDACTED:GOOGLE_API_KEY]`, `[REDACTED:SLACK_TOKEN]`, `[REDACTED:PYPI_TOKEN]`
- `[REDACTED:JWT]`
- `[REDACTED:CREDENTIALS]` (database/service URI `user:password` components)
- `[REDACTED:AUTH_TOKEN]` (`Authorization` / `x-api-key` headers)
- `[REDACTED:PRIVATE_URL]` (RFC1918 private IPs `10.x`, `192.168.x`, `172.16-31.x`, while preserving `localhost` / `127.0.0.1`)
- `[REDACTED:EMAIL]` (excluding `@users.noreply.github.com`) and `[REDACTED:PHONE]`
- `[REDACTED:SECRET]` (key/value secret assignments like `password=...` / `api_key=...`, plus mixed-case alphanumeric tokens >= 32 chars with Shannon entropy >= 4.2, while preserving hex git commit SHAs)

**Limitations you should assume:**
Deterministic regex and entropy checks **can miss custom, unstructured, domain-specific, or novel secrets** (for example, short credentials, custom internal token formats without known prefixes, unstructured PII, or multi-line tokens outside PEM blocks). Treat `~/.forge/forge.db` and `~/forge-backups/` as sensitive local data, keep sensitive entries marked `--visibility private` or `sensitive`, and review proposed drafts in the Drafts Queue before confirming them.
