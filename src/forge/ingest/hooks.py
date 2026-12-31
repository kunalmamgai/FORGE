"""Git post-commit hook installer/uninstaller with non-blocking background ingestion."""

from __future__ import annotations

import ctypes
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_START_MARKER = "# >>> forge-post-commit >>>"
_END_MARKER = "# <<< forge-post-commit <<<"
_MAX_HOOK_LOG_BYTES = 1_048_576
_BLOCK_RE = re.compile(
    rf"\n?{re.escape(_START_MARKER)}[\s\S]*?{re.escape(_END_MARKER)}\n?",
    re.MULTILINE,
)
_MSYS_DRIVE_RE = re.compile(r"^/([a-zA-Z])(?:/(.*))?$")


@dataclass
class HookResult:
    """Result of installing or uninstalling a git post-commit hook."""

    repo_root: Path
    hook_path: Path
    installed: bool
    preserved_existing: bool
    command_preview: str = ""


@dataclass
class HookStatus:
    """Inspection result for a repository's Forge post-commit hook."""

    repo_path: Path
    repo_root: Path | None
    hook_path: Path | None
    status: str  # "detached" | "legacy" | "none" | "invalid_repo"
    stale_lock: bool = False
    has_other_hooks: bool = False
    command_preview: str = ""
    error: str | None = None


def normalize_hook_path(raw_path: Path | str) -> Path:
    """Resolve a path safely, normalizing MSYS `/c/...` paths on Windows."""
    text = str(raw_path).strip()
    if os.name == "nt" and text:
        match = _MSYS_DRIVE_RE.match(text)
        if match and not Path(text).exists():
            drive = match.group(1).upper()
            rest = match.group(2) or ""
            text = f"{drive}:/{rest}"
    return Path(text or ".").expanduser().resolve()


def to_posix_hook_path(path: Path) -> str:
    """Return a forward-slash native path string safe under Git Bash and MSYS_NO_PATHCONV."""
    return path.expanduser().resolve().as_posix()


def _active_cli_candidate(allowed_names: tuple[str, ...]) -> Path | None:
    if not sys.argv:
        return None
    raw = str(sys.argv[0]).strip()
    if not raw or raw in {"-c", "-m"}:
        return None
    p = Path(raw)
    if p.stem.lower() in allowed_names and p.exists() and p.is_file():
        return p.resolve()
    return None


def resolve_forge_command(
    *,
    home_dir: Path | None = None,
    db_path: Path | None = None,
) -> list[str]:
    """Resolve the active CLI executable (`forge-vault` / `forge` / `python -m forge.cli`)."""
    bin_names = ("forge-vault.exe", "forge.exe") if os.name == "nt" else ("forge-vault", "forge")
    py_dir = Path(sys.executable).resolve().parent

    cmd: list[str] | None = None
    active_bin = _active_cli_candidate(("forge-vault", "forge"))
    if active_bin is not None:
        cmd = [to_posix_hook_path(active_bin)]
    else:
        for exe_name in bin_names:
            candidate = py_dir / exe_name
            if candidate.exists():
                cmd = [to_posix_hook_path(candidate)]
                break
        if cmd is None:
            which_cli = shutil.which("forge-vault") or shutil.which("forge")
            if which_cli:
                cmd = [to_posix_hook_path(Path(which_cli))]
        if cmd is None:
            cmd = [to_posix_hook_path(Path(sys.executable)), "-m", "forge.cli"]

    if home_dir is not None:
        cmd.extend(["--home", to_posix_hook_path(normalize_hook_path(home_dir))])
    if db_path is not None:
        cmd.extend(["--db", to_posix_hook_path(normalize_hook_path(db_path))])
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


def resolve_hook_log_path(home_dir: Path | None = None) -> Path:
    """Return the path to Forge's hook error log (`~/.forge/hook.log`)."""
    base = (
        normalize_hook_path(home_dir)
        if home_dir is not None
        else (Path.home() / ".forge").resolve()
    )
    return base / "hook.log"


def append_hook_log(
    home_dir: Path | None,
    message: str,
    *,
    max_bytes: int = _MAX_HOOK_LOG_BYTES,
) -> Path:
    """Append a timestamped message to `hook.log` and cap file size at `max_bytes` (1 MB)."""
    log_path = resolve_hook_log_path(home_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry = f"[{stamp}] {message.rstrip()}\n"
    with log_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(entry)

    if max_bytes > 0 and log_path.stat().st_size > max_bytes:
        raw = log_path.read_bytes()
        keep_target = max(1, max_bytes // 2)
        if len(raw) > keep_target:
            sliced = raw[-keep_target:]
            nl_idx = sliced.find(b"\n")
            if nl_idx != -1 and nl_idx + 1 < len(sliced):
                sliced = sliced[nl_idx + 1 :]
            if len(sliced) > max_bytes:
                sliced = sliced[-max_bytes:]
            log_path.write_bytes(sliced)
    return log_path


def _is_pid_running(pid: int) -> bool:
    """Check whether a worker PID is currently alive across Windows and POSIX."""
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _acquire_hook_lock(lock_file: Path, *, stale_seconds: int = 60) -> bool:
    """Acquire `.git/forge-hook.lock` atomically, clearing locks older than `stale_seconds`."""
    for _ in range(2):
        if lock_file.exists():
            try:
                stat_res = lock_file.stat()
                age = time.time() - stat_res.st_mtime
                raw_pid = lock_file.read_text(encoding="utf-8", errors="replace").strip()
                lock_pid = int(raw_pid) if raw_pid.isdigit() else 0
                if 0 <= age < stale_seconds and _is_pid_running(lock_pid):
                    return False
                lock_file.unlink(missing_ok=True)
            except OSError:
                return False

        try:
            fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            continue
        except OSError:
            return False

        try:
            os.write(fd, f"{os.getpid()}\n".encode())
        finally:
            os.close(fd)
        return True
    return False


def build_hook_block(
    *,
    repo_root: Path,
    git_dir: Path,
    forge_cmd: list[str],
    project: str | None = None,
) -> str:
    """Build the marker-delimited shell block invoking Forge's detached Python hook runner."""
    _ = (repo_root, git_dir)
    quoted_cmd = " ".join(shlex.quote(part) for part in forge_cmd)
    run_args = "hook run . --detach"
    if project:
        run_args += f" --project {shlex.quote(project)}"

    lines = [
        _START_MARKER,
        f"{quoted_cmd} {run_args} </dev/null >/dev/null 2>&1 || true",
        _END_MARKER,
    ]
    return "\n".join(lines)


def launch_detached_hook_worker(
    repo_path: Path | str,
    *,
    project: str | None = None,
    home_dir: Path | None = None,
    db_path: Path | None = None,
    limit: int = 5,
) -> int:
    """Spawn a detached Python worker running `forge hook run` and return its PID."""
    resolved_repo = normalize_hook_repo_path(repo_path)
    resolved_home = normalize_hook_path(home_dir) if home_dir is not None else None
    resolved_db = normalize_hook_path(db_path) if db_path is not None else None
    resolved_limit = max(1, int(limit))

    cmd = [sys.executable, "-m", "forge.cli"]
    if resolved_home is not None:
        cmd.extend(["--home", str(resolved_home)])
    if resolved_db is not None:
        cmd.extend(["--db", str(resolved_db)])
    cmd.extend(["hook", "run", str(resolved_repo), "--limit", str(resolved_limit)])
    if project:
        cmd.extend(["--project", project])

    popen_kwargs: dict[str, object] = {
        "cwd": str(resolved_repo if resolved_repo.exists() else Path.cwd()),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        detached_flag = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group_flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = detached_flag | new_group_flag
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]
        return proc.pid
    except Exception as exc:
        repo_label = project or resolved_repo.name or str(resolved_repo)
        append_hook_log(
            resolved_home,
            f"ERROR spawning detached hook worker repo={repo_label}: {exc}\n"
            f"{traceback.format_exc()}",
        )
        raise


def normalize_hook_repo_path(repo_path: Path | str) -> Path:
    """Resolve hook repository path cleanly (treating `.` and `/c/...` safely)."""
    return normalize_hook_path(repo_path)


def run_hook_ingest(
    repo_path: Path | str,
    *,
    project: str | None = None,
    home_dir: Path | None = None,
    db_path: Path | None = None,
    limit: int = 5,
    stale_seconds: int = 60,
) -> bool:
    """Execute locked git ingestion in the worker process, logging errors."""
    resolved_input = normalize_hook_repo_path(repo_path)
    resolved_home = normalize_hook_path(home_dir) if home_dir is not None else None
    resolved_db = normalize_hook_path(db_path) if db_path is not None else None
    resolved_limit = max(1, int(limit))
    repo_label = project or resolved_input.name or str(resolved_input)

    try:
        repo_root, git_dir = _resolve_git_paths(resolved_input)
        repo_label = project or repo_root.name
    except Exception as exc:
        append_hook_log(
            resolved_home,
            f"ERROR resolving repository repo={repo_label}: {exc}\n{traceback.format_exc()}",
        )
        return False

    lock_file = git_dir / "forge-hook.lock"
    if not _acquire_hook_lock(lock_file, stale_seconds=stale_seconds):
        return False

    try:
        from forge.config import load_config
        from forge.services.memory_service import MemoryService

        cfg = load_config(home_dir=resolved_home, db_path=resolved_db)
        resolved_home = cfg.resolved_home()
        svc = MemoryService(cfg)
        svc.ingest_git(repo_root, project=project, limit=resolved_limit)
        return True
    except Exception as exc:
        append_hook_log(
            resolved_home,
            f"ERROR ingesting hook commit repo={repo_label}: {exc}\n{traceback.format_exc()}",
        )
        return False
    finally:
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass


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


def inspect_git_hook(repo_path: Path | str, *, stale_seconds: int = 60) -> HookStatus:
    """Inspect a local Git repository for Forge's post-commit hook and lock health."""
    resolved = normalize_hook_repo_path(repo_path)
    if not resolved.exists() or not resolved.is_dir():
        return HookStatus(
            repo_path=resolved,
            repo_root=None,
            hook_path=None,
            status="invalid_repo",
            error=f"Directory does not exist: {resolved}",
        )
    if not (resolved / ".git").exists():
        return HookStatus(
            repo_path=resolved,
            repo_root=None,
            hook_path=None,
            status="invalid_repo",
            error=f"Directory does not contain .git: {resolved}",
        )

    try:
        repo_root, git_dir = _resolve_git_paths(resolved)
    except Exception as exc:
        return HookStatus(
            repo_path=resolved,
            repo_root=None,
            hook_path=None,
            status="invalid_repo",
            error=str(exc),
        )

    hook_path = git_dir / "hooks" / "post-commit"
    lock_path = git_dir / "forge-hook.lock"
    stale_lock = False
    if lock_path.exists():
        try:
            age = time.time() - lock_path.stat().st_mtime
            raw_pid = lock_path.read_text(encoding="utf-8", errors="replace").strip()
            pid = int(raw_pid) if raw_pid.isdigit() else 0
            stale_lock = age >= stale_seconds or not _is_pid_running(pid)
        except OSError:
            stale_lock = True

    if not hook_path.exists():
        return HookStatus(
            repo_path=resolved,
            repo_root=repo_root,
            hook_path=hook_path,
            status="none",
            stale_lock=stale_lock,
        )

    text = hook_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    block_match = _BLOCK_RE.search(text)
    stripped_other = _BLOCK_RE.sub("\n", text).strip()
    has_other_hooks = any(
        ln.strip() and not ln.strip().startswith("#!") for ln in stripped_other.splitlines()
    )

    if block_match:
        block_body = block_match.group(0)
        preview_lines = [
            ln.strip()
            for ln in block_body.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        preview = preview_lines[0] if preview_lines else ""
        status = "detached" if ("hook run" in block_body and "--detach" in block_body) else "legacy"
        return HookStatus(
            repo_path=resolved,
            repo_root=repo_root,
            hook_path=hook_path,
            status=status,
            stale_lock=stale_lock,
            has_other_hooks=has_other_hooks,
            command_preview=preview,
        )

    # Fallback detection if older un-delimited Forge invocation exists
    if ("forge-vault" in text or "forge" in text) and "hook run" in text:
        status = "detached" if "--detach" in text else "legacy"
        return HookStatus(
            repo_path=resolved,
            repo_root=repo_root,
            hook_path=hook_path,
            status=status,
            stale_lock=stale_lock,
            has_other_hooks=has_other_hooks,
        )

    return HookStatus(
        repo_path=resolved,
        repo_root=repo_root,
        hook_path=hook_path,
        status="none",
        stale_lock=stale_lock,
        has_other_hooks=has_other_hooks,
    )
