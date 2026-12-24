# KnowFlow — Notes for Coding Agents

KnowFlow is a standalone schema-flexible knowledge base platform (FastAPI + MongoDB + React 19 / Electron) providing hierarchical categories, dynamic Key-Value attributes, sandboxed hot-pluggable plugins, native chunked RAG search, and standard Dify External Knowledge API read-only retrieval.

## Navigation & Pre-Decision Gate (Read First)

- **Decision & Doc Ledger**: [docs/README.md](docs/README.md) — **read before any architecture, native RAG, external retrieval, dynamic Key-Value, plugin, or API decision** (lists all `user-approved` anchors and active doc triggers).
- **Parent / Umbrella Workspace Check**: Directory-based rule loaders stop at `.git`. Before cross-repo integration, scheduling, deployment, or release tasks, inspect any umbrella workspace via `git rev-parse --show-superproject-working-tree` (or ancestor directories) and avoid coupling KnowFlow to external consumers.
- Human-oriented doc directory index: [docs/index.md](docs/index.md).

## Non-Negotiable Local Invariants

1. **Independent Platform & Default-Deny Retrieval**: Keep KnowFlow independent of external consumers and other retrieval backends; expose read-only external search strictly via `POST /api/v1/retrieval` (default-deny Bearer token, authorized category subtrees via `plugins/rag_retrieval`) ([native-rag.md](docs/architecture/native-rag.md#part-i-user-design)).
2. **Unified Scripts & Sandboxed Plugins**: Manage local/container lifecycle via `scripts/start.sh` and `scripts/stop.sh`; isolate plugins against crashes and verify dynamic Key-Value form/API parity on schema changes.
3. **Secrets & Hygiene**: Never commit `.env`, MongoDB credentials, LLM API keys, uploaded user files, or hardcoded local home paths.
4. **Documentation Hygiene**: Every tracked active doc under `docs/**/*.md` (excluding `docs/README.md`) must declare `Status:` and `Authority:` within its first 10 lines, core architecture/design docs must be indexed in [docs/README.md](docs/README.md), and zero host-local paths may appear in tracked docs. Keep `AGENTS.md` `<= 6,144` bytes.

## Verification Commands

```bash
# Backend
cd backend && python -m pytest test/ && python -m ruff check .

# Frontend (React 19 + AntD)
cd frontend && npm run lint && npx vitest run && npm run build

# Docs architecture guard
python3 scripts/check_docs_architecture.py
```
