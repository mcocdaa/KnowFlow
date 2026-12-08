"""Consumer-agnostic offline RAG quality, calibration, and latency evaluation."""

from __future__ import annotations

import gzip
import json
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from knowflow_kb.core.models import (
    PROFILE_PRECISION,
    PROFILE_RECALL,
    RetrievalProfile,
    SearchQuery,
)
from knowflow_kb.core.protocols import RetrieverProtocol, SnapshotHandle

DEFAULT_EVAL_TOP_K = 3
MIN_RECALL_EVAL_K = 5
DEFAULT_FPR_THRESHOLD = 0.55
DEFAULT_SWEEP_THRESHOLDS: tuple[float, ...] = (
    0.30,
    0.35,
    0.40,
    0.45,
    0.50,
    0.55,
    0.60,
    0.65,
    0.70,
    0.75,
    0.80,
)
MS_PER_SECOND = 1000.0


def _coerce_str_tuple(values: Iterable[str], field_name: str) -> tuple[str, ...]:
    """Normalize an iterable of strings to a tuple while rejecting bare strings."""
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{field_name} must be a sequence of strings, not {type(values).__name__}")
    return tuple(str(item) for item in values)


def _coerce_facets(facets: Mapping[str, Iterable[str]] | None) -> dict[str, tuple[str, ...]]:
    """Normalize facet mappings to ``dict[str, tuple[str, ...]]``."""
    if not facets:
        return {}
    return {str(k): _coerce_str_tuple(v, f"facets[{k!r}]") for k, v in facets.items()}


def percentile(values: Sequence[float], pct: float) -> float:
    """Compute a linear-interpolated percentile in ``[0.0, 100.0]``.

    Args:
        values: Numeric observations.
        pct: Target percentile between ``0.0`` and ``100.0``.

    Returns:
        Interpolated percentile value, or ``0.0`` when ``values`` is empty.
    """
    if not values:
        return 0.0
    if not (0.0 <= pct <= 100.0):
        raise ValueError(f"Percentile must be in [0.0, 100.0], got {pct}")
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


@dataclass(frozen=True, slots=True)
class EvalCase:
    """Single labeled query case for offline retrieval and calibration evaluation."""

    query_id: str
    query: str
    profile: RetrievalProfile
    relevant_ids: tuple[str, ...] = ()
    is_negative: bool = False
    kinds: tuple[str, ...] = ()
    facets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    top_k: int = DEFAULT_EVAL_TOP_K
    min_score: float = 0.0

    def __post_init__(self) -> None:
        if not self.query_id.strip():
            raise ValueError("EvalCase.query_id must be a non-empty string")
        if self.profile not in (PROFILE_PRECISION, PROFILE_RECALL):
            raise ValueError(
                f"EvalCase.profile must be 'precision' or 'recall', got {self.profile!r}"
            )
        if self.top_k < 1:
            raise ValueError(f"EvalCase.top_k must be >= 1, got {self.top_k}")
        if not (0.0 <= self.min_score <= 1.0):
            raise ValueError(f"EvalCase.min_score must be in [0.0, 1.0], got {self.min_score}")

        object.__setattr__(
            self,
            "relevant_ids",
            _coerce_str_tuple(self.relevant_ids, "relevant_ids"),
        )
        object.__setattr__(self, "kinds", _coerce_str_tuple(self.kinds, "kinds"))
        object.__setattr__(self, "facets", _coerce_facets(self.facets))

    def to_dict(self) -> dict[str, Any]:
        """Serialize evaluation case to a JSON-compatible dictionary."""
        return {
            "query_id": self.query_id,
            "query": self.query,
            "profile": self.profile,
            "relevant_ids": list(self.relevant_ids),
            "is_negative": bool(self.is_negative),
            "kinds": list(self.kinds),
            "facets": {k: list(v) for k, v in self.facets.items()},
            "top_k": int(self.top_k),
            "min_score": float(self.min_score),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvalCase:
        """Deserialize an :class:`EvalCase` from a JSON mapping."""
        if "query_id" not in data:
            raise ValueError("EvalCase record missing required field 'query_id'")
        query_text = data.get("query")
        if query_text is None:
            query_text = data.get("text")
        if query_text is None:
            raise ValueError(f"EvalCase {data['query_id']!r} missing 'query' (or 'text') field")

        raw_relevant = data.get("relevant_ids")
        if raw_relevant is None:
            raw_relevant = data.get("expected_ids") or ()

        raw_profile = str(data.get("profile") or PROFILE_RECALL)
        if raw_profile not in (PROFILE_PRECISION, PROFILE_RECALL):
            raise ValueError(
                f"Unsupported profile {raw_profile!r} in EvalCase {data['query_id']!r}"
            )
        profile: RetrievalProfile = (
            PROFILE_PRECISION if raw_profile == PROFILE_PRECISION else PROFILE_RECALL
        )

        return cls(
            query_id=str(data["query_id"]),
            query=str(query_text),
            profile=profile,
            relevant_ids=tuple(raw_relevant),
            is_negative=bool(data.get("is_negative", False)),
            kinds=tuple(data.get("kinds") or ()),
            facets=_coerce_facets(data.get("facets")),
            top_k=int(data.get("top_k", DEFAULT_EVAL_TOP_K)),
            min_score=float(data.get("min_score", 0.0)),
        )


@dataclass(frozen=True, slots=True)
class EvalSummary:
    """Aggregate quality, calibration, threshold sweep, and latency metrics."""

    positive_count: int
    negative_count: int
    recall_at_1: float
    recall_at_3: float
    recall_at_5: float
    mrr: float
    negative_fpr: float
    min_score_threshold: float
    positive_score_mean: float
    negative_score_max: float
    negative_score_mean: float
    threshold_sweep: list[dict[str, float]]
    latency_p50_ms: float
    latency_p95_ms: float
    latency_p99_ms: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize summary metrics to a JSON-compatible dictionary."""
        return {
            "positive_count": int(self.positive_count),
            "negative_count": int(self.negative_count),
            "recall_at_1": float(self.recall_at_1),
            "recall_at_3": float(self.recall_at_3),
            "recall_at_5": float(self.recall_at_5),
            "mrr": float(self.mrr),
            "negative_fpr": float(self.negative_fpr),
            "min_score_threshold": float(self.min_score_threshold),
            "positive_score_mean": float(self.positive_score_mean),
            "negative_score_max": float(self.negative_score_max),
            "negative_score_mean": float(self.negative_score_mean),
            "threshold_sweep": [dict(row) for row in self.threshold_sweep],
            "latency_p50_ms": float(self.latency_p50_ms),
            "latency_p95_ms": float(self.latency_p95_ms),
            "latency_p99_ms": float(self.latency_p99_ms),
        }


def load_eval_cases(path: Path) -> list[EvalCase]:
    """Load labeled :class:`EvalCase` records from a ``.jsonl`` or ``.jsonl.gz`` file.

    Args:
        path: Path to the benchmark JSONL file.

    Returns:
        Ordered list of validated :class:`EvalCase` instances.
    """
    source = Path(path)
    cases: list[EvalCase] = []
    opener = gzip.open if source.name.endswith(".gz") else open
    with opener(source, "rt", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Malformed JSON in {source}:{line_no}: {exc}") from exc
            if not isinstance(payload, Mapping):
                raise ValueError(
                    f"Expected JSON object in {source}:{line_no}, got {type(payload).__name__}"
                )
            cases.append(EvalCase.from_dict(payload))
    return cases


def compute_threshold_sweep(
    positive_top1_scores: Sequence[float],
    positive_hit_at_1: Sequence[bool],
    negative_top1_scores: Sequence[float],
    thresholds: Sequence[float] = DEFAULT_SWEEP_THRESHOLDS,
) -> list[dict[str, float]]:
    """Compute trigger recall, precision, F1, and negative FPR across score thresholds.

    Args:
        positive_top1_scores: Top-1 calibrated scores for positive evaluation cases.
        positive_hit_at_1: Whether each positive case's top-1 hit is relevant.
        negative_top1_scores: Top-1 calibrated scores for negative evaluation cases.
        thresholds: Ordered sequence of threshold cutoffs in ``[0.0, 1.0]``.

    Returns:
        List of per-threshold calibration metric dictionaries.
    """
    pos_count = len(positive_top1_scores)
    neg_count = len(negative_top1_scores)
    rows: list[dict[str, float]] = []

    for threshold in thresholds:
        t = float(threshold)
        tp = sum(1 for score in positive_top1_scores if score >= t)
        tp_relevant = sum(
            1
            for score, is_rel in zip(positive_top1_scores, positive_hit_at_1, strict=True)
            if is_rel and score >= t
        )
        fp = sum(1 for score in negative_top1_scores if score >= t)

        positive_trigger_rate = tp / pos_count if pos_count > 0 else 0.0
        relevant_trigger_rate = tp_relevant / pos_count if pos_count > 0 else 0.0
        negative_fpr = fp / neg_count if neg_count > 0 else 0.0
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = positive_trigger_rate
        f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

        rows.append(
            {
                "threshold": round(t, 4),
                "positive_trigger_rate": round(positive_trigger_rate, 6),
                "positive_relevant_at_1_rate": round(relevant_trigger_rate, 6),
                "negative_fpr": round(negative_fpr, 6),
                "precision": round(precision, 6),
                "recall": round(recall, 6),
                "f1": round(f1, 6),
            }
        )
    return rows


def run_offline_eval(
    snapshot: SnapshotHandle,
    retriever: RetrieverProtocol,
    cases: Sequence[EvalCase],
    *,
    fpr_threshold: float = DEFAULT_FPR_THRESHOLD,
) -> tuple[EvalSummary, list[dict[str, Any]]]:
    """Evaluate retrieval quality, calibration, and latency against a snapshot handle.

    Args:
        snapshot: Read-only snapshot handle under evaluation.
        retriever: Retriever implementation executing each query.
        cases: Sequence of positive and negative labeled :class:`EvalCase` records.
        fpr_threshold: Score cutoff used to compute ``negative_fpr``.

    Returns:
        Tuple of ``(EvalSummary, per_case_details)``.
    """
    if not (0.0 <= fpr_threshold <= 1.0):
        raise ValueError(f"fpr_threshold must be in [0.0, 1.0], got {fpr_threshold}")

    positive_hit_1 = 0
    positive_hit_3 = 0
    positive_hit_5 = 0
    reciprocal_ranks: list[float] = []
    positive_top1_scores: list[float] = []
    positive_hit1_flags: list[bool] = []
    negative_top1_scores: list[float] = []
    latencies_ms: list[float] = []
    details: list[dict[str, Any]] = []

    for case in cases:
        eval_top_k = max(case.top_k, MIN_RECALL_EVAL_K)
        search_query = SearchQuery(
            text=case.query,
            profile=case.profile,
            kinds=case.kinds,
            facets=case.facets,
            top_k=eval_top_k,
            min_score=0.0,
        )

        started = time.perf_counter()
        result = retriever.search(snapshot, search_query)
        elapsed_ms = (time.perf_counter() - started) * MS_PER_SECOND
        latencies_ms.append(elapsed_ms)

        unfiltered_hits = result.hits
        top1_score = float(unfiltered_hits[0].score) if unfiltered_hits else 0.0

        # Apply any case-specific score gate when measuring positive Recall@k / MRR.
        scored_hits = [hit for hit in unfiltered_hits if hit.score >= case.min_score]
        returned_ids = [hit.document.id for hit in scored_hits]
        top_scores = [round(float(hit.score), 6) for hit in unfiltered_hits[:MIN_RECALL_EVAL_K]]

        if case.is_negative:
            negative_top1_scores.append(top1_score)
            is_fp = top1_score >= fpr_threshold
            details.append(
                {
                    "query_id": case.query_id,
                    "profile": case.profile,
                    "is_negative": True,
                    "relevant_ids": [],
                    "returned_ids": [
                        hit.document.id for hit in unfiltered_hits[:MIN_RECALL_EVAL_K]
                    ],
                    "top_scores": top_scores,
                    "top1_score": round(top1_score, 6),
                    "hit_at_1": False,
                    "hit_at_3": False,
                    "hit_at_5": False,
                    "reciprocal_rank": 0.0,
                    "false_positive": is_fp,
                    "latency_ms": round(elapsed_ms, 4),
                }
            )
            continue

        relevant_set = set(case.relevant_ids)
        hit_at_1 = bool(returned_ids[:1] and returned_ids[0] in relevant_set)
        hit_at_3 = any(doc_id in relevant_set for doc_id in returned_ids[:3])
        hit_at_5 = any(doc_id in relevant_set for doc_id in returned_ids[:5])

        rr = 0.0
        for rank_idx, doc_id in enumerate(returned_ids, start=1):
            if doc_id in relevant_set:
                rr = 1.0 / rank_idx
                break

        positive_hit_1 += int(hit_at_1)
        positive_hit_3 += int(hit_at_3)
        positive_hit_5 += int(hit_at_5)
        reciprocal_ranks.append(rr)
        positive_top1_scores.append(top1_score)
        positive_hit1_flags.append(hit_at_1)

        details.append(
            {
                "query_id": case.query_id,
                "profile": case.profile,
                "is_negative": False,
                "relevant_ids": list(case.relevant_ids),
                "returned_ids": returned_ids[:MIN_RECALL_EVAL_K],
                "top_scores": top_scores,
                "top1_score": round(top1_score, 6),
                "hit_at_1": hit_at_1,
                "hit_at_3": hit_at_3,
                "hit_at_5": hit_at_5,
                "reciprocal_rank": round(rr, 6),
                "false_positive": False,
                "latency_ms": round(elapsed_ms, 4),
            }
        )

    pos_count = len(positive_top1_scores)
    neg_count = len(negative_top1_scores)

    recall_at_1 = positive_hit_1 / pos_count if pos_count > 0 else 0.0
    recall_at_3 = positive_hit_3 / pos_count if pos_count > 0 else 0.0
    recall_at_5 = positive_hit_5 / pos_count if pos_count > 0 else 0.0
    mrr = sum(reciprocal_ranks) / pos_count if pos_count > 0 else 0.0

    neg_fp_count = sum(1 for score in negative_top1_scores if score >= fpr_threshold)
    negative_fpr = neg_fp_count / neg_count if neg_count > 0 else 0.0

    pos_mean = sum(positive_top1_scores) / pos_count if pos_count > 0 else 0.0
    neg_max = max(negative_top1_scores) if neg_count > 0 else 0.0
    neg_mean = sum(negative_top1_scores) / neg_count if neg_count > 0 else 0.0

    sweep = compute_threshold_sweep(
        positive_top1_scores,
        positive_hit1_flags,
        negative_top1_scores,
    )

    summary = EvalSummary(
        positive_count=pos_count,
        negative_count=neg_count,
        recall_at_1=round(recall_at_1, 6),
        recall_at_3=round(recall_at_3, 6),
        recall_at_5=round(recall_at_5, 6),
        mrr=round(mrr, 6),
        negative_fpr=round(negative_fpr, 6),
        min_score_threshold=float(fpr_threshold),
        positive_score_mean=round(pos_mean, 6),
        negative_score_max=round(neg_max, 6),
        negative_score_mean=round(neg_mean, 6),
        threshold_sweep=sweep,
        latency_p50_ms=round(percentile(latencies_ms, 50.0), 4),
        latency_p95_ms=round(percentile(latencies_ms, 95.0), 4),
        latency_p99_ms=round(percentile(latencies_ms, 99.0), 4),
    )
    return summary, details


__all__ = [
    "DEFAULT_EVAL_TOP_K",
    "DEFAULT_FPR_THRESHOLD",
    "DEFAULT_SWEEP_THRESHOLDS",
    "EvalCase",
    "EvalSummary",
    "compute_threshold_sweep",
    "load_eval_cases",
    "percentile",
    "run_offline_eval",
]
