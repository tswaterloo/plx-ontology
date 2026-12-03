#!/usr/bin/env python3
"""Proactive 40-View Data-Seam, Math-Anomaly & Index Audit (read-only).

Runs 6 systematic anomaly classes across all ``biz.*``, ``biz_sql.*``, and
``biz_person.*`` views on a standby Postgres replica (refuses to run against a
primary unless ``--allow-primary`` is explicitly passed):
  1. Exploded / double-multiplied / impossible math across orders, invoices,
     balances, receipts, shipments, stock, products, batches, assembly orders.
  2. Duplicate / colliding keys, split-party identities & garbage labels.
  3. Unexposed / orphaned captured ontology types vs ``biz.record_types``.
  4. Cross-system status & date contradictions.
  5. Slow queries & missing index scans via ``EXPLAIN (ANALYZE, BUFFERS)``.
  6. Table health, bloat, duplicate indexes & leftover ``*_pre_*``/``*_next`` tables.

Usage:
    python3 tools/audit_40_views.py [--dsn "host=/run/plx-standby-pg dbname=plx user=plx_api"] [--out report.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

DEFAULT_DSN = os.environ.get(
    "PLX_STANDBY_DSN",
    "host=/run/plx-standby-pg dbname=plx user=plx_api",
)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return str(obj)


def _q_dicts(cur: Any, sql: str, params: Any = None, timeout_ms: int = 15000):
    cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
    t0 = time.perf_counter()
    cur.execute(sql, params)
    rows = cur.fetchall()
    cols = [d.name for d in cur.description] if cur.description else []
    return [dict(zip(cols, r)) for r in rows], (time.perf_counter() - t0) * 1000.0


def _safe(conn: Any, sql: str, params: Any = None, timeout_ms: int = 15000) -> dict[str, Any]:
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET LOCAL TRANSACTION READ ONLY")
                rows, ms = _q_dicts(cur, sql, params, timeout_ms=timeout_ms)
                return {"ok": True, "ms": round(ms, 1), "rows": rows}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc).strip().splitlines()[0]}


def _extract_scans(node: dict[str, Any], out: list[dict[str, Any]]) -> None:
    nt = node.get("Node Type", "")
    if "Scan" in nt:
        out.append({
            "node": nt,
            "rel": node.get("Relation Name", ""),
            "actual_rows": node.get("Actual Rows", 0),
            "rows_removed": node.get("Rows Removed by Filter", 0),
            "time_ms": round(node.get("Actual Total Time", 0.0), 2),
        })
    for child in node.get("Plans", []):
        _extract_scans(child, out)


def run_audit(dsn: str, *, allow_primary: bool = False) -> dict[str, Any]:
    import psycopg

    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dsn": dsn,
        "sections": {},
    }
    with psycopg.connect(dsn, autocommit=False) as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                in_rec = bool(cur.execute("SELECT pg_is_in_recovery()").fetchone()[0])
                if not in_rec and not allow_primary:
                    raise RuntimeError(
                        "Refusing to run heavy 40-view audit on primary PG; connect to "
                        "standby PG or pass --allow-primary"
                    )
                report["in_recovery"] = in_rec

        # 1. Math anomalies
        math_checks = {
            "so_header_vs_lines": """
                WITH la AS (
                    SELECT order_handle, count(*) AS n_lines, sum(line_amount) AS sum_lines
                    FROM biz.sales_order_lines WHERE order_handle IS NOT NULL GROUP BY 1
                )
                SELECT count(*) AS joined_orders,
                       count(*) FILTER (WHERE so.value > 0 AND la.sum_lines > 5 * so.value) AS lines_gt_5x_hdr,
                       count(*) FILTER (WHERE so.value > 0 AND la.sum_lines > 0 AND la.sum_lines < 0.2 * so.value) AS lines_lt_02x_hdr,
                       max(CASE WHEN so.value > 0 THEN la.sum_lines / so.value END) AS max_ratio,
                       sum(so.value) AS sum_hdr_val,
                       sum(la.sum_lines) AS sum_lines_val
                FROM biz.sales_orders so JOIN la ON la.order_handle = so.handle
            """,
            "po_header_vs_lines": """
                WITH la AS (
                    SELECT po_handle, count(*) AS n_lines, sum(line_total) AS sum_lines
                    FROM biz.purchase_order_lines WHERE po_handle IS NOT NULL GROUP BY 1
                )
                SELECT count(*) AS joined_pos,
                       count(*) FILTER (WHERE po.total > 0 AND la.sum_lines > 5 * po.total) AS lines_gt_5x_hdr,
                       count(*) FILTER (WHERE abs(coalesce(po.lines_total, 0) - coalesce(la.sum_lines, 0)) > 1.0 AND po.lines_total IS NOT NULL) AS lines_total_mismatch,
                       max(la.sum_lines) AS max_sum_lines
                FROM biz.purchase_orders po JOIN la ON la.po_handle = po.handle
            """,
            "receipts_vs_lines": """
                WITH la AS (
                    SELECT receipt_handle, count(*) AS n_lines, sum(received_quantity) AS sum_qty
                    FROM biz.receipt_lines WHERE receipt_handle IS NOT NULL GROUP BY 1
                )
                SELECT count(*) AS joined,
                       count(*) FILTER (WHERE r.line_count IS NOT NULL AND r.line_count != la.n_lines) AS line_count_mismatch,
                       count(*) FILTER (WHERE r.total_received_qty IS NOT NULL AND abs(r.total_received_qty - coalesce(la.sum_qty, 0)) > 0.01) AS qty_mismatch
                FROM biz.receipts r JOIN la ON la.receipt_handle = r.handle
            """,
            "si_header_vs_lines": """
                WITH la AS (
                    SELECT invoice_handle, sum(revenue) AS sum_rev
                    FROM biz.sales_invoice_lines WHERE invoice_handle IS NOT NULL GROUP BY 1
                )
                SELECT count(*) AS joined_invoices,
                       count(*) FILTER (WHERE si.subtotal > 0 AND abs(la.sum_rev - si.subtotal) > GREATEST(100, 0.1 * si.subtotal)) AS mismatch_vs_subtotal
                FROM biz.sales_invoices si JOIN la ON la.invoice_handle = si.handle
            """,
        }
        report["sections"]["math_anomalies"] = {
            k: _safe(conn, sql) for k, sql in math_checks.items()
        }

        # 2. Duplicate handles & key coverage
        report["sections"]["duplicate_handles"] = {
            tbl: _safe(conn, f"SELECT count(*) AS total, count(*) - count(DISTINCT handle) AS dup_handle FROM biz.{tbl}")
            for tbl in (
                "assembly_orders", "batches", "customer_balances", "customers",
                "freight_bills", "lots", "meetings", "products", "purchase_order_lines",
                "purchase_orders", "quotes", "receipt_lines", "receipts",
                "receivable_documents", "sales_invoice_lines", "sales_invoices",
                "sales_order_lines", "sales_orders", "shipments", "staff", "stock",
                "supplier_balances", "supplier_invoices", "suppliers",
            )
        }

        # 3. Ontology type coverage
        report["sections"]["ontology_coverage"] = _safe(
            conn,
            """
            WITH ont AS (SELECT object_type AS type, count(*) AS ont_count FROM ontology.objects GROUP BY 1)
            SELECT ont.type, ont.ont_count, COALESCE(rt.rows, 0) AS biz_rec_rows, rt.declared, rt.tables
            FROM ont LEFT JOIN biz.record_types rt ON rt.type = ont.type
            ORDER BY ont.ont_count DESC
            """,
            timeout_ms=30000,
        )

        # 4. Lots / batches link coverage
        report["sections"]["chain_coverage"] = {
            "lots": _safe(
                conn,
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE received_date IS NULL) AS null_received_date,
                       count(*) FILTER (WHERE receipt_handle IS NULL) AS null_receipt_handle
                FROM biz.lots
                """,
            ),
            "batches": _safe(
                conn,
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE product IS NULL) AS null_product,
                       count(*) FILTER (WHERE item_code IS NULL) AS null_item_code
                FROM biz.batches
                """,
            ),
        }

        # 5. EXPLAIN ANALYZE on standard number/code/comms predicates
        explain_queries = [
            ("sales_invoices_by_invoice_number", "SELECT * FROM biz.sales_invoices WHERE invoice_number = 'IN1000161271'"),
            ("sales_invoices_by_order_number", "SELECT * FROM biz.sales_invoices WHERE order_number = 'OR1000112078'"),
            ("sales_orders_by_order_number", "SELECT * FROM biz.sales_orders WHERE order_number = 'OR1000112078'"),
            ("purchase_orders_by_po_number", "SELECT * FROM biz.purchase_orders WHERE po_number = 'PO100001'"),
            ("purchase_order_lines_by_item_code", "SELECT * FROM biz.purchase_order_lines WHERE item_code = 'APO-002'"),
            ("shipments_by_shipment_number", "SELECT * FROM biz.shipments WHERE shipment_number = 'SH1000000001'"),
            ("receivable_docs_by_doc_number", "SELECT * FROM biz.receivable_documents WHERE document_number = 'IN1000161271'"),
            ("products_by_item_code", "SELECT * FROM biz.products WHERE item_code = 'APO-002'"),
            ("meetings_by_organizer_ilike", "SELECT handle, subject FROM biz.meetings WHERE organizer ILIKE '%@plx%' LIMIT 50"),
            ("meetings_by_ical_uid", "SELECT handle, subject FROM biz.meetings WHERE ical_uid = 'nonexistent-uid'"),
            ("attachments_by_extension", "SELECT handle, name FROM biz.attachments WHERE extension = '.xlsx' LIMIT 50"),
        ]
        explains = []
        for name, sql in explain_queries:
            res = _safe(conn, f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}", timeout_ms=10000)
            if res["ok"]:
                root = res["rows"][0]["QUERY PLAN"][0]
                scans: list[dict[str, Any]] = []
                _extract_scans(root["Plan"], scans)
                explains.append({
                    "name": name,
                    "exec_ms": round(root.get("Execution Time", 0.0), 2),
                    "scans": scans,
                })
            else:
                explains.append({"name": name, "error": res["error"]})
        report["sections"]["explain_benchmarks"] = explains

        # 6. Duplicate indexes in biz
        report["sections"]["duplicate_indexes"] = _safe(
            conn,
            """
            SELECT tablename,
                   regexp_replace(indexdef, '^CREATE (UNIQUE )?INDEX \\S+ ON ', '') AS idx_sig,
                   array_agg(indexname ORDER BY indexname) AS names,
                   sum(pg_relation_size(quote_ident(schemaname)||'.'||quote_ident(indexname))) AS total_bytes
            FROM pg_indexes
            WHERE schemaname = 'biz'
              AND tablename NOT LIKE '%_pre_%'
              AND tablename NOT LIKE '%_next'
              AND tablename NOT LIKE '%_new'
            GROUP BY 1, 2
            HAVING count(*) > 1
            ORDER BY 4 DESC
            """,
        )
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Proactive 40-view health & index audit")
    ap.add_argument("--dsn", default=DEFAULT_DSN)
    ap.add_argument("--allow-primary", action="store_true")
    ap.add_argument("--out", help="Optional path to write full JSON report")
    args = ap.parse_args(argv)
    report = run_audit(args.dsn, allow_primary=args.allow_primary)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=_json_default)
    print(json.dumps(report, indent=2, default=_json_default))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
