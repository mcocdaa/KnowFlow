"""Held-out corpus decontamination guards for KB ingestion."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import tomllib
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from knowflow_kb.core.models import Document
from knowflow_kb.core.protocols import Embedder

logger = logging.getLogger(__name__)

DEFAULT_NGRAM_SIZE = 5
DEFAULT_CONTAINMENT_THRESHOLD = 0.35
DEFAULT_JACCARD_THRESHOLD = 0.25
DEFAULT_DENSE_THRESHOLD = 0.88
DEFAULT_MIN_TEXT_CHARS = 24
MIN_SHORT_TOKEN_FALLBACK = 3

REASON_EXACT_HASH = "exact_hash"
REASON_NGRAM_CONTAINMENT = "ngram_containment"
REASON_NGRAM_JACCARD = "ngram_jaccard"
REASON_DENSE_COSINE = "dense_cosine"

_PREFERRED_TEXT_KEYS = (
    "text",
    "prompt",
    "question",
    "instruction",
    "problem",
    "content",
    "query",
    "input",
    "description",
)
_IGNORED_METADATA_KEYS = frozenset(
    {"id", "uid", "doc_id", "task_id", "question_id", "hash", "sha256", "checksum"}
)
_ID_CANDIDATE_KEYS = ("id", "task_id", "question_id", "uid", "name")
_CONTAINER_KEYS = ("items", "examples", "data", "records", "questions")
_SUPPORTED_DIR_SUFFIXES = frozenset({".jsonl", ".json", ".txt", ".md", ".toml"})

_WHITESPACE_RE = re.compile(r"\s+")
_BILINGUAL_TOKEN_RE = re.compile(
    r"[a-z0-9_]+|[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]"
)


def _normalize_text(text: str) -> str:
    """Normalize text for deterministic exact-hash and n-gram matching."""
    return _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFKC", text).lower()).strip()


def _sha256_text(normalized_text: str) -> str:
    """Compute hex SHA-256 digest of already-normalized text."""
    return hashlib.sha256(normalized_text.encode()).hexdigest()


def _l2_normalize_rows(matrix: np.ndarray) -> np.ndarray:
    """L2-normalize rows of a 2D float32 array without dividing by zero."""
    arr = np.asarray(matrix, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    return arr / np.where(norms > 0.0, norms, 1.0)


def _extract_ngrams(normalized_text: str, ngram_size: int) -> frozenset[str]:
    """Build bilingual word + CJK character n-gram shingles from normalized text."""
    tokens = _BILINGUAL_TOKEN_RE.findall(normalized_text)
    count = len(tokens)
    if count == 0:
        return frozenset()
    if count < ngram_size:
        return frozenset({" ".join(tokens)}) if count >= MIN_SHORT_TOKEN_FALLBACK else frozenset()
    return frozenset(" ".join(tokens[i : i + ngram_size]) for i in range(count - ngram_size + 1))


def _collect_strings(value: Any, *, skip_metadata_keys: bool = False) -> list[str]:
    """Recursively collect non-empty string leaves from nested JSON/TOML structures."""
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    collected: list[str] = []
    if isinstance(value, Mapping):
        for key in sorted(value, key=str):
            if skip_metadata_keys and str(key).lower() in _IGNORED_METADATA_KEYS:
                continue
            collected.extend(_collect_strings(value[key], skip_metadata_keys=skip_metadata_keys))
    elif isinstance(value, (list, tuple)):
        for item in value:
            collected.extend(_collect_strings(item, skip_metadata_keys=skip_metadata_keys))
    return collected


def _extract_record_text(record: Mapping[str, Any]) -> str:
    """Extract canonical text from a JSONL/JSON held-out record."""
    preferred = [
        part
        for key in _PREFERRED_TEXT_KEYS
        if record.get(key) is not None
        for part in _collect_strings(record[key])
    ]
    if preferred:
        return "\n".join(preferred)
    return "\n".join(_collect_strings(record, skip_metadata_keys=True))


def _extract_record_id(record: Mapping[str, Any], fallback_id: str) -> str:
    """Extract a stable identifier from a held-out mapping, or use ``fallback_id``."""
    for key in _ID_CANDIDATE_KEYS:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, int) and not isinstance(val, bool):
            return str(val)
    return fallback_id


def _append_parsed_item(item: Any, fallback_id: str, out: list[tuple[str, str]]) -> None:
    """Append a normalized ``(id, text)`` entry extracted from a parsed JSON value."""
    if isinstance(item, Mapping):
        item_id, text = _extract_record_id(item, fallback_id), _extract_record_text(item)
    else:
        item_id, text = fallback_id, "\n".join(_collect_strings(item))
    if text.strip():
        out.append((item_id, text))


def _load_jsonl_file(file_path: Path, prefix: str) -> list[tuple[str, str]]:
    """Load held-out records from a ``.jsonl`` or ``.jsonl.gz`` file."""
    results: list[tuple[str, str]] = []
    opener = gzip.open if file_path.name.endswith(".gz") else open
    with opener(file_path, "rt", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL in {file_path}:{line_no}: {exc}") from exc
            _append_parsed_item(parsed, f"{prefix}:L{line_no}", results)
    return results


def _load_json_file(file_path: Path, prefix: str) -> list[tuple[str, str]]:
    """Load held-out records from a ``.json`` file."""
    parsed = json.loads(file_path.read_text(encoding="utf-8"))
    results: list[tuple[str, str]] = []
    if isinstance(parsed, list):
        for idx, item in enumerate(parsed):
            _append_parsed_item(item, f"{prefix}[{idx}]", results)
        return results
    if isinstance(parsed, Mapping):
        for key in _CONTAINER_KEYS:
            if isinstance(container := parsed.get(key), list):
                for idx, item in enumerate(container):
                    _append_parsed_item(item, f"{prefix}:{key}[{idx}]", results)
                return results
        _append_parsed_item(parsed, prefix, results)
    return results


def _load_single_file(file_path: Path, label: str) -> list[tuple[str, str]]:
    """Load held-out text items from a single supported file."""
    lower_name = file_path.name.lower()
    if lower_name.endswith((".jsonl", ".jsonl.gz")):
        return _load_jsonl_file(file_path, label)
    if lower_name.endswith(".json"):
        return _load_json_file(file_path, label)
    if lower_name.endswith(".toml"):
        raw = file_path.read_text(encoding="utf-8")
        try:
            text = "\n".join(_collect_strings(tomllib.loads(raw), skip_metadata_keys=True))
        except tomllib.TOMLDecodeError:
            text = raw.strip()
        return [(label, text)] if text else []
    if lower_name.endswith((".txt", ".md")):
        text = file_path.read_text(encoding="utf-8").strip()
        return [(label, text)] if text else []
    return []


def load_heldout_texts(paths: Sequence[Path]) -> list[tuple[str, str]]:
    """Load held-out reference texts from files and/or recursive directories.

    Supports ``.jsonl``, ``.jsonl.gz``, ``.json``, ``.txt``, ``.md``, and ``.toml``
    files (including nested task directories such as ``instruction.md`` / ``task.toml``).

    Args:
        paths: Sequence of file or directory paths to load.

    Returns:
        Deterministic list of ``(heldout_id, text)`` pairs.
    """
    loaded: list[tuple[str, str]] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.exists():
            raise FileNotFoundError(f"Held-out path does not exist: {path}")
        if path.is_file():
            loaded.extend(_load_single_file(path, path.name))
            continue

        for candidate in sorted(path.rglob("*")):
            if not candidate.is_file():
                continue
            rel = candidate.relative_to(path)
            if any(part.startswith(".") for part in rel.parts):
                continue
            if (
                candidate.suffix.lower() in _SUPPORTED_DIR_SUFFIXES
                or candidate.name.lower().endswith(".jsonl.gz")
            ):
                loaded.extend(_load_single_file(candidate, f"{path.name}/{rel.as_posix()}"))
    return loaded


@dataclass(frozen=True, slots=True)
class DecontaminationConfig:
    """Thresholds controlling exact, n-gram, and dense contamination detection."""

    ngram_size: int = DEFAULT_NGRAM_SIZE
    containment_threshold: float = DEFAULT_CONTAINMENT_THRESHOLD
    jaccard_threshold: float = DEFAULT_JACCARD_THRESHOLD
    dense_threshold: float = DEFAULT_DENSE_THRESHOLD
    min_text_chars: int = DEFAULT_MIN_TEXT_CHARS

    def __post_init__(self) -> None:
        if self.ngram_size < 1:
            raise ValueError(f"ngram_size must be >= 1, got {self.ngram_size}")
        if self.min_text_chars < 0:
            raise ValueError(f"min_text_chars must be >= 0, got {self.min_text_chars}")
        for name, value in (
            ("containment_threshold", self.containment_threshold),
            ("jaccard_threshold", self.jaccard_threshold),
            ("dense_threshold", self.dense_threshold),
        ):
            if not (0.0 < value <= 1.0):
                raise ValueError(f"{name} must be in (0.0, 1.0], got {value}")


@dataclass(frozen=True, slots=True)
class ContaminationMatch:
    """Single contamination match blocking a candidate document."""

    doc_id: str
    heldout_id: str
    reason: str
    score: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize match to a JSON-compatible dictionary."""
        return {
            "doc_id": self.doc_id,
            "heldout_id": self.heldout_id,
            "reason": self.reason,
            "score": float(self.score),
        }


@dataclass(frozen=True, slots=True)
class DecontaminationReport:
    """Audit summary emitted by :class:`ContaminationGuard`."""

    total_checked: int
    passed_ids: tuple[str, ...]
    blocked: tuple[ContaminationMatch, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize report to a JSON-compatible dictionary."""
        return {
            "total_checked": int(self.total_checked),
            "passed_count": len(self.passed_ids),
            "blocked_count": len(self.blocked),
            "passed_ids": list(self.passed_ids),
            "blocked": [match.to_dict() for match in self.blocked],
        }


def _document_sections_for_check(doc: Document) -> tuple[str, list[str]]:
    """Collect combined text and distinct string sections from L1 and L2 fields."""
    l1_text = doc.indexable_text()
    l2_strings = _collect_strings(doc.detail_payload)
    sections = [
        text
        for text in (
            doc.title.strip(),
            *(doc.summary_fields[k].strip() for k in sorted(doc.summary_fields)),
            *l2_strings,
            l1_text,
        )
        if text
    ]
    combined = "\n".join(part for part in (l1_text, "\n".join(l2_strings)) if part)
    if combined:
        sections.append(combined)
    return combined, sections


class ContaminationGuard:
    """Multi-stage held-out decontamination guard (exact hash, n-gram, optional dense)."""

    def __init__(
        self,
        heldout_texts: Sequence[tuple[str, str]],
        config: DecontaminationConfig | None = None,
        embedder: Embedder | None = None,
    ) -> None:
        """Build inverted n-gram and optional dense indices over held-out reference items."""
        self._config = config or DecontaminationConfig()
        self._embedder = embedder if (embedder is not None and embedder.dimension > 0) else None

        self._heldout_ids: list[str] = []
        self._exact_hashes: dict[str, str] = {}
        self._heldout_ngram_counts: list[int] = []
        self._ngram_index: dict[str, list[int]] = defaultdict(list)
        dense_texts: list[str] = []

        for heldout_id, raw_text in heldout_texts:
            normalized = _normalize_text(raw_text)
            if len(normalized) < self._config.min_text_chars:
                continue
            idx = len(self._heldout_ids)
            hid = str(heldout_id)
            self._heldout_ids.append(hid)
            self._exact_hashes.setdefault(_sha256_text(normalized), hid)

            ngrams = _extract_ngrams(normalized, self._config.ngram_size)
            self._heldout_ngram_counts.append(len(ngrams))
            for gram in ngrams:
                self._ngram_index[gram].append(idx)
            if self._embedder is not None:
                dense_texts.append(normalized)

        self._dense_matrix: np.ndarray | None = (
            _l2_normalize_rows(self._embedder.embed_documents(dense_texts))
            if (self._embedder is not None and dense_texts)
            else None
        )

    @property
    def config(self) -> DecontaminationConfig:
        """Return the active :class:`DecontaminationConfig`."""
        return self._config

    @property
    def heldout_count(self) -> int:
        """Return the number of indexed held-out items meeting ``min_text_chars``."""
        return len(self._heldout_ids)

    def _check_lexical(
        self, doc: Document, combined: str, sections: Sequence[str]
    ) -> ContaminationMatch | None:
        """Run exact SHA-256 and inverted-index n-gram checks on a single document."""
        min_chars = self._config.min_text_chars
        for section in sections:
            norm_section = _normalize_text(section)
            if len(norm_section) >= min_chars:
                matched_id = self._exact_hashes.get(_sha256_text(norm_section))
                if matched_id is not None:
                    return ContaminationMatch(doc.id, matched_id, REASON_EXACT_HASH, 1.0)

        norm_combined = _normalize_text(combined)
        if len(norm_combined) < min_chars or not self._ngram_index:
            return None

        doc_ngrams = _extract_ngrams(norm_combined, self._config.ngram_size)
        doc_count = len(doc_ngrams)
        if doc_count == 0:
            return None

        overlap_counts: dict[int, int] = defaultdict(int)
        for gram in doc_ngrams:
            for heldout_idx in self._ngram_index.get(gram, ()):
                overlap_counts[heldout_idx] += 1

        best: ContaminationMatch | None = None
        for heldout_idx, inter in overlap_counts.items():
            h_count = self._heldout_ngram_counts[heldout_idx]
            if h_count == 0:
                continue
            containment = inter / min(doc_count, h_count)
            union = doc_count + h_count - inter
            jaccard = inter / union if union > 0 else 0.0
            hid = self._heldout_ids[heldout_idx]

            candidate: ContaminationMatch | None = None
            if containment >= self._config.containment_threshold:
                candidate = ContaminationMatch(
                    doc.id, hid, REASON_NGRAM_CONTAINMENT, float(containment)
                )
            elif jaccard >= self._config.jaccard_threshold:
                candidate = ContaminationMatch(doc.id, hid, REASON_NGRAM_JACCARD, float(jaccard))
            if candidate is not None and (best is None or candidate.score > best.score):
                best = candidate
        return best

    def _check_dense(
        self, survivors: Sequence[tuple[Document, str]]
    ) -> dict[int, ContaminationMatch]:
        """Run optional batch cosine similarity check over lexical survivors."""
        if self._embedder is None or self._dense_matrix is None or not survivors:
            return {}
        candidates = [
            (idx, norm)
            for idx, (_, combined) in enumerate(survivors)
            if len(norm := _normalize_text(combined)) >= self._config.min_text_chars
        ]
        if not candidates:
            return {}

        doc_vecs = _l2_normalize_rows(self._embedder.embed_documents([t for _, t in candidates]))
        sim_matrix = doc_vecs @ self._dense_matrix.T
        best_indices = np.argmax(sim_matrix, axis=1)
        best_scores = sim_matrix[np.arange(len(candidates)), best_indices]

        dense_blocked: dict[int, ContaminationMatch] = {}
        for row_idx, (survivor_idx, _) in enumerate(candidates):
            score = float(best_scores[row_idx])
            if score >= self._config.dense_threshold:
                doc = survivors[survivor_idx][0]
                hid = self._heldout_ids[int(best_indices[row_idx])]
                dense_blocked[survivor_idx] = ContaminationMatch(
                    doc.id, hid, REASON_DENSE_COSINE, score
                )
        return dense_blocked

    def check_documents(
        self, documents: Iterable[Document]
    ) -> tuple[list[Document], DecontaminationReport]:
        """Filter contaminated documents and return clean documents plus audit report."""
        doc_list = list(documents)
        if not doc_list:
            return [], DecontaminationReport(total_checked=0, passed_ids=(), blocked=())

        survivors: list[tuple[Document, str]] = []
        blocked: list[ContaminationMatch] = []
        for doc in doc_list:
            combined, sections = _document_sections_for_check(doc)
            if (match := self._check_lexical(doc, combined, sections)) is not None:
                blocked.append(match)
            else:
                survivors.append((doc, combined))

        dense_blocked = self._check_dense(survivors)
        passed_docs: list[Document] = []
        for idx, (doc, _) in enumerate(survivors):
            if (match := dense_blocked.get(idx)) is not None:
                blocked.append(match)
            else:
                passed_docs.append(doc)

        report = DecontaminationReport(
            total_checked=len(doc_list),
            passed_ids=tuple(doc.id for doc in passed_docs),
            blocked=tuple(blocked),
        )
        if blocked:
            logger.info("Decontamination blocked %d/%d documents", len(blocked), len(doc_list))
        return passed_docs, report


__all__ = [
    "DEFAULT_CONTAINMENT_THRESHOLD",
    "DEFAULT_DENSE_THRESHOLD",
    "DEFAULT_JACCARD_THRESHOLD",
    "DEFAULT_MIN_TEXT_CHARS",
    "DEFAULT_NGRAM_SIZE",
    "REASON_DENSE_COSINE",
    "REASON_EXACT_HASH",
    "REASON_NGRAM_CONTAINMENT",
    "REASON_NGRAM_JACCARD",
    "ContaminationGuard",
    "ContaminationMatch",
    "DecontaminationConfig",
    "DecontaminationReport",
    "load_heldout_texts",
]
