"""Path-agnostic offline parser and plugin source factory for Codex rollout JSONL logs."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from knowflow_kb.adapters.codex_jsonl.distiller import (
    DEFAULT_DISTILLER_TIMEOUT_SECONDS,
    EpisodeDistiller,
    OpenAICompatibleDistiller,
    build_distiller_from_options,
)
from knowflow_kb.core.models import Document
from knowflow_kb.core.protocols import DocumentSource
from knowflow_kb.ingest.sanitize import TextSanitizer

logger = logging.getLogger(__name__)

DEFAULT_KIND = "codex_walkthrough"
DEFAULT_ROLE_NOTE_KEY = "default"
DEFAULT_MIN_EPISODE_CHARS = 40
MAX_TITLE_CHARS = 120
MAX_FIELD_CHARS = 600
MAX_TRACE_CHARS = 1800
MAX_TOOL_SNIPPETS = 6
MAX_TAGS = 8
ID_HASH_HEX_LENGTH = 12

# Top-level rollout record types explicitly stripped to prevent environment/session leakage.
DROPPED_RECORD_TYPES: frozenset[str] = frozenset(
    {
        "session_meta",
        "turn_context",
        "world_state",
        "token_usage_record",
        "event_msg",
        "compacted",
        "inter_agent_communication_metadata",
    }
)
ALLOWED_MESSAGE_ROLES: frozenset[str] = frozenset({"user", "assistant"})
SUPPORTED_EXTENSIONS: tuple[str, ...] = (".jsonl", ".jsonl.gz", ".jsonl.zst")

# Strip injected Codex system/environment preamble wrappers from user/assistant messages.
_PREAMBLE_BLOCK_RE = re.compile(
    r"<(?P<tag>INSTRUCTIONS|environment_context|ADDITIONAL_METADATA)\b[^>]*>[\s\S]*?</(?P=tag)>",
    re.IGNORECASE,
)

_ERROR_SIGNAL_RE = re.compile(
    r"(?:Traceback|Error:|Exception:|FAILED|AssertionError|OperationalError|RuntimeError|"
    r"PermissionError|TimeoutError|ConnectionResetError|ReadTimeout|OOMKilled|CrashLoopBackOff|"
    r"SQLITE_BUSY|EADDRINUSE|ENOSPC|EMFILE|deadlock|exit code [1-9]\d*|status 50[0234]|"
    r"panic:|报错|失败|超时|死锁|异常|崩溃)",
    re.IGNORECASE,
)
_VERIFY_SIGNAL_RE = re.compile(
    r"(?:\b\d+\s+passed\b|\b0\s+failed\b|\bexit code 0\b|\b200\s+OK\b|\bverified\b|"
    r"\bresolved\b|\bfixed\b|通过|修复完成|恢复正常)",
    re.IGNORECASE,
)
_ROOT_CAUSE_RE = re.compile(
    r"(?:root cause|because|caused by|fixed by|instead of|solution|workaround|fix:|"
    r"根因|原因在于|解决方法|改为|修复)",
    re.IGNORECASE,
)
_SYMBOL_TAG_RE = re.compile(
    r"\b(?:SQLITE_BUSY|OOMKilled|CrashLoopBackOff|EADDRINUSE|EMFILE|ENOSPC|"
    r"ConnectionResetError|ReadTimeout|RuntimeError|OperationalError|PermissionError|"
    r"TimeoutError|AssertionError|KeyError|ValueError|TypeError|BrokenPipeError)\b"
)
_DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("database", ("sqlite", "postgres", "sql", "fts5", "wal", "deadlock", "transaction")),
    ("kubernetes", ("kubectl", "k8s", "pod", "oomkilled", "crashloop", "kustomize", "pvc")),
    ("docker", ("dockerfile", "docker", "container", "entrypoint", "sigterm", "buildx")),
    ("networking", ("http", "socket", "eaddrinuse", "keep-alive", "timeout", "502", "503", "url")),
    ("python", ("pytest", "asyncio", "fastapi", "uvicorn", "python", "traceback", "venv")),
    ("concurrency", ("thread", "lock", "mutex", "atomic", "refcount", "mmap", "race")),
    ("ml_training", ("cuda", "torch", "fp16", "bf16", "gradient", "embedding", "onnx")),
    ("git", ("git ", "rebase", "submodule", "detached head", "reflog")),
    ("security", ("token", "bearer", "hmac", "traversal", "yaml.safe_load", "secret")),
    ("testing", ("pytest", "unittest", "mock", "fixture", "flaky")),
)
_SUPPORTED_SOURCE_OPTIONS: frozenset[str] = frozenset(
    {
        "distill_url",
        "distill_model",
        "distill_api_key",
        "distill_api_key_env",
        "distill_api_key_file",
        "distill_timeout",
        "default_kind",
        "role_note_key",
        "min_episode_chars",
        "require_technical_signal",
    }
)


@dataclass(frozen=True, slots=True)
class ParsedTurn:
    """Normalized turn extracted from a ``response_item`` record."""

    kind: str
    role: str
    text: str
    tool_name: str = ""
    call_id: str = ""


def _truncate(text: str, limit: int) -> str:
    """Compact whitespace and truncate ``text`` cleanly to ``limit`` characters."""
    compact = re.sub(r"\s+", " ", text).strip()
    return compact if len(compact) <= limit else f"{compact[: max(0, limit - 3)].rstrip()}..."


def _strip_preamble_wrappers(text: str) -> str:
    """Remove Codex prompt wrapper tags such as ``<INSTRUCTIONS>`` and ``<environment_context>``."""
    return _PREAMBLE_BLOCK_RE.sub("", text).strip()


def _extract_content_text(raw_content: Any) -> str:
    """Flatten string or structured content blocks (``[{type, text}]``) to plain text."""
    if isinstance(raw_content, str):
        return raw_content.strip()
    if isinstance(raw_content, Mapping):
        return raw_content["text"].strip() if isinstance(raw_content.get("text"), str) else ""
    if isinstance(raw_content, list):
        return "\n".join(text for block in raw_content if (text := _extract_content_text(block)))
    return ""


@contextmanager
def open_jsonl_stream(path: Path) -> Iterator[TextIO]:
    """Open a ``.jsonl``, ``.jsonl.gz``, or ``.jsonl.zst`` file for UTF-8 line reading."""
    lower_name = path.name.lower()
    if lower_name.endswith(".zst"):
        try:
            import zstandard  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Reading .jsonl.zst files requires the optional 'zstandard' package "
                "(install with `pip install knowflow-kb[zstd]`)."
            ) from exc
        with path.open("rb") as raw_fh, zstandard.ZstdDecompressor().stream_reader(raw_fh) as rdr:
            text_stream = io.TextIOWrapper(rdr, encoding="utf-8", errors="replace")
            try:
                yield text_stream
            finally:
                text_stream.detach()
        return

    if lower_name.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as gz_fh:
            yield gz_fh
    else:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            yield fh


def _parse_response_item(payload: Mapping[str, Any]) -> ParsedTurn | None:
    """Convert a single ``response_item`` payload into a :class:`ParsedTurn`."""
    item_type = str(payload.get("type") or "")
    if item_type == "message":
        role = str(payload.get("role") or "").lower()
        if role not in ALLOWED_MESSAGE_ROLES:
            return None
        text = _strip_preamble_wrappers(_extract_content_text(payload.get("content")))
        return ParsedTurn("message", role, text) if text else None

    if item_type == "agent_message":
        text = _strip_preamble_wrappers(_extract_content_text(payload.get("content")))
        author = str(payload.get("author") or "assistant")
        return ParsedTurn("agent_message", author, text) if text else None

    if item_type in ("custom_tool_call", "function_call"):
        name = str(payload.get("name") or "tool")
        raw = payload.get("input") if item_type == "custom_tool_call" else payload.get("arguments")
        text = (
            json.dumps(raw, ensure_ascii=False)
            if isinstance(raw, (dict, list))
            else ("" if raw is None else str(raw).strip())
        )
        return ParsedTurn("tool_call", "assistant", text, name, str(payload.get("call_id") or ""))

    if item_type in ("custom_tool_call_output", "function_call_output"):
        text = _extract_content_text(payload.get("output"))
        cid = str(payload.get("call_id") or "")
        return ParsedTurn("tool_output", "tool", text, "", cid) if text else None

    return None


def parse_rollout_turns(lines: Sequence[str] | Iterator[str]) -> list[ParsedTurn]:
    """Parse raw JSONL lines into turns while stripping session, context, and preamble blocks."""
    turns: list[ParsedTurn] = []
    for raw_line in lines:
        if not (stripped := raw_line.strip()):
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            logger.debug("Skipping malformed JSONL line in rollout stream")
            continue
        if not isinstance(record, Mapping):
            continue
        rec_type = str(record.get("type") or "")
        payload = record.get("payload")
        if (
            rec_type in DROPPED_RECORD_TYPES
            or rec_type != "response_item"
            or not isinstance(payload, Mapping)
        ):
            continue
        if (turn := _parse_response_item(payload)) is not None:
            turns.append(turn)
    return turns


def segment_episodes(turns: Sequence[ParsedTurn]) -> list[list[ParsedTurn]]:
    """Split a flat turn stream into coherent troubleshooting episodes."""
    episodes: list[list[ParsedTurn]] = []
    current: list[ParsedTurn] = []
    seen_assistant = False
    for turn in turns:
        if turn.kind == "message" and turn.role == "user" and current and seen_assistant:
            episodes.append(current)
            current, seen_assistant = [turn], False
            continue
        current.append(turn)
        if turn.kind in ("message", "agent_message") and turn.role != "user":
            seen_assistant = True
    if current:
        episodes.append(current)
    return episodes


def _match_domains(combined_text: str) -> tuple[str, ...]:
    """Return concrete matched domain names (possibly empty if no domain keywords match)."""
    lower = combined_text.lower()
    return tuple(d for d, kws in _DOMAIN_KEYWORDS if any(kw in lower for kw in kws))[:4]


def _pick_matching_line(texts: Sequence[str], pattern: re.Pattern[str]) -> str:
    """Return the first compact line matching ``pattern``, or an empty string."""
    for block in texts:
        for line in block.splitlines():
            clean = line.strip()
            if clean and pattern.search(clean):
                return _truncate(clean, MAX_FIELD_CHARS)
    return ""


def _has_technical_signal(
    turns: Sequence[ParsedTurn],
    matched_domains: Sequence[str],
    error_sig: str,
    verify_sig: str,
    root_cause: str,
) -> bool:
    """Return True when an episode contains real diagnostic, tool, error, or root-cause signal."""
    if any(turn.kind in ("tool_call", "tool_output") for turn in turns):
        return True
    if error_sig:
        return True
    return bool(root_cause and (verify_sig or matched_domains))


def _build_draft_document(
    turns: Sequence[ParsedTurn],
    *,
    default_kind: str,
    role_note_key: str,
    sanitizer: TextSanitizer,
    require_technical_signal: bool = True,
) -> tuple[Document, str] | None:
    """Deterministically build a generic two-tier ``Document`` from one episode."""
    clean_turns = [(t, sanitizer.sanitize_text(t.text)) for t in turns]
    user_texts = [txt for t, txt in clean_turns if t.kind == "message" and t.role == "user"]
    asst_texts = [
        txt for t, txt in clean_turns if t.kind in ("message", "agent_message") and t.role != "user"
    ]
    tool_calls = [
        f"{t.tool_name}({_truncate(txt, 120)})" for t, txt in clean_turns if t.kind == "tool_call"
    ]
    tool_outputs = [txt for t, txt in clean_turns if t.kind == "tool_output"]
    if not (user_texts or asst_texts or tool_outputs):
        return None

    episode_text = "\n".join(f"[{t.kind}:{t.tool_name or t.role}] {txt}" for t, txt in clean_turns)
    error_sig = _pick_matching_line([*tool_outputs, *user_texts], _ERROR_SIGNAL_RE)
    verify_sig = _pick_matching_line(
        [*reversed(tool_outputs), *reversed(asst_texts)], _VERIFY_SIGNAL_RE
    )
    root_cause = _pick_matching_line(asst_texts, _ROOT_CAUSE_RE)
    matched_domains = _match_domains(episode_text)

    if require_technical_signal and not _has_technical_signal(
        turns, matched_domains, error_sig, verify_sig, root_cause
    ):
        return None

    first_fallback = asst_texts[0] if asst_texts else tool_outputs[0]
    primary = _truncate(
        user_texts[0] if user_texts else (error_sig or first_fallback), MAX_FIELD_CHARS
    )
    last_asst = _truncate(asst_texts[-1], MAX_FIELD_CHARS) if asst_texts else ""
    core_shift = _truncate(
        root_cause
        or last_asst
        or verify_sig
        or "Inspect failing probe output and apply targeted fix.",
        MAX_FIELD_CHARS,
    )
    title = _truncate(error_sig or primary, MAX_TITLE_CHARS)
    trigger_text = (
        f"{primary} | Error signal: {error_sig}"
        if error_sig and error_sig not in primary
        else primary
    )
    situation_trigger = _truncate(trigger_text, MAX_FIELD_CHARS)
    probes = "; ".join(tool_calls[:3]) if tool_calls else "direct diagnostic inspection"
    ev = error_sig or "reproducible fault"
    decision_boundary = _truncate(
        f"Trigger only when observing matching failure evidence ({ev}) "
        f"confirmed via {probes}; skip for healthy routine operations.",
        MAX_FIELD_CHARS,
    )
    trace_parts = [
        f"Symptom: {primary}",
        *(["Probes: " + "; ".join(tool_calls[:MAX_TOOL_SNIPPETS])] if tool_calls else []),
        *([f"Failure evidence: {error_sig}"] if error_sig else []),
        f"Fix / Shift: {core_shift}",
        *([f"Verification: {verify_sig}"] if verify_sig else []),
    ]
    domains = matched_domains if matched_domains else ("engineering",)
    tags = tuple(dict.fromkeys([*domains, *sorted(set(_SYMBOL_TAG_RE.findall(episode_text)))]))[
        :MAX_TAGS
    ]
    digest = hashlib.sha256(
        f"{default_kind}\n{title}\n{situation_trigger}\n{core_shift}".encode()
    ).hexdigest()[:ID_HASH_HEX_LENGTH]

    cue = error_sig or "concrete reproduction"
    verify_note = verify_sig or "Confirm fix with a targeted passing check."
    default_guidance = (
        f"Diagnosis: Verify failing signal ({cue}) before applying fix. Verification: {verify_note}"
    )

    draft = Document(
        id=f"kb:{default_kind}-{digest}",
        title=title,
        kind=default_kind,
        tags=tags,
        facets={"domains": domains},
        summary_fields={
            "situation_trigger": situation_trigger,
            "decision_boundary": decision_boundary,
            "core_shift": core_shift,
        },
        detail_payload={
            "trap_setup": _truncate(error_sig or primary, MAX_FIELD_CHARS),
            "contrastive_trace": _truncate("\n".join(trace_parts), MAX_TRACE_CHARS),
            "role_notes": {role_note_key: default_guidance},
        },
        metadata={
            "source_format": "codex_jsonl",
            "turn_count": len(turns),
            "has_error_signal": bool(error_sig),
            "has_verification": bool(verify_sig),
        },
    )
    return sanitizer.sanitize_document(draft), episode_text


class CodexJsonlSource:
    """Path-agnostic ``DocumentSource`` extracting two-tier cards from Codex rollout JSONL files."""

    def __init__(
        self,
        paths: Sequence[Path],
        distiller: EpisodeDistiller | None = None,
        default_kind: str = DEFAULT_KIND,
        sanitizer: TextSanitizer | None = None,
        min_episode_chars: int = DEFAULT_MIN_EPISODE_CHARS,
        role_note_key: str = DEFAULT_ROLE_NOTE_KEY,
        require_technical_signal: bool = True,
    ) -> None:
        """Initialize the Codex rollout source from explicit files or directories."""
        self._paths: tuple[Path, ...] = tuple(Path(item) for item in paths)
        self._distiller = distiller
        self._default_kind = default_kind
        self._sanitizer = sanitizer or TextSanitizer()
        self._min_episode_chars = min_episode_chars
        self._role_note_key = role_note_key.strip() or DEFAULT_ROLE_NOTE_KEY
        self._require_technical_signal = require_technical_signal

    def _iter_rollout_files(self) -> Iterator[Path]:
        """Yield supported rollout files in deterministic sorted order."""
        for path in self._paths:
            if not path.exists():
                raise FileNotFoundError(f"Rollout source path does not exist: {path}")
            if path.is_file():
                yield path
                continue
            for candidate in sorted(path.rglob("*")):
                if candidate.is_file() and candidate.name.lower().endswith(SUPPORTED_EXTENSIONS):
                    yield candidate

    def iter_documents(self) -> Iterator[Document]:
        """Yield extracted and sanitized ``Document`` instances across all configured files."""
        for file_path in self._iter_rollout_files():
            with open_jsonl_stream(file_path) as stream:
                turns = parse_rollout_turns(stream)
            for ep_turns in segment_episodes(turns):
                built = _build_draft_document(
                    ep_turns,
                    default_kind=self._default_kind,
                    role_note_key=self._role_note_key,
                    sanitizer=self._sanitizer,
                    require_technical_signal=self._require_technical_signal,
                )
                if built is None or len(built[1].strip()) < self._min_episode_chars:
                    continue
                draft, ep_text = built
                doc = draft if self._distiller is None else self._distiller.distill(ep_text, draft)
                if doc is not None:
                    yield self._sanitizer.sanitize_document(doc)


def _coerce_bool(value: Any, *, default: bool = True) -> bool:
    """Coerce CLI string or boolean flag values cleanly."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Expected boolean option value, got {value!r}")


def create_source(paths: Sequence[Path], **options: Any) -> DocumentSource:
    """Plugin factory for ``knowflow-kb ingest --source knowflow_kb.adapters.codex_jsonl``."""
    unknown = sorted(set(options) - _SUPPORTED_SOURCE_OPTIONS)
    if unknown:
        raise ValueError(f"Unsupported codex_jsonl source options: {', '.join(unknown)}")

    return CodexJsonlSource(
        paths=paths,
        distiller=build_distiller_from_options(options),
        default_kind=str(options.get("default_kind") or DEFAULT_KIND).strip() or DEFAULT_KIND,
        min_episode_chars=int(options.get("min_episode_chars") or DEFAULT_MIN_EPISODE_CHARS),
        role_note_key=str(options.get("role_note_key") or DEFAULT_ROLE_NOTE_KEY).strip()
        or DEFAULT_ROLE_NOTE_KEY,
        require_technical_signal=_coerce_bool(
            options.get("require_technical_signal"), default=True
        ),
    )


__all__ = [
    "DEFAULT_DISTILLER_TIMEOUT_SECONDS",
    "DEFAULT_KIND",
    "DEFAULT_MIN_EPISODE_CHARS",
    "DEFAULT_ROLE_NOTE_KEY",
    "DROPPED_RECORD_TYPES",
    "CodexJsonlSource",
    "EpisodeDistiller",
    "OpenAICompatibleDistiller",
    "ParsedTurn",
    "create_source",
    "open_jsonl_stream",
    "parse_rollout_turns",
    "segment_episodes",
]
