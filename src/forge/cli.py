"""Typer + Rich CLI entrypoint for Forge."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import click
import typer
from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from forge import __version__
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
from forge.ingest.hooks import (
    install_git_hook,
    launch_detached_hook_worker,
    run_hook_ingest,
    uninstall_git_hook,
)

if TYPE_CHECKING:
    from forge.services.memory_service import MemoryService

app = typer.Typer(
    name="forge-vault",
    help="Local-first, privacy-preserving engineering memory graph.",
    no_args_is_help=True,
)
hook_app = typer.Typer(help="Install or remove non-blocking git post-commit hooks.")
app.add_typer(hook_app, name="hook")
entity_app = typer.Typer(help="Inspect and merge duplicate graph entities.")
app.add_typer(entity_app, name="entity")
autostart_app = typer.Typer(help="Manage hidden background startup for `forge-vault serve`.")
app.add_typer(autostart_app, name="autostart")
console = Console()


def _parse_cli_time(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    from forge.retrieval.search import parse_time_filter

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
        from forge.services.memory_service import MemoryService

        return MemoryService(self.get_config())


_state = _CLIState()


def _resolve_prog_name() -> str:
    if sys.argv:
        stem = Path(str(sys.argv[0])).stem.lower()
        if stem in {"forge-vault", "forge"}:
            return stem
    return "forge-vault"


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"{_resolve_prog_name()} {__version__}")
        raise typer.Exit(code=0)


@app.callback()
def main_callback(
    home: Path | None = typer.Option(None, "--home", help="Override Forge home directory."),
    db: Path | None = typer.Option(None, "--db", help="Override SQLite database path."),
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show Forge version and exit.",
    ),
) -> None:
    """Configure shared home and database paths."""
    _ = version
    _state.home_dir = home
    _state.db_path = db


_SAMPLE_STOPWORDS = frozenset(
    {
        "feat",
        "fix",
        "chore",
        "docs",
        "refactor",
        "test",
        "tests",
        "style",
        "perf",
        "build",
        "ci",
        "init",
        "initial",
        "commit",
        "update",
        "updated",
        "add",
        "added",
        "remove",
        "removed",
        "with",
        "from",
        "into",
        "that",
        "this",
        "when",
        "where",
        "what",
        "using",
        "use",
        "and",
        "the",
        "for",
        "via",
    }
)


def _detect_git_root(repo_path: Path) -> Path | None:
    resolved = repo_path.expanduser().resolve()
    if not resolved.exists() or not resolved.is_dir():
        return None
    proc = subprocess.run(
        ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def _pick_sample_search_query(
    svc: MemoryService, imported_ids: list[str], fallback_name: str
) -> str:
    for mid in imported_ids:
        item = svc.get_memory(mid)
        if item is None:
            continue
        for ent, _lk in item.entities:
            if ent.kind == EntityKind.TECHNOLOGY.value and len(ent.name) >= 2:
                return ent.name
        for tok in re.findall(r"[A-Za-z0-9_.-]{3,}", item.memory.title):
            if tok.lower() not in _SAMPLE_STOPWORDS:
                return tok
    return fallback_name


@app.command()
def init(
    repo: Path = typer.Option(
        Path("."), "--repo", help="Git repository path to wire hook and seed initial commits."
    ),
    import_commits: int = typer.Option(
        25,
        "--import-commits",
        min=0,
        help="Recent non-noise commits to import (0 skips).",
    ),
    skip_mcp: bool = typer.Option(False, "--skip-mcp", help="Skip MCP client auto-configuration."),
    skip_hook: bool = typer.Option(
        False, "--skip-hook", help="Skip git post-commit hook installation."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview onboarding steps without writing files or DB changes."
    ),
    mcp_clients: str = typer.Option(
        "auto",
        "--mcp-clients",
        help="MCP clients to configure: auto|antigravity|cursor|claude|none",
    ),
    force_config: bool = typer.Option(
        False, "--force-config", help="Overwrite existing config.toml with defaults."
    ),
) -> None:
    """Initialize Forge, wire MCP clients + git hook, import commits, and demo search."""
    from forge.services.mcp_wiring import VALID_MCP_CLIENT_CHOICES, configure_mcp_clients
    from forge.services.memory_service import MemoryService
    from forge.services.repo_registry import RepoRegistry

    norm_clients = "none" if skip_mcp else mcp_clients.strip().lower()
    if norm_clients not in VALID_MCP_CLIENT_CHOICES:
        console.print(
            f"[red]Invalid --mcp-clients '{mcp_clients}'. "
            f"Choose from: {', '.join(VALID_MCP_CLIENT_CHOICES)}[/red]"
        )
        raise typer.Exit(code=1)

    cfg = _state.get_config()
    cfg_path = cfg.resolved_config_path()
    db_path = cfg.resolved_db_path()
    svc: MemoryService | None = None
    if not dry_run:
        cfg_path = save_config(cfg, overwrite=force_config)
        svc = MemoryService(cfg)

    mcp_results = configure_mcp_clients(
        clients=norm_clients,
        home_dir=_state.home_dir,
        db_path=_state.db_path,
        dry_run=dry_run,
    )

    git_root = _detect_git_root(repo)
    hook_note = "skipped (not a git repo)"
    if git_root is not None:
        if skip_hook:
            hook_note = f"skipped (--skip-hook) [{git_root}]"
        elif dry_run:
            hook_note = f"would install detached post-commit hook + register {git_root}"
        else:
            hook_res = install_git_hook(
                git_root,
                home_dir=_state.home_dir,
                db_path=_state.db_path,
            )
            RepoRegistry(cfg.resolved_home()).register_repo(git_root)
            hook_note = f"installed at {hook_res.hook_path} (registered in repos.json)"

    import_note = "skipped"
    imported_ids: list[str] = []
    if git_root is not None and import_commits > 0:
        if dry_run:
            import_note = (
                f"would ingest up to {import_commits} commits "
                "(labeled Auto-imported commit, 0.60x signal weight)"
            )
        elif svc is not None:
            ing = svc.ingest_git(git_root, limit=import_commits)
            imported_ids = list(ing.imported_ids)
            import_note = (
                f"imported={ing.imported_count}, duplicates={ing.skipped_duplicates}, "
                f"noise_skipped={ing.skipped_noise} "
                "[Auto-imported commit (low signal weight, 0.60x)]"
            )

    mode_banner = "Forge Onboarding Preview (Dry Run)" if dry_run else "Forge Initialized"
    mcp_lines: list[str] = []
    if not mcp_results:
        mcp_lines.append("none")
    for res in mcp_results:
        bak_suffix = f" (backup: {res.backup_path.name})" if res.backup_path else ""
        mcp_lines.append(f"{res.client}: {res.status}{bak_suffix} — {res.config_path}")

    prog = _resolve_prog_name()
    summary_lines = [
        f"[bold green]{mode_banner}[/bold green]",
        f"Database:       {rich_escape(str(db_path))}",
        f"Config:         {rich_escape(str(cfg_path))}",
        f"Git Hook:       {rich_escape(hook_note)}",
        f"Git Backfill:   {rich_escape(import_note)}",
        "MCP Clients:    " + "\n                ".join(rich_escape(line) for line in mcp_lines),
        f"Next Step:      Run `{prog} serve` and open http://127.0.0.1:{cfg.server.port}/",
    ]
    console.print(Panel.fit("\n".join(summary_lines), title="Forge Init"))

    if not dry_run and svc is not None and imported_ids:
        fallback_q = git_root.name if git_root else "app"
        sample_q = _pick_sample_search_query(svc, imported_ids, fallback_q)
        sample_hits = svc.retriever.search(sample_q, limit=3, log_search=False)
        if sample_hits:
            sample_tbl = Table(title=f"Sample Search Demo: '{sample_q}'")
            sample_tbl.add_column("ID", style="cyan", no_wrap=True)
            sample_tbl.add_column("Type & Signal Weight", style="magenta")
            sample_tbl.add_column("Score", justify="right")
            sample_tbl.add_column("Title")
            for hit in sample_hits:
                type_label = (
                    "Auto-imported commit (low signal weight, 0.60x)"
                    if hit.memory.type == MemoryType.COMMIT.value
                    else hit.memory.type
                )
                sample_tbl.add_row(
                    hit.memory.id,
                    type_label,
                    f"{hit.score:.3f}",
                    Text(hit.memory.title),
                )
            console.print(sample_tbl)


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
        help="solved|partial|ongoing|failed|abandoned|learned|unknown",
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
        from forge.ingest.markdown import import_markdown_path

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

    from forge.ingest.normalize import (
        ParsedMemoryDraft,
        parse_evidence_spec,
        parse_markdown_memory,
        render_editor_template,
    )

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


@app.command()
def search(
    query: str = typer.Argument(..., help="Search terms or semantic question."),
    project: str | None = typer.Option(None, "--project", "-p"),
    memory_type: str | None = typer.Option(None, "--type", "-t"),
    tech: str | None = typer.Option(None, "--tech"),
    outcome: str | None = typer.Option(None, "--outcome", "-o"),
    since: str | None = typer.Option(
        None, "--since", help="ISO date or relative duration (7d, 30d, 6m)."
    ),
    until: str | None = typer.Option(None, "--until", help="ISO date or relative duration."),
    limit: int = typer.Option(10, "--limit", "-k", min=1, max=50),
    mode: str = typer.Option("hybrid", "--mode", help="hybrid|fts|vector"),
    explain: bool = typer.Option(
        False,
        "--explain",
        help="Show FTS/vector/similarity/exact/recency/type/superseded score breakdown.",
    ),
    include_sensitive: bool = typer.Option(False, "--include-sensitive"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Search memories using hybrid FTS5 + vector + recency + importance ranking."""
    from forge.ingest.markdown import _format_artifact_citation
    from forge.retrieval.search import SearchFilters

    svc = _state.get_service()
    since_dt = _parse_cli_time(since)
    until_dt = _parse_cli_time(until, end_of_day=True)
    vis = (
        (Visibility.SHAREABLE.value, Visibility.PRIVATE.value, Visibility.SENSITIVE.value)
        if include_sensitive
        else (Visibility.SHAREABLE.value, Visibility.PRIVATE.value)
    )
    filters = SearchFilters(
        project=project,
        memory_type=memory_type,
        tech=tech,
        outcome=outcome,
        since=since_dt,
        until=until_dt,
        statuses=(MemoryStatus.APPROVED.value,),
        visibilities=vis,
    )
    hits = svc.search(query, limit=limit, filters=filters, mode=mode, caller="cli")

    if as_json:
        out = [
            {
                "id": h.memory.id,
                "title": h.memory.title,
                "type": h.memory.type,
                "project": h.memory.project,
                "occurred_at": h.memory.occurred_at.isoformat(),
                "score": h.score,
                "superseded_by": h.superseded_by,
                "stale_warnings": h.stale_warnings,
                "breakdown": asdict(h.breakdown),
                "citations": [_format_artifact_citation(a) for a in h.artifacts],
            }
            for h in hits
        ]
        typer.echo(json.dumps(out, indent=2))
        return

    if not hits:
        console.print("[yellow]No matching memories found.[/yellow]")
        return

    table = Table(title=f"Forge Search: {query}")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Date", style="dim", no_wrap=True)
    table.add_column("Type", style="magenta", no_wrap=True)
    table.add_column("Project", style="green")
    table.add_column("Title & Evidence")
    table.add_column("Score", justify="right")

    for hit in hits:
        m = hit.memory
        cites = ", ".join(_format_artifact_citation(a) for a in hit.artifacts) or "-"
        desc = rich_escape(m.title)
        if m.type == MemoryType.COMMIT.value:
            desc += " [dim](Auto-imported commit, 0.60x weight)[/dim]"
        if hit.superseded_by:
            desc += f" [yellow][SUPERSEDED by {', '.join(hit.superseded_by)}][/yellow]"
        for sw in hit.stale_warnings:
            desc += f"\n[yellow]{rich_escape(sw)}[/yellow]"
        if m.lesson:
            desc += f"\n[dim]Lesson: {rich_escape(m.lesson)}[/dim]"
        desc += f"\n[dim]Evidence: {rich_escape(cites)}[/dim]"
        if explain:
            bd = hit.breakdown
            sup_info = f" sup={bd.superseded_penalty}" if bd.superseded_by else ""
            sim_info = f",sim={bd.vec_similarity}" if bd.vec_similarity is not None else ""
            exact_info = f" exact={bd.exact_match_boost}" if bd.exact_match_boost else ""
            desc += (
                f"\n[blue]fts={bd.fts_score}(#{bd.fts_rank}) "
                f"vec={bd.vec_score}(#{bd.vec_rank}{sim_info}) "
                f"rec={bd.recency_score} imp={bd.importance_score}{exact_info} "
                f"type={bd.type_multiplier}{sup_info}[/blue]"
            )
        table.add_row(
            m.id,
            m.occurred_at.strftime("%Y-%m-%d"),
            m.type,
            m.project or "-",
            desc,
            f"{hit.score:.3f}",
        )
    console.print(table)


@app.command()
def ask(
    question: str = typer.Argument(..., help="Question to answer grounded in your work history."),
    project: str | None = typer.Option(None, "--project", "-p"),
    since: str | None = typer.Option(None, "--since", help="ISO date or relative (7d, 30d, 6m)."),
    until: str | None = typer.Option(None, "--until", help="ISO date or relative duration."),
    limit: int = typer.Option(6, "--limit", "-k", min=1, max=20),
    no_private: bool = typer.Option(
        False, "--no-private", help="Restrict query to shareable memories."
    ),
) -> None:
    """Answer a question using retrieved memories and explicit artifact citations."""
    svc = _state.get_service()
    since_dt = _parse_cli_time(since)
    until_dt = _parse_cli_time(until, end_of_day=True)
    try:
        resp = svc.ask(
            question,
            limit=limit,
            project=project,
            since=since_dt,
            until=until_dt,
            include_private=not no_private,
            caller="cli",
        )
    except Exception as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        Panel(
            resp.answer,
            title=f"Forge Ask [{resp.mode}] | Evidence coverage: {resp.evidence_coverage_pct}%",
        )
    )


@app.command()
def show(memory_id: str = typer.Argument(..., help="Memory ID to inspect.")) -> None:
    """Show full details, reflection, linked artifacts, entities, and links for a memory."""
    from forge.ingest.markdown import _format_artifact_citation

    svc = _state.get_service()
    item = svc.get_memory(memory_id)
    if item is None:
        console.print(f"[red]Memory '{memory_id}' not found.[/red]")
        raise typer.Exit(code=1)

    m = item.memory
    lines = [
        f"[bold]{m.title}[/bold] ({m.id})",
        (
            f"Type: {m.type} | Project: {m.project or '-'} | "
            f"Outcome: {m.outcome} | Difficulty: {m.difficulty or '-'}"
        ),
        f"Occurred: {m.occurred_at.isoformat()} | Status: {m.status} | Visibility: {m.visibility}",
        f"Tags: {', '.join(m.tags) or '-'}",
    ]
    if item.superseded_by:
        lines.append(f"[yellow]Superseded by: {', '.join(item.superseded_by)}[/yellow]")
    for sw in item.stale_warnings:
        lines.append(f"[yellow]{rich_escape(sw)}[/yellow]")
    lines.append("")
    if m.what_happened:
        lines.append(f"[bold]What happened:[/bold] {m.what_happened}")
    if m.fix:
        lines.append(f"[bold]Fix:[/bold] {m.fix}")
    if m.lesson:
        lines.append(f"[bold]Lesson:[/bold] {m.lesson}")
    lines.extend(["", "[bold]Notes / Raw content:[/bold]", m.raw_content])
    lines.extend(["", "[bold]Artifacts:[/bold]"])
    if item.artifacts:
        for art in item.artifacts:
            lines.append(f"  - [{art.kind}] {_format_artifact_citation(art)}")
    else:
        lines.append("  - none")
    lines.extend(["", "[bold]Entities:[/bold]"])
    if item.entities:
        for ent, link in item.entities:
            lines.append(f"  - {ent.kind}: {ent.name} ({link.relation}, {link.status})")
    else:
        lines.append("  - none")
    lines.extend(["", "[bold]Memory Links:[/bold]"])
    if item.links:
        for lk in item.links:
            direction = f"-> {lk.target_id}" if lk.source_id == m.id else f"<- {lk.source_id}"
            note_suffix = f" ({lk.note})" if lk.note else ""
            lines.append(f"  - {lk.link_type} {direction}{note_suffix}")
    else:
        lines.append("  - none")

    console.print(Panel("\n".join(lines), title=f"Memory {m.id}"))


@app.command()
def edit(memory_id: str = typer.Argument(..., help="Memory ID to edit in $EDITOR.")) -> None:
    """Open an existing memory as YAML-frontmatter Markdown in $EDITOR and update it."""
    from forge.ingest.markdown import _format_artifact_citation
    from forge.ingest.normalize import parse_markdown_memory, render_memory_markdown

    svc = _state.get_service()
    item = svc.get_memory(memory_id)
    if item is None:
        console.print(f"[red]Memory '{memory_id}' not found.[/red]")
        raise typer.Exit(code=1)

    m = item.memory
    techs = [ent.name for ent, _lk in item.entities if ent.kind == EntityKind.TECHNOLOGY.value]
    original_md = render_memory_markdown(
        memory_id=m.id,
        title=m.title,
        memory_type=m.type,
        project=m.project,
        occurred_at=m.occurred_at,
        outcome=m.outcome,
        difficulty=m.difficulty,
        visibility=m.visibility,
        status=m.status,
        tags=m.tags,
        technologies=techs,
        evidence_strings=[_format_artifact_citation(a) for a in item.artifacts],
        summary=m.summary,
        what_happened=m.what_happened,
        fix=m.fix,
        lesson=m.lesson,
        raw_content=m.raw_content,
        include_empty_sections=True,
    )
    edited = click.edit(original_md, extension=".md")
    if edited is None or not edited.strip() or edited.strip() == original_md.strip():
        console.print("[yellow]No changes made; edit canceled.[/yellow]")
        return

    draft = parse_markdown_memory(edited)
    res = svc.update_memory(memory_id, draft)
    updated = res.hydrated.memory
    console.print(
        f"[green]Updated memory[/green] [bold]{updated.id}[/bold] "
        f"[{updated.status}] {updated.title}"
    )
    if res.redacted_counts:
        console.print(f"  [yellow]Redacted sensitive spans:[/yellow] {res.redacted_counts}")


@app.command()
def delete(
    memory_id: str = typer.Argument(..., help="Memory ID to archive or permanently delete."),
    hard: bool = typer.Option(False, "--hard", help="Permanently delete row and cascade links."),
) -> None:
    """Soft-delete (archive) a memory by default, or hard-delete with `--hard`."""
    svc = _state.get_service()
    try:
        svc.delete_memory(memory_id, hard=hard)
    except KeyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    if hard:
        console.print(f"[red]Permanently deleted memory[/red] {memory_id}")
    else:
        console.print(f"[yellow]Soft-deleted (archived) memory[/yellow] {memory_id}")


@app.command()
def link(
    source_id: str = typer.Argument(..., help="Source memory ID (e.g. newer decision)."),
    target_id: str = typer.Argument(..., help="Target memory ID (e.g. superseded memory)."),
    link_type: str = typer.Option(
        MemoryLinkType.RELATES_TO.value,
        "--type",
        "-t",
        help="supersedes|relates_to|caused_by",
    ),
    note: str | None = typer.Option(None, "--note", help="Optional rationale for the link."),
) -> None:
    """Create a directed link between two memories."""
    svc = _state.get_service()
    try:
        created = svc.link_memories(source_id, target_id, link_type, note=note)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]Linked[/green] {created.source_id} -[{created.link_type}]-> {created.target_id}"
    )


@app.command()
def unlink(
    source_id: str = typer.Argument(..., help="Source memory ID."),
    target_id: str = typer.Argument(..., help="Target memory ID."),
    link_type: str = typer.Option(
        MemoryLinkType.RELATES_TO.value,
        "--type",
        "-t",
        help="supersedes|relates_to|caused_by",
    ),
) -> None:
    """Remove an existing directed link between two memories."""
    svc = _state.get_service()
    try:
        svc.unlink_memories(source_id, target_id, link_type)
    except KeyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(f"[yellow]Unlinked[/yellow] {source_id} -[{link_type}]-> {target_id}")


@app.command()
def timeline(
    project: str = typer.Argument(..., help="Project name."),
    since: str | None = typer.Option(None, "--since", help="ISO date or relative (7d, 30d, 6m)."),
    until: str | None = typer.Option(None, "--until", help="ISO date or relative duration."),
    limit: int = typer.Option(50, "--limit", min=1, max=200),
) -> None:
    """Show chronological build, failure, decision, and learning timeline for a project."""
    svc = _state.get_service()
    since_dt = _parse_cli_time(since)
    until_dt = _parse_cli_time(until, end_of_day=True)
    items = svc.get_project_timeline(project, since=since_dt, until=until_dt, limit=limit)
    if not items:
        console.print(f"[yellow]No approved memories found for project '{project}'.[/yellow]")
        return

    table = Table(title=f"Project Timeline: {project}")
    table.add_column("Date", style="dim", no_wrap=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Type", style="magenta", no_wrap=True)
    table.add_column("Outcome", no_wrap=True)
    table.add_column("Event & Evidence")

    for item in items:
        m = item.memory
        cites = ", ".join(item.citation_strings()) or "-"
        text = m.title
        if item.superseded_by:
            text += f" [yellow][SUPERSEDED by {', '.join(item.superseded_by)}][/yellow]"
        if m.lesson:
            text += f"\n[dim]Lesson: {m.lesson}[/dim]"
        text += f"\n[dim]Evidence: {cites}[/dim]"
        table.add_row(m.occurred_at.strftime("%Y-%m-%d"), m.id, m.type, m.outcome, text)
    console.print(table)


@app.command()
def skills(
    skill: str | None = typer.Option(
        None, "--skill", "-s", help="Filter to a specific skill/technology."
    ),
    weak: bool = typer.Option(
        False, "--weak", help="Surface weak areas / high-failure or stale skills."
    ),
) -> None:
    """Show skill & technology usage profile derived from confirmed graph entities."""
    svc = _state.get_service()
    items = svc.get_skill_profile(skill=skill, weak_only=weak)
    if not items:
        console.print("[yellow]No matching confirmed skills found.[/yellow]")
        return

    table = Table(title="Forge Weak Areas" if weak else "Forge Skill Profile")
    table.add_column("Skill", style="cyan")
    table.add_column("Memories", justify="right")
    table.add_column("Failures", justify="right", style="red")
    table.add_column("Solved", justify="right", style="green")
    table.add_column("Last Used", style="dim")
    table.add_column("Weakness", justify="right")
    table.add_column("Projects / Evidence")

    for s in items:
        table.add_row(
            s.name,
            str(s.memory_count),
            str(s.failure_count),
            str(s.solved_count),
            s.last_used_at.strftime("%Y-%m-%d") if s.last_used_at else "-",
            f"{s.weakness_score:.2f}",
            f"{', '.join(s.projects) or '-'}\n[dim]{', '.join(s.evidence_citations[:3])}[/dim]",
        )
    console.print(table)


@app.command()
def drafts() -> None:
    """List pending draft memories or proposed entity links awaiting review."""
    svc = _state.get_service()
    items = svc.list_drafts()
    if not items:
        console.print("[green]No pending drafts or proposed entities.[/green]")
        return
    for item in items:
        m = item.memory
        proposed = [e.name for e, link in item.entities if link.status == "proposed"]
        line = (
            f"[cyan]{m.id}[/cyan] [{m.status}] {rich_escape(m.title)} "
            f"(proposed entities: {', '.join(proposed) or 'none'})"
        )
        if item.potential_duplicates:
            top_dup = item.potential_duplicates[0]
            line += (
                f"\n  [yellow]Possible duplicate: {top_dup['id']} "
                f"({rich_escape(top_dup['title'])}) — {rich_escape(top_dup['reason'])}[/yellow]"
            )
        console.print(line)


@app.command()
def confirm(memory_id: str = typer.Argument(..., help="Draft memory ID to approve.")) -> None:
    """Approve a draft memory and confirm its proposed entity links."""
    svc = _state.get_service()
    try:
        item = svc.confirm_draft(memory_id)
    except KeyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Confirmed memory[/green] {item.memory.id}: {item.memory.title}")


@app.command()
def reject(memory_id: str = typer.Argument(..., help="Draft memory ID to archive/reject.")) -> None:
    """Archive a draft memory and reject proposed links."""
    svc = _state.get_service()
    try:
        svc.reject_draft(memory_id)
    except KeyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(f"[yellow]Archived/rejected memory[/yellow] {memory_id}")


@app.command()
def reindex(
    force: bool = typer.Option(
        False, "--force", help="Force re-computing vectors even when cached."
    ),
) -> None:
    """Rebuild FTS5 and re-embed memories for the active embedding model."""
    svc = _state.get_service()
    summary = svc.reindex_embeddings(force=force)
    console.print(
        f"[green]Reindex complete:[/green] model={summary.model_name} (dim={summary.vector_dim}), "
        f"total={summary.total_memories}, newly_embedded={summary.reembedded_count}, "
        f"cached_reused={summary.skipped_cached}, fts_rebuilt={summary.fts_rebuilt}"
    )


@app.command()
def repair(
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview duplicate, orphan, and missing vector repairs without mutating SQLite.",
    ),
) -> None:
    """Deduplicate embeddings, remove orphan vectors, and backfill missing approved vectors."""
    svc = _state.get_service()
    res = svc.repair_index(dry_run=dry_run)
    mode_label = "Dry Run (no changes applied)" if res.dry_run else "Applied"
    console.print(
        Panel.fit(
            f"[bold green]Forge Index Repair ({mode_label})[/bold green]\n"
            f"Duplicates removed: {res.duplicates_removed}\n"
            f"Orphans removed:    {res.orphans_removed}\n"
            f"Vectors backfilled: {res.backfilled}\n"
            f"Approved memories:  {res.total_approved}\n"
            f"Indexed vectors:    {res.total_indexed}",
            title="Forge Repair",
        )
    )


@app.command()
def activity(
    caller: str | None = typer.Option(
        None,
        "--caller",
        help="Filter search activity by caller (mcp|web|cli|eval|unknown).",
    ),
    limit: int = typer.Option(20, "--limit", "-k", min=1, max=100),
) -> None:
    """Display recent search queries, callers, latency, and returned memories."""
    svc = _state.get_service()
    items = svc.get_search_activity(caller=caller, limit=limit)
    if not items:
        console.print("[yellow]No logged search activity found.[/yellow]")
        return

    table = Table(title="Forge Search Activity")
    table.add_column("Time (UTC)", style="dim", no_wrap=True)
    table.add_column("Caller", style="magenta", no_wrap=True)
    table.add_column("Query", style="cyan", overflow="fold")
    table.add_column("Hits", justify="right")
    table.add_column("Top Score", justify="right")
    table.add_column("Latency (ms)", justify="right")
    table.add_column("Returned Memories", overflow="fold")

    for item in items:
        top_score_str = f"{item.top_score:.3f}" if item.top_score is not None else "-"
        if item.returned_memories:
            mem_lines = [
                f"{m['id']}: {m['title']}" if m.get("title") else str(m["id"])
                for m in item.returned_memories[:5]
            ]
            if len(item.returned_memories) > 5:
                mem_lines.append(f"(+{len(item.returned_memories) - 5} more)")
            mem_cell = "\n".join(mem_lines)
        else:
            mem_cell = "-"
        table.add_row(
            item.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            item.caller,
            Text(item.query),
            str(item.result_count),
            top_score_str,
            f"{item.latency_ms:.1f}",
            Text(mem_cell),
        )
    console.print(table)


@app.command(name="export")
def export_cmd(
    fmt: str = typer.Option(
        "markdown", "--format", "-f", help="markdown|json|claude-md|cursorrules"
    ),
    out: Path | None = typer.Option(None, "--out", "-o", help="Output file or directory."),
    project: str | None = typer.Option(None, "--project", "-p"),
    include_private: bool = typer.Option(False, "--include-private"),
    include_sensitive: bool = typer.Option(False, "--include-sensitive"),
    include_drafts: bool = typer.Option(False, "--include-drafts"),
) -> None:
    """Export a Markdown or JSON backup, or refresh a managed editor rule block."""
    from forge.ingest.markdown import export_memories_json, export_memories_markdown
    from forge.ingest.rules import export_rules

    exporters = {
        "markdown": export_memories_markdown,
        "json": export_memories_json,
        "claude-md": export_rules,
        "cursorrules": export_rules,
    }
    if fmt not in exporters:
        raise typer.BadParameter("Choose " + ", ".join(exporters), param_hint="--format")
    try:
        text, count = exporters[fmt](
            _state.get_service().db,
            output_path=out,
            project=project,
            include_private=include_private,
            include_sensitive=include_sensitive,
            include_drafts=include_drafts,
        )
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc), param_hint="--out") from exc
    if out is not None:
        console.print(f"[green]Exported {count} memories to[/green] {out}")
    else:
        typer.echo(text)


@app.command()
def backup(
    out: Path = typer.Option(..., "--out", "-o", help="Destination backup directory."),
    include_sensitive: bool = typer.Option(
        False,
        "--include-sensitive",
        help="Include sensitive memories in the companion Markdown export.",
    ),
) -> None:
    """Create a WAL-safe SQLite snapshot and companion Markdown backup."""
    svc = _state.get_service()
    summary = svc.create_backup(out, include_sensitive=include_sensitive)
    size_kb = round(summary.size_bytes / 1024.0, 1)
    console.print(
        Panel.fit(
            f"[bold green]Backup complete[/bold green]\n"
            f"SQLite snapshot: {summary.sqlite_path}\n"
            f"Snapshot size:   {size_kb} KB ({summary.size_bytes} bytes)\n"
            f"Memories in DB:  {summary.memory_count}\n"
            f"Markdown export: {summary.markdown_dir} ({summary.exported_markdown_count} files)",
            title="Forge Backup",
        )
    )


@app.command()
def stats() -> None:
    """Display local memory, evidence coverage, and search latency metrics."""
    svc = _state.get_service()
    s = svc.get_stats()
    table = Table(title="Forge Metrics")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")
    for label, val in [
        ("Total memories", s.total_memories),
        ("Approved memories", s.approved_memories),
        ("Pending drafts", s.draft_memories),
        ("Source artifacts", s.total_artifacts),
        ("Graph entities", s.total_entities),
        ("Memories with >=1 artifact", f"{s.memories_with_evidence} ({s.evidence_coverage_pct}%)"),
        ("Projects covered", s.projects_count),
        ("Skills/techs mapped", s.skills_count),
        ("Active embedding model", s.active_embedding_model),
        ("Indexed vectors", s.indexed_vectors),
        ("Logged searches", s.search_count),
        ("Search latency p50 / p95 (ms)", f"{s.p50_latency_ms} / {s.p95_latency_ms}"),
        ("Active usage days", s.active_days),
    ]:
        table.add_row(label, str(val))
    console.print(table)


@app.command(name="eval")
def eval_cmd(
    dataset: Path = typer.Argument(..., help="Path to JSON evaluation question set."),
) -> None:
    """Evaluate retrieval Hit@5, Hit@10, MRR, and latency on a personal test set."""
    from forge.services.eval import run_eval_file

    if not dataset.exists():
        console.print(f"[red]Dataset not found:[/red] {dataset}")
        raise typer.Exit(code=1)
    svc = _state.get_service()
    report = run_eval_file(svc.retriever, dataset)
    console.print(
        Panel.fit(
            f"Cases: {report.total_cases}\n"
            f"Hit@1:  {report.hit_at_1:.2%}\n"
            f"Hit@5:  {report.hit_at_5:.2%}\n"
            f"Hit@10: {report.hit_at_10:.2%}\n"
            f"MRR:    {report.mrr:.3f}\n"
            f"Top-1 evidence rate: {report.evidence_rate:.2%}\n"
            f"Latency p50 / p95:   {report.p50_latency_ms} / {report.p95_latency_ms} ms",
            title="Forge Retrieval Eval",
        )
    )


@app.command()
def serve(
    host: str | None = typer.Option(None, "--host", help="Loopback bind host (default 127.0.0.1)."),
    port: int | None = typer.Option(None, "--port", help="HTTP port (default 8765)."),
) -> None:
    """Start the localhost-only FastAPI server."""
    cfg = _state.get_config()
    if host is not None:
        cfg.server = cfg.server.model_validate({"host": host, "port": port or cfg.server.port})
    elif port is not None:
        cfg.server.port = port

    import uvicorn

    from forge.api.app import create_app

    fastapi_app = create_app(config=cfg)
    uvicorn.run(fastapi_app, host=cfg.server.host, port=cfg.server.port)


@hook_app.command("install")
def hook_install(
    repo_path: Path = typer.Argument(Path("."), help="Path to git repository."),
    project: str | None = typer.Option(None, "--project", "-p", help="Override project name."),
) -> None:
    """Install a non-blocking git post-commit hook for automatic Forge ingestion."""
    try:
        res = install_git_hook(
            repo_path,
            project=project,
            home_dir=_state.home_dir,
            db_path=_state.db_path,
        )
    except Exception as exc:
        console.print(f"[red]Hook installation failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    note = " (preserved existing hook)" if res.preserved_existing else ""
    console.print(
        f"[green]Installed post-commit hook[/green] at {res.hook_path}{note}\n"
        f"  Command: {res.command_preview}"
    )


@hook_app.command("uninstall")
def hook_uninstall(
    repo_path: Path = typer.Argument(Path("."), help="Path to git repository."),
) -> None:
    """Remove Forge's post-commit hook block while keeping any user hooks intact."""
    try:
        res = uninstall_git_hook(repo_path)
    except Exception as exc:
        console.print(f"[red]Hook removal failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if res.preserved_existing:
        console.print(
            f"[yellow]Removed Forge block from[/yellow] {res.hook_path} (kept existing hook)"
        )
    else:
        console.print(f"[yellow]Removed Forge post-commit hook[/yellow] from {res.repo_root}")


@hook_app.command("run")
def hook_run(
    repo_path: Path = typer.Argument(Path("."), help="Path to git repository."),
    project: str | None = typer.Option(None, "--project", "-p", help="Override project name."),
    limit: int = typer.Option(5, "--limit", min=1, help="Max recent commits to scan."),
    detach: bool = typer.Option(
        False,
        "--detach",
        help="Spawn a detached background worker process and exit immediately.",
    ),
) -> None:
    """Run git hook ingestion (spawning a detached worker when `--detach` is passed)."""
    if detach:
        launch_detached_hook_worker(
            repo_path,
            project=project,
            home_dir=_state.home_dir,
            db_path=_state.db_path,
            limit=limit,
        )
        return
    run_hook_ingest(
        repo_path,
        project=project,
        home_dir=_state.home_dir,
        db_path=_state.db_path,
        limit=limit,
    )


@entity_app.command("merge")
def entity_merge(
    from_name: str = typer.Argument(..., help="Duplicate entity name to merge from and delete."),
    to_name: str = typer.Argument(..., help="Canonical target entity name to keep."),
    kind: str = typer.Option(
        EntityKind.TECHNOLOGY.value,
        "--kind",
        "-k",
        help="Entity kind (technology|skill|concept|project|person|company).",
    ),
) -> None:
    """Merge duplicate graph entities without PK collisions and refresh FTS5."""
    svc = _state.get_service()
    try:
        res = svc.merge_entities(from_name, to_name, kind=kind)
    except (KeyError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[green]Merged entity[/green] '{res.source_name}' -> '{res.target_name}' ({res.kind})\n"
        f"  Repointed links: {res.merged_links} | Deduplicated links: {res.deduplicated_links} | "
        f"FTS refreshed: {res.reindexed_memories}"
    )


@autostart_app.command("install")
def autostart_install(
    port: int = typer.Option(8765, "--port", min=1, max=65535, help="Local HTTP port."),
    host: str = typer.Option("127.0.0.1", "--host", help="Loopback bind host."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview generated launcher without writing to startup folder."
    ),
) -> None:
    """Install a hidden background startup launcher for `forge-vault serve`."""
    from forge.services.autostart import install_autostart

    try:
        res = install_autostart(
            host=host,
            port=port,
            home_dir=_state.home_dir,
            db_path=_state.db_path,
            dry_run=dry_run,
        )
    except ValueError as exc:
        console.print(f"[red]Autostart install failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    mode = "Dry Run" if res.dry_run else "Installed"
    console.print(
        Panel.fit(
            f"[bold green]Forge Autostart ({mode})[/bold green]\n"
            f"Platform:  {res.platform}\n"
            f"Launcher:  {res.launcher_path}\n"
            f"Bind URL:  http://{res.host}:{res.port}\n"
            f"Command:   {res.command_preview}",
            title="Forge Autostart",
        )
    )


@autostart_app.command("uninstall")
def autostart_uninstall(
    port: int = typer.Option(8765, "--port", min=1, max=65535),
    host: str = typer.Option("127.0.0.1", "--host"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview removal without deleting the launcher file."
    ),
) -> None:
    """Remove Forge's hidden background startup launcher."""
    from forge.services.autostart import uninstall_autostart

    try:
        res = uninstall_autostart(host=host, port=port, dry_run=dry_run)
    except ValueError as exc:
        console.print(f"[red]Autostart uninstall failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    label = "Dry Run" if res.dry_run else "Removed"
    console.print(
        f"[yellow]Forge Autostart ({label}):[/yellow] {res.launcher_path}"
    )


@autostart_app.command("status")
def autostart_status_cmd(
    port: int = typer.Option(8765, "--port", min=1, max=65535, help="Local HTTP port."),
    host: str = typer.Option("127.0.0.1", "--host", help="Loopback bind host."),
) -> None:
    """Check Startup launcher status and whether 127.0.0.1:<port> is currently listening."""
    from forge.services.autostart import autostart_status

    try:
        st = autostart_status(
            host=host,
            port=port,
            home_dir=_state.home_dir,
            db_path=_state.db_path,
        )
    except ValueError as exc:
        console.print(f"[red]Autostart status failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    install_text = "[green]installed[/green]" if st.installed else "[yellow]not installed[/yellow]"
    listen_text = (
        f"[green]listening[/green] ({st.host}:{st.port})"
        if st.listening
        else f"[yellow]not listening[/yellow] ({st.host}:{st.port})"
    )
    console.print(
        Panel.fit(
            f"Platform:          {st.platform}\n"
            f"Startup launcher:  {install_text}\n"
            f"Launcher path:     {st.launcher_path}\n"
            f"Server endpoint:   {listen_text}\n"
            f"Command preview:   {st.command_preview}",
            title="Forge Autostart Status",
        )
    )


@app.command()
def mcp() -> None:
    """Run the Forge MCP server over stdio."""
    from forge.mcp_server.server import create_mcp_server

    cfg = _state.get_config()
    server = create_mcp_server(config=cfg)
    server.run(transport="stdio")


def main() -> None:
    """CLI script entrypoint."""
    app()


if __name__ == "__main__":
    main()
