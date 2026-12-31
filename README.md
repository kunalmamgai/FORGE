# Forge

[![CI](https://github.com/kunalmamgai/FORGE/actions/workflows/ci.yml/badge.svg)](https://github.com/kunalmamgai/FORGE/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-38BDF8)
![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-10B981)
[![PyPI: forge-locker](https://img.shields.io/pypi/v/forge-locker?color=F59E0B)](https://pypi.org/project/forge-locker/)

**Local-first, evidence-anchored engineering memory for AI coding agents over MCP — with human approval, stale-file warnings, and a zero-CLI localhost dashboard.**

![Forge init, stale detection, and localhost dashboard demo](docs/assets/demo.gif)

---

## Quickstart (First Minute)

```bash
pipx install forge-locker   # or: uv tool install forge-locker
cd your-repo && forge-vault init
```

Running `forge-vault init` immediately:
1. **Wires installed MCP clients** (Antigravity, Cursor, Claude Code) safely after creating timestamped `.bak` backups.
2. **Installs a detached Git `post-commit` hook**, registers the repo path in `~/.forge/repos.json`, and imports the last 25 non-noise commits explicitly labeled as low-weight auto-imports (`0.60x`).
3. **Runs a live sample search** on your newly indexed repository so you see relevant context right away.

Then open the local dashboard:

```bash
forge-vault serve          # open http://127.0.0.1:8765/
```

Optional background startup at login: `forge-vault autostart install` (Windows hidden Startup `.vbs` or POSIX systemd/LaunchAgent).

---

## How Forge Differs

| Capability | Forge (`forge-vault`) | Native IDE Memory (Cursor / Claude Code) | Cloud Agent Memory (Mem0 / Zep) | Static Docs / ADRs |
| :--- | :--- | :--- | :--- | :--- |
| **Local-first / Offline** | Full SQLite + FTS5 + local ONNX/sqlite-vec | IDE-coupled, varies by vendor | Hosted cloud APIs by default | Local files |
| **Git & File Provenance** | Linked commit SHAs, file paths, PR refs | Unanchored prose notes | Mostly chat turns | Manual links only |
| **Stale File Warnings** | `[STALE]` flagged when linked files change/delete | None | None | Manual review only |
| **`supersedes` Demotion** | Old decisions stay auditable at `0.50x` score | Manual deletion/overwrite | Rarely structured | Manual deprecation banners |
| **Cross-IDE MCP** | One vault shared across Antigravity, Cursor, Claude | Siloed per IDE | Cloud sync required | Read via context paste |
| **Human Approval Gate** | AI writes only `draft`; human curates before MCP read | Auto-saved or prompt rules | Auto-extracted | PR review |

---

## Key Features

- **Calibrated Hybrid Retrieval:** Combines SQLite `FTS5` BM25 and local `sqlite-vec` cosine search (`BAAI/bge-small-en-v1.5`) using `rrf_k = 25`, exact commit SHA/filename boosts, and calibrated type weights (`decision: 1.15x`, `bug: 1.15x`, `learning: 1.12x`, `commit: 0.60x`).
- **Stale Artifact Detection (`[STALE]`):** Resolves `file:` artifacts against local clones in `~/.forge/repos.json` (`2s` git timeout, `30s` TTL cache) so deleted or recently modified files surface amber `[STALE]` warnings in CLI search, MCP responses, and the dashboard—or can be marked **Still Valid**.
- **Bulk Draft Review & Near-Duplicate Flagging:** Pending drafts proposed by AI agents via `propose_memory` are checked against approved memories using vector similarity (`>= 0.88`), title token overlap (`>= 0.75`), and shared commit SHAs, then approved or rejected in batch on Tab 1.
- **Zero-CLI Localhost Dashboard & Recall Telemetry:** Four offline dark-theme tabs (`Drafts & Memories`, `AI Activity Feed`, `Vault Health & Eval`, `Repos, Hooks & Entities`) let you curate drafts, inspect every MCP/Web/CLI query (`search_logs`), run backups/index repairs/evals, and merge duplicate entity tags.
- **`supersedes` Retirement:** Link a newer architectural decision as `supersedes` an older record so retired stacks stay traceable while ranking behind current decisions (`0.50x`).

---

## Verified Retrieval Baseline (`v0.3.0`)

Measured on an `n = 1` internal 20-query dogfooding benchmark (`eval_questions.json`) spanning exact SHAs/filenames, bug fixes, architectural decisions, operational pipelines, and superseded-stack queries:

| Mode | Hit@1 | Hit@5 | MRR | p50 Latency |
| :--- | :---: | :---: | :---: | :---: |
| **Hybrid (FTS5 + `sqlite-vec`, default)** | **90.0%** | **100.0%** | **0.950** | **69.3 ms** |
| FTS5-Only (`FORGE_EMBEDDING_PROVIDER=none`) | 85.0% | 100.0% | 0.917 | — |

Run your own private benchmark directly on your vault (never pollutes `search_logs`):

```bash
forge-vault eval path/to/eval_questions.json
```

---

## Privacy, Storage & Trust Model

- **Where your data lives:** `~/.forge/forge.db` (vault, FTS5, vectors, search activity), `~/.forge/repos.json` (local clone paths for stale checks), `~/.forge/config.toml`, `~/.forge/hook.log` (1 MB cap), and `~/forge-backups/` (WAL-safe SQLite snapshots + Markdown exports).
- **One-time model download vs. 100% air-gapped mode:** Default hybrid embeddings download `BAAI/bge-small-en-v1.5` (`~130 MB`) once into local cache for offline ONNX inference; set `FORGE_EMBEDDING_PROVIDER=none` to run strictly offline with zero downloads in FTS5 mode.
- **Local security boundaries:** Binds strictly to `127.0.0.1` (no wildcard CORS), enforces loopback `Origin`/`Referer` + `application/json` checks on all dashboard mutations, sanitizes remote git URLs (blocking `file:///` leaks), and restricts MCP reads to `status="approved"` and `visibility="shareable"`.
- **Honest redaction caveat:** Deterministic `SecretRedactor` masks common keys, JWTs, PEM blocks, credentials, and high-entropy tokens before persistence, **but regex/entropy checks can miss custom, unstructured, or novel secrets**—treat `~/.forge/forge.db` as sensitive local data.

See [`PRIVACY.md`](PRIVACY.md) for the complete trust specification.

---

## Documentation & Community

- [`docs/01-overview-and-concepts.md`](docs/01-overview-and-concepts.md) — Core concepts, memory types, visibility, and provenance
- [`docs/02-quickstart-and-config.md`](docs/02-quickstart-and-config.md) — Installation, configuration, and embedding/LLM options
- [`docs/03-workflows-cli-and-hooks.md`](docs/03-workflows-cli-and-hooks.md) — CLI workflows, detached git hooks, backups, and index repair
- [`docs/04-mcp-and-api-reference.md`](docs/04-mcp-and-api-reference.md) — MCP tools, HTTP dashboard endpoints, and schemas
- [`docs/05-architecture-and-extending.md`](docs/05-architecture-and-extending.md) — Storage internals, ranking math, and extension points
- [`docs/06-troubleshooting.md`](docs/06-troubleshooting.md) — Diagnostics, FTS5/vector repair, and Windows troubleshooting
- [`CHANGELOG.md`](CHANGELOG.md) · [`CONTRIBUTING.md`](CONTRIBUTING.md) · [`LICENSE`](LICENSE) (Apache-2.0)
