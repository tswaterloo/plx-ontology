"""Unit tests for tools/bench_workbench.py (read-only reproducible benchmark)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from tools import bench_workbench as bw


class _FakeCursor:
    def __init__(self, rows: list[tuple[object, ...]]):
        self._rows = rows

    def fetchall(self) -> list[tuple[object, ...]]:
        return list(self._rows)


class _FakeConn:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def __enter__(self) -> "_FakeConn":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str) -> _FakeCursor:
        self.queries.append(sql)
        return _FakeCursor([(1,), (2,)])


class BenchWorkbenchTests(unittest.TestCase):
    def test_summarize_latencies_computes_percentiles(self) -> None:
        stats = bw.summarize_latencies([120.0, 40.0, 80.0, 200.0, 60.0])
        self.assertEqual(stats["count"], 5)
        self.assertEqual(stats["min_ms"], 40.0)
        self.assertEqual(stats["p50_ms"], 80.0)
        self.assertEqual(stats["p95_ms"], 200.0)
        self.assertEqual(stats["max_ms"], 200.0)
        self.assertEqual(stats["mean_ms"], 100.0)
        self.assertIsNone(bw.summarize_latencies([])["p50_ms"])

    def test_summarize_alert_precision_reads_live_registry(self) -> None:
        summary = bw.summarize_alert_precision()
        self.assertEqual(summary["registry_schema"], "plx-alert-kinds/v1")
        self.assertGreaterEqual(summary["active_types"], 43)
        self.assertGreaterEqual(summary["active_on_types"], 39)
        self.assertGreaterEqual(summary["mean_precision"], 0.95)
        self.assertGreaterEqual(summary["weighted_precision"], 0.95)
        for restored in ("po_due", "eta_slipped", "vendor_no_reply", "customer_order_at_risk"):
            self.assertIn(restored, summary["active_off_names"])

    def test_bench_http_and_pg_are_strictly_read_only_and_structured(self) -> None:
        seen_urls: list[str] = []

        def fake_fetch(url: str, headers: dict[str, str], timeout_s: float) -> tuple[int, int, str | None]:
            seen_urls.append(url)
            self.assertEqual(headers.get("Accept"), "application/json")
            self.assertGreater(timeout_s, 0)
            return 200, 128, None

        fake_conn = _FakeConn()
        report = bw.build_report(
            base_url="http://127.0.0.1:8000/",
            dsn="postgresql://readonly@localhost/workbench",
            schema="biz",
            runs=2,
            record_path="/api/records/Customer:demo?quick=1",
            fetcher=fake_fetch,
            conn_factory=lambda _dsn: fake_conn,
        )
        self.assertEqual(report["schema"], "plx-workbench-bench/v1")
        self.assertEqual(len(seen_urls), len(bw.DEFAULT_ENDPOINTS) * 2)
        self.assertIn("http://127.0.0.1:8000/api/records/Customer:demo?quick=1", seen_urls)
        self.assertEqual(report["api"]["home"]["ok"], 2)
        self.assertEqual(report["api"]["insights_measures"]["runs"], 2)
        self.assertEqual(report["postgres"]["measure_values_count"]["rows"], 2)
        self.assertTrue(all(q.lstrip().upper().startswith("SELECT ") for q in fake_conn.queries))

    def test_main_outputs_valid_json_and_writes_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "bench.json"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = bw.main(["--output", str(out_path)])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["schema"], "plx-workbench-bench/v1")
            self.assertIn("alert_precision", parsed)
            self.assertEqual(json.loads(out_path.read_text(encoding="utf-8")), parsed)


if __name__ == "__main__":
    unittest.main()
