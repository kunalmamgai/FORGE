"""Local filesystem and Git staleness detection for file-linked memories."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from forge.db.models import Artifact, ArtifactKind, Memory
from forge.services.repo_registry import RepoRegistry, atomic_write_json


@dataclass
class ArtifactStaleInfo:
    """Staleness state for a single linked `file` artifact."""

    artifact_path: str
    status: str  # "fresh" | "modified" | "deleted" | "unverified"
    commits_since: int = 0
    last_modified_at: str | None = None
    warning: str | None = None


@dataclass
class MemoryStaleReport:
    """Aggregated staleness report for a memory's file artifacts."""

    memory_id: str
    status: str  # "fresh" | "modified" | "deleted" | "unverified"
    warnings: list[str] = field(default_factory=list)
    artifacts: list[ArtifactStaleInfo] = field(default_factory=list)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _resolve_safe_repo_file(repo_root: Path, rel_path: str) -> Path | None:
    cleaned = rel_path.strip().replace("\\", "/")
    if not cleaned:
        return None
    raw = Path(cleaned)
    if raw.is_absolute():
        return None
    root_resolved = repo_root.resolve()
    candidate = (root_resolved / raw).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate


class StaleCheckService:
    """Inspects file artifacts against registered local repositories with caching."""

    def __init__(
        self,
        home_dir: Path | None = None,
        *,
        ttl_seconds: float = 30.0,
        git_timeout_seconds: float = 2.0,
    ) -> None:
        resolved_home = (
            home_dir.expanduser().resolve()
            if home_dir is not None
            else (Path.home() / ".forge").resolve()
        )
        self.home_dir = resolved_home
        self.registry = RepoRegistry(resolved_home)
        self.ack_path = resolved_home / "stale_ack.json"
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.git_timeout_seconds = max(0.2, float(git_timeout_seconds))
        self._cache: dict[tuple[str, str, str], tuple[float, ArtifactStaleInfo]] = {}

    def _load_acks(self) -> dict[str, str]:
        if not self.ack_path.exists():
            return {}
        try:
            data = json.loads(self.ack_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        acks = data.get("acknowledged") if isinstance(data, dict) else None
        return dict(acks) if isinstance(acks, dict) else {}

    def get_ack_timestamp(self, memory_id: str) -> datetime | None:
        """Return UTC timestamp when user marked `memory_id` as still valid, if any."""
        raw = self._load_acks().get(memory_id)
        if not raw:
            return None
        try:
            return _ensure_utc(datetime.fromisoformat(str(raw)))
        except ValueError:
            return None

    def acknowledge_memory(self, memory_id: str) -> str:
        """Record a Still Valid baseline timestamp for `memory_id` and clear cache entries."""
        stamp = datetime.now(UTC).isoformat()
        acks = self._load_acks()
        acks[memory_id] = stamp
        atomic_write_json(self.ack_path, {"acknowledged": acks})
        self._cache.clear()
        return stamp

    def _run_git_log(
        self, repo_root: Path, args: list[str]
    ) -> tuple[bool, list[tuple[str, datetime]]]:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.git_timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False, []

        if proc.returncode != 0:
            return False, []

        commits: list[tuple[str, datetime]] = []
        for ln in proc.stdout.splitlines():
            if "\x1f" not in ln:
                continue
            sha_s, iso_s = ln.split("\x1f", 1)
            try:
                dt = _ensure_utc(datetime.fromisoformat(iso_s.strip()))
            except ValueError:
                continue
            commits.append((sha_s.strip(), dt))
        return True, commits

    def _inspect_file(
        self,
        *,
        repo_root: Path,
        rel_path: str,
        occurred_at: datetime,
        commit_sha: str | None,
        ack_dt: datetime | None,
    ) -> ArtifactStaleInfo:
        posix_rel = rel_path.strip().replace("\\", "/")
        ref_dt = _ensure_utc(occurred_at)
        use_ack = ack_dt is not None and ack_dt > ref_dt
        effective_dt = ack_dt if use_ack and ack_dt is not None else ref_dt
        ref_key = f"ack:{effective_dt.isoformat()}" if use_ack else (
            f"sha:{commit_sha}" if commit_sha else f"ts:{effective_dt.isoformat()}"
        )
        cache_key = (str(repo_root), posix_rel, ref_key)

        now_mono = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and (now_mono - cached[0]) <= self.ttl_seconds:
            return cached[1]

        resolved_file = _resolve_safe_repo_file(repo_root, posix_rel)
        if resolved_file is None:
            info = ArtifactStaleInfo(artifact_path=posix_rel, status="unverified")
            self._cache[cache_key] = (now_mono, info)
            return info

        if not resolved_file.exists():
            info = ArtifactStaleInfo(
                artifact_path=posix_rel,
                status="deleted",
                warning=f"[STALE] {posix_rel} file deleted",
            )
            self._cache[cache_key] = (now_mono, info)
            return info

        if not (repo_root / ".git").exists():
            info = ArtifactStaleInfo(artifact_path=posix_rel, status="fresh")
            self._cache[cache_key] = (now_mono, info)
            return info

        newer_commits: list[tuple[str, datetime]] = []
        git_ok = False
        if commit_sha and not use_ack:
            git_ok, newer_commits = self._run_git_log(
                repo_root,
                ["log", f"{commit_sha}..HEAD", "--format=%H%x1f%cI", "--", posix_rel],
            )
            if git_ok and commit_sha:
                # Filter out commit_sha itself just in case
                newer_commits = [c for c in newer_commits if not c[0].startswith(commit_sha)]

        if not git_ok:
            after_arg = (effective_dt - timedelta(seconds=1)).isoformat()
            git_ok, candidates = self._run_git_log(
                repo_root,
                [
                    "log",
                    "-n",
                    "50",
                    f"--after={after_arg}",
                    "--format=%H%x1f%cI",
                    "--",
                    posix_rel,
                ],
            )
            if not git_ok:
                info = ArtifactStaleInfo(artifact_path=posix_rel, status="unverified")
                self._cache[cache_key] = (now_mono, info)
                return info
            newer_commits = [(s, dt) for s, dt in candidates if dt > effective_dt]

        if newer_commits:
            newest_dt = max(dt for _s, dt in newer_commits).isoformat()
            count = len(newer_commits)
            noun = "commit" if count == 1 else "commits"
            info = ArtifactStaleInfo(
                artifact_path=posix_rel,
                status="modified",
                commits_since=count,
                last_modified_at=newest_dt,
                warning=f"[STALE] {posix_rel} modified {count} {noun} after this memory",
            )
        else:
            info = ArtifactStaleInfo(artifact_path=posix_rel, status="fresh")

        self._cache[cache_key] = (now_mono, info)
        return info

    def check_memory(
        self,
        memory: Memory,
        artifacts: list[Artifact],
        *,
        repo_root: Path | None = None,
    ) -> MemoryStaleReport:
        """Inspect all `file` artifacts attached to `memory` against disk / git history."""
        file_arts = [a for a in artifacts if a.kind == ArtifactKind.FILE.value]
        if not file_arts:
            return MemoryStaleReport(memory_id=memory.id, status="fresh")

        commit_shas_by_repo: dict[str, str] = {}
        first_sha: str | None = None
        for art in artifacts:
            if art.kind == ArtifactKind.COMMIT.value and art.sha:
                if first_sha is None:
                    first_sha = art.sha
                if art.repo:
                    commit_shas_by_repo[art.repo.strip().lower()] = art.sha

        ack_dt = self.get_ack_timestamp(memory.id)
        items: list[ArtifactStaleInfo] = []
        warnings: list[str] = []

        for f_art in file_arts:
            raw_path = (f_art.uri or f_art.external_id or "").strip()
            if not raw_path or raw_path.startswith("file:"):
                items.append(ArtifactStaleInfo(artifact_path=raw_path, status="unverified"))
                continue

            resolved_root = (
                repo_root.expanduser().resolve()
                if repo_root is not None
                else (
                    self.registry.find_repo_path(f_art.repo)
                    or self.registry.find_repo_path(memory.project)
                )
            )
            if resolved_root is None or not resolved_root.exists() or not resolved_root.is_dir():
                items.append(ArtifactStaleInfo(artifact_path=raw_path, status="unverified"))
                continue

            repo_key = (f_art.repo or memory.project or "").strip().lower()
            sha = commit_shas_by_repo.get(repo_key, first_sha)
            info = self._inspect_file(
                repo_root=resolved_root,
                rel_path=raw_path,
                occurred_at=memory.occurred_at,
                commit_sha=sha,
                ack_dt=ack_dt,
            )
            items.append(info)
            if info.warning:
                warnings.append(info.warning)

        statuses = {item.status for item in items}
        if "deleted" in statuses:
            overall = "deleted"
        elif "modified" in statuses:
            overall = "modified"
        elif "fresh" in statuses:
            overall = "fresh"
        else:
            overall = "unverified"

        return MemoryStaleReport(
            memory_id=memory.id,
            status=overall,
            warnings=warnings,
            artifacts=items,
        )
