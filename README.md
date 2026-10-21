# Forge

A local-first, privacy-preserving engineering memory system that turns commits, bug fixes, architecture decisions, and learning notes into an evidence-linked knowledge graph—exposed via CLI, localhost FastAPI, and an MCP stdio server.

## Planned Architecture
- **Storage:** SQLite WAL + FTS5 + `sqlite-vec`
- **Privacy:** Pre-persistence secret redaction + `shareable`/`private`/`sensitive` visibility
- **Adapters:** Pluggable embeddings and LLMs (`no-llm` default)
