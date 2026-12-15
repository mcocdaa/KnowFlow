"""Offline source for explicitly selected UTF-8 documents and JSONL string fields."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from knowflow_kb.core.models import Document
from knowflow_kb.core.protocols import DocumentSource
from knowflow_kb.ingest.sanitize import TextSanitizer

_EXTENSIONS = {"text": {".txt", ".md", ".markdown"}, "jsonl": {".jsonl"}}
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_FIELD = re.compile(r"[\w-]+(?:\.[\w-]+)*")
_PRIVATE_FIELD = re.compile(
    r"(?:^|[_-])(?:id|uuid|guid|path|filename|password|passwd|token|secret|api[_-]?key)$",
    re.IGNORECASE,
)
_SANITIZER = TextSanitizer()
_CHUNK_CHARS = 480
_BOUNDARIES = (re.compile(r"\n[ \t]*\n"), re.compile(r"\n|[。！？]|[.!?](?=\s)"), re.compile(r"\s"))


def _csv(value: str) -> tuple[str, ...]:
    items = tuple(item.strip() for item in value.split(","))
    if not all(items) or len(set(items)) != len(items):
        raise ValueError("Expected unique, non-empty comma-separated values")
    return items


def _field(record: Any, path: str) -> str:
    for key in path.split("."):
        if not isinstance(record, dict) or key not in record:
            raise ValueError("Missing selected field")
        record = record[key]
    if not isinstance(record, str) or not record.strip():
        raise ValueError("Selected fields must be non-empty strings")
    return record


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous JSON object")
    return result


def _invalid_number(_: str) -> None:
    raise ValueError("Invalid JSON number")


def _chunks(text: str, prefix: str = "") -> Iterator[tuple[int, int, str]]:
    """Prefer paragraph and sentence boundaries, keeping every character of long lines."""
    limit = _CHUNK_CHARS - len(prefix)
    start, line = 0, 1
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            for boundary in _BOUNDARIES:
                cut = max(
                    (m.end() for m in boundary.finditer(text, start + limit // 2, end)),
                    default=0,
                )
                if cut:
                    end = cut
                    break
        chunk = text[start:end]
        yield line, line + chunk[:-1].count("\n"), prefix + chunk
        line += chunk.count("\n")
        start = end


@dataclass(frozen=True, slots=True)
class _TextRecords:
    paths: tuple[Path, ...]
    format: str
    source_label: str
    kind: str
    domains: tuple[str, ...]
    title_field: str
    text_fields: tuple[str, ...]

    def _records(self, stream: TextIO) -> Iterator[tuple[int, str, tuple[str, ...]]]:
        if self.format == "text":
            yield 0, "", (stream.read(),)
            return
        for number, raw in enumerate(stream, 1):
            if not raw.strip():
                continue
            try:
                obj = json.loads(
                    raw, object_pairs_hook=_unique_object, parse_constant=_invalid_number
                )
                title = _field(obj, self.title_field) if self.title_field else ""
                selected = tuple(_field(obj, key) for key in self.text_fields)
            except (ValueError, RecursionError):
                raise ValueError(
                    f"Invalid JSONL record or selected fields on line {number}"
                ) from None
            yield number, title, selected

    def _documents(self, line: int, title: str, values: tuple[str, ...]) -> Iterator[Document]:
        if not values[0].strip() or any("\x00" in value for value in (title, *values)):
            raise ValueError("Expected non-empty text without NUL characters")
        # Redact whole values before splitting, including secrets spanning chunk boundaries.
        original_lines = values[0].count("\n") + int(not values[0].endswith("\n"))
        parts = [
            (f"[{self.text_fields[i]}] " if len(values) > 1 else "", _SANITIZER.sanitize_text(v))
            for i, v in enumerate(values)
        ]
        text = "\n\n".join(prefix + value for prefix, value in parts)
        clean_title = _SANITIZER.sanitize_text(title) or text.lstrip().partition("\n")[0].lstrip(
            "# "
        )
        # Ignore file paths, private IDs, and unselected fields even when computing identity.
        identity = [self.source_label, self.format, self.kind, self.domains, clean_title, text]
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:20]
        source = f"{self.source_label}:{digest}"
        changed_lines = original_lines != text.count("\n") + int(not text.endswith("\n"))
        # Keep a short before/after pair together. Repeat the field label on long continuations.
        chunks = (
            _chunks(text)
            if len(text) <= _CHUNK_CHARS
            else (chunk for prefix, value in parts for chunk in _chunks(value, prefix))
        )
        for part, (start, end, excerpt) in enumerate(chunks, 1):
            if not excerpt.strip():
                continue
            if line:
                start = end = line
            elif changed_lines:
                # A multiline redaction can merge source lines. Cite the full original range.
                start, end = 1, original_lines
            cue = " ".join(excerpt.split())[:180]
            summary = {"situation_trigger": cue}
            if cue != excerpt.strip():
                summary["excerpt"] = excerpt
            yield Document(
                id=f"kb:{source}-{part}",
                title=clean_title[:100],
                kind=self.kind,
                facets={"domains": self.domains},
                summary_fields=summary,
                detail_payload={
                    "trap_setup": f"{source}#L{start}-L{end} part {part}",
                    "contrastive_trace": excerpt,
                },
                metadata={
                    "source_format": self.format,
                    "source_label": self.source_label,
                    "source_id": digest,
                    "line_start": start,
                    "line_end": end,
                    "part": part,
                },
            )

    def iter_documents(self) -> Iterator[Document]:
        for path in self.paths:
            if not path.is_file() or path.suffix.lower() not in _EXTENSIONS[self.format]:
                raise ValueError("Expected an explicit local file matching the source format")
            emitted = False
            try:
                with path.open(encoding="utf-8-sig") as stream:
                    for row in self._records(stream):
                        yield from self._documents(*row)
                        emitted = True
            except (UnicodeError, OSError):
                raise ValueError("Cannot read source as UTF-8 text") from None
            if not emitted:
                raise ValueError("Empty source file")


def create_source(paths: Sequence[Path], **options: Any) -> DocumentSource:
    """Load explicit files. JSONL requires a comma-separated allowlist of dotted string fields."""
    if not paths or options.keys() - {
        "format",
        "source_label",
        "kind",
        "domains",
        "title_field",
        "text_fields",
    }:
        raise ValueError("Expected input files and supported text_records options")
    if not all(isinstance(v, str) for v in options.values()):
        raise ValueError("Source options must be strings")
    fmt = options.get("format")
    if fmt not in _EXTENSIONS:
        raise ValueError("format must be text or jsonl")
    label, kind = options.get("source_label", ""), options.get("kind", "reference")
    domains = _csv(options["domains"]) if "domains" in options else ()
    if (
        not _LABEL.fullmatch(label)
        or not _LABEL.fullmatch(kind)
        or any(not re.fullmatch(r"[\w-]{1,64}", d) for d in domains)
        or any(_SANITIZER.sanitize_text(v) != v for v in (label, kind, *domains))
    ):
        raise ValueError("Expected safe source_label, kind and domains")
    if fmt == "text" and options.keys() & {"title_field", "text_fields"}:
        raise ValueError("Field selection is only valid for jsonl")
    title = options.get("title_field", "")
    fields = _csv(options.get("text_fields", "")) if fmt == "jsonl" else ()
    names = (*fields, title) if "title_field" in options else fields
    if title in fields or any(
        len(name) > 128
        or not _FIELD.fullmatch(name)
        or any(
            _PRIVATE_FIELD.search(key) or key.endswith(("Id", "ID", "Path"))
            for key in name.split(".")
        )
        for name in names
    ):
        raise ValueError("Expected distinct, non-sensitive dotted field names")
    return _TextRecords(tuple(map(Path, paths)), fmt, label, kind, domains, title, fields)
