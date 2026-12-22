# @file backend/rag/backends.py
# @brief 可插拔 Embedder、进程内向量索引与词法混合评分实现

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Sequence
from collections.abc import Set as AbstractSet

import httpx
import numpy as np

from config.settings import RAG_EMBEDDER, RAG_EMBEDDING_API_KEY, RAG_EMBEDDING_BASE_URL, RAG_EMBEDDING_MODEL

from .protocols import Embedder, RAGHit

logger = logging.getLogger(__name__)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_RETRY_COOLDOWN_SECONDS = 60.0

BILINGUAL_SEARCH_ALIASES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("architecture", "arch"), ("架构", "架构设计")),
    (("design", "specification", "spec"), ("设计", "说明书", "规格")),
    (("standard", "standards", "r&d"), ("规范", "研发规范")),
    (("skill", "skills"), ("技能", "SKILL")),
    (("handbook", "manual", "guide"), ("手册", "指南")),
    (("whitepaper",), ("白皮书",)),
    (("product",), ("产品",)),
    (("inference", "semantic", "offline"), ("推理", "语义", "离线")),
    (("vector", "embedding", "fastembed"), ("向量", "向量检索")),
    (("backend", "core"), ("后端", "核心")),
    (("config", "configuration", "production"), ("配置", "生产环境")),
    (("operations", "devops", "ops"), ("运维",)),
    (("custom",), ("自定义",)),
    (("attention", "paged", "memory"), ("注意力", "分页", "显存")),
    (("pipeline", "kernel", "async"), ("流水线", "算子", "异步")),
)


def expand_bilingual_terms(query: str) -> list[str]:
    """将中英文检索词双向扩展为同义词列表，使双语词法检索均可命中。"""
    cleaned = query.strip()
    if not cleaned:
        return []
    terms: list[str] = [cleaned]
    lowered = cleaned.lower()
    tokens = [tok for tok in re.split(r"[\s_\-./]+", lowered) if tok]
    for en_group, zh_group in BILINGUAL_SEARCH_ALIASES:
        en_matched = any(
            lowered == en_kw
            or (len(lowered) >= 3 and (lowered in en_kw or en_kw in lowered))
            or any(tok == en_kw or (len(tok) >= 3 and tok in en_kw) for tok in tokens)
            for en_kw in en_group
        )
        zh_matched = any(zh_kw in cleaned or cleaned in zh_kw for zh_kw in zh_group)
        if en_matched:
            for zh_kw in zh_group:
                if zh_kw not in terms:
                    terms.append(zh_kw)
        if zh_matched:
            for en_kw in en_group:
                if en_kw not in terms:
                    terms.append(en_kw)
    return terms


def _normalize_rows(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.maximum(norms, 1e-9)


class NoopEmbedder:
    """仅词法检索占位实现（RAG_EMBEDDER=none）。"""

    @property
    def model_name(self) -> str:
        return "none"

    @property
    def available(self) -> bool:
        return False

    def embed(self, texts: Sequence[str]) -> np.ndarray | None:
        return None


class FastEmbedEmbedder:
    """懒加载本地 fastembed 模型；不可用或离线失败时平滑降级为词法检索。"""

    def __init__(
        self, model_name: str = "BAAI/bge-small-zh-v1.5", retry_cooldown_seconds: float = _RETRY_COOLDOWN_SECONDS
    ) -> None:
        self._model_name = model_name
        self._retry_cooldown = max(0.0, retry_cooldown_seconds)
        self._model = None
        self._retry_after = 0.0
        self._lock = threading.Lock()

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def available(self) -> bool:
        return self._model is not None or time.monotonic() >= self._retry_after

    def _ensure_model(self):
        if self._model is not None:
            return self._model
        if time.monotonic() < self._retry_after:
            return None
        with self._lock:
            if self._model is not None:
                return self._model
            if time.monotonic() < self._retry_after:
                return None
            try:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(model_name=self._model_name)
                self._retry_after = 0.0
            except Exception as exc:
                logger.warning(
                    "fastembed 初始化失败，冷却 %.0fs 后可重试 (%s): %s", self._retry_cooldown, self._model_name, exc
                )
                self._retry_after = time.monotonic() + self._retry_cooldown
                return None
        return self._model

    def embed(self, texts: Sequence[str]) -> np.ndarray | None:
        if not texts:
            return np.empty((0, 0), dtype=np.float32)
        model = self._ensure_model()
        if model is None:
            return None
        try:
            vectors = np.asarray(list(model.embed(list(texts))), dtype=np.float32)
            if vectors.ndim != 2 or vectors.shape[0] != len(texts):
                return None
            return _normalize_rows(vectors)
        except Exception as exc:
            logger.warning("fastembed 推理失败 (%s): %s", self._model_name, exc)
            return None


class OpenAICompatibleEmbedder:
    """可选 OpenAI 兼容 /embeddings 远程向量服务适配器。"""

    def __init__(self, base_url: str, api_key: str, model_name: str, timeout: float = 30.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model_name = model_name
        self._timeout = timeout

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def available(self) -> bool:
        return bool(self._base_url and self._model_name)

    def embed(self, texts: Sequence[str]) -> np.ndarray | None:
        if not texts or not self.available:
            return None
        url = self._base_url if self._base_url.endswith("/embeddings") else f"{self._base_url}/embeddings"
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            with httpx.Client(timeout=self._timeout) as client:
                resp = client.post(url, headers=headers, json={"model": self._model_name, "input": list(texts)})
            if resp.status_code != 200:
                logger.warning("远程 Embedding 接口返回异常状态: %s", resp.status_code)
                return None
            data = resp.json().get("data", [])
            data.sort(key=lambda row: row.get("index", 0))
            vectors = np.asarray([row["embedding"] for row in data], dtype=np.float32)
            if vectors.ndim != 2 or vectors.shape[0] != len(texts):
                return None
            return _normalize_rows(vectors)
        except Exception as exc:
            logger.warning("远程 Embedding 调用失败: %s", exc)
            return None


class InMemoryVectorIndex:
    """线程安全进程内 NumPy 向量索引，支持按 chunk_id 集合预过滤与模型隔离。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._vectors: dict[str, tuple[str, np.ndarray]] = {}

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._vectors)

    def upsert(self, chunk_id: str, vector: Sequence[float], model_name: str) -> None:
        if not vector or not model_name:
            return
        arr = np.asarray(vector, dtype=np.float32)
        norm = float(np.linalg.norm(arr))
        if arr.ndim != 1 or norm <= 1e-9 or not np.all(np.isfinite(arr)):
            return
        with self._lock:
            self._vectors[chunk_id] = (model_name, arr / norm)

    def remove_many(self, chunk_ids: Sequence[str]) -> None:
        with self._lock:
            for chunk_id in chunk_ids:
                self._vectors.pop(chunk_id, None)

    def clear(self) -> None:
        with self._lock:
            self._vectors.clear()

    def search(
        self,
        query_vector: np.ndarray,
        model_name: str,
        *,
        allowed_chunk_ids: AbstractSet[str] | None = None,
        top_k: int = 20,
    ) -> list[tuple[str, float]]:
        q = np.asarray(query_vector, dtype=np.float32).reshape(-1)
        q_norm = float(np.linalg.norm(q))
        if q_norm <= 1e-9 or not np.all(np.isfinite(q)):
            return []
        q = q / q_norm
        with self._lock:
            keys = allowed_chunk_ids if allowed_chunk_ids is not None else self._vectors.keys()
            matched_ids: list[str] = []
            rows: list[np.ndarray] = []
            for cid in keys:
                entry = self._vectors.get(cid)
                if entry is None:
                    continue
                entry_model, vec = entry
                if entry_model == model_name and vec.shape == q.shape:
                    matched_ids.append(cid)
                    rows.append(vec)
        if not rows:
            return []
        matrix = np.vstack(rows)
        scores = matrix @ q
        order = np.argsort(scores)[::-1][:top_k]
        return [(matched_ids[i], max(0.0, min(1.0, float(scores[i])))) for i in order]


class NoopReranker:
    def rerank(self, query: str, hits: Sequence[RAGHit]) -> list[RAGHit]:
        return list(hits)


def _query_terms(query: str) -> list[str]:
    lowered = query.lower().strip()
    terms: list[str] = []
    for tok in _TOKEN_RE.findall(lowered):
        if _CJK_RE.fullmatch(tok):
            if len(tok) == 1:
                terms.append(tok)
            else:
                terms.extend(tok[i : i + 2] for i in range(len(tok) - 1))
        elif len(tok) >= 2:
            terms.append(tok)
    return list(dict.fromkeys(terms))


def _single_lexical_score(q: str, combined: str, head: str, body: str) -> float:
    raw = 0.0
    if q in head:
        raw += 2.2
    elif q in body:
        raw += 1.5

    terms = _query_terms(q)
    if terms:
        body_hits = sum(1 for term in terms if term in combined)
        head_hits = sum(1 for term in terms if term in head)
        raw += 1.8 * (body_hits / len(terms)) + 0.8 * (head_hits / len(terms))

    if raw <= 0.0:
        return 0.0
    return min(1.0, raw / (1.0 + raw))


def lexical_score(query: str, text: str, title: str = "", heading_path: str = "") -> float:
    """中英文混合词法打分（含双向同义词扩展、短语与标题/章节加权），归一化到 [0, 1]。"""
    cleaned = query.strip()
    if not cleaned:
        return 0.0
    body = text.lower()
    head = f"{title} {heading_path}".lower()
    combined = f"{head} {body}"

    best = _single_lexical_score(cleaned.lower(), combined, head, body)
    for variant in expand_bilingual_terms(cleaned)[1:]:
        candidate = _single_lexical_score(variant.lower(), combined, head, body) * 0.92
        if candidate > best:
            best = candidate
    return best


def create_embedder_from_settings() -> Embedder:
    if RAG_EMBEDDER == "none":
        return NoopEmbedder()
    if RAG_EMBEDDER == "openai":
        return OpenAICompatibleEmbedder(
            base_url=RAG_EMBEDDING_BASE_URL,
            api_key=RAG_EMBEDDING_API_KEY,
            model_name=RAG_EMBEDDING_MODEL,
        )
    return FastEmbedEmbedder(model_name=RAG_EMBEDDING_MODEL)
