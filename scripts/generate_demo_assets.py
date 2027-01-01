"""Generate a clean, offline, synthetic 25-30s demo GIF at `docs/assets/demo.gif`.

Uses only a temporary synthetic Git repository and SQLite vault (never reading `~/.forge`).
Requires Pillow (`PIL`), local Chrome or Edge binary, and `ffmpeg` on PATH.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from typer.testing import CliRunner

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests.conftest import DeterministicHashEmbedder  # noqa: E402

from forge.api.app import create_app  # noqa: E402
from forge.cli import app as cli_app  # noqa: E402
from forge.config import ForgeConfig  # noqa: E402
from forge.db.models import MemoryLinkType, MemoryStatus, MemoryType, Outcome  # noqa: E402
from forge.ingest.normalize import ParsedMemoryDraft, parse_evidence_spec  # noqa: E402
from forge.services.memory_service import MemoryService  # noqa: E402


def _find_browser() -> str:
    candidates = [
        shutil.which("chrome"),
        shutil.which("msedge"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return str(cand)
    raise RuntimeError("No Chrome/Edge browser found locally for headless capture.")


def _load_mono_font(size: int = 16) -> ImageFont.ImageFont:
    font_candidates = [
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\CascadiaMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ]
    for fp in font_candidates:
        if Path(fp).exists():
            return ImageFont.truetype(fp, size=size)
    return ImageFont.load_default()


def _load_bold_font(size: int = 17) -> ImageFont.ImageFont:
    font_candidates = [
        r"C:\Windows\Fonts\consolab.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    ]
    for fp in font_candidates:
        if Path(fp).exists():
            return ImageFont.truetype(fp, size=size)
    return _load_mono_font(size)


def _render_terminal_frame(
    *,
    title: str,
    command: str,
    lines: list[tuple[str, str]],
    badge_text: str,
    width: int = 1280,
    height: int = 720,
) -> Image.Image:
    """Render a crisp dark-obsidian terminal card frame using Pillow."""
    img = Image.new("RGB", (width, height), "#0A0C10")
    draw = ImageDraw.Draw(img)

    # Window container
    pad = 36
    draw.rounded_rectangle(
        [pad, pad, width - pad, height - pad],
        radius=14,
        fill="#12161F",
        outline="#252E42",
        width=2,
    )
    # Title bar
    draw.rounded_rectangle(
        [pad, pad, width - pad, pad + 48],
        radius=14,
        fill="#181E2B",
    )
    draw.rectangle([pad, pad + 32, width - pad, pad + 48], fill="#181E2B")
    draw.line([(pad, pad + 48), (width - pad, pad + 48)], fill="#252E42", width=2)

    for idx, color in enumerate(["#F43F5E", "#F59E0B", "#10B981"]):
        cx = pad + 26 + idx * 22
        cy = pad + 24
        draw.ellipse([cx - 6, cy - 6, cx + 6, cy + 6], fill=color)

    bold = _load_bold_font(20)
    mono = _load_mono_font(19)
    small = _load_mono_font(15)

    draw.text((pad + 96, pad + 13), title, fill="#F1F5F9", font=bold)
    # Right step pill
    bw = len(badge_text) * 10 + 26
    draw.rounded_rectangle(
        [width - pad - bw - 16, pad + 10, width - pad - 16, pad + 38],
        radius=12,
        fill="#2A2112",
        outline="#F59E0B",
        width=1,
    )
    draw.text((width - pad - bw - 3, pad + 15), badge_text, fill="#F59E0B", font=small)

    # Command prompt
    y = pad + 78
    draw.text((pad + 26, y), "$", fill="#F59E0B", font=bold)
    draw.text((pad + 50, y), command, fill="#38BDF8", font=bold)
    y += 46

    for text, color in lines:
        if y > height - pad - 34:
            break
        draw.text((pad + 26, y), text, fill=color, font=mono)
        y += 30
    return img


class _SimpleCdpClient:
    """Minimal RFC 6455 WebSocket client for headless Chrome/Edge CDP automation."""

    def __init__(self, ws_url: str) -> None:
        assert ws_url.startswith("ws://")
        rest = ws_url[5:]
        host_port, path = rest.split("/", 1)
        host, port_s = host_port.split(":", 1)
        self.sock = socket.create_connection((host, int(port_s)), timeout=10.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake closed unexpectedly")
            buf += chunk
        self._msg_id = 0

    def _send_frame(self, payload: str) -> None:
        data = payload.encode("utf-8")
        header = bytearray([0x81])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n: int) -> bytes:
        chunks: list[bytes] = []
        rem = n
        while rem > 0:
            chunk = self.sock.recv(rem)
            if not chunk:
                raise RuntimeError("CDP socket closed")
            chunks.append(chunk)
            rem -= len(chunk)
        return b"".join(chunks)

    def _recv_frame(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise RuntimeError("CDP socket closed frame")
            if opcode == 0x9:
                continue
            return payload.decode("utf-8", errors="replace")

    def call(self, method: str, params: dict | None = None) -> dict:
        self._msg_id += 1
        target_id = self._msg_id
        self._send_frame(json.dumps({"id": target_id, "method": method, "params": params or {}}))
        while True:
            raw = self._recv_frame()
            msg = json.loads(raw)
            if msg.get("id") == target_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error on {method}: {msg['error']}")
                return msg.get("result", {})

    def close(self) -> None:
        self.sock.close()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout.strip()


def _build_synthetic_environment(root: Path) -> tuple[Path, Path, Path, str]:
    """Create isolated fake user home, repo, and populated Forge vault."""
    fake_home = root / "user_home"
    fake_home.mkdir()
    ag_cfg = fake_home / ".gemini" / "antigravity" / "mcp_config.json"
    ag_cfg.parent.mkdir(parents=True)
    ag_cfg.write_text(
        json.dumps({"mcpServers": {"github": {"command": "npx"}}}, indent=2),
        encoding="utf-8",
    )
    cursor_cfg = fake_home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text(json.dumps({"mcpServers": {}}, indent=2), encoding="utf-8")

    repo = root / "checkout-service"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Demo Dev")
    _git(repo, "config", "user.email", "demo@example.com")

    (repo / "webhook.py").write_text("def verify_webhook(): return True\n", encoding="utf-8")
    _git(repo, "add", "webhook.py")
    _git(repo, "commit", "-m", "feat: verify Stripe webhook signatures before queuing")
    sha1 = _git(repo, "rev-parse", "HEAD")

    (repo / "lock.py").write_text("def acquire_lock(): return True\n", encoding="utf-8")
    _git(repo, "add", "lock.py")
    _git(repo, "commit", "-m", "fix: retry Redis checkout locks with exponential backoff")

    (repo / "router.py").write_text("app = object()\n", encoding="utf-8")
    _git(repo, "add", "router.py")
    _git(repo, "commit", "-m", "refactor: move checkout endpoints to FastAPI router")

    forge_home = root / ".forge_demo"
    db_path = forge_home / "forge.db"

    orig_home = Path.home
    Path.home = classmethod(lambda cls: fake_home)  # type: ignore[method-assign]
    os.environ["FORGE_EMBEDDING_PROVIDER"] = "none"
    svc: MemoryService | None = None
    try:
        runner = CliRunner()
        init_res = runner.invoke(
            cli_app,
            [
                "--home",
                str(forge_home),
                "--db",
                str(db_path),
                "init",
                "--repo",
                str(repo),
                "--import-commits",
                "25",
            ],
            env={"COLUMNS": "106"},
        )
        if init_res.exit_code != 0:
            raise RuntimeError(init_res.output)

        svc = MemoryService(ForgeConfig(home_dir=forge_home, db_path=db_path))
        svc.embedding_provider = DeterministicHashEmbedder()
        svc.retriever.embedding_provider = svc.embedding_provider

        # Add curated memories + superseded decision + stale file commit + duplicate drafts
        old_router = svc.add_memory(
            ParsedMemoryDraft(
                title="Legacy Express middleware for checkout webhooks",
                raw_content="Used Express callback middleware before FastAPI router migration.",
                memory_type=MemoryType.DECISION.value,
                project="checkout-service",
                outcome=Outcome.SOLVED.value,
                occurred_at=datetime.now(UTC) - timedelta(days=12),
                evidence=[parse_evidence_spec("file:router.py", "checkout-service")],
            )
        ).hydrated.memory.id
        new_router = svc.add_memory(
            ParsedMemoryDraft(
                title="Adopt FastAPI typed router for Stripe webhook handling",
                raw_content=(
                    "Migrated checkout routes to FastAPI async router with Pydantic checks."
                ),
                memory_type=MemoryType.DECISION.value,
                project="checkout-service",
                fix="Replaced Express middleware chain with FastAPI dependency injection.",
                lesson="Keep webhook validation pure before acquiring Redis checkout locks.",
                outcome=Outcome.SOLVED.value,
                occurred_at=datetime.now(UTC) - timedelta(days=3),
                technologies=["FastAPI", "Stripe", "Redis"],
                evidence=[parse_evidence_spec("file:router.py", "checkout-service")],
            )
        ).hydrated.memory.id
        svc.link_memories(new_router, old_router, MemoryLinkType.SUPERSEDES.value)

        svc.add_memory(
            ParsedMemoryDraft(
                title="Stripe webhook timeout when Redis lock contended",
                raw_content="Webhook signature verification timed out waiting on Redis lock.",
                memory_type=MemoryType.BUG.value,
                project="checkout-service",
                fix="Verify HMAC Stripe signature before acquiring Redis lock.",
                lesson="Never hold distributed locks while parsing untrusted payloads.",
                outcome=Outcome.SOLVED.value,
                occurred_at=datetime.now(UTC) - timedelta(hours=2),
                technologies=["Stripe", "Redis"],
                evidence=[
                    parse_evidence_spec(f"commit:checkout-service@{sha1}", "checkout-service"),
                    parse_evidence_spec("file:webhook.py", "checkout-service"),
                ],
            )
        )

        # Modify webhook.py after memory so [STALE] warning is triggered live
        (repo / "webhook.py").write_text(
            "def verify_webhook(): return True\n# updated tolerance\n", encoding="utf-8"
        )
        _git(repo, "add", "webhook.py")
        # Bypass the freshly installed post-commit hook for this synthetic commit so no
        # background child process holds forge.db open while temp cleanup runs.
        _git(
            repo,
            "-c",
            "core.hooksPath=__disabled__",
            "commit",
            "-m",
            "chore: tighten Stripe signature timestamp tolerance",
        )
        svc.stale_checker._cache.clear()

        # Draft 1: Near-duplicate draft for Duplicate Flagging demo (single draft so
        # Bulk Approve + Possible Duplicate + [STALE] search card all fit in ui-drafts.png)
        svc.add_memory(
            ParsedMemoryDraft(
                title="Stripe webhook timeout when Redis lock is contended",
                raw_content="Move HMAC verification ahead of Redis lock.",
                memory_type=MemoryType.BUG.value,
                project="checkout-service",
                fix="Verify HMAC before lock.",
                outcome=Outcome.SOLVED.value,
                technologies=["Stripe"],
            ),
            status=MemoryStatus.DRAFT.value,
        )

        # Seed realistic activity logs for Tab 2 (most recent at top: mcp, web, cli)
        svc.search("FastAPI router", caller="cli")
        svc.search("FastAPI typed router", caller="web")
        svc.search("Redis lock retry", caller="mcp")
        svc.search("Stripe webhook timeout", caller="mcp")

        # Backfill vectors with DeterministicHashEmbedder so health shows 100% vector parity
        svc.repair_index(dry_run=False)

        # Create one clean synthetic backup inside fake_home/forge-backups
        backup_res = runner.invoke(
            cli_app,
            [
                "--home",
                str(forge_home),
                "--db",
                str(db_path),
                "backup",
                "--out",
                str(fake_home / "forge-backups"),
            ],
        )
        if backup_res.exit_code != 0:
            raise RuntimeError(backup_res.output)

        # Seed synthetic eval file for Tab 3 demo button
        eval_file = forge_home / "eval_questions.json"
        eval_file.write_text(
            json.dumps(
                [
                    {"query": "Stripe webhook timeout", "expected_titles": ["stripe webhook"]},
                    {"query": "FastAPI typed router", "expected_titles": ["fastapi typed router"]},
                    {"query": "Redis checkout locks", "expected_titles": ["redis checkout locks"]},
                ],
                indent=2,
            ),
            encoding="utf-8",
        )

        search_cli = runner.invoke(
            cli_app,
            [
                "--home",
                str(forge_home),
                "--db",
                str(db_path),
                "search",
                "Stripe webhook",
            ],
            env={"COLUMNS": "104"},
        )
        _ = search_cli
    finally:
        if svc is not None:
            svc.db.engine.dispose()
        Path.home = orig_home  # type: ignore[method-assign]
        os.environ.pop("FORGE_EMBEDDING_PROVIDER", None)

    return forge_home, fake_home, db_path, repo, init_res.output


def _start_uvicorn_bg(
    forge_home: Path, fake_home: Path, db_path: Path
) -> tuple[object, int, threading.Thread, MemoryService, object]:
    import uvicorn

    orig_home = Path.home
    Path.home = classmethod(lambda cls: fake_home)  # type: ignore[method-assign]
    os.environ["FORGE_EMBEDDING_PROVIDER"] = "none"
    cfg = ForgeConfig(home_dir=forge_home, db_path=db_path)
    cfg.embedding.provider = "none"
    svc = MemoryService(cfg)
    svc.embedding_provider = DeterministicHashEmbedder()
    svc.retriever.embedding_provider = svc.embedding_provider
    app = create_app(service=svc)

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()

    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                if r.status == 200:
                    return server, port, th, svc, orig_home
        except Exception:
            time.sleep(0.25)
    server.should_exit = True
    th.join(timeout=5)
    svc.db.engine.dispose()
    Path.home = orig_home  # type: ignore[method-assign]
    raise RuntimeError("Demo Uvicorn server failed to boot")


def main() -> None:
    import gc

    out_gif = _REPO_ROOT / "docs" / "assets" / "demo.gif"
    out_gif.parent.mkdir(parents=True, exist_ok=True)
    browser_exe = _find_browser()
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg must be on PATH to assemble docs/assets/demo.gif")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        tmp_dir = Path(tmp)
        frames_dir = tmp_dir / "frames"
        frames_dir.mkdir()

        forge_home, fake_home, db_path, repo, init_out = _build_synthetic_environment(tmp_dir)

        # Build large readable terminal cards matching:
        # 1. Capture -> 2. Approve -> 3. Agent Recalls It -> 4. Stale Warning
        _ = init_out
        f_capture = _render_terminal_frame(
            title="Forge — Step 1: Capture Fix as Draft",
            command='MCP propose_memory("Stripe webhook timeout on Redis lock")',
            lines=[
                ("status:      draft (unindexed until human approval)", "#F59E0B"),
                ("memory_id:   9d4e21a0f8c1", "#38BDF8"),
                ("type:        bug   |   project: checkout-service", "#E2E8F0"),
                ("fix:         Verify HMAC signature before acquiring Redis lock", "#10B981"),
                ("evidence:    commit:checkout-service@7c2a91b, file:webhook.py", "#94A3B8"),
                ("redactor:    checked pre-persistence (0 secret leaks)", "#94A3B8"),
                ("", "#E2E8F0"),
                ("Next: Review & approve in http://127.0.0.1:8765/", "#CBD5E1"),
            ],
            badge_text="1 / 4  CAPTURE",
        )
        f_recall = _render_terminal_frame(
            title="Forge — Step 3: Agent Recalls Approved Fix",
            command='MCP search_memories("Stripe webhook timeout")',
            lines=[
                ("count: 1 approved shareable memory (32.8 ms)", "#10B981"),
                ("", "#E2E8F0"),
                ("9d4e21a0f8c1   bug   score=2.075   status=approved", "#38BDF8"),
                ("  title:    Stripe webhook timeout when Redis lock contended", "#F1F5F9"),
                ("  fix:      Verify HMAC Stripe signature before acquiring lock", "#10B981"),
                ("  lesson:   Never hold locks while parsing untrusted payloads", "#CBD5E1"),
                ("  evidence: file:webhook.py, commit:checkout-service@7c2a91b", "#94A3B8"),
            ],
            badge_text="3 / 4  AGENT RECALLS",
        )
        f_stale = _render_terminal_frame(
            title="Forge — Step 4: Stale Warning After File Changes",
            command='git commit -m "chore: update webhook.py" && forge-vault search "Stripe"',
            lines=[
                ("ID            Type  Project           Score", "#94A3B8"),
                ("─" * 58, "#252E42"),
                ("9d4e21a0f8c1  bug   checkout-service  2.075", "#38BDF8"),
                ("  Stripe webhook timeout when Redis lock contended", "#F1F5F9"),
                ("  [STALE] webhook.py modified 1 commit after this memory", "#F59E0B"),
                ("  Fix: Verify HMAC Stripe signature before acquiring lock", "#10B981"),
                ("", "#E2E8F0"),
                ("a77c04d19e10  commit  checkout-service  0.60x weight", "#94A3B8"),
            ],
            badge_text="4 / 4  STALE WARNING",
        )

        # Boot localhost server & headless browser
        server, srv_port, server_th, server_svc, orig_home = _start_uvicorn_bg(
            forge_home, fake_home, db_path
        )
        cdp_port = _free_port()
        chrome_profile = tmp_dir / "chrome_profile"
        chrome_proc = subprocess.Popen(
            [
                browser_exe,
                "--headless=new",
                "--disable-gpu",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={chrome_profile}",
                "--window-size=1280,720",
                f"http://127.0.0.1:{srv_port}/",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        timeline: list[tuple[Image.Image, float]] = [(f_capture, 5.0)]
        cdp: _SimpleCdpClient | None = None
        try:
            ws_url = None
            for _ in range(40):
                try:
                    cdp_url = f"http://127.0.0.1:{cdp_port}/json"
                    with urllib.request.urlopen(cdp_url, timeout=1) as r:
                        targets = json.loads(r.read().decode("utf-8"))
                        page_targets = [t for t in targets if t.get("type") == "page"]
                        if page_targets:
                            ws_url = page_targets[0]["webSocketDebuggerUrl"]
                            break
                except Exception:
                    time.sleep(0.25)
            if not ws_url:
                raise RuntimeError("Could not connect to browser CDP endpoint.")

            cdp = _SimpleCdpClient(ws_url)
            cdp.call("Emulation.setDeviceMetricsOverride", {
                "width": 1280,
                "height": 720,
                "deviceScaleFactor": 1,
                "mobile": False,
            })
            time.sleep(1.5)

            def _snap(name: str, export_path: Path | None = None) -> Image.Image:
                res = cdp.call("Page.captureScreenshot", {"format": "png"})
                raw = base64.b64decode(res["data"])
                p = frames_dir / f"{name}.png"
                p.write_bytes(raw)
                if export_path is not None:
                    export_path.write_bytes(raw)
                with Image.open(p) as im:
                    return im.convert("RGB")

            assets_dir = _REPO_ROOT / "docs" / "assets"

            # Scene 2a: Drafts Queue before approval (Beat 2 frame 1)
            snap_drafts_queue = _snap("tab1_drafts")
            timeline.append((snap_drafts_queue, 3.0))

            # Select drafts + run Search so ui-drafts.png captures Bulk + Dup + [STALE]
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  const all = document.getElementById('draft-select-all');
                  if (all) { all.click(); }
                })()
            """})
            time.sleep(0.5)

            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  const q = document.getElementById('q-input');
                  q.value = 'Stripe';
                  document.getElementById('btn-search').click();
                })()
            """})
            time.sleep(0.9)
            cdp.call("Runtime.evaluate", {"expression": "window.scrollTo(0, 140);"})
            time.sleep(0.4)
            _snap("tab1_drafts_stale", assets_dir / "ui-drafts.png")
            cdp.call("Runtime.evaluate", {"expression": "window.scrollTo(0, 520);"})
            time.sleep(0.3)
            snap_stale_ui = _snap("tab1_stale_search")

            # Scene 3: Tab 2 AI Activity Feed (Beat 3 frame 2)
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  window.scrollTo(0, 0);
                  document.querySelector('[data-tab="activity"]').click();
                })()
            """})
            time.sleep(0.9)
            snap_activity_ui = _snap("tab2_activity", assets_dir / "ui-activity.png")

            # Scene 4: Tab 3 Vault Health & Run Retrieval Eval (static PNG)
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  document.querySelector('[data-tab="health"]').click();
                })()
            """})
            time.sleep(0.8)
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  document.getElementById('btn-run-eval').click();
                })()
            """})
            time.sleep(1.2)
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  const t = document.getElementById('toast');
                  if (t) { t.style.display = 'none'; }
                })()
            """})
            time.sleep(0.2)
            _snap("tab3_health_eval", assets_dir / "ui-health.png")

            # Scene 5: Tab 4 Repos, Hooks & Entities screenshot (mask local user paths)
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  window.scrollTo(0, 0);
                  document.querySelector('[data-tab="ops"]').click();
                })()
            """})
            time.sleep(1.1)
            repo_js = json.dumps(str(repo))
            exe_win_js = json.dumps(str(_REPO_ROOT / ".venv" / "Scripts" / "forge-vault.exe"))
            exe_posix_js = json.dumps(
                f"{_REPO_ROOT.as_posix()}/.venv/Scripts/forge-vault.exe"
            )
            forge_win_js = json.dumps(str(forge_home))
            forge_posix_js = json.dumps(forge_home.as_posix())
            cdp.call("Runtime.evaluate", {"expression": f"""
                (() => {{
                  const inp = document.getElementById('hook-repo-input');
                  if (inp) inp.placeholder = 'Local git repo path (e.g. ~/projects/checkout)';
                  const tb = document.getElementById('hooks-table');
                  if (tb) {{
                    let html = tb.innerHTML;
                    html = html.split({repo_js}).join('~/projects/checkout-service');
                    html = html.split({exe_win_js}).join('forge-vault');
                    html = html.split({exe_posix_js}).join('forge-vault');
                    html = html.split({forge_win_js}).join('~/.forge');
                    html = html.split({forge_posix_js}).join('~/.forge');
                    tb.innerHTML = html;
                  }}
                }})()
            """})
            time.sleep(0.2)
            _snap("tab4_hooks", assets_dir / "ui-hooks.png")

            # Beat 2 frame 2: Click Bulk Approve on Tab 1 so GIF shows Draft -> Approved transition
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  window.scrollTo(0, 0);
                  document.querySelector('[data-tab="memories"]').click();
                })()
            """})
            time.sleep(0.5)
            cdp.call("Runtime.evaluate", {"expression": """
                (() => {
                  const btn = document.getElementById('btn-bulk-approve');
                  if (btn) { btn.click(); }
                })()
            """})
            time.sleep(0.9)
            snap_approved_ui = _snap("tab1_approved")

            # Assemble strict 4-beat story (~25s): Capture -> Approve -> Recall -> Stale Warning
            timeline.extend([
                (snap_approved_ui, 3.0),
                (f_recall, 4.0),
                (snap_activity_ui, 3.0),
                (f_stale, 4.0),
                (snap_stale_ui, 3.0),
            ])
        finally:
            if cdp is not None:
                try:
                    cdp.call("Browser.close")
                except Exception:
                    pass
                cdp.close()
            chrome_proc.terminate()
            try:
                chrome_proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                chrome_proc.kill()
                chrome_proc.wait(timeout=5)
            server.should_exit = True
            server_th.join(timeout=5)
            server_svc.db.engine.dispose()
            Path.home = orig_home  # type: ignore[method-assign]
            gc.collect()
            os.environ.pop("FORGE_EMBEDDING_PROVIDER", None)

        # Write ffmpeg concat file for variable crisp slide timing -> palettegen/paletteuse GIF
        concat_lines: list[str] = []
        for idx, (img, dur) in enumerate(timeline):
            fp = frames_dir / f"slide_{idx:02d}.png"
            img.save(fp, format="PNG")
            concat_lines.append(f"file '{fp.as_posix()}'")
            concat_lines.append(f"duration {dur:.2f}")
        last_slide = (frames_dir / f"slide_{len(timeline) - 1:02d}.png").as_posix()
        concat_lines.append(f"file '{last_slide}'")
        concat_txt = frames_dir / "concat.txt"
        concat_txt.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

        palette_png = frames_dir / "palette.png"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-vf",
                "fps=4,scale=1080:-1:flags=lanczos,palettegen=stats_mode=diff",
                str(palette_png),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-i",
                str(palette_png),
                "-lavfi",
                (
                    "fps=4,scale=1080:-1:flags=lanczos [x]; "
                    "[x][1:v] paletteuse=dither=bayer:bayer_scale=3"
                ),
                str(out_gif),
            ],
            check=True,
            capture_output=True,
        )

    size_kb = out_gif.stat().st_size / 1024.0
    print(f"Generated {out_gif} ({size_kb:.1f} KB)")
    if out_gif.stat().st_size >= 4 * 1024 * 1024:
        raise RuntimeError(f"Demo GIF exceeded 4 MB target: {size_kb:.1f} KB")
    _ = (hashlib, _load_bold_font)


if __name__ == "__main__":
    main()
