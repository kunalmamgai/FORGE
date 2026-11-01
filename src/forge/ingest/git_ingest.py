"""Git commit history ingestion with noise filtering, deduplication, and artifact linking."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlmodel import select

from forge.config import GitIngestConfig
from forge.db.engine import DatabaseManager
from forge.db.models import (
    Artifact,
    ArtifactKind,
    EntityKind,
    EntityLinkStatus,
    EntityRelation,
    Memory,
    MemoryArtifact,
    MemoryEntity,
    MemoryStatus,
    MemoryType,
    Outcome,
    SourceType,
    Visibility,
)
from forge.ingest.normalize import compute_content_hash, normalize_memory_text
from forge.providers.base import EmbeddingProvider
from forge.security.redactor import SecretRedactor

_EXTENSION_TECH_MAP: dict[str, str] = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".rs": "Rust",
    ".go": "Go",
    ".java": "Java",
    ".kt": "Kotlin",
    ".cpp": "C++",
    ".c": "C",
    ".cs": "C#",
    ".rb": "Ruby",
    ".sql": "SQL",
    ".sh": "Shell",
    ".ps1": "PowerShell",
    ".yml": "YAML",
    ".yaml": "YAML",
    ".tf": "Terraform",
}

_FILENAME_TECH_MAP: dict[str, str] = {
    "dockerfile": "Docker",
    "docker-compose.yml": "Docker",
    "docker-compose.yaml": "Docker",
    "pyproject.toml": "Python",
    "package.json": "Node.js",
    "cargo.toml": "Rust",
    "go.mod": "Go",
}

_BUG_SUBJECT_RE = re.compile(r"^(?:fix|bug|hotfix|revert)(?:\([^)]+\))?[:! ]", re.IGNORECASE)
_DECISION_SUBJECT_RE = re.compile(
    r"^(?:refactor|arch|adr|decision)(?:\([^)]+\))?[:! ]", re.IGNORECASE
)


@dataclass
class GitIngestSummary:
    """Result summary for `forge add --from-git`."""

    repo_name: str
    repo_root: str
    scanned_commits: int = 0
    imported_count: int = 0
    skipped_duplicates: int = 0
    skipped_noise: int = 0
    redactions_applied: int = 0
    imported_ids: list[str] = field(default_factory=list)


def _run_git(repo_path: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout


def _detect_technologies(file_paths: list[str]) -> list[str]:
    techs: set[str] = set()
    for raw in file_paths:
        p = Path(raw)
        name_low = p.name.lower()
        if name_low in _FILENAME_TECH_MAP:
            techs.add(_FILENAME_TECH_MAP[name_low])
        ext_low = p.suffix.lower()
        if ext_low in _EXTENSION_TECH_MAP:
            techs.add(_EXTENSION_TECH_MAP[ext_low])
    return sorted(techs)


def _is_noise_commit(subject: str, patterns: list[re.Pattern[str]]) -> bool:
    stripped = subject.strip()
    if len(stripped) < 4:
        return True
    return any(pat.search(stripped) for pat in patterns)
