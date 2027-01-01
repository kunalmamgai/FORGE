# Security Policy

## Local Trust Boundaries

Forge (`forge-locker` / `forge-vault`) is engineered as a single-user local tool with strict boundaries:

- **Loopback-only HTTP binding:** `forge-vault serve` refuses non-loopback hosts (`127.0.0.1`, `localhost`, `::1`) unless `FORGE_ALLOW_NON_LOCALHOST=1` is explicitly set, and never sets wildcard CORS headers.
- **CSRF & content-type enforcement:** All mutating HTTP endpoints (`POST`, `PUT`, `PATCH`, `DELETE`) require `Content-Type: application/json` (`415` otherwise) and validate loopback `Origin` / `Referer` headers (`403` on cross-origin or `null` origins).
- **Zero external UI dependencies:** The localhost dashboard serves only local static assets with system fonts and no third-party CDNs or analytics.
- **MCP read/write separation:**
  - Read tools (`search_memories`, `get_memory`, `get_project_timeline`, `get_skill_profile`, `find_related_failures`) strictly filter to `status="approved"` and `visibility="shareable"`.
  - AI writes via `propose_memory` can only create `status="draft"` records awaiting human approval.
- **Cloud LLM opt-in:** `forge-vault ask` defaults to local/disabled synthesis (`allow_cloud_llm = false`). Even when enabled, `private` and `sensitive` memories are excluded from cloud LLM prompts.
- **Remote URI sanitization:** Git ingestion strips embedded URL credentials and blocks local `file:///` remotes (`repo:<name>`), while `~/.forge/repos.json` holds local clone paths outside `forge.db`.

---

## `SecretRedactor` Scope & Honest Limitations

Before writing any memory or commit text to SQLite, `SecretRedactor.redact()` scans for:

- PEM private keys (`[REDACTED:PRIVATE_KEY]`)
- Known provider keys and tokens (`[REDACTED:API_KEY]`, `[REDACTED:GITHUB_TOKEN]`, `[REDACTED:AWS_ACCESS_KEY]`, `[REDACTED:GOOGLE_API_KEY]`, `[REDACTED:SLACK_TOKEN]`, `[REDACTED:PYPI_TOKEN]`, `[REDACTED:JWT]`)
- Embedded URI credentials (`[REDACTED:CREDENTIALS]`) and `Authorization` / `x-api-key` headers (`[REDACTED:AUTH_TOKEN]`)
- RFC1918 private IPs (`[REDACTED:PRIVATE_URL]`, preserving `localhost` / `127.0.0.1`)
- Email addresses and phone numbers (`[REDACTED:EMAIL]`, `[REDACTED:PHONE]`)
- Key/value secret assignments and high-entropy alphanumeric tokens >= 32 chars with Shannon entropy >= 4.2 (`[REDACTED:SECRET]`, preserving git commit SHAs)

**Known limitations:** Deterministic regex and entropy rules **cannot catch every custom, unstructured, short, or novel secret**. Treat `~/.forge/forge.db` and `~/forge-backups/` as sensitive local data, mark sensitive entries `--visibility private` or `--visibility sensitive`, and review AI-proposed drafts before approving them.

---

## Reporting a Vulnerability

Please **do not** open a public GitHub issue with exploit details, proof-of-concept payloads, or unredacted tokens.

1. Use **GitHub Private Vulnerability Reporting** (`Security` → `Advisories` → `Report a vulnerability`) on [kunalmamgai/FORGE](https://github.com/kunalmamgai/FORGE/security/advisories).
2. Include affected version (`forge-vault --version`), reproduction steps, and potential impact.
3. We aim to acknowledge reports within 72 hours and ship a fix before public disclosure.
