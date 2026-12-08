"""Headless HTTP serving layer for KnowFlow KB."""

from knowflow_kb.server.app import (
    DocumentSearchRequest,
    create_app,
    create_app_from_settings,
    load_adapters,
)
from knowflow_kb.server.auth import BearerAuthDependency, resolve_secret
from knowflow_kb.server.config import ServerSettings

__all__ = [
    "BearerAuthDependency",
    "DocumentSearchRequest",
    "ServerSettings",
    "create_app",
    "create_app_from_settings",
    "load_adapters",
    "resolve_secret",
]
