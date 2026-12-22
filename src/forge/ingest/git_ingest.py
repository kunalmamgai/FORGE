"""Git commit history ingestion with noise filtering, deduplication, and artifact linking."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from forge.config import GitIngestConfig, build_entity_alias_map, canonicalize_entity_name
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
    "compose.yml": "Docker",
    "compose.yaml": "Docker",
    "pyproject.toml": "Python",
    "requirements.txt": "Python",
    "package.json": "Node.js",
    "cargo.toml": "Rust",
    "go.mod": "Go",
}

_KNOWN_PACKAGE_TECH_MAP: dict[str, str] = {
    "next": "Next.js",
    "react": "React",
    "react-dom": "React",
    "gsap": "GSAP",
    "lenis": "Lenis",
    "tailwindcss": "Tailwind CSS",
    "@tailwindcss/postcss": "Tailwind CSS",
    "@tailwindcss/vite": "Tailwind CSS",
    "three": "Three.js",
    "@types/three": "Three.js",
    "@react-three/fiber": "Three.js",
    "vite": "Vite",
    "typescript": "TypeScript",
    "prisma": "Prisma",
    "@prisma/client": "Prisma",
    "drizzle-orm": "Drizzle ORM",
    "fastapi": "FastAPI",
    "sqlalchemy": "SQLAlchemy",
    "sqlmodel": "SQLModel",
    "pydantic": "Pydantic",
    "pytest": "pytest",
    "uvicorn": "Uvicorn",
    "httpx": "httpx",
    "typer": "Typer",
    "ruff": "Ruff",
    "redis": "Redis",
    "razorpay": "Razorpay",
    "sqlite-vec": "SQLite",
    "psycopg": "PostgreSQL",
    "psycopg2": "PostgreSQL",
    "psycopg2-binary": "PostgreSQL",
    "asyncpg": "PostgreSQL",
    "ollama": "Ollama",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google-genai": "Gemini",
    "fastembed": "fastembed",
    "sentence-transformers": "sentence-transformers",
}

_BUG_SUBJECT_RE = re.compile(r"^(?:fix|bug|hotfix|revert)(?:\([^)]+\))?[:! ]", re.IGNORECASE)
_DECISION_SUBJECT_RE = re.compile(
    r"^(?:refactor|arch|adr|decision)(?:\([^)]+\))?[:! ]", re.IGNORECASE
)
_DEP_SPLIT_RE = re.compile(r"[\s\[<>=!~;@]")
_SCP_REMOTE_RE = re.compile(
    r"^(?P<user>[^:@/\s\\]+)(?::[^@/\s]+)?@(?P<host>[^:/\s\\]+):(?P<path>.+)$"
)
_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[/\\]")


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


def _extract_pkg_name(raw_req: str) -> str:
    cleaned = raw_req.strip()
    if not cleaned or cleaned.startswith("#"):
        return ""
    if cleaned.startswith("@") and "/" in cleaned:
        # Scoped npm name such as @tailwindcss/postcss
        return cleaned.lower()
    return _DEP_SPLIT_RE.split(cleaned, maxsplit=1)[0].strip().lower()


def _resolve_package_tech(pkg_name: str, alias_map: dict[str, str]) -> str | None:
    low = pkg_name.strip().lower()
    if not low:
        return None
    if low in _KNOWN_PACKAGE_TECH_MAP:
        return canonicalize_entity_name(_KNOWN_PACKAGE_TECH_MAP[low], aliases=alias_map)
    if low in alias_map:
        return alias_map[low]
    return None


def _parse_root_manifests(
    repo_root: Path, alias_map: dict[str, str]
) -> dict[str, set[str]]:
    """Parse root package.json, pyproject.toml, and requirements.txt once per ingest."""
    manifests: dict[str, set[str]] = {}

    pkg_json = repo_root / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
            libs: set[str] = set()
            for section in ("dependencies", "devDependencies", "peerDependencies"):
                deps = data.get(section)
                if isinstance(deps, dict):
                    for dep_name in deps:
                        if resolved := _resolve_package_tech(str(dep_name), alias_map):
                            libs.add(resolved)
            if libs:
                manifests["package.json"] = libs
        except (OSError, ValueError):
            pass

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            with pyproject.open("rb") as fh:
                data = tomllib.load(fh)
            raw_deps: list[str] = []
            proj = data.get("project", {})
            if isinstance(proj, dict):
                raw_deps.extend(str(x) for x in proj.get("dependencies", []) or [])
                opt = proj.get("optional-dependencies", {})
                if isinstance(opt, dict):
                    for group_deps in opt.values():
                        raw_deps.extend(str(x) for x in group_deps or [])
            poetry_deps = data.get("tool", {}).get("poetry", {}).get("dependencies", {})
            if isinstance(poetry_deps, dict):
                raw_deps.extend(str(k) for k in poetry_deps if str(k).lower() != "python")
            libs = set()
            for raw in raw_deps:
                if resolved := _resolve_package_tech(_extract_pkg_name(raw), alias_map):
                    libs.add(resolved)
            if libs:
                manifests["pyproject.toml"] = libs
        except (OSError, ValueError):
            pass

    req_txt = repo_root / "requirements.txt"
    if req_txt.is_file():
        try:
            libs = set()
            for line in req_txt.read_text(encoding="utf-8").splitlines():
                stripped = line.split("#", 1)[0].strip()
                if not stripped or stripped.startswith("-"):
                    continue
                if resolved := _resolve_package_tech(_extract_pkg_name(stripped), alias_map):
                    libs.add(resolved)
            if libs:
                manifests["requirements.txt"] = libs
        except OSError:
            pass

    return manifests


def _compile_manifest_patterns(
    manifest_libs: dict[str, set[str]], alias_map: dict[str, str]
) -> dict[str, list[re.Pattern[str]]]:
    """Build boundary-safe match patterns for every library discovered in manifests."""
    all_libs = {lib for libs in manifest_libs.values() for lib in libs}
    reverse_terms: dict[str, set[str]] = {lib: {lib} for lib in all_libs}

    for alias_key, canonical in alias_map.items():
        if canonical in reverse_terms:
            reverse_terms[canonical].add(alias_key)
    for pkg_name, canonical in _KNOWN_PACKAGE_TECH_MAP.items():
        norm_canon = canonicalize_entity_name(canonical, aliases=alias_map)
        if norm_canon in reverse_terms and not pkg_name.startswith("@"):
            reverse_terms[norm_canon].add(pkg_name)

    compiled: dict[str, list[re.Pattern[str]]] = {}
    for canonical, terms in reverse_terms.items():
        compiled[canonical] = [
            re.compile(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", re.IGNORECASE)
            for t in sorted(terms)
            if t
        ]
    return compiled


def _detect_technologies(
    file_paths: list[str],
    *,
    subject: str = "",
    body: str = "",
    manifest_libs: dict[str, set[str]] | None = None,
    manifest_patterns: dict[str, list[re.Pattern[str]]] | None = None,
    entity_aliases: dict[str, str] | None = None,
) -> list[str]:
    techs: set[str] = set()
    for raw in file_paths:
        p = Path(raw)
        posix_low = p.as_posix().lower()
        name_low = p.name.lower()

        if name_low in _FILENAME_TECH_MAP:
            techs.add(_FILENAME_TECH_MAP[name_low])
        if name_low.startswith("next.config."):
            techs.add("Next.js")
        elif name_low.startswith("vite.config."):
            techs.add("Vite")
        elif name_low.startswith("tailwind.config."):
            techs.add("Tailwind CSS")
        elif name_low.startswith(("dockerfile.", "docker-compose.")):
            techs.add("Docker")
        if ".github/workflows/" in posix_low or posix_low.startswith(".github/workflows/"):
            techs.add("GitHub Actions")

        ext_low = p.suffix.lower()
        if ext_low in _EXTENSION_TECH_MAP:
            techs.add(_EXTENSION_TECH_MAP[ext_low])

    if manifest_libs:
        changed_posix = {Path(fp).as_posix().lower() for fp in file_paths}
        for manifest_name, libs in manifest_libs.items():
            if manifest_name in changed_posix:
                techs.update(libs)

    if manifest_patterns:
        corpus = "\n".join(part for part in (subject, body, *file_paths) if part)
        for lib_name, patterns in manifest_patterns.items():
            if any(pat.search(corpus) for pat in patterns):
                techs.add(lib_name)

    canonicalized = {
        canonicalize_entity_name(t, kind=EntityKind.TECHNOLOGY.value, aliases=entity_aliases)
        for t in techs
    }
    return sorted(t for t in canonicalized if t)


def _is_noise_commit(subject: str, patterns: list[re.Pattern[str]]) -> bool:
    stripped = subject.strip()
    if len(stripped) < 4:
        return True
    return any(pat.search(stripped) for pat in patterns)


def _sanitize_remote_url(raw_url: str) -> str | None:
    """Strip credentials from remote URLs and reject local filesystem paths / `file://` URLs."""
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    low = cleaned.lower()
    if low.startswith("file:") or _WINDOWS_DRIVE_PATH_RE.match(cleaned):
        return None

    if "://" in cleaned:
        parts = urlsplit(cleaned)
        if not parts.scheme or parts.scheme.lower() == "file" or not parts.hostname:
            return None
        host = parts.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        if parts.scheme.lower() == "ssh" and parts.username and parts.password is None:
            if parts.username == "git":
                netloc = f"git@{netloc}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))

    scp = _SCP_REMOTE_RE.match(cleaned)
    if scp:
        user = scp.group("user")
        host = scp.group("host")
        path = scp.group("path").lstrip("/")
        if user == "git":
            return f"git@{host}:{path}"
        return f"ssh://{host}/{path}"

    return None


def _resolve_repo_artifact(repo_path: Path, repo_name: str) -> tuple[str | None, str]:
    """Resolve safe `(uri, external_id)` for a repository without persisting local `file:///`."""
    fallback_id = f"repo:{repo_name.lower()}"
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode == 0:
        sanitized = _sanitize_remote_url(proc.stdout)
        if sanitized:
            return sanitized, fallback_id
    return None, fallback_id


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
    entity_aliases: dict[str, str] | None = None,
) -> GitIngestSummary:
    """Ingest commits from a local git repository into Forge memories & artifacts."""
    root_str = _run_git(repo_path, ["rev-parse", "--show-toplevel"]).strip()
    root_path = Path(root_str).resolve()
    repo_name = (project or root_path.name).strip()
    norm_repo = repo_name.lower()

    alias_map = build_entity_alias_map(entity_aliases)
    manifest_libs = _parse_root_manifests(root_path, alias_map)
    manifest_patterns = _compile_manifest_patterns(manifest_libs, alias_map)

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

    repo_uri, repo_ext_id = _resolve_repo_artifact(root_path, repo_name)

    with db.session() as sess:
        repo_art = db.get_or_create_artifact(
            sess,
            kind=ArtifactKind.REPO.value,
            repo=repo_name,
            external_id=repo_ext_id,
            uri=repo_uri,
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

        techs = _detect_technologies(
            changed_files,
            subject=subj_red.text,
            body=body_red.text,
            manifest_libs=manifest_libs,
            manifest_patterns=manifest_patterns,
            entity_aliases=entity_aliases,
        )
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
                    t_ent = db.get_or_create_entity(
                        sess,
                        EntityKind.TECHNOLOGY.value,
                        tech,
                        aliases=entity_aliases,
                    )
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
