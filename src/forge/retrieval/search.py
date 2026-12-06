"""Hybrid search (FTS5 + sqlite-vec/numpy + RRF + recency + importance)."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np
from sqlmodel import Session, select

from forge.config import RetrievalConfig, canonicalize_entity_name
from forge.db.engine import DatabaseManager, pack_vector, unpack_vector
from forge.db.models import (
    Artifact,
    Entity,
    EntityLinkStatus,
    Memory,
    MemoryArtifact,
    MemoryEmbedding,
    MemoryEntity,
    MemoryLink,
    MemoryLinkType,
    MemoryStatus,
    SearchLog,
    Visibility,
)
from forge.providers.base import EmbeddingProvider, RerankerProvider

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+")
_RELATIVE_TIME_RE = re.compile(r"^\s*(\d+)\s*(min|h|d|w|mo|m|y)\s*$", re.IGNORECASE)
_ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_time_filter(
    value: str | None,
    *,
    end_of_day: bool = False,
    now: datetime | None = None,
) -> datetime | None:
    """Parse ISO date/datetime or relative strings (e.g. `7d`, `30d`, `6m`, `2w`, `1y`)."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None

    ref = now or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)

    rel_match = _RELATIVE_TIME_RE.match(text)
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        if unit == "min":
            return ref - timedelta(minutes=amount)
        if unit == "h":
            return ref - timedelta(hours=amount)
        if unit == "d":
            return ref - timedelta(days=amount)
        if unit == "w":
            return ref - timedelta(weeks=amount)
        if unit in {"m", "mo"}:
            return ref - timedelta(days=30 * amount)
        if unit == "y":
            return ref - timedelta(days=365 * amount)

    if _ISO_DATE_ONLY_RE.match(text):
        dt = datetime.fromisoformat(text).replace(tzinfo=UTC)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt

    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"Invalid time filter '{value}'. Use ISO date/datetime (2026-11-18) "
            "or relative duration (e.g. 24h, 7d, 30d, 6m, 1y)."
        ) from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def build_fts_query(raw_query: str) -> str:
    """Convert an arbitrary user query into a safe FTS5 MATCH expression."""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _FTS_TOKEN_RE.findall(raw_query):
        cleaned = match.strip(".-/")
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in seen:
            continue
        seen.add(low)
        escaped = cleaned.replace('"', '""')
        if len(cleaned) >= 3 and cleaned.isalnum():
            tokens.append(f'"{escaped}"*')
        else:
            tokens.append(f'"{escaped}"')
    return " OR ".join(tokens)


@dataclass
class SearchFilters:
    """Metadata and privacy filters applied to search queries."""

    project: str | None = None
    memory_type: str | None = None
    tech: str | None = None
    outcome: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    statuses: tuple[str, ...] = (MemoryStatus.APPROVED.value,)
    visibilities: tuple[str, ...] = (
        Visibility.SHAREABLE.value,
        Visibility.PRIVATE.value,
        Visibility.SENSITIVE.value,
    )
    require_evidence: bool = False


@dataclass
class ScoreBreakdown:
    """Detailed ranking contribution breakdown for `--explain`."""

    fts_rank: int | None = None
    vec_rank: int | None = None
    fts_score: float = 0.0
    vec_score: float = 0.0
    recency_score: float = 0.0
    importance_score: float = 0.0
    rerank_score: float | None = None
    type_multiplier: float = 1.0
    superseded_penalty: float = 1.0
    superseded_by: list[str] = field(default_factory=list)
    final_score: float = 0.0


@dataclass
class SearchHit:
    """A single hydrated search result with linked artifacts and entities."""

    memory: Memory
    artifacts: list[Artifact] = field(default_factory=list)
    entities: list[tuple[Entity, MemoryEntity]] = field(default_factory=list)
    superseded_by: list[str] = field(default_factory=list)
    score: float = 0.0
    breakdown: ScoreBreakdown = field(default_factory=ScoreBreakdown)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class HybridRetriever:
    """Executes FTS5 + vector hybrid search with metadata filtering and logging."""

    def __init__(
        self,
        db: DatabaseManager,
        embedding_provider: EmbeddingProvider,
        retrieval_config: RetrievalConfig,
        reranker: RerankerProvider | None = None,
        entity_aliases: dict[str, str] | None = None,
    ) -> None:
        self.db = db
        self.embedding_provider = embedding_provider
        self.config = retrieval_config
        self.reranker = reranker
        self.entity_aliases = entity_aliases

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        filters: SearchFilters | None = None,
        mode: str = "hybrid",
        log_search: bool = True,
    ) -> list[SearchHit]:
        """Run hybrid search and return hydrated, ranked hits."""
        t0 = time.perf_counter()
        active_filters = filters or SearchFilters()
        query_stripped = (query or "").strip()

        eligible_memories = self._load_filtered_memories(active_filters)
        if not eligible_memories:
            self._record_log(query_stripped, mode, t0, [])
            return []

        eligible_map = {m.id: m for m in eligible_memories}
        pool_size = max(limit * 6, 40)

        if not query_stripped:
            ordered = sorted(
                eligible_memories,
                key=lambda m: _ensure_utc(m.occurred_at),
                reverse=True,
            )[:limit]
            hits = self._hydrate_hits(
                [(m, 1.0, ScoreBreakdown(final_score=1.0)) for m in ordered],
                require_evidence=active_filters.require_evidence,
            )
            self._record_log(query_stripped, mode, t0, hits)
            return hits

        fts_ranks: dict[str, int] = {}
        if mode in {"hybrid", "fts"}:
            fts_ranks = self._fts_search(query_stripped, eligible_map, limit=pool_size)

        vec_ranks: dict[str, int] = {}
        if mode in {"hybrid", "vector"} and self.embedding_provider.is_available:
            vec_ranks = self._vector_search(query_stripped, eligible_map, limit=pool_size)

        candidate_ids = set(fts_ranks) | set(vec_ranks)
        if not candidate_ids:
            # Substring fallback for non-tokenized symbols when FTS/vec yield nothing
            low_q = query_stripped.lower()
            fallback_matches = [
                m
                for m in eligible_memories
                if low_q in m.title.lower()
                or low_q in m.normalized_text.lower()
                or (m.lesson and low_q in m.lesson.lower())
            ]
            fallback_matches.sort(key=lambda m: _ensure_utc(m.occurred_at), reverse=True)
            hits = self._hydrate_hits(
                [(m, 0.25, ScoreBreakdown(final_score=0.25)) for m in fallback_matches[:limit]],
                require_evidence=active_filters.require_evidence,
            )
            self._record_log(query_stripped, mode, t0, hits)
            return hits

        now = datetime.now(UTC)
        k = max(self.config.rrf_k, 1)
        half_life = max(self.config.recency_half_life_days, 1.0)
        superseded_map = self._load_superseded_by_map(list(candidate_ids))
        scored: list[tuple[Memory, float, ScoreBreakdown]] = []

        for mid in candidate_ids:
            mem = eligible_map[mid]
            f_rank = fts_ranks.get(mid)
            v_rank = vec_ranks.get(mid)
            f_score = ((k + 1.0) / (k + f_rank)) if f_rank is not None else 0.0
            v_score = ((k + 1.0) / (k + v_rank)) if v_rank is not None else 0.0

            age_days = max((now - _ensure_utc(mem.occurred_at)).total_seconds() / 86400.0, 0.0)
            recency_score = math.exp(-math.log(2.0) * age_days / half_life)
            importance_score = min(max(mem.importance * mem.confidence, 0.0), 1.0)

            base_total = (
                self.config.fts_weight * f_score
                + self.config.vector_weight * v_score
                + self.config.recency_weight * recency_score
                + self.config.importance_weight * importance_score
            )
            superseding_ids = superseded_map.get(mid, [])
            penalty = self.config.superseded_multiplier if superseding_ids else 1.0
            type_mult = float(self.config.type_multipliers.get(mem.type, 1.0))
            total = base_total * penalty * type_mult
            breakdown = ScoreBreakdown(
                fts_rank=f_rank,
                vec_rank=v_rank,
                fts_score=round(f_score, 4),
                vec_score=round(v_score, 4),
                recency_score=round(recency_score, 4),
                importance_score=round(importance_score, 4),
                type_multiplier=round(type_mult, 4),
                superseded_penalty=penalty,
                superseded_by=superseding_ids,
                final_score=round(total, 4),
            )
            scored.append((mem, total, breakdown))

        scored.sort(key=lambda item: item[1], reverse=True)

        if self.reranker is not None and self.reranker.provider_name != "none" and len(scored) > 1:
            top_slice = scored[: max(limit * 2, 10)]
            reranked = self.reranker.rerank(
                query_stripped,
                [(m.id, f"{m.title}\n{m.normalized_text}") for m, _, _ in top_slice],
            )
            rerank_map = dict(reranked)
            for _mem, _score, bd in top_slice:
                if _mem.id in rerank_map:
                    bd.rerank_score = round(rerank_map[_mem.id], 4)
            top_slice.sort(
                key=lambda item: (
                    rerank_map.get(item[0].id, 0.0),
                    item[1],
                ),
                reverse=True,
            )
            scored = top_slice + scored[len(top_slice) :]

        hits = self._hydrate_hits(
            scored[: limit * 2] if active_filters.require_evidence else scored[:limit],
            require_evidence=active_filters.require_evidence,
        )[:limit]

        if log_search:
            self._record_log(query_stripped, mode, t0, hits)
        return hits

    def _load_filtered_memories(self, filters: SearchFilters) -> list[Memory]:
        with Session(self.db.engine) as sess:
            stmt = select(Memory).where(Memory.deleted_at.is_(None))
            if filters.statuses:
                stmt = stmt.where(Memory.status.in_(list(filters.statuses)))
            if filters.visibilities:
                stmt = stmt.where(Memory.visibility.in_(list(filters.visibilities)))
            if filters.project:
                stmt = stmt.where(Memory.project == filters.project)
            if filters.memory_type:
                stmt = stmt.where(Memory.type == filters.memory_type)
            if filters.outcome:
                stmt = stmt.where(Memory.outcome == filters.outcome)
            if filters.since:
                stmt = stmt.where(Memory.occurred_at >= _ensure_utc(filters.since))
            if filters.until:
                stmt = stmt.where(Memory.occurred_at <= _ensure_utc(filters.until))

            rows = list(sess.exec(stmt).all())

            if filters.tech:
                raw_tech_low = filters.tech.strip().lower()
                canonical_tech = canonicalize_entity_name(
                    filters.tech,
                    aliases=self.entity_aliases,
                ).lower()
                tech_candidates = list({raw_tech_low, canonical_tech})
                linked_ids = set(
                    sess.exec(
                        select(MemoryEntity.memory_id)
                        .join(Entity, Entity.id == MemoryEntity.entity_id)
                        .where(
                            MemoryEntity.status == EntityLinkStatus.CONFIRMED.value,
                            Entity.canonical_name.in_(tech_candidates),
                        )
                    ).all()
                )
                filtered: list[Memory] = []
                for mem in rows:
                    in_tags = any(t.lower() in tech_candidates for t in mem.tags)
                    text_low = mem.normalized_text.lower()
                    in_text = any(tok in text_low for tok in tech_candidates)
                    if mem.id in linked_ids or in_tags or in_text:
                        filtered.append(mem)
                return filtered

            return rows

    def _fts_search(
        self, query: str, eligible_map: dict[str, Memory], limit: int
    ) -> dict[str, int]:
        fts_expr = build_fts_query(query)
        if not fts_expr:
            return {}
        ranks: dict[str, int] = {}
        with self.db.raw_connection() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT memory_id,
                           bm25(memories_fts, 3.0, 2.0, 2.0, 1.0, 2.0, 2.0, 1.5, 1.5) AS rank_score
                    FROM memories_fts
                    WHERE memories_fts MATCH ?
                    ORDER BY rank_score
                    LIMIT ?;
                    """,
                    (fts_expr, max(limit * 3, 60)),
                ).fetchall()
            except Exception:
                return {}

        rank_idx = 1
        for row in rows:
            mid = row["memory_id"]
            if mid in eligible_map and mid not in ranks:
                ranks[mid] = rank_idx
                rank_idx += 1
                if rank_idx > limit:
                    break
        return ranks

    def _vector_search(
        self, query: str, eligible_map: dict[str, Memory], limit: int
    ) -> dict[str, int]:
        try:
            q_vec = self.embedding_provider.embed_query(query)
        except Exception:
            return {}
        if not q_vec:
            return {}

        # Primary: sqlite-vec virtual table when dimension matches active index
        active_dim = self.db.get_meta("active_vector_dim")
        active_model = self.db.get_meta("active_embedding_model")
        if (
            self.db.vec_enabled
            and active_dim is not None
            and int(active_dim) == len(q_vec)
            and (active_model is None or active_model == self.embedding_provider.model_name)
        ):
            with self.db.raw_connection() as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_vec';"
                ).fetchone()
                if has_table:
                    try:
                        rows = conn.execute(
                            """
                            SELECT memory_id, distance
                            FROM memories_vec
                            WHERE embedding MATCH ?
                              AND k = ?
                            ORDER BY distance;
                            """,
                            (pack_vector(q_vec), max(limit * 3, 60)),
                        ).fetchall()
                        ranks: dict[str, int] = {}
                        idx = 1
                        for row in rows:
                            mid = row["memory_id"]
                            if float(row["distance"]) > 0.92:
                                continue
                            if mid in eligible_map and mid not in ranks:
                                ranks[mid] = idx
                                idx += 1
                                if idx > limit:
                                    break
                        return ranks
                    except Exception:
                        pass

        # Fallback: compute cosine similarity directly against stored MemoryEmbedding rows
        with Session(self.db.engine) as sess:
            emb_rows = sess.exec(
                select(MemoryEmbedding).where(
                    MemoryEmbedding.model_name == self.embedding_provider.model_name,
                    MemoryEmbedding.vector_dim == len(q_vec),
                    MemoryEmbedding.memory_id.in_(list(eligible_map.keys())),
                )
            ).all()
        if not emb_rows:
            return {}

        q_arr = np.array(q_vec, dtype=np.float32)
        q_norm = float(np.linalg.norm(q_arr)) or 1.0
        sims: list[tuple[str, float]] = []
        for row in emb_rows:
            v_arr = np.array(unpack_vector(row.vector_blob), dtype=np.float32)
            v_norm = float(np.linalg.norm(v_arr)) or 1.0
            cos = float(np.dot(q_arr, v_arr) / (q_norm * v_norm))
            if cos >= 0.08:
                sims.append((row.memory_id, cos))

        sims.sort(key=lambda item: item[1], reverse=True)
        return {mid: idx + 1 for idx, (mid, _sim) in enumerate(sims[:limit])}

    def _load_superseded_by_map(self, target_ids: list[str]) -> dict[str, list[str]]:
        """Map superseded memory IDs -> active superseding memory IDs."""
        if not target_ids:
            return {}
        with Session(self.db.engine) as sess:
            rows = sess.exec(
                select(MemoryLink.target_id, MemoryLink.source_id)
                .join(Memory, Memory.id == MemoryLink.source_id)
                .where(
                    MemoryLink.link_type == MemoryLinkType.SUPERSEDES.value,
                    MemoryLink.target_id.in_(target_ids),
                    Memory.deleted_at.is_(None),
                    Memory.status == MemoryStatus.APPROVED.value,
                )
            ).all()
        mapping: dict[str, list[str]] = {}
        for target_id, source_id in rows:
            mapping.setdefault(target_id, []).append(source_id)
        return mapping

    def _hydrate_hits(
        self,
        items: list[tuple[Memory, float, ScoreBreakdown]],
        *,
        require_evidence: bool,
    ) -> list[SearchHit]:
        if not items:
            return []
        ids = [m.id for m, _, _ in items]
        superseded_map = self._load_superseded_by_map(ids)
        with Session(self.db.engine) as sess:
            art_rows = sess.exec(
                select(MemoryArtifact.memory_id, Artifact)
                .join(Artifact, Artifact.id == MemoryArtifact.artifact_id)
                .where(MemoryArtifact.memory_id.in_(ids))
            ).all()
            ent_rows = sess.exec(
                select(MemoryEntity.memory_id, Entity, MemoryEntity)
                .join(Entity, Entity.id == MemoryEntity.entity_id)
                .where(
                    MemoryEntity.memory_id.in_(ids),
                    MemoryEntity.status == EntityLinkStatus.CONFIRMED.value,
                )
            ).all()

        art_map: dict[str, list[Artifact]] = {}
        for mid, art in art_rows:
            art_map.setdefault(mid, []).append(art)

        ent_map: dict[str, list[tuple[Entity, MemoryEntity]]] = {}
        for mid, ent, link in ent_rows:
            ent_map.setdefault(mid, []).append((ent, link))

        hits: list[SearchHit] = []
        for mem, score, bd in items:
            arts = art_map.get(mem.id, [])
            if require_evidence and not arts:
                continue
            sup_by = superseded_map.get(mem.id, [])
            if sup_by and not bd.superseded_by:
                bd.superseded_by = sup_by
            hits.append(
                SearchHit(
                    memory=mem,
                    artifacts=arts,
                    entities=ent_map.get(mem.id, []),
                    superseded_by=sup_by,
                    score=score,
                    breakdown=bd,
                )
            )
        return hits

    def _record_log(self, query: str, mode: str, start_time: float, hits: list[SearchHit]) -> None:
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        has_ev = bool(hits and hits[0].artifacts)
        with self.db.session() as sess:
            sess.add(
                SearchLog(
                    query=query or "*",
                    mode=mode,
                    latency_ms=round(elapsed_ms, 3),
                    result_count=len(hits),
                    top_result_has_evidence=has_ev,
                )
            )
