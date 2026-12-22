# @file backend/rag/__init__.py
# @brief 原生 RAG 核心包（协议、抽取切片、可插拔向量与词法后端）

from .protocols import (
    ChunkRecord,
    Embedder,
    ExtractedSection,
    ItemSyncStats,
    RAGHit,
    Reranker,
    TextExtractor,
    VectorIndex,
)

__all__ = [
    "ChunkRecord",
    "Embedder",
    "ExtractedSection",
    "ItemSyncStats",
    "RAGHit",
    "Reranker",
    "TextExtractor",
    "VectorIndex",
]
