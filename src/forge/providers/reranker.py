"""Optional second-stage search rerankers."""

from __future__ import annotations


class NoRerankerProvider:
    """Default no-op reranker preserving first-stage hybrid scores."""

    provider_name = "none"

    def rerank(self, query: str, documents: list[tuple[str, str]]) -> list[tuple[str, float]]:
        total = max(len(documents), 1)
        return [
            (mem_id, float(total - idx) / total) for idx, (mem_id, _doc) in enumerate(documents)
        ]
