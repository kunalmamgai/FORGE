"""Ingestion and export pipelines for Forge."""

from forge.ingest.git_ingest import GitIngestSummary, ingest_git_repo
from forge.ingest.hooks import HookResult, install_git_hook, uninstall_git_hook
from forge.ingest.markdown import (
    export_memories_json,
    export_memories_markdown,
    import_markdown_path,
)
from forge.ingest.normalize import (
    ParsedMemoryDraft,
    compute_content_hash,
    normalize_memory_text,
    parse_evidence_spec,
    parse_markdown_memory,
    render_editor_template,
    render_memory_markdown,
)

__all__ = [
    "GitIngestSummary",
    "HookResult",
    "ParsedMemoryDraft",
    "compute_content_hash",
    "export_memories_json",
    "export_memories_markdown",
    "import_markdown_path",
    "ingest_git_repo",
    "install_git_hook",
    "normalize_memory_text",
    "parse_evidence_spec",
    "parse_markdown_memory",
    "render_editor_template",
    "render_memory_markdown",
    "uninstall_git_hook",
]
