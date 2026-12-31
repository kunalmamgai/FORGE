"""Clean-machine isolated E2E smoke test for an installed forge-vault wheel."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path


def _default_expected_version() -> str:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not pyproject.exists():
        raise RuntimeError(
            f"Could not find {pyproject}; pass --expected-version explicitly."
        )
    with pyproject.open("rb") as fh:
        data = tomllib.load(fh)
    version = str(data.get("project", {}).get("version") or "").strip()
    if not version:
        raise RuntimeError(f"Missing [project].version in {pyproject}")
    return version


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _git(repo: Path, *args: str, env: dict[str, str]) -> str:
    return _run(["git", "-C", str(repo), *args], env=env).stdout.strip()


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    origin: str | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if origin:
        headers["Origin"] = origin
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return int(resp.status), json.loads(resp.read().decode("utf-8"))


def run_smoke(cli_exe: str, python_exe: str, expected_version: str) -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        fake_home = tmp_dir / "home"
        fake_home.mkdir()

        base_env = os.environ.copy()
        base_env.pop("FORGE_HOME", None)
        base_env.pop("FORGE_DB", None)
        base_env.pop("FORGE_EMBEDDING_PROVIDER", None)
        base_env["HOME"] = str(fake_home)
        base_env["USERPROFILE"] = str(fake_home)

        # 1. Verify CLI version
        ver_proc = _run([cli_exe, "--version"], env=base_env)
        if expected_version not in ver_proc.stdout:
            raise AssertionError(
                f"Expected version '{expected_version}' in --version output, "
                f"got: {ver_proc.stdout!r}"
            )

        # 2. Verify default config loads cleanly with ZERO embedding env override
        _run(
            [
                python_exe,
                "-c",
                (
                    "from forge.config import load_config; "
                    "cfg = load_config(); "
                    "assert cfg.embedding.provider == 'fastembed', cfg.embedding.provider; "
                    "assert cfg.retrieval.rrf_k == 25, cfg.retrieval.rrf_k"
                ),
            ],
            env=base_env,
        )

        # 3. Prepare sample IDE MCP config + sample git repo
        offline_env = dict(base_env)
        offline_env["FORGE_EMBEDDING_PROVIDER"] = "none"

        ag_cfg = fake_home / ".gemini" / "antigravity" / "mcp_config.json"
        ag_cfg.parent.mkdir(parents=True)
        ag_cfg.write_text(
            json.dumps({"mcpServers": {"existing": {"command": "echo"}}}, indent=2),
            encoding="utf-8",
        )

        repo = tmp_dir / "sample-repo"
        repo.mkdir()
        _git(repo, "init", env=offline_env)
        _git(repo, "config", "user.name", "Smoke Test", env=offline_env)
        _git(repo, "config", "user.email", "smoke@example.com", env=offline_env)

        (repo / "webhook.py").write_text("def handle(): return True\n", encoding="utf-8")
        _git(repo, "add", "webhook.py", env=offline_env)
        _git(repo, "commit", "-m", "feat: handle webhook verification", env=offline_env)

        (repo / "retry.py").write_text("def retry(): return 1\n", encoding="utf-8")
        _git(repo, "add", "retry.py", env=offline_env)
        _git(repo, "commit", "-m", "fix: retry backoff on transient errors", env=offline_env)

        # 4. Run forge-vault init end-to-end
        init_proc = _run(
            [cli_exe, "init", "--repo", str(repo), "--import-commits", "25"],
            env=offline_env,
        )
        assert "Forge Initialized" in init_proc.stdout, init_proc.stdout
        assert "Auto-imported commit" in init_proc.stdout, init_proc.stdout

        backups = list(ag_cfg.parent.glob("mcp_config.json.*.bak"))
        assert backups, "Expected timestamped .bak MCP backup file"
        merged_cfg = json.loads(ag_cfg.read_text(encoding="utf-8"))
        assert "existing" in merged_cfg["mcpServers"]
        assert "forge" in merged_cfg["mcpServers"]

        hook_file = repo / ".git" / "hooks" / "post-commit"
        assert hook_file.exists(), "Expected installed post-commit hook"
        assert "hook run . --detach" in hook_file.read_text(encoding="utf-8")

        repos_json = fake_home / ".forge" / "repos.json"
        assert repos_json.exists(), "Expected repos.json registration"
        assert "sample-repo" in repos_json.read_text(encoding="utf-8")

        # 5. Add an approved file-linked memory, mutate file -> verify [STALE] triggers
        _run(
            [
                cli_exe,
                "add",
                "--title",
                "Webhook HMAC verification ordering",
                "--type",
                "bug",
                "--project",
                "sample-repo",
                "--evidence",
                "file:webhook.py",
                "--happened",
                "Signature validation timed out under load.",
                "--fix",
                "Verify HMAC before acquiring locks.",
                "--outcome",
                "solved",
                "Always verify HMAC before taking distributed locks.",
            ],
            env=offline_env,
        )

        # Bypass post-commit hook on mutation commit so no detached child locks the temp DB
        (repo / "webhook.py").write_text(
            "def handle(): return True\n# touched\n", encoding="utf-8"
        )
        _git(repo, "add", "webhook.py", env=offline_env)
        _git(
            repo,
            "-c",
            "core.hooksPath=__disabled__",
            "commit",
            "-m",
            "chore: adjust webhook tolerance",
            env=offline_env,
        )

        search_proc = _run([cli_exe, "search", "Webhook HMAC"], env=offline_env)
        assert "[STALE]" in search_proc.stdout, (
            f"Expected [STALE] badge in CLI search output, got:\n{search_proc.stdout}"
        )

        # 6. Seed one draft memory cleanly so we can exercise POST /api/drafts/bulk
        seed_proc = _run(
            [
                python_exe,
                "-c",
                (
                    "from forge.config import load_config; "
                    "from forge.db.models import MemoryStatus, MemoryType, Outcome; "
                    "from forge.ingest.normalize import ParsedMemoryDraft; "
                    "from forge.services.memory_service import MemoryService; "
                    "svc = MemoryService(load_config()); "
                    "res = svc.add_memory(ParsedMemoryDraft("
                    "title='Retry jitter for idempotent API calls', "
                    "raw_content='Add bounded jitter backoff.', "
                    "memory_type=MemoryType.LEARNING.value, "
                    "project='sample-repo', "
                    "fix='Add jitter.', "
                    "outcome=Outcome.SOLVED.value"
                    "), status=MemoryStatus.DRAFT.value); "
                    "mid = res.hydrated.memory.id; "
                    "svc.db.engine.dispose(); "
                    "print(mid)"
                ),
            ],
            env=offline_env,
        )
        draft_id = seed_proc.stdout.strip().splitlines()[-1].strip()
        assert draft_id

        # 7. Boot forge-vault serve on an ephemeral port and verify UI + APIs
        port = _free_port()
        srv_proc = subprocess.Popen(
            [cli_exe, "serve", "--host", "127.0.0.1", "--port", str(port)],
            env=offline_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            origin = f"http://127.0.0.1:{port}"
            ready = False
            for _ in range(50):
                try:
                    status, _ = _http_json(f"{origin}/health")
                    if status == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.2)
            assert ready, "forge-vault serve failed to become healthy"

            with urllib.request.urlopen(f"{origin}/", timeout=10) as resp:
                assert resp.status == 200
                html = resp.read().decode("utf-8")
                assert "Forge" in html and "Drafts" in html

            status_vault, health = _http_json(f"{origin}/api/health/vault")
            assert status_vault == 200
            assert health["version"] == expected_version, health
            assert health["approved"] >= 3, health
            assert health["drafts"] >= 1, health

            status_stale, stale_info = _http_json(f"{origin}/api/health/stale")
            assert status_stale == 200
            assert stale_info["count"] >= 1, stale_info

            status_bulk, bulk_res = _http_json(
                f"{origin}/api/drafts/bulk",
                method="POST",
                payload={"memory_ids": [draft_id], "action": "approve"},
                origin=origin,
            )
            assert status_bulk == 200
            assert draft_id in bulk_res["processed"], bulk_res
        finally:
            srv_proc.terminate()
            try:
                srv_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                srv_proc.kill()
                srv_proc.wait(timeout=5)

    print(f"Clean-machine smoke verification passed for {cli_exe} (v{expected_version}).")


def run_clean_wheel_install(wheel_dir: Path, expected_version: str) -> None:
    """Create a fresh isolated venv, install only the built wheel, and run E2E checks."""
    wheels = sorted(wheel_dir.glob("*.whl"))
    if not wheels:
        raise RuntimeError(f"No .whl artifacts found in {wheel_dir}")
    wheel_path = wheels[0]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as venv_tmp:
        venv_dir = Path(venv_tmp) / "clean-venv"
        _run([sys.executable, "-m", "venv", str(venv_dir)], env=os.environ.copy())

        scripts_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        venv_python = scripts_dir / ("python.exe" if os.name == "nt" else "python")
        venv_pip = scripts_dir / ("pip.exe" if os.name == "nt" else "pip")
        cli_name = "forge-vault.exe" if os.name == "nt" else "forge-vault"
        venv_cli = scripts_dir / cli_name

        _run([str(venv_pip), "install", str(wheel_path)], env=os.environ.copy())
        assert venv_cli.exists(), f"Expected installed entrypoint at {venv_cli}"
        run_smoke(str(venv_cli), str(venv_python), expected_version)


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean-machine E2E smoke test for forge-vault.")
    parser.add_argument(
        "--wheel-dir",
        type=Path,
        default=None,
        help="Optional directory containing a built .whl to install into a fresh isolated venv.",
    )
    parser.add_argument(
        "--cli",
        default=shutil.which("forge-vault") or "",
        help="Path to installed forge-vault CLI executable.",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python executable inside the clean virtual environment.",
    )
    parser.add_argument(
        "--expected-version",
        default=None,
        help="Expected version (defaults to project.version in pyproject.toml).",
    )
    args = parser.parse_args()
    expected_version = (args.expected_version or "").strip() or _default_expected_version()
    if args.wheel_dir is not None:
        run_clean_wheel_install(args.wheel_dir, expected_version)
        return
    if not args.cli:
        raise RuntimeError("Could not locate forge-vault executable; pass --cli explicitly.")
    run_smoke(args.cli, args.python, expected_version)


if __name__ == "__main__":
    main()
