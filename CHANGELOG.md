# Changelog

All notable changes to Forge (`forge-vault`) are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Export project decisions, pitfalls and superseded patterns to a managed block in
  `CLAUDE.md`, `AGENTS.md` or `.cursorrules` with `--format claude-md|cursorrules`.

### Changed
- **PyPI Distribution Name:** Renamed the distribution package from `forge-vault` to `forge-locker`; the CLI entrypoint remains `forge-vault`.

---

## [0.4.0] - 2026-12-31

### Added
- **One-Command Onboarding (`forge-vault init`):** Auto-detects and safely configures Antigravity (`~/.gemini/antigravity/mcp_config.json`), Cursor (`~/.cursor/mcp.json`), and Claude Code (`~/.claude.json`) with timestamped `.bak` backups, installs the detached `post-commit` hook, registers the repo in `~/.forge/repos.json`, imports the latest 25 non-noise commits (explicitly labeled `Auto-imported commit (low signal weight, 0.60x)`), and runs a sample `log_search=False` search demonstration.
- **Stale Artifact Detection (`StaleCheckService`):** Inspects `file` artifacts via `~/.forge/repos.json` (`2s` git timeout, `30s` TTL cache) to surface `[STALE]` warnings when linked files are modified or deleted across CLI (`search`, `show`), MCP (`search_memories`, `find_related_failures`, `get_memory`), HTTP (`/search`, `/memories/{id}`, `/api/health/stale`), and Dashboard Tab 1/Tab 3 (with inline **Still Valid** acknowledgement).
- **Bulk Draft Review & Near-Duplicate Flagging:** Added `MemoryService.find_potential_duplicates()` (cosine vector similarity `>= 0.88` plus title Jaccard overlap `>= 0.75` and commit SHA + type fallbacks) and `POST /api/drafts/bulk` (`approve`/`reject`), surfaced on CLI `drafts`, MCP `propose_memory`, and Tab 1 bulk-review checkboxes + sticky action bar.
- **Trust, Privacy & OSS Foundations:** Added `PRIVACY.md`, Apache-2.0 `LICENSE` & `NOTICE`, `CONTRIBUTING.md`, `CHANGELOG.md`, GitHub issue/PR templates, cross-platform GitHub Actions CI (`ubuntu-latest` & `windows-latest`, Python `3.11`/`3.12`) with clean-install E2E smoke testing (`scripts/smoke_clean_install.py`), and a rewritten user-first `README.md` with reproducible `docs/assets/demo.gif`.

### Changed
- **PyPI Identity & CLI Entrypoint:** Renamed distribution package and primary CLI entrypoint from `forge-memory` / `forge` to `forge-vault` (avoiding collisions with Foundry/Atlassian tools while keeping `~/.forge/` data paths compatible).
- **Activity Feed Hygiene:** Excluded legacy `*` wildcard browse entries from `get_search_activity()` without mutating historical `search_logs` rows.

---

## [0.3.0] - 2026-12-23

### Added
- **Zero-CLI Dark Obsidian Dashboard (`serve`):** 4-tab offline web UI (`Drafts & Memories`, `AI Activity Feed`, `Vault Health & Eval`, `Repos, Hooks & Entities`) with inline project assignment, score breakdowns, `supersedes` link creation, and `localStorage` repo persistence.
- **Dashboard Operational & Telemetry APIs:** Loopback-restricted `/api/activity`, `/api/health/vault`, `/api/ops/repair`, `/api/ops/backup`, `/api/ops/eval`, `/api/hooks/*`, `/api/entities*`, `/api/memories/{id}/links`, and `PATCH /api/memories/{id}`, guarded by loopback `Origin`/`Referer` + JSON CSRF checks.
- **Vault Integrity & Schema v4:** Idempotent `memory_embeddings` uniqueness + `DELETE`+`INSERT` `memories_vec` updates, `repair_index()` / `forge repair [--dry-run]`, and search telemetry (`caller`, `returned_memory_ids`, `top_score`) with `forge activity`.
- **Background Autostart & Eval `Hit@1`:** Added `autostart` (`install` / `uninstall` / `status`) for Windows hidden `.vbs` Startup and POSIX systemd/LaunchAgent launchers, plus `Hit@1` tracking in `eval.py`.

### Changed
- Calibrated default retrieval ranking (`rrf_k = 25`; `decision: 1.15`, `bug: 1.15`, `learning: 1.12`, `note: 1.00`, `commit: 0.60`).
- Increased detached git `post-commit` hook worker scan default from `--limit 1` to `--limit 5` to capture rapid burst commits.

---

## [0.2.2] - 2026-12-23

### Added
- Added `--version` / `-V` CLI flag and `~/.forge/hook.log` (1 MB capped) hook worker error logging.

### Changed
- Hardened hybrid retrieval with cosine-similarity gating (`min_vector_similarity`), exact SHA/filename boost (`exact_match_boost`), and normalized `git_ingest` remote URLs blocking local `file:///` leaks.
- Changed Windows `post-commit` hook to spawn a detached Python worker (`hook run . --detach`) with 60s stale PID lock recovery.
- Defaulted MCP `propose_memory` `outcome` to `solved` when a non-empty `fix` is provided.

---

## [0.2.1] - 2026-12-07

### Added
- Added `backup --out` for WAL-safe SQLite snapshots + companion Markdown exports.
- Added canonical technology/skill alias resolution (`[entities.aliases]`), `entity merge`, and non-overtagging framework detection during git ingestion.
- Added Schema v3 migration with partial unique `source_key` deduplication on active memories and `type_multipliers` ranking calibration.

---

## [0.1.0]

### Added
- Initial local-first SQLite + FTS5 + `sqlite-vec` hybrid engineering memory graph with `SecretRedactor`, CLI, FastAPI localhost UI, Markdown/JSON export/import, and draft-only MCP `stdio` server.
