# Forge

A local-first, privacy-preserving engineering memory system that turns commits, bug fixes, architecture decisions, and learning notes into an evidence-linked knowledge graph—exposed via CLI, localhost FastAPI + Web UI, and an MCP stdio server.

## Quickstart

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# Initialize local ~/.forge/forge.db and ~/.forge/config.toml
forge init

# Quick memory capture with evidence citations
forge add "Client closed socket on JWT refresh causing reconnect storm." `
  --title "WebSocket reconnect storm after auth token refresh" `
  --type bug `
  --project realtime-dashboard `
  --tech FastAPI,WebSocket,React,JWT `
  --evidence commit:3f8a2c1 --evidence pr:#42 `
  --fix "Added exponential backoff and a single refresh mutex" `
  --lesson "Treat authentication refresh as a distributed-systems event, not a frontend detail" `
  --outcome solved

# Or open $EDITOR with a structured YAML-frontmatter template
forge add

# Ingest recent git history (skips merge/noise commits, redacts secrets, deduplicates)
forge add --from-git . --project my-repo --limit 50
```

## Memory Lifecycle & Time Filters (v0.2.0)

```powershell
# Edit an existing memory in $EDITOR (re-redacts and updates FTS/vector if changed)
forge edit <memory_id>

# Soft-delete (archive) or permanently delete (--hard)
forge delete <memory_id>
forge delete <memory_id> --hard

# Link decisions/bugs (prevents transitive supersedes cycles)
forge link <newer_id> <older_id> --type supersedes --note "Replaced localStorage with httpOnly cookies"
forge unlink <newer_id> <older_id> --type supersedes

# Hybrid search, ask, and timeline with ISO or relative time windows (7d, 30d, 6m)
forge search "websocket reconnect bug" --since 30d --explain
forge ask "What did I learn about auth?" --since 6m
forge timeline realtime-dashboard --since 2026-01-01 --until 2026-12-31
forge skills --weak
```

## Zero-Friction Git Post-Commit Hook

Install a non-blocking `post-commit` hook that automatically runs `forge add --from-git <repo> --limit 1` in the background (with stream redirection and a 60s stale-lock guard):

```powershell
forge hook install . --project my-repo
forge hook uninstall .
```

Existing user hooks in `.git/hooks/post-commit` are preserved on both install and uninstall.

## MCP Integration (Claude Desktop / Cursor)

Forge exposes 5 read-only retrieval tools plus a draft-only `propose_memory` tool over `stdio`:
- `search_memories`
- `get_memory`
- `get_project_timeline`
- `get_skill_profile`
- `find_related_failures`
- `propose_memory` — saves AI-proposed memories strictly as `status="draft"` after `SecretRedactor` and `content_hash` deduplication; drafts remain hidden until confirmed via `forge confirm <id>` or the local dashboard.

Example client config:
```json
{
  "mcpServers": {
    "forge": {
      "command": "C:\\Users\\Kunal\\OneDrive\\Desktop\\Long Project\\.venv\\Scripts\\forge.exe",
      "args": ["mcp"]
    }
  }
}
```

## Local Web Dashboard & API

```powershell
# Start localhost-only FastAPI server + zero-CDN Web Dashboard at http://127.0.0.1:8765/
forge serve
```

Views available at `http://127.0.0.1:8765/`:
- **Search & Ask** with project, type, visibility, and time-window filters
- **Drafts Queue** with one-click Confirm / Reject / Edit for MCP-proposed drafts
- **Project Timeline & Weak Skills**

Mutating API routes strictly require `Content-Type: application/json` and do not enable wildcard CORS.

## Backup, Reindexing & Evaluation

```powershell
forge export --format markdown --out .\memories-backup
forge export --format json --out .\forge-backup.json
forge reindex
forge stats
forge eval .\eval_questions.json
```
