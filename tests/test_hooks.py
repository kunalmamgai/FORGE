"""Tests for Windows-hardened git post-commit hook install, uninstall, and lock behavior."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from typer.testing import CliRunner

from forge.cli import app
from forge.ingest.hooks import install_git_hook, resolve_forge_command, uninstall_git_hook

runner = CliRunner()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_hook_install_preserves_existing_and_uses_posix_hardening(tmp_path: Path) -> None:
    repo = tmp_path / "my app repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Kunal Dev")
    _git(repo, "config", "user.email", "kunal@example.com")

    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "post-commit"
    hook_path.write_text("#!/bin/sh\necho user-hook-ran\n", encoding="utf-8")

    home = tmp_path / ".forge_hook"
    db = home / "forge.db"
    res = install_git_hook(repo, project="hook-proj", home_dir=home, db_path=db)
    assert res.installed is True
    assert res.preserved_existing is True

    raw_bytes = hook_path.read_bytes()
    assert b"\r\n" not in raw_bytes  # Must be LF-only for Git Bash
    script = raw_bytes.decode("utf-8")
    assert "echo user-hook-ran" in script
    assert "# >>> forge-post-commit >>>" in script
    assert "</dev/null >/dev/null 2>&1 &" in script
    assert "forge-hook.lock" in script
    assert "60" in script  # 60s stale-lock check
    assert "trap 'rm -f \"$LOCK_FILE\"' EXIT INT TERM" in script

    cmd_parts = resolve_forge_command(home_dir=home, db_path=db)
    assert cmd_parts[0] in script
    if os.name == "nt":
        assert not cmd_parts[0].startswith("C:\\")
        assert cmd_parts[0].startswith("/")

    # Re-installing must not duplicate the Forge block
    install_git_hook(repo, project="hook-proj", home_dir=home, db_path=db)
    assert hook_path.read_text(encoding="utf-8").count("# >>> forge-post-commit >>>") == 1

    # Uninstalling removes only Forge block and preserves user hook
    unres = uninstall_git_hook(repo)
    assert unres.preserved_existing is True
    remaining = hook_path.read_text(encoding="utf-8")
    assert "echo user-hook-ran" in remaining
    assert "# >>> forge-post-commit >>>" not in remaining

    # If no user hook existed, uninstall removes post-commit file completely
    hook_path.write_text("#!/bin/sh\n", encoding="utf-8")
    install_git_hook(repo)
    uninstall_git_hook(repo)
    assert not hook_path.exists()


def test_cli_hook_install_and_non_blocking_git_commit_execution(tmp_path: Path) -> None:
    repo = tmp_path / "hooked-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Kunal Dev")
    _git(repo, "config", "user.email", "kunal@example.com")

    home = tmp_path / ".forge_home"
    db = home / "forge.db"
    assert runner.invoke(app, ["--home", str(home), "--db", str(db), "init"]).exit_code == 0
    cfg_file = home / "config.toml"
    cfg_file.write_text(
        cfg_file.read_text(encoding="utf-8").replace('provider = "fastembed"', 'provider = "none"'),
        encoding="utf-8",
    )

    inst = runner.invoke(
        app,
        ["--home", str(home), "--db", str(db), "hook", "install", str(repo), "--project", "hooked"],
    )
    assert inst.exit_code == 0, inst.output

    # Create a stale lockfile (>60s old) to verify stale-lock recovery works on real commit
    lock_file = repo / ".git" / "forge-hook.lock"
    lock_file.write_text("999999\n", encoding="utf-8")
    stale_time = time.time() - 120
    os.utime(lock_file, (stale_time, stale_time))

    (repo / "main.py").write_text("print('hook test')\n", encoding="utf-8")
    _git(repo, "add", "main.py")

    t0 = time.perf_counter()
    _git(repo, "commit", "-m", "feat: add main entrypoint via hook")
    elapsed = time.perf_counter() - t0
    assert elapsed < 5.0  # Non-blocking background execution

    # Wait briefly for background process when running in an environment with sh/git-bash
    if shutil.which("git"):
        deadline = time.time() + 10.0
        found = False
        while time.time() < deadline:
            res = runner.invoke(
                app,
                ["--home", str(home), "--db", str(db), "search", "main entrypoint", "--json"],
            )
            if res.exit_code == 0 and "main entrypoint" in res.output:
                found = True
                break
            time.sleep(0.25)
        assert found, "Background post-commit hook did not ingest commit within 10s"

    uninst = runner.invoke(app, ["hook", "uninstall", str(repo)])
    assert uninst.exit_code == 0
