"""End-to-end CLI tests and retrieval evaluation harness tests."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from forge.cli import app
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec
from forge.services.eval import run_eval_file
from forge.services.memory_service import MemoryService

runner = CliRunner()


def test_cli_daily_workflow(tmp_path: Path) -> None:
    home_dir = tmp_path / ".forge_cli"
    db_path = home_dir / "forge.db"
    base_args = ["--home", str(home_dir), "--db", str(db_path)]

    # Switch config to 'none' embedding in test CLI so no model download happens in unit tests
    res_init = runner.invoke(app, [*base_args, "init"])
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
