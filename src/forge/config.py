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
    openai_base_url: str = "https://api.openai.com/v1"
    api_key_env: str = ""


class RetrievalConfig(BaseModel):
    """Configuration for hybrid FTS5 + vector + metadata ranking."""

    rrf_k: int = 60
    fts_weight: float = 1.0
    vector_weight: float = 1.0
    recency_weight: float = 0.25
    recency_half_life_days: float = 90.0
    importance_weight: float = 0.15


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
