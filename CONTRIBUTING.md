# Contributing to Forge (`forge-vault`)

Thanks for helping improve Forge! Everything in Forge is built around keeping developer memory fast, local-first, verifiable, and safe on both Windows and POSIX systems.

---

## Local Development Setup

Python **3.11+** is required.

```bash
git clone https://github.com/kunalmamgai/FORGE.git
cd FORGE
python -m venv .venv
```

Activate and install in editable mode with dev dependencies:

- **Windows (PowerShell):**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  pip install -e ".[dev]"
  ```
- **macOS / Linux:**
  ```bash
  source .venv/bin/activate
  pip install -e ".[dev]"
  ```

Verify your environment (all checks run 100% offline):

```bash
ruff check src tests
pytest -v
```

---

## Core Engineering Invariants

Please keep these invariants intact in all pull requests:

1. **Offline tests only:** `pytest` must never trigger HuggingFace or network model downloads. Use `DeterministicHashEmbedder` (`tests/conftest.py`) or `embedding.provider = "none"`.
2. **Python 3.11 syntax & lint cleanliness:** Target Python 3.11 (for example, never put backslashes inside f-string `{...}` expressions) and pass `ruff check src tests` cleanly.
3. **SQLite foreign keys & transactions:** Keep `PRAGMA foreign_keys = ON` on every connection, `expire_on_commit=False` on ORM sessions, and never open `raw_connection()` (`memories_fts`, `memories_vec`, `forge_meta`) writes inside an open SQLAlchemy write transaction. Commit ORM first to avoid lock errors.
4. **Additive, idempotent migrations:** All schema updates go in `DatabaseManager._run_migrations()` gated by `PRAGMA table_info(...)` / existence checks so repeated startups never lose user data.
5. **`vec0` vector writes:** Use explicit `DELETE` + `INSERT` by `memory_id` when updating `memories_vec`, and never index `status="draft"` or `deleted_at IS NOT NULL` rows.
6. **Privacy & localhost security:** Run `SecretRedactor.redact()` before SQLite writes, enforce `status="approved"` + `visibility="shareable"` in read-only MCP tools, and preserve loopback-only host checks plus `Origin`/`Referer` + JSON CSRF guards on mutating dashboard endpoints (with zero external CDN assets in the UI).
7. **Cross-platform hooks & paths:** Handle Windows paths and MSYS Git Bash conventions cleanly without breaking Linux/macOS behavior.

---

## Submitting a Pull Request

- Keep PRs focused on a clear bug fix, feature, or documentation improvement.
- Add offline regression tests under `tests/` for behavioral changes.
- Confirm `ruff check src tests` and `pytest -v` both pass before requesting review.
- Add a brief bullet under `[Unreleased]` in `CHANGELOG.md` for user-facing changes.
