# What Forge Is & How It Works

## 1. What Forge Is & Why It Exists

**Forge** (`forge-memory`) is a local-first, privacy-preserving engineering memory system that turns your real development history—commits, pull requests, bug fixes, architecture decisions, learning notes, DSA attempts, and interview reflections—into a single queryable, evidence-linked knowledge graph on your machine. Every memory is stored in SQLite alongside structured context (what happened, the fix, the lesson learned, technologies used, and outcome) and linked directly to verifiable source artifacts such as commit SHAs, PR numbers, file paths, or URLs. When you query Forge from the terminal, the local web dashboard, or an AI assistant over the Model Context Protocol (MCP), answers stay grounded in what you actually built and observed rather than generic advice.

### Why Ordinary Notes & RAG Fall Short

Most personal note apps and generic Retrieval-Augmented Generation (RAG) tools treat engineering work as flat blobs of text. Over time, stale architecture decisions outrank current ones, pasted logs leak API keys, and AI tools answer with plausible guesses detached from real commits.

| Dimension | Ordinary Notes / Cloud RAG | Forge Engineering Evidence Graph |
| :--- | :--- | :--- |
| **Unit of knowledge** | Unstructured text snippets or markdown pages | First-class engineering events (`bug`, `decision`, `commit`, `pr`, `learning`, `dsa_attempt`, `interview_note`, `project_update`) |
| **Provenance** | Hard to trace back to code | Explicitly linked to `Artifact` rows (`commit`, `pull_request`, `issue`, `file`, `repo`, `url`, `note`) |
| **Decision evolution** | Old and new notes collide in search | Directed `MemoryLink` edges (`supersedes`, `relates_to`, `caused_by`) demote outdated decisions and flag `superseded_by` |
| **Privacy & secret safety** | Secrets pasted in logs are stored or sent to cloud APIs | Pre-persistence `SecretRedactor` masks tokens/PII; local SQLite storage; `private` & `sensitive` visibility boundaries |
| **AI assistant integration** | Copy-paste prompts or blind full-history access | Local MCP `stdio` server restricting reads to `approved` + `shareable` memories, plus draft-only `propose_memory` |
| **Model lock-in** | Tied to one cloud LLM or embedding API | Zero-LLM deterministic synthesis by default; pluggable `EmbeddingProvider` and `LLMProvider` adapters; FTS5 fallback |
| **Portability** | Proprietary cloud databases | Single `~/.forge/forge.db` SQLite file with lossless Markdown (YAML frontmatter) and JSON export/import |

### Who Forge Is For & Daily Engineering Scenarios

- **Debugging recurring production issues:** Search past `bug` memories (`forge search` or MCP `find_related_failures`) to recall root causes, exact fixes, and the commit SHA or file where you solved a similar race condition or connection leak months ago.
- **Re-onboarding onto your own older repositories:** Pull up a chronological build log (`forge timeline <project>`) showing key commits, architecture decisions, and which early decisions were later superseded.
- **Interview & system-design preparation grounded in real work:** Capture `dsa_attempt` and `interview_note` entries with difficulty (`1–5`) and lessons, and inspect `forge skills --weak` to spot technologies with high failure ratios, low repetition, or staleness.
- **Giving Claude Desktop or Cursor verified personal context without leaking secrets:** Connect `forge mcp` over `stdio` so your coding assistant cites your actual architecture decisions and bug lessons while keeping `private`, `sensitive`, and unreviewed `draft` records completely hidden.

### High-Level Architecture

```mermaid
flowchart LR
    subgraph Ingest["Ingestion Sources"]
        CLI["CLI / $EDITOR\n(forge add, edit)"]
        GIT["Git History & Hook\n(forge add --from-git / post-commit)"]
        MD["Markdown Files\n(forge add --from-md)"]
        APIW["Local REST API / Web UI\n(POST/PUT /memories)"]
        MCPP["AI Client MCP\n(propose_memory -> draft)"]
    end

    RED["SecretRedactor\n(Regex + Entropy Masking)"]

    subgraph Store["Local Storage (~/.forge/forge.db)"]
        SQL["SQLite Relational Graph\nmemories, artifacts, entities,\nmemory_links, reviews"]
        FTS["FTS5 Virtual Table\nmemories_fts (porter unicode61)"]
        VEC["Vector Indexes\nsqlite-vec (memories_vec) +\nmemory_embeddings (float32 BLOBs)"]
    end

    subgraph Core["Retrieval & Synthesis"]
        RET["HybridRetriever\nFTS5 + Vector + RRF +\nRecency + Importance - Supersedes"]
        PROV["Pluggable Providers\nEmbeddings: fastembed | ollama | openai |\nsentence-transformers | none\nLLM: none | ollama | openai | anthropic | gemini"]
    end

    subgraph Surfaces["Query & Review Interfaces"]
        CLIO["CLI\n(search, ask, timeline, skills, show)"]
        WEB["Localhost Dashboard & API\n(http://127.0.0.1:8765/)"]
        MCPR["MCP stdio Server\n(5 read tools + propose_memory)"]
    end

    CLI & GIT & MD & APIW & MCPP --> RED --> SQL
    SQL -->|approved only| FTS
    SQL -->|approved only| VEC
    FTS & VEC & SQL --> RET
    PROV --> RET
    PROV --> CLIO & WEB
    RET --> CLIO & WEB & MCPR
```

---

## 2. How Forge Works Under the Hood

### The Evidence Graph Model

Forge models engineering knowledge as a relational graph inside SQLite (`src/forge/db/models.py`):

#### `Memory` (Core Event Node)
Each memory gets a 12-character hex ID (e.g., `a1b2c3d4e5f6`) and stores both narrative text and queryable structure:

- **Classification & Scope:** `type` (`commit`, `pr`, `bug`, `decision`, `learning`, `dsa_attempt`, `interview_note`, `project_update`), `project`, `source_type` (`cli`, `git`, `github`, `markdown`, `browser`, `mobile`, `mcp`), `source_uri`, and `tags` (stored as `tags_json`).
- **Structured Engineering Context:** `title`, `summary`, `what_happened`, `fix`, `lesson`, `raw_content`, `outcome` (`solved`, `ongoing`, `failed`, `abandoned`, `learned`, `unknown`), and `difficulty` (`1` to `5`).
- **Ranking & Lifecycle Metadata:** `occurred_at`, `created_at`, `updated_at`, `confidence` (`0.0–1.0`, default `1.0`), `importance` (`0.0–1.0`, default `0.5`; git ingest sets `0.6` for bugs/decisions and `0.45` for regular commits), `status` (`draft`, `approved`, `archived`), `visibility` (`shareable`, `private`, `sensitive`), `deleted_at`, `content_hash` (SHA-256 deduplication key), and `embedding_id`.

#### `Artifact` & `MemoryArtifact` (Verifiable Citations)
Evidence references passed via `--evidence`, YAML frontmatter `evidence`, or `git` commits become deduplicated `Artifact` rows linked via `memory_artifacts` (roles: `evidence`, `source`, `repo`, `modified_file`).

Supported `ArtifactKind` types and `parse_evidence_spec` formats:

| Input Format | Stored `kind` | Parsed Fields |
| :--- | :--- | :--- |
| `commit:3f8a2c1` or `sha:3f8a2c1` | `commit` | `sha`, `external_id` (7-char prefix), `repo` (default project) |
| `commit:my-repo@3f8a2c1` | `commit` | `repo="my-repo"`, `sha="3f8a2c1"`, `external_id="3f8a2c1"` |
| `pr:#42` or `pull_request:42` | `pull_request` | `external_id="#42"`, `repo` (default project) |
| `issue:17` or `issue:#17` | `issue` | `external_id="#17"`, `repo` (default project) |
| `file:src/api/auth.py` | `file` | `external_id`, `uri`, `repo` (default project) |
| `repo:forge-core` | `repo` | `repo`, `external_id` |
| `note:2026-11-18` or plain string | `note` | `external_id` |
| `url:https://...` or bare `https://...` | `url` | `uri` |
| `https://github.com/<owner>/<repo>/pull/<n>` | `pull_request` | `repo`, `external_id="#<n>"`, `uri` |
| `https://github.com/<owner>/<repo>/issues/<n>` | `issue` | `repo`, `external_id="#<n>"`, `uri` |
| `https://github.com/<owner>/<repo>/commit/<sha>` | `commit` | `repo`, `sha`, `external_id`, `uri` |

#### `Entity` & `MemoryEntity` (Projects, Technologies & Skills)
Forge builds a normalized entity graph keyed uniquely by `(kind, canonical_name)` (`person`, `project`, `technology`, `skill`, `concept`, `company`, `interview_question`) with typed edges in `memory_entities`:
- Setting `--project foo` links `(Memory) -[contributed_to]-> (Entity: project "foo")`.
- Passing `--tech` links `(Memory) -[fixed]-> (Entity: technology)` when `type == "bug"`, or `-[used]->` for other types. Git ingest infers technologies automatically from changed file extensions and manifests (e.g., `.py`, `.ts`, `.rs`, `.go`, `Dockerfile`, `pyproject.toml`, `package.json`, `Cargo.toml`, `go.mod`).
- Each edge tracks `status` (`proposed`, `confirmed`, `rejected`) and `source` (`manual`, `git`, `mcp`, `llm`). Only `confirmed` entity edges are indexed into FTS5 and counted by `forge skills` / `get_skill_profile`.

#### `MemoryLink` (Directed Knowledge Evolution)
Memories can be linked directly (`forge link <source_id> <target_id> --type <link_type>`) using three link types:
- `supersedes`: Indicates `source_id` (newer memory) replaces `target_id` (older memory). Forge runs a breadth-first search (BFS) over existing `supersedes` edges and rejects any link that would introduce a transitive cycle (e.g., `A -> B -> C -> A`).
- `relates_to`: Associative connection between related memories.
- `caused_by`: Links an incident or regression to the change or issue that triggered it.

Active incoming `supersedes` edges populate `superseded_by` in `forge show`, `forge search`, `forge ask`, `forge timeline`, HTTP JSON responses, and MCP responses, and apply a ranking penalty during search.

#### Visibility & Access Matrix

| Surface | Allowed `status` | `shareable` | `private` | `sensitive` |
| :--- | :--- | :---: | :---: | :---: |
| **`forge search`** | `approved` | Yes | Yes | Opt-in (`--include-sensitive`) |
| **`forge ask` (no-LLM or Ollama)** | `approved` | Yes | Yes (unless `--no-private`) | No |
| **`forge ask` (Cloud LLM)** | `approved` | Yes | **Never** | **Never** |
| **`forge timeline` / `forge skills`** | `approved` | Yes | Yes | No |
| **`forge export` / `GET /export`** | `approved` (+ `--include-drafts` CLI) | Yes | Opt-in (`--include-private`) | CLI opt-in (`--include-sensitive`) |
| **Dashboard `/search` & `/ask`** | `approved` | Yes | Yes (toggleable on Search) | No |
| **MCP Read Tools (all 5)** | `approved` only | Yes | **Never** | **Never** |

> **Security:** `forge show <id>`, `forge edit <id>`, `GET /memories/<id>`, and `PUT /memories/<id>` can inspect or edit both `approved` and `draft` memories locally so you can review a draft before running `forge confirm <id>`. Soft-deleted memories (`deleted_at IS NOT NULL`) are hidden from all standard reads and queries.

---

### Privacy & Human-in-the-Loop Safety Model

Forge enforces privacy and human review before data is written, indexed, or exposed to AI tools:

```mermaid
stateDiagram-v2
    [*] --> Redacting: Input from CLI, Git, Markdown, REST, or MCP

    state Redacting {
        [*] --> SecretRedactor
        SecretRedactor: Masks keys, tokens, DB credentials, auth headers, RFC1918 URLs, and PII
    }

    Redacting --> Draft: MCP propose_memory sets status=draft and entity=proposed
    Redacting --> Approved: CLI, Git, Markdown, or REST POST sets status=approved

    Draft --> Approved: forge confirm ID or Dashboard Confirm (indexed in FTS5 + vector)
    Draft --> Archived: forge reject ID (remains unindexed)

    Approved --> Archived: forge delete ID (sets deleted_at + archives, de-indexes FTS5/vec)
    Draft --> Archived: forge delete ID

    Approved --> Deleted: forge delete ID --hard (row deleted + ON DELETE CASCADE)
    Archived --> Deleted: forge delete ID --hard

    note right of Draft
        Invisible to search, timeline,
        skills, and all 5 MCP read tools.
        Not present in memories_fts or memories_vec.
    end note

    note right of Approved
        Searchable locally.
        MCP read tools filter strictly
        to visibility == "shareable".
    end note
```

#### 1. Pre-Persistence Secret & PII Redaction (`SecretRedactor`)
Before writing text fields (`title`, `raw_content`, `summary`, `what_happened`, `fix`, `lesson`—and commit `subject`/`body` during git ingest) to SQLite, `SecretRedactor` applies deterministic regex rules and Shannon entropy scanning (`>= 4.2` bits/char across mixed upper/lower/digit strings >=32 chars):

- **Redacted automatically:** PEM private keys (`[REDACTED:PRIVATE_KEY]`), `sk-` API keys (`[REDACTED:API_KEY]`), GitHub tokens `gh[pousr]_` / `github_pat_` (`[REDACTED:GITHUB_TOKEN]`), AWS `AKIA`/`ASIA` keys (`[REDACTED:AWS_ACCESS_KEY]`), Google `AIza` keys (`[REDACTED:GOOGLE_API_KEY]`), Slack `xox*` tokens (`[REDACTED:SLACK_TOKEN]`), PyPI `pypi-` tokens (`[REDACTED:PYPI_TOKEN]`), JWTs (`[REDACTED:JWT]`), `user:pass@` inside connection URIs while keeping scheme & host (`scheme://[REDACTED:CREDENTIALS]@host`), `Authorization`/`x-api-key` headers (`[REDACTED:AUTH_TOKEN]`), RFC1918 private IPs `10.*` / `192.168.*` / `172.16-31.*` (`[REDACTED:PRIVATE_URL]`), emails (`[REDACTED:EMAIL]`), phone numbers (`[REDACTED:PHONE]`), secret key/value assignments (`password=...`, `api_key=...`), and high-entropy secrets (`[REDACTED:SECRET]`).
- **Preserved intentionally:** Pure hexadecimal git commit SHAs (7–64 hex chars), `http://localhost` / `http://127.0.0.1` URLs, `*@users.noreply.github.com` addresses, placeholder values (e.g., `<token>`, `changeme`, `[REDACTED:*]`), and strings configured in `redaction.allowlist`.

#### 2. Draft Isolation & Content-Hash Deduplication
When an AI assistant calls `propose_memory` over MCP:
1. All text passes through `SecretRedactor` before persistence.
2. Forge computes a normalized SHA-256 `content_hash` over `(project, normalized_text)`. If an active (`status != "archived"`, `deleted_at IS NULL`) draft or approved memory matches, Forge returns the existing `memory_id` and `status` (`deduplicated: true`) instead of creating duplicate drafts.
3. New MCP proposals are forced to `status = "draft"`, `source_type = "mcp"`, `visibility = "shareable"`, and `entity_status = "proposed"`.
4. Drafts are **never inserted into `memories_fts` or `memories_vec`** (even after `forge edit`), making them completely invisible to `forge search`, `forge ask`, `forge timeline`, and all 5 MCP read tools until you run `forge confirm <id>` or click **Confirm** in the dashboard.

#### 3. Local-First & Opt-In Cloud AI Gate
- By default, `llm.provider = "none"`: `forge ask` and `POST /ask` perform **deterministic evidence synthesis** (structuring relevant memories, recorded lessons, previous fixes, and artifact citations with zero external network calls).
- If `llm.provider` is set to `openai`, `anthropic`, or `gemini`, Forge **refuses** requests (`PermissionError` / HTTP `403`) unless `llm.allow_cloud_llm = true` (or `FORGE_ALLOW_CLOUD_LLM=1`).
- Even when cloud consent is enabled, `MemoryService.ask()` restricts retrieval strictly to `visibility == "shareable"`, guaranteeing `private` and `sensitive` records never leave your machine in cloud prompts.

---

### Hybrid Retrieval Pipeline

When you run `forge search`, `forge ask`, or MCP `search_memories`, `HybridRetriever` executes a multi-stage pipeline (`src/forge/retrieval/search.py`):

1. **Metadata & Privacy Pre-Filtering:** Loads active (`deleted_at IS NULL`) rows matching `statuses`, `visibilities`, optional `project`, `type`, `outcome`, `--since`/`--until` time bounds, and `--tech` (matching confirmed entity links, tags, or normalized text).
   - **Time filter syntax:** Supports ISO dates (`2026-11-18`), full ISO datetimes, or relative durations (`min`, `h`, `d`, `w`, `m`/`mo` as 30-day months, `y` as 365-day years, e.g., `24h`, `7d`, `30d`, `6m`, `1y`). Date-only `--until` filters automatically expand to `23:59:59.999999 UTC`.
2. **FTS5 Keyword Search (`mode` = `hybrid` or `fts`):** Converts the query into a safe `OR` prefix `MATCH` expression against `memories_fts` (`porter unicode61` tokenizer) weighted with SQLite BM25 column weights:
   `title (3.0)`, `project (2.0)`, `summary (2.0)`, `body (1.0)`, `lesson (2.0)`, `tags (2.0)`, `entities (1.5)`, `artifacts (1.5)`. Candidate pool size is `max(limit * 6, 40)`.
3. **Vector Semantic Search (`mode` = `hybrid` or `vector`):** Embeds the query using the active `EmbeddingProvider`. When `sqlite-vec` is loaded and `active_vector_dim` / `active_embedding_model` match, queries `memories_vec` using cosine distance (`distance <= 0.92`). Otherwise, computes cosine similarity directly via NumPy against stored `memory_embeddings` rows (`cosine >= 0.08`).
4. **Exact Substring Fallback:** If both FTS5 and vector search return zero candidates (for instance, non-alphanumeric symbols), Forge falls back to case-insensitive substring matching over `title`, `normalized_text`, and `lesson` (fixed score `0.25`).
5. **RRF + Metadata Scoring + `supersedes` Demotion:** Candidates receive Reciprocal Rank Fusion scores (`k = 60` default) combined with exponential recency decay (90-day half-life) and `importance * confidence`:

   $$\text{fts\_score} = \frac{k + 1}{k + \text{fts\_rank}}, \quad \text{vec\_score} = \frac{k + 1}{k + \text{vec\_rank}}$$

   $$\text{recency\_score} = e^{-\ln(2) \cdot \frac{\text{age\_days}}{\text{half\_life}}}, \quad \text{importance\_score} = \text{clamp}(\text{importance} \cdot \text{confidence}, 0, 1)$$

   $$\text{final\_score} = \left(w_{\text{fts}}\cdot\text{fts\_score} + w_{\text{vec}}\cdot\text{vec\_score} + w_{\text{rec}}\cdot\text{recency\_score} + w_{\text{imp}}\cdot\text{importance\_score}\right) \times \text{superseded\_penalty}$$

   If an active (`status="approved"`, `deleted_at IS NULL`) memory links to the result via `supersedes`, `superseded_penalty` defaults to `0.5` (`retrieval.superseded_multiplier`), pushing newer decisions above older ones.
6. **Optional Second-Stage Reranking & Score Transparency:** If a non-`none` `RerankerProvider` is wired in, it reranks the top slice (`max(limit * 2, 10)`). Passing `--explain` to `forge search` (or checking `breakdown` in `--json` and `GET /search`) prints every term (`fts`, `vec`, `rec`, `imp`, `sup`) alongside `superseded_by` IDs.

---

**Next:** [Quickstart, Installation & Configuration Reference ->](./02-quickstart-and-config.md)
