<div align="center">

# Forge

**Local-first, evidence-anchored engineering memory for AI coding agents over MCP.**

*Git tracks what changed. Forge remembers why—and flags when your context goes stale.*

[![CI](https://github.com/kunalmamgai/FORGE/actions/workflows/ci.yml/badge.svg)](https://github.com/kunalmamgai/FORGE/actions/workflows/ci.yml)
[![PyPI: forge-locker](https://img.shields.io/pypi/v/forge-locker?color=F59E0B)](https://pypi.org/project/forge-locker/)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-38BDF8)
![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-10B981)

[Quickstart](#quickstart) · [Dashboard](#visual-tour) · [How It Works](#architecture) · [CLI & MCP](#cli--mcp-reference) · [Contributing](#contributing)

<br />

<img src="docs/assets/demo.gif" alt="Forge init, stale detection, and localhost dashboard demo" width="820" />

</div>

---

## Quickstart

```bash
pipx install forge-locker   # or: uv tool install forge-locker
cd your-repo && forge-vault init
```

`forge-vault init` wires detected MCP clients (with `.bak` backups), installs a detached Git `post-commit` hook, registers the clone in `~/.forge/repos.json`, imports the last 25 non-noise commits (labeled `0.60x` low weight), and runs a sample search.

Open the offline dashboard:

```bash
forge-vault serve           # http://127.0.0.1:8765/
```

Optional login autostart: `forge-vault autostart install` (Windows hidden Startup `.vbs` or POSIX systemd / LaunchAgent).

<details>
<summary>Manual MCP configuration (Antigravity, Cursor, Claude Code, Claude Desktop)</summary>

Add a `forge` entry to your client's MCP JSON configuration:

- **Antigravity** (`~/.gemini/config/mcp_config.json` or `~/.gemini/antigravity/mcp_config.json`)
- **Cursor** (`~/.cursor/mcp.json`)
- **Claude Code** (`~/.claude.json`)
- **Claude Desktop** (`claude_desktop_config.json`)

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

If `forge-vault` is not on your GUI app's `PATH`, pass the full executable path (e.g. `~/.local/bin/forge-vault` or `C:\Users\<you>\.local\bin\forge-vault.exe`).

</details>

---

## Visual Tour

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/ui-drafts.png" alt="Drafts Queue, Bulk Approve, Possible Duplicate, and Stale Badge" /><br />
      <sub><strong>Tab 1 · Drafts &amp; Memories:</strong> Bulk Approve bar, duplicate detection, and <code>[STALE]</code> warnings</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/assets/ui-activity.png" alt="AI Activity Feed showing MCP, Web, and CLI searches" /><br />
      <sub><strong>Tab 2 · AI Activity Feed:</strong> Recall telemetry by caller (<code>mcp</code>, <code>web</code>, <code>cli</code>) and retrieved pills</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/ui-health.png" alt="Vault Health metrics and Hybrid vs FTS5-Only Eval" /><br />
      <sub><strong>Tab 3 · Vault Health &amp; Eval:</strong> Vector parity (<code>6/6</code>), backups, and Hybrid vs. FTS5-Only eval</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/assets/ui-hooks.png" alt="Git Hook Manager and Entity Hygiene" /><br />
      <sub><strong>Tab 4 · Repos, Hooks &amp; Entities:</strong> Detached Git hook status and duplicate entity merging</sub>
    </td>
  </tr>
</table>

---

## Architecture

```mermaid
flowchart LR
    Git["Git post-commit / backfill"] --> Redact["SecretRedactor.redact()"]
    MCP["MCP propose_memory / CLI add"] --> Redact
    Redact --> Gate{"Human Approval Gate"}
    Gate -->|"status = draft"| Drafts["Drafts Queue + Duplicate Check"]
    Drafts -->|"confirm / bulk approve"| DB["SQLite Schema v4 (forge.db)"]
    Gate -->|"CLI add / git ingest"| DB
    DB --> FTS["memories_fts (FTS5 BM25)"]
    DB --> Vec["memories_vec (sqlite-vec)"]
    Repos["~/.forge/repos.json"] --> Stale["StaleCheckService (2s git / 30s TTL)"]
    FTS --> Rank["Hybrid Ranker (rrf_k=25 + weights)"]
    Vec --> Rank
    Stale --> Rank
    Rank --> Out["MCP Tools / CLI / Dashboard (127.0.0.1:8765)"]
```

### Where Data Lives

| Path | Purpose |
| :--- | :--- |
| `~/.forge/forge.db` | SQLite Schema v4 vault, `memories_fts` FTS5 index, `memories_vec` vectors, and `search_logs` (`-wal`/`-shm` alongside) |
| `~/.forge/repos.json` | Local repository root paths used by `StaleCheckService` (keeps `file:///` paths out of `forge.db`) |
| `~/.forge/config.toml` | Embedding/LLM provider, ranking weights, redaction allowlist, entity aliases, and server port |
| `~/.forge/hook.log` | Detached `post-commit` worker error log, automatically capped at 1 MB |
| `~/forge-backups/` | WAL-safe SQLite snapshots and Markdown exports written by `forge-vault backup` |

> **Offline & Model Download Note:** Default hybrid search downloads `BAAI/bge-small-en-v1.5` (`~130 MB`) once into local cache for offline ONNX inference. Set `FORGE_EMBEDDING_PROVIDER=none` to run 100% air-gapped in FTS5-only mode with zero downloads. See [`PRIVACY.md`](PRIVACY.md) and [`SECURITY.md`](SECURITY.md) for redaction scope and limits.

---

## CLI & MCP Reference

<details>
<summary><strong>CLI Commands (<code>forge-vault</code>)</strong></summary>

| Command | Description |
| :--- | :--- |
| `init` | Configure MCP clients (`.bak` backups), install detached hook, register repo, import commits, run sample search |
| `add` / `show` / `edit` / `delete` | Capture, inspect, `$EDITOR`-edit, or archive/delete engineering memories |
| `link` / `unlink` | Create or remove `supersedes`, `relates_to`, or `caused_by` edges between memories |
| `search` / `ask` | Hybrid FTS5 + `sqlite-vec` search (`--explain`) and optional grounded synthesis |
| `timeline` / `skills` | View chronological project history or technology usage and failure rates |
| `drafts` / `confirm` / `reject` | List, approve, or reject pending AI-proposed drafts with duplicate hints |
| `reindex` / `repair` | Rebuild or repair `memory_embeddings` and `memories_vec` parity (`--dry-run`) |
| `activity` / `stats` / `eval` | Inspect `search_logs` by caller, view vault metrics, or run `eval_questions.json` |
| `backup` / `export` | Create WAL-safe SQLite snapshots + Markdown exports, or export Markdown/JSON |
| `serve` / `mcp` | Start the `127.0.0.1:8765` dashboard or `stdio` MCP server |
| `hook install \| uninstall \| run` | Manage non-blocking `.git/hooks/post-commit` ingestion |
| `entity merge` | Merge duplicate graph entities into a canonical tag |
| `autostart install \| uninstall \| status` | Manage background login startup (`forge-serve.vbs` on Windows / systemd / LaunchAgent) |

</details>

<details>
<summary><strong>MCP Tools (<code>forge-vault mcp</code>)</strong></summary>

| Tool | Access | Description |
| :--- | :--- | :--- |
| `search_memories` | Read-only | Hybrid search restricted to `status="approved"` and `visibility="shareable"`, including `[STALE]` warnings |
| `get_memory` | Read-only | Fetch full reflection, evidence artifacts, entities, and staleness for one shareable memory ID |
| `get_project_timeline` | Read-only | Retrieve chronological approved memories for a project |
| `get_skill_profile` | Read-only | Inspect technology/skill usage counts, failure rates, and evidence |
| `find_related_failures` | Read-only | Retrieve past bugs, failed approaches, and lessons learned for a topic |
| `propose_memory` | Draft-only | Propose a `status="draft"` memory with pre-persistence redaction, `content_hash` dedup, and duplicate hints |

</details>

---

## Honest Comparison & Benchmarks

| Capability | Forge (`forge-locker`) | Native IDE Memory (Cursor / Claude) | Plain-Text / JSONL Local MCP Peers | Cloud Agent Memory (Mem0 / Zep) |
| :--- | :--- | :--- | :--- | :--- |
| **Hybrid Local Search** | SQLite `FTS5` + `sqlite-vec` ONNX | Keyword / prompt rules | Substring or grep-style scan | Hosted vector APIs |
| **Human Approval Gate** | `propose_memory` → `draft` + bulk review | Auto-saved rules | Immediate append | Auto-extracted |
| **Stale File Warnings** | `[STALE]` via `~/.forge/repos.json` | None | None | None |
| **`supersedes` Demotion** | `0.50x` score multiplier, auditable | Manual edits | Manual edits | Rare |
| **Caller Telemetry & Eval** | `search_logs` (`mcp`/`web`/`cli`) + `eval` | None | None | Cloud dashboard |

**Internal Benchmark (`v0.3.0`, `n = 1`, 20-query private dogfooding set):**

| Mode | Hit@1 | Hit@5 | MRR | p50 Latency |
| :--- | :---: | :---: | :---: | :---: |
| **Hybrid (FTS5 + `sqlite-vec`, default)** | **90.0%** (18/20) | **100.0%** | **0.950** | **69.3 ms** |
| FTS5-Only (`FORGE_EMBEDDING_PROVIDER=none`) | 85.0% (17/20) | 100.0% | 0.917 | — |

Run the evaluation harness against your own vault without touching `search_logs`:

```bash
forge-vault eval path/to/eval_questions.json
```

---

## Contributing

### Codebase Map

| Path | Ownership |
| :--- | :--- |
| [`src/forge/cli.py`](src/forge/cli.py) | Typer + Rich CLI commands (`init`, `search`, `serve`, `repair`, `eval`, `autostart`) |
| [`src/forge/retrieval/`](src/forge/retrieval/) | `HybridRetriever` (`rrf_k=25`, cosine floor `0.35`, exact boost `1.5`), `eval.py` |
| [`src/forge/services/`](src/forge/services/) | `MemoryService`, `StaleCheckService`, `RepoRegistry`, `mcp_wiring.py`, `autostart.py` |
| [`src/forge/ingest/`](src/forge/ingest/) | `SecretRedactor`, `git_ingest.py`, detached `hooks.py`, Markdown/JSON import/export |
| [`src/forge/mcp_server/`](src/forge/mcp_server/) | `MCPServer` (`stdio`) read tools and draft-only `propose_memory` |
| [`src/forge/api/`](src/forge/api/) | Loopback FastAPI server (`app.py`) and zero-CDN dashboard (`static/index.html`) |
| [`tests/`](tests/) | 100% offline pytest suite (`FORGE_EMBEDDING_PROVIDER=none` + `DeterministicHashEmbedder`) |

### Local Development Setup

```bash
git clone https://github.com/kunalmamgai/FORGE.git && cd FORGE
pip install -e ".[dev]"
FORGE_EMBEDDING_PROVIDER=none pytest -v
```

- Read [`ARCHITECTURE.md`](ARCHITECTURE.md) for SQLite Schema v4 and ranking invariants.
- Read [`CONTRIBUTING.md`](CONTRIBUTING.md), [`SECURITY.md`](SECURITY.md), [`PRIVACY.md`](PRIVACY.md), and [`llms.txt`](llms.txt).
- Browse [`good first issue`](https://github.com/kunalmamgai/FORGE/labels/good%20first%20issue) · [`CHANGELOG.md`](CHANGELOG.md) · [`LICENSE`](LICENSE) (Apache-2.0).
