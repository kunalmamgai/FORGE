## Summary
Briefly describe what this PR changes and why.

## Type of Change
- [ ] Bug fix
- [ ] Feature
- [ ] Docs / CI / Packaging
- [ ] Schema migration (additive & idempotent in `DatabaseManager._run_migrations`)

## Checklist
- [ ] `ruff check src tests` passes cleanly
- [ ] `pytest -v` passes 100% offline (no network or HuggingFace downloads)
- [ ] SQLite invariants preserved (`PRAGMA foreign_keys = ON`, ORM committed before `raw_connection()`, `SecretRedactor` pre-persistence)
- [ ] Cross-platform impact checked (Windows + Linux/macOS)
- [ ] Updated `CHANGELOG.md` under `[Unreleased]` if user-facing
