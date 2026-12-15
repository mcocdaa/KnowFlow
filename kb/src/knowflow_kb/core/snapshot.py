"""Immutable content-addressed snapshots, atomic promotion, S3 sync, and ref-counted hot-reload."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import queue
import secrets
import shutil
import sqlite3
import tempfile
import threading
import urllib.parse
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from knowflow_kb.core.embedder import NullEmbedder
from knowflow_kb.core.models import (
    SCHEMA_VERSION,
    Document,
    SnapshotManifest,
    default_scoring_for_model,
)
from knowflow_kb.core.protocols import Embedder, SnapshotSource
from knowflow_kb.core.tokenizer import (
    build_fts5_query_from_terms,
    tokenize_for_index,
    tokenize_for_query,
)

logger = logging.getLogger(__name__)

CURRENT_POINTER_FILE = "CURRENT"
PREVIOUS_POINTER_FILE = "PREVIOUS"
REVISIONS_DIRNAME = "revisions"
MANIFEST_FILENAME = "manifest.json"
SQLITE_FILENAME = "kb.sqlite"
VECTORS_FILENAME = "vectors.npy"

DEFAULT_SQLITE_POOL_SIZE = 32
DEFAULT_MAX_CACHED_REVISIONS = 2
DEFAULT_SUMMARY_CACHE_SIZE = 4096

_SHA256_CHUNK_SIZE = 1024 * 1024
_SQL_IN_BATCH_LIMIT = 500
_EMPTY_PAYLOAD_SHA256 = hashlib.sha256(b"").hexdigest()
_FILE_MODE_ROX = 0o644
_DIR_MODE_ROX = 0o755


def _validate_safe_name(name: str, label: str) -> str:
    """Reject empty names, hidden dot-names, and path traversal characters."""
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or cleaned.startswith(".")
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
    ):
        raise ValueError(f"Invalid {label}: {name!r}")
    return cleaned


def _sha256_file(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 digest for a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_SHA256_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _chmod_best_effort(path: Path, mode: int) -> None:
    """Apply cross-UID readable POSIX permissions, ignoring unsupported filesystems."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync of a directory descriptor on POSIX filesystems."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, content: str, *, mode: int = _FILE_MODE_ROX) -> None:
    """Atomically write UTF-8 text via sibling temporary file + chmod + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _chmod_best_effort(tmp_path, mode)
        os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _normalize_vectors(vectors: np.ndarray) -> np.ndarray:
    """Ensure C-contiguous float32 2D vectors with unit L2 norm per non-zero row."""
    arr = np.ascontiguousarray(vectors, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D vectors array, got shape {arr.shape}")
    if arr.shape[0] == 0 or arr.shape[1] == 0:
        return arr
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    safe_norms = np.where(norms > 1e-12, norms, 1.0).astype(np.float32)
    out = arr / safe_norms
    zero_mask = (norms <= 1e-12).reshape(-1)
    if np.any(zero_mask):
        out[zero_mask] = 0.0
    return np.ascontiguousarray(out, dtype=np.float32)


def _parse_iso_timestamp(created_at: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC ``datetime``."""
    cleaned = created_at.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_date_stamp(created_at: str) -> str:
    """Extract ``YYYYMMDD`` date stamp from an ISO-8601 timestamp."""
    parsed = _parse_iso_timestamp(created_at)
    if parsed is not None:
        return parsed.strftime("%Y%m%d")
    digits = "".join(ch for ch in created_at[:10] if ch.isdigit())
    if len(digits) == 8:
        return digits
    return datetime.now(UTC).strftime("%Y%m%d")


def _content_digest(
    *,
    kb_id: str,
    documents: Sequence[Document],
    embedding_model: str,
    embedding_dim: int,
    metadata: Mapping[str, Any],
) -> str:
    """Hash all canonical snapshot inputs independently of the publication date."""
    hasher = hashlib.sha256()
    header = {
        "schema_version": SCHEMA_VERSION,
        "kb_id": kb_id,
        "embedding_model": embedding_model,
        "embedding_dim": int(embedding_dim),
        "metadata": dict(metadata),
    }
    hasher.update(
        json.dumps(header, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    hasher.update(b"\n")
    for doc in documents:
        encoded = json.dumps(
            doc.to_dict(),
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        hasher.update(encoded)
        hasher.update(b"\n")
    return hasher.hexdigest()


def _revision_id(created_at: str, digest: str) -> str:
    return f"rev-{_parse_date_stamp(created_at)}-{digest[:12]}"


def _verify_revision_dir(revision_dir: Path, *, verify_checksums: bool = True) -> SnapshotManifest:
    """Parse ``manifest.json`` and verify required snapshot artifacts and SHA-256 checksums."""
    manifest_path = revision_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Snapshot manifest missing: {manifest_path}")

    raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw_manifest, Mapping):
        raise ValueError(f"Snapshot manifest must be a JSON object: {manifest_path}")
    manifest = SnapshotManifest.from_dict(raw_manifest)

    if manifest.schema_version != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported snapshot schema_version {manifest.schema_version!r} "
            f"(expected {SCHEMA_VERSION!r})"
        )

    for required_file in (SQLITE_FILENAME, VECTORS_FILENAME):
        if required_file not in manifest.checksums:
            raise ValueError(
                f"Snapshot manifest missing checksum for required artifact {required_file!r}"
            )

    for filename, expected_digest in manifest.checksums.items():
        safe_name = _validate_safe_name(filename, "artifact filename")
        artifact_path = revision_dir / safe_name
        if not artifact_path.is_file():
            raise FileNotFoundError(f"Snapshot artifact missing: {artifact_path}")
        if verify_checksums:
            actual_digest = _sha256_file(artifact_path)
            if not hmac.compare_digest(actual_digest.lower(), expected_digest.strip().lower()):
                raise ValueError(
                    f"Checksum mismatch for {safe_name} in {revision_dir}: "
                    f"expected {expected_digest}, got {actual_digest}"
                )

    return manifest


def _read_pointer_file(snapshot_root: Path, filename: str, label: str) -> str | None:
    pointer = Path(snapshot_root) / filename
    if not pointer.is_file():
        return None
    content = pointer.read_text(encoding="utf-8").strip()
    if not content:
        return None
    return _validate_safe_name(content, label)


def read_current_revision(snapshot_root: Path) -> str | None:
    """Return the active revision ID from ``<snapshot_root>/CURRENT``, or ``None`` if absent."""
    return _read_pointer_file(snapshot_root, CURRENT_POINTER_FILE, "revision ID")


def read_previous_revision(snapshot_root: Path) -> str | None:
    """Return the prior revision ID from ``<snapshot_root>/PREVIOUS``, or ``None`` if absent."""
    return _read_pointer_file(snapshot_root, PREVIOUS_POINTER_FILE, "previous revision ID")


def list_revisions(snapshot_root: Path) -> list[str]:
    """Return lexicographically sorted revision IDs under ``<snapshot_root>/revisions/``."""
    revisions_dir = Path(snapshot_root) / REVISIONS_DIRNAME
    if not revisions_dir.is_dir():
        return []
    revisions: list[str] = []
    for child in revisions_dir.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if (child / MANIFEST_FILENAME).is_file():
            revisions.append(child.name)
    revisions.sort()
    return revisions


def list_revisions_by_time(snapshot_root: Path) -> list[str]:
    """Return revision IDs sorted chronologically ascending by ``(manifest.created_at, rev_id)``."""
    revisions_dir = Path(snapshot_root) / REVISIONS_DIRNAME
    if not revisions_dir.is_dir():
        return []

    entries: list[tuple[str, str]] = []
    for rev_id in list_revisions(snapshot_root):
        manifest_path = revisions_dir / rev_id / MANIFEST_FILENAME
        created_sort_key = ""
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                created_raw = str(raw.get("created_at", ""))
                parsed = _parse_iso_timestamp(created_raw)
                if parsed is not None:
                    created_sort_key = parsed.isoformat()
                else:
                    created_sort_key = created_raw
        except Exception:
            created_sort_key = ""
        entries.append((created_sort_key, rev_id))

    entries.sort(key=lambda item: (item[0], item[1]))
    return [rev_id for _, rev_id in entries]


def promote_revision(snapshot_root: Path, revision: str) -> SnapshotManifest:
    """Validate a revision, record prior ``CURRENT`` in ``PREVIOUS``, and update ``CURRENT``."""
    root = Path(snapshot_root)
    safe_revision = _validate_safe_name(revision, "revision ID")
    revision_dir = root / REVISIONS_DIRNAME / safe_revision
    if not revision_dir.is_dir():
        raise FileNotFoundError(f"Snapshot revision directory not found: {revision_dir}")

    # Open read-only handle with full checksum + schema + vector verification before promoting.
    handle = ActiveSnapshot(revision_dir, verify_checksums=True)
    try:
        manifest = handle.manifest
        if manifest.kb_revision != safe_revision:
            raise ValueError(
                f"Manifest kb_revision {manifest.kb_revision!r} does not match "
                f"directory name {safe_revision!r}"
            )
    finally:
        handle.close()

    try:
        prior = read_current_revision(root)
    except ValueError:
        prior = None

    if prior is not None and prior != safe_revision:
        _atomic_write_text(root / PREVIOUS_POINTER_FILE, f"{prior}\n", mode=_FILE_MODE_ROX)
    _atomic_write_text(root / CURRENT_POINTER_FILE, f"{safe_revision}\n", mode=_FILE_MODE_ROX)
    return manifest


def _deserialize_summary_document(summary_json: str) -> Document:
    """Deserialize an L1 document summary leaving ``detail_payload`` empty."""
    data = json.loads(summary_json)
    return Document.from_dict(data)


def _deserialize_full_document(summary_json: str, detail_payload_json: str) -> Document:
    """Deserialize a full L1+L2 document."""
    data = json.loads(summary_json)
    data["detail_payload"] = json.loads(detail_payload_json)
    return Document.from_dict(data)


class ActiveSnapshot:
    """Read-only, thread-safe handle to an immutable verified KB snapshot revision.

    Uses a bounded ``queue.LifoQueue`` connection pool so ephemeral worker threads
    (such as AnyIO thread-pool workers) reuse read-only SQLite connections instead
    of leaking file descriptors over time.
    """

    def __init__(
        self,
        revision_dir: Path,
        verify_checksums: bool = True,
        *,
        max_pool_size: int = DEFAULT_SQLITE_POOL_SIZE,
        max_summary_cache: int = DEFAULT_SUMMARY_CACHE_SIZE,
    ) -> None:
        if max_pool_size < 1:
            raise ValueError(f"max_pool_size must be >= 1, got {max_pool_size}")
        if max_summary_cache < 0:
            raise ValueError(f"max_summary_cache must be >= 0, got {max_summary_cache}")
        self._revision_dir = Path(revision_dir)
        self._manifest = _verify_revision_dir(self._revision_dir, verify_checksums=verify_checksums)
        self._db_path = self._revision_dir / SQLITE_FILENAME
        self._db_uri = (
            f"file:{urllib.parse.quote(str(self._db_path.resolve()), safe='/')}?mode=ro&immutable=1"
        )
        self._max_pool_size = int(max_pool_size)
        self._max_summary_cache = int(max_summary_cache)
        self._pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(
            maxsize=self._max_pool_size
        )
        self._pool_lock = threading.Lock()
        self._in_use: set[sqlite3.Connection] = set()
        self._cache_lock = threading.Lock()
        self._summary_cache: OrderedDict[str, Document] = OrderedDict()
        self._terms_cache: OrderedDict[str, frozenset[str]] = OrderedDict()
        self._closed = False
        self._vectors: np.ndarray | None = None
        self._row_to_doc_id: tuple[str, ...] = ()
        self._doc_id_to_row: dict[str, int] = {}

        try:
            self._load_vectors()
            self._load_row_index()
        except Exception:
            self.close()
            raise

    def _load_vectors(self) -> None:
        vectors_path = self._revision_dir / VECTORS_FILENAME
        arr = np.load(vectors_path, mmap_mode="r", allow_pickle=False)
        expected_shape = (self._manifest.entry_count, self._manifest.embedding_dim)
        if arr.ndim != 2 or arr.dtype != np.float32 or tuple(arr.shape) != expected_shape:
            self._close_memmap(arr)
            raise ValueError(
                f"Invalid vectors.npy format in {self._revision_dir}: "
                f"expected float32 shape {expected_shape}, got {arr.dtype} shape {arr.shape}"
            )
        if self._manifest.entry_count > 0 and self._manifest.embedding_dim > 0:
            self._vectors = arr
        else:
            self._close_memmap(arr)
            self._vectors = None

    def _load_row_index(self) -> None:
        with self._borrow_conn() as conn:
            rows = conn.execute(
                "SELECT row_id, doc_id FROM documents ORDER BY row_id ASC"
            ).fetchall()
        if len(rows) != self._manifest.entry_count:
            raise ValueError(
                f"Snapshot entry_count mismatch: manifest={self._manifest.entry_count}, "
                f"sqlite={len(rows)}"
            )
        row_to_doc: list[str] = []
        doc_to_row: dict[str, int] = {}
        for expected_idx, (row_id, doc_id) in enumerate(rows):
            if int(row_id) != expected_idx:
                raise ValueError(
                    f"Non-contiguous row_id in documents table: expected {expected_idx}, "
                    f"got {row_id}"
                )
            doc_id_str = str(doc_id)
            row_to_doc.append(doc_id_str)
            doc_to_row[doc_id_str] = expected_idx
        self._row_to_doc_id = tuple(row_to_doc)
        self._doc_id_to_row = doc_to_row

    @staticmethod
    def _close_memmap(arr: Any) -> None:
        if isinstance(arr, np.memmap):
            mmap_obj = getattr(arr, "_mmap", None)
            if mmap_obj is not None:
                try:
                    mmap_obj.close()
                except Exception:
                    pass

    @contextmanager
    def _borrow_conn(self) -> Iterator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = None
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("ActiveSnapshot handle is closed")
            try:
                conn = self._pool.get_nowait()
                self._in_use.add(conn)
            except queue.Empty:
                conn = None

        if conn is None:
            new_conn = sqlite3.connect(self._db_uri, uri=True, check_same_thread=False)
            with self._pool_lock:
                if self._closed:
                    new_conn.close()
                    raise RuntimeError("ActiveSnapshot handle is closed")
                self._in_use.add(new_conn)
                conn = new_conn

        try:
            yield conn
        finally:
            close_now = False
            with self._pool_lock:
                self._in_use.discard(conn)
                if self._closed:
                    close_now = True
                else:
                    try:
                        self._pool.put_nowait(conn)
                    except queue.Full:
                        close_now = True
            if close_now:
                try:
                    conn.close()
                except Exception:
                    pass

    @property
    def manifest(self) -> SnapshotManifest:
        return self._manifest

    @property
    def revision_dir(self) -> Path:
        return self._revision_dir

    @property
    def open_connection_count(self) -> int:
        """Total number of currently open SQLite connections (pooled + checked out)."""
        with self._pool_lock:
            return self._pool.qsize() + len(self._in_use)

    @property
    def cached_summary_count(self) -> int:
        """Number of immutable L1 summaries currently retained in the bounded cache."""
        with self._cache_lock:
            return len(self._summary_cache)

    def _cache_put_locked(self, doc_id: str, doc: Document, terms: frozenset[str]) -> None:
        if self._max_summary_cache <= 0 or self._closed:
            return
        self._summary_cache[doc_id] = doc
        self._summary_cache.move_to_end(doc_id)
        self._terms_cache[doc_id] = terms
        self._terms_cache.move_to_end(doc_id)
        while len(self._summary_cache) > self._max_summary_cache:
            evicted_id, _ = self._summary_cache.popitem(last=False)
            self._terms_cache.pop(evicted_id, None)

    def _load_and_cache_summaries(
        self, doc_ids: Sequence[str]
    ) -> tuple[dict[str, Document], dict[str, frozenset[str]]]:
        if self._closed:
            raise RuntimeError("ActiveSnapshot handle is closed")
        unique_ids = list(dict.fromkeys(str(doc_id) for doc_id in doc_ids if doc_id))
        if not unique_ids:
            return {}, {}

        summaries: dict[str, Document] = {}
        terms_map: dict[str, frozenset[str]] = {}
        missing: list[str] = []

        if self._max_summary_cache > 0:
            with self._cache_lock:
                for doc_id in unique_ids:
                    cached_doc = self._summary_cache.get(doc_id)
                    cached_terms = self._terms_cache.get(doc_id)
                    if cached_doc is not None and cached_terms is not None:
                        self._summary_cache.move_to_end(doc_id)
                        self._terms_cache.move_to_end(doc_id)
                        summaries[doc_id] = cached_doc
                        terms_map[doc_id] = cached_terms
                    else:
                        missing.append(doc_id)
        else:
            missing = unique_ids

        if not missing:
            return summaries, terms_map

        fetched: list[tuple[str, Document, frozenset[str]]] = []
        with self._borrow_conn() as conn:
            for start in range(0, len(missing), _SQL_IN_BATCH_LIMIT):
                batch = missing[start : start + _SQL_IN_BATCH_LIMIT]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT doc_id, summary_json FROM documents WHERE doc_id IN ({placeholders})",
                    batch,
                ).fetchall()
                for doc_id, summary_json in rows:
                    doc_id_str = str(doc_id)
                    doc = _deserialize_summary_document(summary_json)
                    doc_terms = frozenset(tokenize_for_index(doc.indexable_text()).split())
                    fetched.append((doc_id_str, doc, doc_terms))

        if self._max_summary_cache > 0 and fetched:
            with self._cache_lock:
                for doc_id_str, doc, doc_terms in fetched:
                    self._cache_put_locked(doc_id_str, doc, doc_terms)

        for doc_id_str, doc, doc_terms in fetched:
            summaries[doc_id_str] = doc
            terms_map[doc_id_str] = doc_terms

        return summaries, terms_map

    def get_document(self, doc_id: str) -> Document | None:
        with self._borrow_conn() as conn:
            row = conn.execute(
                "SELECT summary_json, detail_payload_json FROM documents WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
        if row is None:
            return None
        return _deserialize_full_document(row[0], row[1])

    def get_documents_summary(self, doc_ids: Sequence[str]) -> dict[str, Document]:
        summaries, _ = self._load_and_cache_summaries(doc_ids)
        return summaries

    def get_document_terms(self, doc_ids: Sequence[str]) -> dict[str, frozenset[str]]:
        """Batch-fetch cached pre-tokenized ``frozenset[str]`` index terms for ``doc_ids``."""
        _, terms_map = self._load_and_cache_summaries(doc_ids)
        return terms_map

    def iter_documents(self) -> Iterator[Document]:
        with self._borrow_conn() as conn:
            rows = conn.execute(
                "SELECT summary_json, detail_payload_json FROM documents ORDER BY row_id ASC"
            ).fetchall()
        for summary_json, detail_payload_json in rows:
            yield _deserialize_full_document(summary_json, detail_payload_json)

    def _copy_matching_vectors(self, pending: dict[str, list[int]], destination: np.ndarray) -> int:
        """Copy normalized rows while this snapshot owns the mmap. Read only L1 data."""
        if self._vectors is None or not pending:
            return 0
        reused = 0
        with self._borrow_conn() as conn:
            for row, summary in conn.execute("SELECT row_id, summary_json FROM documents"):
                text = _deserialize_summary_document(summary).indexable_text()
                positions = pending.pop(text, None)
                if positions:
                    destination[positions] = self._vectors[row]
                    reused += len(positions)
                    if not pending:
                        break
        return reused

    def filter_doc_ids(
        self,
        kinds: Sequence[str] = (),
        facets: Mapping[str, Sequence[str]] | None = None,
    ) -> set[str] | None:
        active_kinds = tuple(dict.fromkeys(str(k) for k in kinds if str(k)))
        active_facets: dict[str, tuple[str, ...]] = {}
        if facets:
            for key, values in facets.items():
                cleaned_vals = tuple(dict.fromkeys(str(v) for v in values if str(v)))
                if cleaned_vals:
                    active_facets[str(key)] = cleaned_vals

        if not active_kinds and not active_facets:
            return None

        with self._borrow_conn() as conn:
            matched: set[str] | None = None

            if active_kinds:
                placeholders = ",".join("?" for _ in active_kinds)
                rows = conn.execute(
                    f"SELECT doc_id FROM documents WHERE kind IN ({placeholders})",
                    active_kinds,
                ).fetchall()
                matched = {str(row[0]) for row in rows}
                if not matched:
                    return set()

            for facet_key, facet_values in active_facets.items():
                placeholders = ",".join("?" for _ in facet_values)
                rows = conn.execute(
                    f"SELECT DISTINCT doc_id FROM document_facets "
                    f"WHERE facet_key = ? AND facet_val IN ({placeholders})",
                    (facet_key, *facet_values),
                ).fetchall()
                facet_matches = {str(row[0]) for row in rows}
                matched = facet_matches if matched is None else (matched & facet_matches)
                if not matched:
                    return set()

            return matched if matched is not None else set()

    def search_lexical_terms(
        self,
        query_terms: Sequence[str],
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> list[tuple[str, float]]:
        """Execute lexical FTS5 BM25 search using pre-tokenized query terms."""
        if limit <= 0:
            return []
        if allowed_doc_ids is not None and len(allowed_doc_ids) == 0:
            return []

        fts_query = build_fts5_query_from_terms(query_terms)
        if not fts_query:
            return []

        with self._borrow_conn() as conn:
            raw_hits: list[tuple[str, float]] = []

            if allowed_doc_ids is None:
                rows = conn.execute(
                    "SELECT doc_id, bm25(fts_documents) AS rank "
                    "FROM fts_documents "
                    "WHERE fts_documents MATCH ? "
                    "ORDER BY rank ASC, doc_id ASC "
                    "LIMIT ?",
                    (fts_query, int(limit)),
                ).fetchall()
                raw_hits = [(str(doc_id), max(0.0, -float(rank))) for doc_id, rank in rows]
            elif len(allowed_doc_ids) <= _SQL_IN_BATCH_LIMIT:
                allowed_sorted = sorted(allowed_doc_ids)
                placeholders = ",".join("?" for _ in allowed_sorted)
                rows = conn.execute(
                    f"SELECT doc_id, bm25(fts_documents) AS rank "
                    f"FROM fts_documents "
                    f"WHERE fts_documents MATCH ? AND doc_id IN ({placeholders}) "
                    f"ORDER BY rank ASC, doc_id ASC "
                    f"LIMIT ?",
                    (fts_query, *allowed_sorted, int(limit)),
                ).fetchall()
                raw_hits = [(str(doc_id), max(0.0, -float(rank))) for doc_id, rank in rows]
            else:
                cursor = conn.execute(
                    "SELECT doc_id, bm25(fts_documents) AS rank "
                    "FROM fts_documents "
                    "WHERE fts_documents MATCH ? "
                    "ORDER BY rank ASC, doc_id ASC",
                    (fts_query,),
                )
                for doc_id, rank in cursor:
                    doc_id_str = str(doc_id)
                    if doc_id_str in allowed_doc_ids:
                        raw_hits.append((doc_id_str, max(0.0, -float(rank))))
                        if len(raw_hits) >= limit:
                            break

            if not raw_hits:
                return []

            # Guard against SQLite FTS5's degenerated IDF (1e-6) on 1-2 document snapshots where
            # df >= N/2 makes log((N - df + 0.5) / (df + 0.5)) <= 0 for every matching term.
            if self._manifest.entry_count <= 2 and any(score <= 1e-4 for _, score in raw_hits):
                query_term_set = set(query_terms)
                adjusted: list[tuple[str, float]] = []
                for doc_id, score in raw_hits:
                    if score <= 1e-4:
                        body_row = conn.execute(
                            "SELECT body FROM fts_documents WHERE doc_id = ?",
                            (doc_id,),
                        ).fetchone()
                        body_terms = set(str(body_row[0]).split()) if body_row else set()
                        overlap = len(query_term_set & body_terms)
                        score = float(max(overlap, 1)) * 2.0
                    adjusted.append((doc_id, score))
                raw_hits = adjusted

        raw_hits.sort(key=lambda item: (-item[1], item[0]))
        return raw_hits[:limit]

    def search_lexical(
        self,
        query_text: str,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> list[tuple[str, float]]:
        if limit <= 0:
            return []
        if allowed_doc_ids is not None and len(allowed_doc_ids) == 0:
            return []
        query_terms = tokenize_for_query(query_text, max_terms=24)
        if not query_terms:
            return []
        return self.search_lexical_terms(query_terms, limit, allowed_doc_ids=allowed_doc_ids)

    def search_dense(
        self,
        query_vector: np.ndarray,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> list[tuple[str, float]]:
        if (
            limit <= 0
            or self._vectors is None
            or self._manifest.embedding_dim == 0
            or self._manifest.entry_count == 0
        ):
            return []
        if allowed_doc_ids is not None and len(allowed_doc_ids) == 0:
            return []

        q = np.asarray(query_vector, dtype=np.float32).reshape(-1)
        if q.shape[0] != self._manifest.embedding_dim:
            return []
        norm = float(np.linalg.norm(q))
        if norm <= 1e-12:
            return []
        q = q / np.float32(norm)

        if allowed_doc_ids is None:
            scores = self._vectors @ q
            n_docs = int(scores.shape[0])
            if n_docs == 0:
                return []
            if limit < n_docs and n_docs > 4096:
                kth = float(np.partition(scores, n_docs - limit)[n_docs - limit])
                candidate_indices = np.flatnonzero(scores >= kth - 1e-7)
                pairs = [(self._row_to_doc_id[int(i)], float(scores[i])) for i in candidate_indices]
            else:
                pairs = [(self._row_to_doc_id[i], float(scores[i])) for i in range(n_docs)]
        else:
            allowed_rows = np.array(
                sorted(
                    self._doc_id_to_row[doc_id]
                    for doc_id in allowed_doc_ids
                    if doc_id in self._doc_id_to_row
                ),
                dtype=np.int64,
            )
            if allowed_rows.size == 0:
                return []
            sub_scores = self._vectors[allowed_rows] @ q
            pairs = [
                (self._row_to_doc_id[int(row_idx)], float(score))
                for row_idx, score in zip(allowed_rows, sub_scores, strict=True)
            ]

        pairs.sort(key=lambda item: (-item[1], item[0]))
        return pairs[:limit]

    def close(self) -> None:
        to_close: list[sqlite3.Connection] = []
        with self._pool_lock:
            if self._closed:
                return
            self._closed = True
            while True:
                try:
                    to_close.append(self._pool.get_nowait())
                except queue.Empty:
                    break

        with self._cache_lock:
            self._summary_cache.clear()
            self._terms_cache.clear()

        for conn in to_close:
            try:
                conn.close()
            except Exception:
                pass

        if self._vectors is not None:
            self._close_memmap(self._vectors)
            self._vectors = None

    def __enter__(self) -> ActiveSnapshot:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class SnapshotBuilder:
    """Offline builder creating immutable content-addressed KB snapshot revisions."""

    def __init__(self, embedder: Embedder | None = None) -> None:
        self._embedder: Embedder = NullEmbedder() if embedder is None else embedder
        self.last_build_stats: dict[str, Any] = {}

    def _embed(self, texts: list[str], dimension: int) -> np.ndarray:
        if not texts or not dimension:
            return np.zeros((len(texts), dimension), dtype=np.float32)
        vectors = _normalize_vectors(self._embedder.embed_documents(texts))
        if vectors.shape != (len(texts), dimension):
            raise ValueError(
                f"Embedder returned vectors of shape {vectors.shape}, "
                f"expected {(len(texts), dimension)}"
            )
        return vectors

    def _incremental_vectors(
        self, documents: Sequence[Document], dimension: int, base: ActiveSnapshot | None
    ) -> tuple[np.ndarray, int, int]:
        """Populate the new row order from matching texts and one batch of distinct misses."""
        vectors = np.empty((len(documents), dimension), dtype=np.float32)
        if not dimension or not documents:
            return vectors, 0, 0
        pending: dict[str, list[int]] = {}
        for row, doc in enumerate(documents):
            pending.setdefault(doc.indexable_text(), []).append(row)
        reused = base._copy_matching_vectors(pending, vectors) if base is not None else 0
        if pending:
            fresh = self._embed(list(pending), dimension)
            for positions, vector in zip(pending.values(), fresh, strict=True):
                vectors[positions] = vector
        if not np.isfinite(vectors).all():
            raise ValueError("Non-finite snapshot vectors")
        return vectors, reused, len(pending)

    def build(
        self,
        documents: Iterable[Document],
        output_root: Path,
        kb_id: str,
        *,
        promote: bool = True,
        created_at: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        incremental: bool = False,
    ) -> SnapshotManifest:
        """Build a complete replacement. Incremental mode only reuses compatible embeddings."""
        self.last_build_stats = {}
        if not kb_id or not kb_id.strip():
            raise ValueError("kb_id must be a non-empty string")

        doc_list = list(documents)
        seen_ids: set[str] = set()
        for doc in doc_list:
            if doc.id in seen_ids:
                raise ValueError(f"Duplicate document id in snapshot build: {doc.id!r}")
            seen_ids.add(doc.id)
        doc_list.sort(key=lambda d: d.id)

        timestamp = (
            created_at
            if created_at is not None
            else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        )

        embedding_dim = int(self._embedder.dimension)
        embedding_model = str(self._embedder.model_id)

        meta_dict = dict(metadata) if metadata else {}
        if "scoring" not in meta_dict:
            meta_dict["scoring"] = default_scoring_for_model(embedding_model).to_dict()

        root = Path(output_root)
        revisions_dir = root / REVISIONS_DIRNAME
        previous = read_current_revision(root) if incremental else None
        if incremental and previous is None and (root / CURRENT_POINTER_FILE).exists():
            raise ValueError("Invalid empty CURRENT pointer")
        vector_count = len(doc_list) if embedding_dim else 0
        stats: dict[str, Any] = {
            "incremental": incremental,
            "base_revision": previous,
            "entry_count": len(doc_list),
            "reused_vectors": 0,
            "embedded_vectors": 0,
        }
        if not incremental:
            vectors = (
                self._embed([doc.indexable_text() for doc in doc_list], embedding_dim)
                if embedding_dim
                else np.zeros((len(doc_list), 0), dtype=np.float32)
            )
            stats["embedded_vectors"] = vector_count

        digest = _content_digest(
            kb_id=kb_id,
            documents=doc_list,
            embedding_model=embedding_model,
            embedding_dim=embedding_dim,
            metadata=meta_dict,
        )
        kb_revision = _revision_id(timestamp, digest)
        target_dir = revisions_dir / kb_revision

        def finish(manifest: SnapshotManifest, *, no_change: bool = False) -> SnapshotManifest:
            expected_revision = previous if no_change else kb_revision
            if manifest.kb_revision != expected_revision:
                raise ValueError("Snapshot manifest revision does not match target directory")
            if incremental and (
                manifest.kb_id != kb_id
                or manifest.embedding_model != embedding_model
                or manifest.embedding_dim != embedding_dim
                or manifest.entry_count != len(doc_list)
                or json.dumps(manifest.metadata, sort_keys=True)
                != json.dumps(meta_dict, sort_keys=True)
            ):
                raise ValueError("Snapshot manifest does not match its content identity")
            if promote and not no_change:
                promote_revision(root, kb_revision)
            self.last_build_stats = {**stats, "no_change": no_change}
            return manifest

        # Always verify CURRENT, even on a no-op or when a candidate already exists.
        with (
            ActiveSnapshot(revisions_dir / previous, verify_checksums=True)
            if previous is not None
            else nullcontext()
        ) as base:
            compatible = False
            if base is not None:
                prior = base.manifest
                if prior.kb_revision != previous:
                    raise ValueError("Snapshot manifest revision does not match CURRENT")
                if _revision_id(prior.created_at, digest) == previous:
                    stats["reused_vectors"] = vector_count
                    return finish(prior, no_change=True)
                compatible = (
                    prior.kb_id == kb_id
                    and prior.embedding_model == embedding_model
                    and prior.embedding_dim == embedding_dim
                )

            if target_dir.is_dir():
                with ActiveSnapshot(target_dir, verify_checksums=True) as existing:
                    manifest = existing.manifest
                if incremental:
                    stats["reused_vectors"] = vector_count
                return finish(manifest)

            if incremental:
                vectors, reused, embedded = self._incremental_vectors(
                    doc_list, embedding_dim, base if compatible else None
                )
                stats.update(reused_vectors=reused, embedded_vectors=embedded)

        revisions_dir.mkdir(parents=True, exist_ok=True)
        _chmod_best_effort(root, _DIR_MODE_ROX)
        _chmod_best_effort(revisions_dir, _DIR_MODE_ROX)
        staging_dir = Path(tempfile.mkdtemp(prefix=f".staging-{kb_revision}-", dir=revisions_dir))
        try:
            sqlite_path = staging_dir / SQLITE_FILENAME
            vectors_path = staging_dir / VECTORS_FILENAME
            manifest_path = staging_dir / MANIFEST_FILENAME

            self._write_sqlite(sqlite_path, doc_list)
            np.save(vectors_path, vectors)

            checksums = {
                SQLITE_FILENAME: _sha256_file(sqlite_path),
                VECTORS_FILENAME: _sha256_file(vectors_path),
            }
            manifest = SnapshotManifest(
                kb_id=kb_id,
                kb_revision=kb_revision,
                schema_version=SCHEMA_VERSION,
                created_at=timestamp,
                entry_count=len(doc_list),
                embedding_model=embedding_model,
                embedding_dim=embedding_dim,
                checksums=checksums,
                metadata=meta_dict,
            )
            manifest_json = json.dumps(
                manifest.to_dict(),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            manifest_path.write_text(f"{manifest_json}\n", encoding="utf-8")

            # Enforce cross-UID readable permissions before publishing on ROX mounts.
            _chmod_best_effort(sqlite_path, _FILE_MODE_ROX)
            _chmod_best_effort(vectors_path, _FILE_MODE_ROX)
            _chmod_best_effort(manifest_path, _FILE_MODE_ROX)
            _chmod_best_effort(staging_dir, _DIR_MODE_ROX)

            # Verify the staged snapshot cleanly before moving into revisions/.
            with ActiveSnapshot(staging_dir, verify_checksums=True):
                pass

            try:
                os.rename(staging_dir, target_dir)
                _fsync_directory(revisions_dir)
            except OSError:
                if target_dir.is_dir():
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    with ActiveSnapshot(target_dir, verify_checksums=True) as existing:
                        manifest = existing.manifest
                else:
                    raise
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        return finish(manifest)

    @staticmethod
    def _write_sqlite(db_path: Path, documents: Sequence[Document]) -> None:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(
                """
                CREATE TABLE documents (
                    row_id INTEGER PRIMARY KEY,
                    doc_id TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    detail_payload_json TEXT NOT NULL
                );
                CREATE INDEX idx_documents_kind ON documents(kind, doc_id);

                CREATE TABLE document_facets (
                    doc_id TEXT NOT NULL,
                    facet_key TEXT NOT NULL,
                    facet_val TEXT NOT NULL,
                    PRIMARY KEY (doc_id, facet_key, facet_val)
                ) WITHOUT ROWID;
                CREATE INDEX idx_document_facets_lookup
                    ON document_facets(facet_key, facet_val, doc_id);

                CREATE VIRTUAL TABLE fts_documents USING fts5(
                    doc_id UNINDEXED,
                    body,
                    tokenize="unicode61 tokenchars '_.-'"
                );
                """
            )

            doc_rows: list[tuple[int, str, str, str, str, str]] = []
            facet_rows: list[tuple[str, str, str]] = []
            fts_rows: list[tuple[str, str]] = []

            for row_id, doc in enumerate(documents):
                summary_dict = {
                    "id": doc.id,
                    "title": doc.title,
                    "kind": doc.kind,
                    "tags": list(doc.tags),
                    "facets": {key: list(values) for key, values in doc.facets.items()},
                    "summary_fields": dict(doc.summary_fields),
                    "metadata": dict(doc.metadata),
                }
                summary_json = json.dumps(
                    summary_dict,
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                detail_payload_json = json.dumps(
                    dict(doc.detail_payload),
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                doc_rows.append(
                    (row_id, doc.id, doc.title, doc.kind, summary_json, detail_payload_json)
                )
                for facet_key, facet_vals in doc.facets.items():
                    for facet_val in dict.fromkeys(facet_vals):
                        facet_rows.append((doc.id, facet_key, facet_val))
                fts_rows.append((doc.id, tokenize_for_index(doc.indexable_text())))

            with conn:
                conn.executemany(
                    "INSERT INTO documents("
                    "row_id, doc_id, title, kind, summary_json, detail_payload_json"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    doc_rows,
                )
                if facet_rows:
                    conn.executemany(
                        "INSERT OR IGNORE INTO document_facets(doc_id, facet_key, facet_val) "
                        "VALUES (?, ?, ?)",
                        facet_rows,
                    )
                conn.executemany(
                    "INSERT INTO fts_documents(doc_id, body) VALUES (?, ?)",
                    fts_rows,
                )

            conn.execute("ANALYZE")
            conn.commit()
        finally:
            conn.close()


class LocalDirSnapshotSource:
    """``SnapshotSource`` reading immutable snapshots from a local or ROX filesystem."""

    def __init__(self, snapshot_root: Path) -> None:
        self._snapshot_root = Path(snapshot_root)

    @property
    def snapshot_root(self) -> Path:
        return self._snapshot_root

    def sync_latest(self, local_root: Path) -> str | None:
        del local_root
        revision = read_current_revision(self._snapshot_root)
        if revision is None:
            return None
        manifest_path = self._snapshot_root / REVISIONS_DIRNAME / revision / MANIFEST_FILENAME
        if not manifest_path.is_file():
            raise FileNotFoundError(
                f"Revision {revision!r} referenced by CURRENT is missing manifest: {manifest_path}"
            )
        return revision


def sign_s3_request(
    *,
    method: str,
    url: str,
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    service: str = "s3",
    payload: bytes = b"",
    now: datetime | None = None,
) -> dict[str, str]:
    """Compute AWS Signature Version 4 headers for an S3-compatible HTTP request."""
    timestamp = datetime.now(UTC) if now is None else now.astimezone(UTC)
    amz_date = timestamp.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = timestamp.strftime("%Y%m%d")

    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    # Normalize once so already-encoded URLs (e.g. %20, %3A) are never double-encoded.
    canonical_uri = urllib.parse.quote(urllib.parse.unquote(parsed.path or "/"), safe="/-_.~")

    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_pairs.sort(key=lambda pair: (pair[0], pair[1]))
    canonical_query = "&".join(
        f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
        for k, v in query_pairs
    )

    payload_hash = _EMPTY_PAYLOAD_SHA256 if not payload else hashlib.sha256(payload).hexdigest()
    canonical_headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
    signed_headers = "host;x-amz-content-sha256;x-amz-date"

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    canonical_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            canonical_hash,
        ]
    )

    def _hmac_sha256(key: bytes, message: str) -> bytes:
        return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

    k_date = _hmac_sha256(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    authorization = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return {
        "Host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": authorization,
    }


class S3SnapshotSource:
    """``SnapshotSource`` pulling immutable snapshots over S3 path-style or HTTP endpoints.

    Uses Python stdlib AWS SigV4 signing and ``httpx`` with zero ``boto3`` dependency.
    """

    def __init__(
        self,
        endpoint_url: str,
        bucket: str,
        prefix: str = "",
        access_key: str | None = None,
        secret_key: str | None = None,
        region: str = "us-east-1",
        timeout: float = 30.0,
        *,
        transport: Any = None,
    ) -> None:
        if not endpoint_url or not endpoint_url.strip():
            raise ValueError("S3SnapshotSource.endpoint_url must be non-empty")
        if not bucket or not bucket.strip():
            raise ValueError("S3SnapshotSource.bucket must be non-empty")
        self._endpoint_url = endpoint_url.strip().rstrip("/")
        self._bucket = bucket.strip().strip("/")
        self._prefix = prefix.strip().strip("/")
        self._access_key = access_key or None
        self._secret_key = secret_key or None
        self._region = region
        self._timeout = float(timeout)
        self._transport = transport

    def _object_url(self, relative_key: str) -> str:
        rel = relative_key.lstrip("/")
        full_key = f"{self._prefix}/{rel}" if self._prefix else rel
        encoded_key = urllib.parse.quote(full_key, safe="/-_.~")
        encoded_bucket = urllib.parse.quote(self._bucket, safe="-_.~")
        return f"{self._endpoint_url}/{encoded_bucket}/{encoded_key}"

    def _headers_for(self, method: str, url: str) -> dict[str, str]:
        if self._access_key and self._secret_key:
            return sign_s3_request(
                method=method,
                url=url,
                access_key=self._access_key,
                secret_key=self._secret_key,
                region=self._region,
            )
        return {}

    def _make_client(self) -> Any:
        import httpx

        kwargs: dict[str, Any] = {"timeout": self._timeout}
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _download_to_file(self, client: Any, url: str, destination: Path) -> str:
        headers = self._headers_for("GET", url)
        hasher = hashlib.sha256()
        with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            with destination.open("wb") as handle:
                for chunk in response.iter_bytes():
                    if chunk:
                        handle.write(chunk)
                        hasher.update(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        _chmod_best_effort(destination, _FILE_MODE_ROX)
        return hasher.hexdigest()

    def sync_latest(self, local_root: Path) -> str | None:
        root = Path(local_root)
        revisions_dir = root / REVISIONS_DIRNAME
        revisions_dir.mkdir(parents=True, exist_ok=True)
        _chmod_best_effort(root, _DIR_MODE_ROX)
        _chmod_best_effort(revisions_dir, _DIR_MODE_ROX)

        with self._make_client() as client:
            current_url = self._object_url(CURRENT_POINTER_FILE)
            current_resp = client.get(current_url, headers=self._headers_for("GET", current_url))
            if current_resp.status_code == 404:
                return None
            current_resp.raise_for_status()

            raw_rev = current_resp.text.strip()
            if not raw_rev:
                return None
            revision = _validate_safe_name(raw_rev, "remote revision ID")

            target_dir = revisions_dir / revision
            if target_dir.is_dir():
                try:
                    _verify_revision_dir(target_dir, verify_checksums=True)
                    if read_current_revision(root) != revision:
                        promote_revision(root, revision)
                    return revision
                except Exception:
                    shutil.rmtree(target_dir, ignore_errors=True)

            nonce = secrets.token_hex(4)
            staging_dir = revisions_dir / f".staging-{revision}-{nonce}"
            staging_dir.mkdir(parents=True, exist_ok=False)
            try:
                manifest_url = self._object_url(
                    f"{REVISIONS_DIRNAME}/{revision}/{MANIFEST_FILENAME}"
                )
                manifest_resp = client.get(
                    manifest_url,
                    headers=self._headers_for("GET", manifest_url),
                )
                manifest_resp.raise_for_status()
                manifest_text = manifest_resp.text
                raw_manifest = json.loads(manifest_text)
                manifest = SnapshotManifest.from_dict(raw_manifest)
                if manifest.kb_revision != revision:
                    raise ValueError(
                        f"Remote manifest kb_revision {manifest.kb_revision!r} does not match "
                        f"CURRENT revision {revision!r}"
                    )
                for required_file in (SQLITE_FILENAME, VECTORS_FILENAME):
                    if required_file not in manifest.checksums:
                        raise ValueError(f"Remote manifest missing checksum for {required_file!r}")

                manifest_path = staging_dir / MANIFEST_FILENAME
                manifest_path.write_text(manifest_text, encoding="utf-8")
                _chmod_best_effort(manifest_path, _FILE_MODE_ROX)

                for filename, expected_sha in manifest.checksums.items():
                    safe_name = _validate_safe_name(filename, "remote artifact filename")
                    artifact_url = self._object_url(f"{REVISIONS_DIRNAME}/{revision}/{safe_name}")
                    actual_sha = self._download_to_file(
                        client,
                        artifact_url,
                        staging_dir / safe_name,
                    )
                    if not hmac.compare_digest(actual_sha.lower(), expected_sha.strip().lower()):
                        raise ValueError(
                            f"Downloaded artifact {safe_name!r} checksum mismatch: "
                            f"expected {expected_sha}, got {actual_sha}"
                        )

                _chmod_best_effort(staging_dir, _DIR_MODE_ROX)
                with ActiveSnapshot(staging_dir, verify_checksums=True):
                    pass

                try:
                    os.rename(staging_dir, target_dir)
                    _fsync_directory(revisions_dir)
                except OSError:
                    if target_dir.is_dir():
                        shutil.rmtree(staging_dir, ignore_errors=True)
                    else:
                        raise

                promote_revision(root, revision)
                return revision
            except Exception:
                shutil.rmtree(staging_dir, ignore_errors=True)
                raise


class _TrackedSnapshot:
    """Internal reference-counted wrapper around an ``ActiveSnapshot`` handle."""

    __slots__ = ("handle", "refcount", "retired", "closed")

    def __init__(self, handle: ActiveSnapshot) -> None:
        self.handle = handle
        self.refcount = 0
        self.retired = False
        self.closed = False


class SnapshotManager:
    """Atomic hot-reloading manager with ref-counted zero-downtime snapshot access."""

    def __init__(
        self,
        snapshot_root: Path,
        source: SnapshotSource | None = None,
        poll_interval_seconds: float = 0.0,
        verify_checksums: bool = True,
        *,
        max_cached_revisions: int = DEFAULT_MAX_CACHED_REVISIONS,
        prune_revisions: bool | None = None,
    ) -> None:
        if poll_interval_seconds < 0.0:
            raise ValueError(f"poll_interval_seconds must be >= 0.0, got {poll_interval_seconds}")
        if max_cached_revisions < 1:
            raise ValueError(f"max_cached_revisions must be >= 1, got {max_cached_revisions}")
        self._snapshot_root = Path(snapshot_root)
        self._source: SnapshotSource = (
            LocalDirSnapshotSource(self._snapshot_root) if source is None else source
        )
        self._poll_interval_seconds = float(poll_interval_seconds)
        self._verify_checksums = bool(verify_checksums)
        self._max_cached_revisions = int(max_cached_revisions)
        self._prune_revisions = (
            isinstance(self._source, S3SnapshotSource)
            if prune_revisions is None
            else bool(prune_revisions)
        )

        self._lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self._active_entry: _TrackedSnapshot | None = None
        self._retired_entries: set[_TrackedSnapshot] = set()
        self._last_reload_error: str | None = None
        self._closed = False

        self._stop_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None

        self.reload()

    def _resolve_revision_dir(self, revision: str) -> Path:
        candidate = self._snapshot_root / REVISIONS_DIRNAME / revision
        if candidate.is_dir():
            return candidate
        source_root = getattr(self._source, "snapshot_root", None)
        if isinstance(source_root, Path):
            alt = source_root / REVISIONS_DIRNAME / revision
            if alt.is_dir():
                return alt
        return candidate

    def _protected_revisions_locked(self) -> set[str]:
        protected: set[str] = set()
        if self._active_entry is not None:
            protected.add(self._active_entry.handle.manifest.kb_revision)
        for retired in self._retired_entries:
            protected.add(retired.handle.manifest.kb_revision)
        return protected

    def _prune_old_revisions(self) -> None:
        """Delete stale local revision directories not active, previous, or pinned in-flight."""
        if not self._prune_revisions:
            return
        revisions_dir = self._snapshot_root / REVISIONS_DIRNAME
        if not revisions_dir.is_dir():
            return
        try:
            ordered = list_revisions_by_time(self._snapshot_root)
            if len(ordered) <= self._max_cached_revisions:
                return

            with self._lock:
                protected = self._protected_revisions_locked()

            for pointer_fn in (read_current_revision, read_previous_revision):
                try:
                    rev = pointer_fn(self._snapshot_root)
                except ValueError:
                    rev = None
                if rev:
                    protected.add(rev)

            keep = set(ordered[-self._max_cached_revisions :]) | protected
            candidates = [rev for rev in ordered if rev not in keep]
            for rev in candidates:
                with self._lock:
                    if rev in self._protected_revisions_locked():
                        continue
                target = revisions_dir / rev
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
        except Exception:
            logger.warning("Failed to prune old cached revisions", exc_info=True)

    def current(self) -> ActiveSnapshot | None:
        with self._lock:
            if self._active_entry is None:
                return None
            return self._active_entry.handle

    @contextmanager
    def acquire(self) -> Iterator[ActiveSnapshot | None]:
        with self._lock:
            entry = self._active_entry
            if entry is not None:
                entry.refcount += 1
        try:
            yield None if entry is None else entry.handle
        finally:
            if entry is not None:
                should_close = False
                with self._lock:
                    entry.refcount -= 1
                    if entry.retired and entry.refcount == 0 and not entry.closed:
                        entry.closed = True
                        self._retired_entries.discard(entry)
                        should_close = True
                if should_close:
                    entry.handle.close()
                    self._prune_old_revisions()

    def reload(self) -> bool:
        with self._reload_lock:
            if self._closed:
                return False
            try:
                target_rev = self._source.sync_latest(self._snapshot_root)
                if target_rev is None:
                    with self._lock:
                        self._last_reload_error = None
                    return False

                safe_rev = _validate_safe_name(target_rev, "revision ID")
                with self._lock:
                    current_rev = (
                        self._active_entry.handle.manifest.kb_revision
                        if self._active_entry is not None
                        else None
                    )
                if safe_rev == current_rev:
                    with self._lock:
                        self._last_reload_error = None
                    return False

                revision_dir = self._resolve_revision_dir(safe_rev)
                new_handle = ActiveSnapshot(
                    revision_dir,
                    verify_checksums=self._verify_checksums,
                )
                if new_handle.manifest.kb_revision != safe_rev:
                    new_handle.close()
                    raise ValueError(
                        f"Manifest kb_revision {new_handle.manifest.kb_revision!r} does not "
                        f"match requested revision {safe_rev!r}"
                    )

                new_entry = _TrackedSnapshot(new_handle)
                to_close: ActiveSnapshot | None = None
                with self._lock:
                    if self._closed:
                        to_close = new_handle
                    else:
                        old_entry = self._active_entry
                        self._active_entry = new_entry
                        self._last_reload_error = None
                        if old_entry is not None:
                            old_entry.retired = True
                            if old_entry.refcount == 0 and not old_entry.closed:
                                old_entry.closed = True
                                to_close = old_entry.handle
                            else:
                                self._retired_entries.add(old_entry)
                if to_close is not None:
                    to_close.close()
                if not self._closed:
                    self._prune_old_revisions()
                return not self._closed
            except Exception as exc:
                logger.exception("Snapshot reload failed; retaining previous active snapshot")
                with self._lock:
                    self._last_reload_error = f"{type(exc).__name__}: {exc}"
                return False

    def start_watcher(self) -> None:
        if self._poll_interval_seconds <= 0.0:
            return
        with self._lock:
            if self._closed:
                return
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._watch_loop,
                name="knowflow-kb-snapshot-watcher",
                daemon=True,
            )
            self._watcher_thread = thread
            thread.start()

    def _watch_loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval_seconds):
            self.reload()

    def stop_watcher(self) -> None:
        self._stop_event.set()
        with self._lock:
            thread = self._watcher_thread
            self._watcher_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(2.0, self._poll_interval_seconds + 1.0))

    def status(self) -> dict[str, Any]:
        with self._lock:
            handle = None if self._active_entry is None else self._active_entry.handle
            last_error = self._last_reload_error
        manifest = None if handle is None else handle.manifest
        return {
            "ready": manifest is not None,
            "kb_id": "" if manifest is None else manifest.kb_id,
            "kb_revision": "" if manifest is None else manifest.kb_revision,
            "entry_count": 0 if manifest is None else manifest.entry_count,
            "embedding_model": "" if manifest is None else manifest.embedding_model,
            "embedding_dim": 0 if manifest is None else manifest.embedding_dim,
            "last_reload_error": last_error,
        }

    def close(self) -> None:
        self.stop_watcher()
        handles_to_close: list[ActiveSnapshot] = []
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._active_entry is not None:
                entry = self._active_entry
                self._active_entry = None
                entry.retired = True
                if entry.refcount == 0 and not entry.closed:
                    entry.closed = True
                    handles_to_close.append(entry.handle)
                else:
                    self._retired_entries.add(entry)
            for retired in list(self._retired_entries):
                if retired.refcount == 0 and not retired.closed:
                    retired.closed = True
                    self._retired_entries.discard(retired)
                    handles_to_close.append(retired.handle)

        for handle in handles_to_close:
            handle.close()

        close_source = getattr(self._source, "close", None)
        if callable(close_source):
            close_source()

    def __enter__(self) -> SnapshotManager:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


__all__ = [
    "CURRENT_POINTER_FILE",
    "DEFAULT_MAX_CACHED_REVISIONS",
    "DEFAULT_SQLITE_POOL_SIZE",
    "DEFAULT_SUMMARY_CACHE_SIZE",
    "MANIFEST_FILENAME",
    "PREVIOUS_POINTER_FILE",
    "REVISIONS_DIRNAME",
    "SQLITE_FILENAME",
    "VECTORS_FILENAME",
    "ActiveSnapshot",
    "LocalDirSnapshotSource",
    "S3SnapshotSource",
    "SnapshotBuilder",
    "SnapshotManager",
    "list_revisions",
    "list_revisions_by_time",
    "promote_revision",
    "read_current_revision",
    "read_previous_revision",
    "sign_s3_request",
]
