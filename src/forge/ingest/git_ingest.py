"""Git commit history ingestion with noise filtering, deduplication, and artifact linking."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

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


def ingest_git_repo(
    *,
    db: DatabaseManager,
    redactor: SecretRedactor,
    git_config: GitIngestConfig,
    embedding_provider: EmbeddingProvider,
    repo_path: Path,
    project: str | None = None,
    limit: int | None = None,
    since: str | None = None,
    include_all: bool = False,
    visibility: str = Visibility.SHAREABLE.value,
    embedding_version: str = "v1",
    chunking_strategy: str = "whole_memory_v1",
) -> GitIngestSummary:
    """Ingest commits from a local git repository into Forge memories & artifacts."""
    root_str = _run_git(repo_path, ["rev-parse", "--show-toplevel"]).strip()
    root_path = Path(root_str).resolve()
    repo_name = (project or root_path.name).strip()
    norm_repo = repo_name.lower()

    log_args = [
        "log",
        f"--max-count={limit or git_config.default_limit}",
        "--date=iso-strict",
        "--pretty=format:%x1e%H%x1f%an%x1f%aI%x1f%s%x1f%b%x1f%P",
        "--numstat",
    ]
    if git_config.skip_merge_commits and not include_all:
        log_args.insert(1, "--no-merges")
    if since:
        log_args.append(f"--since={since}")

    raw_log = _run_git(root_path, log_args)
    summary = GitIngestSummary(repo_name=repo_name, repo_root=str(root_path))
    noise_res = [re.compile(p, re.IGNORECASE) for p in git_config.noise_patterns]

    records = [rec for rec in raw_log.split("\x1e") if rec.strip()]
    pending_embed: list[tuple[str, str, str]] = []

    with db.session() as sess:
        repo_art = db.get_or_create_artifact(
            sess,
            kind=ArtifactKind.REPO.value,
            repo=repo_name,
            external_id=repo_name,
            uri=root_path.as_uri(),
        )
        proj_entity = db.get_or_create_entity(sess, EntityKind.PROJECT.value, repo_name)
        repo_art_id = repo_art.id
        proj_entity_id = proj_entity.id

    for rec in records:
        summary.scanned_commits += 1
        header_and_stats = rec.split("\x1f")
        if len(header_and_stats) < 6:
            continue
        sha = header_and_stats[0].strip()
        author = header_and_stats[1].strip()
        iso_date = header_and_stats[2].strip()
        subject = header_and_stats[3].strip()
        rest = header_and_stats[5]
        # Body is field 4; field 5 has parents followed by optional newline + numstat lines
        body = header_and_stats[4].strip()
        rest_lines = rest.splitlines()
        parents = rest_lines[0].strip().split() if rest_lines else []
        numstat_lines = [ln for ln in rest_lines[1:] if ln.strip()]

        if not include_all and len(parents) > 1:
            summary.skipped_noise += 1
            continue
        if not include_all and _is_noise_commit(subject, noise_res):
            summary.skipped_noise += 1
            continue

        s_key = f"git:{norm_repo}:{sha}"

        # Active source_key first, then fallback to (repo, sha) for pre-v0.2.1 commits
        with Session(db.engine) as sess:
            existing_by_key = sess.exec(
                select(Memory.id).where(
                    Memory.source_key == s_key,
                    Memory.deleted_at.is_(None),
                )
            ).first()
            if existing_by_key is not None:
                summary.skipped_duplicates += 1
                continue

            existing_commit = sess.exec(
                select(Memory.id)
                .join(MemoryArtifact, MemoryArtifact.memory_id == Memory.id)
                .join(Artifact, Artifact.id == MemoryArtifact.artifact_id)
                .where(
                    Memory.deleted_at.is_(None),
                    Artifact.kind == ArtifactKind.COMMIT.value,
                    Artifact.repo == repo_name,
                    Artifact.sha == sha,
                )
            ).first()
            if existing_commit is not None:
                summary.skipped_duplicates += 1
                continue

        changed_files: list[str] = []
        additions = 0
        deletions = 0
        for ln in numstat_lines:
            parts = ln.split("\t")
            if len(parts) == 3:
                add_s, del_s, fpath = parts
                if add_s.isdigit():
                    additions += int(add_s)
                if del_s.isdigit():
                    deletions += int(del_s)
                changed_files.append(fpath.strip())

        occurred_at = datetime.fromisoformat(iso_date)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=UTC)
        else:
            occurred_at = occurred_at.astimezone(UTC)

        subj_red = redactor.redact(subject)
        body_red = redactor.redact(body)
        summary.redactions_applied += subj_red.total_redactions + body_red.total_redactions

        mem_type = MemoryType.COMMIT.value
        outcome = Outcome.SOLVED.value
        if _BUG_SUBJECT_RE.match(subj_red.text):
            mem_type = MemoryType.BUG.value
        elif _DECISION_SUBJECT_RE.match(subj_red.text):
            mem_type = MemoryType.DECISION.value

        files_preview = ", ".join(changed_files[:15])
        if len(changed_files) > 15:
            files_preview += f" (+{len(changed_files) - 15} more)"

        raw_lines = [f"Commit {sha[:7]} by {author} (+{additions}/-{deletions})"]
        if body_red.text:
            raw_lines.append(body_red.text)
        if files_preview:
            raw_lines.append(f"Changed files: {files_preview}")
        raw_content = "\n\n".join(raw_lines)

        techs = _detect_technologies(changed_files)
        normalized = normalize_memory_text(
            title=subj_red.text,
            raw_content=raw_content,
            project=repo_name,
            summary=subj_red.text,
            technologies=techs,
        )
        c_hash = compute_content_hash(normalized, repo_name)

        try:
            with db.session() as sess:
                mem = Memory(
                    type=mem_type,
                    title=subj_red.text,
                    project=repo_name,
                    raw_content=raw_content,
                    normalized_text=normalized,
                    summary=subj_red.text,
                    outcome=outcome,
                    occurred_at=occurred_at,
                    source_type=SourceType.GIT.value,
                    source_uri=f"git://{repo_name}@{sha[:7]}",
                    source_key=s_key,
                    content_hash=c_hash,
                    confidence=0.95,
                    importance=0.6
                    if mem_type in {MemoryType.BUG.value, MemoryType.DECISION.value}
                    else 0.45,
                    status=MemoryStatus.APPROVED.value,
                    visibility=visibility,
                )
                mem.set_tags(["git", *(t.lower() for t in techs)])
                sess.add(mem)
                sess.flush()

                commit_art = db.get_or_create_artifact(
                    sess,
                    kind=ArtifactKind.COMMIT.value,
                    repo=repo_name,
                    sha=sha,
                    external_id=sha[:7],
                    author=author,
                    timestamp=occurred_at,
                    metadata_json=f'{{"additions": {additions}, "deletions": {deletions}}}',
                )
                sess.add(MemoryArtifact(memory_id=mem.id, artifact_id=commit_art.id, role="source"))
                sess.add(MemoryArtifact(memory_id=mem.id, artifact_id=repo_art_id, role="repo"))

                for fpath in changed_files[:20]:
                    file_art = db.get_or_create_artifact(
                        sess,
                        kind=ArtifactKind.FILE.value,
                        repo=repo_name,
                        external_id=fpath,
                        uri=fpath,
                    )
                    sess.add(
                        MemoryArtifact(
                            memory_id=mem.id, artifact_id=file_art.id, role="modified_file"
                        )
                    )

                sess.add(
                    MemoryEntity(
                        memory_id=mem.id,
                        entity_id=proj_entity_id,
                        relation=EntityRelation.CONTRIBUTED_TO.value,
                        status=EntityLinkStatus.CONFIRMED.value,
                        source="git",
                    )
                )
                for tech in techs:
                    t_ent = db.get_or_create_entity(sess, EntityKind.TECHNOLOGY.value, tech)
                    sess.add(
                        MemoryEntity(
                            memory_id=mem.id,
                            entity_id=t_ent.id,
                            relation=EntityRelation.USED.value,
                            status=EntityLinkStatus.CONFIRMED.value,
                            source="git",
                        )
                    )
                mem_id = mem.id
        except IntegrityError:
            summary.skipped_duplicates += 1
            continue

        summary.imported_count += 1
        summary.imported_ids.append(mem_id)
        pending_embed.append((mem_id, c_hash, normalized))

    # Index FTS5 and embeddings outside relational write transactions
    for mid, _chash, _norm in pending_embed:
        db.sync_memory_fts(mid)

    if pending_embed and embedding_provider.is_available:
        try:
            texts = [norm for _mid, _chash, norm in pending_embed]
            vectors = embedding_provider.embed_documents(texts)
            if vectors and len(vectors) == len(pending_embed):
                batch = [
                    (mid, chash, vec)
                    for (mid, chash, _norm), vec in zip(pending_embed, vectors, strict=True)
                ]
                db.save_embeddings_batch(
                    batch,
                    model_name=embedding_provider.model_name,
                    embedding_version=embedding_version,
                    chunking_strategy=chunking_strategy,
                )
        except Exception:
            # Graceful FTS-only fallback if local embedding model fails/unavailable
            pass

    return summary
