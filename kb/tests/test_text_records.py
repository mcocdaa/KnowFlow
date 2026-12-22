"""Synthetic coverage for the text and structured export source."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from knowflow_kb.adapters.text_records import create_source
from knowflow_kb.core import SnapshotBuilder
from knowflow_kb.ingest import IngestPipeline
from knowflow_kb.server import ServerSettings, create_app_from_settings


def test_long_text_search_reads_original_middle_and_source_range(tmp_path: Path) -> None:
    path = tmp_path / "private-file.md"
    paragraphs = [
        f"Batch {index}\n" + ("The usual export was rechecked. " * 9) for index in range(7)
    ]
    paragraphs[3] += " Duplicate footnotes mark a misplaced chapter boundary."
    content = "# Book layout\n\n" + "\n\n".join(paragraphs)
    path.write_text(content, encoding="utf-8")
    source = create_source([path], format="text", source_label="handbook")
    docs = list(source.iter_documents())
    assert "".join(doc.detail_payload["contrastive_trace"] for doc in docs) == content
    assert all(len(doc.detail_payload["contrastive_trace"]) <= 480 for doc in docs)
    assert docs[0].detail_payload["contrastive_trace"].endswith("\n\n")
    assert all("private-file" not in json.dumps(doc.to_dict()) for doc in docs)
    SnapshotBuilder().build(docs, tmp_path, "test")
    settings = ServerSettings(
        snapshot_root=tmp_path,
        poll_interval=0,
        embedder="none",
        adapters=("knowflow_kb.adapters.dify",),
        api_token="test-key",
    )
    with TestClient(create_app_from_settings(settings)) as client:
        hit = (
            client.post(
                "/retrieval",
                headers={"Authorization": "Bearer test-key"},
                json={
                    "knowledge_id": "test",
                    "query": "Duplicate footnotes mark a misplaced chapter boundary",
                    "retrieval_setting": {"top_k": 3, "score_threshold": 0.55},
                },
            )
            .raise_for_status()
            .json()["records"][0]
        )
        assert hit["metadata"]["document_id"] == docs[3].id
        assert "Duplicate footnotes" not in docs[3].summary_fields["situation_trigger"]
        assert hit["content"] == docs[3].detail_payload["contrastive_trace"]
        assert hit["content"].strip() == paragraphs[3].strip()
        assert (
            hit["metadata"]["source"] == f"handbook:{docs[3].metadata['source_id']}#L12-L14 part 4"
        )


def test_whole_record_sanitized_before_chunking_and_distinct_sources_survive(
    tmp_path: Path,
) -> None:
    path = tmp_path / "private-file.txt"
    path.write_text("N" * 466 + " API_KEY=private-canary-across-chunks\n" + "Z" * 500)
    a, b = [
        list(create_source([path], format="text", source_label=label).iter_documents())
        for label in ("ops", "research")
    ]
    assert len(a) > 1
    assert "private" not in json.dumps([doc.to_dict() for doc in a])
    assert "<REDACTED_SECRET>" in "".join(doc.detail_payload["contrastive_trace"] for doc in a)
    assert a[0].detail_payload["trap_setup"] != b[0].detail_payload["trap_setup"]
    merged, _ = IngestPipeline().process([*a, *a, *b])
    assert len(merged) == len(a) + len(b)


def test_only_whitelisted_jsonl_values_affect_documents(tmp_path: Path) -> None:
    path = tmp_path / "hidden-tickets.jsonl"
    options = dict(
        format="jsonl",
        source_label="feedback",
        kind="review",
        title_field="issue.title",
        text_fields="issue.body,reply",
        domains="writing,校对",
    )
    obj = {
        "id": "hidden-id",
        "issue": {
            "title": "Notes from author",
            "body": "Review hidden@example.org",
            "path": "/hidden/path",
        },
        "reply": "Check /home/hidden/manuscript\nThen send final draft.",
    }
    path.write_text("\n" + json.dumps(obj))
    (first,) = create_source([path], **options).iter_documents()
    path = tmp_path / "other.jsonl"
    obj["id"] = "other"
    obj["issue"]["path"] = "different"
    path.write_text("\n" + json.dumps(obj))
    (second,) = create_source([path], **options).iter_documents()
    assert first == second
    assert first.kind == "review" and first.facets["domains"] == ("writing", "校对")
    assert first.title == "Notes from author"
    assert first.detail_payload["contrastive_trace"] == (
        "[issue.body] Review <REDACTED_EMAIL>\n\n[reply] Check <LOCAL_PATH>\nThen send final draft."
    )
    assert first.detail_payload["trap_setup"].endswith("#L2-L2 part 1")
    assert "hidden" not in json.dumps(first.to_dict())


@pytest.mark.parametrize(
    "option",
    [
        {"format": "csv"},
        {"source_label": "../etc"},
        {"source_label": "private@example.com"},
        {"kind": "file/name"},
        {"domains": "good,,bad"},
        {"text_fields": ""},
        {"text_fields": "body.*"},
        {"text_fields": "private..value"},
        {"text_fields": "issue"},
        {"text_fields": "id"},
        {"title_field": "userId"},
        {"text_fields": "body,body"},
        {"title_field": "body"},
        {"unrecognized": "x"},
    ],
)
def test_invalid_selection_is_rejected(tmp_path: Path, option: dict[str, str]) -> None:
    path = tmp_path / "sample.jsonl"
    path.write_text('{"body":"public","issue":{"body":"private"}}')
    params = dict(format="jsonl", source_label="review", text_fields="body")
    with pytest.raises(ValueError):
        list(create_source([path], **(params | option)).iter_documents())


@pytest.mark.parametrize(
    "row",
    [
        b"",
        b"\xff",
        b"{",
        b'["private"]',
        b'{"body":42}',
        b'{"body":""}',
        b'{"body":null}',
        b'{"body":"private","body":"other"}',
        b'{"body":["private"]}',
        b'{"other":"private"}',
    ],
)
def test_invalid_rows_never_log_file_or_data(tmp_path: Path, row: bytes) -> None:
    path = tmp_path / "private-file.jsonl"
    path.write_bytes(row)
    src = create_source([path], format="jsonl", source_label="feedback", text_fields="body")
    with pytest.raises(ValueError) as exc:
        list(src.iter_documents())
    assert "private" not in str(exc.value)


def test_long_fields_keep_labels_and_single_field_retains_its_text(tmp_path: Path) -> None:
    path = tmp_path / "revisions.jsonl"
    fields = {"before": "First draft. " * 110, "after": "Final version."}
    path.write_text(json.dumps(fields))
    records = create_source(
        [path], format="jsonl", source_label="edits", text_fields="before,after"
    )
    traces = [doc.detail_payload["contrastive_trace"] for doc in records.iter_documents()]
    assert len(traces) > 2 and all(len(t) <= 480 for t in traces)
    assert all(t.startswith("[before] ") for t in traces[:-1])
    assert "".join(t.removeprefix("[before] ") for t in traces[:-1]) == fields["before"]
    assert traces[-1] == "[after] Final version."
    single = create_source([path], format="jsonl", source_label="edits", text_fields="after")
    assert next(single.iter_documents()).detail_payload["contrastive_trace"] == fields["after"]


def test_multiline_redaction_uses_conservative_line_range(tmp_path: Path) -> None:
    path = tmp_path / "example.txt"
    path.write_text("Header\n-----BEGIN PRIVATE KEY-----\ncanary\n-----END PRIVATE KEY-----\nEnd")
    source = create_source([path], format="text", source_label="notes")
    doc = next(source.iter_documents())
    assert "canary" not in json.dumps(doc.to_dict())
    assert doc.detail_payload["trap_setup"].endswith("#L1-L5 part 1")
