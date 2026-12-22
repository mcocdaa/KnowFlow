# @file backend/api/v1/ai.py
# @brief AI 能力接口：语义检索、自动打标签（基于豆包 Doubao）
# @create 2026-08-08 10:00:00

import asyncio
import json
import logging
import re
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api.deps import get_db, get_item_manager, get_rag_manager
from api.errors import ok
from config.settings import AI_CONFIG
from managers.db_manager import DBManager
from managers.item_manager import ItemManager
from managers.rag_manager import RAGManager
from utils.doc_util import parse_object_id

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_ITEMS = 50
MAX_QUERY_LENGTH = 500
TIMEOUT_SECONDS = 60.0


class ItemBrief(BaseModel):
    id: str
    name: str = ""
    attributes: dict[str, Any] = {}


class AISearchRequest(BaseModel):
    query: str
    items: list[ItemBrief] | None = None
    top_k: int = 20
    category_name: str | None = None


class AITagRequest(BaseModel):
    items: list[ItemBrief] = []


def _doubao_config() -> dict[str, str]:
    config = AI_CONFIG["doubao"]
    if not config.get("api_key"):
        raise HTTPException(status_code=503, detail="AI 功能未启用，请配置 DOUBAO_API_KEY")
    return config


async def _chat_completion(messages: list[dict[str, str]]) -> str:
    """调用豆包 Chat Completions，返回模型回复文本"""
    config = _doubao_config()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.post(
                config["base_url"],
                headers={
                    "Authorization": f"Bearer {config['api_key']}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": config["model"],
                    "messages": messages,
                    "temperature": 0.2,
                },
            )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="AI 服务调用超时")
    except httpx.HTTPError as e:
        logger.error(f"Doubao API 请求失败: {e}")
        raise HTTPException(status_code=502, detail="AI 服务调用失败")

    if response.status_code != 200:
        logger.error(f"Doubao API 调用失败: {response.status_code} {response.text[:500]}")
        raise HTTPException(status_code=502, detail="AI 服务调用失败")

    try:
        data = response.json()
        return data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, TypeError, IndexError) as e:
        logger.error(f"Doubao API 响应格式错误: {e}")
        raise HTTPException(status_code=502, detail="AI 服务响应格式错误")


def _parse_json(text: str) -> Any:
    """从模型输出中提取 JSON（容忍代码块包裹与前后噪声）"""
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


_embedding_model = None


def get_embedding_model():
    """获取或初始化 fastembed bge-small-zh-v1.5 单例模型"""
    global _embedding_model
    if _embedding_model is None:
        try:
            from fastembed import TextEmbedding

            _embedding_model = TextEmbedding(model_name="BAAI/bge-small-zh-v1.5")
        except Exception as e:
            logger.warning(f"无法初始化 fastembed: {e}")
            return None
    return _embedding_model


def run_fastembed_search(query: str, items: list[ItemBrief], top_k: int = 20) -> list[dict[str, Any]]:
    """轻量级 fastembed 语义检索：基于 bge-small-zh-v1.5 的 CPU 毫秒级自包含向量推理"""
    if not items or not query:
        return []

    model = get_embedding_model()
    if model is None:
        # 无模型时降级为基于分词与 n-gram 覆盖率的关键字模糊检索
        q_lower = query.lower()
        tokens = [w for w in re.split(r"\s+", q_lower) if w]
        bigrams = [q_lower[i : i + 2] for i in range(len(q_lower) - 1)] if len(q_lower) >= 2 else []
        candidates = []
        for item in items:
            text = f"{item.name} {json.dumps(item.attributes, ensure_ascii=False)}".lower()
            if q_lower in text:
                candidates.append((100, item))
            else:
                matched_tokens = sum(1 for t in tokens if len(t) >= 2 and t in text)
                matched_bigrams = sum(1 for b in bigrams if b in text)
                score = matched_tokens * 2 + matched_bigrams
                if score > 0:
                    candidates.append((score, item))
        candidates.sort(key=lambda x: x[0], reverse=True)
        return [item.model_dump() for _, item in candidates][:top_k]

    # 构建每个知识项的特征文本
    doc_texts = []
    for item in items:
        attr_parts = [f"{k}: {v}" for k, v in item.attributes.items() if v is not None and not str(v).startswith("{")]
        text = f"{item.name} {' '.join(attr_parts)}".strip()
        doc_texts.append(text or item.name or "empty")

    try:
        import numpy as np

        query_emb = next(model.embed([query]))
        doc_embs = list(model.embed(doc_texts))

        q_norm = query_emb / (np.linalg.norm(query_emb) + 1e-9)
        scored = []
        for i, emb in enumerate(doc_embs):
            d_norm = emb / (np.linalg.norm(emb) + 1e-9)
            score = float(np.dot(q_norm, d_norm))
            scored.append((score, items[i]))

        scored.sort(key=lambda x: x[0], reverse=True)
        # 相似度阈值过滤，保留相关度较高的项目
        results = [item.model_dump() for score, item in scored if score >= 0.2][:top_k]
        return results
    except Exception as e:
        logger.error(f"fastembed 语义推理失败: {e}")
        return [item.model_dump() for item in items[:top_k]]


@router.post("/ai/search")
async def ai_search(
    payload: AISearchRequest,
    item_mgr: ItemManager = Depends(get_item_manager),
    rag_mgr: RAGManager = Depends(get_rag_manager),
):
    """语义检索：未传 items 时执行全库原生 RAG 切片混合检索；传入 items 时保持兼容模式。"""
    query = payload.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="query 不能为空")
    if len(query) > MAX_QUERY_LENGTH:
        raise HTTPException(status_code=400, detail=f"query 长度不能超过 {MAX_QUERY_LENGTH} 字符")

    if payload.items is None:
        limit = max(1, min(100, payload.top_k))
        category_filter = (payload.category_name,) if payload.category_name else None
        hits = await rag_mgr.search(query, top_k=limit * 3, category_names=category_filter)
        results: list[dict[str, Any]] = []
        seen_items: set[str] = set()
        for hit in hits:
            if not hit.item_id or hit.item_id in seen_items:
                continue
            full_item = await item_mgr.get_by_id(hit.item_id)
            if full_item is None:
                continue
            seen_items.add(hit.item_id)
            raw_snippet = hit.content
            if hit.heading_path:
                prefix = f"[{hit.heading_path}]\n"
                if raw_snippet.startswith(prefix):
                    raw_snippet = raw_snippet[len(prefix) :]
            snippet = raw_snippet[:260].strip()
            enriched = dict(full_item)
            enriched["rag_match"] = {
                "score": round(hit.score, 4),
                "snippet": snippet,
                "heading_path": hit.heading_path,
                "chunk_index": hit.chunk_index,
            }
            results.append(enriched)
            if len(results) >= limit:
                break
        return ok(results)

    items = payload.items[:MAX_ITEMS]
    if not items:
        return ok([])

    try:
        config = _doubao_config()
    except HTTPException as exc:
        if exc.status_code == 503 and exc.detail == "AI 功能未启用，请配置 DOUBAO_API_KEY":
            config = None
        else:
            raise

    if config:
        catalog = "\n".join(
            f"{i}. id: {item.id}, name: {item.name}, attributes: {json.dumps(item.attributes, ensure_ascii=False)}"
            for i, item in enumerate(items, start=1)
        )

        messages = [
            {
                "role": "system",
                "content": (
                    "你是知识库检索助手。根据查询从候选项中选出最相关的条目，"
                    '只输出匹配条目的 id 的 JSON 数组，例如 ["id1", "id2"]。'
                    "没有匹配时输出 []。不要输出其他内容。"
                ),
            },
            {"role": "user", "content": f"查询：{query}\n候选项：\n{catalog}"},
        ]

        content = await _chat_completion(messages)
        ids = _parse_json(content)
        if not isinstance(ids, list):
            logger.warning(f"AI 检索输出解析失败: {content[:200]}")
            return ok([])

        matched_ids = set(ids)
        return ok([item.model_dump() for item in items if item.id in matched_ids])

    # 本地离线自包含推理检索 (fastembed bge-small-zh-v1.5 CPU 毫秒级)
    results = await asyncio.to_thread(run_fastembed_search, query, items)
    return ok(results)


@router.get("/ai/rag/status")
async def rag_status(rag_mgr: RAGManager = Depends(get_rag_manager)):
    """返回原生 RAG 切片索引与向量后端状态。"""
    return ok(await rag_mgr.status())


@router.post("/ai/rag/reindex")
async def rag_reindex(rag_mgr: RAGManager = Depends(get_rag_manager)):
    """触发幂等全库切片与向量重建（未变化切片自动复用已有向量）。"""
    return ok(await rag_mgr.reindex_all())


@router.post("/ai/auto-tag")
async def auto_tag(payload: AITagRequest, db: DBManager = Depends(get_db)):
    """自动打标签：为每个知识项生成简短标签并持久化到 tags 字段（原生数组存储）"""
    items = payload.items[:MAX_ITEMS]
    if not items:
        return ok({"results": {}})

    catalog = "\n".join(f"{i}. id: {item.id}, name: {item.name}" for i, item in enumerate(items, start=1))

    messages = [
        {
            "role": "system",
            "content": (
                "你是知识管理助手。为每个知识项生成 2-5 个中文标签。"
                "只输出 JSON 对象，键为条目 id，值为标签字符串数组，"
                '例如 {"id1": ["标签A", "标签B"]}。不要输出其他内容。'
            ),
        },
        {"role": "user", "content": f"知识项列表：\n{catalog}"},
    ]

    content = await _chat_completion(messages)
    results = _parse_json(content)
    if not isinstance(results, dict):
        logger.warning(f"AI 打标签输出解析失败: {content[:200]}")
        return ok({"results": {}})

    # 持久化生成的标签到各知识项（原生 BSON 列表存储）
    saved = 0
    for item in items:
        tags = results.get(item.id, [])
        if not isinstance(tags, list):
            continue
        oid = parse_object_id(item.id)
        if oid is None:
            continue
        await db.update_one(
            "items",
            {"_id": oid},
            {"$set": {"tags": tags}},
        )
        saved += 1

    logger.info(f"AI 自动打标签完成，已保存 {saved}/{len(items)} 个知识项")
    return ok({"results": {item.id: results.get(item.id, []) for item in items}})
