"""Pure, consumer-agnostic domain models for KnowFlow Headless KB."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

SCHEMA_VERSION = "1.0"

RetrievalProfile = Literal["precision", "recall"]
PROFILE_PRECISION: RetrievalProfile = "precision"
PROFILE_RECALL: RetrievalProfile = "recall"

DEFAULT_TOP_K = 5
DEFAULT_MIN_SCORE = 0.0

DEFAULT_DENSE_FLOOR = 0.42
DEFAULT_DENSE_CEILING = 0.86
DEFAULT_LEXICAL_SATURATION_K = 6.0
DEFAULT_PRECISION_DENSE_WEIGHT = 0.55
DEFAULT_PRECISION_LEXICAL_WEIGHT = 0.45
DEFAULT_RECALL_DENSE_WEIGHT = 0.65
DEFAULT_RECALL_LEXICAL_WEIGHT = 0.35
DEFAULT_RRF_K = 60
DEFAULT_AGREEMENT_BOOST = 0.10
DEFAULT_PRECISION_MIN_EVIDENCE = 0.25
DEFAULT_CANDIDATE_POOL_MULTIPLIER = 4

MAX_AGREEMENT_BOOST = 0.50


def _coerce_str_tuple(values: Iterable[str], field_name: str) -> tuple[str, ...]:
    """Normalize an iterable of strings into a tuple while rejecting bare strings."""
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{field_name} must be a sequence of strings, not {type(values).__name__}")
    return tuple(str(item) for item in values)


def _coerce_facets(
    facets: Mapping[str, Iterable[str]] | None,
) -> dict[str, tuple[str, ...]]:
    """Normalize facet mappings into ``dict[str, tuple[str, ...]]``."""
    if not facets:
        return {}
    return {str(key): _coerce_str_tuple(vals, f"facets[{key!r}]") for key, vals in facets.items()}


@dataclass(frozen=True, slots=True)
class Document:
    """Generic two-tier knowledge document.

    L1 fields (``title``, ``kind``, ``tags``, ``facets``, ``summary_fields``)
    drive indexing, filtering, and compact search responses. L2 fields
    (``detail_payload``, ``metadata``) carry rich on-demand context fetched by ID.
    """

    id: str
    title: str
    kind: str
    tags: tuple[str, ...] = ()
    facets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    summary_fields: Mapping[str, str] = field(default_factory=dict)
    detail_payload: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Document.id must be a non-empty string")
        if not isinstance(self.title, str):
            raise TypeError("Document.title must be a string")
        if not isinstance(self.kind, str):
            raise TypeError("Document.kind must be a string")

        object.__setattr__(self, "tags", _coerce_str_tuple(self.tags, "tags"))
        object.__setattr__(self, "facets", _coerce_facets(self.facets))
        object.__setattr__(
            self,
            "summary_fields",
            {str(k): "" if v is None else str(v) for k, v in self.summary_fields.items()},
        )
        object.__setattr__(self, "detail_payload", dict(self.detail_payload))
        object.__setattr__(self, "metadata", dict(self.metadata))

    def indexable_text(self) -> str:
        """Return deterministic searchable text for lexical and dense indexing.

        Concatenates ``title``, ``tags``, and non-empty ``summary_fields`` values
        in sorted key order separated by newlines.
        """
        parts: list[str] = []
        title = self.title.strip()
        if title:
            parts.append(title)
        cleaned_tags = [tag.strip() for tag in self.tags if tag.strip()]
        if cleaned_tags:
            parts.append(" ".join(cleaned_tags))
        for key in sorted(self.summary_fields):
            value = self.summary_fields[key].strip()
            if value:
                parts.append(value)
        return "\n".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """Serialize document to a plain JSON-compatible dictionary."""
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "tags": list(self.tags),
            "facets": {key: list(values) for key, values in self.facets.items()},
            "summary_fields": dict(self.summary_fields),
            "detail_payload": dict(self.detail_payload),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Document:
        """Deserialize a ``Document`` from a dictionary representation.

        Args:
            data: Mapping containing at least ``id``, ``title``, and ``kind``.

        Returns:
            A validated immutable ``Document`` instance.
        """
        if "id" not in data:
            raise ValueError("Document dictionary missing required field 'id'")
        return cls(
            id=str(data["id"]),
            title="" if data.get("title") is None else str(data["title"]),
            kind="" if data.get("kind") is None else str(data["kind"]),
            tags=tuple(data.get("tags") or ()),
            facets=_coerce_facets(data.get("facets")),
            summary_fields=dict(data.get("summary_fields") or {}),
            detail_payload=dict(data.get("detail_payload") or {}),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """Consumer-agnostic retrieval query against a KB snapshot."""

    text: str
    profile: RetrievalProfile = PROFILE_RECALL
    kinds: tuple[str, ...] = ()
    facets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    top_k: int = DEFAULT_TOP_K
    min_score: float = DEFAULT_MIN_SCORE

    def __post_init__(self) -> None:
        if self.profile not in (PROFILE_PRECISION, PROFILE_RECALL):
            raise ValueError(
                f"SearchQuery.profile must be 'precision' or 'recall', got {self.profile!r}"
            )
        if self.top_k < 1:
            raise ValueError(f"SearchQuery.top_k must be >= 1, got {self.top_k}")
        if not (0.0 <= self.min_score <= 1.0):
            raise ValueError(f"SearchQuery.min_score must be in [0.0, 1.0], got {self.min_score}")

        object.__setattr__(self, "kinds", _coerce_str_tuple(self.kinds, "kinds"))
        object.__setattr__(self, "facets", _coerce_facets(self.facets))


@dataclass(frozen=True, slots=True)
class SearchHit:
    """Single scored hit returned by a retriever."""

    document: Document
    score: float
    lexical_score: float = 0.0
    dense_score: float = 0.0
    rerank_score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize hit to a plain JSON-compatible dictionary."""
        return {
            "document": self.document.to_dict(),
            "score": float(self.score),
            "lexical_score": float(self.lexical_score),
            "dense_score": float(self.dense_score),
            "rerank_score": None if self.rerank_score is None else float(self.rerank_score),
        }


@dataclass(frozen=True, slots=True)
class SearchResult:
    """Search output tagged with the serving snapshot identity."""

    kb_id: str
    kb_revision: str
    hits: tuple[SearchHit, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.hits, tuple):
            object.__setattr__(self, "hits", tuple(self.hits))

    def to_dict(self) -> dict[str, Any]:
        """Serialize search result to a plain JSON-compatible dictionary."""
        return {
            "kb_id": self.kb_id,
            "kb_revision": self.kb_revision,
            "hits": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True, slots=True)
class SnapshotManifest:
    """Immutable metadata and integrity checksums for a snapshot revision."""

    kb_id: str
    kb_revision: str
    schema_version: str
    created_at: str
    entry_count: int
    embedding_model: str
    embedding_dim: int
    checksums: Mapping[str, str]
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.kb_id.strip():
            raise ValueError("SnapshotManifest.kb_id must be non-empty")
        if not self.kb_revision.strip():
            raise ValueError("SnapshotManifest.kb_revision must be non-empty")
        if self.entry_count < 0:
            raise ValueError(f"SnapshotManifest.entry_count must be >= 0, got {self.entry_count}")
        if self.embedding_dim < 0:
            raise ValueError(
                f"SnapshotManifest.embedding_dim must be >= 0, got {self.embedding_dim}"
            )
        object.__setattr__(
            self,
            "checksums",
            {str(k): str(v) for k, v in self.checksums.items()},
        )
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        """Serialize manifest to a plain JSON-compatible dictionary."""
        return {
            "kb_id": self.kb_id,
            "kb_revision": self.kb_revision,
            "schema_version": self.schema_version,
            "created_at": self.created_at,
            "entry_count": int(self.entry_count),
            "embedding_model": self.embedding_model,
            "embedding_dim": int(self.embedding_dim),
            "checksums": dict(self.checksums),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SnapshotManifest:
        """Deserialize a ``SnapshotManifest`` from a JSON mapping.

        Args:
            data: Manifest dictionary parsed from ``manifest.json``.

        Returns:
            A validated immutable ``SnapshotManifest`` instance.
        """
        required = (
            "kb_id",
            "kb_revision",
            "schema_version",
            "created_at",
            "entry_count",
            "embedding_model",
            "embedding_dim",
            "checksums",
        )
        missing = [field_name for field_name in required if field_name not in data]
        if missing:
            raise ValueError(f"SnapshotManifest missing required fields: {', '.join(missing)}")
        return cls(
            kb_id=str(data["kb_id"]),
            kb_revision=str(data["kb_revision"]),
            schema_version=str(data["schema_version"]),
            created_at=str(data["created_at"]),
            entry_count=int(data["entry_count"]),
            embedding_model=str(data["embedding_model"]),
            embedding_dim=int(data["embedding_dim"]),
            checksums=dict(data["checksums"]),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    """Parameters governing hybrid retrieval fusion and [0.0, 1.0] calibration."""

    dense_floor: float = DEFAULT_DENSE_FLOOR
    dense_ceiling: float = DEFAULT_DENSE_CEILING
    lexical_saturation_k: float = DEFAULT_LEXICAL_SATURATION_K
    precision_dense_weight: float = DEFAULT_PRECISION_DENSE_WEIGHT
    precision_lexical_weight: float = DEFAULT_PRECISION_LEXICAL_WEIGHT
    recall_dense_weight: float = DEFAULT_RECALL_DENSE_WEIGHT
    recall_lexical_weight: float = DEFAULT_RECALL_LEXICAL_WEIGHT
    rrf_k: int = DEFAULT_RRF_K
    agreement_boost: float = DEFAULT_AGREEMENT_BOOST
    precision_min_evidence: float = DEFAULT_PRECISION_MIN_EVIDENCE
    candidate_pool_multiplier: int = DEFAULT_CANDIDATE_POOL_MULTIPLIER

    def __post_init__(self) -> None:
        if self.dense_floor >= self.dense_ceiling:
            raise ValueError(
                f"dense_floor ({self.dense_floor}) must be < dense_ceiling ({self.dense_ceiling})"
            )
        if self.lexical_saturation_k <= 0.0:
            raise ValueError("lexical_saturation_k must be > 0.0")
        if self.precision_dense_weight < 0.0 or self.precision_lexical_weight < 0.0:
            raise ValueError("precision weights must be non-negative")
        if (self.precision_dense_weight + self.precision_lexical_weight) <= 0.0:
            raise ValueError("precision weights must sum to > 0.0")
        if self.recall_dense_weight < 0.0 or self.recall_lexical_weight < 0.0:
            raise ValueError("recall weights must be non-negative")
        if (self.recall_dense_weight + self.recall_lexical_weight) <= 0.0:
            raise ValueError("recall weights must sum to > 0.0")
        if self.rrf_k < 1:
            raise ValueError(f"rrf_k must be >= 1, got {self.rrf_k}")
        if not (0.0 <= self.agreement_boost <= MAX_AGREEMENT_BOOST):
            raise ValueError(
                f"agreement_boost must be in [0.0, {MAX_AGREEMENT_BOOST}], "
                f"got {self.agreement_boost}"
            )
        if not (0.0 <= self.precision_min_evidence <= 1.0):
            raise ValueError(
                f"precision_min_evidence must be in [0.0, 1.0], got {self.precision_min_evidence}"
            )
        if self.candidate_pool_multiplier < 1:
            raise ValueError(
                f"candidate_pool_multiplier must be >= 1, got {self.candidate_pool_multiplier}"
            )

    def weights_for(self, profile: RetrievalProfile) -> tuple[float, float]:
        """Return normalized ``(dense_weight, lexical_weight)`` for a retrieval profile."""
        if profile == PROFILE_PRECISION:
            dense_w, lex_w = self.precision_dense_weight, self.precision_lexical_weight
        elif profile == PROFILE_RECALL:
            dense_w, lex_w = self.recall_dense_weight, self.recall_lexical_weight
        else:
            raise ValueError(f"Unsupported retrieval profile: {profile!r}")
        total = dense_w + lex_w
        return (dense_w / total, lex_w / total)

    def to_dict(self) -> dict[str, Any]:
        """Serialize scoring configuration to a plain JSON-compatible dictionary."""
        return {
            "dense_floor": float(self.dense_floor),
            "dense_ceiling": float(self.dense_ceiling),
            "lexical_saturation_k": float(self.lexical_saturation_k),
            "precision_dense_weight": float(self.precision_dense_weight),
            "precision_lexical_weight": float(self.precision_lexical_weight),
            "recall_dense_weight": float(self.recall_dense_weight),
            "recall_lexical_weight": float(self.recall_lexical_weight),
            "rrf_k": int(self.rrf_k),
            "agreement_boost": float(self.agreement_boost),
            "precision_min_evidence": float(self.precision_min_evidence),
            "candidate_pool_multiplier": int(self.candidate_pool_multiplier),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ScoringConfig:
        """Construct a ``ScoringConfig`` overriding only keys present in ``data``."""
        defaults = cls().to_dict()
        merged = {**defaults, **{k: v for k, v in data.items() if k in defaults}}
        return cls(
            dense_floor=float(merged["dense_floor"]),
            dense_ceiling=float(merged["dense_ceiling"]),
            lexical_saturation_k=float(merged["lexical_saturation_k"]),
            precision_dense_weight=float(merged["precision_dense_weight"]),
            precision_lexical_weight=float(merged["precision_lexical_weight"]),
            recall_dense_weight=float(merged["recall_dense_weight"]),
            recall_lexical_weight=float(merged["recall_lexical_weight"]),
            rrf_k=int(merged["rrf_k"]),
            agreement_boost=float(merged["agreement_boost"]),
            precision_min_evidence=float(merged["precision_min_evidence"]),
            candidate_pool_multiplier=int(merged["candidate_pool_multiplier"]),
        )


def default_scoring_for_model(model_id: str) -> ScoringConfig:
    """Return empirically calibrated default ``ScoringConfig`` for an embedding model.

    Different multilingual and Chinese embedding architectures exhibit distinct
    cosine-similarity anisotropy floors on unrelated text pairs:
    - ``BAAI/bge-*-zh*`` models cluster unrelated pairs higher -> ``(0.50, 0.88)``.
    - Default (e.g. ``paraphrase-multilingual-MiniLM-L12-v2``) -> ``(0.42, 0.86)``.
    """
    normalized = model_id.strip().lower()
    if normalized == "baai/bge-small-zh-v1.5" or ("bge-" in normalized and "-zh" in normalized):
        return ScoringConfig(dense_floor=0.50, dense_ceiling=0.88)
    return ScoringConfig()


__all__ = [
    "DEFAULT_AGREEMENT_BOOST",
    "DEFAULT_CANDIDATE_POOL_MULTIPLIER",
    "DEFAULT_DENSE_CEILING",
    "DEFAULT_DENSE_FLOOR",
    "DEFAULT_LEXICAL_SATURATION_K",
    "DEFAULT_MIN_SCORE",
    "DEFAULT_PRECISION_DENSE_WEIGHT",
    "DEFAULT_PRECISION_LEXICAL_WEIGHT",
    "DEFAULT_PRECISION_MIN_EVIDENCE",
    "DEFAULT_RECALL_DENSE_WEIGHT",
    "DEFAULT_RECALL_LEXICAL_WEIGHT",
    "DEFAULT_RRF_K",
    "DEFAULT_TOP_K",
    "PROFILE_PRECISION",
    "PROFILE_RECALL",
    "SCHEMA_VERSION",
    "Document",
    "RetrievalProfile",
    "ScoringConfig",
    "SearchHit",
    "SearchQuery",
    "SearchResult",
    "SnapshotManifest",
    "default_scoring_for_model",
]
