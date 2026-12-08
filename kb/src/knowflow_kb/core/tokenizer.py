"""Bilingual EN + CJK + code-symbol tokenizer for SQLite FTS5 BM25 retrieval."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

# Matches CJK Unified Ideographs, Extensions, Kana, and Hangul runs.
_CJK_RUN_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]+")

# Matches ASCII alphanumeric / code identifiers (including snake_case, kebab-case, dotted paths).
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*")

# Combined scanner to preserve original token appearance order.
_SEGMENT_RE = re.compile(
    r"(?P<cjk>[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]+)"
    r"|(?P<ascii>[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*)"
)

_PART_SPLIT_RE = re.compile(r"[._-]+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

_EN_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "for",
        "from",
        "had",
        "has",
        "have",
        "having",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "me",
        "might",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "out",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "too",
        "up",
        "us",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

_CJK_STOP_UNIGRAMS: frozenset[str] = frozenset(
    {
        "的",
        "了",
        "在",
        "是",
        "和",
        "与",
        "或",
        "不",
        "有",
        "为",
        "中",
        "上",
        "下",
        "对",
        "将",
        "把",
        "被",
        "给",
        "从",
        "到",
        "以",
        "及",
        "这",
        "那",
        "个",
        "们",
        "也",
        "都",
        "就",
        "会",
        "可",
        "能",
        "要",
        "用",
        "做",
        "时",
        "后",
        "前",
        "里",
        "内",
        "外",
        "请",
        "如",
        "何",
        "什",
        "么",
        "吗",
        "呢",
        "啊",
        "吧",
        "而",
        "但",
        "已",
        "很",
        "还",
    }
)

_CJK_STOP_BIGRAMS: frozenset[str] = frozenset(
    {
        "的是",
        "可以",
        "这个",
        "那个",
        "什么",
        "如何",
        "以及",
        "或者",
        "如果",
        "因为",
        "所以",
        "但是",
        "已经",
        "没有",
        "进行",
        "使用",
        "通过",
        "需要",
        "怎么",
        "请问",
    }
)


def _normalize_text(text: str) -> str:
    """Apply NFKC Unicode normalization and strip null bytes."""
    if not text:
        return ""
    return unicodedata.normalize("NFKC", text).replace("\x00", " ")


def _expand_ascii_token(raw_token: str) -> tuple[str, list[str], list[str]]:
    """Return ``(whole_lower, index_sub_tokens, query_sub_tokens)`` for an ASCII/code token.

    Delimited identifiers (``snake_case``, ``kebab-case``, ``a.b.c``) and 3+ segment
    CamelCase identifiers emit sub-tokens for both indexing and querying. Two-part
    proper nouns (e.g. ``SQLite``, ``PyTorch``, ``PostgreSQL``) emit sub-tokens for
    indexing recall while avoiding BM25 double/triple-counting in queries.
    """
    cleaned = raw_token.strip(".-")
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return "", [], []

    whole = cleaned.lower()
    index_subs: list[str] = []
    query_subs: list[str] = []
    seen: set[str] = {whole}

    parts = [part for part in _PART_SPLIT_RE.split(cleaned) if part]
    has_delim = len(parts) > 1
    for part in parts:
        part_lower = part.lower()
        if part_lower and part_lower not in seen:
            seen.add(part_lower)
            index_subs.append(part_lower)
            if has_delim:
                query_subs.append(part_lower)

        # Split CamelCase / acronym boundaries (e.g. CrashLoopBackOff, OOMKilled),
        # skipping tiny <3-char acronym fragments (e.g. 'sq', 'py', 'g').
        camel_parts = _CAMEL_BOUNDARY_RE.split(part)
        if len(camel_parts) > 1:
            for cpart in camel_parts:
                cpart_lower = cpart.lower()
                if len(cpart_lower) >= 3 and cpart_lower not in seen:
                    seen.add(cpart_lower)
                    index_subs.append(cpart_lower)
                    if len(camel_parts) >= 3:
                        query_subs.append(cpart_lower)

    return whole, index_subs, query_subs


def _is_compound_or_code_token(raw_token: str, whole_lower: str) -> bool:
    """Heuristic for high-signal code identifiers, compound symbols, and error codes."""
    if "_" in whole_lower or "." in whole_lower or "-" in whole_lower:
        return True
    if whole_lower.isdigit() and len(whole_lower) >= 3:
        return True
    return len(_CAMEL_BOUNDARY_RE.split(raw_token)) > 1


def _is_query_noise_ascii(token: str) -> bool:
    """Return True if an ASCII token is trivial stop-noise for search queries."""
    if not token:
        return True
    if token in _EN_STOPWORDS:
        return True
    if len(token) == 1:
        return True
    return False


def tokenize_for_index(text: str) -> str:
    """Tokenize bilingual EN + CJK + code text into space-delimited FTS5 index text.

    Preserves full code identifiers (``snake_case``, ``kebab-case``, ``a.b.c``,
    ``CamelCase``, error codes like ``503``) alongside their split sub-tokens,
    and emits CJK character bigrams plus unigrams for Chinese/CJK coverage.
    """
    normalized = _normalize_text(text)
    if not normalized.strip():
        return ""

    out: list[str] = []
    for match in _SEGMENT_RE.finditer(normalized):
        cjk = match.group("cjk")
        if cjk is not None:
            length = len(cjk)
            if length >= 2:
                for idx in range(length - 1):
                    out.append(cjk[idx : idx + 2])
            for ch in cjk:
                out.append(ch)
            continue

        raw_ascii = match.group("ascii")
        if raw_ascii is not None:
            whole, index_subs, _ = _expand_ascii_token(raw_ascii)
            if whole:
                out.append(whole)
                out.extend(index_subs)

    return " ".join(out)


def tokenize_for_query(text: str, max_terms: int = 32) -> list[str]:
    """Tokenize a search query into deduplicated, noise-filtered, bounded terms.

    Prioritizes high-specificity code identifiers and numeric error codes first,
    then preserves regular English terms and CJK bigrams in natural appearance
    order ahead of split sub-tokens before applying ``max_terms``.
    """
    if max_terms <= 0:
        return []

    normalized = _normalize_text(text)
    if not normalized.strip():
        return []

    priority_terms: list[str] = []
    regular_terms: list[str] = []
    secondary_terms: list[str] = []
    seen_all: set[str] = set()

    def _add(bucket: list[str], term: str) -> None:
        if term not in seen_all:
            seen_all.add(term)
            bucket.append(term)

    for match in _SEGMENT_RE.finditer(normalized):
        cjk = match.group("cjk")
        if cjk is not None:
            length = len(cjk)
            if length == 1:
                if cjk not in _CJK_STOP_UNIGRAMS:
                    _add(regular_terms, cjk)
            else:
                emitted_bigram = False
                for idx in range(length - 1):
                    bigram = cjk[idx : idx + 2]
                    if bigram in _CJK_STOP_BIGRAMS:
                        continue
                    _add(regular_terms, bigram)
                    emitted_bigram = True
                if not emitted_bigram:
                    for ch in cjk:
                        if ch not in _CJK_STOP_UNIGRAMS:
                            _add(secondary_terms, ch)
            continue

        raw_ascii = match.group("ascii")
        if raw_ascii is None:
            continue
        whole, _, query_subs = _expand_ascii_token(raw_ascii)
        if not whole:
            continue

        if not _is_query_noise_ascii(whole):
            if _is_compound_or_code_token(raw_ascii, whole):
                _add(priority_terms, whole)
            else:
                _add(regular_terms, whole)

        for sub in query_subs:
            if not _is_query_noise_ascii(sub):
                _add(secondary_terms, sub)

    combined = priority_terms + regular_terms + secondary_terms
    return combined[:max_terms]


def _quote_fts5_term(term: str) -> str:
    """Safely double-quote a single term for SQLite FTS5 MATCH expressions."""
    escaped = term.replace("\x00", "").replace('"', '""')
    return f'"{escaped}"'


def build_fts5_query_from_terms(terms: Sequence[str]) -> str:
    """Build a syntax-safe SQLite FTS5 ``OR`` query string from pre-extracted terms."""
    if not terms:
        return ""
    return " OR ".join(_quote_fts5_term(term) for term in terms if term)


def build_fts5_query(text: str, max_terms: int = 24) -> str:
    """Build a syntax-safe SQLite FTS5 ``OR`` query string from raw user text.

    Every extracted token is double-quoted so characters such as ``:``, ``-``,
    ``*``, ``(``, ``"``, and ``/`` or FTS5 boolean keywords (``AND``, ``OR``,
    ``NOT``, ``NEAR``) can never trigger FTS5 syntax errors.
    """
    return build_fts5_query_from_terms(tokenize_for_query(text, max_terms=max_terms))


def is_cjk_text(text: str) -> bool:
    """Return True when ``text`` contains any CJK characters."""
    return bool(_CJK_RUN_RE.search(text))


__all__ = [
    "build_fts5_query",
    "build_fts5_query_from_terms",
    "is_cjk_text",
    "tokenize_for_index",
    "tokenize_for_query",
]
