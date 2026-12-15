"""Exercise source composition through the actual offline CLI and read API."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from knowflow_kb.cli import main
from knowflow_kb.core import SnapshotBuilder
from knowflow_kb.ingest import read_documents_jsonl
from knowflow_kb.server import ServerSettings, create_app_from_settings

FIXTURES = Path(__file__).resolve().parents[1] / "eval_fixtures"
GENERIC = "knowflow_kb.ingest:JsonlDocumentSource"


def ingest(manifest: Path, out: Path, *flags: str) -> None:
    assert main(["ingest", "--manifest", str(manifest), "--output", str(out), *flags]) == 0


def test_mixed_sources_are_searchable_and_locatable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "documents.jsonl"
    ingest(
        FIXTURES / "mixed/sources.toml",
        out,
        "--decontaminate-against",
        str(FIXTURES / "heldout_sample.jsonl"),
    )
    report = json.loads(capsys.readouterr().out)
    assert report["written"] == 18
    assert {name: row["written"] for name, row in report["sources"].items()} == {
        "handbooks": 3,
        "tickets": 3,
        "reviews": 3,
        "dialogues": 6,
        "evaluations": 3,
    }
    raw = out.read_text()
    for private in (
        "OMIT_PRIVATE_NOTES",
        "DO_NOT_INDEX",
        "synthetic@example.invalid",
        str(FIXTURES),
    ):
        assert private not in raw
    docs = read_documents_jsonl(out)
    manifest = SnapshotBuilder().build(docs, tmp_path, "mixed")
    app = create_app_from_settings(
        ServerSettings(
            snapshot_root=tmp_path,
            poll_interval=0,
            embedder="none",
            adapters=("knowflow_kb.adapters.dify",),
            api_token="test-key",
        )
    )
    with TestClient(app, headers={"Authorization": "Bearer test-key"}) as client:

        def search(
            query: str = "蓝鹭剧场换票", threshold: float = 0.0, **filters: list[str]
        ) -> list[dict]:
            payload = {
                "knowledge_id": "mixed",
                "query": query,
                "retrieval_setting": {"top_k": 3, "score_threshold": threshold},
            }
            if filters:
                payload["metadata_condition"] = {
                    "logical_operator": "and",
                    "conditions": [
                        {"name": name, "comparison_operator": "in", "value": values}
                        for name, values in filters.items()
                    ],
                }
            result = client.post("/retrieval", json=payload).raise_for_status().json()
            for hit in result["records"]:
                assert hit["metadata"]["revision"] == manifest.kb_revision
                assert threshold <= hit["score"] <= 1
            return result["records"]

        hits = search()
        assert {hit["metadata"]["kind"] for hit in hits} == {"issue", "guide", "review"}
        assert {hit["metadata"]["kind"] for hit in search(kind=["guide"])} == {"guide"}
        assert search(kind=["guide"], domains=["support"]) == []
        assert search(domains=["teaching"])[0]["metadata"]["kind"] == "review"
        assert {
            hit["metadata"]["kind"]
            for hit in search(kind=["guide", "issue", "review"], domains=["teaching", "support"])
        } == {"issue", "review"}
        for hit in hits:
            metadata = hit["metadata"]
            assert "#L" in metadata["source"]
            assert metadata["source"].split("#")[0] in metadata["document_id"]
            if metadata["kind"] == "review":
                assert all(
                    label in hit["content"] for label in ("[before]", "[after]", "[review.reason]")
                )
        originals = {d.id: d.detail_payload["contrastive_trace"] for d in docs}
        for case in map(json.loads, (FIXTURES / "mixed/queries.jsonl").read_text().splitlines()):
            if case["is_negative"]:
                assert search(query=case["query"], threshold=0.55) == []
            else:
                record = search(query=case["query"])[0]
                expected = case["relevant_ids"][0]
                assert record["metadata"]["document_id"] == expected
                assert record["content"] == originals[expected]
                assert "#L" in record["metadata"]["source"]


def test_conflicting_ids_and_late_failures_keep_previous_file(tmp_path: Path) -> None:
    config, output = tmp_path / "local.toml", tmp_path / "out.jsonl"
    config.write_text(
        "".join(
            f'[sources.{name}]\nsource="{GENERIC}"\ninput=["{name}.jsonl"]\n' for name in ("a", "b")
        )
    )
    output.write_text("previous")
    (tmp_path / "a.jsonl").write_text('{"id":"same","title":"first"}')
    with pytest.raises(FileNotFoundError):
        ingest(config, output)
    assert output.read_text() == "previous"
    (tmp_path / "b.jsonl").write_text('{"id":"same","title":"second"}')
    with pytest.raises(ValueError, match="Conflicting document ID"):
        ingest(config, output)
    assert output.read_text() == "previous"


def test_global_decontamination_and_dedup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "inputs.toml"
    config.write_text(
        "".join(
            f'[sources.{name}]\nsource="{GENERIC}"\ninput=["{name}.jsonl"]\n' for name in ("a", "b")
        )
    )
    heldout = "Synthetic reserved validation benchmark item with a sufficiently long prompt."
    (tmp_path / "heldout.jsonl").write_text(json.dumps({"prompt": heldout}))
    (tmp_path / "a.jsonl").write_text(json.dumps({"id": "one", "title": "mail a@example.org"}))
    (tmp_path / "b.jsonl").write_text(
        json.dumps({"id": "two", "title": "mail b@example.org"})
        + "\n"
        + json.dumps({"id": "three", "title": heldout})
    )
    output = tmp_path / "result.jsonl"
    ingest(config, output, "--decontaminate-against", str(tmp_path / "heldout.jsonl"))
    data = json.loads(capsys.readouterr().out)
    assert data["sources"]["b"] == {"read": 2, "written": 0}
    assert data["ingest"]["deduplicated"] == data["ingest"]["blocked_contaminated"] == 1
    assert [d.id for d in read_documents_jsonl(output)] == ["one"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[sources]",
        '[sources.x]\nsource="factory"\ninput=[]',
        '[sources.x]\nsource="factory"\ninput=["a"]\nunsupported=true',
        '[sources.x]\nsource="factory"\ninput=["a"]\noptions={limit=1}',
    ],
)
def test_invalid_manifest_is_rejected(tmp_path: Path, text: str) -> None:
    manifest = tmp_path / "input.toml"
    manifest.write_text(text)
    with pytest.raises(ValueError):
        ingest(manifest, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_single_source_options_cannot_be_silently_ignored(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="manifest"):
        ingest(FIXTURES / "mixed/sources.toml", tmp_path / "out", "--source-opt", "key=value")
    with pytest.raises(ValueError, match="--input"):
        main(["ingest", "--source", GENERIC, "--output", str(tmp_path / "out")])


def test_incremental_manifest_reconciles_the_full_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from knowflow_kb.core import HashingEmbedder

    monkeypatch.setattr("knowflow_kb.cli._create_cli_embedder", lambda _: HashingEmbedder(48))
    manifest = tmp_path / "sources.toml"
    manifest.write_text(
        "".join(f'[sources.{s}]\nsource="{GENERIC}"\ninput=["{s}.jsonl"]\n' for s in ("a", "b"))
    )
    root = tmp_path / "snapshots"
    current = root / "CURRENT"

    def build(*flags: str) -> dict:
        assert (
            main(["build", "--kb-id", "demo", "--output-root", str(root), "--incremental", *flags])
            == 0
        )
        return json.loads(capsys.readouterr().out)

    args = ("--manifest", str(manifest))
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text('{"id":"one","title":"first"}\n{"id":"two","title":"second"}')
    b.write_text('{"id":"three","title":"third"}')
    first = build(*args)
    assert first["promoted"] and first["build"]["embedded_vectors"] == 3
    assert first["sources"]["a"] == {"read": 2, "written": 2}
    same = build(*args)
    assert same["build"]["no_change"] and not same["promoted"]
    assert same["build"]["embedded_vectors"] == 0
    a.write_text('{"id":"two","title":"updated"}')
    before = current.read_bytes()
    draft = build(*args, "--no-promote")
    assert not draft["promoted"] and current.read_bytes() == before
    assert draft["build"]["entry_count"] == 2
    assert draft["build"]["reused_vectors"] == draft["build"]["embedded_vectors"] == 1
    b.unlink()
    with pytest.raises(FileNotFoundError):
        build(*args)
    assert current.read_bytes() == before
    assert build("--input", str(a))["manifest"]["entry_count"] == 1
    with pytest.raises(SystemExit):
        build(*args, "--input", str(a))


def test_heldout_changes_apply_even_with_incremental_reuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = tmp_path / "sources.toml"
    manifest.write_text(f'[sources.test]\nsource="{GENERIC}"\ninput=["item.jsonl"]\n')
    title = "A previously allowed sample with a long enough title to reserve for evaluation."
    (tmp_path / "item.jsonl").write_text(json.dumps({"id": "entry", "title": title}))
    args = [
        "build",
        "--manifest",
        str(manifest),
        "--kb-id",
        "demo",
        "--embedder",
        "none",
        "--output-root",
        str(tmp_path / "snapshots"),
        "--incremental",
    ]

    def retrieve() -> list[dict]:
        app = create_app_from_settings(
            ServerSettings(
                snapshot_root=tmp_path / "snapshots",
                poll_interval=0,
                embedder="none",
                adapters=("knowflow_kb.adapters.dify",),
                api_token="test-key",
            )
        )
        with TestClient(app, headers={"Authorization": "Bearer test-key"}) as client:
            payload = {
                "knowledge_id": "demo",
                "query": title,
                "retrieval_setting": {"top_k": 3, "score_threshold": 0},
            }
            return client.post("/retrieval", json=payload).raise_for_status().json()["records"]

    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["manifest"]["entry_count"] == 1
    assert retrieve()[0]["content"] == title
    heldout = tmp_path / "heldout.jsonl"
    heldout.write_text(json.dumps({"prompt": title}))
    assert main([*args, "--decontaminate-against", str(heldout)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ingest"]["blocked_contaminated"] == 1
    assert data["manifest"]["entry_count"] == 0 and data["promoted"]
    assert retrieve() == []


def test_multiple_manifests_use_independent_paths_and_unique_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = [
        "build",
        "--kb-id",
        "demo",
        "--incremental",
        "--embedder",
        "none",
        "--output-root",
        str(tmp_path / "snapshots"),
    ]
    for group in ("one", "two"):
        folder = tmp_path / group
        folder.mkdir()
        manifest = folder / "sources.toml"
        manifest.write_text(f'[sources.{group}]\nsource="{GENERIC}"\ninput=["item.jsonl"]')
        (folder / "item.jsonl").write_text(json.dumps({"id": group, "title": group}))
        args.extend(["--manifest", str(manifest)])
    assert main(args) == 0
    both = json.loads(capsys.readouterr().out)
    assert set(both["sources"]) == {"one", "two"}
    with pytest.raises(ValueError, match="Duplicate source group"):
        main(args + args[-2:])
    assert main(args[:-2]) == 0
    remaining = json.loads(capsys.readouterr().out)
    assert remaining["build"]["entry_count"] == 1 and remaining["promoted"]
