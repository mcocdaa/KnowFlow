"""Embedding providers implementing the consumer-agnostic ``Embedder`` protocol."""

from __future__ import annotations

import hashlib
import struct
import threading
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from knowflow_kb.core.protocols import Embedder
from knowflow_kb.core.tokenizer import tokenize_for_index

DEFAULT_FASTEMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_FASTEMBED_THREADS = 2


def _l2_normalize_matrix(matrix: np.ndarray) -> np.ndarray:
    """Return a C-contiguous L2-normalized float32 2D matrix (zero rows stay zero)."""
    arr = np.ascontiguousarray(matrix, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D embedding matrix, got shape {arr.shape}")
    if arr.shape[0] == 0 or arr.shape[1] == 0:
        return arr
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    safe_norms = np.where(norms > 1e-12, norms, 1.0).astype(np.float32)
    normalized = arr / safe_norms
    zero_mask = (norms <= 1e-12).reshape(-1)
    if np.any(zero_mask):
        normalized[zero_mask] = 0.0
    return np.ascontiguousarray(normalized, dtype=np.float32)


def _l2_normalize_vector(vector: np.ndarray) -> np.ndarray:
    """Return a C-contiguous L2-normalized float32 1D vector (zero stays zero)."""
    arr = np.ascontiguousarray(vector, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return arr
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        return np.zeros_like(arr, dtype=np.float32)
    return np.ascontiguousarray(arr / np.float32(norm), dtype=np.float32)


class NullEmbedder:
    """No-op embedder (default dimension 0) for pure lexical-only snapshots and tests."""

    def __init__(self, model_id: str = "none", dimension: int = 0) -> None:
        if dimension < 0:
            raise ValueError(f"NullEmbedder.dimension must be >= 0, got {dimension}")
        self._model_id = str(model_id)
        self._dimension = int(dimension)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dimension(self) -> int:
        return self._dimension

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        return np.zeros((len(texts), self._dimension), dtype=np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        del text
        return np.zeros((self._dimension,), dtype=np.float32)


class HashingEmbedder:
    """Deterministic signed feature-hashing embedder over tokens and character n-grams.

    Requires zero external model downloads, runs in microseconds on CPU, and
    produces cross-process deterministic L2-normalized float32 vectors suitable
    for unit tests and offline fallback.
    """

    def __init__(self, dimension: int = 256, model_id: str | None = None) -> None:
        if dimension < 1:
            raise ValueError(f"HashingEmbedder.dimension must be >= 1, got {dimension}")
        self._dimension = int(dimension)
        self._model_id = f"hashing-{self._dimension}" if model_id is None else str(model_id)

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dimension(self) -> int:
        return self._dimension

    def _encode_single(self, text: str) -> np.ndarray:
        vec = np.zeros((self._dimension,), dtype=np.float32)
        if not text or not text.strip():
            return vec

        tokens = tokenize_for_index(text).split()
        for tok in tokens:
            weight = 2.0 if ("_" in tok or "." in tok or "-" in tok or not tok.isascii()) else 1.5
            self._accumulate(vec, f"t:{tok}", weight)

        compact = " ".join(unicodedata.normalize("NFKC", text).lower().split())
        if len(compact) >= 3:
            padded = f" {compact} "
            limit = min(len(padded), 2048)
            for n in (3, 4):
                for idx in range(limit - n + 1):
                    gram = padded[idx : idx + n]
                    if gram.strip():
                        self._accumulate(vec, f"c{n}:{gram}", 0.5)

        return _l2_normalize_vector(vec)

    def _accumulate(self, vec: np.ndarray, feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        val = struct.unpack("<Q", digest)[0]
        bucket = val % self._dimension
        sign = 1.0 if ((val >> 32) & 1) == 0 else -1.0
        vec[bucket] += np.float32(sign * weight)

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self._dimension), dtype=np.float32)
        rows = [self._encode_single(text) for text in texts]
        return np.ascontiguousarray(np.vstack(rows), dtype=np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._encode_single(text)


class FastEmbedProvider:
    """Lazy-loading CPU ONNX embedder backed by ``fastembed.TextEmbedding``."""

    def __init__(
        self,
        model_name: str = DEFAULT_FASTEMBED_MODEL,
        cache_dir: str | Path | None = None,
        local_files_only: bool = False,
        threads: int | None = DEFAULT_FASTEMBED_THREADS,
    ) -> None:
        self._model_name = str(model_name)
        self._cache_dir = None if cache_dir is None else str(Path(cache_dir))
        self._local_files_only = bool(local_files_only)
        self._threads = threads
        self._model: Any = None
        self._dimension: int | None = None
        self._lock = threading.Lock()

    @property
    def model_id(self) -> str:
        return self._model_name

    @property
    def dimension(self) -> int:
        if self._dimension is not None:
            return self._dimension
        # Try registry lookup first to avoid triggering eager model downloads.
        try:
            from fastembed import TextEmbedding

            for info in TextEmbedding.list_supported_models():
                if info.get("model") == self._model_name and "dim" in info:
                    self._dimension = int(info["dim"])
                    return self._dimension
        except Exception:
            pass

        probe = self.embed_query("dimension probe")
        self._dimension = int(probe.shape[0])
        return self._dimension

    def _ensure_model_locked(self) -> Any:
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(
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
        """Eagerly load the ONNX embedding model and run a probe inference."""
        model = self._get_model()
        query_fn = getattr(model, "query_embed", None) or model.embed
        vectors = list(query_fn(["warmup"]))
        if vectors:
            vec = _l2_normalize_vector(np.asarray(vectors[0], dtype=np.float32))
            self._dimension = int(vec.shape[0])

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimension), dtype=np.float32)
        model = self._get_model()
        embed_fn = getattr(model, "passage_embed", None) or model.embed
        vectors = list(embed_fn(list(texts)))
        arr = _l2_normalize_matrix(np.asarray(vectors, dtype=np.float32))
        self._dimension = int(arr.shape[1])
        return arr

    def embed_query(self, text: str) -> np.ndarray:
        model = self._get_model()
        query_fn = getattr(model, "query_embed", None) or model.embed
        vectors = list(query_fn([text]))
        vec = _l2_normalize_vector(np.asarray(vectors[0], dtype=np.float32))
        self._dimension = int(vec.shape[0])
        return vec


class HttpOpenAIEmbedder:
    """OpenAI-compatible ``/v1/embeddings`` HTTP embedder using ``httpx``."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 5.0,
        *,
        dimension: int | None = None,
        transport: Any = None,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("HttpOpenAIEmbedder.base_url must be non-empty")
        if not model or not model.strip():
            raise ValueError("HttpOpenAIEmbedder.model must be non-empty")
        self._endpoint = self._resolve_endpoint(base_url)
        self._model = str(model)
        self._api_key = api_key
        self._timeout = float(timeout)
        self._dimension = dimension
        self._transport = transport
        self._client: Any = None
        self._lock = threading.Lock()

    @staticmethod
    def _resolve_endpoint(base_url: str) -> str:
        clean = base_url.strip().rstrip("/")
        if clean.endswith("/embeddings"):
            return clean
        if clean.endswith("/v1"):
            return f"{clean}/embeddings"
        return f"{clean}/v1/embeddings"

    @property
    def model_id(self) -> str:
        return self._model

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            probe = self.embed_query("dimension probe")
            self._dimension = int(probe.shape[0])
        return self._dimension

    def _get_client(self) -> Any:
        with self._lock:
            if self._client is None:
                import httpx

                headers = {"Content-Type": "application/json"}
                if self._api_key:
                    headers["Authorization"] = f"Bearer {self._api_key}"
                kwargs: dict[str, Any] = {"timeout": self._timeout, "headers": headers}
                if self._transport is not None:
                    kwargs["transport"] = self._transport
                self._client = httpx.Client(**kwargs)
            return self._client

    def _request_embeddings(self, texts: Sequence[str]) -> np.ndarray:
        client = self._get_client()
        response = client.post(
            self._endpoint,
            json={"model": self._model, "input": list(texts)},
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            raise ValueError(
                f"Embedding server returned invalid data count: expected {len(texts)}, "
                f"got {len(data) if isinstance(data, list) else type(data).__name__}"
            )
        ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
        matrix = np.asarray([item["embedding"] for item in ordered], dtype=np.float32)
        normalized = _l2_normalize_matrix(matrix)
        self._dimension = int(normalized.shape[1])
        return normalized

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            dim = self._dimension if self._dimension is not None else 0
            return np.zeros((0, dim), dtype=np.float32)
        return self._request_embeddings(texts)

    def embed_query(self, text: str) -> np.ndarray:
        matrix = self._request_embeddings([text])
        return np.ascontiguousarray(matrix[0], dtype=np.float32)

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None


def create_embedder(provider: str = "fastembed", **kwargs: Any) -> Embedder:
    """Factory creating a concrete ``Embedder`` from a provider name.

    Supported providers: ``"fastembed"``, ``"openai_http"``, ``"hashing"``, ``"none"``.
    """
    normalized = provider.strip().lower()
    if normalized == "none":
        return NullEmbedder(
            model_id=kwargs.get("model_id", "none"),
            dimension=int(kwargs.get("dimension", 0)),
        )
    if normalized == "hashing":
        dim = int(kwargs.get("dimension", 256))
        model_id = kwargs.get("model_id") or kwargs.get("model") or kwargs.get("model_name")
        return HashingEmbedder(dimension=dim, model_id=model_id)
    if normalized == "fastembed":
        model_name = kwargs.get("model_name") or kwargs.get("model") or DEFAULT_FASTEMBED_MODEL
        threads = kwargs.get("threads", DEFAULT_FASTEMBED_THREADS)
        return FastEmbedProvider(
            model_name=model_name,
            cache_dir=kwargs.get("cache_dir"),
            local_files_only=bool(kwargs.get("local_files_only", False)),
            threads=threads,
        )
    if normalized == "openai_http":
        base_url = kwargs.get("base_url")
        model = kwargs.get("model") or kwargs.get("model_name")
        if not base_url:
            raise ValueError("openai_http embedder requires 'base_url'")
        if not model:
            raise ValueError("openai_http embedder requires 'model'")
        return HttpOpenAIEmbedder(
            base_url=str(base_url),
            model=str(model),
            api_key=kwargs.get("api_key"),
            timeout=float(kwargs.get("timeout", 5.0)),
            dimension=kwargs.get("dimension"),
            transport=kwargs.get("transport"),
        )
    raise ValueError(
        f"Unsupported embedder provider: {provider!r} "
        "(expected one of 'fastembed', 'openai_http', 'hashing', 'none')"
    )


__all__ = [
    "DEFAULT_FASTEMBED_MODEL",
    "DEFAULT_FASTEMBED_THREADS",
    "FastEmbedProvider",
    "HashingEmbedder",
    "HttpOpenAIEmbedder",
    "NullEmbedder",
    "create_embedder",
]
