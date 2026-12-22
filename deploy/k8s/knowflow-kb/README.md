# KnowFlow Headless KB — Kubernetes Operator Runbook

Stateless, CPU-only, multi-replica Kubernetes manifests for KnowFlow's decoupled Headless KB service (`knowflow-kb`).

- **Namespace**: `knowflow`
- **Base Service DNS (generic, zero adapters)**: `http://knowflow-kb.knowflow.svc.cluster.local:8080`
- **Overlay Consumer Service DNS (`dify` bound)**: `http://knowflow-rag.knowflow.svc.cluster.local:8080`
- **HA Defaults**: `replicas: 2`, `RollingUpdate (maxUnavailable: 0, maxSurge: 1)`, `PodDisruptionBudget (minAvailable: 1)`, node anti-affinity + topology spread, non-root `UID 10001`, `readOnlyRootFilesystem: true`, `KNOWFLOW_KB_EMBEDDING_THREADS=2`, `startupProbe`/`livenessProbe` (`/healthz`), and warmup-gated `readinessProbe` (`/readyz`).

## 1. Build & Push Container Image

Build strictly from `kb/` so the runtime image contains only `knowflow-kb` (Python 3.12 + ONNX CPU runtime):

```bash
docker build \
  -f kb/Dockerfile \
  -t harbor.bw.local/platform/knowflow-kb:0.1.0 \
  kb/

docker push harbor.bw.local/platform/knowflow-kb:0.1.0
```

For production overlays, record the pushed manifest digest and pin `digest: sha256:...` in `overlays/bw-juicefs-rox/kustomization.yaml`.

## 2. Ingest, Build, Evaluate, Promote & Rollback Snapshots

Snapshots are immutable content-addressed directories under `<snapshot_root>/revisions/rev-<YYYYMMDD>-<sha256[:12]>/` (`0o755` dirs / `0o644` files for cross-UID ROX safety), tracked by atomically updated `CURRENT` and `PREVIOUS` pointers.

```bash
# 0. Optional: ingest raw sources via a pluggable DocumentSource adapter
knowflow-kb ingest \
  --source knowflow_kb.adapters.codex_jsonl \
  --input ./raw-sessions/*.jsonl \
  --output ./documents.jsonl \
  --decontaminate-against ./heldout/

# 1. Build a candidate snapshot without promoting yet
knowflow-kb build \
  --input ./documents.jsonl \
  --output-root /data/kb/snapshots \
  --kb-id knowflow-main \
  --embedder fastembed \
  --model sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 \
  --decontaminate-against ./heldout/ \
  --no-promote

# 2. Inspect active and available revisions
knowflow-kb status --snapshot-root /data/kb/snapshots

# 3. Run offline retrieval quality & FPR evaluation on the candidate revision
knowflow-kb eval \
  --snapshot-root /data/kb/snapshots \
  --revision rev-20261208-0123456789ab \
  --cases ./queries.jsonl

# 4. Atomically promote verified revision (records prior CURRENT into PREVIOUS)
knowflow-kb promote \
  --snapshot-root /data/kb/snapshots \
  --revision rev-20261208-0123456789ab

# 5. Deterministic rollback to PREVIOUS (or specify --revision <rev>)
knowflow-kb rollback --snapshot-root /data/kb/snapshots
```

### Offline Model Cache (Air-Gapped Clusters)

For `overlays/bw-juicefs-rox` (or fully air-gapped `s3-pull`), pre-populate the shared model volume (`/data/kb/models`) once from a machine with HuggingFace/mirror access so pods start with `KNOWFLOW_KB_LOCAL_FILES_ONLY=true` and `HF_HUB_OFFLINE=1`:

```bash
HF_ENDPOINT=https://hf-mirror.com \
FASTEMBED_CACHE_PATH=/data/kb/models \
HF_HOME=/data/kb/models \
python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='/data/kb/models')"
```

## 3. Render & Inspect Kustomize Overlays (Offline Validation)

Always render and review manifests locally before deploying:

```bash
# Generic base manifests (KNOWFLOW_KB_ADAPTERS="", Service/knowflow-kb)
kubectl kustomize deploy/k8s/knowflow-kb/base

# BW cluster shared JuiceFS ROX snapshots + offline ROX ONNX model cache + dify
kubectl kustomize deploy/k8s/knowflow-kb/overlays/bw-juicefs-rox

# Portable S3-pull overlay (SeaweedFS S3 + bounded 2-rev pruning + Secret mounts + dify)
kubectl kustomize deploy/k8s/knowflow-kb/overlays/s3-pull
```

## 4. NetworkPolicy, Secrets & Model Delivery

- **Ingress access**: `base/networkpolicy.yaml` restricts TCP `8080` to the `knowflow` namespace and namespaces labeled `knowflow.io/kb-access=allowed`:
  ```bash
  kubectl label namespace <consumer-namespace> knowflow.io/kb-access=allowed
  ```
- **Egress scoping**:
  - `base/` allows cluster DNS (`53`), in-cluster HTTP/embedding ports (`80, 443, 3000, 8000, 8080`), and external HTTPS (`443`).
  - `overlays/bw-juicefs-rox/` tightens egress to DNS, in-cluster ports, and `seaweedfs:8333` only (zero unrestricted internet egress).
  - `overlays/s3-pull/` allows DNS, in-cluster ports, `seaweedfs:8333`, and HTTPS (`443`) for `HF_ENDPOINT=https://hf-mirror.com` or cross-cluster HTTPS object storage.
- **API credentials for both overlays.** Provision `knowflow-kb-secrets` with a nonempty `api-token` key before rollout. The Secret is mounted read-only at `/run/secrets/knowflow/api-token` and loaded via `KNOWFLOW_KB_API_TOKEN_FILE`. A missing or blank token prevents startup. Use the first resource in [the example](overlays/s3-pull/secret-example.yaml) as a template. Only the S3 overlay also requires `knowflow-kb-s3-secrets` with `access-key` and `secret-key`.
- **Consumer scope.** Both overlays expose the [Dify retrieval profile](../../../docs/design/headless-kb-architecture.md#8-external-retrieval-contract) on `POST /retrieval`. Set the caller's `knowledge_id` to the active snapshot's `--kb-id`. Keep snapshots and tokens separate for different reader groups. The same token permits internal document reads. For retrieval-only access enforce the method and path at a gateway and restrict direct service ingress to trusted callers. Kubernetes NetworkPolicy alone cannot limit HTTP paths. Use a trusted encrypted transport for credentials.

## 5. Verify Service Health, Readiness & Load

```bash
# Liveness (200 OK while event loop is alive)
curl -fsS http://knowflow-kb.knowflow.svc.cluster.local:8080/healthz

# Readiness (200 OK only when snapshot is verified AND embedder warmup passed; 503 otherwise)
curl -fsS http://knowflow-kb.knowflow.svc.cluster.local:8080/readyz

# Generic document search smoke check on an isolated base without authentication
curl -fsS -X POST http://knowflow-kb.knowflow.svc.cluster.local:8080/v1/documents/search \
  -H 'Content-Type: application/json' \
  -d '{"query": "snapshot hot reload", "profile": "recall", "top_k": 3}'

# Concurrent retrieval benchmark. Point the client at its own mounted token file.
# KNOWFLOW_KB_ID applies only to the benchmark payload builder.
KNOWFLOW_KB_ID=knowflow-main \
KNOWFLOW_KB_API_TOKEN_FILE=/run/secrets/knowflow/api-token \
knowflow-kb eval \
  --cases ./queries.jsonl \
  --load-test-url http://knowflow-rag.knowflow.svc.cluster.local:8080 \
  --endpoint /retrieval \
  --payload-builder knowflow_kb.adapters.dify:build_search_payload
```

When a new revision is promoted, every replica detects `CURRENT` within `KNOWFLOW_KB_POLL_INTERVAL` (default `2.0s`), validates SHA-256 checksums off the serving path, atomically swaps its ref-counted `ActiveSnapshot`, prunes old local revisions safely in `s3-pull` mode (`KNOWFLOW_KB_MAX_CACHED_REVISIONS=2`), and drains in-flight requests on the superseded handle before closing it.
