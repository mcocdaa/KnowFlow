# KnowFlow Headless KB (`knowflow-kb`)

Stateless, CPU-only hybrid retrieval service and snapshot toolkit for KnowFlow.
Supports two pluggable storage backends behind the same `SnapshotManagerProtocol`
and `SnapshotHandle` contracts:

- `snapshot` (default): immutable content-addressed SQLite FTS5 + memory-mapped
  `vectors.npy` snapshots served from a local/ROX filesystem or S3.
- `postgres`: read-only PostgreSQL + `pgvector` backend executing snapshot-consistent
  `REPEATABLE READ READ ONLY` transactions over `kb_collections` and `kb_documents`.

## Installation

```bash
# Default (file/S3 snapshot backend)
uv pip install -e .

# With PostgreSQL + pgvector backend
uv pip install -e '.[postgres]'

# Development and tests (both backends)
uv run --extra dev --extra postgres pytest
```

## PostgreSQL + pgvector Backend (`KNOWFLOW_KB_BACKEND=postgres`)

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `KNOWFLOW_KB_BACKEND` | `snapshot` | Storage backend: `snapshot` or `postgres`. |
| `KNOWFLOW_KB_PG_DSN` / `KNOWFLOW_KB_PG_DSN_FILE` | *(required for `postgres`)* | Read-only PostgreSQL connection URI/DSN (prefer `_FILE` mounted from a K8s Secret). |
| `KNOWFLOW_KB_ID` | *(required for `postgres`)* | Target collection ID in `kb_collections` / `kb_documents`. |
| `KNOWFLOW_KB_PG_POOL_MIN_SIZE` | `1` | Minimum pooled connections (`>= 1`). |
| `KNOWFLOW_KB_PG_POOL_MAX_SIZE` | `8` | Maximum pooled connections (`>= min_size`). |
| `KNOWFLOW_KB_PG_STATEMENT_TIMEOUT_MS` | `2500` | Per-statement PostgreSQL timeout in milliseconds (`>= 1`). |
| `KNOWFLOW_KB_EMBEDDER` | `fastembed` | Set to `none` for lexical/empty-DB launch (`embedding_dim = 0`), or match the collection's embedding model (`fastembed`, `openai_http`, `hashing`). |
| `KNOWFLOW_KB_ADAPTERS` | *(empty)* | Comma-separated route adapters (e.g. `knowflow_kb.adapters.dify`). |
| `KNOWFLOW_KB_API_TOKEN` / `KNOWFLOW_KB_API_TOKEN_FILE` | *(unset)* | Bearer token protecting search and adapter routes (required by `knowflow_kb.adapters.dify`). |

All pooled PostgreSQL connections enforce
`default_transaction_read_only=on` and `statement_timeout`, and every request
executes inside a single `REPEATABLE READ READ ONLY` transaction so manifest,
ranking, and document reads share one consistent snapshot.

### Schema Contract

The `postgres` backend expects a least-privilege read-only role with `SELECT`
privileges on two tables (and `vector` extension enabled):

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS kb_collections (
    kb_id TEXT PRIMARY KEY,
    kb_revision TEXT NOT NULL,
    embedding_model TEXT NOT NULL DEFAULT '',
    embedding_dim INTEGER NOT NULL DEFAULT 0,
    scoring_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS kb_documents (
    kb_id TEXT NOT NULL REFERENCES kb_collections(kb_id) ON DELETE CASCADE,
    doc_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    summary_fields JSONB NOT NULL DEFAULT '{}'::jsonb,
    detail_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    facets JSONB NOT NULL DEFAULT '{}'::jsonb,
    search_text TEXT NOT NULL DEFAULT '',
    tsv TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(search_text, ''))
    ) STORED,
    embedding vector,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (kb_id, doc_id)
);
```

### Empty-Database Semantics

- If `kb_collections` and `kb_documents` exist with zero rows for `KNOWFLOW_KB_ID`,
  `/readyz` returns `200 OK` with `kb_revision="empty-0"` and `entry_count=0`,
  and search requests execute normally against PostgreSQL and return empty hit
  lists (`200 OK`).
- If PostgreSQL is unreachable or either required table is missing, `/readyz`
  returns `503 Service Unavailable` (`ready: false`) and search routes return
  `503`.
- Inserting collection/document rows later takes effect immediately without
  restarting or rebuilding serving pods.
