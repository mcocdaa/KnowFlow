# @file backend/config/settings.py
# @brief 项目配置：端口、目录、AI密钥、跨域、MongoDB
# @create 2026-03-06 10:00:00

import json
import logging
import os
import sys
from typing import Any

from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


# Secrets 配置：定义每个 secret 的重要性级别与默认值
SECRETS_CONFIG = {
    "MONGODB_URL": {
        "required": True,
        "default": "mongodb://localhost:27017",
        "error_msg": "MongoDB 连接 URL 未配置",
        "warning_msg": "MongoDB 连接 URL 未配置",
    },
    "DOUBAO_API_KEY": {
        "required": False,
        "default": "",
        "warning_msg": "AI 功能（语义搜索）将不可用。如需启用，请配置 DOUBAO_API_KEY",
    },
}


def _read_secret_file(path: str) -> str:
    """读取 secret 文件：忽略空行与 # 注释行（.example 模板约定），返回剩余内容"""
    with open(path, encoding="utf-8") as f:
        lines = [line.strip() for line in f]
    return "\n".join(line for line in lines if line and not line.startswith("#")).strip()


def read_secret(secret_name: str, default: str = "") -> str:
    """读取 secret，优先级：{NAME}_FILE 环境变量 > secrets/{name}.txt > secrets/{name} > 环境变量 > default"""
    file_env_var = f"{secret_name}_FILE"
    if file_env_var in os.environ:
        file_path = os.environ[file_env_var]
        if os.path.exists(file_path):
            return _read_secret_file(file_path)

    secrets_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "secrets")
    for secret_path in (
        os.path.join(secrets_dir, f"{secret_name.lower()}.txt"),
        os.path.join(secrets_dir, secret_name),
    ):
        if os.path.exists(secret_path):
            return _read_secret_file(secret_path)

    if secret_name in os.environ:
        return os.environ[secret_name]

    return default


def validate_secrets():
    """
    分级验证 secrets（支持 Docker Secrets 和本地文件两种模式）
    - required=True: 缺失时报错，阻断启动
    - required=False: 缺失时警告，继续启动
    """
    warnings = []
    errors = []

    for secret_name, config in SECRETS_CONFIG.items():
        secret_value = read_secret(secret_name, config.get("default", ""))
        is_missing = not secret_value.strip()

        if is_missing:
            if config.get("required", False):
                errors.append(f"  - {secret_name}: {config.get('error_msg', 'Required')}")
            else:
                warnings.append(f"  - {secret_name}: {config['warning_msg']}")

    # 打印警告（不阻断启动）
    if warnings:
        print("\n" + "=" * 60, file=sys.stderr)
        print("⚠️  Secrets 警告（部分功能受限）：", file=sys.stderr)
        for w in warnings:
            print(f"   {w}", file=sys.stderr)
        print("=" * 60 + "\n", file=sys.stderr)

    # 报错（阻断启动）
    if errors:
        raise RuntimeError(
            "\n" + "=" * 60 + "\n"
            "❌ 缺少必需的 Secrets 配置：\n" + "\n".join(errors) + "\n\n请通过以下方式之一配置：\n"
            "1. Docker: 设置 {SECRET_NAME}_FILE 环境变量指向 secret 文件\n"
            "2. 本地: 在 secrets/ 目录下创建对应文件\n"
            "3. 环境变量: 直接设置 {SECRET_NAME} 环境变量\n"
            "=" * 60
        )


# 运行验证
validate_secrets()


API_VERSION = os.getenv("API_VERSION", "v1")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)

DATA_DIR = os.getenv("DATA_DIR", os.path.join(BACKEND_DIR, "data"))
UPLOAD_DIR = os.getenv("UPLOAD_DIR", os.path.join(DATA_DIR, "uploads"))

DEFAULT_KEYS_PATH = os.getenv("DEFAULT_KEYS_PATH", os.path.join(DATA_DIR, "default", "keys.yaml"))
DEFAULT_CATEGORIES_PATH = os.getenv("DEFAULT_CATEGORIES_PATH", os.path.join(DATA_DIR, "default", "categories.yaml"))

_raw_plugins_dir = os.getenv("PLUGINS_DIR", os.path.join(PROJECT_ROOT, "plugins"))
if not os.path.isabs(_raw_plugins_dir):
    _candidate_cwd = os.path.abspath(_raw_plugins_dir)
    _candidate_root = os.path.abspath(os.path.join(PROJECT_ROOT, _raw_plugins_dir))
    if not os.path.exists(os.path.join(_candidate_cwd, "plugins.yaml")) and os.path.exists(
        os.path.join(_candidate_root, "plugins.yaml")
    ):
        PLUGINS_DIR = _candidate_root
    else:
        PLUGINS_DIR = _candidate_cwd
else:
    PLUGINS_DIR = _raw_plugins_dir

MONGODB_URL = read_secret("MONGODB_URL", "mongodb://localhost:27017")
MONGODB_DB_NAME = os.getenv("MONGODB_DB_NAME", "knowflow")


def env_int(name: str, default: int) -> int:
    """读取整数环境变量，非法值回退默认"""
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


DB_RETRY_COUNT = env_int("DB_RETRY_COUNT", 3)

MAX_UPLOAD_SIZE = env_int("MAX_UPLOAD_SIZE", 10 * 1024 * 1024)

AI_CONFIG = {
    "doubao": {
        "api_key": read_secret("DOUBAO_API_KEY", ""),
        "base_url": os.getenv("DOUBAO_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3/chat/completions"),
        "model": os.getenv("DOUBAO_MODEL", "ep-20260304151850-xqxr9"),
    }
}

RAG_EMBEDDER = os.getenv("RAG_EMBEDDER", "fastembed").strip().lower()
RAG_EMBEDDING_MODEL = os.getenv("RAG_EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5").strip()
RAG_EMBEDDING_BASE_URL = os.getenv("RAG_EMBEDDING_BASE_URL", "").strip()
RAG_EMBEDDING_API_KEY = read_secret("RAG_EMBEDDING_API_KEY", "").strip()
RAG_CHUNK_MAX_CHARS = max(100, env_int("RAG_CHUNK_MAX_CHARS", 900))
RAG_CHUNK_OVERLAP = max(0, min(RAG_CHUNK_MAX_CHARS // 2, env_int("RAG_CHUNK_OVERLAP", 150)))


def _normalize_collections(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize raw collection map to {knowledge_id: {categories: tuple[str, ...], require_opt_in: bool}}."""
    if not isinstance(raw, dict):
        return {}
    normalized: dict[str, dict[str, Any]] = {}
    for kb_id, spec in raw.items():
        if not isinstance(kb_id, str) or not kb_id.strip():
            continue
        if isinstance(spec, list):
            categories = tuple(dict.fromkeys(c.strip() for c in spec if isinstance(c, str) and c.strip()))
            require_opt_in = False
        elif isinstance(spec, dict):
            raw_cats = spec.get("categories", [])
            if not isinstance(raw_cats, list):
                continue
            categories = tuple(dict.fromkeys(c.strip() for c in raw_cats if isinstance(c, str) and c.strip()))
            require_opt_in = bool(spec.get("require_opt_in", False))
        else:
            continue
        if not categories:
            continue
        if "*" in categories:
            require_opt_in = True
        normalized[kb_id.strip()] = {"categories": categories, "require_opt_in": require_opt_in}
    return normalized


def load_retrieval_config() -> dict[str, dict[str, dict[str, Any]]]:
    """Dynamically load external retrieval tokens -> authorized collections (fail-closed)."""
    result: dict[str, dict[str, dict[str, Any]]] = {}
    raw_tokens = read_secret("RETRIEVAL_TOKENS_JSON", "").strip()
    if raw_tokens:
        try:
            parsed = json.loads(raw_tokens)
        except json.JSONDecodeError:
            logger.warning("RETRIEVAL_TOKENS_JSON is not valid JSON; ignoring")
            parsed = None
        if isinstance(parsed, dict):
            for token, cols in parsed.items():
                if isinstance(token, str) and token.strip():
                    norm = _normalize_collections(cols)
                    if norm:
                        result[token.strip()] = norm

    single_token = read_secret("RETRIEVAL_API_TOKEN", "").strip()
    raw_cols = os.getenv("RETRIEVAL_COLLECTIONS_JSON", "").strip()
    if single_token and raw_cols:
        try:
            parsed_cols = json.loads(raw_cols)
        except json.JSONDecodeError:
            logger.warning("RETRIEVAL_COLLECTIONS_JSON is not valid JSON; ignoring")
            parsed_cols = None
        norm = _normalize_collections(parsed_cols)
        if norm:
            merged = dict(result.get(single_token, {}))
            merged.update(norm)
            result[single_token] = merged
    return result


CATEGORY_STYLE = {
    "property": ["name", "title", "parent_name", "is_builtin"],
}
KEY_STYLE = {
    "property": [
        "name",
        "title",
        "value_type",
        "default_value",
        "description",
        "category_name",
        "is_required",
        "is_visible",
        "plugin_name",
        "delete_with_plugin",
        "is_public",
        "is_private",
        "created_at",
        "updated_at",
    ],
}


CORS_ORIGINS = [
    origin.strip() for origin in os.getenv("CORS_ORIGINS", "http://localhost:5177").split(",") if origin.strip()
]

__all__ = [
    "API_VERSION",
    "DATA_DIR",
    "UPLOAD_DIR",
    "DEFAULT_KEYS_PATH",
    "DEFAULT_CATEGORIES_PATH",
    "PLUGINS_DIR",
    "MONGODB_URL",
    "MONGODB_DB_NAME",
    "DB_RETRY_COUNT",
    "MAX_UPLOAD_SIZE",
    "AI_CONFIG",
    "RAG_EMBEDDER",
    "RAG_EMBEDDING_MODEL",
    "RAG_EMBEDDING_BASE_URL",
    "RAG_EMBEDDING_API_KEY",
    "RAG_CHUNK_MAX_CHARS",
    "RAG_CHUNK_OVERLAP",
    "load_retrieval_config",
    "CORS_ORIGINS",
    "CATEGORY_STYLE",
    "KEY_STYLE",
]

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(PLUGINS_DIR, exist_ok=True)
