# KnowFlow Headless Knowledge Base — Architecture Design

## 1. Positioning & Layered Decoupling ("饮水机理论")

KnowFlow Headless KB (`kb/`, Python package `knowflow_kb`) is a standalone, stateless, CPU-only hybrid RAG serving and snapshot-ingestion engine designed for programmatic callers and Kubernetes multi-replica deployments.

Following Koala's development philosophy (minimalism, composable building blocks, zero hidden coupling) and **饮水机理论** (strict separation between a generic, reusable interface/core and concrete consumer adapters):

- **Legacy Isolation**: Existing `backend/` (MongoDB CRUD + dynamic KV + plugins) and `frontend/` (React 19 SPA) remain **100% untouched**. Headless KB has zero runtime dependency on MongoDB, BSON, StaticFiles, CORS UI envelopes, or React.
- **Strict Dependency DAG**: Inner layers define pure contracts; outer pluggable adapters adapt concrete data sources and consumer HTTP wire schemas to those contracts. Inner layers, top-level CLI (`cli.py`), and the base Kubernetes manifests **never** import or mention consumer-specific schemas, routes, or domains.

```mermaid
flowchart TD
    subgraph Outer["Pluggable Consumer Adapters (adapters/)"]
        A1["adapters/dify (RouteAdapter + payload builder)"]
        A2["adapters/codex_jsonl (DocumentSource factory)"]
        A3["adapters/text_records (text and mapped JSONL)"]
    end

    subgraph Runtime["Generic Application Layers"]
        S["server/ (Headless FastAPI + Probes + Auth)"]
        I["ingest/ (Snapshot Builder + Sanitize/Dedup/Decontam)"]
        E["eval/ (Offline RAG Quality + Calibration + Load Harness)"]
        C["cli.py (Dynamic plugin composition)"]
    end

    subgraph Core["Generic Core (core/)"]
        M["models.py (Pure stdlib frozen dataclasses)"]
        P["protocols.py (Pure typing.Protocol contracts)"]
        ENG["Store, Hybrid Retriever, Embedders, Rerankers, Sources"]
    end

    subgraph Legacy["Untouched Legacy Stack"]
        L1["backend/ (MongoDB CRUD)"]
        L2["frontend/ (React SPA)"]
    end

    A1 --> P
    A1 --> S
    A1 --> E
    A2 --> P
    A2 --> I
    A3 --> P
    A3 --> I
    C --> Runtime
    S --> Core
    I --> Core
    E --> Core
    ENG --> M
    ENG --> P
```

### Layer Responsibilities

| Layer | Package | Allowed Dependencies | Forbidden Dependencies |
| --- | --- | --- | --- |
| **Core Models & Contracts** | `knowflow_kb.core.{models,protocols}` | Python stdlib (`numpy` in `protocols` only) | FastAPI, Pydantic, `server`, `ingest`, `eval`, `adapters`, `pymongo`, `bson`, legacy `backend` |
| **Core Engine** | `knowflow_kb.core.*` | Core models/protocols, stdlib `sqlite3`, `numpy`, optional `fastembed`/`httpx` | FastAPI, `server`, `ingest`, `eval`, `adapters`, `pymongo`, `bson` |
| **Ingestion** | `knowflow_kb.ingest` | `core`, stdlib | `server`, `adapters`, `fastapi`, `pymongo`, `bson` |
| **Evaluation** | `knowflow_kb.eval` | `core`, `httpx` (optional live load) | `server`, `adapters`, `fastapi`, `pymongo`, `bson` |
| **Headless Server** | `knowflow_kb.server` | `core`, FastAPI, Pydantic, Uvicorn | Static imports or references to `adapters/*` (adapters are loaded dynamically via `KNOWFLOW_KB_ADAPTERS`) |
| **CLI** | `knowflow_kb.cli` | `core`, `server`, `ingest`, `eval` | Static imports or references to concrete `adapters/*` (sources/adapters/payload-builders loaded via `importlib`) |
| **Adapters** | `knowflow_kb.adapters.*` | `core`, `server`/`ingest`/`eval` public interfaces | `pymongo`, `bson`, legacy `backend` |

---

## 2. Indexed summaries and full `Document` content

Programmatic agents and retrieval pipelines benefit from separating **compact retrieval/cueing metadata (L1)** from **heavy full context (L2)**:

```python
@dataclass(frozen=True, slots=True)
class Document:
    id: str
    title: str
    kind: str
    tags: tuple[str, ...] = ()
    facets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    summary_fields: Mapping[str, str] = field(default_factory=dict)
    detail_payload: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
```

- **L1 Retrieval Surface (`title`, `kind`, `tags`, `facets`, `summary_fields`)**:
  - `Document.indexable_text()` deterministically concatenates `title`, `tags`, and non-empty `summary_fields` values in **sorted key order** (keys themselves are omitted to prevent schema-boilerplate anisotropy in embeddings).
  - `kind` (single scalar discriminator) and `facets` (`dict[str, tuple[str, ...]]`, multi-valued attributes using canonical plural keys such as `domains`, `languages`, `audiences`) support exact pre-filtering: **OR** within a facet key or `kinds` list, **AND** across `kinds` and distinct facet keys.
  - `HybridRetriever.search()` batch-fetches compact L1 projections via `SnapshotHandle.get_documents_summary(doc_ids)` during ranking. The generic `POST /v1/documents/search` omits `detail_payload` by default (`include_detail=False`). The external retrieval adapter fetches the complete document for each returned hit under the same snapshot lease.
- **L2 On-Demand Context (`detail_payload`, `metadata`)**:
  - Stored verbatim as JSON in the snapshot's read-only document table and materialized on demand via `SnapshotHandle.get_document(doc_id)`.
  - Consumer `RouteAdapter`s project `summary_fields` and `detail_payload` into consumer-specific response envelopes without leaking consumer field names into `core/`, `server/`, `ingest/`, `eval/`, or `cli.py`.

---

## 3. Immutable Content-Addressed Snapshot Layout

Instead of mutating a live database during serving, KnowFlow separates **offline build/publish** from **online read-only serving**. Every published KB revision is an immutable, content-addressed directory:

```text
<snapshot_root>/
  CURRENT                                   # single-line active revision ID (tmp+fsync+chmod 0644+replace)
  PREVIOUS                                  # single-line prior revision ID recorded atomically on promote
  revisions/
    rev-<YYYYMMDD>-<sha256[:12]>/           # mode 0755; files mode 0644 for cross-UID ROX mounts
      manifest.json                         # SnapshotManifest + file sha256 checksums + scoring preset
      kb.sqlite                             # read-only SQLite (documents, document_facets, fts_documents)
      vectors.npy                           # float32 (N, D) C-contiguous L2-normalized dense matrix (optional if D=0)
```

### Snapshot Internals

1. **Deterministic Revision ID & Same-Day Rollback**:
   - Revision IDs are `rev-<YYYYMMDD>-<sha256[:12]>` covering canonicalized documents (sorted by `id`), `schema_version`, and `embedding_model`. Re-building identical inputs is idempotent.
   - Because same-day content hashes do not sort chronologically, `promote_revision()` atomically records the superseded `CURRENT` into `PREVIOUS` (mode `0644`). `knowflow-kb rollback` prefers `PREVIOUS` and falls back to chronological ordering by `(manifest.created_at, rev_id)`.
2. **Cross-UID Read-Only SQLite (`kb.sqlite`)**:
   - Tables:
     - `documents(row_id INTEGER PRIMARY KEY, doc_id TEXT UNIQUE NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL, summary_json TEXT NOT NULL, detail_payload_json TEXT NOT NULL)` (indexed on `(kind, doc_id)`; supporting batched L1-only reads via `summary_json` without loading `detail_payload_json`).
     - `document_facets(doc_id TEXT NOT NULL, facet_key TEXT NOT NULL, facet_val TEXT NOT NULL, PRIMARY KEY (doc_id, facet_key, facet_val)) WITHOUT ROWID` indexed on `(facet_key, facet_val, doc_id)`.
     - `fts_documents` (`VIRTUAL TABLE ... USING fts5(doc_id UNINDEXED, body, tokenize="unicode61 tokenchars '_.-'")`) storing pre-tokenized bilingual + code-symbol text.
   - Opened in strict read-only immutable URI mode: `file:<path>?mode=ro&immutable=1`. SQLite issues **zero** lock, journal, or WAL writes, making it safe on `ReadOnlyMany` (ROX) JuiceFS mounts and `readOnlyRootFilesystem: true` containers.
   - `ActiveSnapshot` manages connections via a **bounded `queue.LifoQueue` checkout pool** (`_borrow_conn()`) rather than unbounded `threading.local()` lists, preventing FD leaks under FastAPI/AnyIO worker-thread churn and closing every connection deterministically in `close()`.
   - Snapshot builders explicitly apply `0o755` on directories and `0o644` on files before atomic rename so non-root serving pods (`UID 10001`) can read snapshots built by any offline UID.
3. **Memory-Mapped Vectors (`vectors.npy`)**:
   - Contiguous `float32` array of shape `(N, D)` aligned with `documents.row_id` (`0..N-1`), pre-normalized to unit L2 norm.
   - Loaded via `np.load(path, mmap_mode="r")` so replica startup is near-instant and OS page cache is shared cleanly.
4. **Integrity Verification (`manifest.json`)**:
   - Stores `kb_id`, `kb_revision`, `schema_version`, `created_at`, `entry_count`, `embedding_model`, `embedding_dim`, `checksums` (`sha256` per artifact file), and `metadata` (including empirically calibrated `ScoringConfig` presets per embedding model).
   - Every handle verifies SHA-256 checksums and vector shape `(entry_count, embedding_dim)` before becoming eligible for serving.

---

## 4. Zero-Downtime Atomic Hot-Reload & `SnapshotSource`

### Ref-Counted `ActiveSnapshot` Lifecycle

Closing a SQLite connection or unmapping `vectors.npy` while a concurrent HTTP search is mid-flight causes crashes or corrupted reads. `SnapshotManager` eliminates this class of bug structurally via reference-counted handles:

```mermaid
sequenceDiagram
    participant R as "In-Flight Request"
    participant M as "SnapshotManager"
    participant W as "Reload Watcher"
    participant S as "SnapshotSource"

    R->>M: with manager.acquire() as h1
    Note over M: active=h1 (refcount 0 -> 1)
    W->>S: sync_latest(local_root)
    S-->>W: "rev-20261208-abc123def456"
    W->>M: open & verify h2 off serving path
    W->>M: atomic pointer swap active = h2, mark h1 retired
    Note over M: h1.refcount == 1 -> defer h1.close()
    Note over R: Request finishes cleanly on h1
    R->>M: exit context manager (h1.refcount 1 -> 0)
    M->>M: h1 is retired & refcount == 0 -> h1.close()
```

- **Fail-Closed Reload**: If a new revision fails checksum verification or schema validation, reload logs the error, surfaces `last_reload_error` in `status()`, and **keeps serving the previous healthy revision**.
- **Eager Warmup & Readiness Semantics**: During FastAPI lifespan startup, the server calls `warmup()` on configured embedder/reranker instances (closing HTTP clients cleanly on shutdown). `GET /readyz` returns `200 OK` **only** when BOTH a checksum-verified snapshot is active AND embedder warmup succeeded (surfacing any `embedder_error` or embedder/snapshot model mismatch cleanly); `GET /healthz` returns `200 OK` whenever the process event loop is responsive.

### Pluggable `SnapshotSource`

`SnapshotSource.sync_latest(local_root: Path) -> str | None` decouples snapshot distribution from storage topology:

1. **`LocalDirSnapshotSource`** (JuiceFS ROX / local disk): Reads `CURRENT` under the configured read-only snapshot directory, verifies `revisions/<rev>/manifest.json` exists, and returns `<rev>` with zero file copying or writes.
2. **`S3SnapshotSource`** (SeaweedFS S3 / cross-cluster deployment): Uses stdlib AWS SigV4 (normalizing `canonical_uri` once to avoid double-encoding) + `httpx` (zero `boto3`), polls `CURRENT`, skips work if `<rev>` is already materialized locally, otherwise streams revision artifacts into `local_root/.staging/<rev>-<nonce>/`, verifies SHA-256 checksums against `manifest.json`, atomically moves into `local_root/revisions/<rev>/`, and updates local `CURRENT`. After each successful swap, `SnapshotManager` prunes excess local revision directories beyond `max_cached_revisions` (default `2`), strictly skipping the active revision, `PREVIOUS`, and any retired revision with in-flight handles to prevent K8s `emptyDir` exhaustion.

---

## 5. Hybrid Retrieval & Calibrated `[0.0, 1.0]` Scoring

### Bilingual EN + CJK + Code-Symbol Lexical Search

Standard SQLite FTS5 `unicode61` handles English words well but treats contiguous CJK runs as single giant tokens and discards structure inside code identifiers. Both indexing and query-time lexical normalization apply a single deterministic tokenizer function (zero external NLP dependency):

- **ASCII & Code Identifiers**: Preserves delimited tokens (`snake_case`, `kebab-case`, dotted paths `a.b.c`, error codes `503`/`137`) and acronym-aware `CamelCase` sub-tokens while avoiding triple-counting on short proper nouns.
- **CJK Coverage**: Emits CJK character bigrams (plus unigrams for 1-char segments) separated by spaces so Chinese/Japanese/Korean technical phrases score cleanly under FTS5 BM25 without requiring `jieba`.
- **Safe Query Escaping**: Every FTS5 query term is sanitized and double-quoted into a bounded `OR` expression (`max_terms=24`) so raw logs, colons, quotes, or stack traces never trigger FTS5 syntax errors.

### Dense Retrieval & Optional Reranker

- **Dense Channel**: `Embedder.embed_query(text)` produces an L2-normalized `float32` vector; `SnapshotHandle.search_dense()` computes `vectors @ query_vec` (masked to `allowed_doc_ids` when filters are active) and returns top-M cosine scores. `HybridRetriever` verifies **both** `embedder.dimension == manifest.embedding_dim` and `embedder.model_id == manifest.embedding_model`, degrading safely to lexical-only retrieval on mismatch.
- **Embedder Implementations** (all behind `Embedder` protocol):
  - `FastEmbedProvider` (local CPU ONNX): double-checked lazy/eager `warmup()` locking (never holding the lock across ONNX forward passes), configurable `threads` (default `2` via `KNOWFLOW_KB_EMBEDDING_THREADS` for high multi-thread throughput under 32-way concurrency), and `cache_dir` + `local_files_only=True` for air-gapped clusters. Recommended multilingual default: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384d).
  - `HttpOpenAIEmbedder`: OpenAI-compatible HTTP `/v1/embeddings` client for remote embedding gateways.
  - `HashingEmbedder` / `NullEmbedder`: deterministic offline hashing or pure lexical fallback (`dimension == 0`).
- **Optional Reranker**: `create_reranker("none")` returns `None` (zero synthetic noop scores). When a `Reranker` (e.g. `FastEmbedReranker`) is wired in, top candidates are rescored via sigmoid-calibrated logits and blended (`0.65 * s_rerank + 0.35 * s_hybrid`).

### Calibrated `[0.0, 1.0]` Scoring (`precision` vs `recall`)

Empirical CPU measurements on multilingual ONNX embedding models show raw cosine similarities on unrelated English/code pairs often cluster around `0.35–0.58` (model-specific anisotropy), while per-query min-max BM25 normalization falsely maps weak single-word hits to `1.0`. `ScoringConfig` eliminates both failure modes via **query-independent calibration**:

1. **Dense Calibration**:
   $$s_{\text{dense}} = \operatorname{clip}\!\left(\frac{c - \text{dense\_floor}}{\text{dense\_ceiling} - \text{dense\_floor}},\; 0.0,\; 1.0\right)$$
   Empirically calibrated defaults are `dense_floor=0.42`, `dense_ceiling=0.86` (suited to `paraphrase-multilingual-MiniLM-L12-v2`). `SnapshotBuilder` automatically records model-specific presets in `manifest.metadata["scoring"]` (e.g., `dense_floor=0.50`, `dense_ceiling=0.88` for `BAAI/bge-small-zh-v1.5`).
2. **Lexical Calibration (Coverage-Modulated Exponential Saturation)**:
   $$s_{\text{lex}} = \operatorname{clip}\!\left(\left(1 - e^{-b / k_{\text{sat}}}\right) \cdot m_{\text{cov}}(Q, d),\; 0.0,\; 1.0\right), \qquad b = \max(0.0, -\text{bm25})$$
   where $k_{\text{sat}} = 6.0$ and $m_{\text{cov}}(Q, d) \in [0.20, 1.0]$ modulates by query-token overlap ($0.20 + 0.80 \cdot \text{cov}$ for 1 matched token; $0.20 + 0.80 \cdot \sqrt{\text{cov}}$ for $\ge 2$ matched tokens), suppressing accidental single-common-word hits while keeping exact technical queries strong.
3. **Hybrid Fusion, RRF-Weighted Agreement & Single-Leg Support**:
   - Let $(w_d, w_l) = \text{config.weights\_for}(\text{query.profile})$ (`0.55 / 0.45` for `precision`, `0.65 / 0.35` for `recall`). When dense retrieval is unavailable, score falls back cleanly to $s_{\text{lex}}$.
   - Linear base: $s_{\text{linear}} = w_d \cdot s_{\text{dense}} + w_l \cdot s_{\text{lex}}$.
   - **RRF-Weighted Dual-Channel Agreement**: When both channels return the document with `s_dense >= precision_min_evidence` and `s_lex >= precision_min_evidence`, add `agreement_boost * min(s_dense, s_lex) * rrf_factor`, where `rrf_factor = 0.5 * (rrf_k / (rrf_k + r_d - 1) + rrf_k / (rrf_k + r_l - 1))`.
   - **High-Confidence Single-Leg Support**: When one leg is very strong (`max_leg > 0.65`) while the other leg is quiet (`min_leg < precision_min_evidence`), add `0.50 * max(0, max_leg - 0.65) * max(0, 1 - min_leg / precision_min_evidence)` so exact code-symbol matches and pure zero-overlap semantic paraphrases still clear high thresholds cleanly.
4. **`precision` Dual-Low-Evidence Damping**:
   - In `profile == "precision"`, when `max(s_dense, s_lex) < precision_min_evidence` (`0.25`), the score is damped by `0.5 * (max_leg / precision_min_evidence)` so routine/unrelated queries remain cleanly below `0.55`.
5. **Mandatory Server-Side Enforcement**: The retriever always applies `kinds`, `facets`, `min_score`, and `top_k` strictly before returning `SearchResult`, with deterministic `(-score, doc_id)` tie-breaking.

---

## 6. Offline RAG Evaluation & Decoupling Invariants

No KB snapshot or scoring change ships without passing the generic offline evaluation gate (`knowflow_kb.eval`):

### Quality, Calibration & Concurrency Benchmarks

- Evaluated on consumer-agnostic JSONL benchmarks (`kb/eval_fixtures/queries.jsonl` and zero-lexical-overlap `kb/eval_fixtures/adversarial_queries.jsonl`):
  - **Recall@1 / @3 / @5** and **MRR** across positive queries.
  - **Negative FPR @ threshold** (e.g. `0.55` in `precision` profile) and threshold sweeps (`0.40..0.70`) guarding proactive cueing against noise injection.
  - **Concurrent HTTP Load Harness** (`knowflow-kb eval --load-test-url ...`, defaulting to generic `/v1/documents/search` with optional `--payload-builder <module[:factory]>` for adapter endpoints): measures QPS, `by_profile` latency p50/p95/p99, and zero-error live atomic reload/rollback behavior.
- A trusted [TOML manifest](../../kb/eval_fixtures/mixed/sources.toml) groups independent source factories and their options. Both `ingest` and `build` accept repeated `--manifest` arguments. The CLI resolves paths from each manifest, requires distinct group names, combines documents before filtering and rejects duplicate IDs across groups. An explicit JSONL export replaces its destination atomically. It reports per-group read and written counts. There is no ranking boost tied to source identity.
- `text_records` ingests named text files and explicit string fields of JSONL exports. `codex_jsonl` is one additional source factory for structured dialogue. Treat excerpts as untrusted reference material. Only combine inputs with the same permitted readership, since filters do not enforce access control.
- Pluggable offline ingestion composes via `knowflow-kb ingest --source <module[:factory]>` (zero hardcoded source adapters in `cli.py`), passing through sanitization, deduplication, and multi-stage decontamination (exact hash, bilingual n-gram, and optional dense cosine).

### Machine-Enforced Decoupling Invariants

Automated pytest AST, lexical, Docker, and Kustomize guards (`kb/tests/test_architecture_boundaries.py`) enforce "饮水机理论" on every CI run:

1. **Import Boundary Guard**: AST scan (including relative imports and constant-string `import_module`) verifies `core/`, `ingest/`, `eval/`, `server/`, and top-level `cli.py`/`__init__.py` have zero static imports from `knowflow_kb.adapters.*`, `pymongo`, `bson`, `motor`, or legacy `backend`.
2. **Terminology Hygiene Guard**: Full-source scan verifies all non-adapter modules under `kb/src/knowflow_kb/` contain zero consumer-specific or adapter-specific identifiers, route paths, or wire-field names.
3. **Packaging & K8s Isolation Guard**: Verifies `kb/Dockerfile` has zero legacy/frontend references and dynamic `KNOWFLOW_KB_PORT` healthchecks, `deploy/k8s/knowflow-kb/base/` stays 100% consumer-agnostic (`KNOWFLOW_KB_ADAPTERS=""`, canonical `Service/knowflow-kb`), and overlays bind consumer adapters and storage cleanly.
4. **Legacy Untouched Guard**: Existing `backend/test/` (195 unit tests) continues to pass with zero modifications.

---

## 7. Kubernetes Multi-Replica HA Deployment

Headless KnowFlow KB deploys as a stateless, CPU-only workload in its dedicated namespace (`knowflow`):

- **Consumer-Agnostic Base (`deploy/k8s/knowflow-kb/base/`)**:
  - `Deployment` (`knowflow-kb`) with `replicas: 2`, `RollingUpdate (maxUnavailable: 0, maxSurge: 1)`, node anti-affinity + `topologySpreadConstraints`, and `PodDisruptionBudget` (`minAvailable: 1`).
  - Non-root `UID 10001` / `GID 10001` / `fsGroup: 10001`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, dropped `ALL` capabilities, writable `emptyDir` at `/tmp` and `/var/cache/knowflow`.
  - `ConfigMap` with `KNOWFLOW_KB_ADAPTERS=""`, `KNOWFLOW_KB_EMBEDDING_THREADS="2"`, and canonical `Service` `knowflow-kb.knowflow.svc.cluster.local:8080`.
  - Probes: `startupProbe` & `livenessProbe` on `GET /healthz`, fast-fail `readinessProbe` on `GET /readyz` (gated on both snapshot verification and embedder warmup), plus `preStop: sleep 5` and `terminationGracePeriodSeconds: 30`.
  - `NetworkPolicy` restricting ingress on TCP `8080` to the `knowflow` namespace and namespaces labeled `knowflow.io/kb-access=allowed`, with egress allowed for cluster DNS (`53`) and standard in-cluster HTTP/embedding ports (`80, 443, 3000, 8000, 8080`).
- **Storage & Adapter Overlays (Kustomize)**:
  - **`overlays/bw-juicefs-rox/`** (air-gapped shared-filesystem cluster): Mounts shared `ReadOnlyMany` JuiceFS PVCs (`readOnly: true`) at `/data/kb/snapshots` and `/data/kb/models`, sets `KNOWFLOW_KB_LOCAL_FILES_ONLY=true`, `KNOWFLOW_KB_EMBEDDING_CACHE_DIR=/data/kb/models`, `HF_HUB_OFFLINE=1`, mounts the required read token via `KNOWFLOW_KB_API_TOKEN_FILE`, binds `KNOWFLOW_KB_ADAPTERS=knowflow_kb.adapters.dify`, exposes `Service/knowflow-rag.knowflow.svc.cluster.local:8080`, and tightens egress to in-cluster services + `seaweedfs:8333` only (zero internet egress).
  - **`overlays/s3-pull/`** (SeaweedFS S3 / cross-cluster deployment): Syncs immutable snapshot revisions into pod-local `emptyDir` (`4Gi`) with bounded pruning (`KNOWFLOW_KB_MAX_CACHED_REVISIONS=2`), configures `HF_ENDPOINT=https://hf-mirror.com` (overridable to offline ROX model cache), mounts fail-closed `_FILE` Secrets for `KNOWFLOW_KB_API_TOKEN_FILE`, `KNOWFLOW_KB_S3_ACCESS_KEY_FILE`, and `KNOWFLOW_KB_S3_SECRET_KEY_FILE`, binds `KNOWFLOW_KB_ADAPTERS=knowflow_kb.adapters.dify`, and exposes `Service/knowflow-rag`.
- **Zero-Downtime Publish & Rollback Flow**:
  1. Run `knowflow-kb build --manifest sources.toml --incremental --no-promote` with the complete input set and the applicable held-out files. Optional `ingest` exports generic documents for inspection. Every build checks all inputs against current sanitization and contamination rules. Missing files fail the build. Removing records from the supplied collection removes them from the new revision.
  2. Incremental builds verify `CURRENT` and copy vectors for exact indexable text matches within a compatible KB, model ID and dimension. Only distinct misses need index embedding. Dense contamination checks run separately. An unchanged build reports `build.no_change` and leaves the revision pointers intact. Otherwise the builder produces a complete candidate under `revisions/rev-<YYYYMMDD>-<hash>/` with calibrated `manifest.json`. Pin embedding weights and preprocessing. If these change without a new model ID, rebuild under a fresh root.
  3. Offline `knowflow-kb eval` validates Recall@k, MRR, and Negative FPR against fixture and adversarial eval sets.
  4. `knowflow-kb promote` atomically updates `PREVIOUS` and `CURRENT` (or uploads to S3).
  5. All serving replicas detect `CURRENT` within `KNOWFLOW_KB_POLL_INTERVAL`, verify checksums off-path, atomically swap ref-counted `ActiveSnapshot`, and drain superseded handles with zero downtime. `knowflow-kb rollback` flips back to `PREVIOUS` instantaneously.

## 8. External retrieval contract

The consumer-facing adapter implements the [Dify External Knowledge API](https://docs.dify.ai/en/cloud/use-dify/knowledge/external-knowledge-api) through a single `POST /retrieval` operation. HTTP schema translation lives in `knowflow_kb.adapters.dify`. The generic route loader injects authentication, the snapshot manager and the retriever. Other services can implement this same profile without deploying Dify.

- **Authorization.** The adapter refuses to register without an enabled Bearer dependency. Missing or incorrect credentials yield HTTP 401. The required `knowledge_id` must equal the active snapshot's `kb_id`. An unknown collection yields 404. The read token also grants access to internal document routes. Isolate snapshots and tokens by readership. For retrieval-only callers restrict upstream access to this operation and prevent direct access to the internal service.
- **Retrieval.** Send a text `query` and `retrieval_setting` containing `top_k` (integer 1–8) and `score_threshold` (number 0–1). Positive thresholds use precision ranking, zero uses recall. A blank query or no match yields `{"records":[]}`. Omit `metadata_condition` for unfiltered queries. When set, it uses `logical_operator="and"` and one or two `conditions`. Each has a unique `name` (`kind` or `domains`), `comparison_operator="in"`, and a nonempty list of strings as `value`. Match any choice in each dimension and all requested dimensions. Unsupported conditions and malformed requests yield 422.
- **Projection.** One snapshot lease covers ranking and detail lookup. Missing snapshots, missing matched documents and inconsistent revisions yield 503. Each record has `title`, numeric `score`, `content` and only `document_id`, `revision`, `source`, `kind`, `domains` in `metadata`. The text, JSONL and conversation sources publish their sanitized original excerpt. For generic documents the public text comes from `detail_payload.contrastive_trace`, `detail_payload.content`, `summary_fields.excerpt`, `summary_fields.content` or the title in that order. Only hashed excerpt locators with a line range and part number pass through to `source`. Other documents carry an empty source. Private notes, free-form setup text and arbitrary metadata are excluded. Supply public document IDs, titles, labels, domains and content at ingestion.
- **Consumption and migration.** Clients keep selected chunks in a single review and resolve subsequent reads locally. A nonempty revision pins the review. Other providers can return unversioned records. There is no remote consumer read-by-ID operation. Update the provider and clients together in isolation. Verify the shared request and response contract, missing credentials, wrong collection, filters, empty results, exact excerpts, mixed sources and snapshot switching. Recalibrate score thresholds for each retrieval model before enabling consumers.
