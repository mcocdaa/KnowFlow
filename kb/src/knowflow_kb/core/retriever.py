"""Calibrated hybrid lexical + dense retriever with optional cross-encoder reranking."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from collections.abc import Set as AbstractSet

from knowflow_kb.core.models import (
    PROFILE_PRECISION,
    Document,
    ScoringConfig,
    SearchHit,
    SearchQuery,
    SearchResult,
)
from knowflow_kb.core.protocols import Embedder, Reranker, SnapshotHandle
from knowflow_kb.core.tokenizer import tokenize_for_index, tokenize_for_query

logger = logging.getLogger(__name__)

_MIN_POOL_SIZE = 20
_RERANKER_BLEND_WEIGHT = 0.65
_SINGLE_LEG_SUPPORT_START = 0.65
_SINGLE_LEG_SUPPORT_SLOPE = 0.50


def _clamp_unit(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return float(value)


def _calibrate_dense(cosine: float, config: ScoringConfig) -> float:
    span = config.dense_ceiling - config.dense_floor
    return _clamp_unit((float(cosine) - config.dense_floor) / span)


def _coverage_modifier(query_terms: AbstractSet[str], doc_terms: AbstractSet[str]) -> float:
    """Compute query-token coverage multiplier in ``[0.20, 1.0]``.

    Prevents a single accidental common-word match from saturating lexical score
    while preserving full strength on concise exact queries and proportional
    multi-term overlap.
    """
    if not query_terms:
        return 1.0
    matched_count = len(query_terms & doc_terms)
    if matched_count == 0:
        return 0.20
    coverage = matched_count / float(len(query_terms))
    if matched_count == 1:
        return 0.20 + 0.80 * coverage
    return 0.20 + 0.80 * math.sqrt(coverage)


def _calibrate_lexical(
    bm25_pos: float,
    query_terms: AbstractSet[str],
    doc_terms: AbstractSet[str],
    config: ScoringConfig,
) -> float:
    if bm25_pos <= 0.0:
        return 0.0
    saturated = 1.0 - math.exp(-float(bm25_pos) / config.lexical_saturation_k)
    return _clamp_unit(saturated * _coverage_modifier(query_terms, doc_terms))


class HybridRetriever:
    """Stateless hybrid FTS5 BM25 + dense cosine retriever with calibrated ``[0, 1]`` scoring."""

    def __init__(
        self,
        embedder: Embedder | None = None,
        reranker: Reranker | None = None,
        scoring: ScoringConfig | None = None,
    ) -> None:
        self._embedder = embedder
        self._reranker = reranker
        self._scoring = scoring

    def _resolve_scoring(self, snapshot: SnapshotHandle) -> ScoringConfig:
        if self._scoring is not None:
            return self._scoring
        override = snapshot.manifest.metadata.get("scoring")
        if isinstance(override, Mapping):
            try:
                return ScoringConfig.from_dict(override)
            except Exception:
                logger.warning("Ignoring invalid manifest scoring metadata override", exc_info=True)
        return ScoringConfig()

    def is_embedder_compatible(self, snapshot: SnapshotHandle) -> tuple[bool, str | None]:
        """Check whether the configured embedder is compatible with ``snapshot`` vectors.

        Returns ``(True, None)`` when compatible (or when either side is lexical-only),
        or ``(False, reason)`` when dense dimensions or embedding model IDs mismatch.
        """
        manifest = snapshot.manifest
        if manifest.embedding_dim <= 0 or self._embedder is None or self._embedder.dimension <= 0:
            return True, None

        embedder_dim = self._embedder.dimension
        if embedder_dim != manifest.embedding_dim:
            return (
                False,
                f"embedder dimension ({embedder_dim}) mismatches snapshot "
                f"embedding_dim ({manifest.embedding_dim})",
            )

        manifest_model = manifest.embedding_model.strip()
        embedder_model = self._embedder.model_id.strip()
        if manifest_model and embedder_model != manifest_model:
            return (
                False,
                f"embedder model ({embedder_model!r}) mismatches snapshot "
                f"embedding_model ({manifest_model!r})",
            )
        return True, None

    def _is_dense_available(self, snapshot: SnapshotHandle) -> bool:
        if self._embedder is None:
            return False
        if snapshot.manifest.embedding_dim <= 0 or self._embedder.dimension <= 0:
            return False
        compatible, reason = self.is_embedder_compatible(snapshot)
        if not compatible:
            logger.warning(
                "Incompatible embedder for snapshot %s: %s; falling back to lexical-only retrieval",
                snapshot.manifest.kb_revision,
                reason,
            )
            return False
        return True

    def search(self, snapshot: SnapshotHandle, query: SearchQuery) -> SearchResult:
        manifest = snapshot.manifest
        if not query.text or not query.text.strip():
            return SearchResult(kb_id=manifest.kb_id, kb_revision=manifest.kb_revision, hits=())

        allowed_doc_ids = snapshot.filter_doc_ids(kinds=query.kinds, facets=query.facets)
        if allowed_doc_ids is not None and len(allowed_doc_ids) == 0:
            return SearchResult(kb_id=manifest.kb_id, kb_revision=manifest.kb_revision, hits=())

        config = self._resolve_scoring(snapshot)
        pool_size = max(query.top_k * config.candidate_pool_multiplier, _MIN_POOL_SIZE)

        query_tokens = tokenize_for_query(query.text, max_terms=24)
        search_lex_terms = getattr(snapshot, "search_lexical_terms", None)
        if callable(search_lex_terms):
            lex_results = search_lex_terms(
                query_tokens,
                limit=pool_size,
                allowed_doc_ids=allowed_doc_ids,
            )
        else:
            lex_results = snapshot.search_lexical(
                query.text,
                limit=pool_size,
                allowed_doc_ids=allowed_doc_ids,
            )
        lex_raw: dict[str, float] = {doc_id: float(score) for doc_id, score in lex_results}
        lex_rank: dict[str, int] = {
            doc_id: rank for rank, (doc_id, _) in enumerate(lex_results, start=1)
        }

        dense_enabled = self._is_dense_available(snapshot)
        dense_raw: dict[str, float] = {}
        dense_rank: dict[str, int] = {}
        if dense_enabled and self._embedder is not None:
            query_vector = self._embedder.embed_query(query.text)
            if query_vector.reshape(-1).shape[0] == manifest.embedding_dim:
                dense_results = snapshot.search_dense(
                    query_vector,
                    limit=pool_size,
                    allowed_doc_ids=allowed_doc_ids,
                )
                dense_raw = {doc_id: float(score) for doc_id, score in dense_results}
                dense_rank = {
                    doc_id: rank for rank, (doc_id, _) in enumerate(dense_results, start=1)
                }
            else:
                dense_enabled = False

        candidate_ids = sorted(set(lex_raw) | set(dense_raw))
        if not candidate_ids:
            return SearchResult(kb_id=manifest.kb_id, kb_revision=manifest.kb_revision, hits=())

        # Batch-fetch cached L1 summaries (omitting L2 detail_payload) and pre-tokenized terms.
        summary_docs = snapshot.get_documents_summary(candidate_ids)
        get_doc_terms = getattr(snapshot, "get_document_terms", None)
        if callable(get_doc_terms):
            doc_terms_map: dict[str, frozenset[str]] = get_doc_terms(candidate_ids)
        else:
            doc_terms_map = {
                doc_id: frozenset(tokenize_for_index(doc.indexable_text()).split())
                for doc_id, doc in summary_docs.items()
            }

        query_terms = frozenset(query_tokens)
        w_dense, w_lex = config.weights_for(query.profile)

        # (doc, hybrid_score, norm_lex, norm_dense, max_leg)
        fused: list[tuple[Document, float, float, float, float]] = []
        for doc_id in candidate_ids:
            doc = summary_docs.get(doc_id)
            if doc is None:
                continue

            if doc_id in lex_raw:
                doc_terms = doc_terms_map.get(doc_id)
                if doc_terms is None:
                    doc_terms = frozenset(tokenize_for_index(doc.indexable_text()).split())
                norm_lex = _calibrate_lexical(lex_raw[doc_id], query_terms, doc_terms, config)
            else:
                norm_lex = 0.0
            norm_dense = (
                _calibrate_dense(dense_raw[doc_id], config)
                if dense_enabled and doc_id in dense_raw
                else 0.0
            )

            if dense_enabled:
                linear = w_dense * norm_dense + w_lex * norm_lex
                max_leg = max(norm_dense, norm_lex)
                min_leg = min(norm_dense, norm_lex)

                if (
                    doc_id in dense_rank
                    and doc_id in lex_rank
                    and norm_dense >= config.precision_min_evidence
                    and norm_lex >= config.precision_min_evidence
                ):
                    rrf_factor = 0.5 * (
                        (config.rrf_k / float(config.rrf_k + dense_rank[doc_id] - 1))
                        + (config.rrf_k / float(config.rrf_k + lex_rank[doc_id] - 1))
                    )
                    bonus = config.agreement_boost * min_leg * rrf_factor
                else:
                    bonus = 0.0

                if config.precision_min_evidence > 0.0:
                    other_gap = max(0.0, 1.0 - min_leg / config.precision_min_evidence)
                else:
                    other_gap = 1.0 if min_leg == 0.0 else 0.0
                single_leg_support = (
                    max(0.0, max_leg - _SINGLE_LEG_SUPPORT_START)
                    * _SINGLE_LEG_SUPPORT_SLOPE
                    * other_gap
                )

                raw_score = linear + bonus + single_leg_support
            else:
                max_leg = norm_lex
                raw_score = norm_lex

            if (
                query.profile == PROFILE_PRECISION
                and config.precision_min_evidence > 0.0
                and max_leg < config.precision_min_evidence
            ):
                damping = 0.5 * (max_leg / config.precision_min_evidence)
                raw_score *= damping

            fused.append((doc, _clamp_unit(raw_score), norm_lex, norm_dense, max_leg))

        fused.sort(key=lambda item: (-item[1], item[0].id))

        rerank_scores: dict[str, float] = {}
        if self._reranker is not None and fused:
            rerank_pool_size = min(len(fused), max(query.top_k * 2, 10))
            rerank_docs = [item[0] for item in fused[:rerank_pool_size]]
            reranked = self._reranker.rerank(query.text, rerank_docs, top_k=len(rerank_docs))
            rerank_scores = {doc_id: _clamp_unit(float(score)) for doc_id, score in reranked}

        hits: list[SearchHit] = []
        for doc, hybrid_score, norm_lex, norm_dense, max_leg in fused:
            rr_score = rerank_scores.get(doc.id)
            if rr_score is not None:
                final_score = (
                    _RERANKER_BLEND_WEIGHT * rr_score
                    + (1.0 - _RERANKER_BLEND_WEIGHT) * hybrid_score
                )
                if (
                    query.profile == PROFILE_PRECISION
                    and config.precision_min_evidence > 0.0
                    and max_leg < config.precision_min_evidence
                    and rr_score < 0.5
                ):
                    final_score *= 0.5
                final_score = _clamp_unit(final_score)
            else:
                final_score = hybrid_score

            if final_score >= query.min_score:
                hits.append(
                    SearchHit(
                        document=doc,
                        score=final_score,
                        lexical_score=norm_lex,
                        dense_score=norm_dense,
                        rerank_score=rr_score,
                    )
                )

        hits.sort(key=lambda hit: (-hit.score, hit.document.id))
        return SearchResult(
            kb_id=manifest.kb_id,
            kb_revision=manifest.kb_revision,
            hits=tuple(hits[: query.top_k]),
        )


__all__ = ["HybridRetriever"]
