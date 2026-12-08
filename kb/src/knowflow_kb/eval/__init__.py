"""Offline RAG quality, calibration, and concurrency evaluation harness."""

from knowflow_kb.eval.benchmark import (
    DEFAULT_CONCURRENCY,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_SEARCH_ENDPOINT,
    DEFAULT_TOTAL_REQUESTS,
    LoadTestSummary,
    run_concurrent_load_test,
    run_concurrent_load_test_async,
)
from knowflow_kb.eval.metrics import (
    DEFAULT_EVAL_TOP_K,
    DEFAULT_FPR_THRESHOLD,
    DEFAULT_SWEEP_THRESHOLDS,
    EvalCase,
    EvalSummary,
    compute_threshold_sweep,
    load_eval_cases,
    percentile,
    run_offline_eval,
)

__all__ = [
    "DEFAULT_CONCURRENCY",
    "DEFAULT_EVAL_TOP_K",
    "DEFAULT_FPR_THRESHOLD",
    "DEFAULT_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_SEARCH_ENDPOINT",
    "DEFAULT_SWEEP_THRESHOLDS",
    "DEFAULT_TOTAL_REQUESTS",
    "EvalCase",
    "EvalSummary",
    "LoadTestSummary",
    "compute_threshold_sweep",
    "load_eval_cases",
    "percentile",
    "run_concurrent_load_test",
    "run_concurrent_load_test_async",
    "run_offline_eval",
]
