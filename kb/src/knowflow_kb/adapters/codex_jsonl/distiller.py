"""Optional LLM-assisted episode distiller for Codex rollout documents."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

from knowflow_kb.core.models import Document
from knowflow_kb.ingest.sanitize import TextSanitizer

logger = logging.getLogger(__name__)

DEFAULT_DISTILLER_TIMEOUT_SECONDS = 30.0
MAX_PROMPT_EPISODE_CHARS = 6000

_DISTILL_SYSTEM_PROMPT = (
    "Distill an engineering troubleshooting transcript into compact JSON with keys: "
    "title, domains (list of strings), situation_trigger, decision_boundary, core_shift, "
    "trap_setup, contrastive_trace, role_notes (object with a 'default' string note). "
    "Set drop=true only if the transcript has no reusable technical lesson."
)


@runtime_checkable
class EpisodeDistiller(Protocol):
    """Optional post-processor that refines a deterministically extracted draft ``Document``."""

    def distill(self, episode_text: str, draft: Document) -> Document | None:
        """Refine ``draft`` using ``episode_text``, or return ``None`` to drop the episode."""
        ...


class OpenAICompatibleDistiller:
    """Optional LLM-assisted episode distiller using an OpenAI-compatible chat API."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = DEFAULT_DISTILLER_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
        sanitizer: TextSanitizer | None = None,
    ) -> None:
        """Initialize the HTTP chat-completion distiller."""
        cleaned = base_url.rstrip("/")
        self._endpoint = (
            cleaned if cleaned.endswith("/chat/completions") else f"{cleaned}/chat/completions"
        )
        self._model = model
        self._api_key = api_key
        self._timeout = timeout
        self._client = client
        self._sanitizer = sanitizer or TextSanitizer()

    def distill(self, episode_text: str, draft: Document) -> Document | None:
        """Distill an episode into a cleaner two-tier ``Document``, falling back to ``draft``."""
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload = {
            "model": self._model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": _DISTILL_SYSTEM_PROMPT},
                {"role": "user", "content": episode_text[:MAX_PROMPT_EPISODE_CHARS]},
            ],
        }

        try:
            if self._client is not None:
                resp = self._client.post(
                    self._endpoint, headers=headers, json=payload, timeout=self._timeout
                )
            else:
                with httpx.Client(timeout=self._timeout) as temp_client:
                    resp = temp_client.post(self._endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(content) if isinstance(content, str) else content
        except (httpx.HTTPError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            logger.warning("Episode distillation failed, keeping deterministic draft: %s", exc)
            return draft

        if not isinstance(parsed, Mapping):
            return draft
        if parsed.get("drop") is True:
            return None

        raw_domains = parsed.get("domains")
        domains = (
            tuple(str(d) for d in raw_domains if str(d).strip())
            if isinstance(raw_domains, list) and raw_domains
            else draft.facets.get("domains", ("engineering",))
        )
        raw_notes = parsed.get("role_notes")
        role_notes = (
            {str(k): str(v) for k, v in raw_notes.items() if str(v).strip()}
            if isinstance(raw_notes, Mapping)
            else {}
        )
        if not role_notes:
            role_notes = dict(draft.detail_payload.get("role_notes", {}))

        return self._sanitizer.sanitize_document(
            Document(
                id=draft.id,
                title=str(parsed.get("title") or draft.title),
                kind=draft.kind,
                tags=draft.tags,
                facets={"domains": domains},
                summary_fields={
                    k: str(parsed.get(k) or draft.summary_fields.get(k, ""))
                    for k in ("situation_trigger", "decision_boundary", "core_shift")
                },
                detail_payload={
                    **{
                        k: str(parsed.get(k) or draft.detail_payload.get(k, ""))
                        for k in ("trap_setup", "contrastive_trace")
                    },
                    "role_notes": role_notes,
                },
                metadata={
                    **dict(draft.metadata),
                    "distilled": True,
                    "distiller_model": self._model,
                },
            )
        )


def build_distiller_from_options(options: Mapping[str, Any]) -> EpisodeDistiller | None:
    """Build an :class:`OpenAICompatibleDistiller` from generic CLI/plugin options."""
    distill_url = str(options.get("distill_url") or "").strip()
    if not distill_url:
        return None
    distill_model = str(options.get("distill_model") or "").strip()
    if not distill_model:
        raise ValueError("distill_model is required when distill_url is provided")
    api_key = str(options.get("distill_api_key") or "").strip() or None
    if api_key is None and options.get("distill_api_key_file"):
        api_key = (
            Path(str(options["distill_api_key_file"])).read_text(encoding="utf-8").strip() or None
        )
    if api_key is None and options.get("distill_api_key_env"):
        env_name = str(options["distill_api_key_env"]).strip()
        api_key = os.environ.get(env_name, "").strip() or None
    timeout = float(options.get("distill_timeout") or DEFAULT_DISTILLER_TIMEOUT_SECONDS)
    return OpenAICompatibleDistiller(
        base_url=distill_url,
        model=distill_model,
        api_key=api_key,
        timeout=timeout,
    )


__all__ = [
    "DEFAULT_DISTILLER_TIMEOUT_SECONDS",
    "EpisodeDistiller",
    "OpenAICompatibleDistiller",
    "build_distiller_from_options",
]
