# KnowFlow Documentation & Decision Ledger

Single entry point for binding owner decisions and active design, API, and deployment documents in `KnowFlow`. Read this ledger before proposing architecture changes, modifying native RAG or external retrieval contracts, changing dynamic Key-Value schemas, or adding plugins.

## User-Approved Anchors (`Authority: user-approved`)

Binding decisions approved by the owner. Never override silently; surface tradeoffs and obtain explicit approval before changing any row.

| Domain | Binding Decision / Anchor | Scope | Date | Canonical Doc |
| :--- | :--- | :--- | :--- | :--- |
| **Independent Platform & Read Protocol** | KnowFlow remains an independent knowledge platform with zero source or runtime coupling to external consumers or standalone `pgvector` retrieval services; external read-only retrieval uses the standard Dify External Knowledge API (`POST /api/v1/retrieval`) with default-deny scope isolation. | Retrieval & cross-repo boundary | 2026-12-23 | [architecture/native-rag.md](architecture/native-rag.md#part-i-user-design) |
| **Native Product RAG & Swappable Backends** | Full-text native chunked RAG covers item bodies and uploaded file text across both `POST /api/v1/ai/search` and `POST /api/v1/retrieval`, built on KnowFlow's native plugin (`plugins/rag_retrieval`) and dynamic Key-Value mechanisms with swappable `Embedder`, `VectorIndex`, and `Reranker` protocols. | `backend/managers/rag_manager.py`, `plugins/rag_retrieval/` | 2026-12-23 | [architecture/native-rag.md](architecture/native-rag.md#part-i-user-design) |
| **Dynamic Key-Value & Sandboxed Plugins** | Knowledge organization centers on hierarchical categories, schema-flexible dynamic Key-Value facets, and sandboxed hot-pluggable backend/frontend extensions. | Entire platform | 2026-12-23 | [key-system-design.md](key-system-design.md) · [plugin-system-design.md](plugin-system-design.md) |

## Active Docs Routing Table

Every tracked core architecture/design doc and key operational entry point must appear here with a concrete read trigger. Existing human navigation lives in [index.md](index.md).

| Document | Status | Authority | When to Read (Trigger) |
| :--- | :---: | :--- | :--- |
| [architecture.md](architecture.md) | `active` | `ai-derived` | Before changing system layering, async FastAPI/PyMongo patterns, or overall module boundaries. |
| [architecture/native-rag.md](architecture/native-rag.md) | `active` | `mixed (Part I user-approved; Part II ai-derived)` | Before modifying `RAGManager`, `rag_chunks`, `POST /api/v1/ai/search`, `POST /api/v1/retrieval`, or `plugins/rag_retrieval`. |
| [architecture/tech-stack.md](architecture/tech-stack.md) | `active` | `ai-derived` | Before upgrading or adding runtime frameworks, drivers, or major dependencies. |
| [architecture/modules.md](architecture/modules.md) | `active` | `ai-derived` | Before adding or refactoring backend/frontend modules and cross-module imports. |
| [architecture/data-storage.md](architecture/data-storage.md) | `active` | `ai-derived` | Before altering MongoDB collections, indexes, or storage persistence layouts. |
| [architecture/flows.md](architecture/flows.md) | `active` | `ai-derived` | Before changing upload, indexing, search, or plugin-loading runtime flows. |
| [key-system-design.md](key-system-design.md) | `active` | `ai-derived` | Before modifying dynamic Key definitions, value coercion, or category-bound facets. |
| [plugin-system-design.md](plugin-system-design.md) | `active` | `ai-derived` | Before authoring, loading, isolating, or deprecating backend/frontend plugins. |
| [backend/overview.md](backend/overview.md) | `active` | `ai-derived` | Before working on FastAPI startup, managers, or backend directory conventions. |
| [backend/api.md](backend/api.md) | `active` | `ai-derived` | Before adding or changing `/api/v1/*` routes, parameters, or response payloads. |
| [backend/database.md](backend/database.md) | `active` | `ai-derived` | Before touching MongoDB queries, migrations, or index initialization. |
| [backend/deployment.md](backend/deployment.md) | `active` | `ai-derived` | Before modifying backend Dockerfiles, Compose wiring, or runtime environment config. |
| [frontend/architecture.md](frontend/architecture.md) | `active` | `ai-derived` | Before modifying React Router, Redux Toolkit slices, themes, or frontend plugin loading. |
| [frontend/components.md](frontend/components.md) | `active` | `ai-derived` | Before adding, refactoring, or replacing shared frontend UI components. |
| [frontend/deployment.md](frontend/deployment.md) | `active` | `ai-derived` | Before changing frontend build, Vite, Electron packaging, or container deployment. |
| [rules/index.md](rules/index.md) | `active` | `ai-derived` | Before auditing repository coding, API, Docker, or Markdown formatting conventions. |
| [quick-start.md](quick-start.md) | `active` | `ai-derived` | When setting up KnowFlow locally or verifying first-run developer onboarding steps. |
| [summary.md](summary.md) | `active` | `ai-derived` | When seeking a high-level overview of KnowFlow's product capabilities and layout. |
| [plugins/knowflow_openclaw/openclaw_plugin/AGENTS.md](../plugins/knowflow_openclaw/openclaw_plugin/AGENTS.md) | `active` | `ai-derived` | Before modifying OpenClaw extension tools, `content_text` recording payload, or `/api/v1/retrieval` client contracts. |
