"""Personal retrieval evaluation harness (Hit@1, Hit@5, Hit@10, MRR, p50/p95 latency)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from forge.retrieval.search import HybridRetriever, SearchFilters


@dataclass
class EvalCaseResult:
    """Evaluation result for a single test query."""

    query: str
    expected_ids: list[str]
    expected_titles: list[str]
    retrieved_ids: list[str]
    hit_at_1: bool
    hit_at_5: bool
    hit_at_10: bool
    reciprocal_rank: float
    top_has_evidence: bool
    latency_ms: float
    matched_rank: int | None = None
    top_hit_id: str | None = None
    top_hit_title: str | None = None


@dataclass
class EvalReport:
    """Aggregate retrieval benchmark metrics."""

    total_cases: int
    hit_at_1: float
    hit_at_5: float
    hit_at_10: float
    mrr: float
    evidence_rate: float
    p50_latency_ms: float
    p95_latency_ms: float
    cases: list[EvalCaseResult] = field(default_factory=list)


def run_eval_file(retriever: HybridRetriever, dataset_path: Path) -> EvalReport:
    """Evaluate hybrid retrieval precision and latency against a labeled JSON question set."""
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    items = raw["cases"] if isinstance(raw, dict) else raw

    case_results: list[EvalCaseResult] = []
    latencies: list[float] = []

    for item in items:
        query = str(item["query"])
        expected_ids = [str(x) for x in item.get("expected_memory_ids", [])]
        expected_titles = [str(x).lower() for x in item.get("expected_titles", [])]
        filters = SearchFilters(
            project=item.get("project"),
            memory_type=item.get("memory_type"),
        )

        t0 = time.perf_counter()
        hits = retriever.search(query, limit=10, filters=filters, log_search=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(elapsed_ms)

        first_match_rank: int | None = None
        for idx, hit in enumerate(hits, start=1):
            id_match = hit.memory.id in expected_ids
            title_match = any(t in hit.memory.title.lower() for t in expected_titles)
            if id_match or title_match:
                first_match_rank = idx
                break

        rr = (1.0 / first_match_rank) if first_match_rank is not None else 0.0
        case_results.append(
            EvalCaseResult(
                query=query,
                expected_ids=expected_ids,
                expected_titles=expected_titles,
                retrieved_ids=[h.memory.id for h in hits],
                hit_at_1=first_match_rank == 1,
                hit_at_5=first_match_rank is not None and first_match_rank <= 5,
                hit_at_10=first_match_rank is not None and first_match_rank <= 10,
                reciprocal_rank=round(rr, 4),
                top_has_evidence=bool(hits and hits[0].artifacts),
                latency_ms=round(elapsed_ms, 3),
                matched_rank=first_match_rank,
                top_hit_id=hits[0].memory.id if hits else None,
                top_hit_title=hits[0].memory.title if hits else None,
            )
        )

    n = max(len(case_results), 1)
    p50 = float(np.percentile(latencies, 50)) if latencies else 0.0
    p95 = float(np.percentile(latencies, 95)) if latencies else 0.0

    return EvalReport(
        total_cases=len(case_results),
        hit_at_1=round(sum(1 for c in case_results if c.hit_at_1) / n, 4),
        hit_at_5=round(sum(1 for c in case_results if c.hit_at_5) / n, 4),
        hit_at_10=round(sum(1 for c in case_results if c.hit_at_10) / n, 4),
        mrr=round(sum(c.reciprocal_rank for c in case_results) / n, 4),
        evidence_rate=round(sum(1 for c in case_results if c.top_has_evidence) / n, 4),
        p50_latency_ms=round(p50, 3),
        p95_latency_ms=round(p95, 3),
        cases=case_results,
    )
