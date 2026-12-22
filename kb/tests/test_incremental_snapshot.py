"""Offline incremental builds must reproduce clean, verified full snapshots."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from knowflow_kb.core import (
    ActiveSnapshot,
    Document,
    HashingEmbedder,
    SnapshotBuilder,
    list_revisions,
    read_current_revision,
    read_previous_revision,
)

DAY_ONE = "2026-01-01T10:00:00Z"
DAY_TWO = "2026-01-02T10:00:00Z"


class _RecordingHash(HashingEmbedder):
    def __init__(self, dimension: int = 32, model: str = "unit-model") -> None:
        super().__init__(dimension, model_id=model)
        self.calls: list[list[str]] = []

    def embed_documents(self, texts: Sequence[str]) -> np.ndarray:
        self.calls.append(list(texts))
        # Exercise builder normalization, including reused rows that must remain byte-identical.
        return super().embed_documents(texts) * 3


def _doc(key: str, text: str) -> Document:
    return Document(id=key, kind="memo", title=text)


def _pointers(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in (root / "CURRENT", root / "PREVIOUS")
        if path.exists()
    }


def test_incremental_build_tracks_new_input_order_deletions_and_exact_text(tmp_path: Path) -> None:
    model = _RecordingHash()
    builder = SnapshotBuilder(model)
    old = [_doc("a", "old heading"), _doc("b", "remove this"), _doc("c", "keep this")]
    first = builder.build(old, tmp_path, "kb", incremental=True, created_at=DAY_ONE)
    assert builder.last_build_stats["base_revision"] is None
    assert builder.last_build_stats["embedded_vectors"] == 3
    assert builder.last_build_stats["reused_vectors"] == 0
    model.calls.clear()
    updated = [
        _doc("z", "keep this"),
        _doc("a", "old Heading"),
        _doc("j", "an addition"),
        _doc("d", "keep this"),
        _doc("k", "an addition"),
    ]
    second = builder.build(updated, tmp_path, "kb", incremental=True, created_at=DAY_TWO)
    assert model.calls == [["old Heading", "an addition"]]
    assert builder.last_build_stats["reused_vectors"] == 2
    assert builder.last_build_stats["embedded_vectors"] == 2
    assert builder.last_build_stats["entry_count"] == 5
    assert builder.last_build_stats["base_revision"] == first.kb_revision
    assert not builder.last_build_stats["no_change"]
    assert read_previous_revision(tmp_path) == first.kb_revision
    current = tmp_path / "revisions" / second.kb_revision
    with ActiveSnapshot(current) as snapshot:
        assert list(snapshot.iter_documents()) == sorted(updated, key=lambda d: d.id)
        assert snapshot.get_document("b") is None
        assert not snapshot.search_lexical("remove", limit=5)
    clean = SnapshotBuilder(_RecordingHash()).build(
        updated, tmp_path / "clean", "kb", created_at=DAY_TWO
    )
    assert clean.kb_revision == second.kb_revision
    assert clean.checksums == second.checksums
    original = np.load(tmp_path / "revisions" / first.kb_revision / "vectors.npy")
    assembled = np.load(current / "vectors.npy")
    np.testing.assert_array_equal(assembled[1], original[2])
    np.testing.assert_array_equal(assembled[4], original[2])


def test_no_change_is_cross_day_and_never_writes_pointers(tmp_path: Path) -> None:
    model = _RecordingHash()
    builder = SnapshotBuilder(model)
    docs = [_doc("a", "one"), _doc("b", "two")]
    builder.build(docs[:1], tmp_path, "kb", created_at=DAY_ONE)
    published = builder.build(
        docs, tmp_path, "kb", created_at=DAY_ONE, metadata={"languages": ["en", "zh"]}
    )
    pointers = _pointers(tmp_path)
    revisions = list_revisions(tmp_path)
    model.calls.clear()
    result = builder.build(
        reversed(docs),
        tmp_path,
        "kb",
        created_at=DAY_TWO,
        metadata={"languages": ("en", "zh")},
        incremental=True,
    )
    assert result == published
    assert _pointers(tmp_path) == pointers
    assert list_revisions(tmp_path) == revisions
    assert not model.calls
    stats = json.loads(json.dumps(builder.last_build_stats))
    assert stats["no_change"] and stats["reused_vectors"] == 2 and not stats["embedded_vectors"]
    # Full builds retain their original revision date and full embedding semantics.
    fresh = builder.build(
        docs, tmp_path, "kb", created_at=DAY_TWO, metadata={"languages": ["en", "zh"]}
    )
    assert fresh.kb_revision != result.kb_revision
    assert model.calls == [["one", "two"]]
    assert not builder.last_build_stats["incremental"]


def test_metadata_and_l2_refresh_without_embedding_and_staged_retries(tmp_path: Path) -> None:
    model = _RecordingHash()
    builder = SnapshotBuilder(model)
    original = _doc("same", "unmodified")
    first = builder.build([original], tmp_path, "kb")
    pointers = _pointers(tmp_path)
    model.calls.clear()
    changed = replace(original, detail_payload={"trace": "new detail"}, metadata={"part": 2})
    candidate = builder.build([changed], tmp_path, "kb", promote=False, incremental=True)
    assert candidate.kb_revision != first.kb_revision
    assert not builder.last_build_stats["no_change"]
    assert builder.last_build_stats["reused_vectors"] == 1
    assert _pointers(tmp_path) == pointers
    published = builder.build([changed], tmp_path, "kb", incremental=True)
    assert published == candidate
    assert read_current_revision(tmp_path) == published.kb_revision
    with ActiveSnapshot(tmp_path / "revisions" / published.kb_revision) as snapshot:
        assert snapshot.get_document("same") == changed
    third = builder.build([changed], tmp_path, "kb", metadata={"edition": 2}, incremental=True)
    assert third.kb_revision != published.kb_revision and third.metadata["edition"] == 2
    assert not model.calls


@pytest.mark.parametrize(
    ("kb", "name", "dim"),
    [("different", "unit-model", 32), ("kb", "changed-model", 32), ("kb", "unit-model", 16)],
)
def test_incompatible_snapshots_do_not_seed_new_vectors(
    tmp_path: Path, kb: str, name: str, dim: int
) -> None:
    docs = [_doc("q", "unchanged")]
    SnapshotBuilder(_RecordingHash()).build(docs, tmp_path, "kb")
    model = _RecordingHash(dim, name)
    builder = SnapshotBuilder(model)
    result = builder.build(docs, tmp_path, kb, incremental=True)
    assert result.embedding_dim == dim and result.embedding_model == name
    assert builder.last_build_stats["reused_vectors"] == 0
    assert model.calls == [["unchanged"]]


@pytest.mark.parametrize("dimension", [0, 32])
def test_deleting_all_and_repopulating_empty_cache(tmp_path: Path, dimension: int) -> None:
    builder = SnapshotBuilder(_RecordingHash(dimension) if dimension else None)
    docs = [_doc("a", "memo")]
    builder.build(docs, tmp_path, "kb", incremental=True, created_at=DAY_ONE)
    empty = builder.build([], tmp_path, "kb", incremental=True, created_at=DAY_ONE)
    assert empty.entry_count == 0 and empty.embedding_dim == dimension
    assert not builder.last_build_stats["embedded_vectors"]
    assert not builder.last_build_stats["reused_vectors"]
    assert builder.build([], tmp_path, "kb", incremental=True, created_at=DAY_TWO) == empty
    assert builder.last_build_stats["no_change"]
    builder.build(docs, tmp_path, "kb", incremental=True, created_at=DAY_TWO)
    assert builder.last_build_stats["embedded_vectors"] == int(dimension > 0)
    assert builder.last_build_stats["reused_vectors"] == 0


@pytest.mark.parametrize("artifact", ["kb.sqlite", "vectors.npy", "manifest.json", "CURRENT"])
def test_invalid_current_rejected_even_on_no_change(tmp_path: Path, artifact: str) -> None:
    builder = SnapshotBuilder(_RecordingHash())
    docs = [_doc("x", "original")]
    built = builder.build(docs, tmp_path, "kb")
    path = tmp_path / "revisions" / built.kb_revision / artifact
    if artifact == "manifest.json":
        raw = json.loads(path.read_text())
        raw["kb_revision"] = "other"
        path.write_text(json.dumps(raw))
    elif artifact == "CURRENT":
        (tmp_path / "CURRENT").write_text("\n")
    else:
        path.write_bytes(path.read_bytes() + b"changed")
    before = _pointers(tmp_path)
    with pytest.raises(ValueError):
        builder.build(docs, tmp_path, "kb", incremental=True)
    assert _pointers(tmp_path) == before
    assert builder.last_build_stats == {}
    assert list_revisions(tmp_path) == [built.kb_revision]


@pytest.mark.parametrize("bad", [np.zeros((1, 3)), np.full((1, 32), np.nan)])
def test_failed_embedding_leaves_publication_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: np.ndarray
) -> None:
    model = _RecordingHash()
    builder = SnapshotBuilder(model)
    docs = [_doc("x", "one"), _doc("y", "two")]
    builder.build(docs[:1], tmp_path, "kb")
    builder.build(docs, tmp_path, "kb")
    before = _pointers(tmp_path)
    revisions = list_revisions(tmp_path)
    monkeypatch.setattr(model, "embed_documents", lambda _texts: bad)
    with pytest.raises(ValueError):
        builder.build([*docs, _doc("z", "new")], tmp_path, "kb", incremental=True)
    assert not builder.last_build_stats
    assert _pointers(tmp_path) == before and list_revisions(tmp_path) == revisions


def test_mismatched_candidate_manifest_is_never_promoted(tmp_path: Path) -> None:
    builder = SnapshotBuilder(_RecordingHash())
    docs = [_doc("a", "first"), _doc("b", "second")]
    builder.build(docs[:1], tmp_path, "kb", created_at=DAY_ONE)
    candidate = builder.build(docs, tmp_path, "kb", promote=False, created_at=DAY_TWO)
    path = tmp_path / "revisions" / candidate.kb_revision / "manifest.json"
    data = json.loads(path.read_text())
    data["embedding_model"] = "different-model"
    path.write_text(json.dumps(data))
    pointers = _pointers(tmp_path)
    with pytest.raises(ValueError, match="content identity"):
        builder.build(docs, tmp_path, "kb", created_at=DAY_TWO, incremental=True)
    assert _pointers(tmp_path) == pointers and not builder.last_build_stats
