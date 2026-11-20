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

## Backup, Reindexing & Evaluation


```powershell
forge export --format markdown --out .\memories-backup
forge export --format json --out .\forge-backup.json
forge reindex
forge stats
forge eval .\eval_questions.json
```
