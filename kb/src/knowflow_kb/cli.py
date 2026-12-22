"""Command-line interface for KnowFlow Headless KB."""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import re
import sys
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from knowflow_kb.core.models import Document
from knowflow_kb.core.protocols import DocumentSource
from knowflow_kb.server.auth import resolve_secret
from knowflow_kb.server.config import (
    DEFAULT_EMBEDDER,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_EMBEDDING_THREADS,
    DEFAULT_RERANKER,
    ServerSettings,
)

logger = logging.getLogger(__name__)

DEFAULT_LOG_LEVEL = "info"
DEFAULT_EVAL_FPR_THRESHOLD = 0.55
DEFAULT_LOAD_CONCURRENCY = 32
DEFAULT_LOAD_TOTAL_REQUESTS = 320
DEFAULT_LOAD_ENDPOINT = "/v1/documents/search"
DEFAULT_LOAD_TIMEOUT_SECONDS = 3.0
DEFAULT_SOURCE_FACTORY = "create_source"
DEFAULT_API_TOKEN_ENV = "KNOWFLOW_KB_API_TOKEN"
DEFAULT_EMBEDDING_API_KEY_ENV = "KNOWFLOW_KB_EMBEDDING_API_KEY"
DEFAULT_EMBEDDING_BASE_URL_ENV = "KNOWFLOW_KB_EMBEDDING_BASE_URL"


def _emit_json(payload: dict[str, Any], output_path: Path | None = None) -> None:
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered + "\n", encoding="utf-8")
    sys.stdout.write(rendered + "\n")


def _parse_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_key_value_options(raw_items: Sequence[str]) -> dict[str, str]:
    options: dict[str, str] = {}
    for item in raw_items:
        key, sep, value = item.partition("=")
        cleaned_key = key.strip()
        if not sep or not cleaned_key:
            raise ValueError(f"Invalid --source-opt {item!r}; expected KEY=VALUE")
        options[cleaned_key] = value
    return options


def _load_symbol(spec: str, *, default_attr: str | None = None) -> Any:
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("Module specification must be non-empty")
    module_path, sep, attr_name = cleaned.partition(":")
    resolved_attr = attr_name.strip() if sep else default_attr
    if not resolved_attr:
        raise ValueError(f"Specification {spec!r} must use 'module:callable' format")
    module = importlib.import_module(module_path.strip())
    if not hasattr(module, resolved_attr):
        raise AttributeError(f"Module {module_path.strip()!r} does not define {resolved_attr!r}")
    return getattr(module, resolved_attr)


def _load_document_source(
    spec: str,
    paths: Sequence[Path],
    options: Mapping[str, str],
) -> DocumentSource:
    factory = _load_symbol(spec, default_attr=DEFAULT_SOURCE_FACTORY)
    if not callable(factory):
        raise TypeError(f"Source factory {spec!r} is not callable")
    source = factory(list(paths), **options)
    if not isinstance(source, DocumentSource):
        raise TypeError(f"Source {spec!r} ({type(source).__name__}) is not a DocumentSource")
    return source


def _close_if_supported(obj: Any) -> None:
    close_fn = getattr(obj, "close", None)
    if callable(close_fn):
        close_fn()


def _create_cli_embedder(args: argparse.Namespace) -> Any:
    from knowflow_kb.core import create_embedder

    if args.embedder == "fastembed":
        return create_embedder(
            "fastembed",
            model_name=args.model,
            cache_dir=args.cache_dir,
            local_files_only=args.local_files_only,
            threads=args.embedding_threads,
        )
    if args.embedder == "openai_http":
        resolved_base_url = (
            args.embedding_base_url
            or os.environ.get(DEFAULT_EMBEDDING_BASE_URL_ENV, "").strip()
            or None
        )
        return create_embedder(
            "openai_http",
            base_url=resolved_base_url,
            model=args.model,
            api_key=resolve_secret(args.embedding_api_key_env),
        )
    return create_embedder(args.embedder)


def _build_default_payload(case: Any) -> dict[str, Any]:
    return {
        "query": case.query,
        "profile": case.profile,
        "kinds": list(case.kinds),
        "facets": {key: list(vals) for key, vals in case.facets.items()},
        "top_k": case.top_k,
        "min_score": case.min_score,
    }


def _build_load_payloads(
    cases: Sequence[Any],
    payload_builder_spec: str | None,
) -> list[dict[str, Any]]:
    builder: Callable[[Any], dict[str, Any]]
    if payload_builder_spec:
        loaded = _load_symbol(payload_builder_spec)
        if not callable(loaded):
            raise TypeError(f"Payload builder {payload_builder_spec!r} is not callable")
        builder = loaded
    else:
        builder = _build_default_payload

    if not cases:
        probe = {"query": "probe", "profile": "recall", "top_k": 3, "min_score": 0.0}
        return [builder(probe)] if payload_builder_spec else [probe]
    return [builder(case) for case in cases]


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from knowflow_kb.server import create_app_from_settings

    settings = ServerSettings.from_env()
    fields = (
        "backend",
        "kb_id",
        "snapshot_root",
        "host",
        "port",
        "embedder",
        "embedding_model",
        "embedding_threads",
        "reranker",
        "poll_interval",
    )
    overrides = {name: getattr(args, name) for name in fields if getattr(args, name) is not None}
    if args.adapters is not None:
        overrides["adapters"] = _parse_csv(args.adapters)
    if overrides:
        settings = replace(settings, **overrides)

    app = create_app_from_settings(settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level=args.log_level)
    return 0


def _ingest_sources(args: argparse.Namespace) -> dict[str, DocumentSource]:
    """Load trusted source factories. Resolve manifest inputs relative to the manifest."""
    if args.manifest is None:
        if args.source is None:
            from knowflow_kb.ingest import JsonlDocumentSource

            return {"documents": JsonlDocumentSource(args.input)}
        if not args.input:
            raise ValueError("--input is required with --source")
        options = _parse_key_value_options(args.source_opt)
        return {args.source: _load_document_source(args.source, args.input, options)}

    if args.input or args.source_opt:
        raise ValueError("Specify inputs and options inside --manifest only")
    sources: dict[str, DocumentSource] = {}
    for manifest in args.manifest:
        _load_manifest(manifest, sources)
    return sources


def _load_manifest(manifest: Path, sources: dict[str, DocumentSource]) -> None:
    with manifest.open("rb") as stream:
        data = tomllib.load(stream)
    entries = data.get("sources")
    if set(data) != {"sources"} or not isinstance(entries, dict) or not entries:
        raise ValueError("Expected one or more [sources.NAME] tables")
    for name, entry in entries.items():
        if name in sources:
            raise ValueError(f"Duplicate source group across manifests: {name}")
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
            or not isinstance(entry, dict)
            or set(entry) - {"source", "input", "options"}
        ):
            raise ValueError("Invalid source name, table or option in manifest")
        spec = entry.get("source")
        inputs = entry.get("input")
        options = entry.get("options", {})
        if (
            not isinstance(spec, str)
            or not spec.strip()
            or not isinstance(inputs, list)
            or not inputs
            or not all(isinstance(p, str) and p.strip() for p in inputs)
            or not isinstance(options, dict)
            or not all(isinstance(v, str) for v in options.values())
        ):
            raise ValueError(f"Invalid source, input or options in sources.{name}")
        paths = [manifest.parent / p for p in inputs]
        sources[name] = _load_document_source(spec, paths, options)


def _collect_documents(
    args: argparse.Namespace, embedder: Any
) -> tuple[list[Document], dict[str, Any], dict[str, dict[str, int]]]:
    from knowflow_kb.ingest import (
        ContaminationGuard,
        IngestPipeline,
        TextSanitizer,
        load_heldout_texts,
    )

    sources = _ingest_sources(args)
    counts = {name: {"read": 0, "written": 0} for name in sources}
    owners: dict[str, str] = {}

    def read_sources() -> Iterator[Document]:
        for name, source in sources.items():
            for doc in source.iter_documents():
                owner = owners.setdefault(doc.id, name)
                if owner != name:
                    raise ValueError(f"Conflicting document ID across {owner} and {name}")
                counts[name]["read"] += 1
                yield doc

    sanitizer = None if args.no_sanitize else TextSanitizer()
    guard = None
    if args.decontaminate_against:
        heldout = load_heldout_texts(args.decontaminate_against)
        dense_embedder = embedder if embedder is not None and embedder.dimension > 0 else None
        guard = ContaminationGuard(heldout_texts=heldout, embedder=dense_embedder)
    documents, result = IngestPipeline(sanitizer=sanitizer, contamination_guard=guard).process(
        read_sources()
    )
    for doc in documents:
        counts[owners[doc.id]]["written"] += 1
    return documents, result.to_dict(), counts


def _cmd_ingest(args: argparse.Namespace) -> int:
    from knowflow_kb.ingest import write_documents_jsonl

    use_embedder = bool(args.decontaminate_against) and args.embedder != "none"
    embedder = _create_cli_embedder(args) if use_embedder else None
    try:
        documents, ingest_result, counts = _collect_documents(args, embedder)
        written = write_documents_jsonl(documents, args.output)
    finally:
        _close_if_supported(embedder)

    _emit_json(
        {
            **({"sources": counts} if args.manifest else {"source": args.source}),
            "output": str(args.output),
            "written": written,
            "ingest": ingest_result,
        }
    )
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    from knowflow_kb.core import SnapshotBuilder

    embedder = _create_cli_embedder(args)
    try:
        documents, ingest_result, counts = _collect_documents(args, embedder)
        builder = SnapshotBuilder(embedder=embedder)
        manifest = builder.build(
            documents,
            output_root=args.output_root,
            kb_id=args.kb_id,
            promote=not args.no_promote,
            incremental=args.incremental,
        )
    finally:
        _close_if_supported(embedder)

    _emit_json(
        {
            "manifest": manifest.to_dict(),
            "ingest": ingest_result,
            **({"sources": counts} if args.manifest else {}),
            **({"build": builder.last_build_stats} if args.incremental else {}),
            "promoted": not args.no_promote and not builder.last_build_stats["no_change"],
        }
    )
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    from knowflow_kb.core import (
        ActiveSnapshot,
        HybridRetriever,
        create_reranker,
        read_current_revision,
    )
    from knowflow_kb.eval import load_eval_cases, run_concurrent_load_test, run_offline_eval

    if args.snapshot_root is None and not args.load_test_url:
        raise ValueError("Specify --snapshot-root for offline eval and/or --load-test-url")

    cases = load_eval_cases(args.cases) if args.cases is not None else []
    report: dict[str, Any] = {}

    if args.snapshot_root is not None:
        if not cases:
            raise ValueError("--cases is required for offline evaluation")
        revision = args.revision or read_current_revision(args.snapshot_root)
        if not revision:
            raise ValueError(f"No active revision found under {args.snapshot_root}")

        embedder = _create_cli_embedder(args)
        reranker_kwargs: dict[str, Any] = {
            "cache_dir": args.cache_dir,
            "local_files_only": args.local_files_only,
            "threads": args.embedding_threads,
        }
        if args.reranker_model:
            reranker_kwargs["model_name"] = args.reranker_model
        reranker = (
            create_reranker("fastembed", **reranker_kwargs)
            if args.reranker == "fastembed"
            else create_reranker("none")
        )
        snapshot = ActiveSnapshot(args.snapshot_root / "revisions" / revision)
        try:
            retriever = HybridRetriever(embedder=embedder, reranker=reranker)
            summary, _ = run_offline_eval(
                snapshot, retriever, cases, fpr_threshold=args.fpr_threshold
            )
            report["kb_id"] = snapshot.manifest.kb_id
            report["kb_revision"] = snapshot.manifest.kb_revision
            report["offline"] = summary.to_dict()
        finally:
            snapshot.close()
            _close_if_supported(embedder)
            _close_if_supported(reranker)

    if args.load_test_url:
        load_summary = run_concurrent_load_test(
            args.load_test_url,
            _build_load_payloads(cases, args.payload_builder),
            concurrency=args.concurrency,
            total_requests=args.total_requests,
            endpoint=args.endpoint,
            api_token=resolve_secret(args.api_token_env),
            timeout=args.timeout,
        )
        report["load_test"] = load_summary.to_dict()

    _emit_json(report, output_path=args.output)
    return 0


def _cmd_promote(args: argparse.Namespace) -> int:
    from knowflow_kb.core import promote_revision

    _emit_json(
        {
            "promoted": True,
            "manifest": promote_revision(args.snapshot_root, args.revision).to_dict(),
        }
    )
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    from knowflow_kb.core import (
        list_revisions_by_time,
        promote_revision,
        read_current_revision,
        read_previous_revision,
    )

    current = read_current_revision(args.snapshot_root)
    revisions = list_revisions_by_time(args.snapshot_root)
    target: str | None = args.revision
    if target is None:
        previous = read_previous_revision(args.snapshot_root)
        if previous and previous != current and previous in revisions:
            target = previous
        elif current in revisions:
            idx = revisions.index(current)
            target = revisions[idx - 1] if idx > 0 else None
        else:
            candidates = [rev for rev in revisions if rev != current]
            target = candidates[-1] if candidates else None
    if not target:
        logger.error("No previous revision available to roll back under %s", args.snapshot_root)
        return 1
    manifest = promote_revision(args.snapshot_root, target)
    _emit_json(
        {"previous_revision": current, "active_revision": target, "manifest": manifest.to_dict()}
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    from knowflow_kb.core import (
        list_revisions_by_time,
        read_current_revision,
        read_previous_revision,
    )

    current = read_current_revision(args.snapshot_root)
    previous = read_previous_revision(args.snapshot_root)
    revisions = list_revisions_by_time(args.snapshot_root)
    manifest_data: dict[str, Any] | None = None

    if current:
        manifest_path = args.snapshot_root / "revisions" / current / "manifest.json"
        if manifest_path.is_file():
            try:
                manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to read manifest at %s: %s", manifest_path, exc)

    _emit_json(
        {
            "snapshot_root": str(args.snapshot_root),
            "current_revision": current,
            "previous_revision": previous,
            "revisions": revisions,
            "manifest": manifest_data,
        }
    )
    return 0


def _add_embedding_args(parser: argparse.ArgumentParser, *, default_embedder: str) -> None:
    parser.add_argument("--embedder", type=str, default=default_embedder)
    parser.add_argument("--model", type=str, default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--local-files-only", action="store_true")
    parser.add_argument("--embedding-base-url", type=str, default=None)
    parser.add_argument("--embedding-api-key-env", type=str, default=DEFAULT_EMBEDDING_API_KEY_ENV)
    parser.add_argument("--embedding-threads", type=int, default=DEFAULT_EMBEDDING_THREADS)


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser for ``knowflow-kb``."""
    parser = argparse.ArgumentParser(
        prog="knowflow-kb",
        description="KnowFlow Headless KB CLI for serving, ingesting, building, and evaluating.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="Run the headless KnowFlow KB HTTP server")
    p.add_argument("--backend", type=str, default=None)
    p.add_argument("--kb-id", type=str, default=None)
    p.add_argument("--snapshot-root", type=Path, default=None)
    p.add_argument("--host", type=str, default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--adapters", type=str, default=None)
    p.add_argument("--embedder", type=str, default=None)
    p.add_argument("--embedding-model", type=str, default=None)
    p.add_argument("--embedding-threads", type=int, default=None)
    p.add_argument("--reranker", type=str, default=None)
    p.add_argument("--poll-interval", type=float, default=None)
    p.add_argument("--log-level", type=str, default=DEFAULT_LOG_LEVEL)
    p.set_defaults(handler=_cmd_serve)

    p = sub.add_parser("ingest", help="Ingest from a pluggable DocumentSource into generic JSONL")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--source", type=str)
    source.add_argument(
        "--manifest",
        type=Path,
        action="append",
        help="Trusted TOML with [sources.NAME] tables (repeatable)",
    )
    p.add_argument("--input", type=Path, nargs="+")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--source-opt", action="append", default=[])
    p.add_argument("--decontaminate-against", type=Path, nargs="*", default=[])
    _add_embedding_args(p, default_embedder="none")
    p.add_argument("--no-sanitize", action="store_true")
    p.set_defaults(handler=_cmd_ingest)

    p = sub.add_parser("build", help="Build an immutable snapshot from a complete source set")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--input", type=Path, nargs="+", help="Generic Documents JSONL")
    source.add_argument(
        "--manifest",
        type=Path,
        action="append",
        help="Trusted TOML with [sources.NAME] tables (repeatable)",
    )
    p.add_argument(
        "--incremental",
        action="store_true",
        help="Reuse unchanged index vectors from CURRENT. Omitted records are removed.",
    )
    p.add_argument("--output-root", type=Path, required=True)
    p.add_argument("--kb-id", type=str, required=True)
    _add_embedding_args(p, default_embedder=DEFAULT_EMBEDDER)
    p.add_argument("--decontaminate-against", type=Path, nargs="*", default=[])
    p.add_argument("--no-sanitize", action="store_true")
    p.add_argument("--no-promote", action="store_true")
    p.set_defaults(handler=_cmd_build, source=None, source_opt=[])

    p = sub.add_parser("eval", help="Run offline RAG eval and optional HTTP load test")
    p.add_argument("--snapshot-root", type=Path, default=None)
    p.add_argument("--revision", type=str, default=None)
    p.add_argument("--cases", type=Path, default=None)
    _add_embedding_args(p, default_embedder=DEFAULT_EMBEDDER)
    p.add_argument("--reranker", type=str, default=DEFAULT_RERANKER)
    p.add_argument("--reranker-model", type=str, default=None)
    p.add_argument("--fpr-threshold", type=float, default=DEFAULT_EVAL_FPR_THRESHOLD)
    p.add_argument("--output", type=Path, default=None)
    p.add_argument("--load-test-url", type=str, default=None)
    p.add_argument("--concurrency", type=int, default=DEFAULT_LOAD_CONCURRENCY)
    p.add_argument("--total-requests", type=int, default=DEFAULT_LOAD_TOTAL_REQUESTS)
    p.add_argument("--endpoint", type=str, default=DEFAULT_LOAD_ENDPOINT)
    p.add_argument("--payload-builder", type=str, default=None)
    p.add_argument("--api-token-env", type=str, default=DEFAULT_API_TOKEN_ENV)
    p.add_argument("--timeout", type=float, default=DEFAULT_LOAD_TIMEOUT_SECONDS)
    p.set_defaults(handler=_cmd_eval)

    p = sub.add_parser("promote", help="Atomically promote a snapshot revision")
    p.add_argument("--snapshot-root", type=Path, required=True)
    p.add_argument("--revision", type=str, required=True)
    p.set_defaults(handler=_cmd_promote)

    p = sub.add_parser("rollback", help="Roll back CURRENT to a previous revision")
    p.add_argument("--snapshot-root", type=Path, required=True)
    p.add_argument("--revision", type=str, default=None)
    p.set_defaults(handler=_cmd_rollback)

    p = sub.add_parser("status", help="Inspect active and available revisions")
    p.add_argument("--snapshot-root", type=Path, required=True)
    p.set_defaults(handler=_cmd_status)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``knowflow-kb``."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
