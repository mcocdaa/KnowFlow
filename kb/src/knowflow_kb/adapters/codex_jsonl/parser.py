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
from dataclasses import dataclass, replace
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
MAX_FIELD_CHARS = 200
MAX_TRACE_CHARS = 1200
MAX_TAGS = 8
ID_HASH_HEX_LENGTH = 16

# Top-level rollout record types explicitly stripped to prevent environment/session leakage.
DROPPED_RECORD_TYPES: frozenset[str] = frozenset(
    {
        "session_meta",
        "turn_context",
        "world_state",
        "token_usage_record",
        "compacted",
        "inter_agent_communication_metadata",
    }
)
ALLOWED_MESSAGE_ROLES: frozenset[str] = frozenset({"user", "assistant"})
SUPPORTED_EXTENSIONS: tuple[str, ...] = (".jsonl", ".jsonl.gz", ".jsonl.zst")

# Strip injected Codex system/environment preamble wrappers from user/assistant messages.
_PREAMBLE_BLOCK_RE = re.compile(
    r"^# AGENTS\.md instructions for [^\n]*|"
    r"<(?P<tag>INSTRUCTIONS|environment_context|ADDITIONAL_METADATA|turn_aborted|"
    r"subagent_notification|system_reminder|skill)\b[^>]*>[\s\S]*?(?:</(?P=tag)>|\Z)",
    re.IGNORECASE | re.MULTILINE,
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
    """Visible dialogue or a bounded tool signal, located by physical JSONL line."""

    kind: str
    role: str
    text: str
    line_number: int = 0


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
        if raw_content.get("type", "text") not in ("text", "input_text", "output_text"):
            return ""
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

    if item_type == "agent_message" and payload.get("author", "assistant") == "assistant":
        text = _strip_preamble_wrappers(_extract_content_text(payload.get("content")))
        return ParsedTurn("message", "assistant", text) if text else None

    # Tool arguments and arbitrary stdout can include private files or credentials.
    # Retain only the occurrence of a call and recognized diagnostic tokens.
    if item_type in ("custom_tool_call", "function_call"):
        return ParsedTurn("tool_call", "assistant", "")
    if item_type in ("custom_tool_call_output", "function_call_output"):
        output = _extract_content_text(payload.get("output"))
        signals = [
            m[0] for pat in (_ERROR_SIGNAL_RE, _VERIFY_SIGNAL_RE) if (m := pat.search(output))
        ]
        return ParsedTurn("tool_output", "tool", "\n".join(signals))
    return None


def parse_rollout_turns(lines: Sequence[str] | Iterator[str]) -> list[ParsedTurn]:
    """Read the visible dialogue, collapsing mirrored event/response messages."""
    turns: list[ParsedTurn] = []
    last_message: tuple[str, str] | None = None
    for number, line in enumerate(lines, 1):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            logger.debug("Skipping malformed rollout line %d", number)
            continue
        if not isinstance(record, Mapping):
            continue
        rec_type = record.get("type")
        payload = record.get("payload")
        if rec_type == "session_meta":
            if turns:
                turns.append(ParsedTurn("boundary", "", "", line_number=number))
            last_message = None
            continue
        if not isinstance(payload, Mapping):
            continue
        if rec_type == "response_item":
            turn = _parse_response_item(payload)
        elif rec_type == "event_msg" and payload.get("type") in ("user_message", "agent_message"):
            role = "user" if payload["type"] == "user_message" else "assistant"
            text = _strip_preamble_wrappers(_extract_content_text(payload.get("message")))
            turn = ParsedTurn("message", role, text) if text else None
        else:
            continue
        if turn is None:
            continue
        if turn.kind == "message":
            key = (turn.role, turn.text)
            if key == last_message:
                continue
            last_message = key
        turns.append(replace(turn, line_number=number))
    return turns


def segment_episodes(turns: Sequence[ParsedTurn]) -> list[list[ParsedTurn]]:
    """Keep consecutive user clarifications together, stopping at the next exchange."""
    episodes: list[list[ParsedTurn]] = []
    current: list[ParsedTurn] = []
    seen_assistant = False
    for turn in turns:
        if turn.kind == "boundary" or (turn.role == "user" and seen_assistant):
            if current:
                episodes.append(current)
            current, seen_assistant = [], False
        if turn.kind != "boundary":
            current.append(turn)
            seen_assistant |= turn.kind == "message" and turn.role == "assistant"
    if current:
        episodes.append(current)
    return episodes


def _chunks(messages: Sequence[ParsedTurn]) -> Iterator[list[ParsedTurn]]:
    """Bound each read without silently dropping the tail of a large message."""
    chunk: list[ParsedTurn] = []
    size = 0
    for message in messages:
        remaining = message.text
        prefix_len = len(message.role) + 3
        while remaining:
            room = MAX_TRACE_CHARS - size - prefix_len
            if chunk and room < min(len(remaining), MAX_FIELD_CHARS):
                yield chunk
                chunk, size = [], 0
                continue
            end = min(room, len(remaining))
            if end < len(remaining):
                split = max(remaining.rfind(c, end // 2, end) for c in ("\n", "。", " "))
                if split >= 0:
                    end = split + 1
            chunk.append(replace(message, text=remaining[:end]))
            size += prefix_len + end + 1
            remaining = remaining[end:]
    if chunk:
        yield chunk


def _match_domains(combined_text: str) -> tuple[str, ...]:
    """Return concrete matched domain names (possibly empty if no domain keywords match)."""
    lower = combined_text.lower()
    return tuple(d for d, kws in _DOMAIN_KEYWORDS if any(kw in lower for kw in kws))[:4]


def _documents_for_episode(
    turns: Sequence[ParsedTurn],
    *,
    source_id: str,
    default_kind: str,
    role_note_key: str,
    sanitizer: TextSanitizer,
    min_episode_chars: int,
    require_technical_signal: bool,
) -> Iterator[Document]:
    """Index sanitized excerpts while retaining the original spoken turns for lookup."""
    messages = [
        replace(t, text=sanitizer.sanitize_text(t.text)) for t in turns if t.kind == "message"
    ]
    if not messages or sum(len(t.text) for t in messages) < min_episode_chars:
        return
    signals = "\n".join(t.text for t in turns if t.kind == "tool_output")
    dialogue = "\n".join(t.text for t in messages)
    error = _ERROR_SIGNAL_RE.search(signals) or _ERROR_SIGNAL_RE.search(dialogue)
    verified = _VERIFY_SIGNAL_RE.search(signals) or _VERIFY_SIGNAL_RE.search(dialogue)
    domains = _match_domains(dialogue)
    if require_technical_signal and not (
        any(t.kind in ("tool_call", "tool_output") for t in turns)
        or error
        or (_ROOT_CAUSE_RE.search(dialogue) and (verified or domains))
    ):
        return

    for part, chunk in enumerate(_chunks(messages), 1):
        transcript = "\n".join(f"[{t.role}] {t.text}" for t in chunk)
        digest = hashlib.sha256(f"{default_kind}\n{transcript}".encode()).hexdigest()
        start, end = chunk[0].line_number, chunk[-1].line_number
        locator = f"codex:{source_id}#L{start}-L{end} part {part}"
        prompt = next((t.text for t in chunk if t.role == "user"), "")
        reply = next((t.text for t in reversed(chunk) if t.role == "assistant"), "")
        if not prompt and part > 1 and messages[0].role == "user":
            prompt = messages[0].text
        cue = _truncate(prompt or reply, MAX_FIELD_CHARS)
        tags = tuple(dict.fromkeys([*domains, *_SYMBOL_TAG_RE.findall(transcript)]))[:MAX_TAGS]
        notes: list[str] = []
        if error:
            notes.append(f"Diagnosis: {error[0]}")
        if verified:
            notes.append(f"Verification: {verified[0]}")
        summary = {
            "situation_trigger": cue,
            "decision_boundary": " ".join(notes),
            "core_shift": _truncate(reply, MAX_FIELD_CHARS),
        }
        # Index the whole transcript even when the compact summary omits a turn.
        if any(t.text not in summary.values() for t in chunk):
            summary["excerpt"] = transcript
        yield Document(
            id=f"kb:{default_kind}-{digest[:ID_HASH_HEX_LENGTH]}",
            title=_truncate(prompt or reply, MAX_TITLE_CHARS),
            kind=default_kind,
            tags=tags,
            facets={"domains": domains},
            summary_fields=summary,
            detail_payload={
                "trap_setup": locator,
                "contrastive_trace": transcript,
                "role_notes": {role_note_key: " ".join(notes) or "Sanitized dialogue excerpt."},
            },
            metadata={
                "source_format": "codex_jsonl",
                "source_id": source_id,
                "line_start": start,
                "line_end": end,
                "part": part,
                "turn_count": len(chunk),
                "has_error_signal": bool(error),
                "has_verification": bool(verified),
            },
        )


def _read_source(path: Path) -> tuple[str, list[ParsedTurn]]:
    """Fingerprint the uncompressed UTF-8 source without storing its path or session ID."""
    digest = hashlib.sha256()

    def hashed_lines(stream: TextIO) -> Iterator[str]:
        for line in stream:
            digest.update(line.encode("utf-8"))
            yield line

    with open_jsonl_stream(path) as stream:
        turns = parse_rollout_turns(hashed_lines(stream))
    return digest.hexdigest()[:ID_HASH_HEX_LENGTH], turns


class CodexJsonlSource:
    """Path-agnostic ``DocumentSource`` extracting excerpts from Codex rollout JSONL files."""

    def __init__(
        self,
        paths: Sequence[Path],
        distiller: EpisodeDistiller | None = None,
        default_kind: str = DEFAULT_KIND,
        sanitizer: TextSanitizer | None = None,
        min_episode_chars: int = DEFAULT_MIN_EPISODE_CHARS,
        role_note_key: str = DEFAULT_ROLE_NOTE_KEY,
        require_technical_signal: bool = False,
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
            source_id, turns = _read_source(file_path)
            for episode in segment_episodes(turns):
                for draft in _documents_for_episode(
                    episode,
                    source_id=source_id,
                    default_kind=self._default_kind,
                    role_note_key=self._role_note_key,
                    sanitizer=self._sanitizer,
                    min_episode_chars=self._min_episode_chars,
                    require_technical_signal=self._require_technical_signal,
                ):
                    doc = draft
                    if self._distiller is not None:
                        doc = self._distiller.distill(
                            draft.detail_payload["contrastive_trace"], draft
                        )
                    if doc is not None:
                        yield self._sanitizer.sanitize_document(doc)


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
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
        require_technical_signal=_coerce_bool(options.get("require_technical_signal")),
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
