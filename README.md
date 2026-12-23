<div align="center">

# KnowFlow

Schema-flexible knowledge base with dynamic Key-Value facets, hierarchical categories, and hybrid AI semantic search.

[![Family: *Flow](https://img.shields.io/badge/Family-*Flow-8A2BE2.svg)](https://github.com/mcocdaa)
[![CI](https://github.com/mcocdaa/KnowFlow/actions/workflows/ci.yml/badge.svg)](https://github.com/mcocdaa/KnowFlow/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/mcocdaa/KnowFlow?display_name=tag&sort=semver)](https://github.com/mcocdaa/KnowFlow/releases)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Docker Ready](https://img.shields.io/badge/Docker-Ready-blue.svg)](compose.yaml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[English](README.md) · [简体中文](README_CN.md)

<img src="docs/assets/demo_knowflow.gif" alt="KnowFlow Demo" width="840">

</div>

## ✨ Highlights

- **3-Column Knowledge Workspace** — Unified workspace combining a hierarchical category tree, dynamic facet filter chips, and sanitized live Markdown/code/media preview.
- **Dynamic Key-Value Attribute Schema** — Define typed attributes (`string`, `number`, `date`, `boolean`, `array`) such as `rating`, `tags`, and custom facets scoped globally or per category.
- **Hybrid Keyword + Vector AI Search** — Fast keyword/facet filtering paired with `/api/v1/ai/search` semantic retrieval (local CPU `fastembed` `bge-small-zh-v1.5` embeddings with optional Doubao LLM reranking and auto-tagging).
- **Hot-Pluggable Extensions** — Runtime plugin architecture (`plugins/rating`, `plugins/knowflow_openclaw`, `plugins/rag_retrieval`) supporting dynamic load/unload and custom API routes.
- **Web & Electron Desktop Support** — Runs as a containerized Web application (React 19 + FastAPI + MongoDB 7) or packaged cross-platform Electron desktop client.

## 🚀 Quick Start

### Option 1: Docker Compose (Recommended — 1 Command)

```bash
git clone --recurse-submodules https://github.com/mcocdaa/KnowFlow.git
cd KnowFlow
cp .env.example .env && docker compose up -d --build
```

| Service | URL |
| :--- | :--- |
| **WebUI** | `http://localhost:8002` |
| **Backend Health** | `http://localhost:3002/api/v1/health` |

### Option 2: Local Dev

Requires Python 3.11+, Node.js 22.12+, and MongoDB 7 (`docker run -d --name knowflow-mongo -p 27017:27017 mongo:7`):

```bash
cp .env.example .env
./scripts/start.sh local full
```

- **Frontend Dev Server**: `http://localhost:5177` (proxies `/api` to backend)
- **Backend API**: `http://localhost:3000`

## 🤖 AI & Headless API

KnowFlow exposes a RESTful JSON API for headless automation, ingestion pipelines, and AI agents:

```bash
# 1. Create a knowledge item with dynamic Key-Value facets
curl -s -X POST http://localhost:3002/api/v1/item \
  -H "Content-Type: application/json" \
  -d '{
    "name": "RAG Architecture Notes",
    "category": "AI Engineering",
    "attributes": {
      "name": "RAG Architecture Notes",
      "rating": 5,
      "tags": ["RAG", "VectorSearch"]
    }
  }'

# 2. List / query knowledge items
curl -s "http://localhost:3002/api/v1/item"
curl -s "http://localhost:3002/api/v1/item/search?q=RAG&sort=recent"

# 3. Native full-library RAG semantic search (pass "items" only for legacy candidate mode)
curl -s -X POST http://localhost:3002/api/v1/ai/search \
  -H "Content-Type: application/json" \
  -d '{"query": "retrieval augmented generation and vector embeddings"}'

# 4. Standard Dify External Knowledge API read-only retrieval (requires configured token)
curl -s -X POST http://localhost:3002/api/v1/retrieval \
  -H "Authorization: Bearer $RETRIEVAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"knowledge_id": "engineering", "query": "async retry", "retrieval_setting": {"top_k": 3, "score_threshold": 0.0}}'
```

> Note: Both singular (`/api/v1/item`, `/api/v1/item/search`, `/api/v1/item/{id}`) and plural (`/api/v1/items`, `/api/v1/items/search`, `/api/v1/items/{id}`) endpoints are mounted and supported identically.

## ⚙️ Configuration & Structure

### Environment Variables (`.env`)

| Variable | Description | Default |
| :--- | :--- | :--- |
| `FRONTEND_PORT` | Host port for Frontend WebUI (Docker) | `8002` |
| `BACKEND_PORT` | Host port for Backend API (Docker) | `3002` |
| `MONGODB_URL` | MongoDB connection URI | `mongodb://mongodb:27017` |
| `MONGODB_DB_NAME` | MongoDB database name | `knowflow` |
| `DOUBAO_API_KEY` | Optional Doubao LLM API key (falls back to local `fastembed` when empty) | *(empty)* |
| `RAG_EMBEDDER` | Native RAG embedder backend (`fastembed` / `openai` / `none`) | `fastembed` |
| `RAG_EMBEDDING_MODEL` | Embedding model identifier | `BAAI/bge-small-zh-v1.5` |
| `RETRIEVAL_API_TOKEN` | Read-only Bearer token for `POST /api/v1/retrieval` (default deny `401` when empty) | *(empty)* |
| `RETRIEVAL_COLLECTIONS_JSON` | JSON map of `knowledge_id` to authorized category subtrees | *(empty)* |
| `RETRIEVAL_TOKENS_JSON` | Optional multi-token JSON map of `{token: {knowledge_id: ...}}` | *(empty)* |

### Project Structure

```text
KnowFlow/
├── backend/          # FastAPI backend (api/v1, managers, rag core, plugin loader, pytest suite)
├── frontend/         # React 19 + TypeScript + Vite + Ant Design (Web & Electron)
├── plugins/          # Hot-pluggable extensions (rating, knowflow_openclaw, rag_retrieval)
├── docker/           # Layered Docker Compose definitions
├── compose.yaml      # One-command Docker Compose entry point
├── scripts/          # Local lifecycle scripts (start.sh / stop.sh)
└── docs/             # Architecture guides, decision ledger (docs/README.md), API reference, and demo assets
```

See [docs/README.md](docs/README.md) for the Decision & Doc Ledger (binding anchors and active architecture routing).

### Verification

```bash
cd backend && uv run --frozen pytest -q
cd frontend && npm run lint && npx vitest run && npm run build
```

## 📄 License

Released under the [MIT License](LICENSE).
