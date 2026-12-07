# Quickstart, Installation & Configuration Reference

This guide walks through installing Forge from scratch, initializing your local store, and configuring embedding providers, LLMs, ranking weights, redaction allowlists, and git filters across Windows, macOS, and Linux.

---

## 1. Prerequisites

- **Python 3.11+** (`requires-python = ">=3.11"`)
- **Git** installed and available on `PATH` (for `--from-git` ingestion and `forge hook install`; on Windows, **Git for Windows / Git Bash** executes `post-commit` hooks).
- Optional: **Ollama** running locally (`http://127.0.0.1:11434`) if you prefer Ollama for local embeddings or local LLM synthesis instead of the default `fastembed` / `none` setup.

---

## 2. Installation & Initialization

Run the commands matching your platform from the root of the Forge repository:

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# Verify CLI works and initialize ~/.forge/forge.db and ~/.forge/config.toml
forge init
```

> **Note:** If PowerShell blocks script execution (`Activate.ps1`), either run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` or invoke executables directly without activating: `.\.venv\Scripts\forge.exe init`.

### macOS & Linux (bash / zsh)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Initialize ~/.forge/forge.db and ~/.forge/config.toml
forge init
```

### Optional Extras

If you want to use HuggingFace `sentence-transformers` for embeddings instead of `fastembed`:

```bash
pip install -e ".[sentence-transformers]"
```

### What `forge init` Creates

By default (`FORGE_HOME` not set), `forge init` creates:
- `~/.forge/forge.db`: SQLite database configured with `WAL` journal mode, `PRAGMA foreign_keys = ON`, `memories_fts` (`FTS5`), relational graph tables (`memories`, `artifacts`, `entities`, `memory_links`, `memory_embeddings`, `reviews`, `search_logs`, `forge_meta`), and `sqlite-vec` readiness.
- `~/.forge/config.toml`: Default TOML configuration file (never overwritten unless you pass `forge init --force-config`).

`forge init` prints a status panel confirming your database path, config path, `sqlite-vec` status (`enabled` or `unavailable (fallback mode)`), active embedding provider/model, and LLM mode.

> **Note on Multiple Vaults / Custom Paths:** Pass global flags **before** any subcommand—`forge --home /path/to/vault --db /path/to/custom.db <command>`—or set `FORGE_HOME` and `FORGE_DB` in your shell.

---

## 3. Configuration Reference (`config.toml` & `FORGE_*`)

Every default in `~/.forge/config.toml` maps directly to `ForgeConfig` in `src/forge/config.py`:

```toml
# Optional override if not using <home_dir>/forge.db:
# db_path = "~/.forge/forge.db"

[embedding]
provider = "fastembed"                 # "fastembed" | "ollama" | "openai" | "sentence-transformers" | "none"
model = "BAAI/bge-small-en-v1.5"       # Must match the selected provider!
version = "v1"
chunking_strategy = "whole_memory_v1"
ollama_base_url = "http://127.0.0.1:11434"
openai_base_url = "https://api.openai.com/v1"
openai_api_key_env = "OPENAI_API_KEY"
fallback_to_fts_on_error = true

[llm]
provider = "none"                      # "none" | "ollama" | "openai" | "anthropic" | "gemini"
model = "llama3.1"                     # Update when changing provider
extraction_prompt_version = "extract_v1"
allow_cloud_llm = false                # Must be true to call openai/anthropic/gemini
ollama_base_url = "http://127.0.0.1:11434"
ollama_think = false                   # Disable slow hidden thinking on reasoning models (e.g. qwen3.5); auto-falls back on older models
openai_base_url = "https://api.openai.com/v1"
api_key_env = ""                       # Empty -> OPENAI_API_KEY | ANTHROPIC_API_KEY | GEMINI_API_KEY

[retrieval]
rrf_k = 60
fts_weight = 1.0
vector_weight = 1.0
recency_weight = 0.25
recency_half_life_days = 90.0
importance_weight = 0.15
superseded_multiplier = 0.5

[retrieval.type_multipliers]
decision = 1.25
bug = 1.2
learning = 1.1
note = 1.0
commit = 0.6

[redaction]
enabled = true
allowlist = []                         # Exact token strings preserved by SecretRedactor

[entities]
aliases = {}                           # Custom case-insensitive alias overrides e.g. { k8s = "Kubernetes" }

[git]
skip_merge_commits = true
default_limit = 50
noise_patterns = [
    "^wip\\b",
    "^fixup!",
    "^squash!",
    "^typo\\b",
    "^lint\\b",
    "^format\\b",
    "^fmt\\b",
    "^chore(?:\\([^)]+\\))?:\\s*(?:bump|format|lint|whitespace)\\b",
    "^merge\\s+(?:branch|pull request|remote-tracking)\\b",
]

[server]
host = "127.0.0.1"                     # Loopback enforced unless FORGE_ALLOW_NON_LOCALHOST=1
port = 8765
```

### Environment Variable Overrides

Environment variables override values loaded from `config.toml` at runtime:

| Variable | Overrides | Notes / Expected Values |
| :--- | :--- | :--- |
| `FORGE_HOME` | Vault directory (`~/.forge`) | Base directory containing `config.toml` and `forge.db` |
| `FORGE_DB` | `db_path` | Explicit path to SQLite file |
| `FORGE_EMBEDDING_PROVIDER` | `embedding.provider` | `fastembed`, `ollama`, `openai`, `sentence-transformers`, or `none` |
| `FORGE_EMBEDDING_MODEL` | `embedding.model` | Model identifier for the active embedding provider |
| `FORGE_LLM_PROVIDER` | `llm.provider` | `none`, `ollama`, `openai`, `anthropic`, or `gemini` |
| `FORGE_LLM_MODEL` | `llm.model` | Model identifier for the active LLM provider |
| `FORGE_ALLOW_CLOUD_LLM` | `llm.allow_cloud_llm` | Set to `"1"` to permit cloud LLM calls |
| `FORGE_HOST` | `server.host` | Loopback address (`127.0.0.1`, `localhost`, `::1`) |
| `FORGE_PORT` | `server.port` | Integer port (default `8765`) |
| `FORGE_ALLOW_NON_LOCALHOST` | Server bind guard | Set to `"1"` to permit non-loopback `--host` / `FORGE_HOST` values |

API credentials read by cloud providers:
- `OPENAI_API_KEY` (or custom var set in `embedding.openai_api_key_env` / `llm.api_key_env`)
- `ANTHROPIC_API_KEY` (or custom var in `llm.api_key_env`)
- `GEMINI_API_KEY` (or custom var in `llm.api_key_env`)

---

## 4. Choosing an Embedding Provider

> **Important:** When changing `[embedding].provider` in `config.toml`, **also update `[embedding].model`** to a model supported by that provider (otherwise `build_embedding_provider` still passes the default `"BAAI/bge-small-en-v1.5"`). Whenever you switch embedding models or providers on an existing database, run `forge reindex` so `memories_vec` is rebuilt for the new vector dimension.

| Provider | Network Needed? | Recommended `model` Example | Setup Notes |
| :--- | :--- | :--- | :--- |
| **`fastembed`** (default) | First download only | `"BAAI/bge-small-en-v1.5"` | Local ONNX runtime; model downloads lazily on first embed/search and caches locally. |
| **`ollama`** | Local daemon | `"nomic-embed-text"` | Requires `ollama pull nomic-embed-text` and Ollama serving at `http://127.0.0.1:11434`. |
| **`sentence-transformers`** | First download only | `"all-MiniLM-L6-v2"` | Requires optional extra `pip install -e ".[sentence-transformers]"`. |
| **`openai`** | Cloud API | `"text-embedding-3-small"` | Requires `OPENAI_API_KEY` (or `openai_api_key_env`); supports OpenAI-compatible `openai_base_url`. |
| **`none`** | **100% offline** | `"none"` (ignored) | Pure FTS5 BM25 + recency + importance search; ideal for air-gapped environments or CI. |

Example **offline FTS5-only** configuration (`config.toml`):

```toml
[embedding]
provider = "none"
```

Example **local Ollama embeddings** configuration:

```toml
[embedding]
provider = "ollama"
model = "nomic-embed-text"
ollama_base_url = "http://127.0.0.1:11434"
```

---

## 5. Choosing an LLM Provider (`forge ask` / `POST /ask`)

By default, `llm.provider = "none"`. Forge operates completely locally using deterministic evidence synthesis (`Mode: no-llm`), listing matching memories, recorded lessons, previous fixes, and artifact citations.

### Option A: Local Synthesis with Ollama (Private + Offline)

1. Pull a model and ensure Ollama is running (for example `ollama pull qwen3.5:4b` or `ollama pull llama3.1`).
2. Update `~/.forge/config.toml`:

```toml
[llm]
provider = "ollama"
model = "qwen3.5:4b"
ollama_base_url = "http://127.0.0.1:11434"
ollama_think = false
```

`ollama_think = false` (the default) keeps reasoning models such as `qwen3.5:4b` fast on CPU/local GPUs by disabling long hidden reasoning traces, while automatically retrying without `think` on non-thinking models (`llama3.1`). Because `OllamaLLMProvider.is_cloud` is `False`, local `shareable` and `private` memories can both be used in `forge ask` without sending anything off your machine.

### Option B: Opt-In Cloud LLM (`openai`, `anthropic`, `gemini`)

> **Security:** Cloud LLM calls are blocked (`PermissionError` / HTTP `403`) until you explicitly set `allow_cloud_llm = true` (or `FORGE_ALLOW_CLOUD_LLM=1`). When a cloud LLM is active, Forge **automatically excludes `private` and `sensitive` memories**, sending only `shareable` records.

Set both `[llm]` fields in `~/.forge/config.toml` and export your API key:

```toml
# Example: Anthropic
[llm]
provider = "anthropic"
model = "claude-3-5-haiku-latest"
allow_cloud_llm = true
```

Other tested cloud combinations:
- **OpenAI:** `provider = "openai"`, `model = "gpt-4o-mini"` (expects `OPENAI_API_KEY`; override base URL via `openai_base_url`).
- **Google Gemini:** `provider = "gemini"`, `model = "gemini-2.5-flash"` (expects `GEMINI_API_KEY`).

Export keys per platform:

**PowerShell:**
```powershell
$env:ANTHROPIC_API_KEY = "sk-ant-..."
forge ask "What caused our WebSocket reconnect storms?"
```

**macOS / Linux:**
```bash
export ANTHROPIC_API_KEY="sk-ant-..."
forge ask "What caused our WebSocket reconnect storms?"
```

---

## 6. Tuning Retrieval, Redaction, Git Noise & Server Settings

- **Retrieval weights (`[retrieval]`):** Increase `fts_weight` (`1.0`) to favor exact symbols/commit SHAs, increase `vector_weight` (`1.0`) for conceptual similarity, lower `recency_half_life_days` (`90.0`) to bias toward recent work, or tune `superseded_multiplier` (`0.5`; lower values push superseded decisions further down).
- **Redaction allowlist (`[redaction]`):** If a non-secret constant (such as a public test fixture identifier or internal non-secret prefix) gets masked, add the exact string to `allowlist = ["your-safe-token"]` in `config.toml`.
- **Git noise filters (`[git]`):** Add case-insensitive regex strings to `noise_patterns` to skip repetitive commit prefixes during `forge add --from-git` (subjects shorter than 4 characters are also skipped unless `--all` is passed).
- **Loopback server (`[server]`):** Keep `host = "127.0.0.1"` (allowed loopback values: `"127.0.0.1"`, `"localhost"`, `"::1"`). `ServerConfig` rejects non-loopback hosts unless `FORGE_ALLOW_NON_LOCALHOST=1` is explicitly exported.

---

**Next:** [Day-to-Day Capture Workflows, CLI & Git Hooks ->](./03-workflows-cli-and-hooks.md)
