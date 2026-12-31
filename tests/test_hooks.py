"""Tests for Windows-hardened git post-commit hook install, uninstall, and lock behavior."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from typer.testing import CliRunner

from forge.cli import app
from forge.ingest.hooks import (
    append_hook_log,
    install_git_hook,
    launch_detached_hook_worker,
    resolve_forge_command,
    resolve_hook_log_path,
    run_hook_ingest,
    uninstall_git_hook,
)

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
    assert "hook run . --detach" in script
    assert "--project hook-proj" in script or "--project 'hook-proj'" in script
    assert "</dev/null >/dev/null 2>&1 || true" in script

    cmd_parts = resolve_forge_command(home_dir=home, db_path=db)
    assert cmd_parts[0] in script
    if os.name == "nt":
        assert not cmd_parts[0].startswith("C:\\")
        assert "/c/" not in script.lower()
        assert "/d/" not in script.lower()
        assert ":/" in cmd_parts[0]  # Native forward-slash path safe under MSYS_NO_PATHCONV=1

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
    assert (
        runner.invoke(
            app,
            [
                "--home",
                str(home),
                "--db",
                str(db),
                "init",
                "--skip-mcp",
                "--skip-hook",
                "--import-commits",
                "0",
            ],
        ).exit_code
        == 0
    )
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


def test_detached_hook_worker_lock_and_hook_log_cap(
    tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_path / "worker-repo"
    repo.mkdir()
    _git(repo, "init")
    home = tmp_path / ".forge_worker_home"
    db = home / "forge.db"

    captured_calls: list[dict] = []

    class _FakeProc:
        pid = 4242

    def _fake_popen(cmd, **kwargs):  # noqa: ANN001, ANN202
        captured_calls.append({"cmd": cmd, "kwargs": kwargs})
        return _FakeProc()

    monkeypatch.setattr("forge.ingest.hooks.subprocess.Popen", _fake_popen)
    pid = launch_detached_hook_worker(repo, project="demo-proj", home_dir=home, db_path=db)
    assert pid == 4242
    assert len(captured_calls) == 1
    kw = captured_calls[0]["kwargs"]
    assert kw["stdin"] == subprocess.DEVNULL
    assert kw["stdout"] == subprocess.DEVNULL
    assert kw["stderr"] == subprocess.DEVNULL
    assert kw["close_fds"] is True
    if os.name == "nt":
        assert kw["creationflags"] == (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        assert kw["start_new_session"] is True

    # Active lock owned by current live PID must skip duplicate concurrent hook execution
    lock_file = repo / ".git" / "forge-hook.lock"
    lock_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    assert run_hook_ingest(repo, home_dir=home, db_path=db) is False
    assert lock_file.exists()
    lock_file.unlink()
    assert "--limit" in captured_calls[0]["cmd"]
    assert "5" in captured_calls[0]["cmd"]

    # Errors in hook worker must be logged to ~/.forge/hook.log with timestamp and repo name
    missing_repo = tmp_path / "not-a-git-repo"
    missing_repo.mkdir()
    assert run_hook_ingest(missing_repo, project="broken-repo", home_dir=home, db_path=db) is False
    log_path = resolve_hook_log_path(home)
    assert log_path.exists()
    log_text = log_path.read_text(encoding="utf-8")
    assert "repo=broken-repo" in log_text
    assert "ERROR" in log_text

    # Hook log size cap truncates oversized logs cleanly
    for idx in range(60):
        append_hook_log(home, f"entry-{idx} " + ("x" * 120), max_bytes=1024)
    assert log_path.stat().st_size <= 1024


def test_hook_ingest_captures_burst_commits_with_limit_5(tmp_path: Path) -> None:
    repo = tmp_path / "burst-repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Kunal Dev")
    _git(repo, "config", "user.email", "kunal@example.com")

    home = tmp_path / ".forge_burst"
    db = home / "forge.db"
    assert (
        runner.invoke(
            app,
            [
                "--home",
                str(home),
                "--db",
                str(db),
                "init",
                "--skip-mcp",
                "--skip-hook",
                "--import-commits",
                "0",
            ],
        ).exit_code
        == 0
    )
    cfg_file = home / "config.toml"
    cfg_file.write_text(
        cfg_file.read_text(encoding="utf-8").replace('provider = "fastembed"', 'provider = "none"'),
        encoding="utf-8",
    )

    for idx in range(1, 4):
        (repo / f"file_{idx}.py").write_text(f"val = {idx}\n", encoding="utf-8")
        _git(repo, "add", f"file_{idx}.py")
        _git(repo, "commit", "-m", f"feat: burst commit {idx}")

    # Default limit=5 captures all 3 rapid commits in one hook run and deduplicates on re-run
    assert run_hook_ingest(repo, project="burst-repo", home_dir=home, db_path=db) is True
    assert run_hook_ingest(repo, project="burst-repo", home_dir=home, db_path=db) is True

    res = runner.invoke(
        app,
        ["--home", str(home), "--db", str(db), "search", "burst commit", "--json"],
    )
    assert res.exit_code == 0
    items = json.loads(res.output)
    titles = {item["title"] for item in items}
    assert titles == {
        "feat: burst commit 1",
        "feat: burst commit 2",
        "feat: burst commit 3",
    }


def test_hook_resolution_prefers_forge_vault_binary(tmp_path: Path, monkeypatch) -> None:
    import sys

    from forge.ingest.hooks import inspect_git_hook

    fake_bin_dir = tmp_path / "venv_bin"
    fake_bin_dir.mkdir()
    fake_py = fake_bin_dir / ("python.exe" if os.name == "nt" else "python")
    fake_py.write_text("", encoding="utf-8")
    fake_fv = fake_bin_dir / ("forge-vault.exe" if os.name == "nt" else "forge-vault")
    fake_fv.write_text("", encoding="utf-8")
    fake_legacy = fake_bin_dir / ("forge.exe" if os.name == "nt" else "forge")
    fake_legacy.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(sys, "argv", ["pytest"])
    cmd = resolve_forge_command()
    assert Path(cmd[0]).name == fake_fv.name

    repo = tmp_path / "fv-hook-repo"
    repo.mkdir()
    _git(repo, "init")
    hook_file = repo / ".git" / "hooks" / "post-commit"
    hook_file.parent.mkdir(parents=True, exist_ok=True)
    hook_file.write_text(
        "#!/bin/sh\nforge-vault hook run . --detach </dev/null >/dev/null 2>&1 || true\n",
        encoding="utf-8",
    )
    assert inspect_git_hook(repo).status == "detached"
