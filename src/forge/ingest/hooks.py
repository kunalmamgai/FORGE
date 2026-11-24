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


def install_git_hook(
    repo_path: Path,
    *,
    project: str | None = None,
    home_dir: Path | None = None,
    db_path: Path | None = None,
) -> HookResult:
    """Install a non-blocking Forge `post-commit` hook preserving any existing script."""
    repo_root, git_dir = _resolve_git_paths(repo_path)
    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "post-commit"

    forge_cmd = resolve_forge_command(home_dir=home_dir, db_path=db_path)
    block = build_hook_block(
        repo_root=repo_root,
        git_dir=git_dir,
        forge_cmd=forge_cmd,
        project=project,
    )

    existing = ""
    preserved = False
    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        cleaned = _BLOCK_RE.sub("\n", existing).strip()
        if cleaned and cleaned != "#!/bin/sh":
            preserved = True
        base = cleaned if cleaned else "#!/bin/sh"
        if not base.startswith("#!"):
            base = "#!/bin/sh\n\n" + base
        content = f"{base}\n\n{block}\n"
    else:
        content = f"#!/bin/sh\n\n{block}\n"

    with hook_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    try:
        os.chmod(hook_path, 0o755)
    except OSError:
        pass

    return HookResult(
        repo_root=repo_root,
        hook_path=hook_path,
        installed=True,
        preserved_existing=preserved,
        command_preview=" ".join(forge_cmd),
    )


def uninstall_git_hook(repo_path: Path) -> HookResult:
    """Remove only Forge's block from `.git/hooks/post-commit`, keeping user hooks intact."""
    repo_root, git_dir = _resolve_git_paths(repo_path)
    hook_path = git_dir / "hooks" / "post-commit"
    lock_path = git_dir / "forge-hook.lock"
    if lock_path.exists():
        lock_path.unlink(missing_ok=True)

    if not hook_path.exists():
        return HookResult(
            repo_root=repo_root,
            hook_path=hook_path,
            installed=False,
            preserved_existing=False,
        )

    existing = hook_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    stripped = _BLOCK_RE.sub("\n", existing).strip()
    meaningful = [
        ln for ln in stripped.splitlines() if ln.strip() and not ln.strip().startswith("#!")
    ]
    if not meaningful:
        hook_path.unlink(missing_ok=True)
        return HookResult(
            repo_root=repo_root,
            hook_path=hook_path,
            installed=False,
            preserved_existing=False,
        )

    with hook_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(stripped + "\n")
    return HookResult(
        repo_root=repo_root,
        hook_path=hook_path,
        installed=False,
        preserved_existing=True,
    )
