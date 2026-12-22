# @file backend/test/test_rag_service.py
# @brief 原生 RAG 抽取、切片、内容指纹复用、向量索引与混合检索单元测试

from __future__ import annotations

import asyncio

import numpy as np
import pytest
from bson import ObjectId

from core import hook_manager
from managers.rag_manager import COLLECTION_CHUNKS, RAGManager
from rag.backends import InMemoryVectorIndex, lexical_score
from rag.extractors import (
    chunk_sections,
    derive_kind,
    extract_item_sections,
    resolve_upload_file,
    safe_source,
)


class _FakeEmbedder:
    def __init__(self, model_name: str = "fake-v1") -> None:
        self._model_name = model_name
        self.calls: list[list[str]] = []

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def available(self) -> bool:
        return True

    def embed(self, texts):
        self.calls.append(list(texts))
        rows = []
        for text in texts:
            if "异步" in text or "async" in text.lower() or "重试" in text:
                rows.append([1.0, 0.0])
            elif "财务" in text or "报销" in text:
                rows.append([0.0, 1.0])
            else:
                rows.append([0.6, 0.8])
        return np.asarray(rows, dtype=np.float32)


class _FakeDB:
    def __init__(self) -> None:
        self.collections: dict[str, list[dict]] = {
            "items": [],
            "categories": [],
            "keys": [],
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


class TestExtractorsAndChunking:
    def test_safe_source_strips_host_dir_and_uuid(self):
        raw = "/app/data/uploads/12345678-1234-1234-1234-1234567890ab-guide.md"
        assert safe_source(raw) == "guide.md"
        assert safe_source("") == ""

    def test_resolve_upload_file_blocks_traversal_and_symlink_escape(self, tmp_path):
        upload_dir = tmp_path / "uploads"
        upload_dir.mkdir()
        inside = upload_dir / "safe.txt"
        inside.write_text("ok", encoding="utf-8")
        outside = tmp_path / "secret.txt"
        outside.write_text("nope", encoding="utf-8")
        symlink = upload_dir / "link.txt"
        symlink.symlink_to(outside)

        assert resolve_upload_file(str(inside), upload_dir) == inside.resolve()
        assert resolve_upload_file("safe.txt", upload_dir) == inside.resolve()
        assert resolve_upload_file(str(outside), upload_dir) is None
        assert resolve_upload_file("../secret.txt", upload_dir) is None
        assert resolve_upload_file("../safe.txt", upload_dir) is None
        assert resolve_upload_file("link.txt", upload_dir) is None

    def test_builtin_private_and_unknown_keys_never_indexed(self, tmp_path):
        item = {
            "name": "公开标题",
            "summary": "绝密摘要-SUMMARY",
            "content_text": "绝密正文-CONTENT",
            "openclaw_summary": "绝密插件摘要-OC",
            "orphan_legacy_attr": "未知历史字段-ORPHAN",
            "allowed_attr": "公开扩展字段-OK",
        }
        key_dict = {
            "summary": {"is_private": True},
            "content_text": {"is_private": True},
            "openclaw_summary": {"is_private": True},
            "allowed_attr": {"is_private": False},
        }
        sections, _ = extract_item_sections(item, key_dict, tmp_path)
        joined = "\n".join(s.text for s in sections)
        assert "公开标题" in joined
        assert "公开扩展字段-OK" in joined
        assert "绝密摘要-SUMMARY" not in joined
        assert "绝密正文-CONTENT" not in joined
        assert "绝密插件摘要-OC" not in joined
        assert "未知历史字段-ORPHAN" not in joined

    def test_markdown_extraction_ignores_fenced_headings_and_excludes_private_keys(self, tmp_path):
        upload_dir = tmp_path / "uploads"
        upload_dir.mkdir()
        md = upload_dir / "uuid-arch.md"
        md.write_text(
            "# 顶层\n前置说明。\n## 子节\n```bash\n# 不是标题\necho hi\n```\n异步重试必须幂等。\n",
            encoding="utf-8",
        )
        item = {
            "name": "架构指南",
            "file_path": str(md),
            "file_type": "markdown",
            "public_note": "公开备注",
            "secret_note": "绝密令牌-DO-NOT-INDEX",
        }
        key_dict = {
            "public_note": {"is_private": False},
            "secret_note": {"is_private": True},
        }
        sections, source = extract_item_sections(item, key_dict, upload_dir)
        joined = "\n".join(s.text for s in sections)
        assert source == "uuid-arch.md"
        assert "公开备注" in joined
        assert "绝密令牌-DO-NOT-INDEX" not in joined
        headings = [s.heading_path for s in sections if s.heading_path]
        assert "顶层 > 子节" in headings
        assert not any("不是标题" in h for h in headings)

    def test_pdf_extraction_with_synthetic_pdf(self, tmp_path):
        from pypdf import PdfWriter

        upload_dir = tmp_path / "uploads"
        upload_dir.mkdir()
        pdf_path = upload_dir / "sample.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        with open(pdf_path, "wb") as f:
            writer.write(f)
        # Blank page yields empty text sections without crashing
        sections, _ = extract_item_sections({"name": "PDF 测试", "file_path": str(pdf_path)}, {}, upload_dir)
        assert derive_kind({"file_path": str(pdf_path)}) == "pdf"
        assert len(sections) == 1  # metadata section

    def test_deterministic_chunking_produces_stable_revision(self, tmp_path):
        upload_dir = tmp_path / "uploads"
        upload_dir.mkdir()
        txt = upload_dir / "long.txt"
        txt.write_text("异步任务重试规范。" * 120, encoding="utf-8")
        sections, _ = extract_item_sections({"name": "长文档", "file_path": str(txt)}, {}, upload_dir)
        chunks_a, rev_a = chunk_sections(sections, max_chars=240, overlap=40)
        chunks_b, rev_b = chunk_sections(sections, max_chars=240, overlap=40)
        assert len(chunks_a) >= 3
        assert rev_a == rev_b
        assert chunks_a == chunks_b
        assert rev_a.startswith("sha256:")


class TestVectorIndexAndLexical:
    def test_vector_index_filters_by_model_and_allowed_ids(self):
        idx = InMemoryVectorIndex()
        idx.upsert("c1", [1.0, 0.0], "m1")
        idx.upsert("c2", [1.0, 0.0], "m2")
        idx.upsert("c3", [0.0, 1.0], "m1")

        hits = idx.search(np.array([1.0, 0.0]), "m1", allowed_chunk_ids={"c1", "c2", "c3"}, top_k=5)
        assert [cid for cid, _ in hits] == ["c1", "c3"]
        hits_filtered = idx.search(np.array([1.0, 0.0]), "m1", allowed_chunk_ids={"c3"}, top_k=5)
        assert [cid for cid, _ in hits_filtered] == ["c3"]

    def test_lexical_score_rewards_title_and_phrase_match(self):
        s_title = lexical_score("异步重试", "说明正文", title="异步重试规范")
        s_body = lexical_score("异步重试", "这里讲解异步重试细节", title="常规手册")
        s_miss = lexical_score("异步重试", "行政报销规定", title="行政制度")
        assert s_title > s_body > s_miss == 0.0
        assert lexical_score("architecture", "系统架构设计文档") > 0.0


@pytest.mark.asyncio
async def test_sync_item_reuses_embeddings_and_deletes_cleanly(tmp_path):
    db = _FakeDB()
    embedder = _FakeEmbedder()
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    doc_file = upload_dir / "retry.md"
    doc_file.write_text("# 规范\n异步任务超时重试必须幂等。", encoding="utf-8")

    oid = ObjectId()
    item_id = str(oid)
    item = {
        "_id": oid,
        "name": "重试规范",
        "category_name": "eng",
        "file_path": str(doc_file),
        "file_type": "markdown",
        "rag_visibility": "public",
        "rag_domains": ["backend"],
    }
    db.collections["items"].append(item)
    mgr = RAGManager(db=db, embedder=embedder, upload_dir=upload_dir)

    stats1 = await mgr.sync_item(item_id)
    assert stats1.total_chunks == 2
    assert stats1.embedded_chunks == 2
    assert stats1.reused_chunks == 0
    assert len(embedder.calls) == 1

    # Metadata-only update (rating / tags / visibility unchanged text): reuse 100% of embeddings
    item["rag_visibility"] = "private"
    stats2 = await mgr.sync_item(item_id)
    assert stats2.reused_chunks == 2
    assert stats2.embedded_chunks == 0
    assert len(embedder.calls) == 1

    deleted = await mgr.delete_item(item_id)
    assert deleted == 2
    assert db.collections[COLLECTION_CHUNKS] == []
    assert (await mgr.status())["vector_index_size"] == 0


@pytest.mark.asyncio
async def test_initialize_registers_hooks_and_close_cleans_up(tmp_path):
    db = _FakeDB()
    mgr = RAGManager(db=db, embedder=_FakeEmbedder(), upload_dir=tmp_path)
    await mgr.initialize()
    try:
        assert mgr._hooks_registered is True
        registered = {cb.__module__ for hooks in hook_manager._hooks.values() for _, cb in hooks}
        assert "managers.rag_manager" in registered
    finally:
        mgr.close()
    assert mgr._hooks_registered is False


@pytest.mark.asyncio
async def test_concurrent_sync_preserves_latest_private_visibility(tmp_path):
    class _SlowFirstEmbedder(_FakeEmbedder):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.calls_count = 0

        def embed(self, texts):
            import time

            self.calls_count += 1
            if self.calls_count == 1:
                time.sleep(0.15)
            return super().embed(texts)

    db = _FakeDB()
    oid = ObjectId()
    item_id = str(oid)
    item = {
        "_id": oid,
        "name": "敏感指南",
        "category_name": "eng",
        "content_text": "异步重试细节",
        "rag_visibility": "public",
    }
    db.collections["items"].append(item)
    mgr = RAGManager(db=db, embedder=_SlowFirstEmbedder(), upload_dir=tmp_path)

    async def slow_public() -> None:
        await mgr.sync_item(item_id)

    async def fast_private() -> None:
        await asyncio.sleep(0.03)
        item["rag_visibility"] = "private"
        await mgr.sync_item(item_id)

    await asyncio.gather(slow_public(), fast_private())
    stored = db.collections[COLLECTION_CHUNKS]
    assert stored and all(row["rag_visibility"] == "private" for row in stored)


@pytest.mark.asyncio
async def test_background_embed_backfill_upgrades_unembedded_chunks(tmp_path):
    db = _FakeDB()
    oid = ObjectId()
    db.collections["items"].append({"_id": oid, "name": "存量手册", "category_name": "eng", "content_text": "异步重试"})
    mgr = RAGManager(db=db, embedder=_FakeEmbedder("fake-v2"), upload_dir=tmp_path)
    await mgr.initialize()
    try:
        assert mgr._backfill_task is not None
        await asyncio.wait_for(mgr._backfill_task, timeout=2.0)
        rows = db.collections[COLLECTION_CHUNKS]
        assert len(rows) == 1
        assert rows[0]["embedding_model"] == "fake-v2"
        assert len(rows[0]["embedding"]) == 2
        assert (await mgr.status())["vector_index_size"] == 1
    finally:
        mgr.close()
