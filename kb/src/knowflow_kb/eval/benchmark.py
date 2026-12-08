"""Concurrent HTTP latency and throughput load-testing harness."""

from __future__ import annotations

import asyncio
import concurrent.futures
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from knowflow_kb.eval.metrics import MS_PER_SECOND, percentile

DEFAULT_CONCURRENCY = 32
DEFAULT_TOTAL_REQUESTS = 320
DEFAULT_SEARCH_ENDPOINT = "/v1/documents/search"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 3.0
HTTP_ERROR_STATUS_MIN = 400
MIN_CONNECTION_POOL_SIZE = 64
MIN_KEEPALIVE_POOL_SIZE = 32


@dataclass(frozen=True, slots=True)
class LoadTestSummary:
    """Aggregate throughput, error counts, and latency percentiles from a load test."""

    concurrency: int
    total_requests: int
    qps: float
    error_count: int
    timeout_count: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    by_profile: dict[str, dict[str, float]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize load test summary to a JSON-compatible dictionary."""
        return {
            "concurrency": int(self.concurrency),
            "total_requests": int(self.total_requests),
            "qps": float(self.qps),
            "error_count": int(self.error_count),
            "timeout_count": int(self.timeout_count),
            "p50_ms": float(self.p50_ms),
            "p95_ms": float(self.p95_ms),
            "p99_ms": float(self.p99_ms),
            "by_profile": {label: dict(stats) for label, stats in self.by_profile.items()},
        }


def _profile_label(payload: dict[str, Any]) -> str:
    """Resolve the reporting bucket label from a request payload."""
    for key in ("profile", "mode"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "default"


async def run_concurrent_load_test_async(
    base_url: str,
    requests_payloads: Sequence[dict[str, Any]],
    *,
    concurrency: int = DEFAULT_CONCURRENCY,
    total_requests: int = DEFAULT_TOTAL_REQUESTS,
    endpoint: str = DEFAULT_SEARCH_ENDPOINT,
    api_token: str | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LoadTestSummary:
    """Execute a concurrent HTTP POST load test using ``httpx.AsyncClient``.

    Args:
        base_url: Service base URL (e.g. ``http://127.0.0.1:8080``).
        requests_payloads: Non-empty sequence of JSON request bodies cycled round-robin.
        concurrency: Number of concurrent async worker coroutines.
        total_requests: Total number of HTTP POST requests to issue.
        endpoint: Target relative endpoint path.
        api_token: Optional Bearer token sent via ``Authorization`` header.
        timeout: Per-request timeout in seconds.
        transport: Optional custom ``httpx.AsyncBaseTransport`` for in-process testing.

    Returns:
        Aggregated :class:`LoadTestSummary`.
    """
    if concurrency < 1:
        raise ValueError(f"concurrency must be >= 1, got {concurrency}")
    if total_requests < 1:
        raise ValueError(f"total_requests must be >= 1, got {total_requests}")
    if not requests_payloads:
        raise ValueError("requests_payloads must be non-empty")

    payload_list = list(requests_payloads)
    payload_count = len(payload_list)

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_token:
        headers["Authorization"] = f"Bearer {api_token}"

    limits = httpx.Limits(
        max_connections=max(concurrency * 2, MIN_CONNECTION_POOL_SIZE),
        max_keepalive_connections=max(concurrency, MIN_KEEPALIVE_POOL_SIZE),
    )

    latencies_ms: list[float] = []
    profile_latencies: dict[str, list[float]] = defaultdict(list)
    profile_errors: dict[str, int] = defaultdict(int)
    profile_timeouts: dict[str, int] = defaultdict(int)
    error_count = 0
    timeout_count = 0
    next_index = 0

    async def _worker(client: httpx.AsyncClient) -> None:
        nonlocal next_index, error_count, timeout_count
        while True:
            idx = next_index
            if idx >= total_requests:
                return
            next_index += 1

            payload = payload_list[idx % payload_count]
            profile_key = _profile_label(payload)
            req_start = time.perf_counter()
            try:
                response = await client.post(endpoint, json=payload)
                if response.status_code >= HTTP_ERROR_STATUS_MIN:
                    error_count += 1
                    profile_errors[profile_key] += 1
            except httpx.TimeoutException:
                timeout_count += 1
                error_count += 1
                profile_timeouts[profile_key] += 1
                profile_errors[profile_key] += 1
            except httpx.HTTPError:
                error_count += 1
                profile_errors[profile_key] += 1
            finally:
                elapsed_ms = (time.perf_counter() - req_start) * MS_PER_SECOND
                latencies_ms.append(elapsed_ms)
                profile_latencies[profile_key].append(elapsed_ms)

    client_kwargs: dict[str, Any] = {
        "base_url": base_url.rstrip("/"),
        "headers": headers,
        "timeout": httpx.Timeout(timeout),
        "limits": limits,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    worker_count = min(concurrency, total_requests)
    wall_start = time.perf_counter()
    async with httpx.AsyncClient(**client_kwargs) as client:
        await asyncio.gather(*(_worker(client) for _ in range(worker_count)))
    wall_elapsed_s = max(time.perf_counter() - wall_start, 1e-9)

    by_profile: dict[str, dict[str, float]] = {}
    for profile_key in sorted(profile_latencies):
        samples = profile_latencies[profile_key]
        by_profile[profile_key] = {
            "count": float(len(samples)),
            "error_count": float(profile_errors[profile_key]),
            "timeout_count": float(profile_timeouts[profile_key]),
            "p50_ms": round(percentile(samples, 50.0), 4),
            "p95_ms": round(percentile(samples, 95.0), 4),
            "p99_ms": round(percentile(samples, 99.0), 4),
        }

    return LoadTestSummary(
        concurrency=concurrency,
        total_requests=total_requests,
        qps=round(total_requests / wall_elapsed_s, 4),
        error_count=error_count,
        timeout_count=timeout_count,
        p50_ms=round(percentile(latencies_ms, 50.0), 4),
        p95_ms=round(percentile(latencies_ms, 95.0), 4),
        p99_ms=round(percentile(latencies_ms, 99.0), 4),
        by_profile=by_profile,
    )


def run_concurrent_load_test(
    base_url: str,
    requests_payloads: Sequence[dict[str, Any]],
    *,
    concurrency: int = DEFAULT_CONCURRENCY,
    total_requests: int = DEFAULT_TOTAL_REQUESTS,
    endpoint: str = DEFAULT_SEARCH_ENDPOINT,
    api_token: str | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LoadTestSummary:
    """Synchronous entry point wrapping :func:`run_concurrent_load_test_async`.

    Safe to invoke from either normal synchronous code or an active event loop.

    Args:
        base_url: Service base URL.
        requests_payloads: Non-empty sequence of JSON request bodies cycled round-robin.
        concurrency: Number of concurrent async worker coroutines.
        total_requests: Total number of HTTP POST requests to issue.
        endpoint: Target relative endpoint path.
        api_token: Optional Bearer token sent via ``Authorization`` header.
        timeout: Per-request timeout in seconds.
        transport: Optional custom ``httpx.AsyncBaseTransport`` for in-process testing.

    Returns:
        Aggregated :class:`LoadTestSummary`.
    """
    coro = run_concurrent_load_test_async(
        base_url=base_url,
        requests_payloads=requests_payloads,
        concurrency=concurrency,
        total_requests=total_requests,
        endpoint=endpoint,
        api_token=api_token,
        timeout=timeout,
        transport=transport,
    )
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


__all__ = [
    "DEFAULT_CONCURRENCY",
    "DEFAULT_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_SEARCH_ENDPOINT",
    "DEFAULT_TOTAL_REQUESTS",
    "LoadTestSummary",
    "run_concurrent_load_test",
    "run_concurrent_load_test_async",
]
