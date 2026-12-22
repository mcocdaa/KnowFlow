"""PostgreSQL + pgvector read-only snapshot backend implementing core KB protocols."""

from __future__ import annotations

import json
import logging
import math
import threading
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import numpy as np

from knowflow_kb.core.models import SCHEMA_VERSION, Document, SnapshotManifest

logger = logging.getLogger(__name__)

BACKEND_NAME = "postgres"
EMPTY_COLLECTION_REVISION = "empty-0"
EMPTY_CREATED_AT = "1970-01-01T00:00:00Z"
DEFAULT_PG_POOL_MIN_SIZE = 1
DEFAULT_PG_POOL_MAX_SIZE = 8
DEFAULT_PG_STATEMENT_TIMEOUT_MS = 2500

_SQL_CHECK_TABLES = """
SELECT to_regclass('kb_collections') IS NOT NULL
   AND to_regclass('kb_documents') IS NOT NULL
"""

_SQL_SELECT_COLLECTION = """
SELECT kb_revision, embedding_model, embedding_dim, scoring_json, updated_at
FROM kb_collections
WHERE kb_id = %s
"""

_SQL_COUNT_DOCUMENTS = """
SELECT COUNT(*)
FROM kb_documents
WHERE kb_id = %s
"""

_SQL_GET_DOCUMENT = """
SELECT doc_id, kind, title, summary_fields, detail_payload, facets
FROM kb_documents
WHERE kb_id = %s AND doc_id = %s
"""

_SQL_GET_DOCUMENTS_SUMMARY = """
SELECT doc_id, kind, title, summary_fields, facets
FROM kb_documents
WHERE kb_id = %s AND doc_id = ANY(%s)
"""

_SQL_ITER_DOCUMENTS = """
SELECT doc_id, kind, title, summary_fields, detail_payload, facets
FROM kb_documents
WHERE kb_id = %s
ORDER BY doc_id ASC
"""


def _coerce_mapping(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {}


def _coerce_facets_map(raw: Any) -> dict[str, tuple[str, ...]]:
    data = _coerce_mapping(raw)
    facets: dict[str, tuple[str, ...]] = {}
    for key, val in data.items():
        if val is None:
            continue
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned:
                facets[str(key)] = (cleaned,)
        elif isinstance(val, Sequence):
            items = tuple(str(item) for item in val if item is not None and str(item))
            if items:
                facets[str(key)] = items
    return facets


def _coerce_summary_map(raw: Any) -> dict[str, str]:
    data = _coerce_mapping(raw)
    return {str(k): "" if v is None else str(v) for k, v in data.items()}


def _format_timestamp(raw: Any) -> str:
    if isinstance(raw, datetime):
        dt = raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        return dt.isoformat().replace("+00:00", "Z")
    if raw is None:
        return EMPTY_CREATED_AT
    text = str(raw).strip()
    return text or EMPTY_CREATED_AT


def _format_vector_literal(vector: np.ndarray) -> str:
    values: list[str] = []
    for raw in vector.tolist():
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError("Query vector contains non-finite values")
        values.append(repr(val))
    return "[" + ",".join(values) + "]"


def _rollback_quietly(conn: Any) -> None:
    rollback_fn = getattr(conn, "rollback", None)
    if callable(rollback_fn):
        try:
            rollback_fn()
        except Exception:
            logger.debug("Ignoring rollback failure on PostgreSQL connection", exc_info=True)


def _create_postgres_pool(
    dsn: str,
    *,
    min_size: int,
    max_size: int,
    statement_timeout_ms: int,
) -> Any:
    try:
        from pgvector.psycopg import register_vector
        from psycopg_pool import ConnectionPool
    except ImportError as exc:
        raise ImportError(
            "PostgreSQL backend requires optional dependencies: install 'knowflow-kb[postgres]'"
        ) from exc

    connect_timeout_s = max(1, math.ceil(statement_timeout_ms / 1000))
    options = f"-c default_transaction_read_only=on -c statement_timeout={statement_timeout_ms}"

    def _configure(conn: Any) -> None:
        register_vector(conn)

    return ConnectionPool(
        conninfo=dsn,
        min_size=min_size,
        max_size=max_size,
        open=True,
        kwargs={
            "options": options,
            "connect_timeout": connect_timeout_s,
        },
        configure=_configure,
    )


class PostgresSnapshotHandle:
    """Read-only ``SnapshotHandle`` executing queries against PostgreSQL + pgvector."""

    def __init__(
        self,
        *,
        manifest: SnapshotManifest,
        conn: Any = None,
        pool: Any = None,
        acquire_timeout: float = 2.5,
    ) -> None:
        self._manifest = manifest
        self._conn = conn
        self._pool = pool
        self._acquire_timeout = acquire_timeout

    @property
    def manifest(self) -> SnapshotManifest:
        return self._manifest

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        if self._conn is not None:
            yield self._conn
            return
        if self._pool is None:
            raise RuntimeError("PostgresSnapshotHandle has no active connection or pool")
        with self._pool.connection(timeout=self._acquire_timeout) as conn:
            try:
                yield conn
            finally:
                _rollback_quietly(conn)

    @staticmethod
    def _build_document(
        doc_id: Any,
        kind: Any,
        title: Any,
        summary_fields: Any,
        detail_payload: Any,
        facets: Any,
    ) -> Document:
        return Document(
            id=str(doc_id),
            title="" if title is None else str(title),
            kind="" if kind is None else str(kind),
            tags=(),
            facets=_coerce_facets_map(facets),
            summary_fields=_coerce_summary_map(summary_fields),
            detail_payload=_coerce_mapping(detail_payload),
            metadata={},
        )

    def get_document(self, doc_id: str) -> Document | None:
        if not doc_id:
            return None
        with self._connection() as conn:
            row = conn.execute(_SQL_GET_DOCUMENT, (self._manifest.kb_id, doc_id)).fetchone()
        if row is None:
            return None
        return self._build_document(row[0], row[1], row[2], row[3], row[4], row[5])

    def get_documents_summary(self, doc_ids: Sequence[str]) -> dict[str, Document]:
        cleaned = [str(item) for item in doc_ids if item]
        if not cleaned:
            return {}
        with self._connection() as conn:
            rows = conn.execute(
                _SQL_GET_DOCUMENTS_SUMMARY, (self._manifest.kb_id, cleaned)
            ).fetchall()
        docs: dict[str, Document] = {}
        for row in rows:
            doc = self._build_document(row[0], row[1], row[2], row[3], {}, row[4])
            docs[doc.id] = doc
        return docs

    def iter_documents(self) -> Iterator[Document]:
        with self._connection() as conn:
            rows = conn.execute(_SQL_ITER_DOCUMENTS, (self._manifest.kb_id,)).fetchall()
        for row in rows:
            yield self._build_document(row[0], row[1], row[2], row[3], row[4], row[5])

    def filter_doc_ids(
        self,
        kinds: Sequence[str] = (),
        facets: Mapping[str, Sequence[str]] | None = None,
    ) -> set[str] | None:
        cleaned_kinds = [str(item) for item in kinds if item]
        cleaned_facets: dict[str, list[str]] = {}
        if facets:
            for key, values in facets.items():
                vals = [str(item) for item in values if item]
                if vals:
                    cleaned_facets[str(key)] = vals

        if not cleaned_kinds and not cleaned_facets:
            return None

        clauses = ["kb_id = %s"]
        params: list[Any] = [self._manifest.kb_id]
        if cleaned_kinds:
            clauses.append("kind = ANY(%s)")
            params.append(cleaned_kinds)
        for facet_key in sorted(cleaned_facets):
            clauses.append("(facets -> %s) ?| %s")
            params.extend((facet_key, cleaned_facets[facet_key]))

        sql = f"SELECT doc_id FROM kb_documents WHERE {' AND '.join(clauses)}"
        with self._connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return {str(row[0]) for row in rows}

    def search_lexical(
        self,
        query_text: str,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        if not query_text or not query_text.strip() or limit <= 0:
            return ()
        if allowed_doc_ids is not None and len(allowed_doc_ids) == 0:
            return ()

        clauses = ["d.kb_id = %s", "d.tsv @@ q.query"]
        params: list[Any] = [query_text.strip(), self._manifest.kb_id]
        if allowed_doc_ids is not None:
            clauses.append("d.doc_id = ANY(%s)")
            params.append(sorted(allowed_doc_ids))
        params.append(int(limit))

        sql = (
            "WITH q AS (SELECT plainto_tsquery('simple', %s) AS query) "
            "SELECT d.doc_id, ts_rank_cd(d.tsv, q.query)::double precision AS score "
            f"FROM kb_documents d, q WHERE {' AND '.join(clauses)} "
            "ORDER BY score DESC, d.doc_id ASC LIMIT %s"
        )
        with self._connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            (str(doc_id), float(score))
            for doc_id, score in rows
            if score is not None and float(score) > 0.0
        ]

    def search_dense(
        self,
        query_vector: np.ndarray,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        if self._manifest.embedding_dim <= 0 or limit <= 0:
            return ()
        vec = np.asarray(query_vector, dtype=np.float32).reshape(-1)
        if vec.size == 0 or vec.size != self._manifest.embedding_dim:
            return ()
        if allowed_doc_ids is not None and len(allowed_doc_ids) == 0:
            return ()

        try:
            vec_literal = _format_vector_literal(vec)
        except ValueError:
            return ()

        clauses = ["kb_id = %s", "embedding IS NOT NULL"]
        params: list[Any] = [vec_literal, self._manifest.kb_id]
        if allowed_doc_ids is not None:
            clauses.append("doc_id = ANY(%s)")
            params.append(sorted(allowed_doc_ids))
        params.extend((vec_literal, int(limit)))

        sql = (
            "SELECT doc_id, (1.0 - (embedding <=> %s::vector))::double precision AS score "
            f"FROM kb_documents WHERE {' AND '.join(clauses)} "
            "ORDER BY embedding <=> %s::vector ASC, doc_id ASC LIMIT %s"
        )
        with self._connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [
            (str(doc_id), float(score))
            for doc_id, score in rows
            if score is not None and math.isfinite(float(score))
        ]

    def close(self) -> None:
        return None


class PostgresSnapshotManager:
    """``SnapshotManagerProtocol`` backed by a read-only PostgreSQL + pgvector pool."""

    def __init__(
        self,
        *,
        kb_id: str,
        dsn: str | None = None,
        pool_min_size: int = DEFAULT_PG_POOL_MIN_SIZE,
        pool_max_size: int = DEFAULT_PG_POOL_MAX_SIZE,
        statement_timeout_ms: int = DEFAULT_PG_STATEMENT_TIMEOUT_MS,
        pool: Any = None,
    ) -> None:
        cleaned_kb_id = kb_id.strip()
        if not cleaned_kb_id:
            raise ValueError("kb_id must be a non-empty string")
        if pool_min_size < 1:
            raise ValueError(f"pool_min_size must be >= 1, got {pool_min_size}")
        if pool_max_size < pool_min_size:
            raise ValueError(
                f"pool_max_size ({pool_max_size}) must be >= pool_min_size ({pool_min_size})"
            )
        if statement_timeout_ms < 1:
            raise ValueError(f"statement_timeout_ms must be >= 1, got {statement_timeout_ms}")
        if pool is None and (dsn is None or not dsn.strip()):
            raise ValueError("dsn must be a non-empty string when pool is not supplied")

        self._kb_id = cleaned_kb_id
        self._statement_timeout_ms = statement_timeout_ms
        self._acquire_timeout = max(1.0, statement_timeout_ms / 1000.0)
        self._owns_pool = pool is None
        self._pool = (
            pool
            if pool is not None
            else _create_postgres_pool(
                str(dsn).strip(),
                min_size=pool_min_size,
                max_size=pool_max_size,
                statement_timeout_ms=statement_timeout_ms,
            )
        )
        self._lock = threading.Lock()
        self._last_manifest: SnapshotManifest | None = None
        self._observed_revision: str | None = None
        self._closed = False

    def _load_manifest_on_conn(self, conn: Any) -> SnapshotManifest:
        col_row = conn.execute(_SQL_SELECT_COLLECTION, (self._kb_id,)).fetchone()
        count_row = conn.execute(_SQL_COUNT_DOCUMENTS, (self._kb_id,)).fetchone()
        entry_count = int(count_row[0]) if count_row is not None else 0

        if col_row is None:
            return SnapshotManifest(
                kb_id=self._kb_id,
                kb_revision=EMPTY_COLLECTION_REVISION,
                schema_version=SCHEMA_VERSION,
                created_at=EMPTY_CREATED_AT,
                entry_count=entry_count,
                embedding_model="",
                embedding_dim=0,
                checksums={},
                metadata={},
            )

        kb_revision, embedding_model, embedding_dim, scoring_json, updated_at = col_row
        scoring_map = _coerce_mapping(scoring_json)
        metadata = {"scoring": scoring_map} if scoring_map else {}
        return SnapshotManifest(
            kb_id=self._kb_id,
            kb_revision=str(kb_revision),
            schema_version=SCHEMA_VERSION,
            created_at=_format_timestamp(updated_at),
            entry_count=entry_count,
            embedding_model="" if embedding_model is None else str(embedding_model),
            embedding_dim=int(embedding_dim or 0),
            checksums={},
            metadata=metadata,
        )

    @contextmanager
    def acquire(self) -> Iterator[PostgresSnapshotHandle | None]:
        with self._lock:
            if self._closed:
                yield None
                return

        conn_cm: Any = None
        conn: Any = None
        try:
            conn_cm = self._pool.connection(timeout=self._acquire_timeout)
            conn = conn_cm.__enter__()
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            manifest = self._load_manifest_on_conn(conn)
        except Exception as exc:
            logger.warning("Failed to acquire PostgreSQL snapshot: %s", exc)
            with self._lock:
                self._last_manifest = None
            if conn is not None:
                _rollback_quietly(conn)
            if conn_cm is not None:
                conn_cm.__exit__(type(exc), exc, exc.__traceback__)
            yield None
            return

        with self._lock:
            self._last_manifest = manifest
            if self._observed_revision is None:
                self._observed_revision = manifest.kb_revision

        handle = PostgresSnapshotHandle(conn=conn, manifest=manifest)
        try:
            yield handle
        finally:
            _rollback_quietly(conn)
            conn_cm.__exit__(None, None, None)

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {
                    "ready": False,
                    "backend": BACKEND_NAME,
                    "kb_id": self._kb_id,
                    "kb_revision": "",
                    "entry_count": 0,
                    "error": "PostgreSQL snapshot manager is closed",
                }

        try:
            with self._pool.connection(timeout=self._acquire_timeout) as conn:
                try:
                    conn.execute("SELECT 1").fetchone()
                    tables_row = conn.execute(_SQL_CHECK_TABLES).fetchone()
                    tables_ready = bool(tables_row and tables_row[0])
                    if not tables_ready:
                        with self._lock:
                            self._last_manifest = None
                        return {
                            "ready": False,
                            "backend": BACKEND_NAME,
                            "kb_id": self._kb_id,
                            "kb_revision": "",
                            "entry_count": 0,
                            "error": "Required tables kb_collections/kb_documents do not exist",
                        }
                    manifest = self._load_manifest_on_conn(conn)
                finally:
                    _rollback_quietly(conn)
        except Exception as exc:
            logger.warning("PostgreSQL snapshot status probe failed: %s", exc)
            with self._lock:
                self._last_manifest = None
            return {
                "ready": False,
                "backend": BACKEND_NAME,
                "kb_id": self._kb_id,
                "kb_revision": "",
                "entry_count": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }

        with self._lock:
            self._last_manifest = manifest
            if self._observed_revision is None:
                self._observed_revision = manifest.kb_revision

        return {
            "ready": True,
            "backend": BACKEND_NAME,
            "kb_id": manifest.kb_id,
            "kb_revision": manifest.kb_revision,
            "entry_count": manifest.entry_count,
        }

    def current(self) -> PostgresSnapshotHandle | None:
        with self._lock:
            if self._closed:
                return None
            manifest = self._last_manifest
        if manifest is None:
            st = self.status()
            if not st.get("ready"):
                return None
            with self._lock:
                manifest = self._last_manifest
        if manifest is None:
            return None
        return PostgresSnapshotHandle(
            manifest=manifest,
            conn=None,
            pool=self._pool,
            acquire_timeout=self._acquire_timeout,
        )

    def reload(self) -> bool:
        st = self.status()
        if not st.get("ready"):
            return False
        new_revision = str(st.get("kb_revision", ""))
        with self._lock:
            previous = self._observed_revision
            self._observed_revision = new_revision
            return previous is not None and new_revision != previous

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._last_manifest = None
        if self._owns_pool:
            close_fn = getattr(self._pool, "close", None)
            if callable(close_fn):
                close_fn()


__all__ = [
    "BACKEND_NAME",
    "DEFAULT_PG_POOL_MAX_SIZE",
    "DEFAULT_PG_POOL_MIN_SIZE",
    "DEFAULT_PG_STATEMENT_TIMEOUT_MS",
    "EMPTY_COLLECTION_REVISION",
    "PostgresSnapshotHandle",
    "PostgresSnapshotManager",
]
