"""Generic JSONL document IO and sanitize/deduplicate/decontaminate ingest pipeline."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from knowflow_kb.core.models import Document
from knowflow_kb.ingest.decontaminate import ContaminationGuard, DecontaminationReport
from knowflow_kb.ingest.sanitize import TextSanitizer

logger = logging.getLogger(__name__)


def _content_fingerprint(doc: Document) -> str:
    """Compute a deterministic content hash ignoring volatile metadata."""
    canonical_payload = {
        "title": doc.title.strip(),
        "kind": doc.kind.strip(),
        "tags": list(doc.tags),
        "facets": {k: list(v) for k, v in sorted(doc.facets.items())},
        "summary_fields": dict(sorted(doc.summary_fields.items())),
        "detail_payload": doc.detail_payload,
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_documents_jsonl(documents: Iterable[Document], path: Path) -> int:
    """Write ``Document`` records to a JSONL file atomically.

    Args:
        documents: Iterable of generic ``Document`` objects.
        path: Target ``.jsonl`` file path. Parent directories are created automatically.

    Returns:
        Number of documents written.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for doc in documents:
                handle.write(json.dumps(doc.to_dict(), ensure_ascii=False))
                handle.write("\n")
                count += 1
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return count


def read_documents_jsonl(path: Path) -> list[Document]:
    """Read ``Document`` records from a ``.jsonl`` or ``.jsonl.gz`` file.

    Args:
        path: Path to the JSONL file.

    Returns:
        List of validated ``Document`` instances.
    """
    source = Path(path)
    documents: list[Document] = []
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
            if not isinstance(payload, dict):
                raise ValueError(
                    f"Expected JSON object in {source}:{line_no}, got {type(payload).__name__}"
                )
            documents.append(Document.from_dict(payload))
    return documents


class JsonlDocumentSource:
    """``DocumentSource`` reading generic ``Document`` JSONL files or directories."""

    def __init__(self, paths: Sequence[Path]) -> None:
        """Initialize the source with one or more JSONL file or directory paths.

        Args:
            paths: Sequence of ``.jsonl`` / ``.jsonl.gz`` files or directories containing them.
        """
        self._paths: tuple[Path, ...] = tuple(Path(item) for item in paths)

    def _iter_files(self) -> Iterator[Path]:
        """Yield concrete JSONL files in deterministic order."""
        for path in self._paths:
            if not path.exists():
                raise FileNotFoundError(f"Document JSONL path does not exist: {path}")
            if path.is_file():
                yield path
                continue
            for candidate in sorted(path.rglob("*")):
                if not candidate.is_file():
                    continue
                lower_name = candidate.name.lower()
                if lower_name.endswith(".jsonl") or lower_name.endswith(".jsonl.gz"):
                    yield candidate

    def iter_documents(self) -> Iterator[Document]:
        """Yield ``Document`` instances lazily across all configured JSONL files."""
        for file_path in self._iter_files():
            yield from read_documents_jsonl(file_path)


@dataclass(frozen=True, slots=True)
class IngestResult:
    """Summary counters and optional decontamination audit from :class:`IngestPipeline`."""

    total_read: int
    deduplicated: int
    blocked_contaminated: int
    emitted: int
    decontamination_report: DecontaminationReport | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize ingest statistics to a JSON-compatible dictionary."""
        return {
            "total_read": int(self.total_read),
            "deduplicated": int(self.deduplicated),
            "blocked_contaminated": int(self.blocked_contaminated),
            "emitted": int(self.emitted),
            "decontamination_report": (
                None
                if self.decontamination_report is None
                else self.decontamination_report.to_dict()
            ),
        }


class IngestPipeline:
    """Composable ingestion pipeline: sanitize -> deduplicate -> decontaminate."""

    def __init__(
        self,
        sanitizer: TextSanitizer | None = None,
        contamination_guard: ContaminationGuard | None = None,
    ) -> None:
        """Configure optional sanitization and held-out decontamination stages.

        Args:
            sanitizer: Optional :class:`TextSanitizer` applied to every incoming document.
            contamination_guard: Optional :class:`ContaminationGuard` blocking held-out leaks.
        """
        self._sanitizer = sanitizer
        self._contamination_guard = contamination_guard

    def process(self, documents: Iterable[Document]) -> tuple[list[Document], IngestResult]:
        """Run all configured pipeline stages on ``documents``.

        Documents are sanitized first (when enabled), deduplicated by both ``doc.id``
        and canonical content hash (keeping the first occurrence), and finally checked
        by ``contamination_guard`` (when enabled).

        Args:
            documents: Incoming iterable of ``Document`` instances.

        Returns:
            Tuple of ``(emitted_documents, IngestResult)``.
        """
        total_read = 0
        deduplicated = 0
        seen_ids: set[str] = set()
        seen_hashes: set[str] = set()
        unique_docs: list[Document] = []

        for raw_doc in documents:
            total_read += 1
            doc = (
                self._sanitizer.sanitize_document(raw_doc)
                if self._sanitizer is not None
                else raw_doc
            )
            fingerprint = _content_fingerprint(doc)
            if doc.id in seen_ids or fingerprint in seen_hashes:
                deduplicated += 1
                continue
            seen_ids.add(doc.id)
            seen_hashes.add(fingerprint)
            unique_docs.append(doc)

        decontamination_report: DecontaminationReport | None = None
        blocked_contaminated = 0
        if self._contamination_guard is not None:
            emitted_docs, decontamination_report = self._contamination_guard.check_documents(
                unique_docs
            )
            blocked_contaminated = len(decontamination_report.blocked)
        else:
            emitted_docs = unique_docs

        result = IngestResult(
            total_read=total_read,
            deduplicated=deduplicated,
            blocked_contaminated=blocked_contaminated,
            emitted=len(emitted_docs),
            decontamination_report=decontamination_report,
        )
        logger.info(
            "Ingest pipeline processed total=%d deduplicated=%d blocked=%d emitted=%d",
            result.total_read,
            result.deduplicated,
            result.blocked_contaminated,
            result.emitted,
        )
        return emitted_docs, result


__all__ = [
    "IngestPipeline",
    "IngestResult",
    "JsonlDocumentSource",
    "read_documents_jsonl",
    "write_documents_jsonl",
]
