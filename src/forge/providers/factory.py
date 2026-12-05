"""Provider factory constructing configured adapters."""

from __future__ import annotations

from forge.config import ForgeConfig
from forge.providers.base import EmbeddingProvider, LLMProvider, RerankerProvider
from forge.providers.embeddings import (
    FastEmbedProvider,
    NullEmbeddingProvider,
    OllamaEmbeddingProvider,
    OpenAIEmbeddingProvider,
    SentenceTransformerProvider,
)
from forge.providers.llm import (
    AnthropicLLMProvider,
    GeminiLLMProvider,
    NoLLMProvider,
    OllamaLLMProvider,
    OpenAICompatibleLLMProvider,
)
from forge.providers.reranker import NoRerankerProvider


def build_embedding_provider(config: ForgeConfig) -> EmbeddingProvider:
    """Instantiate the configured embedding provider."""
    cfg = config.embedding
    if cfg.provider == "none":
        return NullEmbeddingProvider()
    if cfg.provider == "fastembed":
        return FastEmbedProvider(model_name=cfg.model)
    if cfg.provider == "ollama":
        return OllamaEmbeddingProvider(model_name=cfg.model, base_url=cfg.ollama_base_url)
    if cfg.provider == "openai":
        return OpenAIEmbeddingProvider(
            model_name=cfg.model,
            base_url=cfg.openai_base_url,
            api_key_env=cfg.openai_api_key_env,
        )
    if cfg.provider == "sentence-transformers":
        return SentenceTransformerProvider(model_name=cfg.model)
    return NullEmbeddingProvider()


def build_llm_provider(config: ForgeConfig) -> LLMProvider:
    """Instantiate the configured LLM provider."""
    cfg = config.llm
    if cfg.provider == "none":
        return NoLLMProvider()
    if cfg.provider == "ollama":
        return OllamaLLMProvider(
            model_name=cfg.model,
            base_url=cfg.ollama_base_url,
            think=cfg.ollama_think,
        )
    if cfg.provider == "openai":
        return OpenAICompatibleLLMProvider(
            model_name=cfg.model,
            base_url=cfg.openai_base_url,
            api_key_env=cfg.api_key_env or "OPENAI_API_KEY",
            allow_cloud=cfg.allow_cloud_llm,
        )
    if cfg.provider == "anthropic":
        return AnthropicLLMProvider(
            model_name=cfg.model,
            api_key_env=cfg.api_key_env or "ANTHROPIC_API_KEY",
            allow_cloud=cfg.allow_cloud_llm,
        )
    if cfg.provider == "gemini":
        return GeminiLLMProvider(
            model_name=cfg.model,
            api_key_env=cfg.api_key_env or "GEMINI_API_KEY",
            allow_cloud=cfg.allow_cloud_llm,
        )
    return NoLLMProvider()


def build_reranker_provider(_config: ForgeConfig) -> RerankerProvider:
    """Instantiate the configured reranker provider."""
    return NoRerankerProvider()
