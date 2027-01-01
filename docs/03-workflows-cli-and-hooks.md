# Day-to-Day Workflows, CLI Commands & Git Hooks

This guide covers everyday workflows for capturing engineering work, automating git commit ingestion, searching with time windows, managing the memory lifecycle, and backing up or evaluating your knowledge graph.

> **Global Option Placement:** If overriding the vault path per command, place `--home` and `--db` **before** the subcommand:
> ```bash
> forge --home ~/work-forge --db ~/work-forge/forge.db search "deadlock"
> ```

---

## 1. Quick Capture (`forge add`)

### Inline Capture with Evidence Citations

Record a bug fix, architecture decision, or DSA/interview lesson right from your terminal:

**Windows (PowerShell):**
```powershell
forge add "Client closed socket on JWT refresh causing reconnect storm." `
  --title "WebSocket reconnect storm after auth token refresh" `
  --type bug `
  --project realtime-dashboard `
  --tech FastAPI,WebSocket,React,JWT `
  --tag auth --tag concurrency `
  --evidence commit:3f8a2c1 --evidence pr:#42 `
  --happened "Token expired every 5 minutes causing 40+ simultaneous reconnects" `
  --fix "Added exponential backoff and a single refresh mutex" `
  --lesson "Treat authentication refresh as a distributed-systems event, not a frontend detail" `
  --outcome solved `
  --difficulty 4
```

**macOS / Linux:**
```bash
forge add "Client closed socket on JWT refresh causing reconnect storm." \
  --title "WebSocket reconnect storm after auth token refresh" \
  --type bug \
  --project realtime-dashboard \
  --tech FastAPI,WebSocket,React,JWT \
  --tag auth --tag concurrency \
  --evidence commit:3f8a2c1 --evidence pr:#42 \
  --happened "Token expired every 5 minutes causing 40+ simultaneous reconnects" \
  --fix "Added exponential backoff and a single refresh mutex" \
  --lesson "Treat authentication refresh as a distributed-systems event, not a frontend detail" \
  --outcome solved \
  --difficulty 4
```

Key flags for privacy and classification:
- `--type` / `-t`: `commit`, `pr`, `bug`, `decision`, `learning`, `dsa_attempt`, `interview_note`, `project_update` (default `learning`).
- `--outcome` / `-o`: `solved`, `ongoing`, `failed`, `abandoned`, `learned`, `unknown` (default `unknown`).
- `--difficulty` / `-d`: integer `1`–`5`.
- `--private`: excludes the memory from MCP tools and cloud LLM prompts.
- `--sensitive`: excludes the memory from MCP, cloud LLM prompts, default `search`/`timeline`/`skills`, and default exports.

### Structured Capture in `$EDITOR`

Run `forge add` with no positional text and no `--title` to open your configured `$EDITOR` (`click.edit(template, extension=".md")`) with a YAML-frontmatter Markdown template:

```bash
forge add --type decision --project auth-service
```

Generated template:

```markdown
---
type: decision
title: ''
project: auth-service
technologies: []
tags: []
outcome: solved
difficulty: 3
visibility: shareable
evidence:
- 'commit:'
- 'file:'
---

## What happened

## Fix

## Lesson

## Notes
```

- Trailing empty evidence stubs (`commit:`, `file:`) are automatically ignored on save.
- If you exit the editor without editing or leave the template unchanged, Forge exits cleanly with `Aborted: no changes made in editor.` and writes nothing to SQLite.
- Supported Markdown section aliases when parsing: `## What happened` (or `## Context`), `## Fix` (or `## Resolution`), `## Lesson` (or `## Reflection`), and `## Notes` (or `## Raw Notes`).

> **Tip for `$EDITOR` on Windows/macOS/Linux:** For GUI editors like VS Code, set `--wait` so Forge waits until you save and close the tab:
> - PowerShell: `$env:EDITOR = "code --wait"`
> - bash / zsh: `export EDITOR="code --wait"`

---

## 2. Backfilling Git Repositories & Automating with Hooks

### One-Off Repository Backfill (`forge add --from-git`)

Ingest commit history from any local git repository:

```bash
forge add --from-git . --project my-repo --limit 50
```

Supported flags with `--from-git`:
- `--project` / `-p`: overrides the default repository folder name.
- `--limit`: maximum commits to scan (default `50`).
- `--since`: forwarded directly to `git log --since=...` (e.g., `--since "2 weeks ago"` or `--since 2026-10-01`).
- `--all`: disables `--no-merges` and noise-pattern filtering (`wip`, `fixup!`, `squash!`, `typo`, `lint`, `format`, `fmt`, `chore(...): format/lint/bump/whitespace`, `merge branch/...`, and subjects < 4 chars).
- `--private` or `--sensitive`: sets visibility on all imported commit memories.

What `--from-git` does automatically:
1. Classifies subjects starting with `fix|bug|hotfix|revert` as `type="bug"` (`importance=0.6`), `refactor|arch|adr|decision` as `type="decision"` (`importance=0.6`), and others as `type="commit"` (`importance=0.45`).
2. Deduplicates strictly by `(repo, full_sha)` so re-running is safe and idempotent.
3. Redacts secrets in commit subjects and bodies via `SecretRedactor` (while preserving commit SHAs).
4. Attaches `repo`, `commit`, and `modified_file` (up to 20 changed files) artifacts, plus technology entities inferred from file extensions/manifests (`.py`, `.ts`, `.rs`, `.go`, `Dockerfile`, `pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod`).

### Automatic Non-Blocking Post-Commit Hook (`forge hook`)

Install a background `post-commit` hook in any repo so every new `git commit` captures itself automatically without slowing down your git workflow:

```bash
forge hook install . --project my-repo
```

To remove only Forge's hook block later:

```bash
forge hook uninstall .
```

#### How `forge hook` Safeguards Your Repo (`src/forge/ingest/hooks.py`)
- **Preserves existing user hooks:** Inserts a marker-delimited block (`# >>> forge-post-commit >>>` ... `# <<< forge-post-commit <<<`) into `.git/hooks/post-commit`. Re-installing updates in place without duplicating; `forge hook uninstall` strips only Forge's block and leaves custom commands untouched (deleting `post-commit` only when no user commands remain).
- **Absolute executable & POSIX paths:** Embeds the resolved path to `forge.exe` / `forge` next to your Python interpreter (or falls back to `python -m forge.cli`) and forwards `--home` / `--db` if passed on `forge hook install`. On Windows, paths like `C:\...` are converted to Git Bash POSIX paths (`/c/...`) and written strictly with LF (`\n`) line endings so Git Bash executes cleanly.
- **Zero-blocking background execution:** Redirects stdin/stdout/stderr (`</dev/null >/dev/null 2>&1 &`) so `git commit` returns immediately without hanging on open file descriptors.
- **60-second stale-lock guard:** Uses `.git/forge-hook.lock` containing the worker PID; skips concurrent hooks while an active lock is under 60 seconds old, automatically replaces stale locks older than 60s (or dead PIDs), and deletes the lock via `trap 'rm -f "$LOCK_FILE"' EXIT INT TERM`.

---

## 3. Importing Markdown Notes (`forge add --from-md`)

Import a single YAML-frontmatter Markdown file or recursively import a folder of `.md` files:

```bash
forge add --from-md ./notes
```

- Multi-memory Markdown bundles separated by `<!-- forge-memory-separator -->` are split and ingested individually, deduplicated by `content_hash`.
- Pass `--private` or `--sensitive` to override the imported files' frontmatter visibility.

---

## 4. Querying, Asking Questions, Timelines & Skills

### Hybrid Search (`forge search`)

```bash
# Default hybrid (FTS5 + vectors + recency + importance), with time filter and score explanation
forge search "websocket reconnect" --since 30d --explain

# Filter by project, type, technology, or date range
forge search "auth" --project realtime-dashboard --type bug --tech FastAPI --since 2026-01-01 --until 2026-12-31

# Pure keyword or pure vector mode, or scriptable JSON output
forge search "JWT" --mode fts --json
forge search "connection pool exhaustion" --mode vector -k 5
```

`--since` and `--until` accept ISO dates (`2026-11-18`), ISO datetimes, or relative durations (`24h`, `7d`, `30d`, `2w`, `6m`, `1y`). Passing `--explain` prints exact FTS5 rank/score, vector rank/score, recency score, importance score, and `sup=<multiplier>` when superseded. Passing `--include-sensitive` includes `visibility="sensitive"` memories in local CLI results.

### Evidence-Grounded Answers (`forge ask`)

```bash
forge ask "What bugs did I fix around JWT refresh?" --since 6m
forge ask "Which cache strategy is current?" --project billing-api --no-private
```

- When `llm.provider = "none"` (default), returns a structured deterministic summary listing top matching memories, lessons, fixes, inline `[SUPERSEDED BY <id>]` warnings, artifact citations, and evidence coverage percentage.
- When `llm.provider` is `"ollama"` or an opt-in cloud model (`allow_cloud_llm = true`), grounds the model strictly in retrieved hits and requires inline `[id:... | evidence]` citations (`--no-private` or cloud mode automatically hides `private` memories).

### Project Timeline (`forge timeline`)

View a chronological build/bug/decision timeline for any project:

```bash
forge timeline realtime-dashboard --since 2026-01-01 --until 2026-12-31 --limit 50
```

### Skill & Weak-Area Profile (`forge skills`)

Inspect technology and skill usage aggregated from `confirmed` entity links:

```bash
forge skills
forge skills --skill FastAPI
forge skills --weak
```

How `weakness_score` is calculated (`0.00–1.00`):

$$\text{weakness} = 0.5 \cdot \frac{\text{failures}}{\max(\text{total}, 1)} + 0.3 \cdot \max\!\left(0, \frac{3 - \text{total}}{3}\right) + 0.2 \cdot \min\!\left(\frac{\text{age\_days}}{180}, 1\right)$$

`--weak` filters to skills with `failure_count > 0`, `memory_count <= 2`, or `last_used > 90` days ago, ordered highest weakness first.

---

## 5. Review Queue, Editing, Linking & Deleting

### Reviewing AI-Proposed Drafts (`drafts`, `confirm`, `reject`)

Memories submitted by AI tools via MCP `propose_memory` wait safely in draft status until you review them:

```bash
forge drafts                # List pending drafts or proposed entity links
forge show <memory_id>      # Inspect full fields, artifacts, and proposed entities
forge confirm <memory_id>   # Promote to approved, confirm entity links, and index into FTS5 + vectors
forge reject <memory_id>    # Archive draft and mark proposed entity links rejected (stays unindexed)
```

### Editing (`forge edit`)

Open any non-deleted memory in `$EDITOR` as lossless YAML-frontmatter Markdown:

```bash
forge edit <memory_id>
```

- Saving with no changes (or clearing the file) is a safe no-op—`updated_at` and embeddings are untouched.
- Saving edits re-runs `SecretRedactor`, updates relational fields/artifacts/entities, refreshes FTS5 (only if `status="approved"`), and re-embeds **only** if `content_hash` changed or no embedding exists yet. Drafts stay unindexed until confirmed.

### Linking & Unlinking Memories (`forge link`, `forge unlink`)

Capture causal relationships and superseded architectural decisions:

```bash
# Mark <newer_id> as replacing <older_id>
forge link <newer_id> <older_id> --type supersedes --note "Moved from localStorage to httpOnly cookies"

# Other link types: relates_to (default), caused_by
forge link <bug_id> <commit_mem_id> --type caused_by

# Remove a link
forge unlink <newer_id> <older_id> --type supersedes
```

> **Note:** `supersedes` links run a BFS check (`target_id -> ... -> source_id`) to reject transitive cycles (`A -> B -> C -> A`). Active `supersedes` targets receive a ranking multiplier (`0.5` by default) and appear flagged with `superseded_by` across `show`, `search`, `ask`, and `timeline`.

### Merging Duplicate Entities (`forge entity merge`)

Normalize or collapse legacy duplicate technology/skill nodes without losing links or triggering primary-key collisions:

```bash
forge entity merge nextjs Next.js
forge entity merge pg PostgreSQL --kind technology
```

---

### Soft vs. Hard Delete (`forge delete`)

```bash
forge delete <memory_id>         # Default: soft-delete (sets deleted_at + status="archived", clears FTS5 & vec)
forge delete <memory_id> --hard  # Permanent deletion; SQLite PRAGMA foreign_keys=ON cascades child links/embeddings
```

---

## 6. Backups, Reindexing, Metrics & Evaluation

### Lossless Export & WAL-Safe Backup (`forge export`, `forge backup`)

```bash
# Full WAL-safe SQLite snapshot (forge-backup-YYYYMMDD-HHMMSS.db) + markdown/ folder
forge backup --out ./forge-backups
forge backup --out ./forge-backups --include-sensitive

# Directory of individual YYYY-MM-DD_<id>_<slug>.md files (default visibility: approved + shareable)
forge export --format markdown --out ./memories-backup

# Single Markdown bundle (split with <!-- forge-memory-separator -->)
forge export --format markdown --out ./forge-bundle.md --project my-repo

# Structured JSON backup including private memories
forge export --format json --out ./forge-backup.json --include-private
```

Flags: `--include-private`, `--include-sensitive`, `--include-drafts`.

### Editor rules without MCP

Preview the selected project first. Both formats emit the same concise Markdown.

```bash
forge-vault export --format claude-md --project my-repo
forge-vault export --format claude-md --project my-repo --out CLAUDE.md
forge-vault export --format cursorrules --project my-repo --out .cursorrules
```

Use `--out AGENTS.md` for other editors. The first export creates the file or appends
a block. Later runs replace only the block between standalone `<!-- FORGE:START -->`
and `<!-- FORGE:END -->` lines. Keep your own instructions outside it. Partial,
repeated or reversed markers stop the export. An empty selection clears stale entries.

A visible `supersedes` link retires its target. Bugs and failed attempts appear under
pitfalls, and remaining decisions under active decisions. Each bullet uses the first
available fix, lesson, summary or original text and is limited to 240 characters.
Use a backup for the full record.

Only approved, shareable memories are included by default. Archived and deleted records
stay out. Review the generated text before giving it to an agent or committing it.
The same inclusion flags as backups apply. Private or sensitive content explicitly
included here becomes readable by anyone with access to the file.

### Reindexing (`forge reindex`)

Run after changing `[embedding]` provider/model/version settings or recovering an out-of-sync index:

```bash
forge reindex          # Rebuilds FTS5; reuses cached MemoryEmbedding vectors if model/hash match
forge reindex --force  # Re-computes all vectors from scratch
```

### Health Metrics & Retrieval Benchmarks (`forge stats`, `forge eval`)

```bash
forge stats
forge eval ./eval_questions.json
```

`forge eval` expects a JSON array (or `{"cases": [...]}`) of labeled evaluation queries:

```json
[
  {
    "query": "Postgres deadlock batch upsert",
    "expected_memory_ids": ["a1b2c3d4e5f6"],
    "expected_titles": ["deadlock"],
    "project": "billing-api",
    "memory_type": "bug"
  }
]
```

It reports `Hit@5`, `Hit@10`, Mean Reciprocal Rank (`MRR`), top-1 evidence coverage rate, and `p50` / `p95` query latency in milliseconds.

---

## 7. Complete CLI Reference

| Command | Key Arguments & Flags | Purpose |
| :--- | :--- | :--- |
| `forge init` | `[--force-config]` | Create `~/.forge/config.toml` and SQLite/FTS5/vec database |
| `forge add` | `[CONTENT]`, `-T/--title`, `-t/--type`, `-p/--project`, `--tech`, `--tag`, `-e/--evidence`, `--happened`, `--fix`, `-l/--lesson`, `-o/--outcome`, `-d/--difficulty`, `--private`, `--sensitive`, `--from-git`, `--from-md`, `--limit`, `--since`, `--all` | Add via inline flags, `$EDITOR`, git commits, or Markdown files |
| `forge search` | `QUERY`, `-p/--project`, `-t/--type`, `--tech`, `-o/--outcome`, `--since`, `--until`, `-k/--limit`, `--mode`, `--explain`, `--include-sensitive`, `--json` | Hybrid/FTS/vector search with ranking breakdown |
| `forge ask` | `QUESTION`, `-p/--project`, `--since`, `--until`, `-k/--limit`, `--no-private` | Grounded answer synthesis (`no-llm` or configured LLM) |
| `forge show` | `MEMORY_ID` | Display full memory, artifacts, entities, and links |
| `forge edit` | `MEMORY_ID` | Edit YAML-frontmatter Markdown in `$EDITOR` |
| `forge delete` | `MEMORY_ID`, `[--hard]` | Soft-archive (default) or hard-delete with FK cascade |
| `forge link` | `SOURCE_ID TARGET_ID`, `-t/--type`, `--note` | Link memories (`supersedes`, `relates_to`, `caused_by`) |
| `forge unlink` | `SOURCE_ID TARGET_ID`, `-t/--type` | Remove a directed link |
| `forge timeline` | `PROJECT`, `--since`, `--until`, `--limit` | Chronological project event history |
| `forge skills` | `-s/--skill`, `--weak` | Technology/skill frequency and weakness profile |
| `forge drafts` | *(none)* | List pending drafts and proposed entity links |
| `forge confirm` | `MEMORY_ID` | Approve draft and index into FTS5 + vectors |
| `forge reject` | `MEMORY_ID` | Archive draft and reject proposed entity links |
| `forge reindex` | `[--force]` | Rebuild `memories_fts` and `memories_vec` |
| `forge export` | `-f/--format`, `-o/--out`, `-p/--project`, `--include-private`, `--include-sensitive`, `--include-drafts` | Export a backup or managed editor rules |
| `forge backup` | `-o/--out`, `[--include-sensitive]` | WAL-safe `sqlite3` backup snapshot + `markdown/` export |
| `forge entity merge` | `FROM_NAME TO_NAME`, `-k/--kind` | Merge duplicate entities cleanly and refresh FTS5 |
| `forge stats` | *(none)* | Show memory counts, evidence coverage %, and p50/p95 latency |
| `forge eval` | `DATASET_PATH` | Compute Hit@5, Hit@10, MRR, and latency on labeled queries |
| `forge serve` | `--host`, `--port` | Start localhost REST API + web dashboard (`127.0.0.1:8765`) |
| `forge hook install` | `[REPO_PATH]`, `-p/--project` | Install non-blocking git `post-commit` hook |
| `forge hook uninstall` | `[REPO_PATH]` | Remove Forge's hook block cleanly |
| `forge mcp` | *(none)* | Start MCP server over `stdio` |

---

**Next:** [MCP Client Integration & Localhost Web/API Reference ->](./04-mcp-and-api-reference.md)
