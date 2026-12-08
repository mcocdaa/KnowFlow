"""Environment-driven configuration for the headless KnowFlow KB HTTP server."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from knowflow_kb.server.auth import resolve_secret

DEFAULT_SNAPSHOT_ROOT = Path("snapshots")
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_EMBEDDER = "fastembed"
DEFAULT_EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_EMBEDDING_THREADS = 2
DEFAULT_RERANKER = "none"
DEFAULT_MAX_CACHED_REVISIONS = 2
DEFAULT_S3_REGION = "us-east-1"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8080

MIN_PORT = 1
MAX_PORT = 65535
MIN_EMBEDDING_THREADS = 1
MIN_CACHED_REVISIONS = 1

SUPPORTED_EMBEDDERS = frozenset({"fastembed", "openai_http", "hashing", "none"})
SUPPORTED_RERANKERS = frozenset({"none", "fastembed"})

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_VALUES = frozenset({"0", "false", "no", "off", ""})


def _parse_bool(raw: str | None, *, default: bool, env_var: str) -> bool:
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUTHY_VALUES:
        return True
    if normalized in _FALSY_VALUES:
        return False
    raise ValueError(f"Invalid boolean value for {env_var}: {raw!r}")


def _parse_float(raw: str | None, *, default: float, env_var: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid float value for {env_var}: {raw!r}") from exc


def _parse_int(raw: str | None, *, default: int, env_var: str) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer value for {env_var}: {raw!r}") from exc


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _optional_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned or None


def _optional_path(raw: str | None) -> Path | None:
    cleaned = _optional_str(raw)
    return Path(cleaned) if cleaned is not None else None


@dataclass(frozen=True, slots=True)
class ServerSettings:
    """Immutable runtime settings for the headless KnowFlow KB HTTP server."""

    snapshot_root: Path = DEFAULT_SNAPSHOT_ROOT
    poll_interval: float = DEFAULT_POLL_INTERVAL
    embedder: str = DEFAULT_EMBEDDER
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    embedding_cache_dir: Path | None = None
    embedding_threads: int = DEFAULT_EMBEDDING_THREADS
    local_files_only: bool = False
    embedding_base_url: str | None = None
    embedding_api_key: str | None = field(default=None, repr=False)
    reranker: str = DEFAULT_RERANKER
    reranker_model: str | None = None
    adapters: tuple[str, ...] = ()
    api_token: str | None = field(default=None, repr=False)
    admin_token: str | None = field(default=None, repr=False)
    enable_admin_reload: bool = False
    max_cached_revisions: int = DEFAULT_MAX_CACHED_REVISIONS
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_prefix: str = ""
    s3_access_key: str | None = field(default=None, repr=False)
    s3_secret_key: str | None = field(default=None, repr=False)
    s3_region: str = DEFAULT_S3_REGION
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT

    def __post_init__(self) -> None:
        object.__setattr__(self, "snapshot_root", Path(self.snapshot_root))
        if self.embedding_cache_dir is not None:
            object.__setattr__(self, "embedding_cache_dir", Path(self.embedding_cache_dir))

        embedder = self.embedder.strip().lower()
        if embedder not in SUPPORTED_EMBEDDERS:
            raise ValueError(
                f"Unsupported embedder {self.embedder!r}; expected one of "
                f"{sorted(SUPPORTED_EMBEDDERS)}"
            )
        object.__setattr__(self, "embedder", embedder)

        reranker = self.reranker.strip().lower()
        if reranker not in SUPPORTED_RERANKERS:
            raise ValueError(
                f"Unsupported reranker {self.reranker!r}; expected one of "
                f"{sorted(SUPPORTED_RERANKERS)}"
            )
        object.__setattr__(self, "reranker", reranker)

        if self.poll_interval < 0.0:
            raise ValueError(f"poll_interval must be >= 0.0, got {self.poll_interval}")
        if self.embedding_threads < MIN_EMBEDDING_THREADS:
            raise ValueError(
                f"embedding_threads must be >= {MIN_EMBEDDING_THREADS}, "
                f"got {self.embedding_threads}"
            )
        if self.max_cached_revisions < MIN_CACHED_REVISIONS:
            raise ValueError(
                f"max_cached_revisions must be >= {MIN_CACHED_REVISIONS}, "
                f"got {self.max_cached_revisions}"
            )
        if not (MIN_PORT <= self.port <= MAX_PORT):
            raise ValueError(f"port must be in [{MIN_PORT}, {MAX_PORT}], got {self.port}")

        cleaned_adapters = tuple(spec.strip() for spec in self.adapters if spec.strip())
        object.__setattr__(self, "adapters", cleaned_adapters)

    @property
    def uses_s3_source(self) -> bool:
        """Return ``True`` when S3 snapshot sync is configured."""
        return bool(self.s3_endpoint and self.s3_bucket)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ServerSettings:
        """Load validated ``ServerSettings`` from environment variables.

        Args:
            env: Optional environment mapping; defaults to ``os.environ``.

        Returns:
            A validated immutable ``ServerSettings`` instance.
        """
        source = os.environ if env is None else env
        snapshot_root_raw = _optional_str(source.get("KNOWFLOW_KB_SNAPSHOT_ROOT"))

        return cls(
            snapshot_root=(
                Path(snapshot_root_raw) if snapshot_root_raw is not None else DEFAULT_SNAPSHOT_ROOT
            ),
            poll_interval=_parse_float(
                source.get("KNOWFLOW_KB_POLL_INTERVAL"),
                default=DEFAULT_POLL_INTERVAL,
                env_var="KNOWFLOW_KB_POLL_INTERVAL",
            ),
            embedder=_optional_str(source.get("KNOWFLOW_KB_EMBEDDER")) or DEFAULT_EMBEDDER,
            embedding_model=(
                _optional_str(source.get("KNOWFLOW_KB_EMBEDDING_MODEL")) or DEFAULT_EMBEDDING_MODEL
            ),
            embedding_cache_dir=_optional_path(source.get("KNOWFLOW_KB_EMBEDDING_CACHE_DIR")),
            embedding_threads=_parse_int(
                source.get("KNOWFLOW_KB_EMBEDDING_THREADS"),
                default=DEFAULT_EMBEDDING_THREADS,
                env_var="KNOWFLOW_KB_EMBEDDING_THREADS",
            ),
            local_files_only=_parse_bool(
                source.get("KNOWFLOW_KB_LOCAL_FILES_ONLY"),
                default=False,
                env_var="KNOWFLOW_KB_LOCAL_FILES_ONLY",
            ),
            embedding_base_url=_optional_str(source.get("KNOWFLOW_KB_EMBEDDING_BASE_URL")),
            embedding_api_key=resolve_secret(
                "KNOWFLOW_KB_EMBEDDING_API_KEY",
                "KNOWFLOW_KB_EMBEDDING_API_KEY_FILE",
                env=source,
            ),
            reranker=_optional_str(source.get("KNOWFLOW_KB_RERANKER")) or DEFAULT_RERANKER,
            reranker_model=_optional_str(source.get("KNOWFLOW_KB_RERANKER_MODEL")),
            adapters=_parse_csv(source.get("KNOWFLOW_KB_ADAPTERS")),
            api_token=resolve_secret(
                "KNOWFLOW_KB_API_TOKEN",
                "KNOWFLOW_KB_API_TOKEN_FILE",
                env=source,
            ),
            admin_token=resolve_secret(
                "KNOWFLOW_KB_ADMIN_TOKEN",
                "KNOWFLOW_KB_ADMIN_TOKEN_FILE",
                env=source,
            ),
            enable_admin_reload=_parse_bool(
                source.get("KNOWFLOW_KB_ENABLE_ADMIN_RELOAD"),
                default=False,
                env_var="KNOWFLOW_KB_ENABLE_ADMIN_RELOAD",
            ),
            max_cached_revisions=_parse_int(
                source.get("KNOWFLOW_KB_MAX_CACHED_REVISIONS"),
                default=DEFAULT_MAX_CACHED_REVISIONS,
                env_var="KNOWFLOW_KB_MAX_CACHED_REVISIONS",
            ),
            s3_endpoint=_optional_str(source.get("KNOWFLOW_KB_S3_ENDPOINT")),
            s3_bucket=_optional_str(source.get("KNOWFLOW_KB_S3_BUCKET")),
            s3_prefix=(source.get("KNOWFLOW_KB_S3_PREFIX") or "").strip(),
            s3_access_key=resolve_secret(
                "KNOWFLOW_KB_S3_ACCESS_KEY",
                "KNOWFLOW_KB_S3_ACCESS_KEY_FILE",
                env=source,
            ),
            s3_secret_key=resolve_secret(
                "KNOWFLOW_KB_S3_SECRET_KEY",
                "KNOWFLOW_KB_S3_SECRET_KEY_FILE",
                env=source,
            ),
            s3_region=_optional_str(source.get("KNOWFLOW_KB_S3_REGION")) or DEFAULT_S3_REGION,
            host=_optional_str(source.get("KNOWFLOW_KB_HOST")) or DEFAULT_HOST,
            port=_parse_int(
                source.get("KNOWFLOW_KB_PORT"),
                default=DEFAULT_PORT,
                env_var="KNOWFLOW_KB_PORT",
            ),
        )


__all__ = [
    "DEFAULT_EMBEDDER",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_EMBEDDING_THREADS",
    "DEFAULT_HOST",
    "DEFAULT_MAX_CACHED_REVISIONS",
    "DEFAULT_POLL_INTERVAL",
    "DEFAULT_PORT",
    "DEFAULT_RERANKER",
    "DEFAULT_S3_REGION",
    "DEFAULT_SNAPSHOT_ROOT",
    "MAX_PORT",
    "MIN_CACHED_REVISIONS",
    "MIN_EMBEDDING_THREADS",
    "MIN_PORT",
    "SUPPORTED_EMBEDDERS",
    "SUPPORTED_RERANKERS",
    "ServerSettings",
]
