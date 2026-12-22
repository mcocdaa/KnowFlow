"""Headless FastAPI application factory and dynamic route-adapter loader."""

from __future__ import annotations

import importlib
import logging
import math
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from knowflow_kb import __version__
from knowflow_kb.core.models import (
    DEFAULT_MIN_SCORE,
    DEFAULT_TOP_K,
    PROFILE_RECALL,
    RetrievalProfile,
    SearchQuery,
)
from knowflow_kb.core.protocols import (
    RetrieverProtocol,
    RouteAdapter,
    SnapshotManagerProtocol,
)
from knowflow_kb.server.auth import BearerAuthDependency
from knowflow_kb.server.config import ServerSettings

logger = logging.getLogger(__name__)

APP_TITLE = "KnowFlow Headless KB"
DEFAULT_ADAPTER_FACTORY = "create_adapter"
MAX_DOCUMENT_TOP_K = 100
MIN_SCORE_BOUND = 0.0
MAX_SCORE_BOUND = 1.0


class DocumentSearchRequest(BaseModel):
    """Generic KnowFlow document search payload."""

    query: str
    profile: RetrievalProfile = PROFILE_RECALL
    kinds: list[str] = Field(default_factory=list)
    facets: dict[str, list[str]] = Field(default_factory=dict)
    top_k: int = Field(default=DEFAULT_TOP_K, ge=1, le=MAX_DOCUMENT_TOP_K)
    min_score: float = Field(default=DEFAULT_MIN_SCORE, ge=MIN_SCORE_BOUND, le=MAX_SCORE_BOUND)
    include_detail: bool = False


def _clamp_score(raw: float) -> float:
    value = float(raw)
    if not math.isfinite(value):
        return MIN_SCORE_BOUND
    return max(MIN_SCORE_BOUND, min(MAX_SCORE_BOUND, value))


def _resolve_component(explicit: Any, retriever: Any, attr_names: tuple[str, ...]) -> Any:
    if explicit is not None:
        return explicit
    for attr in attr_names:
        candidate = getattr(retriever, attr, None)
        if candidate is not None:
            return candidate
    return None


def _snapshot_summary(manager: SnapshotManagerProtocol) -> dict[str, Any]:
    """Extract normalized readiness and manifest summary fields from a manager."""
    raw_status = dict(manager.status() or {})
    current = manager.current()

    kb_id = str(current.manifest.kb_id or "") if current is not None else ""
    kb_revision = str(current.manifest.kb_revision or "") if current is not None else ""
    entry_count = int(current.manifest.entry_count) if current is not None else 0

    if raw_status.get("kb_id") is not None and not kb_id:
        kb_id = str(raw_status["kb_id"])
    if raw_status.get("kb_revision") is not None and not kb_revision:
        kb_revision = str(raw_status["kb_revision"])
    if raw_status.get("entry_count") is not None and current is None:
        entry_count = int(raw_status["entry_count"])

    ready = bool(raw_status["ready"]) if "ready" in raw_status else (current is not None)
    summary: dict[str, Any] = {
        "kb_id": kb_id,
        "kb_revision": kb_revision,
        "entry_count": entry_count,
        "ready": ready,
    }
    if raw_status.get("error"):
        summary["error"] = str(raw_status["error"])
    return summary


def _check_embedder_compatibility(
    manager: SnapshotManagerProtocol,
    retriever: RetrieverProtocol,
) -> tuple[bool, str | None]:
    compat_fn = getattr(retriever, "is_embedder_compatible", None)
    current = manager.current()
    if not callable(compat_fn) or current is None:
        return True, None
    compatible, reason = compat_fn(current)
    return bool(compatible), None if reason is None else str(reason)


def _warmup_components(
    app_instance: FastAPI,
    components: Sequence[tuple[str, Any]],
) -> None:
    app_instance.state.embedder_ready = True
    app_instance.state.embedder_error = None
    for label, component in components:
        warmup_fn = getattr(component, "warmup", None)
        if not callable(warmup_fn):
            continue
        try:
            warmup_fn()
        except Exception as exc:
            logger.exception("Startup warmup failed for %s", label)
            app_instance.state.embedder_ready = False
            app_instance.state.embedder_error = f"{label}: {type(exc).__name__}: {exc}"
            return


def _close_components(components: Sequence[tuple[str, Any]]) -> None:
    for label, component in components:
        close_fn = getattr(component, "close", None)
        if not callable(close_fn):
            continue
        try:
            close_fn()
        except Exception:
            logger.exception("Failed closing %s during shutdown", label)


def load_adapters(specs: Sequence[str]) -> list[RouteAdapter]:
    """Dynamically load route adapters from module specifications.

    Each specification may be a dotted module path (``pkg.mod``, invoking its
    ``create_adapter()`` factory) or ``pkg.mod:attr`` (invoking ``attr()`` if
    callable, otherwise using ``attr`` directly).

    Args:
        specs: Sequence of module specifications to import.

    Returns:
        Ordered list of validated ``RouteAdapter`` instances.
    """
    loaded: list[RouteAdapter] = []
    seen_names: set[str] = set()

    for raw_spec in specs:
        spec = raw_spec.strip()
        if not spec:
            continue
        module_path, separator, attr_name = spec.partition(":")
        factory_name = attr_name.strip() if separator else DEFAULT_ADAPTER_FACTORY
        module = importlib.import_module(module_path.strip())
        if not hasattr(module, factory_name):
            raise AttributeError(f"Adapter module {module_path!r} does not define {factory_name!r}")
        target = getattr(module, factory_name)
        adapter = target() if callable(target) else target
        if not isinstance(adapter, RouteAdapter):
            raise TypeError(
                f"Object loaded from {spec!r} ({type(adapter).__name__}) "
                "does not satisfy the RouteAdapter protocol"
            )
        if adapter.name in seen_names:
            raise ValueError(f"Duplicate route adapter name {adapter.name!r}")
        seen_names.add(adapter.name)
        loaded.append(adapter)
        logger.info("Loaded route adapter %r from %s", adapter.name, spec)
    return loaded


def create_app(
    manager: SnapshotManagerProtocol,
    retriever: RetrieverProtocol,
    *,
    auth_token: str | None = None,
    admin_token: str | None = None,
    adapters: Sequence[RouteAdapter] = (),
    start_watcher: bool = True,
    enable_admin_reload: bool = False,
    embedder: Any = None,
    reranker: Any = None,
    warmup_on_startup: bool = True,
) -> FastAPI:
    """Create the headless KnowFlow KB FastAPI application.

    Args:
        manager: Ref-counted snapshot manager providing pinned snapshot handles.
        retriever: Hybrid retriever executing ``SearchQuery`` requests.
        auth_token: Optional Bearer token protecting read/search endpoints.
        admin_token: Optional Bearer token enabling and protecting ``/v1/admin/reload``.
        adapters: Pluggable ``RouteAdapter`` instances to register on the app.
        start_watcher: Manage watcher, manager close, and embedder/reranker close in lifespan.
        enable_admin_reload: Opt-in allowing ``/v1/admin/reload`` without ``admin_token``.
        embedder: Optional embedder handle for startup warmup and teardown close.
        reranker: Optional reranker handle for startup warmup and teardown close.
        warmup_on_startup: Eagerly run component ``warmup()`` in lifespan startup and gate
            ``/readyz`` on warmup success.

    Returns:
        Configured ``FastAPI`` application instance.
    """
    auth_dependency = BearerAuthDependency(auth_token)
    admin_auth_dependency = BearerAuthDependency(admin_token)
    components = (
        ("embedder", _resolve_component(embedder, retriever, ("embedder", "_embedder"))),
        ("reranker", _resolve_component(reranker, retriever, ("reranker", "_reranker"))),
    )

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        if warmup_on_startup:
            _warmup_components(app_instance, components)
        else:
            app_instance.state.embedder_ready = True
            app_instance.state.embedder_error = None

        if start_watcher:
            start_fn = getattr(manager, "start_watcher", None)
            if callable(start_fn):
                start_fn()
        try:
            yield
        finally:
            if start_watcher:
                stop_fn = getattr(manager, "stop_watcher", None)
                if callable(stop_fn):
                    stop_fn()
                _close_components((("manager", manager), *components))

    app = FastAPI(title=APP_TITLE, version=__version__, lifespan=lifespan)
    app.state.manager = manager
    app.state.retriever = retriever
    app.state.auth_dependency = auth_dependency
    app.state.admin_auth_dependency = admin_auth_dependency
    app.state.adapter_names = tuple(adapter.name for adapter in adapters)
    app.state.embedder_ready = True
    app.state.embedder_error = None

    @app.get("/healthz", tags=["probes"])
    async def healthz() -> dict[str, Any]:
        summary = _snapshot_summary(manager)
        embedder_ready = bool(getattr(app.state, "embedder_ready", True))
        return {
            "status": "ok",
            "kb_id": summary["kb_id"],
            "kb_revision": summary["kb_revision"],
            "entry_count": summary["entry_count"],
            "ready": bool(summary["ready"]) and embedder_ready,
        }

    @app.get("/readyz", tags=["probes"])
    async def readyz() -> JSONResponse:
        summary = _snapshot_summary(manager)
        embedder_ready = bool(getattr(app.state, "embedder_ready", True))
        embedder_error = getattr(app.state, "embedder_error", None)
        embedder_compatible, compat_warning = _check_embedder_compatibility(manager, retriever)

        is_ready = bool(summary["ready"]) and embedder_ready
        payload: dict[str, Any] = {
            "status": "ready" if is_ready else "not_ready",
            "kb_id": summary["kb_id"],
            "kb_revision": summary["kb_revision"],
            "entry_count": summary["entry_count"],
            "ready": is_ready,
            "embedder_ready": embedder_ready,
            "embedder_compatible": embedder_compatible,
        }
        if not is_ready and summary.get("error"):
            payload["backend_error"] = summary["error"]
        if embedder_error is not None:
            payload["embedder_error"] = embedder_error
        if compat_warning is not None:
            payload["embedder_warning"] = compat_warning

        code = status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(status_code=code, content=payload)

    @app.post("/v1/documents/search", tags=["documents"], dependencies=[Depends(auth_dependency)])
    def search_documents(request: DocumentSearchRequest) -> dict[str, Any]:
        with manager.acquire() as snapshot:
            if snapshot is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="No active snapshot loaded",
                )
            manifest = snapshot.manifest
            if not request.query.strip():
                return {
                    "kb_id": str(manifest.kb_id or ""),
                    "kb_revision": str(manifest.kb_revision or ""),
                    "hits": [],
                }

            cleaned_facets = {
                str(key): tuple(val for val in values if val)
                for key, values in request.facets.items()
                if values
            }
            cleaned_facets = {key: vals for key, vals in cleaned_facets.items() if vals}
            search_query = SearchQuery(
                text=request.query,
                profile=request.profile,
                kinds=tuple(item for item in request.kinds if item),
                facets=cleaned_facets,
                top_k=request.top_k,
                min_score=request.min_score,
            )
            result = retriever.search(snapshot, search_query)

            serialized_hits: list[dict[str, Any]] = []
            for hit in result.hits:
                score = _clamp_score(hit.score)
                if score < request.min_score:
                    continue
                hit_dict = hit.to_dict()
                hit_dict["score"] = score
                doc_dict = hit_dict["document"]
                if request.include_detail:
                    if not doc_dict.get("detail_payload"):
                        full_doc = snapshot.get_document(hit.document.id)
                        if full_doc is not None:
                            hit_dict["document"] = full_doc.to_dict()
                else:
                    doc_dict.pop("detail_payload", None)

                serialized_hits.append(hit_dict)
                if len(serialized_hits) >= request.top_k:
                    break

            return {
                "kb_id": str(result.kb_id or manifest.kb_id or ""),
                "kb_revision": str(result.kb_revision or manifest.kb_revision or ""),
                "hits": serialized_hits,
            }

    @app.get(
        "/v1/documents/{doc_id:path}", tags=["documents"], dependencies=[Depends(auth_dependency)]
    )
    def get_document(doc_id: str) -> dict[str, Any]:
        with manager.acquire() as snapshot:
            if snapshot is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="No active snapshot loaded",
                )
            manifest = snapshot.manifest
            document = snapshot.get_document(doc_id)
            if document is None and "%" in doc_id:
                decoded = unquote(doc_id)
                if decoded != doc_id:
                    document = snapshot.get_document(decoded)
            return {
                "kb_id": str(manifest.kb_id or ""),
                "kb_revision": str(manifest.kb_revision or ""),
                "document": document.to_dict() if document is not None else None,
            }

    def _require_admin_reload(_auth: None = Depends(admin_auth_dependency)) -> None:
        if not admin_auth_dependency.enabled and not enable_admin_reload:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin reload is disabled",
            )

    @app.post("/v1/admin/reload", tags=["admin"], dependencies=[Depends(_require_admin_reload)])
    def admin_reload() -> dict[str, Any]:
        reloaded = bool(manager.reload())
        summary = _snapshot_summary(manager)
        summary.pop("error", None)
        return {"reloaded": reloaded, **summary}

    for adapter in adapters:
        adapter.register(app, manager, retriever)
        logger.info("Registered route adapter %r", adapter.name)

    return app


def _build_embedder(settings: ServerSettings) -> Any:
    from knowflow_kb.core import create_embedder

    if settings.embedder == "fastembed":
        return create_embedder(
            "fastembed",
            model_name=settings.embedding_model,
            cache_dir=settings.embedding_cache_dir,
            local_files_only=settings.local_files_only,
            threads=settings.embedding_threads,
        )
    if settings.embedder == "openai_http":
        if not settings.embedding_base_url:
            raise ValueError(
                "KNOWFLOW_KB_EMBEDDING_BASE_URL is required when KNOWFLOW_KB_EMBEDDER=openai_http"
            )
        return create_embedder(
            "openai_http",
            base_url=settings.embedding_base_url,
            model=settings.embedding_model,
            api_key=settings.embedding_api_key,
        )
    return create_embedder(settings.embedder)


def _build_reranker(settings: ServerSettings) -> Any:
    from knowflow_kb.core import create_reranker

    if settings.reranker == "fastembed":
        kwargs: dict[str, Any] = {
            "cache_dir": settings.embedding_cache_dir,
            "local_files_only": settings.local_files_only,
            "threads": settings.embedding_threads,
        }
        if settings.reranker_model:
            kwargs["model_name"] = settings.reranker_model
        return create_reranker("fastembed", **kwargs)
    return create_reranker("none")


def create_app_from_settings(settings: ServerSettings) -> FastAPI:
    """Compose core engine components, route adapters, and FastAPI app from settings.

    Args:
        settings: Validated immutable ``ServerSettings``.

    Returns:
        Configured ``FastAPI`` application ready to be served by Uvicorn.
    """
    from knowflow_kb.core import (
        HybridRetriever,
        LocalDirSnapshotSource,
        PostgresSnapshotManager,
        S3SnapshotSource,
        SnapshotManager,
    )

    manager: SnapshotManagerProtocol
    if settings.uses_postgres_backend:
        manager = PostgresSnapshotManager(
            dsn=str(settings.pg_dsn),
            kb_id=str(settings.kb_id),
            pool_min_size=settings.pg_pool_min_size,
            pool_max_size=settings.pg_pool_max_size,
            statement_timeout_ms=settings.pg_statement_timeout_ms,
        )
    else:
        manager_kwargs: dict[str, Any] = {
            "snapshot_root": settings.snapshot_root,
            "poll_interval_seconds": settings.poll_interval,
        }
        if settings.uses_s3_source:
            manager_kwargs["source"] = S3SnapshotSource(
                endpoint_url=str(settings.s3_endpoint),
                bucket=str(settings.s3_bucket),
                prefix=settings.s3_prefix,
                access_key=settings.s3_access_key,
                secret_key=settings.s3_secret_key,
                region=settings.s3_region,
            )
            manager_kwargs["max_cached_revisions"] = settings.max_cached_revisions
        else:
            manager_kwargs["source"] = LocalDirSnapshotSource(settings.snapshot_root)

        manager = SnapshotManager(**manager_kwargs)
    embedder = _build_embedder(settings)
    reranker = _build_reranker(settings)
    retriever = HybridRetriever(embedder=embedder, reranker=reranker)
    loaded_adapters = load_adapters(settings.adapters)

    return create_app(
        manager,
        retriever,
        auth_token=settings.api_token,
        admin_token=settings.admin_token,
        adapters=loaded_adapters,
        start_watcher=True,
        enable_admin_reload=settings.enable_admin_reload,
        embedder=embedder,
        reranker=reranker,
        warmup_on_startup=True,
    )


__all__ = [
    "APP_TITLE",
    "DEFAULT_ADAPTER_FACTORY",
    "MAX_DOCUMENT_TOP_K",
    "DocumentSearchRequest",
    "create_app",
    "create_app_from_settings",
    "load_adapters",
]
