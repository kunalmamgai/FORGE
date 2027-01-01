"""Export an editor rule block without replacing handwritten instructions."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

from sqlmodel import Session, select

from forge.db.engine import DatabaseManager
from forge.db.models import Memory, MemoryLink, MemoryLinkType, MemoryStatus, MemoryType, Outcome
from forge.ingest.markdown import _load_export_records

_START = "<!-- FORGE:START -->"
_END = "<!-- FORGE:END -->"


def _update_rules(path: Path, block: str) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Rule export requires a regular file.")
    old = path.read_bytes().decode("utf-8") if path.exists() else ""
    if _START not in old and _END not in old:
        separator = (
            "" if not old or old.endswith("\n\n") else "\n" if old.endswith("\n") else "\n\n"
        )
        new = old + separator + block + "\n"
    else:
        before, _, rest = old.partition(_START)
        inside, end, after = rest.partition(_END)
        if (
            not end
            or not inside.startswith(("\n", "\r\n"))
            or not inside.endswith("\n")
            or old.count(_START) != 1
            or old.count(_END) != 1
            or (before and not before.endswith("\n"))
            or (after and not after.startswith(("\n", "\r\n")))
        ):
            raise ValueError("Expected one ordered pair of standalone FORGE markers.")
        new = before + block + after
    if new == old:
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(new.encode("utf-8"))
        if path.exists():
            temp_path.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _bullet(memory: Memory, retired: bool) -> str:
    prefix = "[SUPERSEDED] " if retired else ""
    if memory.status == MemoryStatus.DRAFT:
        prefix += "[DRAFT] "
    detail = memory.fix or memory.lesson or memory.summary or memory.raw_content
    text = memory.title if detail == memory.title else f"{memory.title}: {detail}"
    # Keep stored Markdown on one line and prevent it from closing the managed block.
    line = " ".join(text.split()).replace("<!--", "&lt;!--")
    return f"- {prefix}" + (line if len(line) <= 240 else line[:239] + "…")


def export_rules(
    db: DatabaseManager,
    *,
    output_path: Path | None = None,
    project: str | None = None,
    include_private: bool = False,
    include_sensitive: bool = False,
    include_drafts: bool = False,
) -> tuple[str, int]:
    """Build the same Markdown block for CLAUDE.md, AGENTS.md and .cursorrules."""
    records = _load_export_records(
        db,
        project=project,
        include_private=include_private,
        include_sensitive=include_sensitive,
        include_drafts=include_drafts,
    )
    memories = [record["memory"] for record in records]
    visible = {m.id for m in memories}
    with Session(db.engine) as session:
        retired = set(
            session.exec(
                select(MemoryLink.target_id).where(
                    MemoryLink.link_type == MemoryLinkType.SUPERSEDES,
                    MemoryLink.source_id.in_(visible),
                    MemoryLink.target_id.in_(visible),
                )
            )
        )

    sections: dict[str, list[str]] = {
        "Active Decisions": [],
        "Known Pitfalls & Fixes": [],
        "Retired Patterns": [],
    }
    for memory in memories:
        if memory.id in retired:
            section = "Retired Patterns"
        elif memory.type == MemoryType.BUG or memory.outcome == Outcome.FAILED:
            section = "Known Pitfalls & Fixes"
        elif memory.type == MemoryType.DECISION:
            section = "Active Decisions"
        else:
            continue
        sections[section].append(_bullet(memory, memory.id in retired))

    lines = [_START]
    for heading, bullets in sections.items():
        lines.extend(["", f"## {heading}", "", *(bullets or ["_None._"])])
    lines.extend(["", _END])
    block = "\n".join(lines)
    if output_path is not None:
        _update_rules(output_path, block)
    return block, sum(map(len, sections.values()))
