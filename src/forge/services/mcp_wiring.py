"""Safe auto-detection and JSON merge wiring for local MCP clients."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forge.services.autostart import resolve_global_forge_executable
from forge.services.repo_registry import atomic_write_json

VALID_MCP_CLIENT_CHOICES = ("auto", "antigravity", "cursor", "claude", "none")


@dataclass
class McpClientResult:
    """Outcome of configuring one IDE/agent MCP configuration file."""

    client: str
    config_path: Path
    status: str  # "configured" | "already_configured" | "skipped" | "would_configure" | "error"
    backup_path: Path | None = None
    detail: str = ""


def _resolve_client_paths(user_home: Path) -> dict[str, tuple[Path, bool]]:
    """Return `{client_name: (config_path, detected_on_disk)}`."""
    ag_path = user_home / ".gemini" / "antigravity" / "mcp_config.json"
    ag_detected = ag_path.exists() or ag_path.parent.exists()

    cursor_path = user_home / ".cursor" / "mcp.json"
    cursor_detected = cursor_path.exists() or cursor_path.parent.exists()

    claude_path = user_home / ".claude.json"
    claude_detected = claude_path.exists()

    return {
        "antigravity": (ag_path, ag_detected),
        "cursor": (cursor_path, cursor_detected),
        "claude": (claude_path, claude_detected),
    }


def _build_forge_mcp_entry(
    *,
    home_dir: Path | None = None,
    db_path: Path | None = None,
    forge_cmd: list[str] | None = None,
) -> dict[str, Any]:
    base_cmd = list(forge_cmd) if forge_cmd else resolve_global_forge_executable()
    args = [*base_cmd[1:]]
    if home_dir is not None:
        args.extend(["--home", str(home_dir.expanduser().resolve())])
    if db_path is not None:
        args.extend(["--db", str(db_path.expanduser().resolve())])
    args.append("mcp")
    return {
        "command": base_cmd[0],
        "args": args,
    }


def _backup_existing_file(path: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.{stamp}.bak")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.{stamp}-{suffix}.bak")
        suffix += 1
    shutil.copy2(path, candidate)
    return candidate


def configure_mcp_clients(
    *,
    clients: str = "auto",
    user_home: Path | None = None,
    home_dir: Path | None = None,
    db_path: Path | None = None,
    forge_cmd: list[str] | None = None,
    dry_run: bool = False,
) -> list[McpClientResult]:
    """Detect installed MCP clients, back up existing JSON configs, and wire `forge`."""
    norm_choice = (clients or "auto").strip().lower()
    if norm_choice not in VALID_MCP_CLIENT_CHOICES:
        raise ValueError(
            f"Unsupported --mcp-clients '{clients}'. "
            f"Choose from: {', '.join(VALID_MCP_CLIENT_CHOICES)}."
        )
    if norm_choice == "none":
        return []

    resolved_user_home = (user_home or Path.home()).expanduser().resolve()
    targets = _resolve_client_paths(resolved_user_home)
    selected = list(targets.keys()) if norm_choice == "auto" else [norm_choice]
    entry = _build_forge_mcp_entry(home_dir=home_dir, db_path=db_path, forge_cmd=forge_cmd)

    results: list[McpClientResult] = []
    for client_name in selected:
        cfg_path, detected = targets[client_name]
        if norm_choice == "auto" and not detected:
            results.append(
                McpClientResult(
                    client=client_name,
                    config_path=cfg_path,
                    status="skipped",
                    detail="Client directory/config not detected.",
                )
            )
            continue

        existing_data: dict[str, Any] = {}
        file_existed = cfg_path.exists()
        if file_existed:
            raw_text = cfg_path.read_text(encoding="utf-8", errors="replace").strip()
            if raw_text:
                try:
                    parsed = json.loads(raw_text)
                except json.JSONDecodeError as exc:
                    results.append(
                        McpClientResult(
                            client=client_name,
                            config_path=cfg_path,
                            status="error",
                            detail=f"Malformed JSON ({exc.msg}); left untouched.",
                        )
                    )
                    continue
                if not isinstance(parsed, dict):
                    results.append(
                        McpClientResult(
                            client=client_name,
                            config_path=cfg_path,
                            status="error",
                            detail="Top-level JSON value is not an object; left untouched.",
                        )
                    )
                    continue
                existing_data = parsed

        servers = existing_data.get("mcpServers")
        if servers is None:
            servers = {}
        elif not isinstance(servers, dict):
            results.append(
                McpClientResult(
                    client=client_name,
                    config_path=cfg_path,
                    status="error",
                    detail="Existing 'mcpServers' is not a JSON object; left untouched.",
                )
            )
            continue

        if servers.get("forge") == entry:
            results.append(
                McpClientResult(
                    client=client_name,
                    config_path=cfg_path,
                    status="already_configured",
                    detail="Existing `forge` MCP entry already matches.",
                )
            )
            continue

        if dry_run:
            results.append(
                McpClientResult(
                    client=client_name,
                    config_path=cfg_path,
                    status="would_configure",
                    detail=f"Would wire command `{entry['command']}` (with backup if existing).",
                )
            )
            continue

        backup_path = _backup_existing_file(cfg_path) if file_existed else None
        merged_servers = dict(servers)
        merged_servers["forge"] = entry
        updated = dict(existing_data)
        updated["mcpServers"] = merged_servers
        atomic_write_json(cfg_path, updated)

        results.append(
            McpClientResult(
                client=client_name,
                config_path=cfg_path,
                status="configured",
                backup_path=backup_path,
                detail=f"Wired `forge` via `{entry['command']}`.",
            )
        )

    return results
