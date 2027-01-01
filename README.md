<div align="center">

# Forge

**Local SQLite memory for AI coding agents over MCP—backed by Git history, human approval, and stale-file warnings.**

[![CI](https://github.com/kunalmamgai/FORGE/actions/workflows/ci.yml/badge.svg)](https://github.com/kunalmamgai/FORGE/actions/workflows/ci.yml)
[![PyPI: forge-locker](https://img.shields.io/pypi/v/forge-locker?color=F59E0B)](https://pypi.org/project/forge-locker/)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-38BDF8)
![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-10B981)

[Quickstart](#quickstart) · [Demo](#demo) · [Contributing](#contributing)

</div>

---

## The Problem

You spend an afternoon with an AI coding agent fixing a production bug—say, moving webhook signature verification ahead of a Redis lock. Two weeks later, you open a different editor or start a fresh session. Git still shows *what* lines changed, not *why* the lock caused timeouts or which Express middleware pattern was abandoned.

When notes live as plain Markdown files or isolated editor chats, two things go wrong:

1. **Agents miss hard-won context**, repeat old investigations, or re-introduce a retired pattern.
2. **Saved notes quietly go stale** after the code moves on, and the agent trusts yesterday's fix blindly.

Forge stores fixes, decisions, and lessons in a local SQLite graph tied to Git commits and file paths. AI agents propose new notes only as unindexed drafts; once you approve them, every connected MCP client searches the same verified history—and sees `[STALE]` warnings if linked files have changed since the memory was recorded.

---

## Demo

<div align="center">
  <img src="docs/assets/demo.gif" alt="24-second Forge workflow showing draft capture via MCP, human approval in the dashboard, agent recall over MCP, and a live STALE warning after a linked file changes" width="840" />
</div>

*Capture as an unindexed draft → approve in the dashboard → agent recalls the fix over MCP → `[STALE]` warning triggers when the linked file changes.*

---

## Who It's For

Forge is built for solo engineers and small teams working across terminal workflows and MCP-compatible editors (Antigravity, Cursor, Claude Code, Claude Desktop) who want shared, verifiable memory without sending code or error logs to a cloud service.

- **Hybrid local search:** Combines SQLite `FTS5` keyword matching and local `sqlite-vec` semantic vectors (`rrf_k=25`), or runs strictly keyword-only offline.
- **Human approval gate:** Agent proposals stay in an unindexed Drafts Queue with near-duplicate warnings and batch approve/reject controls.
- **Live stale warnings:** Flags `[STALE]` whenever a memory's linked source files are modified or deleted in your local Git clone.
- **Decision retirement:** Links newer architecture decisions via `supersedes` to demote old notes (`0.50x`) without deleting traceability.
- **Zero-CLI localhost dashboard:** Inspect drafts, MCP/CLI recall logs, vector index parity, and Git hooks at `127.0.0.1:8765` with zero external CDNs.

---

## Quickstart

*Naming note: **Forge** is the project and local `~/.forge/` vault, **`forge-locker`** is the PyPI package you install, and **`forge-vault`** is the CLI command you run.*

### 1. Install from PyPI (Python 3.11+)

```bash
pipx install forge-locker   # or: uv tool install forge-locker
```

### 2. Initialize inside any Git repository

```bash
cd your-repo
forge-vault init
```

Expected output:

```text
╭────────────────────────────── Forge Init ──────────────────────────────╮
│ Forge Initialized                                                      │
│ Database:       ~/.forge/forge.db                                      │
│ Config:         ~/.forge/config.toml                                   │
│ Git Hook:       installed at your-repo/.git/hooks/post-commit          │
│                 (registered in repos.json)                             │
│ Git Backfill:   imported=1, duplicates=0, noise_skipped=0              │
│                 [Auto-imported commit (low signal weight, 0.60x)]      │
│ MCP Clients:    antigravity / cursor / claude (backed up & configured) │
│ Next Step:      Run `forge-vault serve` and open http://127.0.0.1:8765/│
╰────────────────────────────────────────────────────────────────────────╯
                         Sample Search Demo: 'Python'
┌──────────────┬──────────────────────┬───────┬──────────────────────────┐
│ ID           │ Type & Signal Weight │ Score │ Title                    │
├──────────────┼──────────────────────┼───────┼──────────────────────────┤
│ d0718f426867 │ bug                  │ 1.536 │ fix: validate HMAC...    │
└──────────────┴──────────────────────┴───────┴──────────────────────────┘
```

### 3. Open the local dashboard

```bash
forge-vault serve
# Open http://127.0.0.1:8765/
```

Optional: `forge-vault autostart install` starts the server silently on login so embeddings stay warm in memory.

<details>
<summary>Manual MCP configuration (Antigravity, Cursor, Claude Code, Claude Desktop)</summary>

Add a `forge` server entry to your client config file (`~/.gemini/antigravity/mcp_config.json`, `~/.gemini/config/mcp_config.json`, `~/.cursor/mcp.json`, `~/.claude.json`, or `claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "forge": {
      "command": "forge-vault",
      "args": ["mcp"]
    }
  }
}
```

If a GUI editor cannot find `forge-vault` on `PATH`, use the full binary path (`~/.local/bin/forge-vault` or `C:\Users\<you>\.local\bin\forge-vault.exe`).

</details>

<details>
<summary>All CLI commands (<code>forge-vault</code>)</summary>

| Command | Purpose |
| :--- | :--- |
| `init` | Initialize `~/.forge/`, configure MCP clients (`.bak` backups), install Git hook, import commits, run sample search |
| `add` / `show` / `edit` / `delete` | Capture, inspect, `$EDITOR`-edit, or archive/hard-delete memories |
| `link` / `unlink` | Add or remove `supersedes`, `relates_to`, or `caused_by` edges |
| `search` / `ask` | Hybrid FTS5 + vector search (`--explain`), or optional synthesis |
| `timeline` / `skills` | Chronological project build log or technology usage and failure ratios |
| `drafts` / `confirm` / `reject` | List drafts (with duplicate hints) and approve or reject them |
| `reindex` / `repair` | Rebuild vectors on model change or fix index drift (`--dry-run`) |
| `activity` / `stats` / `eval` | Inspect logged searches by caller, view vault metrics, or run `eval_questions.json` |
| `backup` / `export` | Create WAL-safe `.db` snapshots + Markdown exports, or export Markdown, JSON or managed editor rules |
| `serve` / `mcp` | Run the `127.0.0.1:8765` web dashboard or `stdio` MCP server |
| `hook install \| uninstall \| run` | Manage detached `.git/hooks/post-commit` capture (`--limit 5`) |
| `entity merge` | Merge duplicate entity tags into one canonical name |
| `autostart install \| uninstall \| status` | Register or inspect login background startup |

See [docs/03-workflows-cli-and-hooks.md](docs/03-workflows-cli-and-hooks.md) for flags and examples.

</details>

<details>
<summary>MCP tools exposed by <code>forge-vault mcp</code> (6 tools)</summary>

| Tool | Access | Behavior |
| :--- | :--- | :--- |
| `search_memories` | Read-only | Searches `approved` + `shareable` memories only; attaches `[STALE]` warnings |
| `get_memory` | Read-only | Returns full reflection, artifacts, entities, and staleness for one shareable ID |
| `get_project_timeline` | Read-only | Chronological approved history for a project |
| `get_skill_profile` | Read-only | Technology usage counts, solved/failed counts, and evidence citations |
| `find_related_failures` | Read-only | Past `bug` and `failed` memories related to a topic |
| `propose_memory` | Draft-only | Saves `status="draft"` (`source_type="mcp"`), redacts secrets, deduplicates by `content_hash`, flags near-duplicates |

See [docs/04-mcp-and-api-reference.md](docs/04-mcp-and-api-reference.md) for the HTTP API and MCP guarantees.

</details>

---

## How It Works

```mermaid
flowchart TD
    A["Git post-commit / MCP propose_memory / CLI add"] --> B["SecretRedactor.redact()"]
    B --> C["Drafts Queue (Human Approval + Duplicate Check)"]
    C --> D["SQLite Schema v4 (~/.forge/forge.db)"]
    D --> E["FTS5 + sqlite-vec Hybrid Search (rrf_k=25)"]
    F["Local Clone Map (~/.forge/repos.json)"] --> G["StaleCheckService ([STALE] on file changes)"]
    E --> G
```

Raw commits and human memories live in one SQLite database (`memories`, `artifacts`, `entities`, `memory_links`, `memory_embeddings`, `memories_fts`, `memories_vec`, `search_logs`). Approved records are indexed into `FTS5` and `sqlite-vec`, ranked with Reciprocal Rank Fusion (`rrf_k=25`), cosine gating (`0.35`), exact commit/filename boosts (`1.5`), type weights (`commit: 0.60x`), and `supersedes` demotion (`0.50x`).

Read [ARCHITECTURE.md](ARCHITECTURE.md) and [docs/05-architecture-and-extending.md](docs/05-architecture-and-extending.md) for schema details, provider protocols, and transaction rules.

---

## Dashboard Tour

<img src="docs/assets/ui-drafts.png" alt="Forge Dashboard Tab 1 showing Pending Drafts Queue with Bulk Approve button, Possible Duplicate warning, and a STALE search result card" width="100%" />

**Tab 1 — Drafts & Memories:** Review AI-proposed drafts in bulk, spot near-duplicates before approving, search approved memories, and link `supersedes` edges or inspect `[STALE]` warnings.

---

<img src="docs/assets/ui-activity.png" alt="Forge Dashboard Tab 2 showing AI Activity Feed with web, cli, and mcp caller badges, latency in milliseconds, and returned memory pills" width="100%" />

**Tab 2 — AI Activity Feed:** Audit when and what MCP agents, web search, and CLI queries retrieved, with response latency and clickable memory pills.

---

<img src="docs/assets/ui-health.png" alt="Forge Dashboard Tab 3 showing Vault Health vector parity at 6 of 6 synced, backup summary, stale linked memories, and Hybrid vs FTS5-Only eval table" width="100%" />

**Tab 3 — Vault Health & Eval:** Check `Approved / Indexed` vector parity, trigger WAL-safe backups or `repair_index()`, view stale files, and run `eval_questions.json`.

---

<img src="docs/assets/ui-hooks.png" alt="Forge Dashboard Tab 4 showing Git Post-Commit Hook Manager with detached hook status and Graph Entity Hygiene merge controls" width="100%" />

**Tab 4 — Repos, Hooks & Entities:** Inspect or install detached Git `post-commit` hooks across repositories, read `~/.forge/hook.log`, and merge duplicate entity tags.

---

## Privacy

- **What stays local:** All memories, graph links, vectors, and search telemetry live in `~/.forge/forge.db`. Local repository paths stay outside the database in `~/.forge/repos.json`. Logs (`~/.forge/hook.log`, capped at 1 MB) and snapshots (`~/forge-backups/`) remain on disk. `forge-vault serve` binds only to loopback (`127.0.0.1`) with `Origin`/`Referer` and JSON `Content-Type` CSRF checks and no external CDN assets.
- **What gets downloaded:** On the first run that computes embeddings, `fastembed` downloads `BAAI/bge-small-en-v1.5` (`~130 MB`) once into local cache for offline ONNX inference. Set `FORGE_EMBEDDING_PROVIDER=none` to run strictly in `FTS5` keyword mode with zero downloads. Optional LLM synthesis (`forge-vault ask`) is off by default (`llm.provider = "none"`, `allow_cloud_llm = false`) and excludes `private` and `sensitive` memories even when enabled.
- **What redaction does not catch:** `SecretRedactor` runs deterministic regex and Shannon entropy (`>= 4.2`) checks before SQLite writes to mask known keys, JWTs, PEM blocks, URI passwords, emails, and RFC1918 IPs—**but it can miss custom, short, or unstructured secrets**. Treat `~/.forge/forge.db` as sensitive local data and keep sensitive notes `--visibility private` or `sensitive`.

See [PRIVACY.md](PRIVACY.md) and [SECURITY.md](SECURITY.md) for the full trust boundary and redaction rules.

---

## Comparison & Benchmarks

### How Forge Compares (Shipped Capabilities Only)

| Capability | Forge (`forge-locker`) | Open-Source Local MCP Peers | Native IDE Memory | Agent Memory Platforms (Mem0 / Zep / Letta) | Static Wikis & ADRs |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Local-first & offline** | Yes (SQLite + local ONNX + offline UI) | Yes (SQLite / JSONL / local graphs) | Partial (sync / cloud LLMs vary) | Self-hosted options (e.g., Mem0 OSS, Graphiti) or Cloud APIs | No / Partial |
| **Pre-persistence secret redaction** | Yes (`SecretRedactor` regex + entropy) | Yes in peers (e.g., `projectmem`) | Varies / Limited | Optional / External | Manual |
| **Git & file provenance** | Yes (`commit:` / `file:` links + `1.5x` boost) | Yes in peers (e.g., `sverklo`, `Cortex`) | Weak / Text notes | Generic metadata | Manual links |
| **Supersession + live `[STALE]` checks** | Yes (`0.50x` demotion + local Git check) | Rare / Partial | Weak (silent drift) | Temporal graphs (e.g., Zep / Graphiti) | Manual tags |
| **Cross-IDE portability over MCP** | Yes (`init` wires Antigravity, Cursor, Claude) | Yes (open MCP `stdio`) | No (locked to host editor / format) | Yes (SDK / API / MCP) | Copy-paste |
| **Human approval gate** | Yes (unindexed Drafts Queue + bulk review) | Yes in peers (e.g., `open-memex`) | Auto-saved rules | App-dependent | Manual authoring |
| **Shared team / PR governance** | No (planned in Roadmap Phases 3–4) | Yes in some peers (e.g., `open-memex` PRs, `Sephira` audit) | Enterprise plans | Yes (hosted / server tiers) | Yes (manual docs) |

*Direct local MCP peers referenced from the ecosystem include `projectmem` (MIT typed event memory + redaction), `sverklo`, `open-memex`, `Cortex`, `sqlite-memory-mcp`, `Sephira`, and `RE-call`.*

### Internal Retrieval Baseline (`v0.3.0`, `n = 1`)

Evaluated on `v0.3.0` (`rrf_k = 25`) across a **single developer's** 143-memory vault and **20 private queries** (`eval_questions.json`). The `v0.4.x` releases keep this exact ranking engine.

| Mode | Queries | Hit@1 | Hit@5 | MRR | Evidence Coverage | p50 / p95 Latency |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Hybrid (`FTS5` + `sqlite-vec`)** | 20 | **90.0%** (`18/20`) | **100.0%** | **0.950** | 100.0% | 69.3 / 219.3 ms |
| **FTS5-Only (`FORGE_EMBEDDING_PROVIDER=none`)** | 20 | 85.0% (`17/20`) | 100.0% | 0.917 | 100.0% | 36.2 / 48.7 ms |

**Limits to keep in mind:**
- **Single-user sample (`n = 1`):** Hybrid beat FTS5-Only by 1 query (`18/20` vs. `17/20`), which is within statistical noise on a 20-query private set.
- **Latency trade-off:** Hybrid adds `+33.1 ms` p50 and `+170.6 ms` p95 when embeddings are warm; a cold CLI process takes `~1.26 s` on startup unless warmed via `forge-vault serve` or `forge-vault autostart install`.
- **No external peer benchmark yet:** Multi-user scale tests (`1,000–10,000+` memories) and head-to-head runs against peer MCP servers remain open in Phase 2.

Benchmark your own vault (without polluting `search_logs`):

```bash
forge-vault eval path/to/eval_questions.json
```

---

## Contributing

Forge is built solo right now, and contributions are especially welcome for **macOS/Linux native verification**, **new embedding/LLM provider adapters**, **open multi-developer retrieval benchmarks**, and **documentation polish**.

### Setup & Offline Tests

```bash
git clone https://github.com/kunalmamgai/FORGE.git
cd FORGE
python -m venv .venv
# Activate .venv, then:
pip install -e ".[dev]"

ruff check src tests
FORGE_EMBEDDING_PROVIDER=none pytest -v
```

*(All tests run 100% offline using `DeterministicHashEmbedder` or `FORGE_EMBEDDING_PROVIDER=none`.)*

### Codebase Map

| Path | Responsibility |
| :--- | :--- |
| [`src/forge/cli.py`](src/forge/cli.py) | Typer + Rich CLI (`init`, `search`, `serve`, `repair`, `eval`, `autostart`, `hook`, `entity`) |
| [`src/forge/config.py`](src/forge/config.py) | Pydantic settings (`~/.forge/config.toml`) and calibrated ranking weights |
| [`src/forge/db/engine.py`](src/forge/db/engine.py), [`models.py`](src/forge/db/models.py) | SQLModel tables, `PRAGMA foreign_keys=ON`, WAL, Schema v4 migrations, FTS5 + `vec0` sync |
| [`src/forge/security/redactor.py`](src/forge/security/redactor.py) | Pre-persistence regex + Shannon entropy `SecretRedactor` |
| [`src/forge/ingest/`](src/forge/ingest/) | Git log parsing, detached `post-commit` hooks, YAML Markdown import/export |
| [`src/forge/providers/`](src/forge/providers/) | `EmbeddingProvider`, `LLMProvider`, and `RerankerProvider` protocols & adapters |
| [`src/forge/retrieval/search.py`](src/forge/retrieval/search.py) | `HybridRetriever` (FTS5 + cosine-gated `sqlite-vec`, RRF, boosts, `supersedes` demotion) |
| [`src/forge/services/`](src/forge/services/) | `MemoryService`, `StaleCheckService`, `RepoRegistry`, `mcp_wiring.py`, `eval.py`, `autostart.py` |
| [`src/forge/mcp_server/server.py`](src/forge/mcp_server/server.py) | `MCPServer` (`stdio`) read boundary + draft-only `propose_memory` |
| [`src/forge/api/`](src/forge/api/) | Loopback FastAPI server (`app.py`) and zero-CDN dashboard (`static/index.html`) |
| [`tests/`](tests/) | Offline pytest suite covering migrations, hooks, redaction, API CSRF, and ranking |

### Starter Tasks

1. **Sync `docs/01`–`06` with `forge-locker` / `forge-vault`:** Update legacy `forge` and `forge-memory` command examples across `docs/*.md` ([`docs/`](docs/)).
2. **Expand Antigravity MCP config discovery:** Detect both `~/.gemini/config/mcp_config.json` and `~/.gemini/antigravity/mcp_config.json` safely with `.bak` backups ([`src/forge/services/mcp_wiring.py`](src/forge/services/mcp_wiring.py)).
3. **Add `--json` output to `activity` and `drafts`:** Expose structured JSON CLI flags matching `MemoryService` payloads ([`src/forge/cli.py`](src/forge/cli.py)).
4. **Bound stale-check Git subprocess latency:** Add bounded concurrency or scan budgets in `StaleCheckService.check_memory()` for large uncached vaults ([`src/forge/services/staleness.py`](src/forge/services/staleness.py)).

### Roadmap

- **Phase 1 — Local-First Core (Shipped):** SQLite Schema v4, hybrid search, `SecretRedactor`, `forge-vault init`, `[STALE]` tracking, bulk draft review, offline dashboard, cross-platform CI, and PyPI `forge-locker`.
- **Phase 2 — Multi-Developer Validation (Next):** Multi-user dogfooding cohort (`10+` developers), open retrieval benchmarks at `1,000–10,000+` memories, and direct comparisons against open-source MCP peers.
- **Phase 3 — Self-Hosted Team Server (Mid-Term):** Containerized VPC server (PostgreSQL + `pgvector`), shared authenticated MCP endpoint, and passive PR / issue-tracker / postmortem connectors.
- **Phase 4 — CI Architectural Guardrails (Long-Term):** Non-blocking PR checks warning on `[SUPERSEDED]` pattern regressions, RBAC, SSO/SAML, and org DLP policies.

Read [CONTRIBUTING.md](CONTRIBUTING.md) for engineering invariants before opening a pull request, or browse [`good first issue`](https://github.com/kunalmamgai/FORGE/labels/good%20first%20issue).

---

## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
