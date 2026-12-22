# @file backend/rag/protocols.py
# @brief 原生 RAG 核心数据结构与可插拔协议定义

from __future__ import annotations

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import numpy as np


@dataclass(frozen=True, slots=True)
class ExtractedSection:
    heading_path: str
    text: str
    source: str = ""


@dataclass(frozen=True, slots=True)
class ChunkRecord:
    chunk_id: str
    item_id: str
    chunk_index: int
    heading_path: str
    title: str
    source: str
    kind: str
    category_name: str
    domains: tuple[str, ...]
    visibility: str
    text: str
    content_sha256: str
    item_revision: str
    embedding: tuple[float, ...] = field(default=(), repr=False)
    embedding_model: str = ""


@dataclass(frozen=True, slots=True)
class RAGHit:
    item_id: str
    chunk_id: str
    chunk_index: int
    title: str
    content: str
    heading_path: str
    source: str
    kind: str
    domains: tuple[str, ...]
    revision: str
    score: float


@dataclass(frozen=True, slots=True)
class ItemSyncStats:
    item_id: str
    total_chunks: int = 0
    reused_chunks: int = 0
    embedded_chunks: int = 0
    deleted_chunks: int = 0


class TextExtractor(Protocol):
    def supports(self, path: Path, mime_type: str) -> bool: ...

    def extract(self, path: Path, source: str) -> list[ExtractedSection]: ...


class Embedder(Protocol):
    @property
    def model_name(self) -> str: ...

    @property
    def available(self) -> bool: ...

    def embed(self, texts: Sequence[str]) -> np.ndarray | None: ...


class VectorIndex(Protocol):
    @property
    def size(self) -> int: ...

    def upsert(self, chunk_id: str, vector: Sequence[float], model_name: str) -> None: ...

    def remove_many(self, chunk_ids: Sequence[str]) -> None: ...

    def clear(self) -> None: ...

    def search(
        self,
        query_vector: np.ndarray,
        model_name: str,
        *,
        allowed_chunk_ids: AbstractSet[str] | None = None,
        top_k: int = 20,
    ) -> list[tuple[str, float]]: ...


class Reranker(Protocol):
    def rerank(self, query: str, hits: Sequence[RAGHit]) -> list[RAGHit]: ...
