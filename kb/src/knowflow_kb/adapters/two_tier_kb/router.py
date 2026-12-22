"""Domain-agnostic Two-Tier Cue/Context HTTP route adapter for KnowFlow KB."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, status
from pydantic import BaseModel, Field

from knowflow_kb.core.models import (
    PROFILE_PRECISION,
    PROFILE_RECALL,
    Document,
    SearchQuery,
)
from knowflow_kb.core.protocols import (
    RetrieverProtocol,
    SnapshotManagerProtocol,
)

ADAPTER_NAME = "two_tier_kb"
ROUTE_PREFIX = "/v1/kb"

DEFAULT_SEARCH_TOP_K = 3
MAX_SEARCH_TOP_K = 50
DEFAULT_CUE_MIN_SCORE = 0.55
MIN_SCORE_BOUND = 0.0
MAX_SCORE_BOUND = 1.0

FACET_DOMAINS_KEY = "domains"
FALLBACK_ROLE_NOTE_KEYS: tuple[str, ...] = ("default", "*")

SearchMode = Literal["cue", "search"]
EntrySection = Literal["all", "cue", "context"]


class TwoTierSearchRequest(BaseModel):
    """Request schema for ``POST /v1/kb/search``."""

    query: str
    mode: SearchMode = "cue"
    role: str = ""
    domains: list[str] = Field(default_factory=list)
    kinds: list[str] = Field(default_factory=list)
    top_k: int = Field(default=DEFAULT_SEARCH_TOP_K, ge=1, le=MAX_SEARCH_TOP_K)
    min_score: float = Field(
        default=DEFAULT_CUE_MIN_SCORE,
        ge=MIN_SCORE_BOUND,
        le=MAX_SCORE_BOUND,
    )


class TwoTierCueEntry(BaseModel):
    """Compact Layer-1 cue projection emitted by ``POST /v1/kb/search``."""

    entry_id: str
    title: str
    kind: str
    domains: list[str]
    score: float
    situation_trigger: str
    decision_boundary: str
    core_shift: str


class TwoTierSearchResponse(BaseModel):
    """Response schema for ``POST /v1/kb/search``."""

    kb_id: str
    kb_revision: str
    entries: list[TwoTierCueEntry]


class TwoTierEntryDetail(BaseModel):
    """Full or section-projected entry returned by ``GET /v1/kb/entries/{entry_id}``."""

    entry_id: str
    title: str
    kind: str
    domains: list[str]
    layer1_cue: dict[str, str]
    layer2_context: dict[str, Any]


class TwoTierEntryResponse(BaseModel):
    """Response schema for ``GET /v1/kb/entries/{entry_id}``."""

    kb_id: str
    kb_revision: str
    entry: TwoTierEntryDetail | None


def _coerce_str(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _clamp_score(raw: float) -> float:
    value = float(raw)
    if not math.isfinite(value):
        return MIN_SCORE_BOUND
    return max(MIN_SCORE_BOUND, min(MAX_SCORE_BOUND, value))


def _extract_domains(document: Document) -> list[str]:
    values = document.facets.get(FACET_DOMAINS_KEY)
    if not values:
        return []
    return [str(item) for item in values if str(item)]


def _project_layer1_cue(document: Document) -> dict[str, str]:
    summary = document.summary_fields
    return {
        "situation_trigger": _coerce_str(summary.get("situation_trigger")),
        "decision_boundary": _coerce_str(summary.get("decision_boundary")),
        "core_shift": _coerce_str(summary.get("core_shift")),
    }


def _project_layer2_context(document: Document, role: str) -> dict[str, Any]:
    detail = document.detail_payload
    raw_notes = detail.get("role_notes")
    normalized_notes: dict[str, str] = {}
    if isinstance(raw_notes, Mapping):
        normalized_notes = {str(key): _coerce_str(val) for key, val in raw_notes.items()}

    role_key = role.strip()
    if role_key:
        if role_key in normalized_notes:
            filtered_notes = {role_key: normalized_notes[role_key]}
        else:
            filtered_notes = {}
            for fallback_key in FALLBACK_ROLE_NOTE_KEYS:
                if fallback_key in normalized_notes:
                    filtered_notes = {fallback_key: normalized_notes[fallback_key]}
                    break
    else:
        filtered_notes = normalized_notes

    return {
        "trap_setup": _coerce_str(detail.get("trap_setup")),
        "contrastive_trace": _coerce_str(detail.get("contrastive_trace")),
        "role_notes": filtered_notes,
    }


def build_search_payload(case: Any) -> dict[str, Any]:
    """Convert an evaluation case object or mapping into a ``POST /v1/kb/search`` payload.

    Exported so generic load-testing CLIs can benchmark the Two-Tier adapter via
    ``--payload-builder knowflow_kb.adapters.two_tier_kb:build_search_payload``
    without hardcoding adapter wire schemas in core CLI code.

    Args:
        case: ``EvalCase``-compatible object or mapping with ``query``, ``profile``,
            ``facets``, ``kinds``, ``top_k``, and ``min_score``.

    Returns:
        JSON-serializable request dictionary for ``POST /v1/kb/search``.
    """
    if isinstance(case, Mapping):
        query_text = _coerce_str(case.get("query") or case.get("text"))
        profile = _coerce_str(case.get("profile") or PROFILE_RECALL)
        raw_facets = case.get("facets") or {}
        raw_kinds = case.get("kinds") or ()
        top_k = int(case.get("top_k", DEFAULT_SEARCH_TOP_K))
        raw_min_score = float(case.get("min_score", MIN_SCORE_BOUND))
    else:
        query_text = _coerce_str(getattr(case, "query", ""))
        profile = _coerce_str(getattr(case, "profile", PROFILE_RECALL))
        raw_facets = getattr(case, "facets", {}) or {}
        raw_kinds = getattr(case, "kinds", ()) or ()
        top_k = int(getattr(case, "top_k", DEFAULT_SEARCH_TOP_K))
        raw_min_score = float(getattr(case, "min_score", MIN_SCORE_BOUND))

    is_precision = profile == PROFILE_PRECISION
    domains = (
        [str(item) for item in raw_facets.get(FACET_DOMAINS_KEY, ())]
        if isinstance(raw_facets, Mapping)
        else []
    )
    return {
        "query": query_text,
        "mode": "cue" if is_precision else "search",
        "role": "",
        "domains": domains,
        "kinds": [str(item) for item in raw_kinds],
        "top_k": max(1, min(top_k, MAX_SEARCH_TOP_K)),
        "min_score": DEFAULT_CUE_MIN_SCORE if is_precision else _clamp_score(raw_min_score),
    }


class TwoTierKBAdapter:
    """Thin replaceable ``RouteAdapter`` serving Two-Tier Cue/Context HTTP routes."""

    @property
    def name(self) -> str:
        """Unique adapter name."""
        return ADAPTER_NAME

    def register(
        self,
        app: FastAPI,
        manager: SnapshotManagerProtocol,
        retriever: RetrieverProtocol,
    ) -> None:
        """Mount ``/v1/kb/search`` and ``/v1/kb/entries/{entry_id}`` on ``app``.

        Inherits ``app.state.auth_dependency`` when present so optional Bearer
        authentication applies consistently across core and adapter routes.

        Args:
            app: Headless FastAPI application instance.
            manager: Ref-counted snapshot manager.
            retriever: Hybrid retriever executing generic ``SearchQuery`` calls.
        """
        auth_dep = getattr(app.state, "auth_dependency", None)
        dependencies = [Depends(auth_dep)] if auth_dep is not None else []
        router = APIRouter(
            prefix=ROUTE_PREFIX,
            tags=[ADAPTER_NAME],
            dependencies=dependencies,
        )

        @router.post("/search", response_model=TwoTierSearchResponse)
        def search_kb(request: TwoTierSearchRequest) -> TwoTierSearchResponse:
            with manager.acquire() as snapshot:
                if snapshot is None:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="No active snapshot loaded",
                    )

                manifest = snapshot.manifest
                kb_id = _coerce_str(manifest.kb_id)
                kb_revision = _coerce_str(manifest.kb_revision)

                if not request.query.strip():
                    return TwoTierSearchResponse(
                        kb_id=kb_id,
                        kb_revision=kb_revision,
                        entries=[],
                    )

                profile = PROFILE_PRECISION if request.mode == "cue" else PROFILE_RECALL
                cleaned_domains = tuple(item for item in request.domains if item)
                facets = {FACET_DOMAINS_KEY: cleaned_domains} if cleaned_domains else {}
                cleaned_kinds = tuple(item for item in request.kinds if item)

                search_query = SearchQuery(
                    text=request.query,
                    profile=profile,
                    kinds=cleaned_kinds,
                    facets=facets,
                    top_k=request.top_k,
                    min_score=request.min_score,
                )
                result = retriever.search(snapshot, search_query)

                entries: list[TwoTierCueEntry] = []
                for hit in result.hits:
                    score = _clamp_score(hit.score)
                    if score < request.min_score:
                        continue
                    doc = hit.document
                    cue = _project_layer1_cue(doc)
                    entries.append(
                        TwoTierCueEntry(
                            entry_id=_coerce_str(doc.id),
                            title=_coerce_str(doc.title),
                            kind=_coerce_str(doc.kind),
                            domains=_extract_domains(doc),
                            score=score,
                            situation_trigger=cue["situation_trigger"],
                            decision_boundary=cue["decision_boundary"],
                            core_shift=cue["core_shift"],
                        )
                    )
                    if len(entries) >= request.top_k:
                        break

                return TwoTierSearchResponse(
                    kb_id=_coerce_str(result.kb_id) or kb_id,
                    kb_revision=_coerce_str(result.kb_revision) or kb_revision,
                    entries=entries,
                )

        @router.get("/entries/{entry_id:path}", response_model=TwoTierEntryResponse)
        def get_kb_entry(
            entry_id: str,
            role: str = Query(default=""),
            section: EntrySection = Query(default="all"),
        ) -> TwoTierEntryResponse:
            with manager.acquire() as snapshot:
                if snapshot is None:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="No active snapshot loaded",
                    )

                manifest = snapshot.manifest
                kb_id = _coerce_str(manifest.kb_id)
                kb_revision = _coerce_str(manifest.kb_revision)

                document = snapshot.get_document(entry_id)
                if document is None and "%" in entry_id:
                    decoded = unquote(entry_id)
                    if decoded != entry_id:
                        document = snapshot.get_document(decoded)

                if document is None:
                    return TwoTierEntryResponse(
                        kb_id=kb_id,
                        kb_revision=kb_revision,
                        entry=None,
                    )

                layer1_cue = _project_layer1_cue(document) if section in ("all", "cue") else {}
                layer2_context = (
                    _project_layer2_context(document, role) if section in ("all", "context") else {}
                )

                return TwoTierEntryResponse(
                    kb_id=kb_id,
                    kb_revision=kb_revision,
                    entry=TwoTierEntryDetail(
                        entry_id=_coerce_str(document.id),
                        title=_coerce_str(document.title),
                        kind=_coerce_str(document.kind),
                        domains=_extract_domains(document),
                        layer1_cue=layer1_cue,
                        layer2_context=layer2_context,
                    ),
                )

        app.include_router(router)


def create_adapter() -> TwoTierKBAdapter:
    """Factory entrypoint used by ``knowflow_kb.server.app.load_adapters``."""
    return TwoTierKBAdapter()


__all__ = [
    "ADAPTER_NAME",
    "DEFAULT_CUE_MIN_SCORE",
    "DEFAULT_SEARCH_TOP_K",
    "FACET_DOMAINS_KEY",
    "FALLBACK_ROLE_NOTE_KEYS",
    "MAX_SEARCH_TOP_K",
    "ROUTE_PREFIX",
    "EntrySection",
    "SearchMode",
    "TwoTierCueEntry",
    "TwoTierEntryDetail",
    "TwoTierEntryResponse",
    "TwoTierKBAdapter",
    "TwoTierSearchRequest",
    "TwoTierSearchResponse",
    "build_search_payload",
    "create_adapter",
]
