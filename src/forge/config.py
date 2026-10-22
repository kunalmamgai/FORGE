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
