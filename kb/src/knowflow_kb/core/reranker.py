"""Optional cross-encoder rerankers implementing the ``Reranker`` protocol."""

from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from knowflow_kb.core.models import Document
from knowflow_kb.core.protocols import Reranker

DEFAULT_FASTEMBED_RERANKER_MODEL = "jinaai/jina-reranker-v2-base-multilingual"
DEFAULT_RERANKER_THREADS = 2


def _sigmoid(logit: float) -> float:
    """Numerically stable sigmoid mapping any real logit into ``[0.0, 1.0]``."""
    x = float(logit)
    if x >= 0.0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


class FastEmbedReranker:
    """Lazy-loading ONNX cross-encoder reranker backed by ``fastembed``."""

    def __init__(
        self,
        model_name: str = DEFAULT_FASTEMBED_RERANKER_MODEL,
        cache_dir: str | Path | None = None,
        local_files_only: bool = False,
        threads: int | None = DEFAULT_RERANKER_THREADS,
    ) -> None:
        self._model_name = str(model_name)
        self._cache_dir = None if cache_dir is None else str(Path(cache_dir))
        self._local_files_only = bool(local_files_only)
        self._threads = threads
        self._model: Any = None
        self._lock = threading.Lock()

    @property
    def model_id(self) -> str:
        return self._model_name

    def _ensure_model_locked(self) -> Any:
        if self._model is None:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            self._model = TextCrossEncoder(
                model_name=self._model_name,
                cache_dir=self._cache_dir,
                threads=self._threads,
                local_files_only=self._local_files_only,
            )
        return self._model

    def _get_model(self) -> Any:
        model = self._model
        if model is not None:
            return model
        with self._lock:
            return self._ensure_model_locked()

    def warmup(self) -> None:
        """Eagerly load the ONNX cross-encoder model and run a probe inference."""
        model = self._get_model()
        list(model.rerank("warmup", ["warmup"]))

    def rerank(
        self,
        query: str,
        documents: Sequence[Document],
        top_k: int,
    ) -> list[tuple[str, float]]:
        if top_k <= 0 or not documents or not query.strip():
            return []
        passages = [doc.indexable_text() for doc in documents]
        model = self._get_model()
        raw_scores = list(model.rerank(query, passages))

        scored = [
            (doc.id, min(1.0, max(0.0, _sigmoid(float(raw)))))
            for doc, raw in zip(documents, raw_scores, strict=True)
        ]
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:top_k]


def create_reranker(provider: str = "none", **kwargs: Any) -> Reranker | None:
    """Factory creating a concrete ``Reranker`` from a provider name, or ``None`` when disabled.

    Supported providers: ``"none"`` (or ``"noop"`` -> returns ``None``), ``"fastembed"``.
    """
    normalized = provider.strip().lower()
    if normalized in ("none", "noop", ""):
        return None
    if normalized == "fastembed":
        model_name = (
            kwargs.get("model_name") or kwargs.get("model") or DEFAULT_FASTEMBED_RERANKER_MODEL
        )
        threads = kwargs.get("threads", DEFAULT_RERANKER_THREADS)
        return FastEmbedReranker(
            model_name=str(model_name),
            cache_dir=kwargs.get("cache_dir"),
            local_files_only=bool(kwargs.get("local_files_only", False)),
            threads=threads,
        )
    raise ValueError(
        f"Unsupported reranker provider: {provider!r} (expected one of 'none', 'fastembed')"
    )


__all__ = [
    "DEFAULT_FASTEMBED_RERANKER_MODEL",
    "DEFAULT_RERANKER_THREADS",
    "FastEmbedReranker",
    "create_reranker",
]
