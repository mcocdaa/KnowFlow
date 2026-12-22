# @file backend/rag/extractors.py
# @brief 文档安全抽取、元数据聚合与确定性结构化切片

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .protocols import ExtractedSection, TextExtractor

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 2 * 1024 * 1024
_UUID_PREFIX_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-", re.IGNORECASE)
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

_TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".sh",
        ".sql",
        ".csv",
        ".html",
        ".css",
        ".log",
        ".ini",
        ".cfg",
    }
)
_CODE_EXTENSIONS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".sh", ".sql", ".css", ".html"})
_BUILTIN_TEXT_FIELDS = ("name", "summary", "content_text")
_SKIP_ATTR_KEYS = frozenset(
    {
        "_id",
        "id",
        "file_path",
        "file_type",
        "created_at",
        "updated_at",
        "category_name",
        "rag_visibility",
        "rag_domains",
    }
)


def safe_source(file_path: Any) -> str:
    """将内部存储路径收敛为不含宿主机绝对目录与 UUID 前缀的安全文件名。"""
    if not isinstance(file_path, str) or not file_path.strip():
        return ""
    name = Path(file_path.strip()).name
    return _UUID_PREFIX_RE.sub("", name).strip()


def resolve_upload_file(file_path: Any, upload_dir: str | Path) -> Path | None:
    """仅允许读取严格位于 upload_dir 内的常规文件，阻止路径穿越与符号链接逃逸。"""
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    root = Path(upload_dir).resolve()
    raw = Path(file_path.strip())
    if not raw.is_absolute() and ".." in raw.parts:
        return None
    candidates = [raw] if raw.is_absolute() else [root / raw]
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_file() and resolved.is_relative_to(root):
            return resolved
    return None


def _read_utf8_capped(path: Path) -> str:
    with open(path, "rb") as f:
        data = f.read(MAX_FILE_BYTES)
    return data.decode("utf-8", errors="replace")


class MarkdownTextExtractor:
    def supports(self, path: Path, mime_type: str) -> bool:
        return path.suffix.lower() in (".md", ".markdown") or mime_type.lower() in ("markdown", "text/markdown")

    def extract(self, path: Path, source: str) -> list[ExtractedSection]:
        content = _read_utf8_capped(path)
        sections: list[ExtractedSection] = []
        headings: list[tuple[int, str]] = []
        buffer: list[str] = []
        in_fence = False

        def flush() -> None:
            text = "\n".join(buffer).strip()
            buffer.clear()
            if text:
                heading_path = " > ".join(title for _, title in headings)
                sections.append(ExtractedSection(heading_path=heading_path, text=text, source=source))

        for line in content.splitlines():
            if _FENCE_RE.match(line):
                in_fence = not in_fence
                buffer.append(line)
                continue
            if not in_fence:
                match = _ATX_HEADING_RE.match(line)
                if match:
                    flush()
                    level = len(match.group(1))
                    title = match.group(2).strip()
                    while headings and headings[-1][0] >= level:
                        headings.pop()
                    headings.append((level, title))
                    continue
            buffer.append(line)
        flush()
        return sections


class PlainTextExtractor:
    def supports(self, path: Path, mime_type: str) -> bool:
        ext = path.suffix.lower()
        return ext in _TEXT_EXTENSIONS or (mime_type.lower().startswith("text/") and ext != ".md")

    def extract(self, path: Path, source: str) -> list[ExtractedSection]:
        text = _read_utf8_capped(path).strip()
        return [ExtractedSection(heading_path="", text=text, source=source)] if text else []


class PdfTextExtractor:
    def supports(self, path: Path, mime_type: str) -> bool:
        return path.suffix.lower() == ".pdf" or mime_type.lower() in ("pdf", "application/pdf")

    def extract(self, path: Path, source: str) -> list[ExtractedSection]:
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            sections: list[ExtractedSection] = []
            for index, page in enumerate(reader.pages, start=1):
                text = (page.extract_text() or "").strip()
                if text:
                    sections.append(ExtractedSection(heading_path=f"p.{index}", text=text, source=source))
            return sections
        except Exception as exc:
            logger.warning("PDF 文本抽取失败 (%s): %s", source, exc)
            return []


_EXTRACTORS: list[TextExtractor] = [
    MarkdownTextExtractor(),
    PdfTextExtractor(),
    PlainTextExtractor(),
]


def register_extractor(extractor: TextExtractor, *, prepend: bool = False) -> None:
    """注册自定义文件文本抽取器，支持插件扩展新文档格式。"""
    if prepend:
        _EXTRACTORS.insert(0, extractor)
    else:
        _EXTRACTORS.append(extractor)


def derive_kind(item_doc: Mapping[str, Any]) -> str:
    file_type = str(item_doc.get("file_type") or "").strip().lower()
    file_path = str(item_doc.get("file_path") or "").strip().lower()
    ext = Path(file_path).suffix.lower()
    if file_type in ("markdown", "text/markdown") or ext in (".md", ".markdown"):
        return "markdown"
    if file_type in ("pdf", "application/pdf") or ext == ".pdf":
        return "pdf"
    if ext == ".json" or file_type == "application/json":
        return "json"
    if ext in _CODE_EXTENSIONS:
        return "code"
    if file_type.startswith("text/") or ext in _TEXT_EXTENSIONS:
        return "text"
    return "note"


def _flatten_public_attr(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return " ".join(str(v).strip() for v in value if isinstance(v, str) and v.strip())
    return ""


def extract_item_sections(
    item_doc: Mapping[str, Any],
    key_dict: Mapping[str, Mapping[str, Any]],
    upload_dir: str | Path,
) -> tuple[list[ExtractedSection], str]:
    """抽取知识项非私有元数据及受限上传目录内的文档正文。"""
    source = safe_source(item_doc.get("file_path"))
    sections: list[ExtractedSection] = []

    meta_lines: list[str] = []
    for field_name in _BUILTIN_TEXT_FIELDS:
        key_def = key_dict.get(field_name)
        if key_def is not None and key_def.get("is_private", False):
            continue
        val = item_doc.get(field_name)
        if isinstance(val, str) and val.strip():
            meta_lines.append(val.strip())

    for key_name, val in item_doc.items():
        if key_name in _SKIP_ATTR_KEYS or key_name in _BUILTIN_TEXT_FIELDS:
            continue
        key_def = key_dict.get(key_name)
        if key_def is None or key_def.get("is_private", False):
            continue
        text = _flatten_public_attr(val)
        if text:
            meta_lines.append(text)

    if meta_lines:
        meta_text = "\n".join(dict.fromkeys(meta_lines))
        sections.append(ExtractedSection(heading_path="", text=meta_text, source=source))

    resolved = resolve_upload_file(item_doc.get("file_path"), upload_dir)
    if resolved is not None:
        mime_type = str(item_doc.get("file_type") or "").strip()
        for extractor in _EXTRACTORS:
            if extractor.supports(resolved, mime_type):
                sections.extend(extractor.extract(resolved, source))
                break

    return sections, source


def compute_sha256(text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").splitlines()).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _find_split_point(window: str, min_pos: int) -> int:
    for sep in ("\n\n", "\n", "。", "！", "？", ". ", " "):
        idx = window.rfind(sep, min_pos)
        if idx != -1:
            return idx + len(sep)
    return len(window)


def chunk_sections(
    sections: Sequence[ExtractedSection],
    *,
    max_chars: int = 900,
    overlap: int = 150,
) -> tuple[list[dict[str, str]], str]:
    """将抽取的章节确定性切分为带内容哈希的切片列表，并返回文档级 revision。"""
    max_chars = max(100, max_chars)
    overlap = max(0, min(overlap, max_chars // 2))
    chunks: list[dict[str, str]] = []
    hashes: list[str] = []

    for section in sections:
        text = section.text.replace("\r\n", "\n").strip()
        if not text:
            continue
        prefix = f"[{section.heading_path}]\n" if section.heading_path else ""
        budget = max(80, max_chars - len(prefix))
        start = 0
        while start < len(text):
            end = min(len(text), start + budget)
            if end < len(text):
                split_at = _find_split_point(text[start:end], budget // 2)
                end = start + split_at
            piece = text[start:end].strip()
            if piece:
                full_text = f"{prefix}{piece}" if prefix else piece
                digest = compute_sha256(full_text)
                chunks.append(
                    {
                        "heading_path": section.heading_path,
                        "source": section.source,
                        "text": full_text,
                        "content_sha256": digest,
                    }
                )
                hashes.append(digest)
            if end >= len(text):
                break
            next_start = max(start + 1, end - overlap)
            start = next_start

    item_revision = (
        f"sha256:{hashlib.sha256('\n'.join(hashes).encode('utf-8')).hexdigest()[:16]}" if hashes else "sha256:empty"
    )
    return chunks, item_revision
