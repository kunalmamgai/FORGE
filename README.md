# Forge (`forge-memory`)

**A local-first, privacy-preserving engineering evidence graph.** Forge turns your commits, bug fixes, architecture decisions, learning notes, DSA attempts, and interview reflections into a single queryable SQLite knowledge graph—with every insight linked to verifiable source artifacts (commit SHAs, PRs, files, URLs) and exposed over a CLI, localhost web dashboard + HTTP API, and MCP `stdio` server.

---

## Documentation Guide

| Guide | What You'll Learn |
| :--- | :--- |
| [**1. Overview & Core Concepts**](docs/01-overview-and-concepts.md) | Why Forge beats ordinary note/RAG apps, daily scenarios, evidence graph schema, `SecretRedactor` + draft safety model, and the hybrid FTS5 + vector retrieval pipeline. |
| [**2. Quickstart & Configuration**](docs/02-quickstart-and-config.md) | Windows, macOS, and Linux installation, `forge init`, full `~/.forge/config.toml` schema, `FORGE_*` env vars, and choosing offline/local/cloud embeddings & LLMs. |
| [**3. Workflows, CLI & Git Hooks**](docs/03-workflows-cli-and-hooks.md) | Daily capture (`forge add`, `$EDITOR`), git history backfill (`--from-git`), non-blocking `post-commit` hooks, time-filtered search/ask/timeline, lifecycle (`edit`, `link`, `delete`), and backups/evals. |
| [**4. MCP & Local HTTP API**](docs/04-mcp-and-api-reference.md) | Claude Desktop & Cursor MCP JSON configs, all 6 MCP tools (`propose_memory` draft safety), localhost dashboard (`http://127.0.0.1:8765/`), and all 18 REST endpoints. |
| [**5. Architecture & Extending**](docs/05-architecture-and-extending.md) | Module code map, SQLite/FTS5/`sqlite-vec` transaction & migration patterns, adding custom providers or importers, and offline testing (`pytest` / `ruff`). |
| [**6. Troubleshooting & FAQ**](docs/06-troubleshooting.md) | Offline setup (`provider = "none"`), reindexing dimensions, Windows Git Bash hooks, `$EDITOR --wait`, HTTP `415` JSON guards, and cycle checks. |

---

## 60-Second Quickstart

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

forge init
forge add "Client closed socket on JWT refresh causing reconnect storm." `
  --title "WebSocket reconnect storm after auth token refresh" `
  --type bug --project realtime-dashboard --tech FastAPI,WebSocket,JWT `
  --evidence commit:3f8a2c1 --evidence pr:#42 `
  --fix "Added exponential backoff and a single refresh mutex" `
  --lesson "Treat authentication refresh as a distributed-systems event, not a frontend detail" `
  --outcome solved
```

**macOS & Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

forge init
forge add "Client closed socket on JWT refresh causing reconnect storm." \
  --title "WebSocket reconnect storm after auth token refresh" \
  --type bug --project realtime-dashboard --tech FastAPI,WebSocket,JWT \
  --evidence commit:3f8a2c1 --evidence pr:#42 \
  --fix "Added exponential backoff and a single refresh mutex" \
  --lesson "Treat authentication refresh as a distributed-systems event, not a frontend detail" \
  --outcome solved
```

Explore what you saved right away:

```bash
forge search "websocket reconnect" --since 30d --explain
forge ask "What did I learn about auth?"
forge timeline realtime-dashboard
forge skills --weak
forge entity merge nextjs Next.js
forge backup --out ./forge-backups
forge serve    # Opens dashboard at http://127.0.0.1:8765/
forge mcp      # Starts MCP stdio server for Claude Desktop / Cursor
```

---

## Key Architecture Highlights (v0.2.1)

- **Signal-weighted retrieval:** Hybrid search boosts `decision` (`1.25x`), `bug` (`1.20x`), and `learning` (`1.10x`) entries ahead of raw `commit` logs (`0.60x`), alongside recency decay and `supersedes` demotion.
- **Atomic git deduplication & framework detection:** Active git commits enforce atomic `source_key` uniqueness (`schema_version = '3'`) against concurrent hooks, detect frameworks from config files and root manifests without over-tagging, and normalize technology aliases (`[entities.aliases]`).
- **Pre-persistence privacy:** `SecretRedactor` masks API keys, tokens, DB passwords, RFC1918 URLs, and PII before anything hits SQLite, while preserving git SHAs and `localhost` URLs.
- **Human-in-the-loop AI capture:** MCP `propose_memory` saves strictly as `status="draft"` (hidden from search and read tools) until you run `forge confirm <id>` or approve in the dashboard.
- **Loopback & CSRF hardened:** `forge serve` binds to `127.0.0.1` without wildcard CORS and requires `Content-Type: application/json` on every `POST`, `PUT`, `PATCH`, and `DELETE` route.
- **Zero-lock-in portable storage & backups:** All data lives in `~/.forge/forge.db` (SQLite + WAL + FTS5 + `sqlite-vec`) with WAL-safe live snapshots (`forge backup`) and lossless YAML-frontmatter Markdown and JSON export/import (`forge export`).

See [CONTRIBUTING / Architecture & Extending Forge](docs/05-architecture-and-extending.md) for development and offline test verification (`ruff check src tests` and `pytest -v`).
