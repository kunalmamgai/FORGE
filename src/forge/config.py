"""Configuration management for Forge."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Literal

import tomli_w
from pydantic import BaseModel, Field, field_validator


class EmbeddingConfig(BaseModel):
    """Configuration for embedding generation and re-indexing."""

    provider: Literal["fastembed", "ollama", "openai", "sentence-transformers", "none"] = (
        "fastembed"
    )
    model: str = "BAAI/bge-small-en-v1.5"
    version: str = "v1"
    chunking_strategy: str = "whole_memory_v1"
    ollama_base_url: str = "http://127.0.0.1:11434"
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key_env: str = "OPENAI_API_KEY"
    fallback_to_fts_on_error: bool = True


class LLMConfig(BaseModel):
    """Configuration for optional LLM synthesis and extraction."""

    provider: Literal["none", "ollama", "openai", "anthropic", "gemini"] = "none"
    model: str = "llama3.1"
    extraction_prompt_version: str = "extract_v1"
    allow_cloud_llm: bool = False
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_think: bool = False
    openai_base_url: str = "https://api.openai.com/v1"
    api_key_env: str = ""


class RetrievalConfig(BaseModel):
    """Configuration for hybrid FTS5 + vector + metadata ranking."""

    rrf_k: int = 25
    fts_weight: float = 1.0
    vector_weight: float = 1.0
    recency_weight: float = 0.25
    recency_half_life_days: float = 90.0
    importance_weight: float = 0.15
    min_vector_similarity: float = 0.35
    exact_match_boost: float = 1.5
    superseded_multiplier: float = 0.5
    duplicate_similarity_threshold: float = 0.88
    type_multipliers: dict[str, float] = Field(
        default_factory=lambda: {
            "decision": 1.15,
            "bug": 1.15,
            "learning": 1.12,
            "note": 1.00,
            "commit": 0.60,
        }
    )


DEFAULT_ENTITY_ALIASES: dict[str, str] = {
    "next": "Next.js",
    "nextjs": "Next.js",
    "next.js": "Next.js",
    "postgres": "PostgreSQL",
    "postgresql": "PostgreSQL",
    "pg": "PostgreSQL",
    "ts": "TypeScript",
    "typescript": "TypeScript",
    "js": "JavaScript",
    "javascript": "JavaScript",
    "node": "Node.js",
    "nodejs": "Node.js",
    "node.js": "Node.js",
    "tailwind": "Tailwind CSS",
    "tailwindcss": "Tailwind CSS",
    "tailwind css": "Tailwind CSS",
    "three": "Three.js",
    "threejs": "Three.js",
    "three.js": "Three.js",
    "react": "React",
    "reactjs": "React",
    "gsap": "GSAP",
    "lenis": "Lenis",
    "vite": "Vite",
    "fastapi": "FastAPI",
    "sqlite": "SQLite",
    "sqlite3": "SQLite",
    "razorpay": "Razorpay",
    "ollama": "Ollama",
    "docker": "Docker",
    "python": "Python",
    "rust": "Rust",
    "go": "Go",
    "golang": "Go",
    "java": "Java",
    "kotlin": "Kotlin",
    "cpp": "C++",
    "c++": "C++",
    "csharp": "C#",
    "c#": "C#",
    "ruby": "Ruby",
    "sql": "SQL",
    "shell": "Shell",
    "bash": "Shell",
    "powershell": "PowerShell",
    "yaml": "YAML",
    "terraform": "Terraform",
    "github actions": "GitHub Actions",
    "github-actions": "GitHub Actions",
    "pydantic": "Pydantic",
    "sqlalchemy": "SQLAlchemy",
    "sqlmodel": "SQLModel",
    "pytest": "pytest",
    "uvicorn": "Uvicorn",
    "httpx": "httpx",
    "typer": "Typer",
    "ruff": "Ruff",
    "redis": "Redis",
    "prisma": "Prisma",
    "drizzle": "Drizzle ORM",
    "drizzle-orm": "Drizzle ORM",
    "vercel": "Vercel",
}


def build_entity_alias_map(custom_aliases: dict[str, str] | None = None) -> dict[str, str]:
    """Merge built-in entity aliases with case-insensitive user overrides."""
    merged = dict(DEFAULT_ENTITY_ALIASES)
    if custom_aliases:
        for raw_key, raw_val in custom_aliases.items():
            key = raw_key.strip().lower()
            val = raw_val.strip()
            if key and val:
                merged[key] = val
    return merged


def canonicalize_entity_name(
    name: str,
    *,
    kind: str | None = None,
    aliases: dict[str, str] | None = None,
) -> str:
    """Resolve an entity name through the canonical technology/skill alias table."""
    cleaned = name.strip()
    if not cleaned:
        return ""
    if kind in {"project", "person", "company"}:
        return cleaned
    alias_map = build_entity_alias_map(aliases)
    return alias_map.get(cleaned.lower(), cleaned)


class EntitiesConfig(BaseModel):
    """Configuration for graph entity canonicalization aliases."""

    aliases: dict[str, str] = Field(default_factory=dict)


class RedactionConfig(BaseModel):
    """Configuration for ingestion-time secret and PII redaction."""

    enabled: bool = True
    allowlist: list[str] = Field(default_factory=list)


class GitIngestConfig(BaseModel):
    """Configuration for `forge add --from-git`."""

    skip_merge_commits: bool = True
    default_limit: int = 50
    noise_patterns: list[str] = Field(
        default_factory=lambda: [
            r"^wip\b",
            r"^fixup!",
            r"^squash!",
            r"^typo\b",
            r"^lint\b",
            r"^format\b",
            r"^fmt\b",
            r"^chore(?:\([^)]+\))?:\s*(?:bump|format|lint|whitespace)\b",
            r"^merge\s+(?:branch|pull request|remote-tracking)\b",
        ]
    )


class ServerConfig(BaseModel):
    """Configuration for the local FastAPI HTTP server."""

    host: str = "127.0.0.1"
    port: int = 8765

    @field_validator("host")
    @classmethod
    def validate_loopback(cls, value: str) -> str:
        """Restrict HTTP server binding to loopback addresses by default."""
        allowed = {"127.0.0.1", "localhost", "::1"}
        if value not in allowed and os.environ.get("FORGE_ALLOW_NON_LOCALHOST") != "1":
            raise ValueError(
                f"Refusing non-loopback host '{value}'. Use 127.0.0.1/localhost "
                "or set FORGE_ALLOW_NON_LOCALHOST=1 explicitly."
            )
        return value


class ForgeConfig(BaseModel):
    """Top-level Forge configuration."""

    home_dir: Path = Field(default_factory=lambda: Path.home() / ".forge")
    db_path: Path | None = None
    config_path: Path | None = None
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    redaction: RedactionConfig = Field(default_factory=RedactionConfig)
    git: GitIngestConfig = Field(default_factory=GitIngestConfig)
    entities: EntitiesConfig = Field(default_factory=EntitiesConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)

    def resolved_home(self) -> Path:
        """Return expanded home directory path."""
        return self.home_dir.expanduser().resolve()

    def resolved_db_path(self) -> Path:
        """Return resolved SQLite database file path."""
        if self.db_path is not None:
            return self.db_path.expanduser().resolve()
        return self.resolved_home() / "forge.db"

    def resolved_config_path(self) -> Path:
        """Return resolved TOML configuration file path."""
        if self.config_path is not None:
            return self.config_path.expanduser().resolve()
        return self.resolved_home() / "config.toml"

    def ensure_dirs(self) -> None:
        """Create Forge home and database parent directories if missing."""
        self.resolved_home().mkdir(parents=True, exist_ok=True)
        self.resolved_db_path().parent.mkdir(parents=True, exist_ok=True)


def _apply_env_overrides(raw: dict) -> dict:
    """Apply `FORGE_*` environment variable overrides onto parsed config data."""
    if env_emb := os.environ.get("FORGE_EMBEDDING_PROVIDER"):
        raw.setdefault("embedding", {})["provider"] = env_emb
    if env_emb_model := os.environ.get("FORGE_EMBEDDING_MODEL"):
        raw.setdefault("embedding", {})["model"] = env_emb_model
    if env_llm := os.environ.get("FORGE_LLM_PROVIDER"):
        raw.setdefault("llm", {})["provider"] = env_llm
    if env_llm_model := os.environ.get("FORGE_LLM_MODEL"):
        raw.setdefault("llm", {})["model"] = env_llm_model
    if os.environ.get("FORGE_ALLOW_CLOUD_LLM") == "1":
        raw.setdefault("llm", {})["allow_cloud_llm"] = True
    if env_host := os.environ.get("FORGE_HOST"):
        raw.setdefault("server", {})["host"] = env_host
    if env_port := os.environ.get("FORGE_PORT"):
        raw.setdefault("server", {})["port"] = int(env_port)
    return raw


def load_config(
    home_dir: Path | str | None = None,
    db_path: Path | str | None = None,
) -> ForgeConfig:
    """Load Forge configuration from TOML file and environment overrides."""
    resolved_home = Path(
        home_dir or os.environ.get("FORGE_HOME") or (Path.home() / ".forge")
    ).expanduser()
    resolved_cfg_path = resolved_home / "config.toml"

    raw: dict = {}
    if resolved_cfg_path.exists():
        with resolved_cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)

    raw = _apply_env_overrides(raw)
    raw["home_dir"] = str(resolved_home)
    raw["config_path"] = str(resolved_cfg_path)

    explicit_db = db_path or os.environ.get("FORGE_DB")
    if explicit_db is not None:
        raw["db_path"] = str(Path(explicit_db).expanduser())
    elif "db_path" in raw and raw["db_path"] is not None:
        raw["db_path"] = str(Path(raw["db_path"]).expanduser())

    return ForgeConfig.model_validate(raw)


def save_config(config: ForgeConfig, overwrite: bool = False) -> Path:
    """Write configuration to TOML on disk."""
    config.ensure_dirs()
    cfg_path = config.resolved_config_path()
    if cfg_path.exists() and not overwrite:
        return cfg_path

    data = config.model_dump(mode="json", exclude={"home_dir", "config_path", "db_path"})
    with cfg_path.open("wb") as fh:
        tomli_w.dump(data, fh)
    return cfg_path
