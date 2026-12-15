"""Unit tests for ingestion, decontamination, Codex rollout adapter, and eval harness."""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from knowflow_kb.adapters.codex_jsonl import (
    CodexJsonlSource,
    OpenAICompatibleDistiller,
    create_source,
)
from knowflow_kb.core.models import (
    PROFILE_PRECISION,
    PROFILE_RECALL,
    SCHEMA_VERSION,
    Document,
    SearchHit,
    SearchQuery,
    SearchResult,
    SnapshotManifest,
)
from knowflow_kb.core.protocols import DocumentSource, Embedder, RetrieverProtocol, SnapshotHandle
from knowflow_kb.eval import (
    DEFAULT_SEARCH_ENDPOINT,
    EvalCase,
    compute_threshold_sweep,
    load_eval_cases,
    percentile,
    run_concurrent_load_test,
    run_concurrent_load_test_async,
    run_offline_eval,
)
from knowflow_kb.ingest import (
    REASON_DENSE_COSINE,
    REASON_EXACT_HASH,
    REASON_NGRAM_CONTAINMENT,
    ContaminationGuard,
    DecontaminationConfig,
    IngestPipeline,
    JsonlDocumentSource,
    SanitizerConfig,
    TextSanitizer,
    load_heldout_texts,
    read_documents_jsonl,
    write_documents_jsonl,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "eval_fixtures"


class _FakeBagEmbedder:
    """Deterministic lightweight embedder for dense decontamination unit tests."""

    def __init__(self, dim: int = 32) -> None:
        self._dim = dim

    @property
    def model_id(self) -> str:
        return "fake-bag-32"

    @property
    def dimension(self) -> int:
        return self._dim

    def _encode_one(self, text: str) -> np.ndarray:
        vec = np.zeros(self._dim, dtype=np.float32)
        for token in text.lower().split():
            vec[hash(token) % self._dim] += 1.0
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm > 0 else vec

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        return np.vstack([self._encode_one(text) for text in texts]).astype(np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._encode_one(text)


class _FakeSnapshotHandle:
    """Minimal protocol-compliant SnapshotHandle for offline evaluation tests."""

    def __init__(self, docs: Sequence[Document]) -> None:
        self._docs = {doc.id: doc for doc in docs}
        self._manifest = SnapshotManifest(
            kb_id="eval-test-kb",
            kb_revision="rev-20261208-000000000001",
            schema_version=SCHEMA_VERSION,
            created_at="2026-12-08T00:00:00Z",
            entry_count=len(docs),
            embedding_model="none",
            embedding_dim=0,
            checksums={},
        )

    @property
    def manifest(self) -> SnapshotManifest:
        return self._manifest

    def get_document(self, doc_id: str) -> Document | None:
        return self._docs.get(doc_id)

    def get_documents_summary(self, doc_ids: Sequence[str]) -> dict[str, Document]:
        return {doc_id: self._docs[doc_id] for doc_id in doc_ids if doc_id in self._docs}

    def iter_documents(self) -> Iterator[Document]:
        yield from self._docs.values()

    def filter_doc_ids(
        self,
        kinds: Sequence[str] = (),
        facets: Mapping[str, Sequence[str]] | None = None,
    ) -> set[str] | None:
        if not kinds and not facets:
            return None
        allowed = set(self._docs.keys())
        if kinds:
            kind_set = set(kinds)
            allowed = {doc_id for doc_id in allowed if self._docs[doc_id].kind in kind_set}
        if facets:
            for key, vals in facets.items():
                val_set = set(vals)
                allowed = {
                    doc_id
                    for doc_id in allowed
                    if any(v in val_set for v in self._docs[doc_id].facets.get(key, ()))
                }
        return allowed

    def search_lexical(
        self,
        query_text: str,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        return ()

    def search_dense(
        self,
        query_vector: np.ndarray,
        limit: int,
        allowed_doc_ids: AbstractSet[str] | None = None,
    ) -> Sequence[tuple[str, float]]:
        return ()

    def close(self) -> None:
        return None


class _ScriptedRetriever:
    """Deterministic RetrieverProtocol returning scripted hits per query text."""

    def __init__(self, scripted_hits: Mapping[str, Sequence[tuple[str, float]]]) -> None:
        self._scripted = scripted_hits

    def search(self, snapshot: SnapshotHandle, query: SearchQuery) -> SearchResult:
        hits: list[SearchHit] = []
        for doc_id, score in self._scripted.get(query.text, ()):
            if score < query.min_score:
                continue
            doc = snapshot.get_document(doc_id)
            if doc is not None:
                hits.append(SearchHit(document=doc, score=score, lexical_score=score))
            if len(hits) >= query.top_k:
                break
        return SearchResult(
            kb_id=snapshot.manifest.kb_id,
            kb_revision=snapshot.manifest.kb_revision,
            hits=tuple(hits),
        )


def _make_doc(
    doc_id: str,
    title: str,
    summary_text: str,
    *,
    kind: str = "guide",
    detail_text: str = "",
    metadata: dict[str, Any] | None = None,
) -> Document:
    return Document(
        id=doc_id,
        title=title,
        kind=kind,
        tags=("test",),
        facets={"domains": ("systems",)},
        summary_fields={"overview": summary_text},
        detail_payload={"notes": detail_text} if detail_text else {},
        metadata=metadata or {},
    )


# ---------------------------------------------------------------------------
# Sanitizer tests
# ---------------------------------------------------------------------------


def test_text_sanitizer_redacts_paths_urls_secrets_emails_and_custom() -> None:
    sanitizer = TextSanitizer(
        SanitizerConfig(custom_patterns=((r"INTERNAL-[0-9]{4}", "<TICKET>"),))
    )
    raw = (
        "Cloned https://alice:supersecret99@git.corp.local/org/repo.git into "
        "/home/alice/work/project/app.py and /Users/bob/Code/run.sh. "
        r"Windows mirror C:\Users\Charlie\Desktop\cfg.toml. "
        "Auth header Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "keys sk-proj1234567890abcdef ghp_1234567890abcdefghij AKIAIOSFODNN7EXAMPLE. "
        "Contact dev.ops@example.org about INTERNAL-4092."
    )
    cleaned = sanitizer.sanitize_text(raw)

    assert "supersecret99" not in cleaned
    assert "https://<REDACTED>@git.corp.local/org/repo.git" in cleaned
    assert "/home/alice" not in cleaned
    assert "/Users/bob" not in cleaned
    assert "Charlie" not in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "sk-proj1234567890abcdef" not in cleaned
    assert "ghp_1234567890abcdefghij" not in cleaned
    assert "AKIAIOSFODNN7EXAMPLE" not in cleaned
    assert "dev.ops@example.org" not in cleaned
    assert "INTERNAL-4092" not in cleaned
    assert "<LOCAL_PATH>" in cleaned
    assert "<REDACTED_SECRET>" in cleaned
    assert "<REDACTED_EMAIL>" in cleaned
    assert "<TICKET>" in cleaned
    assert cleaned.endswith("<TICKET>.")


def test_text_sanitizer_document_recursive_redaction() -> None:
    sanitizer = TextSanitizer()
    doc = Document(
        id="kb:doc-1",
        title="Debug /home/alice/repo/main.py failure",
        kind="guide",
        tags=("python",),
        facets={"domains": ("python",)},
        summary_fields={"trigger": "Token sk-1234567890abcdef leaked by bob@example.com"},
        detail_payload={
            "nested": ["See /Users/carol/app.py", {"url": "https://user:pw@host.local/r"}],
            "count": 3,
        },
        metadata={"author_email": "carol@example.org", "flags": ("ok", "/home/alice/tmp")},
    )
    sanitized = sanitizer.sanitize_document(doc)

    assert sanitized.id == doc.id
    assert sanitized.kind == doc.kind
    assert "/home/alice" not in sanitized.title
    assert "sk-1234567890abcdef" not in sanitized.summary_fields["trigger"]
    assert "bob@example.com" not in sanitized.summary_fields["trigger"]
    assert "/Users/carol" not in sanitized.detail_payload["nested"][0]
    assert "user:pw" not in sanitized.detail_payload["nested"][1]["url"]
    assert sanitized.detail_payload["count"] == 3
    assert sanitized.metadata["author_email"] == "<REDACTED_EMAIL>"
    assert sanitized.metadata["flags"][1] == "<LOCAL_PATH>"


# ---------------------------------------------------------------------------
# Decontamination tests
# ---------------------------------------------------------------------------


def test_load_heldout_texts_supports_files_and_recursive_task_dirs(tmp_path: Path) -> None:
    jsonl_file = tmp_path / "bench.jsonl"
    jsonl_file.write_text(
        json.dumps({"id": "b1", "prompt": "Solve graph shortest path with negative weights."})
        + "\n",
        encoding="utf-8",
    )

    task_dir = tmp_path / "suite" / "task_alpha"
    task_dir.mkdir(parents=True)
    (task_dir / "instruction.md").write_text(
        "Implement an atomic ring buffer supporting lock-free single producer reads.",
        encoding="utf-8",
    )
    (task_dir / "task.toml").write_text(
        '[task]\nname = "ring-buffer"\ndescription = "Lock-free single producer buffer task"\n',
        encoding="utf-8",
    )
    hidden_dir = tmp_path / "suite" / ".git"
    hidden_dir.mkdir(parents=True)
    (hidden_dir / "config.txt").write_text("should be ignored", encoding="utf-8")

    loaded = load_heldout_texts([jsonl_file, tmp_path / "suite"])
    ids = [item_id for item_id, _ in loaded]
    texts = [text for _, text in loaded]

    assert "b1" in ids
    assert any(item_id.endswith("task_alpha/instruction.md") for item_id in ids)
    assert any(item_id.endswith("task_alpha/task.toml") for item_id in ids)
    assert all(".git" not in item_id for item_id in ids)
    assert any("Lock-free single producer buffer task" in text for text in texts)


def test_contamination_guard_catches_exact_ngram_cjk_and_dense_leaks() -> None:
    heldout = load_heldout_texts([FIXTURES_DIR / "heldout_sample.jsonl"])
    assert len(heldout) == 8

    guard = ContaminationGuard(heldout)

    # 1. Exact verbatim leak embedded in L2 detail_payload
    exact_leak = _make_doc(
        "kb:leak-exact",
        "LRU cache note",
        "General caching pattern discussion for Python services.",
        detail_text=(
            "Implement a thread-safe LRU cache with per-entry TTL expiration in pure Python "
            "using OrderedDict and monotonic timestamps, returning eviction statistics on "
            "each put operation."
        ),
    )
    # 2. Paraphrased EN n-gram containment leak
    ngram_en_leak = _make_doc(
        "kb:leak-ngram-en",
        "Critical path scheduling tip",
        (
            "When working with a directed acyclic graph of build targets with weighted execution "
            "durations, compute the critical path length and list all bottleneck nodes carefully."
        ),
    )
    # 3. Paraphrased CJK n-gram containment leak against heldout-003
    ngram_zh_leak = _make_doc(
        "kb:leak-ngram-zh",
        "限流器排查笔记",
        "参考方案：设计一个分布式令牌桶限流器，支持突发流量平滑、多租户独立配额以及滑动窗口降级策略。",
    )
    # 4. Clean unrelated doc
    clean_doc = _make_doc(
        "kb:clean-01",
        "SQLite WAL lock debugging",
        "Configure PRAGMA journal_mode=WAL and BEGIN IMMEDIATE to prevent write lock upgrades.",
    )

    passed, report = guard.check_documents([exact_leak, ngram_en_leak, ngram_zh_leak, clean_doc])
    assert [doc.id for doc in passed] == ["kb:clean-01"]
    assert report.total_checked == 4
    assert report.passed_ids == ("kb:clean-01",)

    by_doc = {match.doc_id: match for match in report.blocked}
    assert by_doc["kb:leak-exact"].reason == REASON_EXACT_HASH
    assert by_doc["kb:leak-exact"].heldout_id == "heldout-001"
    assert by_doc["kb:leak-ngram-en"].reason == REASON_NGRAM_CONTAINMENT
    assert by_doc["kb:leak-ngram-en"].heldout_id == "heldout-002"
    assert by_doc["kb:leak-ngram-zh"].reason == REASON_NGRAM_CONTAINMENT
    assert by_doc["kb:leak-ngram-zh"].heldout_id == "heldout-003"

    # 5. Optional dense cosine check catches bag-of-words paraphrase even when n-grams are scrambled
    embedder = _FakeBagEmbedder(dim=64)
    assert isinstance(embedder, Embedder)
    dense_guard = ContaminationGuard(
        [("h-dense", "alpha beta gamma delta epsilon zeta eta theta iota kappa")],
        config=DecontaminationConfig(ngram_size=5, dense_threshold=0.85),
        embedder=embedder,
    )
    scrambled = _make_doc(
        "kb:leak-dense",
        "kappa iota theta eta zeta",
        "epsilon delta gamma beta alpha",
    )
    passed_dense, dense_report = dense_guard.check_documents([scrambled])
    assert passed_dense == []
    assert dense_report.blocked[0].reason == REASON_DENSE_COSINE
    assert dense_report.blocked[0].score >= 0.85


def test_contamination_guard_passes_all_eval_fixtures_and_runs_fast() -> None:
    heldout = load_heldout_texts([FIXTURES_DIR / "heldout_sample.jsonl"])
    docs = read_documents_jsonl(FIXTURES_DIR / "documents.jsonl")
    assert len(docs) == 36

    guard = ContaminationGuard(heldout)
    passed, report = guard.check_documents(docs)
    assert len(passed) == 36
    assert report.blocked == ()

    # Speed test: 1,000 synthetic held-out items vs 100 docs should finish in well under 1s.
    many_heldout = [
        (
            f"h-{i}",
            f"synthetic benchmark question number {i} involving module_{i} and algorithm_{i}",
        )
        for i in range(1000)
    ]
    large_guard = ContaminationGuard(many_heldout)
    candidate_docs = [
        _make_doc(
            f"kb:d-{i}",
            f"Engineering guide {i}",
            f"Investigate timeout failure on subsystem_{i} when retry budget expires under load.",
        )
        for i in range(100)
    ]
    t0 = time.perf_counter()
    clean_many, _ = large_guard.check_documents(candidate_docs)
    elapsed = time.perf_counter() - t0
    assert len(clean_many) == 100
    assert elapsed < 1.0


# ---------------------------------------------------------------------------
# Ingest pipeline & JSONL IO tests
# ---------------------------------------------------------------------------


def test_ingest_pipeline_jsonl_roundtrip_dedup_sanitize_decontaminate(tmp_path: Path) -> None:
    heldout = [("h1", "Implement a deterministic Raft consensus log compaction protocol in Rust.")]
    guard = ContaminationGuard(heldout)
    sanitizer = TextSanitizer()
    pipeline = IngestPipeline(sanitizer=sanitizer, contamination_guard=guard)

    doc_a = _make_doc(
        "kb:a",
        "Fix error at /home/dev/repo/service.py",
        "Check sk-abcdef1234567890abcd token leakage in logs.",
        metadata={"run": 1},
    )
    # Same content after sanitization (different local username and metadata) -> deduplicated!
    doc_a_dup_content = _make_doc(
        "kb:a-copy",
        "Fix error at /Users/other/work/service.py",
        "Check sk-9999999999999999zzzz token leakage in logs.",
        metadata={"run": 2},
    )
    # Same ID as doc_a -> deduplicated!
    doc_a_dup_id = _make_doc("kb:a", "Different title", "Different summary body text here.")
    doc_leaked = _make_doc(
        "kb:leaked",
        "Consensus note",
        "Implement a deterministic Raft consensus log compaction protocol in Rust.",
    )

    emitted, result = pipeline.process([doc_a, doc_a_dup_content, doc_a_dup_id, doc_leaked])
    assert result.total_read == 4
    assert result.deduplicated == 2
    assert result.blocked_contaminated == 1
    assert result.emitted == 1
    assert result.decontamination_report is not None
    assert emitted[0].id == "kb:a"
    assert "/home/dev" not in emitted[0].title
    assert "sk-abcdef1234567890abcd" not in emitted[0].summary_fields["overview"]

    out_file = tmp_path / "docs.jsonl"
    written = write_documents_jsonl(emitted, out_file)
    assert written == 1

    reloaded = read_documents_jsonl(out_file)
    assert reloaded == emitted

    source = JsonlDocumentSource([tmp_path])
    assert isinstance(source, DocumentSource)
    assert list(source.iter_documents()) == emitted


# ---------------------------------------------------------------------------
# Codex JSONL adapter tests
# ---------------------------------------------------------------------------


def _sample_codex_rollout_lines() -> list[dict[str, Any]]:
    return [
        {
            "timestamp": "2026-12-08T01:00:00Z",
            "ordinal": 1,
            "type": "session_meta",
            "payload": {
                "cwd": "/home/secretuser/private_repo",
                "git": {"repository_url": "https://user:pass123@git.internal/org/secret.git"},
                "creator_user_id": "uid-99999",
            },
        },
        {
            "timestamp": "2026-12-08T01:00:01Z",
            "ordinal": 2,
            "type": "turn_context",
            "payload": {
                "runtime_workspace_roots": ["/home/secretuser/private_repo"],
                "account_id": "acct-secret",
            },
        },
        {
            "timestamp": "2026-12-08T01:00:02Z",
            "ordinal": 3,
            "type": "world_state",
            "payload": {"env_secret": "SHOULD_NOT_LEAK"},
        },
        {
            "timestamp": "2026-12-08T01:00:03Z",
            "ordinal": 4,
            "type": "token_usage_record",
            "payload": {"prompt_tokens": 1200},
        },
        {
            "timestamp": "2026-12-08T01:00:04Z",
            "ordinal": 5,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "INTERNAL_DEV_PROMPT_DO_NOT_EMIT"}],
            },
        },
        {
            "timestamp": "2026-12-08T01:00:05Z",
            "ordinal": 6,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            "Our SQLite worker pool throws SQLITE_BUSY under concurrent writes "
                            "at /home/secretuser/app/db.py."
                        ),
                    }
                ],
            },
        },
        {
            "timestamp": "2026-12-08T01:00:06Z",
            "ordinal": 7,
            "type": "response_item",
            "payload": {
                "type": "reasoning",
                "summary": "private chain of thought",
                "encrypted_content": "ENCRYPTED_BLOB_NEVER_KEEP",
            },
        },
        {
            "timestamp": "2026-12-08T01:00:07Z",
            "ordinal": 8,
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "run_shell",
                "arguments": '{"cmd": "pytest tests/test_db.py"}',
                "call_id": "call-1",
            },
        },
        {
            "timestamp": "2026-12-08T01:00:08Z",
            "ordinal": 9,
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": (
                    "sqlite3.OperationalError: database is locked (SQLITE_BUSY) "
                    "with token sk-1234567890abcdef"
                ),
            },
        },
        {
            "timestamp": "2026-12-08T01:00:09Z",
            "ordinal": 10,
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": "Enable PRAGMA journal_mode=WAL and BEGIN IMMEDIATE",
                "call_id": "call-2",
            },
        },
        {
            "timestamp": "2026-12-08T01:00:10Z",
            "ordinal": 11,
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "call-2",
                "output": [{"type": "text", "text": "12 passed in 0.41s (exit code 0)"}],
            },
        },
        {
            "timestamp": "2026-12-08T01:00:11Z",
            "ordinal": 12,
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": (
                            "Root cause: DEFERRED transactions failed on read-to-write lock "
                            "upgrade. Fixed by enabling PRAGMA journal_mode=WAL, "
                            "busy_timeout=5000, and BEGIN IMMEDIATE."
                        ),
                    }
                ],
            },
        },
    ]


def test_codex_jsonl_source_parses_plain_and_gzip_and_strips_metadata(tmp_path: Path) -> None:
    lines = _sample_codex_rollout_lines()
    raw_text = "\n".join(json.dumps(item) for item in lines) + "\n"

    plain_file = tmp_path / "session_01.jsonl"
    plain_file.write_text(raw_text, encoding="utf-8")

    gz_file = tmp_path / "session_02.jsonl.gz"
    with gzip.open(gz_file, "wt", encoding="utf-8") as fh:
        fh.write(raw_text)

    source = CodexJsonlSource([plain_file, gz_file])
    assert isinstance(source, DocumentSource)

    docs = list(source.iter_documents())
    assert len(docs) == 2

    doc = docs[0]
    assert doc.id.startswith("kb:codex_walkthrough-")
    assert "/" not in doc.id
    assert doc.kind == "codex_walkthrough"
    assert "database" in doc.facets["domains"]
    assert set(doc.summary_fields.keys()) == {
        "situation_trigger",
        "decision_boundary",
        "core_shift",
    }
    assert set(doc.detail_payload.keys()) == {
        "trap_setup",
        "contrastive_trace",
        "role_notes",
    }
    assert "SQLITE_BUSY" in doc.summary_fields["situation_trigger"]
    assert "WAL" in doc.summary_fields["core_shift"]
    trace = doc.detail_payload["contrastive_trace"]
    assert trace.startswith("[user] Our SQLite worker pool")
    assert "[assistant] Root cause: DEFERRED" in trace
    assert "12 passed" in doc.summary_fields["decision_boundary"]
    assert doc == docs[1]
    assert doc.metadata["line_start"] == 6
    assert doc.metadata["line_end"] == 12
    assert set(doc.detail_payload["role_notes"].keys()) == {"default"}
    assert "Diagnosis:" in doc.detail_payload["role_notes"]["default"]
    assert "12 passed" in doc.detail_payload["role_notes"]["default"]

    serialized = json.dumps(doc.to_dict())
    for forbidden in (
        "secretuser",
        "pass123",
        "uid-99999",
        "acct-secret",
        "SHOULD_NOT_LEAK",
        "INTERNAL_DEV_PROMPT_DO_NOT_EMIT",
        "ENCRYPTED_BLOB_NEVER_KEEP",
        "sk-1234567890abcdef",
    ):
        assert forbidden not in serialized


def test_codex_jsonl_strips_preamble_filters_chatter_and_create_source_factory(
    tmp_path: Path,
) -> None:
    rollout = [
        # Standalone preamble turn should be completely stripped (never starts a card).
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": (
                    "<INSTRUCTIONS>Repo agent policy text here.</INSTRUCTIONS>\n"
                    "<environment_context>cwd=/tmp/x</environment_context>"
                ),
            },
        },
        # Real episode with inline preamble wrapper + error/tool/fix.
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": (
                    "<ADDITIONAL_METADATA>trace_id=abc</ADDITIONAL_METADATA>\n"
                    "Container exits with OOMKilled (exit code 137) on /dev/shm."
                ),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "run_shell",
                "arguments": '{"cmd": "kubectl describe pod kb-0"}',
                "call_id": "c1",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "c1",
                "output": "Last State: Terminated, Reason: OOMKilled, Exit Code: 137",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": (
                    "Root cause: /dev/shm counts toward cgroup memory limit; "
                    "fixed by sizing emptyDir."
                ),
            },
        },
        # Trivial chatty follow-up episode (>40 chars, zero tool/error/domain signal) -> dropped!
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": (
                    "Thanks so much, that explanation makes total sense! "
                    "Have a wonderful afternoon!"
                ),
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": (
                    "You are very welcome! Let me know anytime if you want to continue later."
                ),
            },
        },
    ]
    rollout_file = tmp_path / "clean_rollout.jsonl"
    rollout_file.write_text("\n".join(json.dumps(row) for row in rollout) + "\n", encoding="utf-8")

    # Exercise generic plugin factory create_source with custom role_note_key and default_kind.
    source = create_source(
        [rollout_file],
        default_kind="engineering_note",
        role_note_key="shared",
        min_episode_chars="30",
        require_technical_signal="true",
    )
    assert isinstance(source, DocumentSource)
    docs = list(source.iter_documents())
    assert len(docs) == 1
    doc = docs[0]
    assert doc.kind == "engineering_note"
    assert set(doc.detail_payload["role_notes"].keys()) == {"shared"}
    serialized = json.dumps(doc.to_dict())
    assert "INSTRUCTIONS" not in serialized
    assert "environment_context" not in serialized
    assert "ADDITIONAL_METADATA" not in serialized
    assert "wonderful afternoon" not in serialized

    # Verify create_source validation & distiller wiring.
    token_file = tmp_path / "distill.token"
    token_file.write_text("secret-distill-token\n", encoding="utf-8")
    distilled_src = create_source(
        [rollout_file],
        distill_url="http://llm.local/v1",
        distill_model="model-x",
        distill_api_key_file=str(token_file),
    )
    assert isinstance(distilled_src, CodexJsonlSource)

    with pytest.raises(ValueError, match="distill_model"):
        create_source([rollout_file], distill_url="http://llm.local/v1")
    with pytest.raises(ValueError, match="Unsupported codex_jsonl"):
        create_source([rollout_file], bogus_option="1")


def test_codex_synthetic_dialogue_through_dify_api(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from knowflow_kb.core import SnapshotBuilder
    from knowflow_kb.server import ServerSettings, create_app_from_settings

    source = FIXTURES_DIR / "codex_synthetic.jsonl"
    docs = list(create_source([source]).iter_documents())
    cases = load_eval_cases(FIXTURES_DIR / "codex_queries.jsonl")
    assert len(docs) == 6
    assert len(cases) == 9
    source_id = hashlib.sha256(source.read_text(encoding="utf-8").encode()).hexdigest()[:16]
    assert all(doc.metadata["source_id"] == source_id for doc in docs)
    manifest = SnapshotBuilder().build(docs, tmp_path, "synthetic-dialogue")
    app = create_app_from_settings(
        ServerSettings(
            snapshot_root=tmp_path,
            poll_interval=0,
            embedder="none",
            adapters=("knowflow_kb.adapters.dify",),
            api_token="test-key",
        )
    )
    originals = {d.id: d.detail_payload["contrastive_trace"] for d in docs}
    with TestClient(app, headers={"Authorization": "Bearer test-key"}) as client:
        for case in cases:
            query = client.post(
                "/retrieval",
                json={
                    "knowledge_id": manifest.kb_id,
                    "query": case.query,
                    "retrieval_setting": {"top_k": 3, "score_threshold": 0.55},
                },
            )
            assert query.status_code == 200
            hits = query.json()["records"]
            if case.is_negative:
                assert not hits
                continue
            hit = hits[0]
            metadata = hit["metadata"]
            assert metadata["document_id"] == case.relevant_ids[0]
            assert metadata["revision"] == manifest.kb_revision
            assert metadata["source"].startswith(f"codex:{source_id}#L")
            assert hit["content"] == originals[case.relevant_ids[0]]
            assert hit["content"].count("[user]") == 1
            assert hit["content"].count("[assistant]") == 1
            assert hit["score"] >= 0.55
            assert "synthetic-session" not in query.text
            assert "role_notes" not in query.text


def test_codex_redacts_before_distillation_and_discards_non_dialogue(tmp_path: Path) -> None:
    source = tmp_path / "private-canary.jsonl"
    records = [
        ("session_meta", {"id": "hidden-session"}),
        ("event_msg", {"type": "agent_reasoning", "message": "hidden-thought"}),
        (
            "response_item",
            {"type": "agent_message", "author": "developer", "content": "hidden-dev"},
        ),
        ("response_item", {"type": "function_call", "arguments": "hidden-args"}),
        ("response_item", {"type": "function_call_output", "output": "Error: hidden-file"}),
        (
            "event_msg",
            {
                "type": "user_message",
                "message": "# AGENTS.md instructions for hidden-dir\n"
                "<INSTRUCTIONS>hidden-rules</INSTRUCTIONS>\n"
                'Please diagnose API_KEY="hidden key" with {"password":"hidden-pass"}.\n'
                "Cookie: hidden-cookie\nAuthorization: Basic hidden-auth\nuser@hidden.invalid",
            },
        ),
        (
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "reasoning", "text": "hidden-analysis"},
                    {"type": "output_text", "text": "I can check a redacted request."},
                ],
            },
        ),
    ]
    source.write_text("".join(json.dumps({"type": k, "payload": v}) + "\n" for k, v in records))
    sent: list[str] = []

    class CheckInput:
        def distill(self, episode_text: str, draft: Document) -> Document:
            sent.append(episode_text)
            assert "hidden" not in json.dumps(draft.to_dict())
            return draft

    docs = list(CodexJsonlSource([source], distiller=CheckInput()).iter_documents())
    assert len(docs) == len(sent) == 1
    assert "hidden" not in sent[0]
    assert "private-canary" not in json.dumps(docs[0].to_dict())
    assert sent[0].count("<REDACTED_SECRET>") == 4
    assert "<REDACTED_EMAIL>" in sent[0]
    assert "I can check a redacted request." in sent[0]


def test_codex_chunked_dialogue_keeps_searchable_tail_and_respects_sessions(tmp_path: Path) -> None:
    from knowflow_kb.core import ActiveSnapshot, HybridRetriever, SnapshotBuilder

    source = tmp_path / "dialogue.jsonl"
    question = "Why are the archive records no longer searchable after indexing?"
    reply = "\n".join(f"Record {i} has a different timestamp." for i in range(80))
    reply += "\nThe imported metadata uses the archive_index_time field."
    payloads = [
        {"type": "event_msg", "payload": {"type": "user_message", "message": question}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": reply}},
        {"type": "session_meta", "payload": {}},
        {
            "type": "event_msg",
            "payload": {
                "type": "agent_message",
                "message": "An unrelated discussion from a separate session.",
            },
        },
    ]
    source.write_text("".join(json.dumps(obj) + "\n" for obj in payloads))
    docs = list(create_source([source]).iter_documents())
    assert len(docs) >= 4
    assert all(len(doc.detail_payload["contrastive_trace"]) <= 1200 for doc in docs)
    assert all(doc.summary_fields["situation_trigger"] == question for doc in docs[:-1])
    assert "unrelated" in docs[-1].title
    reconstructed = "".join(
        d.detail_payload["contrastive_trace"].split("[assistant] ", 1)[1] for d in docs[:-1]
    )
    assert reconstructed == reply
    manifest = SnapshotBuilder().build(docs, tmp_path, "segmented")
    with ActiveSnapshot(tmp_path / "revisions" / manifest.kb_revision) as snapshot:
        result = HybridRetriever().search(snapshot, SearchQuery(text="archive_index_time"))
        assert result.hits[0].document.id == docs[-2].id


def test_codex_jsonl_zst_missing_dependency_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zst_file = tmp_path / "rollout.jsonl.zst"
    zst_file.write_bytes(b"fake-zst")
    monkeypatch.setitem(sys.modules, "zstandard", None)

    source = CodexJsonlSource([zst_file])
    with pytest.raises(RuntimeError, match="zstandard"):
        list(source.iter_documents())


def test_openai_compatible_distiller_refines_drops_and_falls_back(tmp_path: Path) -> None:
    plain_file = tmp_path / "ep.jsonl"
    plain_file.write_text(
        "\n".join(json.dumps(item) for item in _sample_codex_rollout_lines()) + "\n",
        encoding="utf-8",
    )

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "title": "Distilled SQLite WAL card at /home/bob/x.py",
                                    "domains": ["database"],
                                    "situation_trigger": "SQLITE_BUSY on write upgrade",
                                    "decision_boundary": "Apply on concurrent write lock errors",
                                    "core_shift": "Use WAL + BEGIN IMMEDIATE",
                                    "trap_setup": "DEFERRED transaction lock upgrade",
                                    "contrastive_trace": "Before -> After verified",
                                    "role_notes": {"reviewer": "Verify BEGIN IMMEDIATE"},
                                }
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(_ok_handler))
    distiller = OpenAICompatibleDistiller(
        base_url="http://llm.local/v1",
        model="distill-v1",
        api_key="test-key",
        client=client,
    )
    docs = list(CodexJsonlSource([plain_file], distiller=distiller).iter_documents())
    assert len(docs) == 1
    assert "/home/bob" not in docs[0].title
    assert docs[0].summary_fields["core_shift"] == "Use WAL + BEGIN IMMEDIATE"
    assert docs[0].metadata["distilled"] is True
    original = next(CodexJsonlSource([plain_file]).iter_documents())
    for field in ("trap_setup", "contrastive_trace"):
        assert docs[0].detail_payload[field] == original.detail_payload[field]
    assert original.detail_payload["contrastive_trace"] in docs[0].indexable_text()

    # Drop behavior
    drop_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"drop": True})}}]},
            )
        )
    )
    drop_distiller = OpenAICompatibleDistiller(
        base_url="http://llm.local/v1",
        model="distill-v1",
        client=drop_client,
    )
    assert list(CodexJsonlSource([plain_file], distiller=drop_distiller).iter_documents()) == []

    # Transient HTTP 500 -> graceful fallback to deterministic draft
    fail_client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="boom"))
    )
    fail_distiller = OpenAICompatibleDistiller(
        base_url="http://llm.local/v1",
        model="distill-v1",
        client=fail_client,
    )
    fallback_docs = list(CodexJsonlSource([plain_file], distiller=fail_distiller).iter_documents())
    assert len(fallback_docs) == 1
    assert "distilled" not in fallback_docs[0].metadata


# ---------------------------------------------------------------------------
# Eval metrics, fixtures, and concurrent load harness tests
# ---------------------------------------------------------------------------


def test_eval_fixtures_integrity_and_schema() -> None:
    docs = read_documents_jsonl(FIXTURES_DIR / "documents.jsonl")
    cases = load_eval_cases(FIXTURES_DIR / "queries.jsonl")
    adv_cases = load_eval_cases(FIXTURES_DIR / "adversarial_queries.jsonl")
    heldout = load_heldout_texts([FIXTURES_DIR / "heldout_sample.jsonl"])

    assert len(docs) == 36
    assert len({doc.id for doc in docs}) == 36
    assert all("default" in doc.detail_payload.get("role_notes", {}) for doc in docs)
    assert len(cases) == 60
    assert len(adv_cases) == 24
    assert len(heldout) == 8

    doc_ids = {doc.id for doc in docs}
    positives = [case for case in cases if not case.is_negative]
    negatives = [case for case in cases if case.is_negative]

    assert len(positives) == 36
    assert len(negatives) == 24
    for case in positives:
        assert case.relevant_ids
        assert set(case.relevant_ids).issubset(doc_ids)
    for case in negatives:
        assert case.profile == PROFILE_PRECISION
        assert case.relevant_ids == ()

    adv_pos = [case for case in adv_cases if not case.is_negative]
    adv_neg = [case for case in adv_cases if case.is_negative]
    assert len(adv_pos) == 12
    assert len(adv_neg) == 12
    for case in adv_pos:
        assert case.relevant_ids
        assert set(case.relevant_ids).issubset(doc_ids)
    for case in adv_neg:
        assert case.profile == PROFILE_PRECISION
        assert case.relevant_ids == ()


def test_run_offline_eval_metrics_and_threshold_sweep() -> None:
    docs = [
        _make_doc("d1", "Doc 1", "Summary 1"),
        _make_doc("d2", "Doc 2", "Summary 2"),
        _make_doc("d3", "Doc 3", "Summary 3"),
    ]
    snapshot = _FakeSnapshotHandle(docs)
    retriever = _ScriptedRetriever(
        {
            "q-hit-1": [("d1", 0.85), ("d2", 0.30)],
            "q-hit-3": [("d3", 0.72), ("d1", 0.65), ("d2", 0.60)],
            "q-miss": [("d3", 0.40)],
            "q-neg-low": [("d1", 0.25)],
            "q-neg-fp": [("d2", 0.62)],
        }
    )
    assert isinstance(snapshot, SnapshotHandle)
    assert isinstance(retriever, RetrieverProtocol)

    cases = [
        EvalCase("c1", "q-hit-1", PROFILE_PRECISION, relevant_ids=("d1",)),
        EvalCase("c2", "q-hit-3", PROFILE_RECALL, relevant_ids=("d2",)),
        EvalCase("c3", "q-miss", PROFILE_RECALL, relevant_ids=("d1",)),
        EvalCase("n1", "q-neg-low", PROFILE_PRECISION, is_negative=True),
        EvalCase("n2", "q-neg-fp", PROFILE_PRECISION, is_negative=True),
    ]

    summary, details = run_offline_eval(snapshot, retriever, cases, fpr_threshold=0.55)
    assert summary.positive_count == 3
    assert summary.negative_count == 2
    assert summary.recall_at_1 == pytest.approx(1 / 3)
    assert summary.recall_at_3 == pytest.approx(2 / 3)
    assert summary.recall_at_5 == pytest.approx(2 / 3)
    assert summary.mrr == pytest.approx((1.0 + (1 / 3) + 0.0) / 3)
    assert summary.negative_fpr == pytest.approx(0.5)
    assert summary.positive_score_mean == pytest.approx((0.85 + 0.72 + 0.40) / 3)
    assert summary.negative_score_max == pytest.approx(0.62)
    assert summary.negative_score_mean == pytest.approx((0.25 + 0.62) / 2)
    assert len(details) == 5
    assert summary.latency_p50_ms >= 0.0
    assert summary.latency_p99_ms >= summary.latency_p95_ms >= summary.latency_p50_ms

    sweep_by_t = {row["threshold"]: row for row in summary.threshold_sweep}
    assert sweep_by_t[0.55]["negative_fpr"] == pytest.approx(0.5)
    assert sweep_by_t[0.65]["negative_fpr"] == pytest.approx(0.0)
    assert percentile([10.0, 20.0, 30.0, 40.0], 50.0) == pytest.approx(25.0)
    assert compute_threshold_sweep([], [], [])[0]["f1"] == 0.0


def test_run_concurrent_load_test_counts_errors_timeouts_and_profiles() -> None:
    assert DEFAULT_SEARCH_ENDPOINT == "/v1/documents/search"
    calls = 0
    seen_paths: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_paths.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer secret-tok"
        body = json.loads(request.content)
        if body.get("trigger_timeout"):
            raise httpx.ReadTimeout("simulated timeout")
        if body.get("trigger_error"):
            return httpx.Response(503, json={"detail": "not ready"})
        return httpx.Response(200, json={"hits": []})

    # Verify both generic "profile" key (preferred) and fallback "mode" key for custom payloads.
    payloads = [
        {"text": "sqlite busy", "profile": "precision"},
        {"text": "docker cache", "profile": "recall"},
        {"text": "error case", "profile": "precision", "trigger_error": True},
        {"query": "timeout case", "mode": "custom", "trigger_timeout": True},
    ]

    summary = run_concurrent_load_test(
        base_url="http://kb.test",
        requests_payloads=payloads,
        concurrency=4,
        total_requests=20,
        api_token="secret-tok",
        transport=httpx.MockTransport(_handler),
    )

    assert calls == 20
    assert set(seen_paths) == {"/v1/documents/search"}
    assert summary.total_requests == 20
    assert summary.concurrency == 4
    assert summary.qps > 0.0
    assert summary.timeout_count == 5
    assert summary.error_count == 10
    assert set(summary.by_profile.keys()) == {"precision", "recall", "custom"}
    assert summary.by_profile["precision"]["count"] == 10.0
    assert summary.by_profile["precision"]["error_count"] == 5.0
    assert summary.by_profile["custom"]["timeout_count"] == 5.0
    assert "by_profile" in summary.to_dict()


@pytest.mark.asyncio
async def test_run_concurrent_load_test_async_and_sync_inside_running_loop() -> None:
    async def _ok(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"hits": []})

    payloads = [{"text": "test", "profile": "precision"}]

    async_summary = await run_concurrent_load_test_async(
        base_url="http://kb.test",
        requests_payloads=payloads,
        concurrency=2,
        total_requests=6,
        transport=httpx.MockTransport(_ok),
    )
    assert async_summary.error_count == 0
    assert async_summary.by_profile["precision"]["count"] == 6.0

    # Calling the sync wrapper inside an already running event loop must not raise RuntimeError.
    sync_summary = run_concurrent_load_test(
        base_url="http://kb.test",
        requests_payloads=payloads,
        concurrency=2,
        total_requests=4,
        transport=httpx.MockTransport(_ok),
    )
    assert sync_summary.error_count == 0
    assert sync_summary.total_requests == 4
