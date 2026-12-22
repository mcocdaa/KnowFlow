# @file backend/test/test_retrieval_api.py
# @brief Dify External Knowledge API (POST /api/v1/retrieval) 契约与权限隔离测试

from __future__ import annotations

import json
import secrets

import numpy as np
import pytest
from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.deps import get_rag_manager
from api.v1.retrieval import router as retrieval_router
from managers.rag_manager import COLLECTION_CHUNKS, RAGManager


class _StubEmbedder:
    model_name = "stub-v1"
    available = True

    def embed(self, texts):
        rows = []
        for t in texts:
            if "重试" in t or "retry" in t.lower():
                rows.append([1.0, 0.0])
            elif "报销" in t:
                rows.append([0.0, 1.0])
            else:
                rows.append([0.5, 0.5])
        return np.asarray(rows, dtype=np.float32)


class _MemDB:
    def __init__(self) -> None:
        self.collections: dict[str, list[dict]] = {
            "items": [],
            "categories": [
                {"name": "eng", "parent_name": None},
                {"name": "eng_backend", "parent_name": "eng"},
                {"name": "private_notes", "parent_name": None},
            ],
            "keys": [{"name": "internal_secret", "is_private": True}],
            COLLECTION_CHUNKS: [],
        }

    def _matches(self, doc: dict, query: dict | None) -> bool:
        if not query:
            return True
        for key, cond in query.items():
            val = doc.get(key)
            if isinstance(cond, dict) and "$in" in cond:
                targets = cond["$in"]
                if isinstance(val, list):
                    if not any(item in targets for item in val):
                        return False
                elif val not in targets:
                    return False
            elif isinstance(cond, dict) and "$gte" in cond:
                if val is None or val < cond["$gte"]:
                    return False
            elif val != cond:
                return False
        return True

    async def find_one(self, collection: str, query: dict):
        for doc in self.collections.get(collection, []):
            if self._matches(doc, query):
                return dict(doc)
        return None

    async def find(self, collection: str, query: dict | None = None, **kwargs):
        return [dict(doc) for doc in self.collections.get(collection, []) if self._matches(doc, query)]

    async def replace_one(self, collection: str, query: dict, document: dict, upsert: bool = False) -> int:
        rows = self.collections.setdefault(collection, [])
        for idx, doc in enumerate(rows):
            if self._matches(doc, query):
                rows[idx] = dict(document)
                return 1
        if upsert:
            rows.append(dict(document))
            return 1
        return 0

    async def insert_many(self, collection: str, documents: list[dict]) -> int:
        self.collections.setdefault(collection, []).extend(dict(doc) for doc in documents)
        return len(documents)

    async def delete_many(self, collection: str, query: dict) -> int:
        rows = self.collections.get(collection, [])
        kept = [doc for doc in rows if not self._matches(doc, query)]
        removed = len(rows) - len(kept)
        self.collections[collection] = kept
        return removed


@pytest.fixture
def setup_retrieval(tmp_path, monkeypatch):
    monkeypatch.delenv("RETRIEVAL_API_TOKEN", raising=False)
    monkeypatch.delenv("RETRIEVAL_COLLECTIONS_JSON", raising=False)
    monkeypatch.delenv("RETRIEVAL_TOKENS_JSON", raising=False)

    db = _MemDB()
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    doc_public = upload_dir / "retry.md"
    doc_public.write_text("# 规范\n超时重试必须幂等。", encoding="utf-8")
    doc_private_cat = upload_dir / "personal.md"
    doc_private_cat.write_text("# 笔记\n个人超时重试草稿。", encoding="utf-8")
    doc_opt_out = upload_dir / "optout.md"
    doc_opt_out.write_text("# 内部\n内部超时重试说明。", encoding="utf-8")

    items = [
        {
            "_id": ObjectId(),
            "name": "后端重试规范",
            "category_name": "eng_backend",
            "file_path": str(doc_public),
            "file_type": "markdown",
            "rag_visibility": "inherit",
            "rag_domains": ["backend"],
            "internal_secret": "SHOULD-NEVER-LEAK",
        },
        {
            "_id": ObjectId(),
            "name": "私有目录草稿",
            "category_name": "private_notes",
            "file_path": str(doc_private_cat),
            "file_type": "markdown",
            "rag_visibility": "inherit",
            "rag_domains": ["backend"],
        },
        {
            "_id": ObjectId(),
            "name": "显式禁止外检",
            "category_name": "eng_backend",
            "file_path": str(doc_opt_out),
            "file_type": "markdown",
            "rag_visibility": "private",
            "rag_domains": ["backend"],
        },
        {
            "_id": ObjectId(),
            "name": "拼写错误私有项",
            "category_name": "eng_backend",
            "content_text": "超时重试拼写测试。",
            "rag_visibility": "privat",
            "rag_domains": ["backend"],
        },
        {
            "_id": ObjectId(),
            "name": "显式公开笔记",
            "category_name": "private_notes",
            "content_text": "跨域公开超时重试清单。",
            "rag_visibility": "public",
            "rag_domains": ["ops"],
        },
    ]
    db.collections["items"].extend(items)
    mgr = RAGManager(db=db, embedder=_StubEmbedder(), upload_dir=upload_dir)

    app = FastAPI()
    app.dependency_overrides[get_rag_manager] = lambda: mgr
    app.include_router(retrieval_router, prefix="/api/v1")
    client = TestClient(app)
    return client, mgr, items, monkeypatch


@pytest.mark.asyncio
async def test_default_deny_when_no_token_configured(setup_retrieval):
    client, _, _, _ = setup_retrieval
    resp = client.post("/api/v1/retrieval", json={"knowledge_id": "eng", "query": "重试"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_full_contract_scope_isolation_and_filters(setup_retrieval):
    client, mgr, items, monkeypatch = setup_retrieval
    for item in items:
        await mgr.sync_item(str(item["_id"]), item_doc=item)

    token_eng = "tok-" + secrets.token_hex(8)
    token_wild = "tok-" + secrets.token_hex(8)
    monkeypatch.setenv(
        "RETRIEVAL_TOKENS_JSON",
        json.dumps(
            {
                token_eng: {"eng-kb": ["eng"]},
                token_wild: {"public-all": ["*"]},
            }
        ),
    )
    auth_eng = {"Authorization": f"Bearer {token_eng}"}
    auth_wild = {"Authorization": f"Bearer {token_wild}"}

    # 401 bad token
    assert client.post("/api/v1/retrieval", json={"knowledge_id": "eng-kb", "query": "重试"}).status_code == 401
    assert (
        client.post(
            "/api/v1/retrieval",
            headers={"Authorization": "Bearer wrong"},
            json={"knowledge_id": "eng-kb", "query": "重试"},
        ).status_code
        == 401
    )
    # Non-ASCII Bearer token (Latin-1 bytes on the wire) must return 401 (never 500 TypeError)
    assert (
        client.post(
            "/api/v1/retrieval",
            headers=[(b"authorization", b"Bearer caf\xe9")],
            json={"knowledge_id": "eng-kb", "query": "重试"},
        ).status_code
        == 401
    )

    # 404 unauthorized collection for token_eng
    assert (
        client.post(
            "/api/v1/retrieval",
            headers=auth_eng,
            json={"knowledge_id": "public-all", "query": "重试"},
        ).status_code
        == 404
    )

    # 422 invalid payloads
    bad_bodies = [
        {"knowledge_id": "", "query": "重试"},
        {"knowledge_id": "eng-kb", "query": "   "},
        {"knowledge_id": "eng-kb", "query": "重试", "retrieval_setting": {"top_k": 9}},
        {"knowledge_id": "eng-kb", "query": "重试", "retrieval_setting": {"top_k": True}},
        {"knowledge_id": "eng-kb", "query": "重试", "retrieval_setting": {"score_threshold": 1.2}},
        {"knowledge_id": "eng-kb", "query": "重试", "retrieval_setting": {"score_threshold": 10**400}},
        {
            "knowledge_id": "eng-kb",
            "query": "重试",
            "metadata_condition": {
                "logical_operator": "or",
                "conditions": [{"name": "kind", "comparison_operator": "in", "value": ["markdown"]}],
            },
        },
        {
            "knowledge_id": "eng-kb",
            "query": "重试",
            "metadata_condition": {
                "logical_operator": "and",
                "conditions": [{"name": "owner", "comparison_operator": "in", "value": ["a"]}],
            },
        },
    ]
    for bad in bad_bodies:
        assert client.post("/api/v1/retrieval", headers=auth_eng, json=bad).status_code == 422

    # 200 eng-kb: inherits child category eng_backend, excludes private_notes and rag_visibility="private"
    resp = client.post(
        "/api/v1/retrieval",
        headers=auth_eng,
        json={
            "knowledge_id": "eng-kb",
            "query": "超时重试",
            "retrieval_setting": {"top_k": 5, "score_threshold": 0.1},
            "metadata_condition": {
                "logical_operator": "and",
                "conditions": [
                    {"name": "kind", "comparison_operator": "in", "value": ["markdown"]},
                    {"name": "domains", "comparison_operator": "in", "value": ["backend"]},
                ],
            },
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "code" not in body  # raw Dify response, no envelope
    records = body["records"]
    assert len(records) >= 1
    titles = {r["title"] for r in records}
    assert titles == {"后端重试规范"}
    serialized = json.dumps(body, ensure_ascii=False)
    assert "SHOULD-NEVER-LEAK" not in serialized
    assert "/uploads/" not in serialized
    meta = records[0]["metadata"]
    assert set(meta.keys()) == {"document_id", "revision", "source", "kind", "domains"}
    assert meta["source"] == "retry.md"
    assert meta["kind"] == "markdown"
    assert meta["domains"] == ["backend"]
    assert meta["revision"].startswith("sha256:")

    # Wildcard collection MUST require explicit rag_visibility="public"
    resp_wild = client.post(
        "/api/v1/retrieval",
        headers=auth_wild,
        json={"knowledge_id": "public-all", "query": "超时重试", "retrieval_setting": {"top_k": 8}},
    )
    assert resp_wild.status_code == 200
    wild_titles = {r["title"] for r in resp_wild.json()["records"]}
    assert wild_titles == {"显式公开笔记"}


@pytest.mark.asyncio
async def test_backend_error_maps_to_503(setup_retrieval, monkeypatch):
    client, mgr, _, monkeypatch = setup_retrieval
    token = "tok-" + secrets.token_hex(8)
    monkeypatch.setenv("RETRIEVAL_API_TOKEN", token)
    monkeypatch.setenv("RETRIEVAL_COLLECTIONS_JSON", json.dumps({"eng-kb": ["eng"]}))

    async def boom(*args, **kwargs):
        raise RuntimeError("mongo offline")

    monkeypatch.setattr(mgr, "search", boom)
    resp = client.post(
        "/api/v1/retrieval",
        headers={"Authorization": f"Bearer {token}"},
        json={"knowledge_id": "eng-kb", "query": "重试"},
    )
    assert resp.status_code == 503
