"""Unit and integration tests for KnowFlow Headless KB server, adapter, and CLI."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from knowflow_kb import cli
from knowflow_kb.adapters.dify import (
    DifyAdapter,
    build_search_payload,
    create_adapter,
)
from knowflow_kb.core.models import (
    PROFILE_PRECISION,
    PROFILE_RECALL,
    SCHEMA_VERSION,
    Document,
    SearchHit,
    SearchQuery,
    SearchResult,
    SnapshotManifest,
)
from knowflow_kb.core.protocols import (
    RetrieverProtocol,
    RouteAdapter,
    SnapshotHandle,
    SnapshotManagerProtocol,
)
from knowflow_kb.server import (
    BearerAuthDependency,
    ServerSettings,
    create_app,
    load_adapters,
    resolve_secret,
)


class FakeSnapshotHandle:
    """In-memory ``SnapshotHandle`` for deterministic HTTP layer tests."""

    def __init__(self, manifest: SnapshotManifest, documents: Sequence[Document]) -> None:
        self._manifest = manifest
        self._docs = {doc.id: doc for doc in documents}
        self.closed = False

    @property
    def manifest(self) -> SnapshotManifest:
        return self._manifest

    def get_document(self, doc_id: str) -> Document | None:
        return self._docs.get(doc_id)

    def get_documents_summary(self, doc_ids: Sequence[str]) -> dict[str, Document]:
        out: dict[str, Document] = {}
        for doc_id in doc_ids:
            doc = self._docs.get(doc_id)
            if doc is not None:
                out[doc_id] = Document(
                    id=doc.id,
                    title=doc.title,
                    kind=doc.kind,
                    tags=doc.tags,
                    facets=doc.facets,
                    summary_fields=doc.summary_fields,
                    detail_payload={},
                    metadata=doc.metadata,
                )
        return out

    def iter_documents(self) -> Iterator[Document]:
        yield from self._docs.values()

    def filter_doc_ids(
        self,
        kinds: Sequence[str] = (),
        facets: Mapping[str, Sequence[str]] | None = None,
    ) -> set[str] | None:
        if not kinds and not facets:
            return None
        matched: set[str] = set()
        for doc in self._docs.values():
            if kinds and doc.kind not in kinds:
                continue
            if facets:
                ok = True
                for key, allowed in facets.items():
                    doc_vals = set(doc.facets.get(key, ()))
                    if not doc_vals.intersection(allowed):
                        ok = False
                        break
                if not ok:
                    continue
            matched.add(doc.id)
        return matched

    def search_lexical(
        self,
        query_text: str,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        del query_text, limit, allowed_doc_ids
        return ()

    def search_dense(
        self,
        query_vector: np.ndarray,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        del query_vector, limit, allowed_doc_ids
        return ()

    def close(self) -> None:
        self.closed = True


class FakeSnapshotManager:
    """In-memory ``SnapshotManagerProtocol`` tracking lifecycle and reload calls."""

    def __init__(self, active: SnapshotHandle | None = None, reload_result: bool = True) -> None:
        self._active = active
        self.reload_result = reload_result
        self.watcher_started = 0
        self.watcher_stopped = 0
        self.closed = 0
        self.reload_calls = 0
        self.acquire_calls = 0

    def current(self) -> SnapshotHandle | None:
        return self._active

    @contextmanager
    def acquire(self) -> Iterator[SnapshotHandle | None]:
        self.acquire_calls += 1
        yield self._active

    def reload(self) -> bool:
        self.reload_calls += 1
        return self.reload_result

    def status(self) -> Mapping[str, Any]:
        if self._active is None:
            return {"ready": False, "kb_id": "", "kb_revision": "", "entry_count": 0}
        manifest = self._active.manifest
        return {
            "ready": True,
            "kb_id": manifest.kb_id,
            "kb_revision": manifest.kb_revision,
            "entry_count": manifest.entry_count,
        }

    def start_watcher(self) -> None:
        self.watcher_started += 1

    def stop_watcher(self) -> None:
        self.watcher_stopped += 1

    def close(self) -> None:
        self.closed += 1


class RecordingRetriever:
    """In-memory ``RetrieverProtocol`` recording queries and optional compatibility status."""

    def __init__(
        self,
        scripted_hits: Sequence[SearchHit] = (),
        *,
        compatible: tuple[bool, str | None] = (True, None),
    ) -> None:
        self.scripted_hits = list(scripted_hits)
        self.queries: list[SearchQuery] = []
        self._compatible = compatible

    def is_embedder_compatible(self, snapshot: SnapshotHandle) -> tuple[bool, str | None]:
        del snapshot
        return self._compatible

    def search(self, snapshot: SnapshotHandle, query: SearchQuery) -> SearchResult:
        self.queries.append(query)
        allowed = snapshot.filter_doc_ids(query.kinds, query.facets)
        hits = [hit for hit in self.scripted_hits if allowed is None or hit.document.id in allowed]
        return SearchResult(
            kb_id=snapshot.manifest.kb_id,
            kb_revision=snapshot.manifest.kb_revision,
            hits=tuple(hits),
        )


class FakeLifecycleComponent:
    """Stub embedder/reranker recording ``warmup()`` and ``close()`` calls."""

    def __init__(self, *, fail_warmup: bool = False) -> None:
        self.fail_warmup = fail_warmup
        self.warmed = 0
        self.closed = 0

    def warmup(self) -> None:
        self.warmed += 1
        if self.fail_warmup:
            raise RuntimeError("missing local ONNX weights")

    def close(self) -> None:
        self.closed += 1


def _sample_manifest(entry_count: int = 2) -> SnapshotManifest:
    return SnapshotManifest(
        kb_id="kb-test",
        kb_revision="rev-20261208-0123456789ab",
        schema_version=SCHEMA_VERSION,
        created_at="2026-12-08T00:00:00Z",
        entry_count=entry_count,
        embedding_model="hashing-256",
        embedding_dim=256,
        checksums={"kb.sqlite": "abc", "vectors.npy": "def"},
    )


def _sample_documents() -> list[Document]:
    doc_primary = Document(
        id="kb:ep-089",
        title="SQLite lock convoy behind retry tuning",
        kind="walkthrough",
        tags=("sqlite", "concurrency"),
        facets={"domains": ("database", "systems")},
        summary_fields={
            "situation_trigger": "Intermittent SQLITE_BUSY timeouts under concurrent workers.",
            "decision_boundary": "Intervene if retries are raised before checking write txn scope.",
            "core_shift": "Move network I/O outside the write transaction before tuning timeouts.",
        },
        detail_payload={
            "trap_setup": "Worker opens BEGIN IMMEDIATE and awaits an HTTP call before commit.",
            "contrastive_trace": (
                "Bump timeout (fails) -> inspect BEGIN scope -> split I/O -> pass."
            ),
            "role_notes": {
                "reviewer_a": "Point to transaction scope rather than dictating a full diff.",
                "reviewer_b": "Penalize blind timeout increase; reward isolating I/O first.",
                "default": "General guidance: inspect write transaction scope before retries.",
            },
        },
    )
    doc_minimal = Document(
        id="kb:ep-090",
        title="Minimal document without optional fields",
        kind="reference",
        facets={},
        summary_fields={},
        detail_payload={},
    )
    return [doc_primary, doc_minimal]


def test_fake_implementations_satisfy_core_protocols() -> None:
    docs = _sample_documents()
    handle = FakeSnapshotHandle(_sample_manifest(len(docs)), docs)
    manager = FakeSnapshotManager(handle)
    retriever = RecordingRetriever()
    adapter = create_adapter()

    assert isinstance(handle, SnapshotHandle)
    assert isinstance(manager, SnapshotManagerProtocol)
    assert isinstance(retriever, RetrieverProtocol)
    assert isinstance(adapter, RouteAdapter)


def test_healthz_and_readyz_empty_vs_loaded() -> None:
    empty_manager = FakeSnapshotManager(active=None)
    app_empty = create_app(empty_manager, RecordingRetriever(), start_watcher=False)

    with TestClient(app_empty) as client:
        h = client.get("/healthz")
        r = client.get("/readyz")

    assert h.status_code == 200
    assert h.json() == {
        "status": "ok",
        "kb_id": "",
        "kb_revision": "",
        "entry_count": 0,
        "ready": False,
    }
    assert r.status_code == 503
    assert r.json() == {
        "status": "not_ready",
        "kb_id": "",
        "kb_revision": "",
        "entry_count": 0,
        "ready": False,
        "embedder_ready": True,
        "embedder_compatible": True,
    }

    docs = _sample_documents()
    loaded_manager = FakeSnapshotManager(FakeSnapshotHandle(_sample_manifest(len(docs)), docs))
    app_ready = create_app(loaded_manager, RecordingRetriever(), start_watcher=False)

    with TestClient(app_ready) as client:
        h2 = client.get("/healthz")
        r2 = client.get("/readyz")

    assert h2.status_code == 200
    assert h2.json() == {
        "status": "ok",
        "kb_id": "kb-test",
        "kb_revision": "rev-20261208-0123456789ab",
        "entry_count": 2,
        "ready": True,
    }
    assert r2.status_code == 200
    assert r2.json() == {
        "status": "ready",
        "kb_id": "kb-test",
        "kb_revision": "rev-20261208-0123456789ab",
        "entry_count": 2,
        "ready": True,
        "embedder_ready": True,
        "embedder_compatible": True,
    }


def test_warmup_gating_compatibility_warning_and_lifespan_close() -> None:
    docs = _sample_documents()
    handle = FakeSnapshotHandle(_sample_manifest(len(docs)), docs)

    # 1. Warmup failure keeps /healthz=200 but forces /readyz=503 with error details.
    bad_embedder = FakeLifecycleComponent(fail_warmup=True)
    reranker = FakeLifecycleComponent()
    mgr_fail = FakeSnapshotManager(handle)
    app_fail = create_app(
        mgr_fail,
        RecordingRetriever(),
        embedder=bad_embedder,
        reranker=reranker,
        start_watcher=True,
    )
    with TestClient(app_fail) as client:
        assert bad_embedder.warmed == 1
        health = client.get("/healthz")
        ready = client.get("/readyz")
        assert health.status_code == 200
        assert health.json()["ready"] is False
        assert ready.status_code == 503
        body = ready.json()
        assert body["ready"] is False
        assert body["embedder_ready"] is False
        assert "missing local ONNX weights" in body["embedder_error"]
    assert bad_embedder.closed == 1
    assert reranker.closed == 1

    # 2. Successful warmup + embedder/manifest compatibility warning surfaced in /readyz.
    good_embedder = FakeLifecycleComponent()
    good_reranker = FakeLifecycleComponent()
    mismatch_retriever = RecordingRetriever(
        compatible=(False, "Embedder model mismatch: runtime='m-a' vs manifest='m-b'")
    )
    app_warn = create_app(
        FakeSnapshotManager(handle),
        mismatch_retriever,
        embedder=good_embedder,
        reranker=good_reranker,
        start_watcher=True,
    )
    with TestClient(app_warn) as client:
        assert good_embedder.warmed == 1
        assert good_reranker.warmed == 1
        ready = client.get("/readyz")
        assert ready.status_code == 200
        payload = ready.json()
        assert payload["embedder_ready"] is True
        assert payload["embedder_compatible"] is False
        assert "model mismatch" in payload["embedder_warning"].lower()
    assert good_embedder.closed == 1
    assert good_reranker.closed == 1


def test_resolve_secret_direct_and_file_conventions(tmp_path: Path) -> None:
    assert resolve_secret("MY_TOKEN", env={}) is None
    assert resolve_secret("MY_TOKEN", env={"MY_TOKEN": "  direct-secret \n"}) == "direct-secret"

    secret_file = tmp_path / "api-token"
    secret_file.write_text("  file-secret-value\n", encoding="utf-8")

    env_with_both = {"MY_TOKEN": "direct-secret", "MY_TOKEN_FILE": str(secret_file)}
    assert resolve_secret("MY_TOKEN", env=env_with_both) == "file-secret-value"
    assert resolve_secret("MY_TOKEN", "MY_TOKEN_FILE", env=env_with_both) == "file-secret-value"

    empty_file = tmp_path / "empty-token"
    empty_file.write_text("   \n", encoding="utf-8")
    resolved_empty = resolve_secret(
        "MY_TOKEN", "MY_TOKEN_FILE", env={"MY_TOKEN_FILE": str(empty_file)}
    )
    assert resolved_empty is None

    with pytest.raises(FileNotFoundError):
        resolve_secret(
            "MY_TOKEN",
            "MY_TOKEN_FILE",
            env={"MY_TOKEN_FILE": str(tmp_path / "does-not-exist")},
        )


def test_bearer_auth_disabled_vs_enabled_and_probes_always_open() -> None:
    docs = _sample_documents()
    handle = FakeSnapshotHandle(_sample_manifest(len(docs)), docs)
    manager = FakeSnapshotManager(handle)
    retriever = RecordingRetriever([SearchHit(document=docs[0], score=0.85)])

    open_app = create_app(manager, retriever, auth_token=None, start_watcher=False)
    for missing in (None, "", "   "):
        with pytest.raises(ValueError, match="non-empty Bearer token"):
            create_app(
                manager,
                retriever,
                auth_token=missing,
                adapters=[create_adapter()],
                start_watcher=False,
            )
    assert not BearerAuthDependency("   ").enabled
    with TestClient(open_app) as client:
        assert client.post("/v1/documents/search", json={"query": "sqlite"}).status_code == 200
        assert client.get("/v1/documents/kb:ep-089").status_code == 200
        assert client.post("/retrieval", json=_body()).status_code == 404

    protected_app = create_app(
        manager,
        retriever,
        auth_token="top-secret-token",
        adapters=load_adapters(["knowflow_kb.adapters.dify"]),
        start_watcher=False,
    )
    with TestClient(protected_app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200

        for method, url, kwargs in (
            ("POST", "/v1/documents/search", {"json": {"query": "sqlite"}}),
            ("GET", "/v1/documents/kb:ep-089", {}),
            ("POST", "/retrieval", {"json": _body()}),
        ):
            r_missing = client.request(method, url, **kwargs)
            assert r_missing.status_code == 401
            assert "Bearer" in r_missing.headers.get("www-authenticate", "")
            assert (
                client.request(
                    method, url, headers={"Authorization": "Basic abc"}, **kwargs
                ).status_code
                == 401
            )
            assert (
                client.request(
                    method, url, headers={"Authorization": "Bearer wrong-token"}, **kwargs
                ).status_code
                == 401
            )
            assert (
                client.request(
                    method, url, headers={"Authorization": "Bearer top-secret-token"}, **kwargs
                ).status_code
                == 200
            )
            assert (
                client.request(
                    method, url, headers={"Authorization": "bearer top-secret-token"}, **kwargs
                ).status_code
                == 200
            )

    dep = BearerAuthDependency("top-secret-token")
    with pytest.raises(HTTPException) as exc_info:
        dep("Bearer wrong-\u4e2d\u6587")
    assert exc_info.value.status_code == 401


def test_admin_reload_authorization_and_lifespan_hooks() -> None:
    docs = _sample_documents()
    handle = FakeSnapshotHandle(_sample_manifest(len(docs)), docs)

    mgr_disabled = FakeSnapshotManager(handle)
    app_disabled = create_app(mgr_disabled, RecordingRetriever(), start_watcher=False)
    with TestClient(app_disabled) as client:
        assert client.post("/v1/admin/reload").status_code == 403
        assert mgr_disabled.reload_calls == 0

    mgr_token = FakeSnapshotManager(handle, reload_result=True)
    app_token = create_app(
        mgr_token,
        RecordingRetriever(),
        admin_token="admin-secret",
        start_watcher=True,
    )
    with TestClient(app_token) as client:
        assert mgr_token.watcher_started == 1
        assert client.post("/v1/admin/reload").status_code == 401
        assert (
            client.post("/v1/admin/reload", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )
        ok = client.post("/v1/admin/reload", headers={"Authorization": "Bearer admin-secret"})
        assert ok.status_code == 200
        assert ok.json()["reloaded"] is True
        assert mgr_token.reload_calls == 1
    assert mgr_token.watcher_stopped == 1
    assert mgr_token.closed == 1

    mgr_local = FakeSnapshotManager(handle, reload_result=False)
    app_local = create_app(
        mgr_local,
        RecordingRetriever(),
        start_watcher=False,
        enable_admin_reload=True,
    )
    with TestClient(app_local) as client:
        resp = client.post("/v1/admin/reload")
        assert resp.status_code == 200
        assert resp.json()["reloaded"] is False
    assert mgr_local.watcher_started == 0
    assert mgr_local.closed == 0


def test_generic_documents_search_omits_detail_by_default_and_supports_opt_in() -> None:
    docs = _sample_documents()
    handle = FakeSnapshotHandle(_sample_manifest(len(docs)), docs)
    manager = FakeSnapshotManager(handle)
    # Simulate L1-only hit returned by HybridRetriever (empty detail_payload).
    summary_doc = handle.get_documents_summary(["kb:ep-089"])["kb:ep-089"]
    retriever = RecordingRetriever(
        [
            SearchHit(document=summary_doc, score=1.25, lexical_score=0.9, dense_score=0.8),
            SearchHit(document=docs[1], score=0.40, lexical_score=0.4, dense_score=0.3),
        ]
    )
    app = create_app(manager, retriever, start_watcher=False)

    with TestClient(app) as client:
        res = client.post(
            "/v1/documents/search",
            json={
                "query": "sqlite busy",
                "profile": "precision",
                "kinds": ["walkthrough"],
                "facets": {"domains": ["database"]},
                "top_k": 5,
                "min_score": 0.5,
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["kb_id"] == "kb-test"
        assert len(body["hits"]) == 1
        assert body["hits"][0]["document"]["id"] == "kb:ep-089"
        assert body["hits"][0]["score"] == 1.0
        assert "detail_payload" not in body["hits"][0]["document"]

        res_detail = client.post(
            "/v1/documents/search",
            json={
                "query": "sqlite busy",
                "profile": "recall",
                "top_k": 1,
                "min_score": 0.0,
                "include_detail": True,
            },
        )
        assert res_detail.status_code == 200
        doc_with_detail = res_detail.json()["hits"][0]["document"]
        assert doc_with_detail["detail_payload"]["trap_setup"].startswith("Worker opens")

        blank = client.post("/v1/documents/search", json={"query": "   "})
        assert blank.status_code == 200
        assert blank.json()["hits"] == []

        fetched_raw = client.get("/v1/documents/kb:ep-089")
        fetched_enc = client.get("/v1/documents/kb%3Aep-089")
        missed = client.get("/v1/documents/kb:missing")

        assert fetched_raw.status_code == 200
        assert fetched_raw.json()["document"]["id"] == "kb:ep-089"
        assert fetched_enc.status_code == 200
        assert fetched_enc.json()["document"]["id"] == "kb:ep-089"
        assert missed.status_code == 200
        assert missed.json() == {
            "kb_id": "kb-test",
            "kb_revision": "rev-20261208-0123456789ab",
            "document": None,
        }


def test_dynamic_adapter_loading_and_validation() -> None:
    loaded = load_adapters(["knowflow_kb.adapters.dify", "  "])
    assert len(loaded) == 1
    assert isinstance(loaded[0], DifyAdapter)
    assert loaded[0].name == "dify"

    explicit = load_adapters(["knowflow_kb.adapters.dify:create_adapter"])
    assert len(explicit) == 1
    assert explicit[0].name == "dify"

    with pytest.raises(ValueError, match="Duplicate route adapter name"):
        load_adapters(
            [
                "knowflow_kb.adapters.dify",
                "knowflow_kb.adapters.dify:create_adapter",
            ]
        )

    with pytest.raises(AttributeError):
        load_adapters(["knowflow_kb.core.models"])

    with pytest.raises(TypeError):
        load_adapters(["knowflow_kb.core.models:SCHEMA_VERSION"])


def _body(
    kb_id: str = "kb-test",
    query: str = "lock",
    threshold: float = 0.0,
    top_k: int = 3,
    **filters: list[str],
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "knowledge_id": kb_id,
        "query": query,
        "retrieval_setting": {"top_k": top_k, "score_threshold": threshold},
    }
    if filters:
        request["metadata_condition"] = {
            "logical_operator": "and",
            "conditions": [
                {"name": name, "comparison_operator": "in", "value": values}
                for name, values in filters.items()
            ],
        }
    return request


def _dify_client(manager: FakeSnapshotManager, retriever: RecordingRetriever) -> TestClient:
    app = create_app(
        manager,
        retriever,
        auth_token="test-key",
        adapters=load_adapters(["knowflow_kb.adapters.dify"]),
        start_watcher=False,
    )
    return TestClient(app, headers={"Authorization": "Bearer test-key"})


def test_retrieval_contract_includes_public_content_under_one_lease() -> None:
    docs = _sample_documents()
    docs.append(
        Document(
            id="kb:ep-091",
            title="Non-canonical singular facet key",
            kind="walkthrough",
            facets={"domain": ("database",)},
            summary_fields={"excerpt": "Safe generic excerpt"},
            detail_payload={"trap_setup": "/private/path", "role_notes": {"*": "private"}},
            metadata={"source": "/private/path", "internal": "private"},
        )
    )
    handle = FakeSnapshotHandle(_sample_manifest(len(docs)), docs)
    manager = FakeSnapshotManager(handle)
    # Emulate the production retriever, which omits all details in its results.
    summaries = handle.get_documents_summary([doc.id for doc in docs])
    retriever = RecordingRetriever(
        [
            SearchHit(document=summaries[docs[index].id], score=score)
            for index, score in [(0, 0.84), (1, 1.4), (2, 0.60), (0, 0.40), (1, math.nan)]
        ]
    )
    with _dify_client(manager, retriever) as client:
        before = manager.acquire_calls
        cue = client.post("/retrieval", json=_body(threshold=0.55, top_k=8)).raise_for_status()
        assert manager.acquire_calls == before + 1
        assert retriever.queries[-1].profile == PROFILE_PRECISION
        assert retriever.queries[-1].facets == {}
        assert retriever.queries[-1].min_score == 0.55
        assert retriever.queries[-1].top_k == 8
        assert set(cue.json()) == {"records"}
        records = cue.json()["records"]
        assert [hit["score"] for hit in records] == [0.84, 1.0, 0.60]
        assert records[0] == {
            "title": docs[0].title,
            "score": 0.84,
            "content": docs[0].detail_payload["contrastive_trace"],
            "metadata": {
                "document_id": docs[0].id,
                "revision": handle.manifest.kb_revision,
                "source": "",
                "kind": docs[0].kind,
                "domains": ["database", "systems"],
            },
        }
        assert records[1]["content"] == docs[1].title
        assert records[2]["content"] == "Safe generic excerpt"
        assert records[2]["metadata"]["domains"] == []
        assert records[2]["metadata"]["source"] == ""
        for private in ("private", "role_notes", "reviewer_a", "General guidance", "Worker opens"):
            assert private not in cue.text

        body = _body(kind=["walkthrough"], domains=["database"], top_k=5)
        hits = client.post("/retrieval", json=body).raise_for_status().json()["records"]
        assert [hit["score"] for hit in hits] == [0.84, 0.40]
        assert retriever.queries[-1].profile == PROFILE_RECALL
        assert retriever.queries[-1].facets == {"domains": ("database",)}
        assert retriever.queries[-1].kinds == ("walkthrough",)
        assert all(hit["metadata"]["document_id"] == docs[0].id for hit in hits)
        one = client.post("/retrieval", json=_body(top_k=1)).raise_for_status().json()
        assert one["records"] == records[:1]
        for missing in (_body(domains=["other"]), _body(query="  ")):
            assert client.post("/retrieval", json=missing).json() == {"records": []}
        assert client.get("/retrieval").status_code == 405
        assert client.get("/retrieval/" + docs[0].id).status_code == 404
        assert [p for p in client.app.openapi()["paths"] if p.startswith("/retrieval")] == [
            "/retrieval"
        ]


def test_retrieval_rejects_wrong_collection_and_invalid_requests_before_search() -> None:
    manager = FakeSnapshotManager(FakeSnapshotHandle(_sample_manifest(), _sample_documents()))
    retriever = RecordingRetriever()
    with _dify_client(manager, retriever) as client:
        wrong = client.post("/retrieval", json=_body(kb_id="another"))
        assert wrong.status_code == 404
        assert "kb-test" not in wrong.text
        valid = _body(kind=["guide"])["metadata_condition"]
        condition = valid["conditions"][0]
        for broken in (
            {},
            {"logical_operator": "or"},
            {**valid, "logical_operator": "or"},
            {**valid, "conditions": []},
            {**valid, "conditions": [condition, condition]},
            {**valid, "conditions": [{**condition, "name": ["kind"]}]},
            {**valid, "conditions": [{**condition, "name": "domain"}]},
            {**valid, "conditions": [{**condition, "comparison_operator": "contains"}]},
            *(
                {**valid, "conditions": [{**condition, "value": value}]}
                for value in ([], [""], [" "], [1], "guide", [None])
            ),
        ):
            bad = {**_body(), "metadata_condition": broken}
            assert client.post("/retrieval", json=bad).status_code == 422
        for bad in (
            {},
            {"query": "hello"},
            {**_body(), "role": "reader"},
            {**_body(), "domains": ["unknown"]},
            {**_body(), "knowledge_id": ""},
            {**_body(), "retrieval_setting": {"top_k": 3}},
            *(_body(top_k=k) for k in (0, 9, True, "2", 1.5)),
            *(_body(threshold=t) for t in (-0.1, 1.1, False, "0.1")),
        ):
            assert client.post("/retrieval", json=bad).status_code == 422
        assert retriever.queries == []


def test_retrieval_unavailable_or_inconsistent_snapshot() -> None:
    docs = _sample_documents()
    missing_doc = FakeSnapshotHandle(_sample_manifest(), docs[1:])
    retriever = RecordingRetriever([SearchHit(document=docs[0], score=0.9)])
    for handle in (None, missing_doc):
        with _dify_client(FakeSnapshotManager(handle), retriever) as client:
            assert client.post("/retrieval", json=_body()).status_code == 503


def test_retrieval_rechecks_inconsistent_backend_results() -> None:
    docs = _sample_documents()
    handle = FakeSnapshotHandle(_sample_manifest(), docs)
    manager = FakeSnapshotManager(handle)

    class UnfilteredRetriever(RecordingRetriever):
        def search(self, snapshot: SnapshotHandle, query: SearchQuery) -> SearchResult:
            return SearchResult(
                kb_id=snapshot.manifest.kb_id,
                kb_revision="wrong" if query.text == "stale" else snapshot.manifest.kb_revision,
                hits=tuple(SearchHit(document=d, score=0.9) for d in docs),
            )

    with _dify_client(manager, UnfilteredRetriever()) as client:
        for body in (_body(kind=["unauthorized"]), _body(domains=["other"])):
            assert client.post("/retrieval", json=body).json() == {"records": []}
        response = client.post("/retrieval", json=_body(query="stale"))
        assert response.status_code == 503
        assert all(doc.id not in response.text for doc in docs)


def test_retrieval_blank_secret_file_prevents_startup(tmp_path: Path) -> None:
    from knowflow_kb.server import create_app_from_settings

    api_token_file = tmp_path / "api-token"
    api_token_file.write_text("   \n")
    settings = ServerSettings.from_env(
        {
            "KNOWFLOW_KB_SNAPSHOT_ROOT": str(tmp_path),
            "KNOWFLOW_KB_API_TOKEN_FILE": str(api_token_file),
            "KNOWFLOW_KB_API_TOKEN": "ignored",
            "KNOWFLOW_KB_ADAPTERS": "knowflow_kb.adapters.dify",
            "KNOWFLOW_KB_EMBEDDER": "none",
        }
    )
    with pytest.raises(ValueError, match="non-empty Bearer token"):
        create_app_from_settings(settings)


def test_retrieval_stays_pinned_during_reload() -> None:
    from dataclasses import replace

    doc = _sample_documents()[0]
    first = FakeSnapshotHandle(_sample_manifest(1), [doc])
    next_doc = replace(doc, detail_payload={"content": "New content"})
    second = FakeSnapshotHandle(replace(first.manifest, kb_revision="rev-next"), [next_doc])
    manager = FakeSnapshotManager(first)

    class SwappingRetriever(RecordingRetriever):
        def search(self, snapshot: SnapshotHandle, query: SearchQuery) -> SearchResult:
            manager._active = second
            return super().search(snapshot, query)

    retriever = SwappingRetriever([SearchHit(document=doc, score=0.9)])
    with _dify_client(manager, retriever) as client:

        def hit() -> dict:
            return client.post("/retrieval", json=_body()).raise_for_status().json()["records"][0]

        old = hit()
        assert old["metadata"]["revision"] == first.manifest.kb_revision
        assert old["content"] == doc.detail_payload["contrastive_trace"]
        new = hit()
        assert new["metadata"]["revision"] == "rev-next"
        assert new["content"] == "New content"


def test_retrieval_payload_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KNOWFLOW_KB_ID", raising=False)
    with pytest.raises(ValueError, match="KNOWFLOW_KB_ID"):
        build_search_payload({"query": "probe"})
    monkeypatch.setenv("KNOWFLOW_KB_ID", "kb-test")
    with pytest.raises(ValueError, match="filter"):
        build_search_payload({"query": "probe", "facets": {"hidden": ["yes"]}})
    assert build_search_payload(
        {
            "query": "lock timeout",
            "profile": "precision",
            "facets": {"domains": ("database",)},
            "kinds": ("walkthrough",),
            "top_k": 3,
            "min_score": 0.0,
        }
    ) == _body(query="lock timeout", threshold=0.55, kind=["walkthrough"], domains=["database"])
    assert build_search_payload({"query": "lock", "profile": "recall", "top_k": 4}) == _body(
        top_k=4
    )


def test_server_settings_from_env_and_secret_redaction(tmp_path: Path) -> None:
    api_secret = tmp_path / "api.tok"
    api_secret.write_text("secret-api-value\n", encoding="utf-8")
    s3_secret = tmp_path / "s3.key"
    s3_secret.write_text("secret-s3-value\n", encoding="utf-8")

    env = {
        "KNOWFLOW_KB_SNAPSHOT_ROOT": str(tmp_path / "snaps"),
        "KNOWFLOW_KB_POLL_INTERVAL": "5.5",
        "KNOWFLOW_KB_EMBEDDER": "hashing",
        "KNOWFLOW_KB_EMBEDDING_MODEL": "custom-model",
        "KNOWFLOW_KB_EMBEDDING_CACHE_DIR": str(tmp_path / "cache"),
        "KNOWFLOW_KB_EMBEDDING_THREADS": "4",
        "KNOWFLOW_KB_LOCAL_FILES_ONLY": "true",
        "KNOWFLOW_KB_RERANKER": "fastembed",
        "KNOWFLOW_KB_RERANKER_MODEL": "custom-reranker",
        "KNOWFLOW_KB_ADAPTERS": "knowflow_kb.adapters.dify, ",
        "KNOWFLOW_KB_API_TOKEN_FILE": str(api_secret),
        "KNOWFLOW_KB_ADMIN_TOKEN": "admin-direct-secret",
        "KNOWFLOW_KB_MAX_CACHED_REVISIONS": "3",
        "KNOWFLOW_KB_S3_ENDPOINT": "http://s3.local:8333",
        "KNOWFLOW_KB_S3_BUCKET": "datasets",
        "KNOWFLOW_KB_S3_PREFIX": "knowflow-kb",
        "KNOWFLOW_KB_S3_ACCESS_KEY": "ak-value",
        "KNOWFLOW_KB_S3_SECRET_KEY_FILE": str(s3_secret),
        "KNOWFLOW_KB_S3_REGION": "cn-east-1",
        "KNOWFLOW_KB_HOST": "127.0.0.1",
        "KNOWFLOW_KB_PORT": "9090",
    }
    settings = ServerSettings.from_env(env)
    assert settings.snapshot_root == tmp_path / "snaps"
    assert settings.poll_interval == 5.5
    assert settings.embedder == "hashing"
    assert settings.embedding_threads == 4
    assert settings.max_cached_revisions == 3
    assert settings.local_files_only is True
    assert settings.adapters == ("knowflow_kb.adapters.dify",)
    assert settings.api_token == "secret-api-value"
    assert settings.admin_token == "admin-direct-secret"
    assert settings.s3_secret_key == "secret-s3-value"
    assert settings.uses_s3_source is True
    assert settings.host == "127.0.0.1"
    assert settings.port == 9090

    rendered_repr = repr(settings)
    for sensitive in ("secret-api-value", "admin-direct-secret", "ak-value", "secret-s3-value"):
        assert sensitive not in rendered_repr

    with pytest.raises(ValueError, match="Unsupported embedder"):
        ServerSettings.from_env({"KNOWFLOW_KB_EMBEDDER": "unknown"})
    with pytest.raises(ValueError, match="embedding_threads"):
        ServerSettings.from_env({"KNOWFLOW_KB_EMBEDDING_THREADS": "0"})
    with pytest.raises(ValueError, match="max_cached_revisions"):
        ServerSettings.from_env({"KNOWFLOW_KB_MAX_CACHED_REVISIONS": "0"})
    with pytest.raises(ValueError, match="port"):
        ServerSettings.from_env({"KNOWFLOW_KB_PORT": "70000"})
    with pytest.raises(ValueError, match="Invalid boolean"):
        ServerSettings.from_env({"KNOWFLOW_KB_LOCAL_FILES_ONLY": "maybe"})


def test_cli_serve_overrides_and_subcommand_parsing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: dict[str, Any] = {}

    def fake_create_app_from_settings(settings: ServerSettings) -> str:
        captured["settings"] = settings
        return "fake-asgi-app"

    def fake_uvicorn_run(app: Any, *, host: str, port: int, log_level: str) -> None:
        captured["run"] = {"app": app, "host": host, "port": port, "log_level": log_level}

    import uvicorn

    import knowflow_kb.server as server_pkg

    monkeypatch.setattr(server_pkg, "create_app_from_settings", fake_create_app_from_settings)
    monkeypatch.setattr(uvicorn, "run", fake_uvicorn_run)

    exit_code = cli.main(
        [
            "serve",
            "--snapshot-root",
            str(tmp_path),
            "--host",
            "127.0.0.1",
            "--port",
            "8123",
            "--adapters",
            "knowflow_kb.adapters.dify",
            "--embedder",
            "hashing",
            "--embedding-threads",
            "4",
            "--log-level",
            "warning",
        ]
    )
    assert exit_code == 0
    assert captured["settings"].snapshot_root == tmp_path
    assert captured["settings"].adapters == ("knowflow_kb.adapters.dify",)
    assert captured["settings"].embedder == "hashing"
    assert captured["settings"].embedding_threads == 4
    assert captured["run"] == {
        "app": "fake-asgi-app",
        "host": "127.0.0.1",
        "port": 8123,
        "log_level": "warning",
    }


def test_same_day_hash_inversion_rollback_and_real_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reproduce same-day hash inversion where rev_v2 < rev_v1 lexicographically."""
    from knowflow_kb.core import SnapshotBuilder, create_embedder
    from knowflow_kb.server import create_app_from_settings

    snap_root = tmp_path / "snapshots"
    embedder = create_embedder("hashing")
    builder = SnapshotBuilder(embedder=embedder)

    base_docs = _sample_documents()
    manifest_v1 = builder.build(
        base_docs[:1],
        output_root=snap_root,
        kb_id="kb-e2e",
        promote=True,
        created_at="2026-12-08T10:00:00Z",
    )

    # Deterministically pick a same-day v2 payload whose revision ID sorts BEFORE v1!
    manifest_v2 = None
    for idx in range(64):
        extra = Document(
            id=f"kb:ep-extra-{idx}",
            title=f"Candidate revision {idx}",
            kind="walkthrough",
            facets={"domains": ("database",)},
            summary_fields={"situation_trigger": f"trigger-{idx}"},
        )
        candidate_dir_root = tmp_path / f"probe-{idx}"
        cand = builder.build(
            [base_docs[0], extra],
            output_root=candidate_dir_root,
            kb_id="kb-e2e",
            promote=False,
            created_at="2026-12-08T14:00:00Z",
        )
        if cand.kb_revision < manifest_v1.kb_revision:
            manifest_v2 = builder.build(
                [base_docs[0], extra],
                output_root=snap_root,
                kb_id="kb-e2e",
                promote=True,
                created_at="2026-12-08T14:00:00Z",
            )
            break
    assert manifest_v2 is not None
    assert manifest_v2.kb_revision < manifest_v1.kb_revision  # hash inversion guaranteed!

    # 1. Bare rollback uses PREVIOUS pointer cleanly despite hash inversion.
    assert cli.main(["rollback", "--snapshot-root", str(snap_root)]) == 0
    rb1 = json.loads(capsys.readouterr().out)
    assert rb1["previous_revision"] == manifest_v2.kb_revision
    assert rb1["active_revision"] == manifest_v1.kb_revision

    # 2. Promote back to v2, delete PREVIOUS, and prove chronological fallback still rolls to v1!
    assert (
        cli.main(
            ["promote", "--snapshot-root", str(snap_root), "--revision", manifest_v2.kb_revision]
        )
        == 0
    )
    capsys.readouterr()
    (snap_root / "PREVIOUS").unlink()
    assert cli.main(["rollback", "--snapshot-root", str(snap_root)]) == 0
    rb2 = json.loads(capsys.readouterr().out)
    assert rb2["active_revision"] == manifest_v1.kb_revision

    # 3. Real FastAPI server end-to-end with L1 search + admin reload + status.
    settings = ServerSettings(
        snapshot_root=snap_root,
        poll_interval=0.0,
        embedder="hashing",
        reranker="none",
        adapters=("knowflow_kb.adapters.dify",),
        api_token="test-key",
        enable_admin_reload=True,
    )
    app = create_app_from_settings(settings)
    with TestClient(app, headers={"Authorization": "Bearer test-key"}) as client:
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["kb_revision"] == manifest_v1.kb_revision
        assert ready.json()["embedder_compatible"] is True

        doc_search = client.post("/v1/documents/search", json={"query": "SQLITE_BUSY"})
        assert doc_search.status_code == 200
        assert "detail_payload" not in doc_search.json()["hits"][0]["document"]

        kb_search = client.post(
            "/retrieval",
            json=_body(
                "kb-e2e", "SQLITE_BUSY timeout under concurrent workers", domains=["database"]
            ),
        )
        assert kb_search.status_code == 200
        record = kb_search.json()["records"][0]
        assert record["metadata"]["document_id"] == "kb:ep-089"
        assert record["metadata"]["revision"] == manifest_v1.kb_revision
        assert record["content"] == base_docs[0].detail_payload["contrastive_trace"]

        assert cli.main(["status", "--snapshot-root", str(snap_root)]) == 0
        status_out = json.loads(capsys.readouterr().out)
        assert status_out["current_revision"] == manifest_v1.kb_revision
        assert status_out["previous_revision"] == manifest_v2.kb_revision
        assert status_out["revisions"] == [manifest_v1.kb_revision, manifest_v2.kb_revision]


def test_cli_pluggable_ingest_build_dense_decontam_and_eval_file_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise pluggable ingest, dense decontamination in build, and *_FILE secrets in eval."""
    from knowflow_kb.eval import LoadTestSummary
    from knowflow_kb.server import create_app_from_settings

    # 1. Pluggable `knowflow-kb ingest --source knowflow_kb.adapters.codex_jsonl`
    rollout_path = tmp_path / "rollout.jsonl"
    rollout_records = [
        {"type": "session_meta", "payload": {"cwd": "/home/alice/secret-repo"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "SQLITE_BUSY error occurs intermittently under concurrent writes.",
                    }
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Root cause: network call held inside BEGIN IMMEDIATE transaction. "
                            "Fixed by moving I/O outside the transaction; verified 12 passed."
                        ),
                    }
                ],
            },
        },
    ]
    rollout_path.write_text(
        "\n".join(json.dumps(item) for item in rollout_records) + "\n",
        encoding="utf-8",
    )
    ingested_jsonl = tmp_path / "ingested.jsonl"
    assert (
        cli.main(
            [
                "ingest",
                "--source",
                "knowflow_kb.adapters.codex_jsonl",
                "--input",
                str(rollout_path),
                "--output",
                str(ingested_jsonl),
                "--source-opt",
                "default_kind=custom_walkthrough",
            ]
        )
        == 0
    )
    ingest_out = json.loads(capsys.readouterr().out)
    assert ingest_out["written"] == 1

    # 2. Build snapshot with dense decontamination wired (embedder passed into ContaminationGuard).
    heldout_path = tmp_path / "heldout.jsonl"
    heldout_path.write_text(
        json.dumps({"id": "h-1", "text": "Unrelated quantum optics bench calibration"}) + "\n",
        encoding="utf-8",
    )
    snap_root = tmp_path / "cli-snaps"

    seen_guard_embedders: list[Any] = []
    import knowflow_kb.ingest as ingest_pkg

    orig_guard = ingest_pkg.ContaminationGuard

    def spy_guard(*args: Any, **kwargs: Any) -> Any:
        seen_guard_embedders.append(kwargs.get("embedder"))
        return orig_guard(*args, **kwargs)

    monkeypatch.setattr(ingest_pkg, "ContaminationGuard", spy_guard)
    assert (
        cli.main(
            [
                "build",
                "--input",
                str(ingested_jsonl),
                "--output-root",
                str(snap_root),
                "--kb-id",
                "kb-cli",
                "--embedder",
                "hashing",
                "--decontaminate-against",
                str(heldout_path),
            ]
        )
        == 0
    )
    build_out = json.loads(capsys.readouterr().out)
    assert build_out["promoted"] is True
    assert len(seen_guard_embedders) == 1
    assert seen_guard_embedders[0] is not None
    assert seen_guard_embedders[0].dimension == 256

    # Public excerpts preserve the exact ingested dialogue and omit private annotations.
    app = create_app_from_settings(
        ServerSettings(
            snapshot_root=snap_root,
            poll_interval=0.0,
            embedder="hashing",
            reranker="none",
            adapters=("knowflow_kb.adapters.dify",),
            api_token="test-key",
        )
    )
    ingested = json.loads(ingested_jsonl.read_text(encoding="utf-8").splitlines()[0])
    ingested_doc_id = ingested["id"]
    assert ingested["detail_payload"]["role_notes"]["default"].strip()
    with TestClient(app, headers={"Authorization": "Bearer test-key"}) as client:
        result = client.post("/retrieval", json=_body("kb-cli", "SQLITE_BUSY concurrent writes"))
        record = result.raise_for_status().json()["records"][0]
        assert record["metadata"]["document_id"] == ingested_doc_id
        assert record["content"] == ingested["detail_payload"]["contrastive_trace"]
        assert "role_notes" not in result.text

    # 3. `eval --load-test-url` resolves *_FILE token and supports both default and custom builder.
    token_file = tmp_path / "eval-api-token"
    token_file.write_text("file-loaded-bearer-token\n", encoding="utf-8")
    monkeypatch.setenv("KNOWFLOW_KB_API_TOKEN_FILE", str(token_file))

    cases_path = tmp_path / "cases.jsonl"
    cases_path.write_text(
        json.dumps(
            {
                "query_id": "q-1",
                "query": "SQLITE_BUSY concurrent writes transaction",
                "profile": "precision",
                "relevant_ids": [ingested_doc_id],
                "is_negative": False,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    recorded_load_calls: list[dict[str, Any]] = []
    import knowflow_kb.eval as eval_pkg

    def fake_load_test(
        base_url: str,
        payloads: Sequence[dict[str, Any]],
        **kwargs: Any,
    ) -> LoadTestSummary:
        recorded_load_calls.append({"base_url": base_url, "payloads": list(payloads), **kwargs})
        return LoadTestSummary(
            concurrency=1,
            total_requests=1,
            qps=100.0,
            error_count=0,
            timeout_count=0,
            p50_ms=1.0,
            p95_ms=1.0,
            p99_ms=1.0,
            by_profile={},
        )

    monkeypatch.setattr(eval_pkg, "run_concurrent_load_test", fake_load_test)

    # Default endpoint is /v1/documents/search with generic payload.
    assert (
        cli.main(
            [
                "eval",
                "--cases",
                str(cases_path),
                "--load-test-url",
                "http://127.0.0.1:8080",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert recorded_load_calls[-1]["endpoint"] == "/v1/documents/search"
    assert recorded_load_calls[-1]["api_token"] == "file-loaded-bearer-token"
    assert recorded_load_calls[-1]["payloads"][0]["profile"] == "precision"

    # The benchmark adapter supplies the collection without coupling the generic CLI.
    monkeypatch.setenv("KNOWFLOW_KB_ID", "kb-cli")
    assert (
        cli.main(
            [
                "eval",
                "--cases",
                str(cases_path),
                "--load-test-url",
                "http://127.0.0.1:8080",
                "--endpoint",
                "/retrieval",
                "--payload-builder",
                "knowflow_kb.adapters.dify:build_search_payload",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert recorded_load_calls[-1]["endpoint"] == "/retrieval"
    assert recorded_load_calls[-1]["payloads"][0] == _body(
        "kb-cli", "SQLITE_BUSY concurrent writes transaction", threshold=0.55
    )
