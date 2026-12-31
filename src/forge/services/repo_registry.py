"""Local filesystem repository path registry (`~/.forge/repos.json`)."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to `path` via a same-directory temp file and `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    text = json.dumps(payload, indent=2) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


@dataclass
class RepoEntry:
    """Registered local Git repository location mapped to a canonical name."""

    name: str
    path: str
    updated_at: str


class RepoRegistry:
    """Manages `~/.forge/repos.json` so file paths never pollute SQLite `forge.db`."""

    def __init__(self, home_dir: Path | None = None) -> None:
        base = (
            home_dir.expanduser().resolve()
            if home_dir is not None
            else (Path.home() / ".forge").resolve()
        )
        self.registry_path = base / "repos.json"

    def _load_raw(self) -> dict[str, Any]:
        if not self.registry_path.exists():
            return {"repos": {}}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"repos": {}}
        if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
            return {"repos": {}}
        return data

    def list_repos(self) -> list[RepoEntry]:
        """Return all registered repositories ordered by canonical name."""
        raw = self._load_raw()
        entries: list[RepoEntry] = []
        for key, info in raw.get("repos", {}).items():
            if not isinstance(info, dict):
                continue
            path_val = str(info.get("path") or "").strip()
            if not path_val:
                continue
            name_val = str(info.get("name") or key).strip() or str(key)
            updated = str(info.get("updated_at") or "")
            entries.append(RepoEntry(name=name_val, path=path_val, updated_at=updated))
        entries.sort(key=lambda item: item.name.lower())
        return entries

    def register_repo(self, repo_path: Path | str, *, name: str | None = None) -> RepoEntry:
        """Persist `repo_path` under its canonical project/repository key atomically."""
        resolved = Path(repo_path).expanduser().resolve()
        display_name = (name or resolved.name).strip() or resolved.name
        key = display_name.lower()

        raw = self._load_raw()
        repos_map: dict[str, Any] = dict(raw.get("repos", {}))
        stamp = datetime.now(UTC).isoformat()
        repos_map[key] = {
            "name": display_name,
            "path": str(resolved),
            "updated_at": stamp,
        }
        atomic_write_json(self.registry_path, {"repos": repos_map})
        return RepoEntry(name=display_name, path=str(resolved), updated_at=stamp)

    def find_repo_path(self, repo_or_project: str | None) -> Path | None:
        """Resolve a local directory path for a registered repo or project name."""
        if not repo_or_project or not repo_or_project.strip():
            return None
        needle = repo_or_project.strip().lower()
        raw = self._load_raw().get("repos", {})
        direct = raw.get(needle)
        if isinstance(direct, dict) and direct.get("path"):
            return Path(str(direct["path"])).expanduser()

        for info in raw.values():
            if not isinstance(info, dict):
                continue
            path_str = str(info.get("path") or "").strip()
            if not path_str:
                continue
            if str(info.get("name") or "").strip().lower() == needle:
                return Path(path_str).expanduser()
            if Path(path_str).name.lower() == needle:
                return Path(path_str).expanduser()
        return None
