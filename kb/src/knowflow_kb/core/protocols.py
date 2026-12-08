"""Pure typing.Protocol contracts decoupling core retrieval from adapters and runtimes."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import numpy as np

from knowflow_kb.core.models import (
    Document,
    SearchQuery,
    SearchResult,
    SnapshotManifest,
)


@runtime_checkable
class Embedder(Protocol):
    """Text embedding provider returning L2-normalized float32 vectors."""

    @property
    def model_id(self) -> str:
        """Stable identifier for the embedding model."""
        ...

    @property
    def dimension(self) -> int:
        """Output vector dimensionality (0 indicates lexical-only/no-op embedder)."""
        ...

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        """Encode a batch of documents into an L2-normalized ``(N, D)`` float32 array.

        Args:
            texts: Document texts to embed.

        Returns:
            Contiguous float32 ndarray of shape ``(len(texts), dimension)``.
        """
        ...

    def embed_query(self, text: str) -> np.ndarray:
        """Encode a single search query into an L2-normalized ``(D,)`` float32 vector.

        Args:
            text: Query string to embed.

        Returns:
            Contiguous float32 ndarray of shape ``(dimension,)``.
        """
        ...


@runtime_checkable
class Reranker(Protocol):
    """Optional cross-encoder reranker over a candidate document pool."""

    def rerank(
        self,
        query: str,
        documents: Sequence[Document],
        top_k: int,
    ) -> Sequence[tuple[str, float]]:
        """Score candidate documents against ``query``.

        Args:
            query: Raw user or system query text.
            documents: Candidate documents to rerank.
            top_k: Maximum number of scored results to return.

        Returns:
            Sequence of ``(doc_id, score)`` pairs sorted descending with scores in ``[0.0, 1.0]``.
        """
        ...


@runtime_checkable
class SnapshotHandle(Protocol):
    """Read-only handle to a single immutable, verified KB snapshot revision."""

    @property
    def manifest(self) -> SnapshotManifest:
        """Immutable metadata and integrity checksums for this snapshot."""
        ...

    def get_document(self, doc_id: str) -> Document | None:
        """Fetch a single document (including L2 detail payload) by ID.

        Args:
            doc_id: Unique document identifier.

        Returns:
            Matching ``Document``, or ``None`` if absent.
        """
        ...

    def get_documents_summary(self, doc_ids: Sequence[str]) -> dict[str, Document]:
        """Batch-fetch L1 document summaries (omitting L2 ``detail_payload``) by IDs.

        Args:
            doc_ids: Sequence of document identifiers to fetch.

        Returns:
            Mapping from found ``doc_id`` to ``Document`` with ``detail_payload={}``.
        """
        ...

    def iter_documents(self) -> Iterator[Document]:
        """Yield all documents stored in this snapshot in deterministic order."""
        ...

    def filter_doc_ids(
        self,
        kinds: Sequence[str] = (),
        facets: Mapping[str, Sequence[str]] | None = None,
    ) -> set[str] | None:
        """Resolve document IDs matching kind and facet filters.

        Semantics: OR within ``kinds`` and within a single facet key; AND across
        ``kinds`` and distinct facet keys.

        Args:
            kinds: Optional allowed document kinds (empty means unrestricted).
            facets: Optional mapping from facet name to allowed values (empty means unrestricted).

        Returns:
            ``None`` when no filters are active (all documents allowed); otherwise
            the exact set of matching document IDs (possibly empty).
        """
        ...

    def search_lexical(
        self,
        query_text: str,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        """Run lexical search over indexed documents.

        Args:
            query_text: Raw query string to normalize and match.
            limit: Maximum number of candidate hits to return.
            allowed_doc_ids: Optional pre-filtered set of eligible document IDs.

        Returns:
            Sequence of ``(doc_id, raw_score)`` sorted descending where ``raw_score >= 0.0``.
        """
        ...

    def search_dense(
        self,
        query_vector: np.ndarray,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        """Run cosine-similarity search against L2-normalized document vectors.

        Args:
            query_vector: 1D L2-normalized float32 query embedding.
            limit: Maximum number of candidate hits to return.
            allowed_doc_ids: Optional pre-filtered set of eligible document IDs.

        Returns:
            Sequence of ``(doc_id, cosine_similarity)`` sorted descending, or empty
            if the snapshot has no dense vectors.
        """
        ...

    def close(self) -> None:
        """Release underlying file descriptors, SQLite connections, and memory maps."""
        ...


@runtime_checkable
class SnapshotManagerProtocol(Protocol):
    """Lifecycle manager providing atomic hot-reload and ref-counted snapshot access."""

    def current(self) -> SnapshotHandle | None:
        """Return the active snapshot handle without pinning, or ``None`` if unloaded."""
        ...

    def acquire(self) -> AbstractContextManager[SnapshotHandle | None]:
        """Pin the active snapshot for the duration of a request.

        Increments the handle reference count on entry and decrements on exit so
        a superseded snapshot is never closed while in-flight requests read from it.
        """
        ...

    def reload(self) -> bool:
        """Check for a newer revision, validate it, and atomically swap if changed.

        Returns:
            ``True`` if the active snapshot revision changed, ``False`` otherwise.
        """
        ...

    def status(self) -> Mapping[str, Any]:
        """Return structured readiness and reload telemetry for probes and diagnostics."""
        ...

    def close(self) -> None:
        """Shut down background watchers and release all open or retired handles."""
        ...


SnapshotStore = SnapshotManagerProtocol


@runtime_checkable
class SnapshotSource(Protocol):
    """Pluggable backend that discovers or synchronizes immutable snapshot revisions."""

    def sync_latest(self, local_root: Path) -> str | None:
        """Ensure the latest snapshot revision is present locally under ``local_root``.

        Args:
            local_root: Local snapshot root directory holding ``revisions/<rev>/`` and ``CURRENT``.

        Returns:
            Latest revision ID ready to open under ``local_root``, or ``None`` if none exists.
        """
        ...


@runtime_checkable
class RetrieverProtocol(Protocol):
    """Stateless retrieval strategy executing a query against a pinned snapshot."""

    def search(self, snapshot: SnapshotHandle, query: SearchQuery) -> SearchResult:
        """Execute hybrid search and return calibrated, filtered hits.

        Args:
            snapshot: Pinned read-only snapshot handle.
            query: Generic search parameters and filter criteria.

        Returns:
            ``SearchResult`` tagged with snapshot ``kb_id`` and ``kb_revision``.
        """
        ...


@runtime_checkable
class DocumentSource(Protocol):
    """Pluggable corpus adapter producing generic ``Document`` records for ingestion."""

    def iter_documents(self) -> Iterator[Document]:
        """Yield generic ``Document`` instances from a concrete upstream source."""
        ...


@runtime_checkable
class RouteAdapter(Protocol):
    """Pluggable HTTP route adapter projecting consumer wire protocols onto core services.

    Typed without framework imports so ``core`` remains independent of HTTP frameworks.
    """

    @property
    def name(self) -> str:
        """Unique adapter name used for configuration and observability."""
        ...

    def register(
        self,
        app: Any,
        manager: SnapshotManagerProtocol,
        retriever: RetrieverProtocol,
    ) -> None:
        """Mount consumer-specific routes onto the headless server application.

        Args:
            app: Server application instance (e.g. FastAPI app).
            manager: Ref-counted snapshot manager providing pinned snapshot handles.
            retriever: Hybrid retriever executing ``SearchQuery`` requests.
        """
        ...


__all__ = [
    "DocumentSource",
    "Embedder",
    "Reranker",
    "RetrieverProtocol",
    "RouteAdapter",
    "SnapshotHandle",
    "SnapshotManagerProtocol",
    "SnapshotSource",
    "SnapshotStore",
]
