"""Dify External Knowledge API over a single immutable KnowFlow snapshot."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal, Self

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from knowflow_kb.core.models import PROFILE_PRECISION, PROFILE_RECALL, Document, SearchQuery
from knowflow_kb.core.protocols import RetrieverProtocol, SnapshotManagerProtocol
from knowflow_kb.eval import DEFAULT_EVAL_TOP_K, DEFAULT_FPR_THRESHOLD, EvalCase

_MAX_TOP_K = 8
# Only hashed excerpt locators may leave the service. Free-form setup text and paths may not.
_LOCATOR = re.compile(
    r"[A-Za-z][A-Za-z0-9_-]{0,63}:(?:[a-f0-9]{16}|[a-f0-9]{20})"
    r"#L[1-9][0-9]*-L[1-9][0-9]* part [1-9][0-9]*"
)
_Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class RetrievalSetting(_WireModel):
    top_k: int = Field(ge=1, le=_MAX_TOP_K)
    score_threshold: float = Field(ge=0, le=1)


class Condition(_WireModel):
    name: Literal["kind", "domains"]
    comparison_operator: Literal["in"]
    value: list[_Label] = Field(min_length=1)


class MetadataCondition(_WireModel):
    logical_operator: Literal["and"]
    conditions: list[Condition] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def unique_dimensions(self) -> Self:
        if len({cond.name for cond in self.conditions}) != len(self.conditions):
            raise ValueError("Each metadata dimension may occur only once")
        return self


class RetrievalRequest(_WireModel):
    knowledge_id: str = Field(min_length=1)
    query: str
    retrieval_setting: RetrievalSetting
    metadata_condition: MetadataCondition | None = None

    def search_query(self) -> SearchQuery:
        conditions = self.metadata_condition.conditions if self.metadata_condition else ()
        filters = {cond.name: tuple(cond.value) for cond in conditions}
        threshold = self.retrieval_setting.score_threshold
        return SearchQuery(
            text=self.query,
            profile=PROFILE_PRECISION if threshold > 0 else PROFILE_RECALL,
            kinds=filters.pop("kind", ()),
            facets=filters,
            top_k=self.retrieval_setting.top_k,
            min_score=threshold,
        )


class RecordMetadata(_WireModel):
    document_id: str
    revision: str
    source: str
    kind: str
    domains: list[str]


class Record(_WireModel):
    content: str
    score: float = Field(ge=0, le=1)
    title: str
    metadata: RecordMetadata


class RetrievalResponse(_WireModel):
    records: list[Record]


def _project(doc: Document, revision: str, score: float) -> Record:
    """Prefer the sanitized original over derived summaries. Never serialize a payload wholesale."""
    detail = doc.detail_payload
    locator = detail.get("trap_setup")
    candidates = (
        detail.get("contrastive_trace"),
        detail.get("content"),
        doc.summary_fields.get("excerpt"),
        doc.summary_fields.get("content"),
        doc.title,
    )
    content = next((s for s in candidates if isinstance(s, str) and s.strip()), None)
    if content is None:
        raise HTTPException(503, "Document has no public content")
    return Record(
        title=doc.title,
        content=content,
        score=score,
        metadata=RecordMetadata(
            document_id=doc.id,
            revision=revision,
            source=locator if isinstance(locator, str) and _LOCATOR.fullmatch(locator) else "",
            kind=doc.kind,
            domains=list(doc.facets.get("domains", ())),
        ),
    )


class DifyAdapter:
    name = "dify"

    def register(
        self,
        app: FastAPI,
        manager: SnapshotManagerProtocol,
        retriever: RetrieverProtocol,
    ) -> None:
        auth = getattr(app.state, "auth_dependency", None)
        if not getattr(auth, "enabled", False):
            raise ValueError("Dify retrieval requires a configured non-empty Bearer token")

        @app.post("/retrieval", tags=[self.name], dependencies=[Depends(auth)])
        def retrieve(request: RetrievalRequest) -> RetrievalResponse:
            with manager.acquire() as snapshot:
                if snapshot is None:
                    raise HTTPException(503, "No active snapshot loaded")
                manifest = snapshot.manifest
                if request.knowledge_id != manifest.kb_id:
                    raise HTTPException(404, "Unknown knowledge collection")
                if not request.query.strip():
                    return RetrievalResponse(records=[])

                query = request.search_query()
                result = retriever.search(snapshot, query)
                if result.kb_id != manifest.kb_id or result.kb_revision != manifest.kb_revision:
                    raise HTTPException(503, "Inconsistent retrieval snapshot")

                records = []
                for hit in result.hits:
                    if not math.isfinite(hit.score) or hit.score < query.min_score:
                        continue
                    doc = snapshot.get_document(hit.document.id)
                    if doc is None or doc.id != hit.document.id:
                        raise HTTPException(503, "Missing snapshot document")
                    if query.kinds and doc.kind not in query.kinds:
                        continue
                    if any(
                        set(values).isdisjoint(doc.facets.get(key, ()))
                        for key, values in query.facets.items()
                    ):
                        continue
                    records.append(_project(doc, manifest.kb_revision, min(hit.score, 1.0)))
                    if len(records) == query.top_k:
                        break
                return RetrievalResponse(records=records)


def create_adapter() -> DifyAdapter:
    return DifyAdapter()


def build_search_payload(case: EvalCase | Mapping[str, Any]) -> dict[str, Any]:
    """Build one authenticated load-test request body for the configured collection."""
    data = case.to_dict() if isinstance(case, EvalCase) else case
    knowledge_id = os.getenv("KNOWFLOW_KB_ID", "").strip()
    if not knowledge_id:
        raise ValueError("Set KNOWFLOW_KB_ID to the collection used for the retrieval benchmark")
    threshold = data.get("min_score", 0.0)
    if data.get("profile") == PROFILE_PRECISION and not threshold:
        threshold = DEFAULT_FPR_THRESHOLD
    facets = data.get("facets", {})
    if set(facets) - {"domains"}:
        raise ValueError("Unsupported benchmark metadata filter")
    conditions = [
        Condition(name=name, comparison_operator="in", value=list(values))
        for name, values in (("kind", data.get("kinds")), ("domains", facets.get("domains")))
        if values
    ]
    return RetrievalRequest(
        knowledge_id=knowledge_id,
        query=data["query"],
        retrieval_setting=RetrievalSetting(
            top_k=min(data.get("top_k", DEFAULT_EVAL_TOP_K), _MAX_TOP_K),
            score_threshold=threshold,
        ),
        metadata_condition=(
            MetadataCondition(logical_operator="and", conditions=conditions) if conditions else None
        ),
    ).model_dump(exclude_none=True)
