"""Hybrid search (FTS5 + sqlite-vec/numpy + RRF + recency + importance)."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

import numpy as np
from sqlmodel import Session, select

from forge.config import RetrievalConfig, canonicalize_entity_name
from forge.db.engine import DatabaseManager, pack_vector, unpack_vector
from forge.db.models import (
    Artifact,
    ArtifactKind,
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
_EXACT_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)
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
    vec_similarity: float | None = None
    fts_score: float = 0.0
    vec_score: float = 0.0
    recency_score: float = 0.0
    importance_score: float = 0.0
    exact_match_boost: float = 0.0
    rerank_score: float | None = None
    type_multiplier: float = 1.0
    superseded_penalty: float = 1.0
    superseded_by: list[str] = field(default_factory=list)
    final_score: float = 0.0


def _extract_exact_query_tokens(query: str) -> tuple[set[str], set[str], set[str], set[str]]:
    """Extract normalized SHA, path/basename, source_key, and explicit repo tokens."""
    sha_tokens: set[str] = set()
    path_tokens: set[str] = set()
    source_key_tokens: set[str] = set()
    explicit_repo_tokens: set[str] = set()

    for raw in query.split():
        cleaned = raw.strip("\"'`()[]{}<>,;!?")
        if not cleaned:
            continue
        candidates = [cleaned]
        stripped_dot = cleaned.rstrip(".")
        if stripped_dot and stripped_dot != cleaned:
            candidates.append(stripped_dot)

        for cand in candidates:
            low = cand.lower()
            if _EXACT_SHA_RE.match(low):
                sha_tokens.add(low)
                continue
            if low.startswith("git:"):
                source_key_tokens.add(low)
                parts = low.split(":", 2)
                if len(parts) == 3 and _EXACT_SHA_RE.match(parts[2]):
                    sha_tokens.add(parts[2])
                continue
            if ":" in low and not low.startswith(("http://", "https://")):
                prefix, val = low.split(":", 1)
                prefix = prefix.strip()
                val = val.strip().replace("\\", "/")
                if not val:
                    continue
                if prefix in {"commit", "sha"}:
                    sha_part = val.split("@", 1)[-1]
                    if _EXACT_SHA_RE.match(sha_part):
                        sha_tokens.add(sha_part)
                    else:
                        path_tokens.add(val)
                elif prefix == "repo":
                    explicit_repo_tokens.add(val)
                elif prefix in {"file", "pr", "pull_request", "issue", "url", "note"}:
                    path_tokens.add(val)
                continue

            norm_path = low.replace("\\", "/")
            if len(norm_path) >= 3:
                path_tokens.add(norm_path)

    return sha_tokens, path_tokens, source_key_tokens, explicit_repo_tokens


@dataclass
class SearchHit:
    """A single hydrated search result with linked artifacts and entities."""

    memory: Memory
    artifacts: list[Artifact] = field(default_factory=list)
    entities: list[tuple[Entity, MemoryEntity]] = field(default_factory=list)
    superseded_by: list[str] = field(default_factory=list)
    stale_warnings: list[str] = field(default_factory=list)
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
        caller: str = "unknown",
    ) -> list[SearchHit]:
        """Run hybrid search and return hydrated, ranked hits."""
        t0 = time.perf_counter()
        active_filters = filters or SearchFilters()
        query_stripped = (query or "").strip()

        eligible_memories = self._load_filtered_memories(active_filters)
        if not eligible_memories:
            if log_search:
                self._record_log(query_stripped, mode, t0, [], caller=caller)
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
            if log_search:
                self._record_log(query_stripped, mode, t0, hits, caller=caller)
            return hits

        fts_ranks: dict[str, int] = {}
        if mode in {"hybrid", "fts"}:
            fts_ranks = self._fts_search(query_stripped, eligible_map, limit=pool_size)

        vec_results: dict[str, tuple[int, float]] = {}
        if mode in {"hybrid", "vector"} and self.embedding_provider.is_available:
            vec_results = self._vector_search(query_stripped, eligible_map, limit=pool_size)

        exact_match_ids = self._find_exact_artifact_matches(
            query_stripped, eligible_map, active_filters
        )
        candidate_ids = set(fts_ranks) | set(vec_results) | exact_match_ids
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
            if log_search:
                self._record_log(query_stripped, mode, t0, hits, caller=caller)
            return hits

        now = datetime.now(UTC)
        k = max(self.config.rrf_k, 1)
        half_life = max(self.config.recency_half_life_days, 1.0)
        min_sim = max(0.0, min(1.0, float(self.config.min_vector_similarity)))
        sat_sim = min(1.0, max(0.70, min_sim + 0.30))
        sim_span = max(sat_sim - min_sim, 0.01)
        superseded_map = self._load_superseded_by_map(list(candidate_ids))
        scored: list[tuple[Memory, float, ScoreBreakdown]] = []

        for mid in candidate_ids:
            mem = eligible_map[mid]
            f_rank = fts_ranks.get(mid)
            v_entry = vec_results.get(mid)
            v_rank = v_entry[0] if v_entry is not None else None
            v_sim = v_entry[1] if v_entry is not None else None

            f_score = ((k + 1.0) / (k + f_rank)) if f_rank is not None else 0.0
            v_rrf = ((k + 1.0) / (k + v_rank)) if v_rank is not None else 0.0
            if v_sim is not None:
                sim_scale = min(1.0, 0.1 + 0.9 * max(0.0, v_sim - min_sim) / sim_span)
                v_score = v_rrf * sim_scale
            else:
                v_score = 0.0

            age_days = max((now - _ensure_utc(mem.occurred_at)).total_seconds() / 86400.0, 0.0)
            recency_score = math.exp(-math.log(2.0) * age_days / half_life)
            importance_score = min(max(mem.importance * mem.confidence, 0.0), 1.0)

            is_exact = mid in exact_match_ids
            exact_boost = float(self.config.exact_match_boost) if is_exact else 0.0

            meta_scale = 1.0
            if mode == "hybrid" and fts_ranks and f_rank is None and not is_exact:
                meta_scale = max(0.0, v_sim or 0.0)

            base_total = (
                self.config.fts_weight * f_score
                + self.config.vector_weight * v_score
                + meta_scale
                * (
                    self.config.recency_weight * recency_score
                    + self.config.importance_weight * importance_score
                )
                + exact_boost
            )
            superseding_ids = superseded_map.get(mid, [])
            penalty = self.config.superseded_multiplier if superseding_ids else 1.0
            raw_type_mult = float(self.config.type_multipliers.get(mem.type, 1.0))
            type_mult = max(raw_type_mult, 1.0) if is_exact else raw_type_mult
            total = base_total * penalty * type_mult
            breakdown = ScoreBreakdown(
                fts_rank=f_rank,
                vec_rank=v_rank,
                vec_similarity=round(v_sim, 4) if v_sim is not None else None,
                fts_score=round(f_score, 4),
                vec_score=round(v_score, 4),
                recency_score=round(recency_score, 4),
                importance_score=round(importance_score, 4),
                exact_match_boost=round(exact_boost, 4),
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
            self._record_log(query_stripped, mode, t0, hits, caller=caller)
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

    def _find_exact_artifact_matches(
        self,
        query: str,
        eligible_map: dict[str, Memory],
        filters: SearchFilters,
    ) -> set[str]:
        """Match exact/prefix SHA, file path/basename, or source_key across eligible rows."""
        if not eligible_map:
            return set()

        sha_tokens, path_tokens, source_key_tokens, explicit_repo_tokens = (
            _extract_exact_query_tokens(query)
        )
        if not (sha_tokens or path_tokens or source_key_tokens or explicit_repo_tokens):
            return set()

        matched: set[str] = set()
        eligible_ids = list(eligible_map.keys())

        for mid, mem in eligible_map.items():
            if mem.deleted_at is not None:
                continue
            if mem.source_key:
                s_low = mem.source_key.strip().lower()
                if s_low in source_key_tokens:
                    matched.add(mid)
                    continue
                if s_low.startswith("git:") and sha_tokens:
                    parts = s_low.split(":", 2)
                    if len(parts) == 3 and any(parts[2].startswith(tok) for tok in sha_tokens):
                        matched.add(mid)
                        continue
            if mem.source_uri and sha_tokens:
                uri_low = mem.source_uri.strip().lower()
                if "@" in uri_low:
                    sha_tail = uri_low.rsplit("@", 1)[-1]
                    if any(sha_tail.startswith(tok) for tok in sha_tokens):
                        matched.add(mid)

        with Session(self.db.engine) as sess:
            stmt = (
                select(MemoryArtifact.memory_id, Artifact)
                .join(Artifact, Artifact.id == MemoryArtifact.artifact_id)
                .join(Memory, Memory.id == MemoryArtifact.memory_id)
                .where(
                    MemoryArtifact.memory_id.in_(eligible_ids),
                    Memory.deleted_at.is_(None),
                )
            )
            if filters.statuses:
                stmt = stmt.where(Memory.status.in_(list(filters.statuses)))
            if filters.visibilities:
                stmt = stmt.where(Memory.visibility.in_(list(filters.visibilities)))
            if filters.project:
                stmt = stmt.where(Memory.project == filters.project)
            rows = sess.exec(stmt).all()

        for mid, art in rows:
            if mid in matched:
                continue
            if art.kind == ArtifactKind.REPO.value:
                if explicit_repo_tokens:
                    candidates = {
                        v.strip().lower() for v in (art.repo, art.external_id, art.uri) if v
                    }
                    if candidates & explicit_repo_tokens or {
                        f"repo:{r}" for r in explicit_repo_tokens
                    } & candidates:
                        matched.add(mid)
                continue

            if sha_tokens:
                if art.sha and any(art.sha.lower().startswith(tok) for tok in sha_tokens):
                    matched.add(mid)
                    continue
                if art.kind == ArtifactKind.COMMIT.value and art.external_id:
                    ext_low = art.external_id.strip().lower()
                    if any(ext_low.startswith(tok) for tok in sha_tokens):
                        matched.add(mid)
                        continue

            if path_tokens:
                for raw_val in (art.external_id, art.uri):
                    if not raw_val:
                        continue
                    norm_val = raw_val.strip().replace("\\", "/").lower()
                    base_val = PurePosixPath(norm_val).name
                    for tok in path_tokens:
                        if norm_val == tok:
                            matched.add(mid)
                            break
                        if "/" in tok and norm_val.endswith(f"/{tok}"):
                            matched.add(mid)
                            break
                        if "/" not in tok and base_val == tok:
                            matched.add(mid)
                            break
                    if mid in matched:
                        break

        return matched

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
    ) -> dict[str, tuple[int, float]]:
        try:
            q_vec = self.embedding_provider.embed_query(query)
        except Exception:
            return {}
        if not q_vec:
            return {}

        min_sim = max(0.0, min(1.0, float(self.config.min_vector_similarity)))

        # Primary: sqlite-vec virtual table when dimension matches active index.
        # Note: database/engine.py creates memories_vec with distance_metric=cosine
        # where distance = 1.0 - cosine_similarity (0.0 ideal, 1.0 orthogonal, 2.0 opposite).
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
                            (pack_vector(q_vec), max(limit * 5, 100)),
                        ).fetchall()
                        results: dict[str, tuple[int, float]] = {}
                        idx = 1
                        for row in rows:
                            mid = row["memory_id"]
                            sim = max(-1.0, min(1.0, 1.0 - float(row["distance"])))
                            if sim < min_sim:
                                continue
                            if mid in eligible_map and mid not in results:
                                results[mid] = (idx, sim)
                                idx += 1
                                if idx > limit:
                                    break
                        return results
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
            cos = max(-1.0, min(1.0, float(np.dot(q_arr, v_arr) / (q_norm * v_norm))))
            if cos >= min_sim:
                sims.append((row.memory_id, cos))

        sims.sort(key=lambda item: item[1], reverse=True)
        return {mid: (idx + 1, sim) for idx, (mid, sim) in enumerate(sims[:limit])}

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

    def _record_log(
        self,
        query: str,
        mode: str,
        start_time: float,
        hits: list[SearchHit],
        *,
        caller: str = "unknown",
    ) -> None:
        cleaned_query = (query or "").strip()
        if not cleaned_query or cleaned_query == "*":
            return
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        has_ev = bool(hits and hits[0].artifacts)
        norm_caller = (caller or "unknown").strip().lower() or "unknown"
        returned_ids = json.dumps([h.memory.id for h in hits[:10]])
        top_score = round(float(hits[0].score), 4) if hits else None
        with self.db.session() as sess:
            sess.add(
                SearchLog(
                    query=cleaned_query,
                    mode=mode,
                    caller=norm_caller,
                    latency_ms=round(elapsed_ms, 3),
                    result_count=len(hits),
                    top_result_has_evidence=has_ev,
                    returned_memory_ids=returned_ids,
                    top_score=top_score,
                )
            )
