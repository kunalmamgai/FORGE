# MCP Integration, Local Web Dashboard & HTTP API Reference

Forge exposes two application-level interfaces alongside the CLI:
1. An **MCP `stdio` server** (`forge mcp`) for coding agents like Claude Desktop and Cursor.
2. A **localhost-only FastAPI server + zero-CDN Web Dashboard** (`forge serve`) at `http://127.0.0.1:8765/`.

---

## 1. Connecting AI Tools via MCP (`forge mcp`)

Running `forge mcp` starts `MCPServer("forge")` over standard input/output (`stdio`).

### Safety Guarantees Built into the MCP Server (`src/forge/mcp_server/server.py`)

- **Strict read boundary:** All 5 read tools hardcode `allowed_statuses=("approved",)` and `allowed_visibilities=("shareable",)`. Draft, archived, `private`, and `sensitive` memories—as well as `proposed` entity edges—cannot be queried or read over MCP.
- **Draft-only capture (`propose_memory`):** The single write-capable tool always forces `status="draft"`, `entity_status="proposed"`, `entity_source="mcp"`, `source_type="mcp"`, and `visibility="shareable"`, redacts secrets via `SecretRedactor`, and deduplicates against existing active memories via `content_hash`. Nothing proposed by an AI enters search or MCP read tools until you run `forge confirm <id>` or approve it in the dashboard.

### Client Configuration Examples

Point your MCP client at the `forge` executable inside your project virtual environment (`which forge` on macOS/Linux or `Get-Command forge` on Windows PowerShell):

#### Windows (`C:\path\to\Long Project\.venv\Scripts\forge.exe`)

- **Claude Desktop** (`%APPDATA%\Claude\claude_desktop_config.json`) or **Cursor** (`~/.cursor/mcp.json` or `.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "forge": {
      "command": "C:\\path\\to\\forge\\.venv\\Scripts\\forge.exe",
      "args": ["mcp"]
    }
  }
}
```

#### macOS / Linux (`/path/to/forge/.venv/bin/forge`)

- **Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS, `~/.config/Claude/claude_desktop_config.json` on Linux) or **Cursor** (`~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "forge": {
      "command": "/path/to/forge/.venv/bin/forge",
      "args": ["mcp"]
    }
  }
}
```

#### Custom Vault / Environment Variables

You can either pass `--home` / `--db` in `args` before `"mcp"`, or inject `FORGE_*` environment variables:

```json
{
  "mcpServers": {
    "forge": {
      "command": "/path/to/forge/.venv/bin/forge",
      "args": ["--home", "/path/to/work-forge", "mcp"],
      "env": {
        "FORGE_EMBEDDING_PROVIDER": "fastembed"
      }
    }
  }
}
```

---

## 2. MCP Tool Reference

All 6 tools expose MCP `ToolAnnotations` (`destructive_hint=False`, `idempotent_hint=True`, `open_world_hint=False`). Only `propose_memory` sets `read_only_hint=False`.

| Tool | Read-Only? | Parameters (with defaults) | Bounds / Output Notes |
| :--- | :---: | :--- | :--- |
| **`search_memories`** | Yes | `query: str`, `project: str \| None = None`, `memory_type: str \| None = None`, `tech: str \| None = None`, `outcome: str \| None = None`, `limit: int = 8` | Clamps `limit` to `1..25`. Returns `query`, `count`, `memories[]` with `score`, `citations`, `superseded_by`, `entities`. |
| **`get_memory`** | Yes | `memory_id: str` | Returns `{"found": true, "memory": {...}}` with full `raw_content`, `artifacts`, confirmed `entities`, and `superseded_by`; returns `{"found": false, "error": ...}` if missing, draft, archived, or non-shareable. |
| **`get_project_timeline`** | Yes | `project: str`, `limit: int = 25` | Clamps `limit` to `1..100`. Chronological ascending approved `shareable` memories for `project`. |
| **`get_skill_profile`** | Yes | `skill: str \| None = None`, `weak_only: bool = False` | Returns `count` and `skills[]` (`memory_count`, `failure_count`, `solved_count`, `projects`, `last_used_at`, `weakness_score`, `evidence_citations`) restricted to `shareable` + `approved`. |
| **`find_related_failures`** | Yes | `topic: str`, `limit: int = 8` | Clamps `limit` to `1..25`. Searches hybrid candidates (`max(limit * 3, 20)`) and prioritizes `type == "bug"`, `outcome` in `failed`/`abandoned`, or entries containing `fix`/`lesson`. |
| **`propose_memory`** | **Draft only** | `title: str`, `memory_type: str = "learning"`, `project: str \| None = None`, `what_happened: str \| None = None`, `fix: str \| None = None`, `lesson: str \| None = None`, `artifacts: list[str] \| None = None`, `technologies: list[str] \| None = None`, `tags: list[str] \| None = None`, `raw_content: str \| None = None` | Invalid `memory_type` falls back to `"learning"`. Returns `memory_id`, `status` (`"draft"` or existing matched status on dedup), `deduplicated`, `redacted_counts`, `message`. |

---

## 3. Local Web Dashboard (`forge serve`)

Start the FastAPI server and open `http://127.0.0.1:8765/` in your browser:

```bash
forge serve
# Or specify custom loopback host / port:
forge serve --host localhost --port 9000
```

The single-page UI (`src/forge/api/static/index.html`) uses **zero external CDNs** and loads completely offline:

1. **Header Stats Bar:** Live metrics from `GET /stats` (`Approved`, `Drafts`, `Artifacts`, `Evidence %`, and `p50` search latency in ms).
2. **Search & Ask Tab:**
   - Full-text + vector query bar with **Search** (`GET /search`) and **Ask** (`POST /ask`) actions.
   - Filters for Search Mode (`Hybrid`, `FTS5`, `Vector`), `project`, `type`, visibility (`Shareable + Private` vs `Shareable only`), `since`, and `until`.
   - Memory cards display `superseded by` badges, citations, structured `What happened` / `Fix` / `Lesson` / `Notes`, plus inline **Edit** (modal dialog calling `PUT /memories/{id}`) and **Archive** (`DELETE /memories/{id}`) buttons.
3. **Drafts Queue Tab:**
   - Lists pending `draft` memories and proposed entity links (`GET /drafts`) with one-click **Confirm**, **Reject**, and **Edit** buttons.
4. **Timeline & Weak Skills Tab:**
   - Chronological project history (`GET /timeline/{project}` with optional `since`/`until`) paired alongside the confirmed skills table (`GET /skills?weak_only=...`).

---

## 4. HTTP REST API Reference

### Security Guards (`src/forge/api/app.py`, `src/forge/config.py`)

> **Security:**
> 1. **Loopback binding:** `ServerConfig` rejects any host outside `{"127.0.0.1", "localhost", "::1"}` unless `FORGE_ALLOW_NON_LOCALHOST=1` is set.
> 2. **No wildcard CORS:** No `Access-Control-Allow-Origin: *` headers are emitted.
> 3. **Strict `Content-Type: application/json` CSRF guard:** HTTP middleware inspects every `POST`, `PUT`, `PATCH`, and `DELETE` request and immediately returns **HTTP `415 Unsupported Media Type`** unless `Content-Type` is `application/json` (even for empty-body actions like `POST /drafts/{id}/confirm` or `DELETE /memories/{id}`).

### Complete Endpoint Table

| Method | Path | Parameters / JSON Request Body | Response / Status Codes |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | — | `200` `text/html` dashboard |
| `GET` | `/health` | — | `200` `{status, version, db_path, vec_enabled, embedding_provider, embedding_model, llm_provider}` |
| `GET` | `/stats` | — | `200` `ForgeStats` JSON |
| `GET` | `/projects` | — | `200` `{count, projects: [{project, count}]}` |
| `POST` | `/memories` | `MemoryPayloadRequest` (`title`, `raw_content` required; optional `type`, `project`, `summary`, `what_happened`, `fix`, `lesson`, `outcome`, `difficulty` 1–5, `occurred_at`, `visibility`, `tags`, `technologies`, `evidence`) | `200` `{deduplicated, redacted_counts, memory}` |
| `GET` | `/memories/{memory_id}` | Path: `memory_id` | `200` hydrated memory JSON; `404` if missing or soft-deleted |
| `PUT` | `/memories/{memory_id}` | `MemoryPayloadRequest` JSON body | `200` `{redacted_counts, memory}`; `404` if missing |
| `DELETE` | `/memories/{memory_id}` | Query: `hard=false`; **Header `Content-Type: application/json`** | `200` `{status: "deleted"\|"archived", id}`; `404` if missing; `415` if missing JSON content-type |
| `POST` | `/links` | `LinkRequest` (`source_id`, `target_id`, `link_type="relates_to"`, `note=null`) | `200` `{source_id, target_id, link_type, note}`; `400` on cycle/invalid type; `404` if missing |
| `DELETE` | `/links` | `LinkRequest` JSON body (`source_id`, `target_id`, `link_type`) | `200` `{status: "unlinked", source_id, target_id, link_type}`; `404` if missing |
| `GET` | `/search` | Query: `q=""`, `limit=10` (1..50), `project`, `type`, `tech`, `outcome`, `since`, `until`, `mode="hybrid"`, `include_private=true` | `200` `{query, count, results: [{score, breakdown, memory}]}`; `400` on invalid `since`/`until` |
| `POST` | `/ask` | `AskRequest` (`question` required; optional `project`, `since`, `until`, `limit=6` 1..30) | `200` `{question, mode, answer, evidence_coverage_pct, citations}`; `400` invalid time filter; `403` cloud LLM without consent |
| `GET` | `/timeline/{project}` | Path: `project`; Query: `since`, `until`, `limit=50` (1..200) | `200` `{project, count, events: [...]}`; `400` invalid time filter |
| `GET` | `/skills` | Query: `skill`, `weak_only=false` | `200` `{count, skills: [...]}` |
| `GET` | `/drafts` | — | `200` `{count, drafts: [...]}` |
| `POST` | `/drafts/{memory_id}/confirm` | Path: `memory_id`; JSON body `{}` | `200` hydrated approved memory; `404` if missing |
| `POST` | `/drafts/{memory_id}/reject` | Path: `memory_id`; JSON body `{}` | `200` `{status: "archived", id}`; `404` if missing |
| `GET` | `/export` | Query: `format="markdown"` (`markdown\|json`), `project`, `include_private=false` | `200` `text/markdown` or `application/json` |

### Verified API Request Examples

**bash / zsh (`curl`):**
```bash
# Search with relative time window
curl "http://127.0.0.1:8765/search?q=websocket&since=30d"

# Confirm a draft (Content-Type: application/json required!)
curl -X POST "http://127.0.0.1:8765/drafts/a1b2c3d4e5f6/confirm" \
  -H "Content-Type: application/json" \
  -d "{}"

# Soft-delete a memory (Content-Type: application/json required!)
curl -X DELETE "http://127.0.0.1:8765/memories/a1b2c3d4e5f6" \
  -H "Content-Type: application/json" \
  -d "{}"
```

**Windows (PowerShell):**
```powershell
# Ask a question
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8765/ask" `
  -ContentType "application/json" `
  -Body '{"question": "What bugs hit JWT refresh?", "since": "30d"}'

# Remove a link
Invoke-RestMethod -Method Delete -Uri "http://127.0.0.1:8765/links" `
  -ContentType "application/json" `
  -Body '{"source_id": "new123456789", "target_id": "old123456789", "link_type": "supersedes"}'
```

---

**Next:** [Architecture, Storage Internals & Extending Forge ->](./05-architecture-and-extending.md)
