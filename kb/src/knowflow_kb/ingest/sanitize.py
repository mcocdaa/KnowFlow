"""Deterministic text and document sanitization for KB ingestion."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from knowflow_kb.core.models import Document

DEFAULT_PATH_REPLACEMENT = "<LOCAL_PATH>"
DEFAULT_URL_CREDENTIALS_REPLACEMENT = r"\1<REDACTED>@"
DEFAULT_SECRET_REPLACEMENT = "<REDACTED_SECRET>"
DEFAULT_EMAIL_REPLACEMENT = "<REDACTED_EMAIL>"

_TRAILING_PUNCTUATION = ".,;!?"

# Match RFC 3986 URI schemes carrying embedded userinfo (user@ or user:pass@).
_URL_CREDENTIALS_PATTERN = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]{1,20}://)([^/\s@:]+(?::[^/\s@]*)?)@"
)

# Secret / credential token patterns (ordered from multi-line blocks to prefixed tokens).
_PEM_PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_BEARER_TOKEN_PATTERN = re.compile(
    r"(?i)\b((?:Bearer|Authorization[ \t]*:[ \t]*Basic)[ \t]+)[A-Za-z0-9._~+/-]+=*"
)
_ASSIGNED_SECRET_PATTERN = re.compile(
    r"""(?ix)(\b(?:[a-z0-9]+[_-])*(?:api[_-]?key|token|password|passwd|secret|access[_-]?key)"""
    r"""["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'[^']*'|[^\s,;&"'}]+)"""
)
_COOKIE_HEADER_PATTERN = re.compile(r"(?im)\b((?:set-)?cookie:\s*)[^\r\n]+")
_API_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
)

_EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# Local absolute user home paths on POSIX (/home/<user>/..., /Users/<user>/...) and Windows.
_POSIX_HOME_PATH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:home|Users)/[A-Za-z0-9._-]+(?:/[^\s'\"`<>|;,)\]}]*)?"
)
_WINDOWS_USER_PATH_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_.-])[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9._-]+(?:[/\\][^\s'\"`<>|;,)\]}]*)?"
)


def _coerce_custom_patterns(
    patterns: Sequence[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Validate and freeze custom ``(pattern, replacement)`` pairs."""
    normalized: list[tuple[str, str]] = []
    for item in patterns:
        if len(item) != 2:
            raise ValueError(f"Each custom pattern must be a (regex, replacement) pair: {item!r}")
        pattern_str, replacement = item
        normalized.append((str(pattern_str), str(replacement)))
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class SanitizerConfig:
    """Configuration controlling redaction rules in :class:`TextSanitizer`."""

    redact_paths: bool = True
    redact_credentials_in_urls: bool = True
    redact_secrets: bool = True
    redact_emails: bool = True
    custom_patterns: tuple[tuple[str, str], ...] = ()
    path_replacement: str = DEFAULT_PATH_REPLACEMENT
    url_credentials_replacement: str = DEFAULT_URL_CREDENTIALS_REPLACEMENT
    secret_replacement: str = DEFAULT_SECRET_REPLACEMENT
    email_replacement: str = DEFAULT_EMAIL_REPLACEMENT

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "custom_patterns",
            _coerce_custom_patterns(self.custom_patterns),
        )


class TextSanitizer:
    """Deterministic text and :class:`Document` redactor for safe KB ingestion."""

    def __init__(self, config: SanitizerConfig | None = None) -> None:
        """Initialize the sanitizer and pre-compile custom regex patterns.

        Args:
            config: Optional :class:`SanitizerConfig`. Defaults to all built-in redactions on.
        """
        self._config = config or SanitizerConfig()
        self._compiled_custom: tuple[tuple[re.Pattern[str], str], ...] = tuple(
            (re.compile(pattern), replacement)
            for pattern, replacement in self._config.custom_patterns
        )

    @property
    def config(self) -> SanitizerConfig:
        """Return the immutable configuration backing this sanitizer."""
        return self._config

    def _replace_path_preserving_punctuation(self, match: re.Match[str]) -> str:
        """Replace a matched path token while preserving trailing sentence punctuation."""
        raw = match.group(0)
        stripped = raw.rstrip(_TRAILING_PUNCTUATION)
        suffix = raw[len(stripped) :]
        return f"{self._config.path_replacement}{suffix}"

    def sanitize_text(self, text: str) -> str:
        """Redact paths, embedded URL credentials, secrets, emails, and custom patterns.

        Args:
            text: Raw input string.

        Returns:
            Sanitized string with sensitive literals replaced.
        """
        if not text:
            return text

        result = text
        cfg = self._config

        if cfg.redact_credentials_in_urls:
            result = _URL_CREDENTIALS_PATTERN.sub(cfg.url_credentials_replacement, result)

        if cfg.redact_secrets:
            result = _PEM_PRIVATE_KEY_PATTERN.sub(cfg.secret_replacement, result)
            result = _BEARER_TOKEN_PATTERN.sub(rf"\1{cfg.secret_replacement}", result)
            for pattern in (_ASSIGNED_SECRET_PATTERN, _COOKIE_HEADER_PATTERN):
                result = pattern.sub(lambda m: m[1] + cfg.secret_replacement, result)
            for pattern in _API_KEY_PATTERNS:
                result = pattern.sub(cfg.secret_replacement, result)

        if cfg.redact_emails:
            result = _EMAIL_PATTERN.sub(cfg.email_replacement, result)

        if cfg.redact_paths:
            result = _POSIX_HOME_PATH_PATTERN.sub(
                self._replace_path_preserving_punctuation,
                result,
            )
            result = _WINDOWS_USER_PATH_PATTERN.sub(
                self._replace_path_preserving_punctuation,
                result,
            )

        for compiled, replacement in self._compiled_custom:
            result = compiled.sub(replacement, result)

        return result

    def _sanitize_value(self, value: Any) -> Any:
        """Recursively sanitize nested strings, lists, tuples, and mappings."""
        if isinstance(value, str):
            return self.sanitize_text(value)
        if isinstance(value, Mapping):
            return {str(k): self._sanitize_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._sanitize_value(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self._sanitize_value(item) for item in value)
        return value

    def sanitize_document(self, doc: Document) -> Document:
        """Return a new :class:`Document` with all text fields recursively sanitized.

        Sanitizes ``title``, ``summary_fields``, ``detail_payload``, and ``metadata``.

        Args:
            doc: Source document.

        Returns:
            New sanitized immutable ``Document``.
        """
        sanitized_summary = {
            key: self.sanitize_text(val) for key, val in doc.summary_fields.items()
        }
        sanitized_detail = self._sanitize_value(doc.detail_payload)
        sanitized_metadata = self._sanitize_value(doc.metadata)

        return Document(
            id=doc.id,
            title=self.sanitize_text(doc.title),
            kind=doc.kind,
            tags=tuple(self.sanitize_text(tag) for tag in doc.tags),
            facets={
                k: tuple(self.sanitize_text(v) for v in vals) for k, vals in doc.facets.items()
            },
            summary_fields=sanitized_summary,
            detail_payload=sanitized_detail,
            metadata=sanitized_metadata,
        )


__all__ = [
    "DEFAULT_EMAIL_REPLACEMENT",
    "DEFAULT_PATH_REPLACEMENT",
    "DEFAULT_SECRET_REPLACEMENT",
    "DEFAULT_URL_CREDENTIALS_REPLACEMENT",
    "SanitizerConfig",
    "TextSanitizer",
]
