"""End-to-end CLI tests and retrieval evaluation harness tests."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from forge import __version__
from forge.cli import app
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.services.eval import run_eval_file
from forge.services.memory_service import MemoryService

runner = CliRunner()


def test_cli_version_flag() -> None:
    res_long = runner.invoke(app, ["--version"])
    assert res_long.exit_code == 0
    assert res_long.output.strip() == f"forge-vault {__version__}"
    assert "0.4.0" in res_long.output

    res_short = runner.invoke(app, ["-V"])
    assert res_short.exit_code == 0
    assert res_short.output.strip() == f"forge-vault {__version__}"


def test_cli_init_escapes_git_root_in_summary(tmp_path: Path, monkeypatch) -> None:
    git_root = tmp_path / "[red]repo"
    monkeypatch.setattr("forge.cli._detect_git_root", lambda _repo: git_root)

    result = runner.invoke(
        app,
        [
            "--home",
            str(tmp_path / ".forge"),
            "init",
            "--skip-mcp",
            "--skip-hook",
            "--import-commits",
            "0",
        ],
    )

    assert result.exit_code == 0, result.output
    assert f"Git Hook:       skipped (--skip-hook) [{git_root}]" in result.output


def test_cli_daily_workflow(tmp_path: Path) -> None:
    home_dir = tmp_path / ".forge_cli"
    db_path = home_dir / "forge.db"
    base_args = ["--home", str(home_dir), "--db", str(db_path)]

    # Switch config to 'none' embedding in test CLI so no model download happens in unit tests
    res_init = runner.invoke(
        app,
        [*base_args, "init", "--skip-mcp", "--skip-hook", "--import-commits", "0"],
    )
    assert res_init.exit_code == 0, res_init.output
    cfg_file = home_dir / "config.toml"
    cfg_text = cfg_file.read_text(encoding="utf-8").replace(
        'provider = "fastembed"', 'provider = "none"'
    )
    cfg_file.write_text(cfg_text, encoding="utf-8")

    res_add = runner.invoke(
        app,
        [
            *base_args,
            "add",
            "Client closed socket on JWT refresh causing reconnect storm.",
            "--title",
            "WebSocket reconnect storm",
            "--type",
            "bug",
            "--project",
            "realtime-dashboard",
            "--tech",
            "FastAPI,WebSocket,JWT",
            "--tag",
            "auth",
            "--evidence",
            "commit:3f8a2c1",
            "--fix",
            "Added refresh mutex and exponential backoff",
            "--lesson",
            "Treat auth refresh as a distributed-systems event",
            "--outcome",
            "solved",
        ],
    )
    assert res_add.exit_code == 0, res_add.output
    assert "Saved memory" in res_add.output

    res_search = runner.invoke(
        app,
        [*base_args, "search", "WebSocket reconnect", "--json"],
    )
    assert res_search.exit_code == 0, res_search.output
    parsed = json.loads(res_search.output)
    assert len(parsed) == 1
    assert parsed[0]["title"] == "WebSocket reconnect storm"

    res_ask = runner.invoke(app, [*base_args, "ask", "What did I learn about auth?"])
    assert res_ask.exit_code == 0, res_ask.output
    assert "distributed-systems event" in res_ask.output

    res_tl = runner.invoke(app, [*base_args, "timeline", "realtime-dashboard"])
    assert res_tl.exit_code == 0, res_tl.output
    assert "WebSocket reconnect storm" in res_tl.output

    res_skills = runner.invoke(app, [*base_args, "skills", "--weak"])
    assert res_skills.exit_code == 0, res_skills.output
    assert "FastAPI" in res_skills.output

    res_stats = runner.invoke(app, [*base_args, "stats"])
    assert res_stats.exit_code == 0, res_stats.output
    assert "100.0%" in res_stats.output


def test_eval_harness_computes_hit_at_5_and_mrr(
    forge_service: MemoryService, tmp_path: Path
) -> None:
    m1 = forge_service.add_memory(
        ParsedMemoryDraft(
            title="PostgreSQL deadlock during batch upsert",
            raw_content="Sorted row keys before transaction upsert to remove lock cycle.",
            project="billing-api",
            evidence=[parse_evidence_spec("commit:aa11bb2", "billing-api")],
        )
    ).hydrated.memory.id
    m2 = forge_service.add_memory(
        ParsedMemoryDraft(
            title="React hydration mismatch on timezone formatting",
            raw_content="Rendered timestamps in UTC consistently on server and client.",
            project="web-app",
            evidence=[parse_evidence_spec("pr:#88", "web-app")],
        )
    ).hydrated.memory.id

    eval_path = tmp_path / "eval.json"
    eval_path.write_text(
        json.dumps(
            [
                {"query": "Postgres deadlock batch upsert", "expected_memory_ids": [m1]},
                {"query": "React hydration timezone mismatch", "expected_memory_ids": [m2]},
            ]
        ),
        encoding="utf-8",
    )

    report = run_eval_file(forge_service.retriever, eval_path)
    assert report.total_cases == 2
    assert report.hit_at_1 == 1.0
    assert report.hit_at_5 == 1.0
    assert report.hit_at_10 == 1.0
    assert report.mrr == 1.0
    assert report.evidence_rate == 1.0


def test_autostart_dry_run_and_temp_startup_dir(tmp_path: Path, monkeypatch) -> None:
    import shutil

    from forge.services.autostart import (
        autostart_status,
        install_autostart,
        resolve_global_forge_executable,
        uninstall_autostart,
    )

    fake_vault_bin = tmp_path / "forge-vault"
    fake_vault_bin.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: str(fake_vault_bin) if name == "forge-vault" else None,
    )
    assert resolve_global_forge_executable() == [str(fake_vault_bin.resolve())]

    startup_dir = tmp_path / "Startup"
    spaced_exe = str(tmp_path / "Program Files" / "Forge Tools" / "forge.exe")

    dry = install_autostart(
        port=8765,
        startup_dir=startup_dir,
        platform_name="win32",
        forge_cmd=[spaced_exe],
        dry_run=True,
    )
    assert dry.dry_run is True
    assert not dry.launcher_path.exists()
    assert f'""{spaced_exe}"" serve --host 127.0.0.1 --port 8765' in dry.launcher_content
    assert ", 0, False" in dry.launcher_content

    installed = install_autostart(
        port=8765,
        startup_dir=startup_dir,
        platform_name="win32",
        forge_cmd=[spaced_exe],
        dry_run=False,
    )
    assert installed.installed is True
    assert installed.launcher_path.exists()

    st_up = autostart_status(
        port=8765,
        startup_dir=startup_dir,
        platform_name="win32",
        forge_cmd=[spaced_exe],
        listening_probe=lambda _h, _p: True,
    )
    assert st_up.installed is True
    assert st_up.listening is True

    posix_dry = install_autostart(
        port=8765,
        startup_dir=tmp_path / "systemd",
        platform_name="linux",
        forge_cmd=["/usr/local/bin/forge"],
        dry_run=True,
    )
    assert posix_dry.launcher_path.name == "forge-serve.service"
    expected_exec = "ExecStart=/usr/local/bin/forge serve --host 127.0.0.1 --port 8765"
    assert expected_exec in posix_dry.launcher_content

    removed = uninstall_autostart(
        port=8765,
        startup_dir=startup_dir,
        platform_name="win32",
        dry_run=False,
    )
    assert removed.installed is False
    assert not installed.launcher_path.exists()

    cli_dry = runner.invoke(app, ["autostart", "install", "--port", "8765", "--dry-run"])
    assert cli_dry.exit_code == 0, cli_dry.output
    assert "Dry Run" in cli_dry.output

    cli_status = runner.invoke(app, ["autostart", "status", "--port", "65432"])
    assert cli_status.exit_code == 0, cli_status.output
    assert "Startup launcher" in cli_status.output
    assert "65432" in cli_status.output
