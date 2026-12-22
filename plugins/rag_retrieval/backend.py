# @file plugins/rag_retrieval/backend.py
# @brief 原生 RAG 外部检索发布控制插件后端（零 Token 暴露）

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.deps import get_item_or_404
from api.errors import ok
from config.settings import load_retrieval_config
from managers.item_manager import item_manager
from managers.rag_manager import VALID_VISIBILITIES, rag_manager

logger = logging.getLogger(__name__)

router = APIRouter()


class VisibilityUpdate(BaseModel):
    rag_visibility: str
    rag_domains: list[str] | None = None


@router.get("/status")
async def get_rag_retrieval_status() -> dict[str, Any]:
    """返回已发布集合摘要（仅集合名与范围策略，严禁返回任何 Token）及索引状态。"""
    token_map = load_retrieval_config()
    collections: dict[str, dict[str, Any]] = {}
    for col_map in token_map.values():
        for kb_id, spec in col_map.items():
            entry = collections.setdefault(kb_id, {"categories": [], "require_opt_in": False})
            merged_cats = dict.fromkeys([*entry["categories"], *spec["categories"]])
            entry["categories"] = list(merged_cats)
            entry["require_opt_in"] = bool(entry["require_opt_in"] or spec["require_opt_in"])
    index_status = await rag_manager.status()
    return ok(
        {
            "external_enabled": bool(token_map),
            "published_collections": [{"knowledge_id": kb_id, **meta} for kb_id, meta in sorted(collections.items())],
            "index": index_status,
        }
    )


@router.put("/items/{item_id}/visibility")
async def update_item_visibility(item_id: str, payload: VisibilityUpdate) -> dict[str, Any]:
    """设置单条知识项的外部检索可见性与领域标签。"""
    visibility = payload.rag_visibility.strip().lower()
    if visibility not in VALID_VISIBILITIES:
        raise HTTPException(status_code=400, detail="rag_visibility 仅支持 inherit / public / private")

    await get_item_or_404(item_manager, item_id)
    attrs: dict[str, Any] = {"rag_visibility": visibility}
    if payload.rag_domains is not None:
        attrs["rag_domains"] = list(dict.fromkeys(d.strip() for d in payload.rag_domains if d.strip()))

    updated = await item_manager.update(item_id, {"attributes": attrs})
    if updated is None:
        raise HTTPException(status_code=404, detail=f"item with id {item_id} does not exist")
    return ok(
        {
            "item_id": item_id,
            "rag_visibility": visibility,
            "rag_domains": updated.get("attributes", {}).get("rag_domains", []),
        }
    )


async def on_load() -> None:
    logger.info("[RAGRetrievalPlugin] 原生 RAG 外部检索插件已加载")


async def on_unload() -> None:
    logger.info("[RAGRetrievalPlugin] 原生 RAG 外部检索插件已卸载")
