"""Machine-enforced architectural decoupling and packaging boundary tests.

Guards the layered dependency DAG ("饮水机理论"), consumer-domain hygiene across
all non-adapter modules (including top-level cli.py and __init__.py), headless
Dockerfile isolation, and consumer-agnostic Kubernetes manifest invariants.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest
import yaml

KB_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = KB_ROOT.parent
PACKAGE_ROOT = KB_ROOT / "src" / "knowflow_kb"
DOCKERFILE_PATH = KB_ROOT / "Dockerfile"
K8S_ROOT = REPO_ROOT / "deploy" / "k8s" / "knowflow-kb"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"

INTERNAL_LAYERS = frozenset({"core", "ingest", "eval", "server", "adapters"})
LEGACY_FORBIDDEN_IMPORTS = frozenset({"pymongo", "bson", "motor", "backend"})
TOP_LEVEL_FORBIDDEN_IMPORTS = frozenset({"adapters", "pymongo", "bson", "motor", "backend"})

LAYER_FORBIDDEN_IMPORTS: dict[str, frozenset[str]] = {
    "core": frozenset(
        {
            "server",
            "adapters",
            "ingest",
            "eval",
            "fastapi",
            "starlette",
            "pydantic",
            "pymongo",
            "bson",
            "motor",
            "backend",
        }
    ),
    "ingest": frozenset(
        {
            "server",
            "adapters",
            "fastapi",
            "starlette",
            "pymongo",
            "bson",
            "backend",
        }
    ),
    "eval": frozenset(
        {
            "server",
            "adapters",
            "fastapi",
            "starlette",
            "pymongo",
            "bson",
            "backend",
        }
    ),
    "server": frozenset(
        {
            "adapters",
            "pymongo",
            "bson",
            "backend",
        }
    ),
    "adapters": frozenset(
        {
            "pymongo",
            "bson",
            "backend",
        }
    ),
}

CONSUMER_HYGIENE_SCOPES: tuple[str, ...] = ("top_level", "core", "server", "ingest", "eval")

FORBIDDEN_CONSUMER_TERMS: tuple[str, ...] = (
    "005-train",
    "trainflow",
    "noema",
    "sft_teacher",
    "opd_teacher",
    "grpo_judge",
    "pref_teacher",
    "codex_walkthrough",
    "situation_trigger",
    "decision_boundary",
    "core_shift",
    "trap_setup",
    "contrastive_trace",
    "role_notes",
    "pymongo",
    "mongodb",
    "/retrieval",
    "layer1_cue",
    "layer2_context",
    "codex_jsonl",
    "dify",
    "retrieval_setting",
    "metadata_condition",
    "knowledge_id",
    "director",
    "ingest-codex",
    "ingest_codex",
)

# Terms that require token-boundary matching to avoid false positives on
# unrelated English words (e.g. "directory" must not trigger "director").
_BOUNDARY_MATCH_TERMS = frozenset({"director", "dify"})
_FORBIDDEN_TERM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        term,
        re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", re.IGNORECASE)
        if term in _BOUNDARY_MATCH_TERMS
        else re.compile(re.escape(term), re.IGNORECASE),
    )
    for term in FORBIDDEN_CONSUMER_TERMS
)

DOCKERFILE_FORBIDDEN_TERMS: tuple[str, ...] = (
    "frontend",
    "node",
    "npm",
    "nginx",
    "pymongo",
)

REQUIRED_IN_CLUSTER_EGRESS_PORTS = frozenset({80, 443, 3000, 8000, 8080})


def _iter_layer_py_files(layer: str) -> list[Path]:
    layer_dir = PACKAGE_ROOT / layer
    assert layer_dir.is_dir(), f"Expected layer directory to exist: {layer_dir}"
    return sorted(layer_dir.rglob("*.py"))


def _iter_top_level_py_files() -> list[Path]:
    return sorted(path for path in PACKAGE_ROOT.glob("*.py") if path.is_file())


def _iter_scope_py_files(scope: str) -> list[Path]:
    if scope == "top_level":
        return _iter_top_level_py_files()
    return _iter_layer_py_files(scope)


def _package_parts_for_file(py_file: Path) -> list[str]:
    rel = py_file.relative_to(PACKAGE_ROOT.parent)
    return list(rel.with_suffix("").parts[:-1])


def _resolve_relative_module(py_file: Path, level: int, module: str | None) -> str:
    pkg_parts = _package_parts_for_file(py_file)
    up = level - 1
    if up > len(pkg_parts):
        base_parts: list[str] = []
    elif up > 0:
        base_parts = pkg_parts[:-up]
    else:
        base_parts = list(pkg_parts)
    if module:
        base_parts.extend(module.split("."))
    return ".".join(base_parts)


def _extract_imports_from_source(source: str, py_file: Path) -> list[tuple[int, str]]:
    """Extract all static and constant-string dynamic imports from Python source."""
    tree = ast.parse(source, filename=str(py_file))
    found: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = _resolve_relative_module(py_file, node.level, node.module)
            else:
                base = node.module or ""
            if base:
                found.append((node.lineno, base))
            for alias in node.names:
                if alias.name == "*":
                    continue
                target = f"{base}.{alias.name}" if base else alias.name
                found.append((node.lineno, target))
        elif isinstance(node, ast.Call):
            func_name: str | None = None
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in {"import_module", "__import__"} and node.args:
                first_arg = node.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                    target = first_arg.value
                    if target.startswith("."):
                        pkg_val: str | None = None
                        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                            if isinstance(node.args[1].value, str):
                                pkg_val = node.args[1].value
                        for kw in node.keywords:
                            if kw.arg == "package" and isinstance(kw.value, ast.Constant):
                                if isinstance(kw.value.value, str):
                                    pkg_val = kw.value.value
                        if pkg_val:
                            target = f"{pkg_val}.{target.lstrip('.')}"
                    found.append((node.lineno, target))

    return found


def _extract_imports(py_file: Path) -> list[tuple[int, str]]:
    return _extract_imports_from_source(py_file.read_text(encoding="utf-8"), py_file)


def _matches_forbidden_import(import_target: str, forbidden: Iterable[str]) -> str | None:
    for banned in forbidden:
        candidates = (banned, f"knowflow_kb.{banned}") if banned in INTERNAL_LAYERS else (banned,)
        for prefix in candidates:
            if import_target == prefix or import_target.startswith(f"{prefix}."):
                return banned
    return None


def _find_consumer_term_violations(source: str, label: str) -> list[str]:
    violations: list[str] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        for term, pattern in _FORBIDDEN_TERM_PATTERNS:
            if pattern.search(line):
                violations.append(
                    f"{label}:{lineno} contains forbidden term '{term}': {line.strip()}"
                )
    return violations


def _render_kustomize_or_load_yaml(kustomize_dir: Path) -> list[dict[str, Any]]:
    """Render a kustomize directory offline with kubectl, or fall back to direct YAML."""
    kubectl = shutil.which("kubectl")
    if kubectl is not None:
        proc = subprocess.run(
            [kubectl, "kustomize", str(kustomize_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"kubectl kustomize failed for {kustomize_dir}:\n{proc.stderr}"
        return [doc for doc in yaml.safe_load_all(proc.stdout) if isinstance(doc, dict)]

    # Fallback when kubectl is absent in a minimal test environment: parse YAML resources.
    docs: list[dict[str, Any]] = []
    for yaml_path in sorted(kustomize_dir.glob("*.yaml")):
        if yaml_path.name == "kustomization.yaml":
            continue
        loaded = yaml.safe_load_all(yaml_path.read_text(encoding="utf-8"))
        docs.extend(doc for doc in loaded if isinstance(doc, dict))
    return docs


def _by_kind(docs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for doc in docs:
        kind = str(doc.get("kind", ""))
        grouped.setdefault(kind, []).append(doc)
    return grouped


def _egress_ports(rule: dict[str, Any]) -> set[int]:
    return {int(p["port"]) for p in rule.get("ports", []) if "port" in p}


def test_ast_import_guard_catches_evasion_patterns() -> None:
    """Self-test the AST import boundary scanner against relative & dynamic import patterns."""
    fake_server_file = PACKAGE_ROOT / "server" / "fake_probe.py"
    samples = [
        ("from ..adapters import dify\n", "adapters"),
        ("from knowflow_kb import adapters\n", "adapters"),
        (
            "import importlib\nimportlib.import_module('knowflow_kb.adapters.dify')\n",
            "adapters",
        ),
        (
            "import importlib\nimportlib.import_module('.adapters', package='knowflow_kb')\n",
            "adapters",
        ),
        ("from backend.api import errors\n", "backend"),
    ]
    for source, expected_ban in samples:
        extracted = _extract_imports_from_source(source, fake_server_file)
        matches = [
            _matches_forbidden_import(target, LAYER_FORBIDDEN_IMPORTS["server"])
            for _, target in extracted
        ]
        assert expected_ban in matches, f"Guard failed to catch {expected_ban} in: {source!r}"


def test_consumer_term_guard_matches_tokens_precisely() -> None:
    """Self-test the terminology scanner catches adapter/consumer terms without false positives."""
    assert not _find_consumer_term_violations("snapshot_directory = Path('/tmp')\n", "ok.py")
    assert _find_consumer_term_violations("role = 'director'\n", "bad1.py")
    assert _find_consumer_term_violations("endpoint = '/retrieval'\n", "bad2.py")
    assert _find_consumer_term_violations("cmd = 'ingest-codex'\n", "bad3.py")
    assert _find_consumer_term_violations("mod = 'knowflow_kb.adapters.dify'\n", "bad4.py")


@pytest.mark.parametrize("layer", sorted(LAYER_FORBIDDEN_IMPORTS))
def test_layer_import_boundaries(layer: str) -> None:
    """Enforce the strict inner-to-outer import DAG across all knowflow_kb layers."""
    py_files = _iter_layer_py_files(layer)
    assert py_files, f"No Python files found in layer {layer}"
    forbidden = LAYER_FORBIDDEN_IMPORTS[layer]
    violations: list[str] = []

    for py_file in py_files:
        for lineno, target in _extract_imports(py_file):
            matched = _matches_forbidden_import(target, forbidden)
            if matched is not None:
                rel_path = py_file.relative_to(REPO_ROOT)
                violations.append(
                    f"{rel_path}:{lineno} imports '{target}' (forbidden in {layer}/: '{matched}')"
                )

    assert not violations, "Architecture import boundary violations:\n" + "\n".join(violations)


def test_top_level_modules_never_import_adapters_or_legacy() -> None:
    """Top-level modules (cli.py, __init__.py) must load adapters dynamically, never statically."""
    py_files = _iter_top_level_py_files()
    assert py_files, f"No top-level Python files found in {PACKAGE_ROOT}"
    violations: list[str] = []

    for py_file in py_files:
        for lineno, target in _extract_imports(py_file):
            matched = _matches_forbidden_import(target, TOP_LEVEL_FORBIDDEN_IMPORTS)
            if matched is not None:
                rel_path = py_file.relative_to(REPO_ROOT)
                violations.append(
                    f"{rel_path}:{lineno} imports '{target}' (forbidden in top-level: '{matched}')"
                )

    assert not violations, "Top-level import boundary violations:\n" + "\n".join(violations)


def test_entire_kb_package_never_imports_legacy_stack() -> None:
    """No Python module anywhere under knowflow_kb/ may import MongoDB or legacy backend."""
    py_files = sorted(PACKAGE_ROOT.rglob("*.py"))
    assert py_files, f"No Python files found under {PACKAGE_ROOT}"
    violations: list[str] = []

    for py_file in py_files:
        for lineno, target in _extract_imports(py_file):
            matched = _matches_forbidden_import(target, LEGACY_FORBIDDEN_IMPORTS)
            if matched is not None:
                rel_path = py_file.relative_to(REPO_ROOT)
                violations.append(f"{rel_path}:{lineno} imports forbidden legacy '{target}'")

    assert not violations, "Legacy stack import violations:\n" + "\n".join(violations)


@pytest.mark.parametrize("scope", CONSUMER_HYGIENE_SCOPES)
def test_no_consumer_domain_leakage(scope: str) -> None:
    """Ensure all non-adapter files (incl. cli.py) have zero consumer or adapter leakage."""
    py_files = _iter_scope_py_files(scope)
    assert py_files, f"No Python files found in scope {scope}"
    violations: list[str] = []

    for py_file in py_files:
        rel_path = str(py_file.relative_to(REPO_ROOT))
        source = py_file.read_text(encoding="utf-8")
        ast.parse(source, filename=str(py_file))
        violations.extend(_find_consumer_term_violations(source, rel_path))

    assert not violations, "Consumer-domain leakage detected:\n" + "\n".join(violations)


def test_dockerfile_is_headless_and_isolated() -> None:
    """Verify kb/Dockerfile is headless, non-root UID 10001, and uses dynamic port healthcheck."""
    assert DOCKERFILE_PATH.is_file(), f"Missing {DOCKERFILE_PATH}"
    content = DOCKERFILE_PATH.read_text(encoding="utf-8")
    lowered = content.lower()

    violations = [term for term in DOCKERFILE_FORBIDDEN_TERMS if term in lowered]
    assert not violations, f"kb/Dockerfile contains forbidden references: {violations}"

    assert "python:3.12-slim" in content
    assert "10001" in content
    assert "EXPOSE 8080" in content
    assert "HEALTHCHECK" in content
    assert "/healthz" in content
    assert "KNOWFLOW_KB_PORT" in content
    assert "127.0.0.1:8080/healthz" not in content, (
        "HEALTHCHECK must read KNOWFLOW_KB_PORT dynamically instead of hardcoding 8080"
    )
    assert 'ENTRYPOINT ["knowflow-kb", "serve"]' in content
    assert "FASTEMBED_CACHE_PATH" in content
    assert "HF_HOME" in content
    assert "KNOWFLOW_KB_SNAPSHOT_ROOT" in content
    assert (KB_ROOT / ".dockerignore").is_file()


def test_k8s_base_manifests_valid_hardened_and_consumer_agnostic() -> None:
    """Verify deploy/k8s/knowflow-kb/base is HA, hardened, and 100% consumer-agnostic."""
    base_dir = K8S_ROOT / "base"
    assert base_dir.is_dir(), f"Missing {base_dir}"
    docs = _render_kustomize_or_load_yaml(base_dir)
    grouped = _by_kind(docs)

    assert "Namespace" in grouped
    assert grouped["Namespace"][0]["metadata"]["name"] == "knowflow"

    assert "ConfigMap" in grouped
    cm_data = grouped["ConfigMap"][0]["data"]
    assert cm_data["KNOWFLOW_KB_HOST"] == "0.0.0.0"
    assert str(cm_data["KNOWFLOW_KB_PORT"]) == "8080"
    assert cm_data["KNOWFLOW_KB_SNAPSHOT_ROOT"] == "/data/kb/snapshots"
    assert cm_data["KNOWFLOW_KB_EMBEDDER"] == "fastembed"
    assert str(cm_data["KNOWFLOW_KB_EMBEDDING_THREADS"]) == "2"
    assert cm_data["KNOWFLOW_KB_ADAPTERS"] == "", "Base ConfigMap must not bind consumer adapters"

    assert "Service" in grouped
    svc_names = [svc["metadata"]["name"] for svc in grouped["Service"]]
    assert svc_names == ["knowflow-kb"], (
        f"Base must expose canonical Service/knowflow-kb only, got {svc_names}"
    )
    svc = grouped["Service"][0]
    assert svc["metadata"]["namespace"] == "knowflow"
    assert svc["spec"]["type"] == "ClusterIP"
    assert svc["spec"]["ports"][0]["port"] == 8080

    assert "PodDisruptionBudget" in grouped
    pdb = grouped["PodDisruptionBudget"][0]
    assert pdb["spec"]["minAvailable"] >= 1

    assert "NetworkPolicy" in grouped
    netpol = grouped["NetworkPolicy"][0]
    egress_rules = netpol["spec"]["egress"]
    assert any(53 in _egress_ports(rule) for rule in egress_rules)
    assert any(
        rule.get("to") == [{"namespaceSelector": {}}]
        and REQUIRED_IN_CLUSTER_EGRESS_PORTS.issubset(_egress_ports(rule))
        for rule in egress_rules
    )

    assert "Deployment" in grouped
    deploy = grouped["Deployment"][0]
    assert deploy["spec"]["replicas"] >= 2
    assert deploy["spec"]["strategy"]["type"] == "RollingUpdate"
    assert deploy["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0

    pod_spec = deploy["spec"]["template"]["spec"]
    pod_sec = pod_spec["securityContext"]
    assert pod_sec["runAsNonRoot"] is True
    assert pod_sec["runAsUser"] == 10001
    assert pod_sec["runAsGroup"] == 10001
    assert pod_sec["fsGroup"] == 10001
    assert pod_spec["terminationGracePeriodSeconds"] >= 30
    assert "podAntiAffinity" in pod_spec["affinity"]

    container = pod_spec["containers"][0]
    c_sec = container["securityContext"]
    assert c_sec["readOnlyRootFilesystem"] is True
    assert c_sec["allowPrivilegeEscalation"] is False
    assert "ALL" in c_sec["capabilities"]["drop"]
    assert "requests" in container["resources"]
    assert "limits" in container["resources"]

    assert container["startupProbe"]["httpGet"]["path"] == "/healthz"
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert "preStop" in container["lifecycle"]


def test_k8s_overlays_render_and_configure_storage_and_adapters() -> None:
    """Verify bw-juicefs-rox and s3-pull overlays bind dify, knowflow-rag, and storage."""
    bw_dir = K8S_ROOT / "overlays" / "bw-juicefs-rox"
    s3_dir = K8S_ROOT / "overlays" / "s3-pull"
    assert (K8S_ROOT / "README.md").is_file()
    assert (bw_dir / "pvc-example.yaml").is_file()
    assert (s3_dir / "secret-example.yaml").is_file()

    # Validate example YAML templates parse cleanly.
    pvc_docs = [
        d
        for d in yaml.safe_load_all((bw_dir / "pvc-example.yaml").read_text(encoding="utf-8"))
        if isinstance(d, dict)
    ]
    assert len(pvc_docs) >= 2
    secret_docs = [
        d
        for d in yaml.safe_load_all((s3_dir / "secret-example.yaml").read_text(encoding="utf-8"))
        if isinstance(d, dict)
    ]
    secret_names = {d["metadata"]["name"] for d in secret_docs if d.get("kind") == "Secret"}
    assert {"knowflow-kb-secrets", "knowflow-kb-s3-secrets"}.issubset(secret_names)

    for overlay_dir in (bw_dir, s3_dir):
        cm = yaml.safe_load((overlay_dir / "configmap-patch.yaml").read_text())["data"]
        assert cm["KNOWFLOW_KB_ADAPTERS"] == "knowflow_kb.adapters.dify"
        assert cm["KNOWFLOW_KB_API_TOKEN_FILE"] == "/run/secrets/knowflow/api-token"
        patch = yaml.safe_load((overlay_dir / "deployment-patch.yaml").read_text())
        spec = patch["spec"]["template"]["spec"]
        mounts = {m["name"]: m for m in spec["containers"][0]["volumeMounts"]}
        assert mounts["knowflow-api-token"]["mountPath"] == "/run/secrets/knowflow"
        assert mounts["knowflow-api-token"]["readOnly"] is True
        secret = next(v for v in spec["volumes"] if v["name"] == "knowflow-api-token")["secret"]
        assert secret["secretName"] == "knowflow-kb-secrets"
        assert secret["items"] == [{"key": "api-token", "path": "api-token"}]
        assert not secret.get("optional", False)

    if shutil.which("kubectl") is None:
        for overlay_dir in (bw_dir, s3_dir):
            for yaml_file in overlay_dir.glob("*.yaml"):
                list(yaml.safe_load_all(yaml_file.read_text(encoding="utf-8")))
        return

    # 1. Verify bw-juicefs-rox overlay
    bw_grouped = _by_kind(_render_kustomize_or_load_yaml(bw_dir))
    bw_cm = bw_grouped["ConfigMap"][0]["data"]
    assert bw_cm["KNOWFLOW_KB_ADAPTERS"] == "knowflow_kb.adapters.dify"
    assert bw_cm["KNOWFLOW_KB_API_TOKEN_FILE"] == "/run/secrets/knowflow/api-token"
    assert bw_cm["KNOWFLOW_KB_LOCAL_FILES_ONLY"] == "true"
    assert bw_cm["KNOWFLOW_KB_EMBEDDING_CACHE_DIR"] == "/data/kb/models"

    bw_svc_names = {svc["metadata"]["name"] for svc in bw_grouped["Service"]}
    assert "knowflow-rag" in bw_svc_names

    bw_egress = bw_grouped["NetworkPolicy"][0]["spec"]["egress"]
    assert any(
        rule.get("to")
        == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "seaweedfs"}}}]
        and 8333 in _egress_ports(rule)
        for rule in bw_egress
    )
    # Air-gapped overlay must have no unrestricted 0.0.0.0/0 non-DNS egress.
    assert all("to" in rule or _egress_ports(rule) == {53} for rule in bw_egress)

    bw_pod_spec = bw_grouped["Deployment"][0]["spec"]["template"]["spec"]
    pull_secrets = [s["name"] for s in bw_pod_spec.get("imagePullSecrets", [])]
    assert "harbor-credentials" in pull_secrets

    bw_container = bw_pod_spec["containers"][0]
    assert bw_container["image"].startswith("harbor.bw.local/platform/knowflow-kb:")
    mounts_by_path = {m["mountPath"]: m for m in bw_container["volumeMounts"]}
    assert mounts_by_path["/data/kb/snapshots"]["readOnly"] is True
    assert mounts_by_path["/data/kb/models"]["readOnly"] is True

    vols_by_name = {v["name"]: v for v in bw_pod_spec["volumes"]}
    assert "secret" in vols_by_name["knowflow-api-token"]
    assert "persistentVolumeClaim" in vols_by_name["kb-snapshots"]
    assert "emptyDir" not in vols_by_name["kb-snapshots"]
    assert vols_by_name["kb-snapshots"]["persistentVolumeClaim"]["readOnly"] is True
    assert vols_by_name["kb-models"]["persistentVolumeClaim"]["readOnly"] is True

    # 2. Verify s3-pull overlay
    s3_grouped = _by_kind(_render_kustomize_or_load_yaml(s3_dir))
    s3_cm = s3_grouped["ConfigMap"][0]["data"]
    assert s3_cm["KNOWFLOW_KB_ADAPTERS"] == "knowflow_kb.adapters.dify"
    assert str(s3_cm["KNOWFLOW_KB_MAX_CACHED_REVISIONS"]) == "2"
    assert s3_cm["KNOWFLOW_KB_S3_ENDPOINT"] == (
        "http://seaweedfs-s3.seaweedfs.svc.cluster.local:8333"
    )
    assert s3_cm["KNOWFLOW_KB_S3_BUCKET"] == "datasets"
    assert s3_cm["KNOWFLOW_KB_S3_PREFIX"] == "knowflow-kb"
    assert s3_cm["KNOWFLOW_KB_API_TOKEN_FILE"] == "/run/secrets/knowflow/api-token"
    assert s3_cm["KNOWFLOW_KB_S3_ACCESS_KEY_FILE"] == "/run/secrets/knowflow-s3/access-key"
    assert s3_cm["KNOWFLOW_KB_S3_SECRET_KEY_FILE"] == "/run/secrets/knowflow-s3/secret-key"
    assert s3_cm["HF_ENDPOINT"] == "https://hf-mirror.com"

    s3_svc_names = {svc["metadata"]["name"] for svc in s3_grouped["Service"]}
    assert "knowflow-rag" in s3_svc_names

    s3_egress = s3_grouped["NetworkPolicy"][0]["spec"]["egress"]
    assert any(
        rule.get("to")
        == [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "seaweedfs"}}}]
        and 8333 in _egress_ports(rule)
        for rule in s3_egress
    )

    s3_pod_spec = s3_grouped["Deployment"][0]["spec"]["template"]["spec"]
    s3_vols = {v["name"]: v for v in s3_pod_spec["volumes"]}
    assert "emptyDir" in s3_vols["kb-snapshots"]
    assert "secret" in s3_vols["knowflow-api-token"]
    assert "secret" in s3_vols["knowflow-s3-credentials"]


def test_ci_workflow_has_independent_kb_job() -> None:
    """Verify .github/workflows/ci.yml adds an independent kb job without removing legacy jobs."""
    assert CI_WORKFLOW_PATH.is_file()
    ci = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    jobs = ci["jobs"]
    for existing in ("backend", "frontend", "e2e", "compose", "docker"):
        assert existing in jobs, f"Existing CI job '{existing}' must remain intact"

    assert "kb" in jobs
    kb_steps = jobs["kb"]["steps"]
    commands = "\n".join(step.get("run", "") for step in kb_steps)
    assert "ruff check kb/" in commands
    assert "ruff format --check kb/" in commands
    assert "pytest kb/tests" in commands
