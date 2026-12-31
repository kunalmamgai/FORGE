"""Cross-platform background autostart helper for `forge serve`."""

from __future__ import annotations

import os
import shutil
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from forge.config import ServerConfig


@dataclass
class AutostartStatus:
    """Current background launcher installation and localhost port state."""

    platform: str
    installed: bool
    launcher_path: Path
    host: str
    port: int
    listening: bool
    command_preview: str
    launcher_content: str = ""


@dataclass
class AutostartResult:
    """Result from installing or uninstalling Forge background autostart."""

    platform: str
    action: str  # "install" | "uninstall"
    installed: bool
    dry_run: bool
    launcher_path: Path
    host: str
    port: int
    command_preview: str
    launcher_content: str = ""


def _resolve_platform(platform_name: str | None = None) -> str:
    if platform_name:
        return platform_name.strip().lower()
    if os.name == "nt" or sys.platform.startswith("win"):
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def resolve_global_forge_executable() -> list[str]:
    """Resolve active Forge CLI binary (`forge-vault` preferred over `forge` / `-m forge.cli`)."""
    if sys.argv:
        raw_arg0 = str(sys.argv[0]).strip()
        if raw_arg0 and raw_arg0 not in {"-c", "-m"}:
            p0 = Path(raw_arg0)
            if p0.stem.lower() in {"forge-vault", "forge"} and p0.exists() and p0.is_file():
                return [str(p0.resolve())]

    for name in ("forge-vault", "forge"):
        if which_cli := shutil.which(name):
            return [str(Path(which_cli).expanduser().resolve())]

    bin_names = ("forge-vault.exe", "forge.exe") if os.name == "nt" else ("forge-vault", "forge")
    for bin_name in bin_names:
        local_bin = Path.home() / ".local" / "bin" / bin_name
        if local_bin.exists():
            return [str(local_bin.resolve())]

    py_parent = Path(sys.executable).resolve().parent
    for bin_name in bin_names:
        py_sibling = py_parent / bin_name
        if py_sibling.exists():
            return [str(py_sibling.resolve())]

    return [str(Path(sys.executable).resolve()), "-m", "forge.cli"]


def _validate_host_port(host: str, port: int) -> tuple[str, int]:
    validated = ServerConfig(host=host, port=port)
    return validated.host, validated.port


def _default_launcher_path(
    plat: str,
    *,
    startup_dir: Path | None = None,
) -> Path:
    if plat == "win32":
        base = (
            startup_dir.expanduser().resolve()
            if startup_dir is not None
            else Path(
                os.environ.get(
                    "APPDATA",
                    str(Path.home() / "AppData" / "Roaming"),
                )
            )
            / "Microsoft"
            / "Windows"
            / "Start Menu"
            / "Programs"
            / "Startup"
        )
        return base / "forge-serve.vbs"
    if plat == "darwin":
        base = (
            startup_dir.expanduser().resolve()
            if startup_dir is not None
            else Path.home() / "Library" / "LaunchAgents"
        )
        return base / "com.forge.serve.plist"
    base = (
        startup_dir.expanduser().resolve()
        if startup_dir is not None
        else Path.home() / ".config" / "systemd" / "user"
    )
    return base / "forge-serve.service"


def _build_command_parts(
    *,
    host: str,
    port: int,
    home_dir: Path | None = None,
    db_path: Path | None = None,
    forge_cmd: list[str] | None = None,
) -> list[str]:
    base_cmd = list(forge_cmd) if forge_cmd else resolve_global_forge_executable()
    parts = [*base_cmd]
    if home_dir is not None:
        parts.extend(["--home", str(home_dir.expanduser().resolve())])
    if db_path is not None:
        parts.extend(["--db", str(db_path.expanduser().resolve())])
    parts.extend(["serve", "--host", host, "--port", str(port)])
    return parts


def _quote_windows_arg(arg: str) -> str:
    if not arg or any(ch in arg for ch in (' ', '\t', '"', '&', '^', '|', '<', '>')):
        return '"' + arg.replace('"', '\\"') + '"'
    return arg


def _render_launcher_content(
    plat: str,
    cmd_parts: list[str],
    *,
    home_dir: Path | None = None,
) -> str:
    if plat == "win32":
        # Always quote executable path safely inside Windows command string + escape VBScript quotes
        quoted_parts = [f'"{cmd_parts[0]}"'] + [_quote_windows_arg(p) for p in cmd_parts[1:]]
        win_cmd = " ".join(quoted_parts)
        vbs_escaped = win_cmd.replace('"', '""')
        return (
            'Set shell = CreateObject("WScript.Shell")\n'
            f'shell.Run "{vbs_escaped}", 0, False\n'
        )

    if plat == "darwin":
        log_dir = (
            home_dir.expanduser().resolve()
            if home_dir is not None
            else (Path.home() / ".forge").resolve()
        )
        prog_args = "\n".join(f"    <string>{xml_escape(p)}</string>" for p in cmd_parts)
        log_file = xml_escape(str(log_dir / "serve.log"))
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            "<dict>\n"
            "  <key>Label</key>\n"
            "  <string>com.forge.serve</string>\n"
            "  <key>ProgramArguments</key>\n"
            "  <array>\n"
            f"{prog_args}\n"
            "  </array>\n"
            "  <key>RunAtLoad</key>\n"
            "  <true/>\n"
            "  <key>KeepAlive</key>\n"
            "  <true/>\n"
            "  <key>StandardOutPath</key>\n"
            f"  <string>{log_file}</string>\n"
            "  <key>StandardErrorPath</key>\n"
            f"  <string>{log_file}</string>\n"
            "</dict>\n"
            "</plist>\n"
        )

    exec_start = " ".join(f'"{p}"' if " " in p else p for p in cmd_parts)
    return (
        "[Unit]\n"
        "Description=Forge Engineering Memory Graph Local Server\n"
        "After=network.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def is_port_listening(host: str = "127.0.0.1", port: int = 8765, timeout: float = 0.25) -> bool:
    """Check whether a local TCP server is accepting connections at `host:port`."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((host, int(port))) == 0
    except OSError:
        return False


def install_autostart(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    home_dir: Path | None = None,
    db_path: Path | None = None,
    startup_dir: Path | None = None,
    platform_name: str | None = None,
    forge_cmd: list[str] | None = None,
    dry_run: bool = False,
) -> AutostartResult:
    """Write (or preview) a hidden background launcher for `forge serve`."""
    clean_host, clean_port = _validate_host_port(host, port)
    plat = _resolve_platform(platform_name)
    launcher_path = _default_launcher_path(plat, startup_dir=startup_dir)
    cmd_parts = _build_command_parts(
        host=clean_host,
        port=clean_port,
        home_dir=home_dir,
        db_path=db_path,
        forge_cmd=forge_cmd,
    )
    content = _render_launcher_content(plat, cmd_parts, home_dir=home_dir)
    preview = " ".join(f'"{p}"' if " " in p else p for p in cmd_parts)

    if not dry_run:
        launcher_path.parent.mkdir(parents=True, exist_ok=True)
        newline = "\r\n" if plat == "win32" else "\n"
        with launcher_path.open("w", encoding="utf-8", newline=newline) as fh:
            fh.write(content)

    return AutostartResult(
        platform=plat,
        action="install",
        installed=True if not dry_run else launcher_path.exists(),
        dry_run=dry_run,
        launcher_path=launcher_path,
        host=clean_host,
        port=clean_port,
        command_preview=preview,
        launcher_content=content,
    )


def uninstall_autostart(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    startup_dir: Path | None = None,
    platform_name: str | None = None,
    dry_run: bool = False,
) -> AutostartResult:
    """Remove (or preview removing) the background launcher for `forge serve`."""
    clean_host, clean_port = _validate_host_port(host, port)
    plat = _resolve_platform(platform_name)
    launcher_path = _default_launcher_path(plat, startup_dir=startup_dir)
    existed = launcher_path.exists()
    if existed and not dry_run:
        launcher_path.unlink(missing_ok=True)
    return AutostartResult(
        platform=plat,
        action="uninstall",
        installed=False if not dry_run else existed,
        dry_run=dry_run,
        launcher_path=launcher_path,
        host=clean_host,
        port=clean_port,
        command_preview="",
        launcher_content="",
    )


def autostart_status(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    home_dir: Path | None = None,
    db_path: Path | None = None,
    startup_dir: Path | None = None,
    platform_name: str | None = None,
    forge_cmd: list[str] | None = None,
    listening_probe: Callable[[str, int], bool] | None = None,
) -> AutostartStatus:
    """Inspect whether Forge's autostart launcher is installed and the server is listening."""
    clean_host, clean_port = _validate_host_port(host, port)
    plat = _resolve_platform(platform_name)
    launcher_path = _default_launcher_path(plat, startup_dir=startup_dir)
    installed = launcher_path.exists()
    content = launcher_path.read_text(encoding="utf-8", errors="replace") if installed else ""
    cmd_parts = _build_command_parts(
        host=clean_host,
        port=clean_port,
        home_dir=home_dir,
        db_path=db_path,
        forge_cmd=forge_cmd,
    )
    preview = " ".join(f'"{p}"' if " " in p else p for p in cmd_parts)
    probe = listening_probe or is_port_listening
    listening = bool(probe(clean_host, clean_port))
    return AutostartStatus(
        platform=plat,
        installed=installed,
        launcher_path=launcher_path,
        host=clean_host,
        port=clean_port,
        listening=listening,
        command_preview=preview,
        launcher_content=content,
    )
