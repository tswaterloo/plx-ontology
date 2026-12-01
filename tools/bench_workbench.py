"""Read-only reproducible benchmark for Workbench API/query latencies and alert precision.

Measures:
  1. Key Workbench API endpoints (Home, ?quick=1 record read, People, Batch History,
     Insights measures) against a target ``--base-url``.
  2. Optional read-only Postgres query latencies against a standby ``--dsn``.
  3. Active alert precision summary from ``operating/alert_kinds.json``.

Prints structured JSON to stdout so latency and accuracy numbers are 100% reproducible
from the repository without ad-hoc scratch scripts.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence
from urllib import error as urlerror
from urllib import request as urlrequest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ALERT_REGISTRY = REPO_ROOT / "operating" / "alert_kinds.json"

DEFAULT_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("home", "/api/home"),
    ("record_quick", "/api/records?quick=1&limit=1"),
    ("people", "/api/people"),
    ("batch_history", "/api/batch-history"),
    ("insights_measures", "/api/insights"),
)

DEFAULT_PG_PROBES: tuple[tuple[str, str], ...] = (
    ("measure_values_count", "SELECT count(*) FROM {schema}.measure_values"),
    ("people_count", "SELECT count(*) FROM {schema}.people"),
    ("active_alerts_summary", "SELECT rule, count(*) FROM {schema}.alerts WHERE resolved_at IS NULL GROUP BY 1"),
)


def percentile(sorted_values: Sequence[float], pct: float) -> float | None:
    """Nearest-rank percentile over a pre-sorted sequence of floats."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    idx = max(0, min(len(sorted_values) - 1, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return round(sorted_values[idx], 2)


def summarize_latencies(samples_ms: Sequence[float]) -> dict[str, Any]:
    """Compute min, p50, p95, max, mean in milliseconds."""
    ordered = sorted(float(v) for v in samples_ms)
    if not ordered:
        return {"count": 0, "min_ms": None, "p50_ms": None, "p95_ms": None, "max_ms": None, "mean_ms": None}
    return {
        "count": len(ordered),
        "min_ms": round(ordered[0], 2),
        "p50_ms": percentile(ordered, 50),
        "p95_ms": percentile(ordered, 95),
        "max_ms": round(ordered[-1], 2),
        "mean_ms": round(sum(ordered) / len(ordered), 2),
    }


def summarize_alert_precision(registry_path: Path = DEFAULT_ALERT_REGISTRY) -> dict[str, Any]:
    """Read-only precision summary of ``operating/alert_kinds.json``."""
    data = json.loads(Path(registry_path).read_text(encoding="utf-8"))
    types = data.get("types", [])
    active = [t for t in types if not t.get("retired")]
    retired = [t for t in types if t.get("retired")]
    active_on = [t for t in active if t.get("default") == "on"]
    active_off = [t for t in active if t.get("default") != "on"]

    measured_on = [t for t in active_on if isinstance(t.get("precision"), Mapping)]
    values = [float(t["precision"]["value"]) for t in measured_on]
    total_checked = 0
    total_correct = 0.0
    for t in measured_on:
        p = t["precision"]
        checked = int(p.get("checked") or 0)
        correct = p.get("correct")
        total_checked += checked
        total_correct += float(correct) if correct is not None else float(p["value"]) * checked

    return {
        "registry_schema": data.get("schema"),
        "total_types": len(types),
        "active_types": len(active),
        "active_on_types": len(active_on),
        "active_off_types": len(active_off),
        "retired_types": len(retired),
        "measured_active_on": len(measured_on),
        "total_checked_items": total_checked,
        "mean_precision": round(sum(values) / len(values), 4) if values else None,
        "weighted_precision": round(total_correct / total_checked, 4) if total_checked > 0 else None,
        "active_off_names": sorted(t["type"] for t in active_off),
    }


def _default_http_fetch(url: str, headers: Mapping[str, str], timeout_s: float) -> tuple[int, int, str | None]:
    req = urlrequest.Request(url, headers=dict(headers), method="GET")
    try:
        with urlrequest.urlopen(req, timeout=timeout_s) as resp:
            body = resp.read()
            return int(resp.status), len(body), None
    except urlerror.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), len(body), f"http_{exc.code}"
    except Exception as exc:  # pragma: no cover - transport failure
        return 0, 0, type(exc).__name__


def bench_http_endpoints(
    base_url: str,
    *,
    endpoints: Sequence[tuple[str, str]] = DEFAULT_ENDPOINTS,
    runs: int = 3,
    timeout_s: float = 15.0,
    headers: Mapping[str, str] | None = None,
    fetcher: Callable[[str, Mapping[str, str], float], tuple[int, int, str | None]] = _default_http_fetch,
) -> dict[str, Any]:
    """Run read-only GET latency benchmarks across the given endpoints."""
    root = base_url.rstrip("/")
    req_headers = {"Accept": "application/json", **(headers or {})}
    results: dict[str, Any] = {}
    for name, path in endpoints:
        url = f"{root}{path}" if path.startswith("/") else f"{root}/{path}"
        latencies: list[float] = []
        statuses: list[int] = []
        errors: list[str] = []
        bytes_read: list[int] = []
        for _ in range(max(1, runs)):
            t0 = time.perf_counter()
            status, size, err = fetcher(url, req_headers, timeout_s)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            latencies.append(elapsed_ms)
            statuses.append(status)
            bytes_read.append(size)
            if err:
                errors.append(err)
        ok_count = sum(1 for s in statuses if 200 <= s < 300)
        results[name] = {
            "path": path,
            "runs": len(latencies),
            "ok": ok_count,
            "statuses": statuses,
            "bytes_last": bytes_read[-1] if bytes_read else 0,
            "errors": errors,
            **summarize_latencies(latencies),
        }
    return results


def _validate_schema_name(schema: str) -> str:
    if not schema or not all(ch.isalnum() or ch == "_" for ch in schema):
        raise ValueError(f"invalid schema name: {schema!r}")
    return schema


def bench_pg_queries(
    dsn: str | None,
    *,
    schema: str = "biz",
    runs: int = 3,
    probes: Sequence[tuple[str, str]] = DEFAULT_PG_PROBES,
    conn_factory: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Run read-only SELECT latency probes against a standby Postgres DSN."""
    if not dsn:
        return {}
    safe_schema = _validate_schema_name(schema)
    if conn_factory is None:
        import psycopg  # lazy import so unit tests run without psycopg installed
        conn_factory = lambda target: psycopg.connect(target, autocommit=True)

    out: dict[str, Any] = {}
    with conn_factory(dsn) as conn:
        for name, template in probes:
            sql = template.format(schema=safe_schema)
            latencies: list[float] = []
            row_count = 0
            error_msg: str | None = None
            for _ in range(max(1, runs)):
                t0 = time.perf_counter()
                try:
                    cur = conn.execute(sql)
                    rows = cur.fetchall()
                    row_count = len(rows)
                except Exception as exc:
                    error_msg = f"{type(exc).__name__}: {exc}"
                    break
                latencies.append((time.perf_counter() - t0) * 1000.0)
            out[name] = {
                "rows": row_count,
                "error": error_msg,
                **summarize_latencies(latencies),
            }
    return out


def parse_headers(items: Sequence[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items:
        if ":" not in item:
            raise ValueError(f"header must be 'Name: Value', got {item!r}")
        k, v = item.split(":", 1)
        parsed[k.strip()] = v.strip()
    return parsed


def build_report(
    *,
    base_url: str | None = None,
    dsn: str | None = None,
    schema: str = "biz",
    runs: int = 3,
    timeout_s: float = 15.0,
    headers: Mapping[str, str] | None = None,
    record_path: str | None = None,
    registry_path: Path = DEFAULT_ALERT_REGISTRY,
    fetcher: Callable[[str, Mapping[str, str], float], tuple[int, int, str | None]] = _default_http_fetch,
    conn_factory: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    endpoints = list(DEFAULT_ENDPOINTS)
    if record_path:
        endpoints = [
            (name, record_path if name == "record_quick" else path)
            for name, path in endpoints
        ]
    report: dict[str, Any] = {
        "schema": "plx-workbench-bench/v1",
        "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "runs_per_probe": max(1, runs),
        "alert_precision": summarize_alert_precision(registry_path),
    }
    if base_url:
        report["api"] = bench_http_endpoints(
            base_url,
            endpoints=endpoints,
            runs=runs,
            timeout_s=timeout_s,
            headers=headers,
            fetcher=fetcher,
        )
    if dsn:
        report["postgres"] = bench_pg_queries(
            dsn,
            schema=schema,
            runs=runs,
            conn_factory=conn_factory,
        )
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only reproducible latency & alert precision benchmark for Workbench.",
    )
    parser.add_argument("--base-url", default=None, help="Target Workbench base URL (e.g. http://127.0.0.1:8000)")
    parser.add_argument("--dsn", default=None, help="Optional read-only standby Postgres DSN")
    parser.add_argument("--schema", default="biz", help="Business views schema name (default: biz)")
    parser.add_argument("--runs", type=int, default=3, help="Number of timed runs per endpoint/query (default: 3)")
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout in seconds (default: 15)")
    parser.add_argument("--header", action="append", default=[], help="Extra HTTP header 'Name: Value' (repeatable)")
    parser.add_argument("--cookie", default=None, help="Optional Cookie header value for authenticated endpoints")
    parser.add_argument("--record-path", default=None, help="Custom ?quick=1 record path override")
    parser.add_argument("--registry", default=str(DEFAULT_ALERT_REGISTRY), help="Path to alert_kinds.json")
    parser.add_argument("--output", default=None, help="Optional path to write JSON report")
    args = parser.parse_args(argv)

    headers = parse_headers(args.header)
    if args.cookie:
        headers["Cookie"] = args.cookie

    report = build_report(
        base_url=args.base_url,
        dsn=args.dsn,
        schema=args.schema,
        runs=args.runs,
        timeout_s=args.timeout,
        headers=headers,
        record_path=args.record_path,
        registry_path=Path(args.registry),
    )
    payload = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
