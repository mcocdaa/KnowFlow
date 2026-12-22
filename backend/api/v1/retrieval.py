# @file backend/api/v1/retrieval.py
# @brief 标准外部只读检索协议（Dify External Knowledge API: POST /api/v1/retrieval）

from __future__ import annotations

import hmac
import logging
import math
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from api.deps import get_rag_manager
from config.settings import load_retrieval_config
from managers.rag_manager import RAGManager

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_TOP_K = 8
DEFAULT_TOP_K = 3
_ALLOWED_FILTER_KEYS = frozenset({"kind", "domains"})


@dataclass(frozen=True, slots=True)
class _RetrievalParams:
    knowledge_id: str
    query: str
    top_k: int
    score_threshold: float
    kinds: tuple[str, ...]
    domains: tuple[str, ...]


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _error_response(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail})


def _authenticate(
    request: Request, token_map: dict[str, dict[str, dict[str, Any]]]
) -> dict[str, dict[str, Any]] | None:
    if not token_map:
        return None
    scheme, _, provided = request.headers.get("authorization", "").partition(" ")
    candidate = provided.strip()
    if scheme.lower() != "bearer" or not candidate:
        return None
    matched_collections: dict[str, dict[str, Any]] | None = None
    for configured_token, collections in token_map.items():
        if hmac.compare_digest(candidate.encode("utf-8"), configured_token.encode("utf-8")):
            matched_collections = collections
    return matched_collections


def _parse_metadata_condition(raw: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if raw is None:
        return (), ()
    if not isinstance(raw, dict) or raw.get("logical_operator") != "and":
        raise ValueError("invalid metadata_condition")
    conditions = raw.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        raise ValueError("invalid metadata_condition.conditions")
    seen: dict[str, tuple[str, ...]] = {}
    for cond in conditions:
        if not isinstance(cond, dict):
            raise ValueError("invalid metadata condition entry")
        name = cond.get("name")
        op = cond.get("comparison_operator")
        values = cond.get("value")
        if name not in _ALLOWED_FILTER_KEYS or name in seen or op != "in":
            raise ValueError("unsupported metadata condition")
        if not isinstance(values, list) or not values or not all(_nonempty_str(v) for v in values):
            raise ValueError("invalid metadata condition values")
        seen[name] = tuple(dict.fromkeys(v.strip() for v in values))
    return seen.get("kind", ()), seen.get("domains", ())


def _parse_request_body(body: Any) -> _RetrievalParams:
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    knowledge_id = body.get("knowledge_id")
    query = body.get("query")
    if not _nonempty_str(knowledge_id) or not _nonempty_str(query):
        raise ValueError("knowledge_id and query must be non-empty strings")

    setting = body.get("retrieval_setting")
    if setting is None:
        top_k, threshold = DEFAULT_TOP_K, 0.0
    elif not isinstance(setting, dict):
        raise ValueError("retrieval_setting must be an object")
    else:
        raw_k = setting.get("top_k", DEFAULT_TOP_K)
        if isinstance(raw_k, bool) or not isinstance(raw_k, int) or not 1 <= raw_k <= MAX_TOP_K:
            raise ValueError(f"top_k must be an integer in [1, {MAX_TOP_K}]")
        raw_t = setting.get("score_threshold", 0.0)
        if isinstance(raw_t, bool) or not isinstance(raw_t, int | float):
            raise ValueError("score_threshold must be a finite number in [0, 1]")
        try:
            threshold = float(raw_t)
        except OverflowError:
            raise ValueError("score_threshold must be a finite number in [0, 1]") from None
        if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            raise ValueError("score_threshold must be a finite number in [0, 1]")
        top_k = raw_k

    kinds, domains = _parse_metadata_condition(body.get("metadata_condition"))
    return _RetrievalParams(
        knowledge_id=knowledge_id.strip(),
        query=query.strip(),
        top_k=top_k,
        score_threshold=threshold,
        kinds=kinds,
        domains=domains,
    )


@router.post("/retrieval")
async def external_retrieval(request: Request, rag_mgr: RAGManager = Depends(get_rag_manager)) -> JSONResponse:
    """对外标准只读检索端点：默认拒绝，仅投影受限公开字段，不包裹管理端 envelope。"""
    token_map = load_retrieval_config()
    authorized_collections = _authenticate(request, token_map)
    if authorized_collections is None:
        return _error_response(401, "unauthorized")

    try:
        body = await request.json()
    except Exception:
        return _error_response(422, "invalid JSON body")

    try:
        params = _parse_request_body(body)
    except (ValueError, OverflowError) as exc:
        return _error_response(422, str(exc))

    scope = authorized_collections.get(params.knowledge_id)
    if scope is None:
        return _error_response(404, "knowledge_id not found")

    try:
        hits = await rag_mgr.search(
            params.query,
            top_k=params.top_k,
            score_threshold=params.score_threshold,
            kinds=params.kinds,
            domains=params.domains,
            external_scope=scope,
        )
    except Exception:
        logger.warning("external retrieval query failed")
        return _error_response(503, "retrieval backend unavailable")

    records = [
        {
            "title": hit.title,
            "content": hit.content,
            "score": round(max(0.0, min(1.0, float(hit.score))), 6),
            "metadata": {
                "document_id": hit.item_id,
                "revision": hit.revision,
                "source": hit.source,
                "kind": hit.kind,
                "domains": list(hit.domains),
            },
        }
        for hit in hits
    ]
    return JSONResponse(status_code=200, content={"records": records})
