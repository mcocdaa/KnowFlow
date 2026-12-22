# @file backend/managers/rag_manager.py
# @brief 统一原生 RAG 索引与混合检索管理器（对内 /ai/search 与对外 /retrieval 共用单路径）

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from config.settings import RAG_CHUNK_MAX_CHARS, RAG_CHUNK_OVERLAP, UPLOAD_DIR
from core import hook_manager
from core.hooks import ITEM_CREATE_AFTER, ITEM_DELETE_AFTER, ITEM_UPDATE_AFTER
from rag.backends import InMemoryVectorIndex, NoopReranker, create_embedder_from_settings, lexical_score
from rag.extractors import chunk_sections, derive_kind, extract_item_sections
from rag.protocols import Embedder, ItemSyncStats, RAGHit, Reranker, VectorIndex
from utils.doc_util import parse_object_id

from .db_manager import DBManager, db_manager
from .key_manager import key_manager

logger = logging.getLogger(__name__)

COLLECTION_CHUNKS = "rag_chunks"
VALID_VISIBILITIES = frozenset({"inherit", "public", "private"})


def _normalize_visibility(raw: Any) -> str:
    """未设置时继承分类策略；未知非空值按最小权限 fail-closed 收敛为 private。"""
    if raw is None:
        return "inherit"
    val = str(raw).strip().lower()
    if not val:
        return "inherit"
    return val if val in VALID_VISIBILITIES else "private"


def _normalize_domains(raw: Any) -> list[str]:
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
            raw = parsed if isinstance(parsed, list) else [stripped]
        except json.JSONDecodeError:
            raw = [part.strip() for part in stripped.split(",")]
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(item.strip() for item in raw if isinstance(item, str) and item.strip()))


def _item_id_from_hook_result(result: Any) -> str | None:
    if isinstance(result, Mapping):
        item = result.get("item")
        if isinstance(item, Mapping):
            raw_id = item.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                return raw_id.strip()
    return None


class RAGManager:
    """管理切片持久化、内容指纹向量复用、生命周期钩子与双路混合检索。"""

    def __init__(
        self,
        *,
        db: DBManager | None = None,
        embedder: Embedder | None = None,
        vector_index: VectorIndex | None = None,
        reranker: Reranker | None = None,
        upload_dir: str | Path | None = None,
        chunk_max_chars: int = RAG_CHUNK_MAX_CHARS,
        chunk_overlap: int = RAG_CHUNK_OVERLAP,
    ) -> None:
        self._db_override = db
        self._embedder_override = embedder
        self._embedder_instance: Embedder | None = embedder
        self._vector_index: VectorIndex = vector_index or InMemoryVectorIndex()
        self._reranker: Reranker = reranker or NoopReranker()
        self._upload_dir_override = upload_dir
        self._chunk_max_chars = chunk_max_chars
        self._chunk_overlap = chunk_overlap
        self._item_locks: dict[str, asyncio.Lock] = {}
        self._backfill_task: asyncio.Task[None] | None = None
        self._hooks_registered = False

    def _item_lock(self, item_id: str) -> asyncio.Lock:
        lock = self._item_locks.get(item_id)
        if lock is None:
            lock = asyncio.Lock()
            self._item_locks[item_id] = lock
        return lock

    @property
    def _db(self) -> DBManager:
        return self._db_override if self._db_override is not None else db_manager

    @property
    def _upload_dir(self) -> Path:
        return Path(self._upload_dir_override if self._upload_dir_override is not None else UPLOAD_DIR)

    @property
    def embedder(self) -> Embedder:
        if self._embedder_instance is None:
            self._embedder_instance = (
                self._embedder_override if self._embedder_override is not None else create_embedder_from_settings()
            )
        return self._embedder_instance

    async def initialize(self) -> None:
        """注册生命周期钩子、载入已有向量索引、快速补建文本切片并异步后台补算缺失向量。"""
        self._register_hooks()
        await self._load_index_from_db()
        await self._backfill_missing_items()
        self._schedule_background_embed_backfill()

    def close(self) -> None:
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
        self._backfill_task = None
        if self._hooks_registered:
            hook_manager.unregister_by_module(self.__class__.__module__)
            self._hooks_registered = False
        self._vector_index.clear()

    def _schedule_background_embed_backfill(self) -> None:
        if not self.embedder.available:
            return
        if self._backfill_task is not None and not self._backfill_task.done():
            return
        self._backfill_task = asyncio.create_task(self._background_embed_backfill())

    async def _background_embed_backfill(self) -> None:
        try:
            active_model = self.embedder.model_name
            rows = await self._db.find(COLLECTION_CHUNKS)
            stale_ids = sorted(
                {
                    str(row["item_id"])
                    for row in rows
                    if row.get("item_id") and (not row.get("embedding") or row.get("embedding_model") != active_model)
                }
            )
            for item_id in stale_ids:
                if not self.embedder.available:
                    break
                await self.sync_item(item_id, allow_embed=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("后台向量补齐中断: %s", exc)

    def _register_hooks(self) -> None:
        if self._hooks_registered:
            return
        hook_manager.register(ITEM_CREATE_AFTER, self._on_item_changed, priority=200)
        hook_manager.register(ITEM_UPDATE_AFTER, self._on_item_changed, priority=200)
        hook_manager.register(ITEM_DELETE_AFTER, self._on_item_deleted, priority=200)
        self._hooks_registered = True

    async def _on_item_changed(self, result: Any, *args: Any, **kwargs: Any) -> None:
        item_id = _item_id_from_hook_result(result)
        if item_id:
            await self.sync_item(item_id)

    async def _on_item_deleted(self, result: Any, item_id: str, *args: Any, **kwargs: Any) -> None:
        if result:
            await self.delete_item(item_id)

    async def _get_key_dict(self) -> dict[str, dict[str, Any]]:
        if self._db_override is not None:
            rows = await self._db_override.find("keys")
            return {r["name"]: r for r in rows if isinstance(r, Mapping) and r.get("name")}
        try:
            keys = await key_manager.get_all()
            return {k["name"]: k for k in keys if isinstance(k, Mapping) and k.get("name")}
        except Exception:
            rows = await self._db.find("keys")
            return {r["name"]: r for r in rows if isinstance(r, Mapping) and r.get("name")}

    async def _load_index_from_db(self) -> None:
        self._vector_index.clear()
        chunks = await self._db.find(COLLECTION_CHUNKS)
        for row in chunks:
            embedding = row.get("embedding")
            model_name = str(row.get("embedding_model") or "")
            if embedding and model_name:
                self._vector_index.upsert(str(row["chunk_id"]), embedding, model_name)

    async def _backfill_missing_items(self) -> None:
        existing_rows = await self._db.find(COLLECTION_CHUNKS)
        indexed_ids = {str(row.get("item_id") or "") for row in existing_rows}
        items = await self._db.find("items")
        for item in items:
            item_id = str(item["_id"])
            if item_id not in indexed_ids:
                try:
                    await self.sync_item(item_id, item_doc=item, allow_embed=False)
                except Exception as exc:
                    logger.warning("启动补建切片失败 (%s): %s", item_id, exc)

    async def sync_item(
        self,
        item_id: str,
        *,
        item_doc: dict[str, Any] | None = None,
        allow_embed: bool = True,
    ) -> ItemSyncStats:
        """按 item_id 串行化抽取与增量同步，原子 upsert 后裁剪多余切片，按内容指纹复用向量。"""
        async with self._item_lock(item_id):
            if item_doc is None:
                oid = parse_object_id(item_id)
                if oid is None:
                    return ItemSyncStats(item_id=item_id)
                item_doc = await self._db.find_one("items", {"_id": oid})
            if not item_doc:
                return await self._delete_item_unlocked(item_id)

            key_dict = await self._get_key_dict()
            sections, _ = extract_item_sections(item_doc, key_dict, self._upload_dir)
            raw_chunks, item_revision = chunk_sections(
                sections,
                max_chars=self._chunk_max_chars,
                overlap=self._chunk_overlap,
            )

            existing = await self._db.find(COLLECTION_CHUNKS, {"item_id": item_id})
            active_model = self.embedder.model_name
            reusable: dict[str, list[float]] = {}
            for row in existing:
                emb = row.get("embedding")
                if emb and row.get("embedding_model") == active_model and row.get("content_sha256"):
                    reusable[str(row["content_sha256"])] = list(emb)

            embeddings: list[list[float]] = [[] for _ in raw_chunks]
            embed_models: list[str] = ["" for _ in raw_chunks]
            to_embed_indices: list[int] = []
            to_embed_texts: list[str] = []
            reused = 0

            for idx, chunk in enumerate(raw_chunks):
                cached = reusable.get(chunk["content_sha256"])
                if cached:
                    embeddings[idx] = cached
                    embed_models[idx] = active_model
                    reused += 1
                else:
                    to_embed_indices.append(idx)
                    to_embed_texts.append(chunk["text"])

            embedded = 0
            if allow_embed and to_embed_texts and self.embedder.available:
                matrix = await asyncio.to_thread(self.embedder.embed, to_embed_texts)
                if matrix is not None and len(matrix) == len(to_embed_indices):
                    for pos, idx in enumerate(to_embed_indices):
                        embeddings[idx] = [float(x) for x in matrix[pos]]
                        embed_models[idx] = active_model
                    embedded = len(to_embed_indices)

            now = datetime.now()
            kind = derive_kind(item_doc)
            category_name = str(item_doc.get("category_name") or "").strip()
            title = str(item_doc.get("name") or "").strip()
            domains = _normalize_domains(item_doc.get("rag_domains"))
            visibility = _normalize_visibility(item_doc.get("rag_visibility"))

            new_docs: list[dict[str, Any]] = []
            for idx, chunk in enumerate(raw_chunks):
                new_docs.append(
                    {
                        "chunk_id": f"{item_id}:{idx}",
                        "item_id": item_id,
                        "chunk_index": idx,
                        "category_name": category_name,
                        "heading_path": chunk["heading_path"],
                        "title": title,
                        "source": chunk["source"],
                        "kind": kind,
                        "domains": domains,
                        "rag_visibility": visibility,
                        "text": chunk["text"],
                        "content_sha256": chunk["content_sha256"],
                        "item_revision": item_revision,
                        "embedding": embeddings[idx],
                        "embedding_model": embed_models[idx],
                        "updated_at": now,
                    }
                )

            # Upsert before pruning so concurrent readers never observe an empty window
            # and DB failures never leave stale entries promoted into the vector index.
            for idx, doc in enumerate(new_docs):
                await self._db.replace_one(
                    COLLECTION_CHUNKS,
                    {"item_id": item_id, "chunk_index": idx},
                    doc,
                    upsert=True,
                )
            deleted = await self._db.delete_many(
                COLLECTION_CHUNKS,
                {"item_id": item_id, "chunk_index": {"$gte": len(new_docs)}},
            )

            new_ids = {doc["chunk_id"] for doc in new_docs}
            stale_ids = [
                str(row["chunk_id"]) for row in existing if row.get("chunk_id") and str(row["chunk_id"]) not in new_ids
            ]
            if stale_ids:
                self._vector_index.remove_many(stale_ids)
            for doc in new_docs:
                if doc["embedding"] and doc["embedding_model"]:
                    self._vector_index.upsert(doc["chunk_id"], doc["embedding"], doc["embedding_model"])
                else:
                    self._vector_index.remove_many([doc["chunk_id"]])

            return ItemSyncStats(
                item_id=item_id,
                total_chunks=len(new_docs),
                reused_chunks=reused,
                embedded_chunks=embedded,
                deleted_chunks=deleted,
            )

    async def _delete_item_unlocked(self, item_id: str) -> ItemSyncStats:
        existing = await self._db.find(COLLECTION_CHUNKS, {"item_id": item_id})
        deleted = await self._db.delete_many(COLLECTION_CHUNKS, {"item_id": item_id})
        old_ids = [str(row["chunk_id"]) for row in existing if row.get("chunk_id")]
        if old_ids:
            self._vector_index.remove_many(old_ids)
        return ItemSyncStats(item_id=item_id, deleted_chunks=deleted)

    async def delete_item(self, item_id: str) -> int:
        async with self._item_lock(item_id):
            return (await self._delete_item_unlocked(item_id)).deleted_chunks

    async def reindex_all(self) -> dict[str, int]:
        items = await self._db.find("items")
        valid_ids = {str(item["_id"]) for item in items}
        total_chunks = 0
        reused_chunks = 0
        embedded_chunks = 0
        for item in items:
            stats = await self.sync_item(str(item["_id"]), item_doc=item, allow_embed=True)
            total_chunks += stats.total_chunks
            reused_chunks += stats.reused_chunks
            embedded_chunks += stats.embedded_chunks

        all_chunks = await self._db.find(COLLECTION_CHUNKS)
        orphan_ids = {str(row["item_id"]) for row in all_chunks if str(row.get("item_id")) not in valid_ids}
        pruned_orphans = 0
        for oid in orphan_ids:
            pruned_orphans += await self.delete_item(oid)

        return {
            "indexed_items": len(items),
            "total_chunks": total_chunks,
            "reused_chunks": reused_chunks,
            "embedded_chunks": embedded_chunks,
            "pruned_orphans": pruned_orphans,
        }

    async def status(self) -> dict[str, Any]:
        chunks = await self._db.find(COLLECTION_CHUNKS)
        item_ids = {str(row.get("item_id")) for row in chunks if row.get("item_id")}
        return {
            "indexed_items": len(item_ids),
            "total_chunks": len(chunks),
            "embedder_model": self.embedder.model_name,
            "embedder_available": self.embedder.available,
            "vector_index_size": self._vector_index.size,
        }

    async def _expand_categories(self, seeds: Sequence[str]) -> set[str]:
        if "*" in seeds:
            return {"*"}
        categories = await self._db.find("categories")
        children: dict[str, list[str]] = {}
        for cat in categories:
            parent = cat.get("parent_name")
            name = cat.get("name")
            if isinstance(parent, str) and parent and isinstance(name, str) and name:
                children.setdefault(parent, []).append(name)
        visited: set[str] = set()
        queue = deque(s.strip() for s in seeds if isinstance(s, str) and s.strip())
        while queue:
            current = queue.popleft()
            if current in visited:
                continue
            visited.add(current)
            for child in children.get(current, ()):
                if child not in visited:
                    queue.append(child)
        return visited

    async def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        score_threshold: float = 0.0,
        category_names: Sequence[str] | None = None,
        kinds: Sequence[str] = (),
        domains: Sequence[str] = (),
        external_scope: Mapping[str, Any] | None = None,
    ) -> list[RAGHit]:
        """范围预过滤 + 词法/向量双路混合召回 + 归一化打分 + 可选精排。"""
        cleaned_query = query.strip()
        if not cleaned_query or top_k <= 0:
            return []

        mongo_query: dict[str, Any] = {}
        if kinds:
            mongo_query["kind"] = {"$in": list(kinds)}
        if domains:
            mongo_query["domains"] = {"$in": list(domains)}

        if external_scope is not None:
            scope_cats = tuple(external_scope.get("categories", ()))
            require_opt_in = bool(external_scope.get("require_opt_in", False))
            if "*" in scope_cats:
                require_opt_in = True
            expanded = await self._expand_categories(scope_cats)
            if not expanded:
                return []
            if require_opt_in:
                mongo_query["rag_visibility"] = "public"
            else:
                mongo_query["rag_visibility"] = {"$in": ["inherit", "public"]}
            if "*" not in expanded:
                mongo_query["category_name"] = {"$in": sorted(expanded)}
        elif category_names:
            expanded = await self._expand_categories(category_names)
            if "*" not in expanded:
                mongo_query["category_name"] = {"$in": sorted(expanded)}

        candidates = await self._db.find(COLLECTION_CHUNKS, mongo_query)
        if not candidates:
            return []

        by_chunk_id = {str(row["chunk_id"]): row for row in candidates if row.get("chunk_id")}
        vec_active = False
        vec_scores: dict[str, float] = {}
        if self._vector_index.size > 0 and self.embedder.available:
            q_mat = await asyncio.to_thread(self.embedder.embed, [cleaned_query])
            if q_mat is not None and len(q_mat) == 1:
                vec_active = True
                vec_hits = self._vector_index.search(
                    q_mat[0],
                    self.embedder.model_name,
                    allowed_chunk_ids=set(by_chunk_id.keys()),
                    top_k=max(top_k * 4, 40),
                )
                vec_scores = dict(vec_hits)

        hits: list[RAGHit] = []
        for cid, row in by_chunk_id.items():
            lex = lexical_score(
                cleaned_query,
                str(row.get("text") or ""),
                str(row.get("title") or ""),
                str(row.get("heading_path") or ""),
            )
            if vec_active:
                vec = vec_scores.get(cid, 0.0)
                if lex <= 0.0 and vec < 0.45:
                    continue
                score = max(0.0, min(1.0, 0.65 * vec + 0.35 * lex))
            else:
                if lex <= 0.0:
                    continue
                score = lex

            if score < score_threshold:
                continue
            hits.append(
                RAGHit(
                    item_id=str(row.get("item_id") or ""),
                    chunk_id=cid,
                    chunk_index=int(row.get("chunk_index", 0)),
                    title=str(row.get("title") or ""),
                    content=str(row.get("text") or ""),
                    heading_path=str(row.get("heading_path") or ""),
                    source=str(row.get("source") or ""),
                    kind=str(row.get("kind") or ""),
                    domains=tuple(str(d) for d in (row.get("domains") or [])),
                    revision=str(row.get("item_revision") or ""),
                    score=score,
                )
            )

        hits.sort(key=lambda h: (h.score, -h.chunk_index), reverse=True)
        reranked = self._reranker.rerank(cleaned_query, hits[: max(top_k * 2, 20)])
        return reranked[:top_k]


rag_manager = RAGManager()
