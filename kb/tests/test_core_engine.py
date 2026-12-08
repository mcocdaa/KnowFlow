"""Comprehensive unit and concurrency tests for ``knowflow_kb.core``."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from knowflow_kb.core import (
    DEFAULT_DENSE_CEILING,
    DEFAULT_DENSE_FLOOR,
    ActiveSnapshot,
    Document,
    Embedder,
    FastEmbedProvider,
    FastEmbedReranker,
    HashingEmbedder,
    HttpOpenAIEmbedder,
    HybridRetriever,
    LocalDirSnapshotSource,
    NullEmbedder,
    Reranker,
    RetrieverProtocol,
    S3SnapshotSource,
    ScoringConfig,
    SearchQuery,
    SnapshotBuilder,
    SnapshotHandle,
    SnapshotManager,
    SnapshotManagerProtocol,
    SnapshotSource,
    build_fts5_query,
    create_embedder,
    create_reranker,
    default_scoring_for_model,
    list_revisions,
    list_revisions_by_time,
    promote_revision,
    read_current_revision,
    read_previous_revision,
    sign_s3_request,
    tokenize_for_index,
    tokenize_for_query,
)


def _sample_corpus() -> list[Document]:
    """Create a realistic bilingual EN+ZH + code-symbol corpus for core retrieval tests."""
    return [
        Document(
            id="doc:sqlite-busy",
            title="Resolving SQLITE_BUSY lock contention under concurrent writers",
            kind="troubleshooting",
            tags=("sqlite", "concurrency", "wal"),
            facets={"domains": ("database", "storage"), "lang": ("en", "zh")},
            summary_fields={
                "symptom": "SQLITE_BUSY database is locked during multi-worker writes",
                "guidance": (
                    "Enable WAL mode, configure busy_timeout, and isolate read-only handles"
                ),
                "zh_note": "数据库连接池写入冲突导致锁超时错误，需要开启WAL模式并配置重试",
            },
            detail_payload={"steps": ["PRAGMA journal_mode=WAL", "PRAGMA busy_timeout=5000"]},
            metadata={"severity": "high"},
        ),
        Document(
            id="doc:k8s-oom",
            title="Diagnosing Kubernetes CrashLoopBackOff and OOMKilled containers",
            kind="troubleshooting",
            tags=("kubernetes", "oomkilled", "memory"),
            facets={"domains": ("k8s", "infra"), "lang": ("en",)},
            summary_fields={
                "symptom": "Pod exits with code 137 OOMKilled and enters CrashLoopBackOff",
                "guidance": "Inspect cgroup memory.max, right-size limits, and profile heap spikes",
            },
            detail_payload={"exit_code": 137},
        ),
        Document(
            id="doc:http-503",
            title="Handling upstream HTTP 503 Service Unavailable with max_num_seqs backpressure",
            kind="runbook",
            tags=("http", "503", "backpressure"),
            facets={"domains": ("networking", "serving"), "lang": ("en", "zh")},
            summary_fields={
                "symptom": "Gateway emits HTTP/503 when inference batch max_num_seqs saturates",
                "guidance": (
                    "Cap concurrency, enforce jittered exponential backoff, and drain probes"
                ),
                "zh_note": "上游推理服务出现503过载错误时应限制并发并执行指数退避重试",
            },
            detail_payload={"status_code": 503},
        ),
        Document(
            id="doc:url-quote",
            title="Encoding colon identifiers with urllib.parse.quote in REST paths",
            kind="reference",
            tags=("python", "http", "encoding"),
            facets={"domains": ("backend", "networking"), "lang": ("en",)},
            summary_fields={
                "symptom": "Colons and slashes in path IDs break naive URL templates",
                "guidance": (
                    "Use urllib.parse.quote with explicit safe characters when building paths"
                ),
            },
            detail_payload={"module": "urllib.parse.quote"},
        ),
        Document(
            id="doc:docker-build",
            title="Slim multi-stage Docker container image hardening for non-root UID 10001",
            kind="guide",
            tags=("docker", "security", "containers"),
            facets={"domains": ("infra", "security"), "lang": ("en",)},
            summary_fields={
                "symptom": "Read-only root filesystem fails when runtime writes cache into /root",
                "guidance": "Run as non-root UID 10001 and mount writable emptyDir on /tmp",
            },
            detail_payload={"uid": 10001},
        ),
        Document(
            id="doc:async-cancel",
            title="Preventing orphaned tasks in Python asyncio cancellation flows",
            kind="guide",
            tags=("python", "asyncio", "concurrency"),
            facets={"domains": ("backend",), "lang": ("en", "zh")},
            summary_fields={
                "symptom": (
                    "CancelledError swallowed inside broad except Exception blocks hangs shutdown"
                ),
                "guidance": "Re-raise CancelledError and shield cleanup coroutines with timeouts",
                "zh_note": "异步协程取消时捕获宽泛异常会导致任务泄漏和优雅停机卡死",
            },
            detail_payload={"exception": "asyncio.CancelledError"},
        ),
        Document(
            id="doc:zh-deadlock",
            title="分布式事务死锁检测与锁顺序规范",
            kind="troubleshooting",
            tags=("database", "deadlock", "transaction"),
            facets={"domains": ("database",), "lang": ("zh",)},
            summary_fields={
                "symptom": "高并发事务交叉加锁触发死锁回滚和吞吐量骤降",
                "guidance": "按主键字典序统一加锁顺序并缩短事务持有时间",
            },
            detail_payload={"code": "ER_LOCK_DEADLOCK"},
        ),
        Document(
            id="doc:tls-cert",
            title="Rotating expired mTLS client certificates without dropping gRPC channels",
            kind="runbook",
            tags=("tls", "grpc", "security"),
            facets={"domains": ("networking", "security"), "lang": ("en",)},
            summary_fields={
                "symptom": (
                    "Handshake fails with x509 certificate expired on long-lived connections"
                ),
                "guidance": "Reload certificate watcher before expiry and trigger graceful GOAWAY",
            },
            detail_payload={"protocol": "mTLS"},
        ),
    ]


# ---------------------------------------------------------------------------
# Tokenizer tests
# ---------------------------------------------------------------------------


def test_tokenizer_preserves_code_identifiers_and_cjk() -> None:
    text = (
        "SQLITE_BUSY max_num_seqs CrashLoopBackOff OOMKilled "
        "urllib.parse.quote a.b.c kebab-case HTTP/503 __init__ 数据库连接 锁"
    )
    indexed = tokenize_for_index(text)
    tokens = set(indexed.split())

    for expected in (
        "sqlite_busy",
        "sqlite",
        "busy",
        "max_num_seqs",
        "max",
        "num",
        "seqs",
        "crashloopbackoff",
        "crash",
        "loop",
        "back",
        "off",
        "oomkilled",
        "oom",
        "killed",
        "urllib.parse.quote",
        "urllib",
        "parse",
        "quote",
        "a.b.c",
        "kebab-case",
        "kebab",
        "case",
        "http",
        "503",
        "__init__",
        "init",
        "数据",
        "据库",
        "库连",
        "连接",
        "数",
        "据",
        "库",
        "连",
        "接",
        "锁",
    ):
        assert expected in tokens, f"missing token {expected!r} in {indexed!r}"


def test_tokenizer_query_dedup_bounds_and_stopword_filtering() -> None:
    terms = tokenize_for_query(
        "How is the SQLITE_BUSY error in a.b.c with the 数据库连接 and SQLITE_BUSY?"
    )
    assert "sqlite_busy" in terms
    assert "a.b.c" in terms
    assert "数据" in terms
    assert "连接" in terms
    assert "the" not in terms
    assert "is" not in terms
    assert "how" not in terms
    assert len(terms) == len(set(terms))

    # Single CJK technical character is preserved, single CJK particle is dropped.
    assert tokenize_for_query("锁") == ["锁"]
    assert tokenize_for_query("的") == []

    # High-signal code symbols are prioritized ahead of truncation.
    long_query = " ".join(f"word{i}" for i in range(40)) + " SQLITE_BUSY max_num_seqs 503"
    bounded = tokenize_for_query(long_query, max_terms=10)
    assert len(bounded) == 10
    assert "sqlite_busy" in bounded
    assert "max_num_seqs" in bounded
    assert "503" in bounded


@pytest.mark.parametrize(
    "raw_query",
    [
        "",
        "   \t\n  ",
        '::: --- *** () """ /// ^^^',
        'error: "unclosed quote AND (foo OR NOT bar*) /path/to:503',
        'SELECT * FROM t; DROP TABLE docs; -- "NEAR/3"',
        "kb:ep-001 (HTTP/503) [a:b] {c-d} \x00 null",
        "AND OR NOT NEAR",
        '数据库连接: (超时) *503* "锁"',
    ],
)
def test_build_fts5_query_never_errors_in_sqlite(raw_query: str) -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE fts_test USING fts5("
            "doc_id UNINDEXED, body, tokenize=\"unicode61 tokenchars '_.-'\")"
        )
        conn.execute(
            "INSERT INTO fts_test VALUES ('d1', ?)",
            (tokenize_for_index("HTTP/503 数据库连接超时 kb:ep-001"),),
        )
        fts_query = build_fts5_query(raw_query)
        if fts_query:
            rows = conn.execute(
                "SELECT doc_id, bm25(fts_test) FROM fts_test WHERE fts_test MATCH ?",
                (fts_query,),
            ).fetchall()
            assert isinstance(rows, list)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Embedder & Reranker tests
# ---------------------------------------------------------------------------


def test_null_and_hashing_embedders() -> None:
    null_emb = NullEmbedder()
    assert isinstance(null_emb, Embedder)
    assert null_emb.model_id == "none"
    assert null_emb.dimension == 0
    assert null_emb.embed_documents(["a", "b"]).shape == (2, 0)
    assert null_emb.embed_query("a").shape == (0,)

    hash_emb = HashingEmbedder(dimension=256)
    assert isinstance(hash_emb, Embedder)
    assert hash_emb.model_id == "hashing-256"
    assert hash_emb.dimension == 256

    v1 = hash_emb.embed_query("SQLITE_BUSY database lock WAL timeout 数据库锁")
    v2 = hash_emb.embed_query("SQLITE_BUSY database lock WAL timeout 数据库锁")
    v_related = hash_emb.embed_query("SQLITE_BUSY lock timeout WAL mode 数据库")
    v_unrelated = hash_emb.embed_query("rotating expired mTLS x509 certificate gRPC")

    assert v1.dtype == np.float32
    assert v1.shape == (256,)
    assert np.allclose(v1, v2)
    assert np.isclose(np.linalg.norm(v1), 1.0, atol=1e-5)
    assert float(v1 @ v_related) > float(v1 @ v_unrelated)

    mat = hash_emb.embed_documents(["hello world", "", "数据库 503"])
    assert mat.dtype == np.float32
    assert mat.shape == (3, 256)
    assert np.isclose(np.linalg.norm(mat[0]), 1.0, atol=1e-5)
    assert np.isclose(np.linalg.norm(mat[1]), 0.0, atol=1e-6)
    assert np.isclose(np.linalg.norm(mat[2]), 1.0, atol=1e-5)
    assert hash_emb.embed_documents([]).shape == (0, 256)


def test_http_openai_embedder_mock_transport() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        # Deliberately return indices out of order to verify index-based sorting.
        inputs = captured[-1]["body"]["input"]
        data = []
        for idx in reversed(range(len(inputs))):
            vec = [float(idx + 1), 0.0, 3.0, 4.0]
            data.append({"index": idx, "embedding": vec})
        return httpx.Response(200, json={"data": data})

    embedder = HttpOpenAIEmbedder(
        base_url="http://embed.local:8000",
        model="bge-m3",
        api_key="test-token",
        transport=httpx.MockTransport(handler),
    )
    try:
        docs_vecs = embedder.embed_documents(["first", "second"])
        assert docs_vecs.shape == (2, 4)
        assert docs_vecs.dtype == np.float32
        assert np.allclose(np.linalg.norm(docs_vecs, axis=1), 1.0, atol=1e-5)
        # First row had [1, 0, 3, 4], second had [2, 0, 3, 4] -> second[0] > first[0]
        assert docs_vecs[1, 0] > docs_vecs[0, 0]
        assert captured[0]["url"] == "http://embed.local:8000/v1/embeddings"
        assert captured[0]["auth"] == "Bearer test-token"

        q_vec = embedder.embed_query("query")
        assert q_vec.shape == (4,)
        assert embedder.dimension == 4
    finally:
        embedder.close()


def test_fastembed_provider_lazy_warmup_and_concurrent_inference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_kwargs: list[dict[str, Any]] = []
    barrier = threading.Barrier(2)

    class FakeTextEmbedding:
        def __init__(self, **kwargs: Any) -> None:
            created_kwargs.append(kwargs)

        @staticmethod
        def list_supported_models() -> list[dict[str, Any]]:
            return [{"model": "fake/minilm", "dim": 4}]

        def passage_embed(self, texts: Sequence[str]) -> list[np.ndarray]:
            return [np.array([3.0, 4.0, 0.0, 0.0], dtype=np.float32) for _ in texts]

        def query_embed(self, texts: Sequence[str]) -> list[np.ndarray]:
            if texts and texts[0] == "concurrent":
                # Proves two threads enter query_embed simultaneously (no inference mutex).
                barrier.wait(timeout=2.0)
            return [np.array([0.0, 3.0, 4.0, 0.0], dtype=np.float32) for _ in texts]

    import fastembed

    monkeypatch.setattr(fastembed, "TextEmbedding", FakeTextEmbedding)

    provider = FastEmbedProvider(
        model_name="fake/minilm",
        cache_dir="/tmp/fake-cache",
        local_files_only=True,
    )
    # Accessing model_id and known dimension must NOT eagerly instantiate the model.
    assert provider.model_id == "fake/minilm"
    assert provider.dimension == 4
    assert created_kwargs == []

    # warmup() eagerly initializes ONNX model with default threads=2.
    provider.warmup()
    assert len(created_kwargs) == 1
    assert created_kwargs[0]["local_files_only"] is True
    assert created_kwargs[0]["threads"] == 2

    mat = provider.embed_documents(["doc a", "doc b"])
    assert mat.shape == (2, 4)
    assert np.allclose(mat[0], [0.6, 0.8, 0.0, 0.0], atol=1e-5)

    # Concurrent query_embed calls must NOT serialize behind self._lock.
    results: list[np.ndarray] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(provider.embed_query("concurrent"))
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert errors == []
    assert len(results) == 2
    assert np.allclose(results[0], [0.0, 0.6, 0.8, 0.0], atol=1e-5)


def test_rerankers_and_factories(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = _sample_corpus()[:3]

    assert create_reranker("none") is None
    assert create_reranker("noop") is None
    assert create_reranker("") is None

    barrier = threading.Barrier(2)

    class FakeCrossEncoder:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def rerank(self, query: str, passages: Sequence[str]) -> list[float]:
            if query == "concurrent":
                barrier.wait(timeout=2.0)
            if len(passages) == 1:
                return [0.0]
            return [-1000.0, 0.0, 1000.0]

    import fastembed.rerank.cross_encoder as ce_mod

    monkeypatch.setattr(ce_mod, "TextCrossEncoder", FakeCrossEncoder)
    fe_reranker = create_reranker("fastembed", local_files_only=True)
    assert isinstance(fe_reranker, FastEmbedReranker)
    assert isinstance(fe_reranker, Reranker)
    fe_reranker.warmup()

    ranked = fe_reranker.rerank("test", docs, top_k=3)
    assert ranked[0][0] == docs[2].id
    assert ranked[0][1] == pytest.approx(1.0, abs=1e-6)
    assert ranked[1][0] == docs[1].id
    assert ranked[1][1] == pytest.approx(0.5, abs=1e-6)
    assert ranked[2][0] == docs[0].id
    assert ranked[2][1] == pytest.approx(0.0, abs=1e-6)

    # Concurrent rerank calls must NOT serialize behind self._lock.
    rr_errors: list[BaseException] = []

    def rr_worker() -> None:
        try:
            fe_reranker.rerank("concurrent", docs, top_k=2)
        except BaseException as exc:
            rr_errors.append(exc)

    t1 = threading.Thread(target=rr_worker)
    t2 = threading.Thread(target=rr_worker)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert rr_errors == []

    assert isinstance(create_embedder("none"), NullEmbedder)
    assert isinstance(create_embedder("hashing", dimension=64), HashingEmbedder)
    assert isinstance(create_embedder("fastembed"), FastEmbedProvider)
    assert isinstance(
        create_embedder("openai_http", base_url="http://localhost:9000", model="m"),
        HttpOpenAIEmbedder,
    )
    with pytest.raises(ValueError):
        create_embedder("unknown_provider")
    with pytest.raises(ValueError):
        create_reranker("unknown_reranker")


# ---------------------------------------------------------------------------
# Snapshot build, integrity, promotion, rollback, and filtering tests
# ---------------------------------------------------------------------------


def test_snapshot_build_idempotent_promote_rollback_and_special_path(tmp_path: Path) -> None:
    root = tmp_path / "kb root #1?special"
    embedder = HashingEmbedder(dimension=128)
    builder = SnapshotBuilder(embedder=embedder)
    docs_v1 = _sample_corpus()[:4]
    docs_v2 = _sample_corpus()

    m1 = builder.build(
        docs_v1,
        root,
        kb_id="eng-kb",
        promote=True,
        created_at="2026-12-08T01:00:00Z",
    )
    assert m1.kb_revision.startswith("rev-20261208-")
    assert len(m1.kb_revision) == len("rev-20261208-") + 12
    assert m1.entry_count == 4
    assert m1.embedding_dim == 128
    assert read_current_revision(root) == m1.kb_revision

    # Idempotent rebuild on identical inputs produces the exact same revision ID.
    m1_again = builder.build(
        reversed(docs_v1),
        root,
        kb_id="eng-kb",
        promote=False,
        created_at="2026-12-08T01:00:00Z",
    )
    assert m1_again.kb_revision == m1.kb_revision

    # Build v2 without promoting yet.
    m2 = builder.build(
        docs_v2,
        root,
        kb_id="eng-kb",
        promote=False,
        created_at="2026-12-09T01:00:00Z",
    )
    assert m2.kb_revision != m1.kb_revision
    assert read_current_revision(root) == m1.kb_revision
    assert list_revisions(root) == sorted([m1.kb_revision, m2.kb_revision])

    # Promote v2 then roll back to v1.
    promoted = promote_revision(root, m2.kb_revision)
    assert promoted.kb_revision == m2.kb_revision
    assert read_current_revision(root) == m2.kb_revision

    promote_revision(root, m1.kb_revision)
    assert read_current_revision(root) == m1.kb_revision

    # Verify read-only open works on paths with spaces, '#', and '?'.
    with ActiveSnapshot(root / "revisions" / m2.kb_revision) as snap:
        assert isinstance(snap, SnapshotHandle)
        all_docs = list(snap.iter_documents())
        assert [d.id for d in all_docs] == sorted(d.id for d in docs_v2)
        fetched = snap.get_document("doc:sqlite-busy")
        assert fetched is not None
        assert fetched.detail_payload["steps"][0] == "PRAGMA journal_mode=WAL"
        assert snap.get_document("doc:missing") is None


def test_snapshot_corruption_and_validation_rejection(tmp_path: Path) -> None:
    builder = SnapshotBuilder(embedder=HashingEmbedder(dimension=64))
    docs = _sample_corpus()[:3]

    # Duplicate doc IDs rejected.
    with pytest.raises(ValueError, match="Duplicate document id"):
        builder.build([docs[0], docs[0]], tmp_path, kb_id="dup")

    manifest = builder.build(docs, tmp_path, kb_id="corrupt-test", promote=True)
    rev_dir = tmp_path / "revisions" / manifest.kb_revision

    # Tamper kb.sqlite -> ActiveSnapshot & promote_revision reject!
    sqlite_path = rev_dir / "kb.sqlite"
    original_bytes = sqlite_path.read_bytes()
    sqlite_path.write_bytes(original_bytes[:-1] + bytes([original_bytes[-1] ^ 0xFF]))
    with pytest.raises(ValueError, match="Checksum mismatch"):
        ActiveSnapshot(rev_dir, verify_checksums=True)
    with pytest.raises(ValueError, match="Checksum mismatch"):
        promote_revision(tmp_path, manifest.kb_revision)

    # Restore sqlite, tamper vectors.npy -> rejected!
    sqlite_path.write_bytes(original_bytes)
    vec_path = rev_dir / "vectors.npy"
    vec_bytes = vec_path.read_bytes()
    vec_path.write_bytes(vec_bytes[:-1] + bytes([vec_bytes[-1] ^ 0xFF]))
    with pytest.raises(ValueError, match="Checksum mismatch"):
        ActiveSnapshot(rev_dir, verify_checksums=True)

    # Path traversal rejected.
    with pytest.raises(ValueError):
        promote_revision(tmp_path, "../escape")


def test_snapshot_empty_and_tiny_corpora(tmp_path: Path) -> None:
    builder = SnapshotBuilder(embedder=NullEmbedder())
    m_empty = builder.build([], tmp_path / "empty", kb_id="empty-kb")
    assert m_empty.entry_count == 0
    assert m_empty.embedding_dim == 0
    with ActiveSnapshot(tmp_path / "empty" / "revisions" / m_empty.kb_revision) as snap:
        assert list(snap.iter_documents()) == []
        assert snap.search_lexical("sqlite", limit=5) == []
        assert snap.search_dense(np.zeros((0,), dtype=np.float32), limit=5) == []

    # Tiny 1-doc corpus must still return positive lexical BM25 score (IDF guard).
    m_one = builder.build([_sample_corpus()[0]], tmp_path / "one", kb_id="one-kb")
    with ActiveSnapshot(tmp_path / "one" / "revisions" / m_one.kb_revision) as snap:
        hits = snap.search_lexical("SQLITE_BUSY WAL timeout", limit=5)
        assert len(hits) == 1
        assert hits[0][0] == "doc:sqlite-busy"
        assert hits[0][1] > 1.0


def test_snapshot_filter_doc_ids_semantics(tmp_path: Path) -> None:
    builder = SnapshotBuilder(embedder=HashingEmbedder(dimension=64))
    manifest = builder.build(_sample_corpus(), tmp_path, kb_id="filter-kb")
    with ActiveSnapshot(tmp_path / "revisions" / manifest.kb_revision) as snap:
        assert snap.filter_doc_ids() is None
        assert snap.filter_doc_ids(kinds=(), facets={"domains": ()}) is None

        # OR within kinds.
        kinds_only = snap.filter_doc_ids(kinds=("runbook", "reference"))
        assert kinds_only == {"doc:http-503", "doc:url-quote", "doc:tls-cert"}

        # OR within a single facet key.
        domains_only = snap.filter_doc_ids(facets={"domains": ("database", "k8s")})
        assert domains_only == {"doc:sqlite-busy", "doc:zh-deadlock", "doc:k8s-oom"}

        # AND across kinds and multiple facet keys.
        combined = snap.filter_doc_ids(
            kinds=("troubleshooting", "runbook"),
            facets={"domains": ("database", "serving"), "lang": ("zh",)},
        )
        assert combined == {"doc:sqlite-busy", "doc:zh-deadlock", "doc:http-503"}

        # Disjoint filter yields empty set (not None).
        assert snap.filter_doc_ids(kinds=("nonexistent",)) == set()


# ---------------------------------------------------------------------------
# SnapshotManager ref-counted zero-downtime hot-reload & concurrency tests
# ---------------------------------------------------------------------------


def test_snapshot_manager_refcount_and_fail_closed_reload(tmp_path: Path) -> None:
    embedder = HashingEmbedder(dimension=64)
    builder = SnapshotBuilder(embedder=embedder)

    # Empty root initializes cleanly as not ready.
    manager = SnapshotManager(tmp_path)
    try:
        assert isinstance(manager, SnapshotManagerProtocol)
        assert manager.current() is None
        status_empty = manager.status()
        assert status_empty["ready"] is False
        assert status_empty["last_reload_error"] is None

        # Build & promote rev1 -> reload loads rev1.
        m1 = builder.build(
            _sample_corpus()[:3],
            tmp_path,
            kb_id="reload-kb",
            promote=True,
            created_at="2026-12-08T01:00:00Z",
        )
        assert manager.reload() is True
        assert manager.status()["ready"] is True
        assert manager.status()["kb_revision"] == m1.kb_revision
        assert manager.reload() is False  # unchanged

        # Build & promote rev2 while a reader pins rev1 via acquire().
        m2 = builder.build(
            _sample_corpus(),
            tmp_path,
            kb_id="reload-kb",
            promote=False,
            created_at="2026-12-09T01:00:00Z",
        )
        with manager.acquire() as pinned_v1:
            assert pinned_v1 is not None
            assert pinned_v1.manifest.kb_revision == m1.kb_revision

            promote_revision(tmp_path, m2.kb_revision)
            assert manager.reload() is True
            assert manager.current() is not None
            assert manager.current().manifest.kb_revision == m2.kb_revision

            # Pinned rev1 handle MUST still work while inside acquire()!
            assert pinned_v1.get_document("doc:sqlite-busy") is not None
            assert len(pinned_v1.search_lexical("SQLITE_BUSY", limit=3)) >= 1
            assert len(pinned_v1.search_dense(embedder.embed_query("SQLITE_BUSY"), limit=3)) >= 1

        # After exiting acquire(), retired rev1 handle was closed automatically.
        with pytest.raises(RuntimeError, match="closed"):
            pinned_v1.get_document("doc:sqlite-busy")

        # Corrupt rev3 and point CURRENT directly to it -> reload MUST fail closed!
        m3 = builder.build(
            _sample_corpus()[:2],
            tmp_path,
            kb_id="reload-kb",
            promote=False,
            created_at="2026-12-10T01:00:00Z",
        )
        corrupt_db = tmp_path / "revisions" / m3.kb_revision / "kb.sqlite"
        corrupt_db.write_bytes(b"corrupted-sqlite-data")
        (tmp_path / "CURRENT").write_text(f"{m3.kb_revision}\n", encoding="utf-8")

        assert manager.reload() is False
        st = manager.status()
        assert st["ready"] is True
        assert st["kb_revision"] == m2.kb_revision
        assert st["last_reload_error"] is not None
        assert "Checksum mismatch" in st["last_reload_error"]
    finally:
        manager.close()


def test_snapshot_manager_concurrent_multithreaded_hot_reload(tmp_path: Path) -> None:
    embedder = HashingEmbedder(dimension=64)
    builder = SnapshotBuilder(embedder=embedder)
    retriever = HybridRetriever(embedder=embedder)

    docs = _sample_corpus()
    revisions: list[str] = []
    for idx in range(4):
        subset = docs[: 4 + idx]
        m = builder.build(
            subset,
            tmp_path,
            kb_id="stress-kb",
            promote=(idx == 0),
            created_at=f"2026-12-0{idx + 1}T00:00:00Z",
        )
        revisions.append(m.kb_revision)

    manager = SnapshotManager(
        tmp_path,
        source=LocalDirSnapshotSource(tmp_path),
        poll_interval_seconds=0.02,
    )
    manager.start_watcher()

    stop_readers = threading.Event()
    errors: list[BaseException] = []
    seen_revisions: set[str] = set()
    read_count = 0
    counter_lock = threading.Lock()

    queries = [
        SearchQuery(text="SQLITE_BUSY WAL 数据库锁", profile="precision", top_k=3),
        SearchQuery(text="CrashLoopBackOff OOMKilled exit 137", profile="recall", top_k=3),
        SearchQuery(text="HTTP/503 max_num_seqs backpressure", profile="precision", top_k=3),
        SearchQuery(text="urllib.parse.quote colon path", profile="recall", top_k=3),
    ]

    def reader_worker(worker_id: int) -> None:
        nonlocal read_count
        local_count = 0
        try:
            while not stop_readers.is_set():
                query = queries[(worker_id + local_count) % len(queries)]
                with manager.acquire() as snap:
                    assert snap is not None
                    res = retriever.search(snap, query)
                    assert res.kb_revision in revisions
                    if res.hits:
                        fetched = snap.get_document(res.hits[0].document.id)
                        assert fetched is not None
                    with counter_lock:
                        seen_revisions.add(res.kb_revision)
                        read_count += 1
                local_count += 1
        except BaseException as exc:  # pragma: no cover - asserted empty below
            with counter_lock:
                errors.append(exc)

    threads = [threading.Thread(target=reader_worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()

    try:
        for rev in (revisions[1], revisions[2], revisions[1], revisions[3]):
            time.sleep(0.05)
            promote_revision(tmp_path, rev)
            manager.reload()
        # Allow watcher and readers to observe final revision.
        time.sleep(0.08)
    finally:
        stop_readers.set()
        for t in threads:
            t.join(timeout=5.0)
        manager.close()

    assert errors == [], f"Unexpected concurrent errors: {errors!r}"
    assert read_count >= 100
    assert revisions[0] in seen_revisions
    assert revisions[-1] in seen_revisions


# ---------------------------------------------------------------------------
# S3SnapshotSource + SigV4 tests
# ---------------------------------------------------------------------------


def test_sign_s3_request_deterministic_sigv4() -> None:
    fixed_time = datetime(2026, 12, 8, 2, 30, 0, tzinfo=UTC)
    headers1 = sign_s3_request(
        method="GET",
        url="http://seaweedfs-s3.local:8333/datasets/knowflow-kb/CURRENT?versionId=1",
        access_key="AKIAEXAMPLE",
        secret_key="secret-example-key",
        region="us-east-1",
        now=fixed_time,
    )
    headers2 = sign_s3_request(
        method="GET",
        url="http://seaweedfs-s3.local:8333/datasets/knowflow-kb/CURRENT?versionId=1",
        access_key="AKIAEXAMPLE",
        secret_key="secret-example-key",
        region="us-east-1",
        now=fixed_time,
    )
    assert headers1 == headers2
    assert headers1["Host"] == "seaweedfs-s3.local:8333"
    assert headers1["x-amz-date"] == "20261208T023000Z"
    assert headers1["x-amz-content-sha256"] == hashlib.sha256(b"").hexdigest()
    assert headers1["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/20261208/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature="
    )


def test_s3_snapshot_source_sync_cache_and_corruption_guard(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote_build"
    local_root = tmp_path / "local_cache"
    embedder = HashingEmbedder(dimension=64)
    m1 = SnapshotBuilder(embedder=embedder).build(
        _sample_corpus()[:4],
        remote_root,
        kb_id="s3-kb",
        promote=True,
        created_at="2026-12-08T02:00:00Z",
    )

    rev_dir = remote_root / "revisions" / m1.kb_revision
    objects: dict[str, bytes] = {
        "/datasets/knowflow-kb/CURRENT": f"{m1.kb_revision}\n".encode(),
        f"/datasets/knowflow-kb/revisions/{m1.kb_revision}/manifest.json": (
            rev_dir / "manifest.json"
        ).read_bytes(),
        f"/datasets/knowflow-kb/revisions/{m1.kb_revision}/kb.sqlite": (
            rev_dir / "kb.sqlite"
        ).read_bytes(),
        f"/datasets/knowflow-kb/revisions/{m1.kb_revision}/vectors.npy": (
            rev_dir / "vectors.npy"
        ).read_bytes(),
    }
    request_log: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_log.append((request.url.path, request.headers.get("authorization")))
        payload = objects.get(request.url.path)
        if payload is None:
            return httpx.Response(404, text="Not Found")
        return httpx.Response(200, content=payload)

    source = S3SnapshotSource(
        endpoint_url="http://seaweedfs-s3.local:8333",
        bucket="datasets",
        prefix="knowflow-kb",
        access_key="AKIAKEY",
        secret_key="SECRETKEY",
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(source, SnapshotSource)

    # First sync pulls all artifacts with AWS SigV4 headers.
    synced_rev = source.sync_latest(local_root)
    assert synced_rev == m1.kb_revision
    assert read_current_revision(local_root) == m1.kb_revision
    assert all(auth and auth.startswith("AWS4-HMAC-SHA256 ") for _, auth in request_log)
    assert len(request_log) == 4

    # Second sync sees already-verified local revision -> fetches ONLY CURRENT!
    request_log.clear()
    assert source.sync_latest(local_root) == m1.kb_revision
    assert [path for path, _ in request_log] == ["/datasets/knowflow-kb/CURRENT"]

    # Works end-to-end with SnapshotManager.
    with SnapshotManager(local_root, source=source) as manager:
        assert manager.status()["kb_revision"] == m1.kb_revision
        with manager.acquire() as snap:
            assert snap is not None
            assert snap.get_document("doc:sqlite-busy") is not None

    # Corrupted remote artifact fails closed and leaves local CURRENT intact.
    m2 = SnapshotBuilder(embedder=embedder).build(
        _sample_corpus(),
        remote_root,
        kb_id="s3-kb",
        promote=False,
        created_at="2026-12-09T02:00:00Z",
    )
    rev2_dir = remote_root / "revisions" / m2.kb_revision
    objects["/datasets/knowflow-kb/CURRENT"] = f"{m2.kb_revision}\n".encode()
    objects[f"/datasets/knowflow-kb/revisions/{m2.kb_revision}/manifest.json"] = (
        rev2_dir / "manifest.json"
    ).read_bytes()
    objects[f"/datasets/knowflow-kb/revisions/{m2.kb_revision}/kb.sqlite"] = b"corrupt-bytes"
    objects[f"/datasets/knowflow-kb/revisions/{m2.kb_revision}/vectors.npy"] = (
        rev2_dir / "vectors.npy"
    ).read_bytes()

    with pytest.raises(ValueError, match="checksum mismatch"):
        source.sync_latest(local_root)
    assert read_current_revision(local_root) == m1.kb_revision
    staging_leftovers = [
        p for p in (local_root / "revisions").iterdir() if p.name.startswith(".staging-")
    ]
    assert staging_leftovers == []

    # Unsigned HTTP mirror + 404 CURRENT returns None cleanly.
    unsigned_source = S3SnapshotSource(
        endpoint_url="http://mirror.local",
        bucket="empty-bucket",
        transport=httpx.MockTransport(lambda req: httpx.Response(404)),
    )
    assert unsigned_source.sync_latest(tmp_path / "empty_local") is None


# ---------------------------------------------------------------------------
# HybridRetriever calibration, filtering, profile, fallback, and reranking tests
# ---------------------------------------------------------------------------


def test_hybrid_retriever_positive_negative_calibration_and_filters(tmp_path: Path) -> None:
    embedder = HashingEmbedder(dimension=256)
    manifest = SnapshotBuilder(embedder=embedder).build(
        _sample_corpus(),
        tmp_path,
        kb_id="hybrid-kb",
    )
    retriever = HybridRetriever(embedder=embedder)
    assert isinstance(retriever, RetrieverProtocol)

    with ActiveSnapshot(tmp_path / "revisions" / manifest.kb_revision) as snap:
        # Empty query returns empty result cleanly.
        empty_res = retriever.search(snap, SearchQuery(text="   ", profile="precision"))
        assert empty_res.kb_id == "hybrid-kb"
        assert empty_res.kb_revision == manifest.kb_revision
        assert empty_res.hits == ()

        # Exact bilingual + code-symbol positive query ranks doc:sqlite-busy #1 above 0.55.
        pos_res = retriever.search(
            snap,
            SearchQuery(
                text="SQLITE_BUSY 数据库锁超时 WAL mode busy_timeout",
                profile="precision",
                top_k=3,
                min_score=0.55,
            ),
        )
        assert len(pos_res.hits) >= 1
        assert pos_res.hits[0].document.id == "doc:sqlite-busy"
        assert 0.55 <= pos_res.hits[0].score <= 1.0
        assert all(hit.score >= 0.55 for hit in pos_res.hits)
        assert len(pos_res.hits) <= 3

        # Pure Chinese query matches Chinese deadlock doc accurately.
        zh_res = retriever.search(
            snap,
            SearchQuery(
                text="分布式事务死锁检测与主键加锁顺序回滚",
                profile="precision",
                top_k=3,
                min_score=0.55,
            ),
        )
        assert len(zh_res.hits) >= 1
        assert zh_res.hits[0].document.id == "doc:zh-deadlock"

        # Routine / unrelated negative queries sharing a single superficial tech word
        # MUST score cleanly below 0.55 in precision profile!
        negative_queries = [
            "How do I install Docker Desktop on macOS laptop for local hello world",
            "Print current SQLite library version number from standard CLI help",
            "Create a basic Python virtual environment and list installed packages",
            "Weather forecast and lunch menu options near office cafeteria",
        ]
        for neg_text in negative_queries:
            neg_res = retriever.search(
                snap,
                SearchQuery(text=neg_text, profile="precision", top_k=3, min_score=0.0),
            )
            top_score = neg_res.hits[0].score if neg_res.hits else 0.0
            assert top_score < 0.55, f"False positive ({top_score:.3f}) for negative: {neg_text!r}"

        # Kind & facet pre-filtering strictly respected.
        filtered_res = retriever.search(
            snap,
            SearchQuery(
                text="concurrency timeout lock",
                profile="recall",
                kinds=("guide",),
                facets={"domains": ("backend",)},
                top_k=5,
            ),
        )
        assert all(hit.document.kind == "guide" for hit in filtered_res.hits)
        assert all("backend" in hit.document.facets.get("domains", ()) for hit in filtered_res.hits)

        # Unsatisfiable filter short-circuits cleanly.
        no_match_res = retriever.search(
            snap,
            SearchQuery(text="SQLITE_BUSY", kinds=("nonexistent",), top_k=5),
        )
        assert no_match_res.hits == ()


def test_hybrid_retriever_precision_damping_vs_recall() -> None:
    """Verify precision profile strongly damps low-evidence hits relative to recall."""
    doc_a = Document(id="doc:a", title="alpha guide", kind="guide")
    doc_b = Document(id="doc:b", title="beta guide", kind="guide")

    class FakeSnapshot:
        def __init__(self) -> None:
            from knowflow_kb.core.models import SCHEMA_VERSION, SnapshotManifest

            self._manifest = SnapshotManifest(
                kb_id="fake",
                kb_revision="rev-20261208-000000000000",
                schema_version=SCHEMA_VERSION,
                created_at="2026-12-08T00:00:00Z",
                entry_count=2,
                embedding_model="fake-4",
                embedding_dim=4,
                checksums={"kb.sqlite": "0", "vectors.npy": "0"},
            )
            self._docs = {"doc:a": doc_a, "doc:b": doc_b}

        @property
        def manifest(self):
            return self._manifest

        def get_document(self, doc_id: str) -> Document | None:
            return self._docs.get(doc_id)

        def get_documents_summary(self, doc_ids: Sequence[str]) -> dict[str, Document]:
            return {doc_id: self._docs[doc_id] for doc_id in doc_ids if doc_id in self._docs}

        def iter_documents(self):
            return iter(self._docs.values())

        def filter_doc_ids(self, kinds=(), facets=None):
            del kinds, facets
            return None

        def search_lexical(self, query_text: str, limit: int, allowed_doc_ids=None):
            del query_text, limit, allowed_doc_ids
            # Weak lexical hit well below precision_min_evidence=0.25.
            return [("doc:a", 0.5), ("doc:b", 0.5)]

        def search_dense(self, query_vector: np.ndarray, limit: int, allowed_doc_ids=None):
            del query_vector, limit, allowed_doc_ids
            # Dense cosine slightly above dense_floor=0.42 -> norm_dense ~ 0.14 < 0.25.
            return [("doc:b", 0.48), ("doc:a", 0.48)]

        def close(self) -> None:
            pass

    class FixedEmbedder:
        model_id = "fake-4"
        dimension = 4

        def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
            return np.ones((len(texts), 4), dtype=np.float32) * 0.5

        def embed_query(self, text: str) -> np.ndarray:
            del text
            return np.ones((4,), dtype=np.float32) * 0.5

    retriever = HybridRetriever(embedder=FixedEmbedder(), scoring=ScoringConfig())
    snap = FakeSnapshot()

    prec = retriever.search(snap, SearchQuery(text="alpha beta gamma delta", profile="precision"))
    rec = retriever.search(snap, SearchQuery(text="alpha beta gamma delta", profile="recall"))

    assert len(prec.hits) == 2
    assert len(rec.hits) == 2
    # Deterministic tie-breaking by (-score, doc_id) puts doc:a ahead of doc:b on equal scores.
    assert [h.document.id for h in prec.hits] == ["doc:a", "doc:b"]
    assert prec.hits[0].score < rec.hits[0].score
    assert prec.hits[0].score < 0.10


def test_hybrid_retriever_graceful_embedder_fallback_and_reranker(tmp_path: Path) -> None:
    emb_256 = HashingEmbedder(dimension=256)
    m_dense = SnapshotBuilder(embedder=emb_256).build(
        _sample_corpus(),
        tmp_path / "dense",
        kb_id="dense-kb",
    )
    m_lex = SnapshotBuilder(embedder=NullEmbedder()).build(
        _sample_corpus(),
        tmp_path / "lex",
        kb_id="lex-kb",
    )

    # 1. embedder=None falls back cleanly to lexical-only.
    with ActiveSnapshot(tmp_path / "dense" / "revisions" / m_dense.kb_revision) as snap:
        res_none = HybridRetriever(embedder=None).search(
            snap,
            SearchQuery(text="SQLITE_BUSY WAL timeout", profile="precision", top_k=3),
        )
        assert res_none.hits[0].document.id == "doc:sqlite-busy"
        assert res_none.hits[0].dense_score == 0.0
        assert res_none.hits[0].score > 0.5

        # 2. Dimension mismatch (128 vs 256) gracefully falls back to lexical-only without crashing.
        res_mismatch = HybridRetriever(embedder=HashingEmbedder(dimension=128)).search(
            snap,
            SearchQuery(text="CrashLoopBackOff OOMKilled", profile="recall", top_k=3),
        )
        assert res_mismatch.hits[0].document.id == "doc:k8s-oom"
        assert res_mismatch.hits[0].dense_score == 0.0

    # 3. Lexical-only snapshot (embedding_dim=0) works even when retriever has dense embedder.
    with ActiveSnapshot(tmp_path / "lex" / "revisions" / m_lex.kb_revision) as snap:
        res_lex = HybridRetriever(embedder=emb_256).search(
            snap,
            SearchQuery(text="urllib.parse.quote path", profile="recall", top_k=3),
        )
        assert res_lex.hits[0].document.id == "doc:url-quote"
        assert res_lex.hits[0].dense_score == 0.0

    # 4. Custom Reranker blends scores and sets rerank_score; reranker=None leaves it None.
    class BoostUrlReranker:
        def rerank(
            self,
            query: str,
            documents: Sequence[Document],
            top_k: int,
        ) -> list[tuple[str, float]]:
            del query
            scores = [(doc.id, 0.98 if doc.id == "doc:url-quote" else 0.10) for doc in documents]
            scores.sort(key=lambda item: (-item[1], item[0]))
            return scores[:top_k]

    with ActiveSnapshot(tmp_path / "dense" / "revisions" / m_dense.kb_revision) as snap:
        res_none_rr = HybridRetriever(embedder=emb_256, reranker=None).search(
            snap,
            SearchQuery(text="HTTP 503 quote path", profile="recall", top_k=5),
        )
        assert all(hit.rerank_score is None for hit in res_none_rr.hits)

        res_reranked = HybridRetriever(embedder=emb_256, reranker=BoostUrlReranker()).search(
            snap,
            SearchQuery(text="HTTP 503 quote path", profile="recall", top_k=5),
        )
        assert res_reranked.hits[0].document.id == "doc:url-quote"
        assert res_reranked.hits[0].rerank_score == pytest.approx(0.98)


def test_manifest_scoring_override_and_separate_rox_source(tmp_path: Path) -> None:
    rox_root = tmp_path / "rox_mount"
    local_root = tmp_path / "pod_local"
    embedder = HashingEmbedder(dimension=64)

    manifest = SnapshotBuilder(embedder=embedder).build(
        _sample_corpus(),
        rox_root,
        kb_id="rox-kb",
        metadata={"scoring": {"dense_floor": 0.10, "dense_ceiling": 0.50}},
    )
    source = LocalDirSnapshotSource(rox_root)
    with SnapshotManager(local_root, source=source) as manager:
        assert manager.status()["ready"] is True
        assert manager.status()["kb_revision"] == manifest.kb_revision

        with manager.acquire() as snap:
            assert snap is not None
            # Retriever with scoring=None picks up manifest metadata["scoring"] override.
            res_manifest = HybridRetriever(embedder=embedder).search(
                snap,
                SearchQuery(text="SQLITE_BUSY WAL timeout", profile="recall", top_k=1),
            )
            # Explicit scoring overrides manifest metadata.
            res_explicit = HybridRetriever(
                embedder=embedder,
                scoring=ScoringConfig(dense_floor=0.75, dense_ceiling=0.99),
            ).search(
                snap,
                SearchQuery(text="SQLITE_BUSY WAL timeout", profile="recall", top_k=1),
            )
            assert res_manifest.hits[0].dense_score > res_explicit.hits[0].dense_score


def test_large_allowed_doc_ids_batch_branch(tmp_path: Path) -> None:
    embedder = HashingEmbedder(dimension=32)
    manifest = SnapshotBuilder(embedder=embedder).build(
        _sample_corpus(),
        tmp_path,
        kb_id="batch-kb",
    )
    large_allowed = {f"synthetic:{i}" for i in range(600)} | {"doc:sqlite-busy", "doc:http-503"}
    with ActiveSnapshot(tmp_path / "revisions" / manifest.kb_revision) as snap:
        lex_hits = snap.search_lexical(
            "SQLITE_BUSY HTTP 503", limit=5, allowed_doc_ids=large_allowed
        )
        assert {doc_id for doc_id, _ in lex_hits} <= {"doc:sqlite-busy", "doc:http-503"}
        assert "doc:sqlite-busy" in {doc_id for doc_id, _ in lex_hits}

        dense_hits = snap.search_dense(
            embedder.embed_query("SQLITE_BUSY WAL"),
            limit=5,
            allowed_doc_ids=large_allowed,
        )
        assert {doc_id for doc_id, _ in dense_hits} == {"doc:sqlite-busy", "doc:http-503"}
        assert dense_hits[0][0] == "doc:sqlite-busy"


def test_active_snapshot_bounded_sqlite_pool_across_ephemeral_threads(tmp_path: Path) -> None:
    """#22.1: Short-lived worker threads must reuse pooled SQLite connections (zero FD leak)."""
    manifest = SnapshotBuilder(embedder=HashingEmbedder(dimension=32)).build(
        _sample_corpus(),
        tmp_path,
        kb_id="pool-kb",
    )
    snap = ActiveSnapshot(tmp_path / "revisions" / manifest.kb_revision, max_pool_size=8)
    try:
        # 50 sequential ephemeral threads (modeling AnyIO worker thread churn) must reuse 1 conn.
        for _ in range(50):
            err: list[BaseException] = []

            def worker() -> None:
                try:
                    doc = snap.get_document("doc:sqlite-busy")
                    assert doc is not None
                    assert len(snap.search_lexical("SQLITE_BUSY", limit=2)) >= 1
                except BaseException as exc:
                    err.append(exc)

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=3.0)
            assert err == []

        assert snap.open_connection_count <= 2

        # Concurrent burst of 20 threads must still stay bounded by max_pool_size=8 once drained.
        burst_errors: list[BaseException] = []

        def burst_worker() -> None:
            try:
                for _ in range(5):
                    snap.get_documents_summary(["doc:sqlite-busy", "doc:http-503"])
            except BaseException as exc:
                burst_errors.append(exc)

        threads = [threading.Thread(target=burst_worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        assert burst_errors == []
        assert snap.open_connection_count <= 8
    finally:
        snap.close()

    assert snap.open_connection_count == 0


def test_previous_pointer_same_day_time_order_and_rox_permissions(tmp_path: Path) -> None:
    """#22.7 + #23.3 + #23.4: PREVIOUS pointer, chronological sort, and 0644/0755 ROX perms."""
    builder = SnapshotBuilder(embedder=HashingEmbedder(dimension=32))
    docs = _sample_corpus()
    m1 = builder.build(
        docs[:3],
        tmp_path,
        kb_id="perm-kb",
        promote=True,
        created_at="2026-12-08T10:00:00Z",
    )
    m2 = builder.build(
        docs[:6],
        tmp_path,
        kb_id="perm-kb",
        promote=True,
        created_at="2026-12-08T14:00:00Z",
    )

    assert read_current_revision(tmp_path) == m2.kb_revision
    assert read_previous_revision(tmp_path) == m1.kb_revision
    # list_revisions_by_time MUST always order [m1, m2] chronologically regardless of hash order.
    assert list_revisions_by_time(tmp_path) == [m1.kb_revision, m2.kb_revision]

    # Verify cross-UID readable POSIX permissions (0644 on files, 0755 on dirs).
    assert (tmp_path / "revisions").stat().st_mode & 0o777 == 0o755
    assert (tmp_path / "CURRENT").stat().st_mode & 0o777 == 0o644
    assert (tmp_path / "PREVIOUS").stat().st_mode & 0o777 == 0o644
    for rev in (m1.kb_revision, m2.kb_revision):
        rev_dir = tmp_path / "revisions" / rev
        assert rev_dir.stat().st_mode & 0o777 == 0o755
        for fname in ("manifest.json", "kb.sqlite", "vectors.npy"):
            assert (rev_dir / fname).stat().st_mode & 0o777 == 0o644


def test_snapshot_manager_pruning_protects_active_previous_and_inflight(tmp_path: Path) -> None:
    """#22.6: Pruning removes stale revisions while NEVER deleting active, PREVIOUS, or pinned."""
    embedder = HashingEmbedder(dimension=32)
    builder = SnapshotBuilder(embedder=embedder)
    docs = _sample_corpus()

    m0 = builder.build(
        docs[:3],
        tmp_path,
        kb_id="prune-kb",
        promote=True,
        created_at="2026-12-08T01:00:00Z",
    )
    revs = [m0.kb_revision]

    manager = SnapshotManager(
        tmp_path,
        max_cached_revisions=2,
        prune_revisions=True,
    )
    try:
        # Pin rev0 in-flight while publishing & promoting rev1 -> rev2 -> rev3 sequentially.
        with manager.acquire() as pinned_v0:
            assert pinned_v0 is not None
            assert pinned_v0.manifest.kb_revision == revs[0]

            for idx in range(1, 4):
                m = builder.build(
                    docs[: 3 + idx],
                    tmp_path,
                    kb_id="prune-kb",
                    promote=True,
                    created_at=f"2026-12-08T0{idx + 1}:00:00Z",
                )
                revs.append(m.kb_revision)
                assert manager.reload() is True

            # rev0 is pinned (in _retired_entries), rev2 is PREVIOUS, rev3 is active.
            # rev1 is neither active, PREVIOUS, pinned, nor in newest 2 -> pruned!
            remaining_during = set(list_revisions(tmp_path))
            assert revs[0] in remaining_during
            assert revs[2] in remaining_during
            assert revs[3] in remaining_during
            assert revs[1] not in remaining_during

            # Pinned rev0 handle STILL serves queries cleanly!
            assert pinned_v0.get_document("doc:sqlite-busy") is not None

        # Once pinned rev0 exits acquire(), deferred pruning reaps rev0 too!
        remaining_after = set(list_revisions(tmp_path))
        assert remaining_after == {revs[2], revs[3]}
    finally:
        manager.close()


def test_sign_s3_request_no_double_percent_encoding() -> None:
    """#22.9: Pre-encoded %20 and %3A in S3 keys must NOT be double-encoded into %2520/%253A."""
    fixed_time = datetime(2026, 12, 8, 2, 30, 0, tzinfo=UTC)
    pre_encoded = sign_s3_request(
        method="GET",
        url="http://s3.local:8333/datasets/my%20prefix/kb%3Arev/CURRENT",
        access_key="AKIAKEY",
        secret_key="SECRETKEY",
        region="us-east-1",
        now=fixed_time,
    )
    raw_url = sign_s3_request(
        method="GET",
        url="http://s3.local:8333/datasets/my prefix/kb:rev/CURRENT",
        access_key="AKIAKEY",
        secret_key="SECRETKEY",
        region="us-east-1",
        now=fixed_time,
    )
    assert pre_encoded == raw_url

    # Independently verify canonical_uri used single-encoded %20 and %3A.
    import hmac as hmac_mod

    payload_hash = hashlib.sha256(b"").hexdigest()
    canonical_request = "\n".join(
        [
            "GET",
            "/datasets/my%20prefix/kb%3Arev/CURRENT",
            "",
            f"host:s3.local:8333\nx-amz-content-sha256:{payload_hash}\nx-amz-date:20261208T023000Z\n",
            "host;x-amz-content-sha256;x-amz-date",
            payload_hash,
        ]
    )
    sts = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            "20261208T023000Z",
            "20261208/us-east-1/s3/aws4_request",
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    k_date = hmac_mod.new(b"AWS4SECRETKEY", b"20261208", hashlib.sha256).digest()
    k_reg = hmac_mod.new(k_date, b"us-east-1", hashlib.sha256).digest()
    k_svc = hmac_mod.new(k_reg, b"s3", hashlib.sha256).digest()
    k_sign = hmac_mod.new(k_svc, b"aws4_request", hashlib.sha256).digest()
    expected_sig = hmac_mod.new(k_sign, sts.encode(), hashlib.sha256).hexdigest()
    assert pre_encoded["Authorization"].endswith(f"Signature={expected_sig}")


def test_batched_summary_omits_l2_detail_and_avoids_n_plus_1(tmp_path: Path) -> None:
    """#22.11: HybridRetriever.search uses get_documents_summary and omits L2 detail_payload."""
    embedder = HashingEmbedder(dimension=64)
    manifest = SnapshotBuilder(embedder=embedder).build(
        _sample_corpus(),
        tmp_path,
        kb_id="l1-only-kb",
    )
    with ActiveSnapshot(tmp_path / "revisions" / manifest.kb_revision) as snap:
        # Direct summary fetch omits detail_payload while full get_document preserves it.
        summaries = snap.get_documents_summary(["doc:sqlite-busy", "doc:k8s-oom", "doc:missing"])
        assert set(summaries) == {"doc:sqlite-busy", "doc:k8s-oom"}
        assert summaries["doc:sqlite-busy"].detail_payload == {}
        assert summaries["doc:sqlite-busy"].summary_fields["symptom"]
        full_doc = snap.get_document("doc:sqlite-busy")
        assert full_doc is not None
        assert full_doc.detail_payload["steps"][0] == "PRAGMA journal_mode=WAL"

        # Wrap snapshot to prove HybridRetriever.search NEVER calls get_document().
        class SpySnapshot:
            def __init__(self, inner: ActiveSnapshot) -> None:
                self._inner = inner
                self.summary_calls = 0
                self.full_calls = 0

            @property
            def manifest(self):
                return self._inner.manifest

            def get_document(self, doc_id: str) -> Document | None:
                self.full_calls += 1
                return self._inner.get_document(doc_id)

            def get_documents_summary(self, doc_ids: Sequence[str]) -> dict[str, Document]:
                self.summary_calls += 1
                return self._inner.get_documents_summary(doc_ids)

            def iter_documents(self):
                return self._inner.iter_documents()

            def filter_doc_ids(self, kinds=(), facets=None):
                return self._inner.filter_doc_ids(kinds=kinds, facets=facets)

            def search_lexical(self, query_text, limit, allowed_doc_ids=None):
                return self._inner.search_lexical(query_text, limit, allowed_doc_ids)

            def search_dense(self, query_vector, limit, allowed_doc_ids=None):
                return self._inner.search_dense(query_vector, limit, allowed_doc_ids)

            def close(self) -> None:
                self._inner.close()

        spy = SpySnapshot(snap)
        res = HybridRetriever(embedder=embedder).search(
            spy,
            SearchQuery(text="SQLITE_BUSY WAL timeout", profile="recall", top_k=3),
        )
        assert spy.summary_calls == 1
        assert spy.full_calls == 0
        assert len(res.hits) >= 1
        assert all(hit.document.detail_payload == {} for hit in res.hits)


def test_embedder_model_id_mismatch_and_model_scoring_presets(tmp_path: Path) -> None:
    """#22.2 + #23.5: Same-dim model_id mismatch degrades safely; model scoring presets persist."""
    assert DEFAULT_DENSE_FLOOR == pytest.approx(0.42)
    assert DEFAULT_DENSE_CEILING == pytest.approx(0.86)

    bge_cfg = default_scoring_for_model("BAAI/bge-small-zh-v1.5")
    assert bge_cfg.dense_floor == pytest.approx(0.50)
    assert bge_cfg.dense_ceiling == pytest.approx(0.88)

    minilm_cfg = default_scoring_for_model(
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    )
    assert minilm_cfg.dense_floor == pytest.approx(0.42)
    assert minilm_cfg.dense_ceiling == pytest.approx(0.86)

    # Build with BGE-named embedder -> manifest records BGE scoring preset automatically.
    bge_like = HashingEmbedder(dimension=64, model_id="BAAI/bge-small-zh-v1.5")
    manifest = SnapshotBuilder(embedder=bge_like).build(
        _sample_corpus(),
        tmp_path,
        kb_id="model-check-kb",
    )
    assert manifest.metadata["scoring"]["dense_floor"] == pytest.approx(0.50)
    assert manifest.metadata["scoring"]["dense_ceiling"] == pytest.approx(0.88)

    # Same dimension (64) but DIFFERENT model_id MUST be flagged incompatible and fall back!
    wrong_model_same_dim = HashingEmbedder(dimension=64, model_id="other/model-64")
    with ActiveSnapshot(tmp_path / "revisions" / manifest.kb_revision) as snap:
        ok_ret = HybridRetriever(embedder=bge_like)
        assert ok_ret.is_embedder_compatible(snap) == (True, None)

        bad_ret = HybridRetriever(embedder=wrong_model_same_dim)
        compatible, reason = bad_ret.is_embedder_compatible(snap)
        assert compatible is False
        assert reason is not None
        assert "mismatches snapshot embedding_model" in reason

        res = bad_ret.search(
            snap,
            SearchQuery(text="SQLITE_BUSY WAL timeout", profile="recall", top_k=3),
        )
        assert res.hits[0].document.id == "doc:sqlite-busy"
        assert res.hits[0].dense_score == 0.0


def test_active_snapshot_summary_and_terms_cache_bounded_and_cleared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#37: ActiveSnapshot caches L1 summaries & term sets with bounded LRU and clears on close."""
    docs = _sample_corpus()
    embedder = HashingEmbedder(dimension=64)
    manifest = SnapshotBuilder(embedder=embedder).build(docs, tmp_path, kb_id="cache-kb")
    rev_dir = tmp_path / "revisions" / manifest.kb_revision

    with ActiveSnapshot(rev_dir, max_summary_cache=3) as snap:
        ids = [d.id for d in docs]
        # Verify get_document_terms matches tokenize_for_index exactly.
        terms_subset = snap.get_document_terms(ids[:2])
        for doc in docs[:2]:
            expected = frozenset(tokenize_for_index(doc.indexable_text()).split())
            assert terms_subset[doc.id] == expected
        assert snap.cached_summary_count == 2

        # Fetching more docs than max_summary_cache=3 keeps cache strictly bounded at 3.
        all_summaries = snap.get_documents_summary(ids)
        assert len(all_summaries) == len(docs)
        assert snap.cached_summary_count == 3

        # Verify HybridRetriever calls tokenize_for_query only ONCE per search and reuses cache.
        import knowflow_kb.core.retriever as retriever_mod
        import knowflow_kb.core.snapshot as snapshot_mod

        query_tok_calls = 0
        index_tok_calls = 0
        orig_query_tok = retriever_mod.tokenize_for_query
        orig_index_tok = snapshot_mod.tokenize_for_index

        def counting_query_tok(text: str, max_terms: int = 32) -> list[str]:
            nonlocal query_tok_calls
            query_tok_calls += 1
            return orig_query_tok(text, max_terms=max_terms)

        def counting_index_tok(text: str) -> str:
            nonlocal index_tok_calls
            index_tok_calls += 1
            return orig_index_tok(text)

        monkeypatch.setattr(retriever_mod, "tokenize_for_query", counting_query_tok)
        monkeypatch.setattr(snapshot_mod, "tokenize_for_query", counting_query_tok)
        monkeypatch.setattr(snapshot_mod, "tokenize_for_index", counting_index_tok)
        monkeypatch.setattr(retriever_mod, "tokenize_for_index", counting_index_tok)

    # Full-capacity cache: first search warms cache, second identical search does ZERO re-tokenizing
    # of documents and calls tokenize_for_query exactly ONCE!
    snap_full = ActiveSnapshot(rev_dir, max_summary_cache=64)
    try:
        ret = HybridRetriever(embedder=embedder)
        q = SearchQuery(text="SQLITE_BUSY WAL timeout", profile="recall", top_k=3)

        r1 = ret.search(snap_full, q)
        assert len(r1.hits) >= 1
        assert query_tok_calls == 1
        assert index_tok_calls > 0

        query_tok_calls = 0
        index_tok_calls = 0
        r2 = ret.search(snap_full, q)
        assert [h.document.id for h in r2.hits] == [h.document.id for h in r1.hits]
        assert query_tok_calls == 1
        assert index_tok_calls == 0
    finally:
        snap_full.close()

    assert snap_full.cached_summary_count == 0
