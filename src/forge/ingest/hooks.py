"""Git post-commit hook installer/uninstaller with non-blocking background ingestion."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_START_MARKER = "# >>> forge-post-commit >>>"
_END_MARKER = "# <<< forge-post-commit <<<"
_BLOCK_RE = re.compile(
    rf"\n?{re.escape(_START_MARKER)}[\s\S]*?{re.escape(_END_MARKER)}\n?",
    re.MULTILINE,
)


@dataclass
class HookResult:
    """Result of installing or uninstalling a git post-commit hook."""

    repo_root: Path
    hook_path: Path
    installed: bool
    preserved_existing: bool
    command_preview: str = ""


def to_posix_hook_path(path: Path) -> str:
    """Convert a local filesystem path into a POSIX path usable by Git Bash / sh."""
    resolved = path.expanduser().resolve()
    raw = str(resolved)
    if os.name == "nt" and len(raw) >= 2 and raw[1] == ":":
        drive = raw[0].lower()
        rest = raw[2:].replace("\\", "/")
        return f"/{drive}{rest}"
    return resolved.as_posix()


def resolve_forge_command(
    *,
    home_dir: Path | None = None,
    db_path: Path | None = None,
) -> list[str]:
    """Resolve the absolute Forge executable (or `python -m forge.cli`) for hook invocation."""
    py_dir = Path(sys.executable).resolve().parent
    exe_name = "forge.exe" if os.name == "nt" else "forge"
    candidate = py_dir / exe_name
    if candidate.exists():
        cmd = [to_posix_hook_path(candidate)]
    elif which_forge := shutil.which("forge"):
        cmd = [to_posix_hook_path(Path(which_forge))]
    else:
        cmd = [to_posix_hook_path(Path(sys.executable)), "-m", "forge.cli"]

    if home_dir is not None:
        cmd.extend(["--home", to_posix_hook_path(home_dir)])
    if db_path is not None:
        cmd.extend(["--db", to_posix_hook_path(db_path)])
    return cmd


def _resolve_git_paths(repo_path: Path) -> tuple[Path, Path]:
    """Return `(repo_root, git_dir)` for a repository or worktree."""
    top = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if top.returncode != 0:
        raise RuntimeError(top.stderr.strip() or f"Not a git repository: {repo_path}")
    repo_root = Path(top.stdout.strip()).resolve()

    gdir = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if gdir.returncode != 0:
        raise RuntimeError(gdir.stderr.strip() or f"Unable to resolve .git dir for {repo_root}")
    raw_dir = Path(gdir.stdout.strip())
    git_dir = raw_dir if raw_dir.is_absolute() else (repo_root / raw_dir).resolve()
    return repo_root, git_dir


def build_hook_block(
    *,
    repo_root: Path,
    git_dir: Path,
    forge_cmd: list[str],
    project: str | None = None,
) -> str:
    """Build the marker-delimited POSIX shell block for `.git/hooks/post-commit`."""
    lock_posix = to_posix_hook_path(git_dir / "forge-hook.lock")
    repo_posix = to_posix_hook_path(repo_root)
    quoted_cmd = " ".join(shlex.quote(part) for part in forge_cmd)
    ingest_args = f"add --from-git {shlex.quote(repo_posix)} --limit 1"
    if project:
        ingest_args += f" --project {shlex.quote(project)}"

    lines = [
        _START_MARKER,
        "(",
        f"  LOCK_FILE={shlex.quote(lock_posix)}",
        "  NOW_TS=$(date +%s 2>/dev/null || echo 0)",
        '  if [ -f "$LOCK_FILE" ]; then',
        '    LOCK_TS=$(stat -c %Y "$LOCK_FILE" 2>/dev/null '
        '|| stat -f %m "$LOCK_FILE" 2>/dev/null || echo 0)',
        "    AGE=$((NOW_TS - LOCK_TS))",
        '    if [ "$AGE" -ge 0 ] && [ "$AGE" -lt 60 ]; then',
        '      LOCK_PID=$(cat "$LOCK_FILE" 2>/dev/null || echo "")',
        '      if [ -n "$LOCK_PID" ] && kill -0 "$LOCK_PID" 2>/dev/null; then',
        "        exit 0",
        "      fi",
        "    fi",
        '    rm -f "$LOCK_FILE"',
        "  fi",
        "  trap 'rm -f \"$LOCK_FILE\"' EXIT INT TERM",
        '  echo $$ > "$LOCK_FILE"',
        f"  {quoted_cmd} {ingest_args}",
        ") </dev/null >/dev/null 2>&1 &",
        _END_MARKER,
    ]
    return "\n".join(lines)
