# @file backend/test/test_rag_retrieval_plugin.py
# @brief rag_retrieval 插件加载、Key 注册、零 Token 暴露状态与可见性接口测试

from __future__ import annotations

import json
import secrets
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.errors import register_exception_handlers
from test.plugin_helpers import load_plugin_backend

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins" / "rag_retrieval"


@pytest.fixture
def plugin_client():
    mod = load_plugin_backend("rag_retrieval")
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(mod.router, prefix="/api/v1/plugins/rag_retrieval")
    return TestClient(app), mod


def test_plugin_manifest_declares_expected_keys():
    manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["name"] == "rag_retrieval"
    key_names = {k["name"] for k in manifest["keys"]}
    assert key_names == {"rag_visibility", "rag_domains"}
    for key_def in manifest["keys"]:
        assert key_def["delete_with_plugin"] is False


def test_status_never_leaks_tokens(plugin_client, monkeypatch):
    client, mod = plugin_client
    secret_token = "tok-super-secret-" + secrets.token_hex(8)
    monkeypatch.setenv("RETRIEVAL_API_TOKEN", secret_token)
    monkeypatch.setenv("RETRIEVAL_COLLECTIONS_JSON", json.dumps({"handbook": ["eng"]}))

    with patch.object(
        mod.rag_manager,
        "status",
        new=AsyncMock(return_value={"indexed_items": 3, "total_chunks": 9}),
    ):
        resp = client.get("/api/v1/plugins/rag_retrieval/status")
    assert resp.status_code == 200
    assert secret_token not in resp.text
    data = resp.json()["data"]
    assert data["external_enabled"] is True
    assert data["published_collections"] == [
        {"knowledge_id": "handbook", "categories": ["eng"], "require_opt_in": False}
    ]
    assert data["index"] == {"indexed_items": 3, "total_chunks": 9}


def test_update_visibility_validates_enum_and_persists(plugin_client):
    client, mod = plugin_client
    bad = client.put(
        "/api/v1/plugins/rag_retrieval/items/abc/visibility",
        json={"rag_visibility": "invalid"},
    )
    assert bad.status_code == 400

    with (
        patch.object(mod, "get_item_or_404", new=AsyncMock(return_value={"item": {"id": "abc"}})),
        patch.object(
            mod.item_manager,
            "update",
            new=AsyncMock(
                return_value={
                    "item": {"id": "abc"},
                    "attributes": {"rag_visibility": "public", "rag_domains": ["backend", "docs"]},
                }
            ),
        ),
    ):
        resp = client.put(
            "/api/v1/plugins/rag_retrieval/items/abc/visibility",
            json={"rag_visibility": "public", "rag_domains": [" backend ", "docs", "docs"]},
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["rag_visibility"] == "public"
    assert data["rag_domains"] == ["backend", "docs"]
