"""Typer + Rich CLI entrypoint for Forge."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import click
import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from forge.config import ForgeConfig, load_config, save_config
from forge.db.models import (
    EntityKind,
    MemoryLinkType,
    MemoryStatus,
    MemoryType,
    Outcome,
    SourceType,
    Visibility,
)
from forge.ingest.hooks import install_git_hook, uninstall_git_hook
from forge.ingest.markdown import (
    _format_artifact_citation,
    export_memories_json,
    export_memories_markdown,
    import_markdown_path,
)
from forge.ingest.normalize import (
    ParsedMemoryDraft,
    parse_evidence_spec,
    parse_markdown_memory,
    render_editor_template,
    render_memory_markdown,
)
from forge.mcp_server.server import create_mcp_server
from forge.retrieval.search import SearchFilters, parse_time_filter
from forge.services.eval import run_eval_file
from forge.services.memory_service import MemoryService

app = typer.Typer(
    name="forge",
    help="Local-first, privacy-preserving engineering memory graph.",
    no_args_is_help=True,
)
hook_app = typer.Typer(help="Install or remove non-blocking git post-commit hooks.")
app.add_typer(hook_app, name="hook")
console = Console()


def _parse_cli_time(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    try:
        return parse_time_filter(value, end_of_day=end_of_day)
    except ValueError as exc:
        console.print(f"[red]Invalid date/time filter:[/red] {exc}")
        raise typer.Exit(code=1) from exc


class _CLIState:
    def __init__(self) -> None:
        self.home_dir: Path | None = None
        self.db_path: Path | None = None

    def get_config(self) -> ForgeConfig:
        return load_config(home_dir=self.home_dir, db_path=self.db_path)

    def get_service(self) -> MemoryService:
        return MemoryService(self.get_config())


_state = _CLIState()


@app.callback()
def main_callback(
    home: Path | None = typer.Option(None, "--home", help="Override Forge home directory."),
    db: Path | None = typer.Option(None, "--db", help="Override SQLite database path."),
) -> None:
    """Configure shared home and database paths."""
    _state.home_dir = home
    _state.db_path = db


@app.command()
def init(
    force_config: bool = typer.Option(
        False, "--force-config", help="Overwrite existing config.toml with defaults."
    ),
) -> None:
    """Initialize Forge local directory, config.toml, and SQLite database."""
    cfg = _state.get_config()
    cfg_path = save_config(cfg, overwrite=force_config)
    svc = MemoryService(cfg)
    emb_label = f"{svc.embedding_provider.provider_name} ({svc.embedding_provider.model_name})"
    vec_label = "enabled" if svc.db.vec_enabled else "unavailable (fallback mode)"
    console.print(
        Panel.fit(
            f"[bold green]Forge initialized[/bold green]\n"
            f"Database: {svc.db.db_path}\n"
            f"Config:   {cfg_path}\n"
            f"sqlite-vec: {vec_label}\n"
            f"Embeddings: {emb_label}\n"
            f"LLM mode:   {svc.llm_provider.provider_name}",
            title="Forge",
        )
    )


@app.command()
def add(
    content: str | None = typer.Argument(
        None, help="Quick memory note; omit to open $EDITOR with a structured template."
    ),
    title: str | None = typer.Option(None, "--title", "-T", help="Memory title."),
    memory_type: str = typer.Option(
        MemoryType.LEARNING.value,
        "--type",
        "-t",
        help="commit|pr|bug|decision|learning|dsa_attempt|interview_note|project_update",
    ),
    project: str | None = typer.Option(None, "--project", "-p", help="Project name."),
    tech: list[str] = typer.Option(
        [], "--tech", help="Technology/skill (repeatable or comma-separated)."
    ),
    tag: list[str] = typer.Option([], "--tag", help="Tag (repeatable or comma-separated)."),
    evidence: list[str] = typer.Option(
        [], "--evidence", "-e", help="Evidence link e.g. commit:3f8a2c1, pr:#42, file:app.py, URL."
    ),
    what_happened: str | None = typer.Option(None, "--happened", help="What happened / context."),
    fix: str | None = typer.Option(None, "--fix", help="Fix or resolution."),
    lesson: str | None = typer.Option(None, "--lesson", "-l", help="Lesson learned / reflection."),
    outcome: str = typer.Option(
        Outcome.UNKNOWN.value,
        "--outcome",
        "-o",
        help="solved|ongoing|failed|abandoned|learned|unknown",
    ),
    difficulty: int | None = typer.Option(
        None, "--difficulty", "-d", min=1, max=5, help="Difficulty 1-5."
    ),
    private: bool = typer.Option(False, "--private", help="Exclude from MCP and cloud LLMs."),
    sensitive: bool = typer.Option(
        False, "--sensitive", help="Exclude from MCP, cloud LLMs, and exports."
    ),
    from_git: Path | None = typer.Option(
        None, "--from-git", help="Ingest commit history from a git repository path."
    ),
    from_md: Path | None = typer.Option(
        None, "--from-md", help="Import memory Markdown file or directory."
    ),
    limit: int = typer.Option(50, "--limit", help="Max git commits to scan."),
    since: str | None = typer.Option(
        None, "--since", help="Git --since filter (e.g. '2 weeks ago')."
    ),
    include_all: bool = typer.Option(
        False, "--all", help="Include merge and noise commits from git."
    ),
) -> None:
    """Capture an engineering memory, open an editor template, or ingest git/Markdown."""
    svc = _state.get_service()
    visibility = Visibility.SHAREABLE.value
    if sensitive:
        visibility = Visibility.SENSITIVE.value
    elif private:
        visibility = Visibility.PRIVATE.value

    if from_git is not None:
        try:
            summary = svc.ingest_git(
                from_git,
                project=project,
                limit=limit,
                since=since,
                include_all=include_all,
                visibility=visibility,
            )
        except Exception as exc:
            console.print(f"[red]Git ingestion failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc
        console.print(
            f"[green]Git ingest complete[/green] for [bold]{summary.repo_name}[/bold]: "
            f"imported={summary.imported_count}, scanned={summary.scanned_commits}, "
            f"duplicates={summary.skipped_duplicates}, noise_skipped={summary.skipped_noise}, "
            f"redactions={summary.redactions_applied}"
        )
        return

    if from_md is not None:
        if not from_md.exists():
            console.print(f"[red]Path not found:[/red] {from_md}")
            raise typer.Exit(code=1)
        drafts = import_markdown_path(from_md)
        imported = 0
        deduped = 0
        for draft in drafts:
            if private or sensitive:
                draft.visibility = visibility
            res = svc.add_memory(draft)
            if res.deduplicated:
                deduped += 1
            else:
                imported += 1
        console.print(
            f"[green]Markdown import complete:[/green] imported={imported}, deduplicated={deduped}"
        )
        return

    if content is None and not title:
        template = render_editor_template(memory_type=memory_type, project=project)
        edited = click.edit(template, extension=".md")
        if edited is None or edited.strip() == template.strip():
            console.print("[yellow]Aborted:[/yellow] no changes made in editor.")
            raise typer.Exit(code=0)
        draft = parse_markdown_memory(edited)
        if private or sensitive:
            draft.visibility = visibility
    else:
        tech_list = [x.strip() for item in tech for x in item.split(",") if x.strip()]
        tag_list = [x.strip() for item in tag for x in item.split(",") if x.strip()]
        ev_specs = [parse_evidence_spec(ev, default_project=project) for ev in evidence]
        raw_text = content or title or ""
        resolved_title = title or raw_text.splitlines()[0][:90].strip()
        draft = ParsedMemoryDraft(
            title=resolved_title,
            raw_content=raw_text,
            memory_type=memory_type,
            project=project,
            what_happened=what_happened,
            fix=fix,
            lesson=lesson,
            outcome=outcome,
            difficulty=difficulty,
            occurred_at=datetime.now(UTC),
            source_type=SourceType.CLI.value,
            visibility=visibility,
            tags=tag_list,
            technologies=tech_list,
            evidence=ev_specs,
        )

    res = svc.add_memory(draft)
    mem = res.hydrated.memory
    cites = ", ".join(res.hydrated.citation_strings()) or "none"
    if res.deduplicated:
        console.print(
            f"[yellow]Duplicate skipped — existing memory:[/yellow] {mem.id} ({mem.title})"
        )
    else:
        console.print(
            f"[green]Saved memory[/green] [bold]{mem.id}[/bold] [{mem.type}] {mem.title}\n"
            f"  Project: {mem.project or '-'} | Visibility: {mem.visibility} | Evidence: {cites}"
        )
    if res.redacted_counts:
        console.print(f"  [yellow]Redacted sensitive spans:[/yellow] {res.redacted_counts}")


def main() -> None:
    """CLI script entrypoint."""
    app()
