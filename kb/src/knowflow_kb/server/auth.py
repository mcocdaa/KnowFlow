"""Optional Bearer authentication and file-based secret resolution for KnowFlow KB."""

from __future__ import annotations

import hmac
import os
from collections.abc import Mapping
from pathlib import Path

from fastapi import Header, HTTPException, status

AUTH_SCHEME_BEARER = "bearer"
DEFAULT_AUTH_REALM = "knowflow-kb"


def resolve_secret(
    env_var: str,
    file_env_var: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve an optional secret from a ``_FILE`` path or direct environment variable.

    Follows the standard container secret convention: if ``file_env_var`` (or
    ``f"{env_var}_FILE"`` when omitted) is set and non-empty, the secret is read
    from that file path. A missing or unreadable configured secret file fails
    closed by raising an ``OSError`` instead of silently disabling auth.

    Args:
        env_var: Direct environment variable name holding the secret value.
        file_env_var: Optional environment variable name holding a path to a
            file containing the secret. Defaults to ``f"{env_var}_FILE"``.
        env: Optional environment mapping; defaults to ``os.environ``.

    Returns:
        Stripped non-empty secret string, or ``None`` if unset/empty.
    """
    source = os.environ if env is None else env
    resolved_file_var = file_env_var if file_env_var is not None else f"{env_var}_FILE"

    raw_file_path = source.get(resolved_file_var, "").strip()
    if raw_file_path:
        secret_text = Path(raw_file_path).read_text(encoding="utf-8").strip()
        return secret_text or None

    raw_value = source.get(env_var, "").strip()
    return raw_value or None


class BearerAuthDependency:
    """FastAPI dependency enforcing optional ``Authorization: Bearer <token>`` auth.

    When initialized with ``None`` or an empty/whitespace string, authentication
    is disabled and every request passes cleanly. When enabled, requests without
    a constant-time matching Bearer token receive HTTP 401.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        realm: str = DEFAULT_AUTH_REALM,
    ) -> None:
        """Initialize the Bearer auth dependency.

        Args:
            token: Expected secret token, or ``None``/empty to disable auth.
            realm: Authentication realm reported in ``WWW-Authenticate``.
        """
        cleaned = token.strip() if token is not None else ""
        self._token_bytes: bytes | None = cleaned.encode("utf-8") if cleaned else None
        self._realm = realm

    @property
    def enabled(self) -> bool:
        """Return ``True`` when Bearer token enforcement is active."""
        return self._token_bytes is not None

    def __call__(
        self,
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> None:
        """Validate the incoming ``Authorization`` header if auth is enabled.

        Args:
            authorization: Value of the HTTP ``Authorization`` header.

        Raises:
            HTTPException: HTTP 401 if auth is enabled and the token is missing,
                malformed, or does not match.
        """
        if self._token_bytes is None:
            return

        if not authorization:
            raise self._unauthorized("Missing bearer token")

        scheme, separator, credentials = authorization.strip().partition(" ")
        presented = credentials.strip()
        if not separator or scheme.lower() != AUTH_SCHEME_BEARER or not presented:
            raise self._unauthorized("Invalid authorization header format")

        if not hmac.compare_digest(presented.encode("utf-8"), self._token_bytes):
            raise self._unauthorized("Invalid bearer token")

    def _unauthorized(self, detail: str) -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": f'Bearer realm="{self._realm}"'},
        )


__all__ = [
    "AUTH_SCHEME_BEARER",
    "DEFAULT_AUTH_REALM",
    "BearerAuthDependency",
    "resolve_secret",
]
