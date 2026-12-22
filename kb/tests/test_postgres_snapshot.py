"""Unit and PostgreSQL+pgvector integration tests for PostgresSnapshotManager."""

from __future__ import annotations

import secrets
import shutil
import subprocess
import time
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from knowflow_kb.adapters.dify import create_adapter
from knowflow_kb.core.embedder import NullEmbedder
from knowflow_kb.core.postgres_snapshot import (
    EMPTY_COLLECTION_REVISION,
    PostgresSnapshotHandle,
    PostgresSnapshotManager,
)
from knowflow_kb.core.protocols import SnapshotHandle, SnapshotManagerProtocol
from knowflow_kb.core.retriever import HybridRetriever
from knowflow_kb.server import ServerSettings, create_app, create_app_from_settings

_PGVECTOR_TEST_IMAGE = "pgvector/pgvector:0.8.7-pg17-trixie"

_SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE kb_collections (
    kb_id TEXT PRIMARY KEY,
    kb_revision TEXT NOT NULL,
    embedding_model TEXT NOT NULL DEFAULT '',
    embedding_dim INTEGER NOT NULL DEFAULT 0,
    scoring_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE kb_documents (
    kb_id TEXT NOT NULL REFERENCES kb_collections(kb_id) ON DELETE CASCADE,
    doc_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    summary_fields JSONB NOT NULL DEFAULT '{}'::jsonb,
    detail_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    facets JSONB NOT NULL DEFAULT '{}'::jsonb,
    search_text TEXT NOT NULL DEFAULT '',
    tsv TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(search_text, ''))
    ) STORED,
    embedding vector,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (kb_id, doc_id)
);
"""


class _FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _FakeConn:
    """In-memory connection recorder simulating PostgreSQL schema and queries."""

    def __init__(
        self,
        *,
        tables_exist: bool = True,
        collections: dict[str, tuple[Any, ...]] | None = None,
        documents: list[dict[str, Any]] | None = None,
    ) -> None:
        self.tables_exist = tables_exist
        self.collections = collections or {}
        self.documents = documents or []
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.rollback_count = 0

    def rollback(self) -> None:
        self.rollback_count += 1

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _FakeResult:
        normalized = " ".join(sql.split())
        param_tuple = tuple(params)
        self.statements.append((normalized, param_tuple))

        if normalized == "SELECT 1":
            return _FakeResult([(1,)])
        if normalized.startswith("SET TRANSACTION "):
            return _FakeResult([])
        if "to_regclass('kb_collections')" in normalized:
            return _FakeResult([(self.tables_exist,)])
        if "FROM kb_collections WHERE kb_id = %s" in normalized:
            kb_id = str(param_tuple[0])
            row = self.collections.get(kb_id)
            return _FakeResult([row] if row is not None else [])
        if "SELECT COUNT(*) FROM kb_documents WHERE kb_id = %s" in normalized:
            kb_id = str(param_tuple[0])
            count = sum(1 for doc in self.documents if doc["kb_id"] == kb_id)
            return _FakeResult([(count,)])
        if "WHERE kb_id = %s AND doc_id = %s" in normalized:
            kb_id, doc_id = str(param_tuple[0]), str(param_tuple[1])
            for doc in self.documents:
                if doc["kb_id"] == kb_id and doc["doc_id"] == doc_id:
                    return _FakeResult(
                        [
                            (
                                doc["doc_id"],
                                doc["kind"],
                                doc["title"],
                                doc["summary_fields"],
                                doc["detail_payload"],
                                doc["facets"],
                            )
                        ]
                    )
            return _FakeResult([])
        if "WHERE kb_id = %s AND doc_id = ANY(%s)" in normalized and "detail_payload" not in sql:
            kb_id, doc_ids = str(param_tuple[0]), set(param_tuple[1])
            rows = [
                (
                    doc["doc_id"],
                    doc["kind"],
                    doc["title"],
                    doc["summary_fields"],
                    doc["facets"],
                )
                for doc in self.documents
                if doc["kb_id"] == kb_id and doc["doc_id"] in doc_ids
            ]
            return _FakeResult(rows)
        if "FROM kb_documents WHERE kb_id = %s ORDER BY doc_id ASC" in normalized:
            kb_id = str(param_tuple[0])
            matched = sorted(
                (doc for doc in self.documents if doc["kb_id"] == kb_id),
                key=lambda item: item["doc_id"],
            )
            return _FakeResult(
                [
                    (
                        doc["doc_id"],
                        doc["kind"],
                        doc["title"],
                        doc["summary_fields"],
                        doc["detail_payload"],
                        doc["facets"],
                    )
                    for doc in matched
                ]
            )
        if normalized.startswith("SELECT doc_id FROM kb_documents WHERE"):
            kb_id = str(param_tuple[0])
            idx = 1
            allowed_kinds: set[str] | None = None
            if "kind = ANY(%s)" in normalized:
                allowed_kinds = set(param_tuple[idx])
                idx += 1
            facet_filters: list[tuple[str, set[str]]] = []
            while idx < len(param_tuple):
                facet_filters.append((str(param_tuple[idx]), set(param_tuple[idx + 1])))
                idx += 2
            rows = []
            for doc in self.documents:
                if doc["kb_id"] != kb_id:
                    continue
                if allowed_kinds is not None and doc["kind"] not in allowed_kinds:
                    continue
                ok = True
                for fkey, fvals in facet_filters:
                    doc_vals = set(doc["facets"].get(fkey, []))
                    if doc_vals.isdisjoint(fvals):
                        ok = False
                        break
                if ok:
                    rows.append((doc["doc_id"],))
            return _FakeResult(rows)
        if "plainto_tsquery('simple', %s)" in normalized:
            query_text = str(param_tuple[0]).lower()
            kb_id = str(param_tuple[1])
            allowed = set(param_tuple[2]) if "d.doc_id = ANY(%s)" in normalized else None
            limit = int(param_tuple[-1])
            q_terms = {tok for tok in query_text.replace("?", " ").split() if tok}
            scored: list[tuple[str, float]] = []
            for doc in self.documents:
                if doc["kb_id"] != kb_id:
                    continue
                if allowed is not None and doc["doc_id"] not in allowed:
                    continue
                haystack = f"{doc['title']} {doc['search_text']}".lower()
                if q_terms and all(tok in haystack for tok in q_terms):
                    scored.append((doc["doc_id"], float(len(q_terms)) * 2.5))
            scored.sort(key=lambda item: (-item[1], item[0]))
            return _FakeResult(scored[:limit])
        if "embedding <=> %s::vector" in normalized:
            raw_vec = str(param_tuple[0]).strip("[]")
            q_vec = np.array([float(x) for x in raw_vec.split(",")], dtype=np.float32)
            kb_id = str(param_tuple[1])
            allowed = set(param_tuple[2]) if "doc_id = ANY(%s)" in normalized else None
            limit = int(param_tuple[-1])
            scored = []
            for doc in self.documents:
                if doc["kb_id"] != kb_id or doc.get("embedding") is None:
                    continue
                if allowed is not None and doc["doc_id"] not in allowed:
                    continue
                d_vec = np.asarray(doc["embedding"], dtype=np.float32)
                denom = float(np.linalg.norm(q_vec) * np.linalg.norm(d_vec))
                cosine = float(np.dot(q_vec, d_vec) / denom) if denom > 0 else 0.0
                scored.append((doc["doc_id"], cosine))
            scored.sort(key=lambda item: (-item[1], item[0]))
            return _FakeResult(scored[:limit])
        raise AssertionError(f"Unexpected SQL in FakeConn: {normalized}")


class _FakePool:
    def __init__(self, conn: _FakeConn | None = None, *, fail_error: Exception | None = None):
        self.conn = conn or _FakeConn()
        self.fail_error = fail_error
        self.active_checkouts = 0
        self.total_checkouts = 0
        self.closed = False

    @contextmanager
    def connection(self, timeout: float | None = None):
        del timeout
        if self.fail_error is not None:
            raise self.fail_error
        self.active_checkouts += 1
        self.total_checkouts += 1
        try:
            yield self.conn
        finally:
            self.active_checkouts -= 1

    def close(self) -> None:
        self.closed = True


class _FixedEmbedder:
    def __init__(self, model_id: str, vec: Sequence[float]) -> None:
        self._model_id = model_id
        self._vec = np.asarray(vec, dtype=np.float32)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dimension(self) -> int:
        return int(self._vec.size)

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        return np.tile(self._vec, (len(texts), 1))

    def embed_query(self, text: str) -> np.ndarray:
        del text
        return self._vec


def test_server_settings_postgres_validation(tmp_path: Path) -> None:
    dsn_file = tmp_path / "pg.dsn"
    dsn_file.write_text("postgresql://reader:secret@pg:5432/kb\n", encoding="utf-8")

    settings = ServerSettings.from_env(
        {
            "KNOWFLOW_KB_BACKEND": "postgres",
            "KNOWFLOW_KB_PG_DSN_FILE": str(dsn_file),
            "KNOWFLOW_KB_ID": "kb-main",
            "KNOWFLOW_KB_PG_POOL_MIN_SIZE": "2",
            "KNOWFLOW_KB_PG_POOL_MAX_SIZE": "6",
            "KNOWFLOW_KB_PG_STATEMENT_TIMEOUT_MS": "3000",
        }
    )
    assert settings.backend == "postgres"
    assert settings.uses_postgres_backend is True
    assert settings.kb_id == "kb-main"
    assert settings.pg_dsn == "postgresql://reader:secret@pg:5432/kb"
    assert settings.pg_pool_min_size == 2
    assert settings.pg_pool_max_size == 6
    assert settings.pg_statement_timeout_ms == 3000
    assert "secret" not in repr(settings)

    with pytest.raises(ValueError, match="Unsupported backend"):
        ServerSettings(backend="mysql")

    with pytest.raises(ValueError, match="KNOWFLOW_KB_PG_DSN"):
        ServerSettings(backend="postgres", kb_id="kb-main")

    with pytest.raises(ValueError, match="KNOWFLOW_KB_ID"):
        ServerSettings(backend="postgres", pg_dsn="postgresql://u:p@h/db")

    with pytest.raises(ValueError, match="pg_pool_min_size"):
        ServerSettings(pg_pool_min_size=0)

    with pytest.raises(ValueError, match="pg_pool_max_size"):
        ServerSettings(pg_pool_min_size=4, pg_pool_max_size=2)

    with pytest.raises(ValueError, match="pg_statement_timeout_ms"):
        ServerSettings(pg_statement_timeout_ms=0)


def test_postgres_empty_db_dify_retrieval_and_probes() -> None:
    conn = _FakeConn(tables_exist=True, collections={}, documents=[])
    pool = _FakePool(conn)
    manager = PostgresSnapshotManager(kb_id="kb-empty", pool=pool)
    assert isinstance(manager, SnapshotManagerProtocol)

    app = create_app(
        manager,
        HybridRetriever(embedder=NullEmbedder()),
        auth_token="test-token",
        adapters=[create_adapter()],
        start_watcher=False,
    )

    with TestClient(app) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "kb_id": "kb-empty",
            "kb_revision": EMPTY_COLLECTION_REVISION,
            "entry_count": 0,
            "ready": True,
        }

        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "ready",
            "kb_id": "kb-empty",
            "kb_revision": EMPTY_COLLECTION_REVISION,
            "entry_count": 0,
            "ready": True,
            "embedder_ready": True,
            "embedder_compatible": True,
        }

        # 401 without Bearer token
        unauth = client.post(
            "/retrieval",
            json={
                "knowledge_id": "kb-empty",
                "query": "sqlite lock",
                "retrieval_setting": {"top_k": 3, "score_threshold": 0.55},
            },
        )
        assert unauth.status_code == 401

        headers = {"Authorization": "Bearer test-token"}

        # 404 on unknown knowledge_id
        not_found = client.post(
            "/retrieval",
            headers=headers,
            json={
                "knowledge_id": "other-kb",
                "query": "sqlite lock",
                "retrieval_setting": {"top_k": 3, "score_threshold": 0.0},
            },
        )
        assert not_found.status_code == 404

        # 200 OK empty records on matching knowledge_id
        ok = client.post(
            "/retrieval",
            headers=headers,
            json={
                "knowledge_id": "kb-empty",
                "query": "sqlite lock",
                "retrieval_setting": {"top_k": 3, "score_threshold": 0.55},
            },
        )
        assert ok.status_code == 200
        assert ok.json() == {"records": []}

    assert pool.active_checkouts == 0
    assert any(
        stmt == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        for stmt, _ in conn.statements
    )
    assert any("plainto_tsquery('simple', %s)" in stmt for stmt, _ in conn.statements)
    assert conn.rollback_count >= pool.total_checkouts


def test_postgres_populated_lexical_dense_filtering_and_reload() -> None:
    now = datetime(2026, 12, 22, 3, 0, 0, tzinfo=UTC)
    conn = _FakeConn(
        tables_exist=True,
        collections={"kb-prod": ("rev-1", "test-embed", 4, {}, now)},
        documents=[
            {
                "kb_id": "kb-prod",
                "doc_id": "doc-db",
                "kind": "guide",
                "title": "Transaction Scope",
                "summary_fields": {"excerpt": "Avoid holding locks across network IO."},
                "detail_payload": {
                    "content": "Avoid holding locks across network IO.",
                    "trap_setup": "manual:0123456789abcdef#L1-L10 part 1",
                },
                "facets": {"domains": ["database", "concurrency"]},
                "search_text": "sqlite lock timeout transaction scope network io",
                "embedding": [1.0, 0.0, 0.0, 0.0],
            },
            {
                "kb_id": "kb-prod",
                "doc_id": "doc-net",
                "kind": "note",
                "title": "DNS Retries",
                "summary_fields": {"excerpt": "Configure bounded DNS timeouts."},
                "detail_payload": {
                    "content": "Configure bounded DNS timeouts.",
                    "trap_setup": "manual:fedcba9876543210#L5-L12 part 1",
                },
                "facets": {"domains": ["networking"]},
                "search_text": "dns lookup retry timeout",
                "embedding": [0.0, 1.0, 0.0, 0.0],
            },
        ],
    )
    pool = _FakePool(conn)
    manager = PostgresSnapshotManager(kb_id="kb-prod", pool=pool)
    embedder = _FixedEmbedder("test-embed", [0.98, 0.199, 0.0, 0.0])

    with manager.acquire() as handle:
        assert isinstance(handle, PostgresSnapshotHandle)
        assert isinstance(handle, SnapshotHandle)
        assert handle.manifest.kb_revision == "rev-1"
        assert handle.manifest.entry_count == 2
        assert handle.filter_doc_ids() is None
        assert handle.filter_doc_ids(kinds=["guide"], facets={"domains": ["concurrency"]}) == {
            "doc-db"
        }
        assert handle.filter_doc_ids(kinds=["guide"], facets={"domains": ["networking"]}) == set()
        dense_hits = handle.search_dense(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32), limit=2)
        assert dense_hits[0][0] == "doc-db"
        assert dense_hits[0][1] == pytest.approx(1.0)
        assert len(list(handle.iter_documents())) == 2

    app = create_app(
        manager,
        HybridRetriever(embedder=embedder),
        auth_token="tok",
        adapters=[create_adapter()],
        start_watcher=False,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/retrieval",
            headers={"Authorization": "Bearer tok"},
            json={
                "knowledge_id": "kb-prod",
                "query": "sqlite lock",
                "retrieval_setting": {"top_k": 3, "score_threshold": 0.5},
                "metadata_condition": {
                    "logical_operator": "and",
                    "conditions": [
                        {"name": "kind", "comparison_operator": "in", "value": ["guide"]},
                        {"name": "domains", "comparison_operator": "in", "value": ["database"]},
                    ],
                },
            },
        )
        assert resp.status_code == 200
        records = resp.json()["records"]
        assert len(records) == 1
        assert records[0]["title"] == "Transaction Scope"
        assert records[0]["content"] == "Avoid holding locks across network IO."
        assert records[0]["metadata"] == {
            "document_id": "doc-db",
            "revision": "rev-1",
            "source": "manual:0123456789abcdef#L1-L10 part 1",
            "kind": "guide",
            "domains": ["database", "concurrency"],
        }

    # Verify reload() detects collection revision change
    assert manager.reload() is False
    conn.collections["kb-prod"] = ("rev-2", "test-embed", 4, {}, now)
    assert manager.reload() is True
    assert manager.reload() is False
    assert pool.active_checkouts == 0


def test_postgres_readyz_returns_503_on_db_failure_or_missing_tables() -> None:
    down_pool = _FakePool(fail_error=ConnectionError("connection refused"))
    down_manager = PostgresSnapshotManager(kb_id="kb-down", pool=down_pool)
    app_down = create_app(
        down_manager,
        HybridRetriever(embedder=NullEmbedder()),
        auth_token="tok",
        adapters=[create_adapter()],
        start_watcher=False,
    )
    with TestClient(app_down) as client:
        ready = client.get("/readyz")
        assert ready.status_code == 503
        body = ready.json()
        assert body["ready"] is False
        assert "connection refused" in body["backend_error"]

        retrieval = client.post(
            "/retrieval",
            headers={"Authorization": "Bearer tok"},
            json={
                "knowledge_id": "kb-down",
                "query": "test",
                "retrieval_setting": {"top_k": 2, "score_threshold": 0.0},
            },
        )
        assert retrieval.status_code == 503

    no_tables_pool = _FakePool(_FakeConn(tables_exist=False))
    no_tables_manager = PostgresSnapshotManager(kb_id="kb-missing", pool=no_tables_pool)
    app_missing = create_app(
        no_tables_manager,
        HybridRetriever(embedder=NullEmbedder()),
        start_watcher=False,
    )
    with TestClient(app_missing) as client:
        ready2 = client.get("/readyz")
        assert ready2.status_code == 503
        assert ready2.json()["ready"] is False
        assert "kb_collections" in ready2.json()["backend_error"]


def _has_local_pgvector_docker_and_driver() -> bool:
    try:
        import pgvector.psycopg  # noqa: F401
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
    except ImportError:
        return False
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", _PGVECTOR_TEST_IMAGE],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


@pytest.mark.skipif(
    not _has_local_pgvector_docker_and_driver(),
    reason="Requires psycopg[binary,pool], pgvector, and cached pgvector PG17 Docker image",
)
def test_postgres_live_pg17_pgvector_end_to_end() -> None:
    """Real ephemeral PostgreSQL 17 + pgvector 0.8.7 integration test."""
    import psycopg

    admin_pw = secrets.token_hex(16)
    reader_pw = secrets.token_hex(16)
    cname = f"knowflow-kb-pgtest-{secrets.token_hex(6)}"
    container_id: str | None = None

    try:
        proc = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                cname,
                "-e",
                f"POSTGRES_PASSWORD={admin_pw}",
                "-e",
                "POSTGRES_DB=kb_test",
                "-p",
                "127.0.0.1::5432",
                _PGVECTOR_TEST_IMAGE,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        container_id = proc.stdout.strip()

        port_out = subprocess.run(
            ["docker", "port", container_id, "5432/tcp"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        host_port = int(port_out.splitlines()[0].rsplit(":", 1)[1])

        admin_dsn = f"postgresql://postgres:{admin_pw}@127.0.0.1:{host_port}/kb_test"
        reader_dsn = f"postgresql://kb_reader:{reader_pw}@127.0.0.1:{host_port}/kb_test"

        # Wait until Postgres accepts connections.
        deadline = time.monotonic() + 30.0
        while True:
            try:
                with psycopg.connect(admin_dsn, connect_timeout=2) as conn:
                    conn.execute("SELECT 1")
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.3)

        # Initialize schema + least-privilege read-only role.
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(_SCHEMA_SQL)
            conn.execute(
                "DO $$ BEGIN "
                f"EXECUTE format('CREATE ROLE kb_reader LOGIN PASSWORD %L', '{reader_pw}'); "
                "END $$;"
            )
            conn.execute("GRANT CONNECT ON DATABASE kb_test TO kb_reader")
            conn.execute("GRANT USAGE ON SCHEMA public TO kb_reader")
            conn.execute("GRANT SELECT ON kb_collections, kb_documents TO kb_reader")

        # 1. Start app via create_app_from_settings against empty DB (embedder=none).
        settings = ServerSettings(
            backend="postgres",
            pg_dsn=reader_dsn,
            kb_id="kb-live",
            embedder="none",
            adapters=("knowflow_kb.adapters.dify",),
            api_token="live-secret",
            pg_pool_min_size=1,
            pg_pool_max_size=4,
            pg_statement_timeout_ms=2500,
        )
        app = create_app_from_settings(settings)
        headers = {"Authorization": "Bearer live-secret"}

        with TestClient(app) as client:
            ready = client.get("/readyz")
            assert ready.status_code == 200
            assert ready.json()["ready"] is True
            assert ready.json()["kb_revision"] == EMPTY_COLLECTION_REVISION
            assert ready.json()["entry_count"] == 0

            empty_resp = client.post(
                "/retrieval",
                headers=headers,
                json={
                    "knowledge_id": "kb-live",
                    "query": "transaction lock",
                    "retrieval_setting": {"top_k": 3, "score_threshold": 0.55},
                },
            )
            assert empty_resp.status_code == 200
            assert empty_resp.json() == {"records": []}

            # Verify read-only enforcement on the pooled connection.
            with app.state.manager.acquire() as handle:
                assert handle is not None
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    handle._conn.execute(
                        "INSERT INTO kb_collections (kb_id, kb_revision) VALUES ('x', 'y')"
                    )

            # 2. Hot-insert collection & documents with real pgvector embeddings (no restart!).
            with psycopg.connect(admin_dsn, autocommit=True) as conn:
                conn.execute(
                    """
                    INSERT INTO kb_collections (kb_id, kb_revision, embedding_model, embedding_dim)
                    VALUES ('kb-live', 'rev-live-1', 'fixed-4d', 4)
                    """
                )
                conn.execute(
                    """
                    INSERT INTO kb_documents
                        (kb_id, doc_id, kind, title, summary_fields, detail_payload,
                         facets, search_text, embedding)
                    VALUES
                        ('kb-live', 'doc-a', 'guide', 'Lock Scope',
                         '{"excerpt": "Keep write locks short."}'::jsonb,
                         '{"content": "Keep write locks short.",
                           "trap_setup": "ops:0123456789abcdef#L1-L5 part 1"}'::jsonb,
                         '{"domains": ["database", "concurrency"]}'::jsonb,
                         'sqlite lock timeout transaction scope',
                         '[1, 0, 0, 0]'::vector),
                        ('kb-live', 'doc-b', 'note', 'Retry Budget',
                         '{"excerpt": "Cap retries on 503."}'::jsonb,
                         '{"content": "Cap retries on 503."}'::jsonb,
                         '{"domains": ["networking"]}'::jsonb,
                         'http retry backoff 503',
                         '[0, 1, 0, 0]'::vector)
                    """
                )

            # Lexical-only search sees newly inserted rows immediately!
            lex_resp = client.post(
                "/retrieval",
                headers=headers,
                json={
                    "knowledge_id": "kb-live",
                    "query": "sqlite lock",
                    "retrieval_setting": {"top_k": 3, "score_threshold": 0.0},
                    "metadata_condition": {
                        "logical_operator": "and",
                        "conditions": [
                            {"name": "kind", "comparison_operator": "in", "value": ["guide"]},
                            {"name": "domains", "comparison_operator": "in", "value": ["database"]},
                        ],
                    },
                },
            )
            assert lex_resp.status_code == 200
            lex_records = lex_resp.json()["records"]
            assert len(lex_records) == 1
            assert lex_records[0]["metadata"]["document_id"] == "doc-a"
            assert lex_records[0]["metadata"]["revision"] == "rev-live-1"
            assert lex_records[0]["metadata"]["source"] == "ops:0123456789abcdef#L1-L5 part 1"

            # Verify dense pgvector cosine <=> directly on handle.
            with app.state.manager.acquire() as handle:
                assert handle is not None
                assert handle.manifest.embedding_dim == 4
                dense = handle.search_dense(
                    np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32),
                    limit=2,
                )
                assert dense[0][0] == "doc-b"
                assert dense[0][1] == pytest.approx(1.0)
                assert dense[1][0] == "doc-a"
                assert dense[1][1] == pytest.approx(0.0)

            # 3. Stop Postgres and verify /readyz flips to 503.
            subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, check=True)
            container_id = None

            degraded = client.get("/readyz")
            assert degraded.status_code == 503
            assert degraded.json()["ready"] is False
    finally:
        if container_id is not None:
            subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, check=False)
