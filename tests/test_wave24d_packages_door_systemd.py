"""Wave 24D Pass G P0 & P1 backend, Postgres, Ask package-accuracy & systemd balance tests."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


def _load_install():
    spec = importlib.util.spec_from_file_location(
        "plx_host_install_w24d", DEPLOY / "ops" / "host" / "install.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SystemdBalanceAndInstallReconcileTests(unittest.TestCase):
    def test_ingest_api_bg_slice_and_batch_units_have_safe_balanced_weights(self) -> None:
        ingest = (DEPLOY / "systemd" / "plx-ingest.service").read_text()
        for line in (
            "Slice=plx-bg.slice",
            "OOMScoreAdjust=500",
            "MemoryHigh=5.5G",
            "MemoryMax=7.5G",
            "MemorySwapMax=512M",
            "CPUWeight=20",
            "IOWeight=15",
        ):
            self.assertRegex(ingest, rf"(?m)^{re.escape(line)}$", line)
        ingest_oom = (DEPLOY / "systemd/host/plx-ingest.service.d/oom.conf").read_text()
        self.assertRegex(ingest_oom, r"(?m)^OOMScoreAdjust=500$")
        self.assertNotIn("OOMScoreAdjust=-300", ingest_oom)

        api_prio = (DEPLOY / "systemd/host/plx-api.service.d/priority.conf").read_text()
        self.assertRegex(api_prio, r"(?m)^CPUWeight=10000$")
        self.assertRegex(api_prio, r"(?m)^IOWeight=10000$")

        bg_slice = (DEPLOY / "systemd/plx-bg.slice").read_text()
        self.assertRegex(bg_slice, r"(?m)^MemoryHigh=16G$")
        self.assertRegex(bg_slice, r"(?m)^MemoryMax=20G$")
        self.assertRegex(bg_slice, r"(?m)^CPUWeight=15$")
        self.assertRegex(bg_slice, r"(?m)^IOWeight=10$")

        bg_units = (
            "plx-alerts",
            "plx-delta",
            "plx-ontology-pg-follow",
            "plx-business-views",
            "plx-autopilot-follow",
            "plx-search-follow",
            "plx-reply-drafts",
            "plx-pg-upkeep",
            "plx-team-activity",
            "plx-vendor-watch",
        )
        for name in bg_units:
            text = (DEPLOY / "systemd" / f"{name}.service").read_text()
            self.assertRegex(text, r"(?m)^Slice=plx-bg\.slice$", name)
            cpu_m = re.search(r"(?m)^CPUWeight=(\d+)$", text)
            io_m = re.search(r"(?m)^IOWeight=(\d+)$", text)
            self.assertIsNotNone(cpu_m, f"{name} missing CPUWeight")
            self.assertIsNotNone(io_m, f"{name} missing IOWeight")
            self.assertTrue(15 <= int(cpu_m.group(1)) <= 20, f"{name} CPUWeight={cpu_m.group(1)}")
            self.assertTrue(10 <= int(io_m.group(1)) <= 15, f"{name} IOWeight={io_m.group(1)}")

        suite = (DEPLOY / "user/plx-suite.service").read_text()
        self.assertRegex(suite, r"(?m)^CPUWeight=20$")
        self.assertRegex(suite, r"(?m)^IOWeight=15$")

        # plx-delta drop-ins align cleanly with plx-bg.slice (10G/14G, positive OOMScoreAdjust)
        delta_mem = (DEPLOY / "systemd/host/plx-delta.service.d/memory.conf").read_text()
        self.assertRegex(delta_mem, r"(?m)^MemoryHigh=10G$")
        self.assertRegex(delta_mem, r"(?m)^MemoryMax=14G$")
        self.assertRegex(delta_mem, r"(?m)^MemorySwapMax=512M$")
        delta_oom = (DEPLOY / "systemd/host/plx-delta.service.d/zz-oom-protect.conf").read_text()
        self.assertRegex(delta_oom, r"(?m)^OOMScoreAdjust=300$")
        self.assertNotIn("OOMScoreAdjust=-600", delta_oom)

        # plx-search-follow defaults to s7d3d (never hardcoded to sb4ec)
        sf_sh = (DEPLOY / "spark/search_follow.sh").read_text()
        self.assertIn("host=${SPARK_HOST:-s7d3d}", sf_sh)

    def test_install_removes_retired_control_weights_and_reaches_zero_drift(self) -> None:
        install = _load_install()
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            env = r / "deploy.env"
            env.write_text("\n".join([
                "PLX_USER=someone",
                f"PLX_HOME={r}/home",
                "PLX_RELEASES=/srv/rel",
                f"PLX_SYSTEMD_DIR={r}/etc",
                f"PLX_USER_SYSTEMD_DIR={r}/user",
                f"PLX_HOST_D={r}/host.d",
                f"PLX_OPS_LIB={r}/lib",
                f"PLX_HOST_OPS={r}/var",
                f"PLX_CONTROL_DIRS={r}/control",
                "",
            ]))
            values = install.render.load_env(env)
            layout = install.Layout(values)

            # Seed stale retired drop-ins both on disk (/etc/systemd/system) and in host.d,
            # plus a stale host.d/system/plx-bg.slice override (6G/9G -> deploy/ 10G/14G must win),
            # retired symlinks (like plx-api@.service.d mirrored links), and a broken host.d symlink.
            stale_rels = (
                "plx-ingest.service.d/zzzz-control-weights.conf",
                "plx-api.service.d/zzzz-control-weights.conf",
                "plx-api.service.d/zz-priority.conf",
                "plx-bg.slice.d/zzzz-control-weights.conf",
                "plx-bg.slice.d/zz-unthrottle-1126.conf",
                "plx-bg.slice.d/zzz-box-protect-1129.conf",
                "plx-search-follow.service.d/zzz-spark-host-1125.conf",
                "plx-own-issued.service.d/zzz-spark-host-1125.conf",
            )
            for rel in stale_rels:
                for base in (layout.system, layout.host_d / "system"):
                    p = base / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("[Service]\nCPUWeight=300\n")

            # Retired symlinks under /etc/systemd/system (plx-api@.service.d mirrors)
            stale_symlinks = (
                "plx-api@.service.d/zz-priority.conf",
                "plx-api@.service.d/zzzz-control-weights.conf",
            )
            for rel in stale_symlinks:
                link_p = layout.system / rel
                link_p.parent.mkdir(parents=True, exist_ok=True)
                link_p.symlink_to(layout.system / "plx-api.service.d" / link_p.name)

            # Stale host.d/system/plx-bg.slice (6G/9G) and a broken retired symlink in host.d
            stale_bg_host_d = layout.host_d / "system" / "plx-bg.slice"
            stale_bg_host_d.parent.mkdir(parents=True, exist_ok=True)
            stale_bg_host_d.write_text("[Slice]\nMemoryHigh=6G\nMemoryMax=9G\n")
            broken_host_d_link = layout.host_d / "system" / "plx-delta.service.d" / "zzzz-control-weights.conf"
            broken_host_d_link.parent.mkdir(parents=True, exist_ok=True)
            broken_host_d_link.symlink_to(r / "nonexistent-target.conf")

            # Lay down everything deploy/ renders: wanted() must skip retired drop-ins AND
            # host.d/system/plx-bg.slice so deploy/systemd/plx-bg.slice (10G/14G) wins!
            want = install.wanted(values, layout)
            for rel in (*stale_rels, *stale_symlinks):
                self.assertNotIn(rel, want["system"])
            self.assertIn("MemoryHigh=16G", want["system"]["plx-bg.slice"])
            self.assertIn("MemoryMax=20G", want["system"]["plx-bg.slice"])
            self.assertNotIn("MemoryHigh=6G", want["system"]["plx-bg.slice"])
            for scope, root in (("system", layout.system), ("user", layout.user)):
                for rel, text in want[scope].items():
                    (root / rel).parent.mkdir(parents=True, exist_ok=True)
                    (root / rel).write_text(text)
            for source, rel in install.scripts():
                (layout.lib / rel).parent.mkdir(parents=True, exist_ok=True)
                (layout.lib / rel).write_bytes(source.read_bytes())

            # --capture must NOT copy retired drop-ins into host.d
            for rel in stale_rels:
                (layout.host_d / "system" / rel).unlink()
            captured = install.capture(values, layout)
            self.assertEqual(captured, [])

            # --check flags every retired drop-in (both files AND symlinks) plus retired host.d overrides
            drift_lines = install.drift(values, layout)
            expected_drift = len(stale_rels) + len(stale_symlinks) + 2  # + plx-bg.slice + broken symlink
            self.assertEqual(len(drift_lines), expected_drift, drift_lines)
            self.assertTrue(all("retired drop-in" in ln for ln in drift_lines))
            self.assertTrue(any("plx-api@.service.d/zz-priority.conf" in ln for ln in drift_lines))
            self.assertTrue(any("plx-api@.service.d/zzzz-control-weights.conf" in ln for ln in drift_lines))
            self.assertTrue(any("host.d/system/plx-bg.slice" in ln or str(stale_bg_host_d) in ln for ln in drift_lines))

            # install_steps emits rm -f for every retired drop-in, symlink, and host.d/system/plx-bg.slice,
            # while NEVER emitting rm -f for /etc/systemd/system/plx-bg.slice!
            with tempfile.TemporaryDirectory() as stage:
                steps = install.install_steps(values, layout, Path(stage))
            rm_targets = {s[-1] for s in steps if len(s) >= 3 and s[-3:-1] == ["rm", "-f"]}
            for rel in (*stale_rels, *stale_symlinks):
                self.assertIn(str(layout.system / rel), rm_targets)
                (layout.system / rel).unlink()
            self.assertIn(str(stale_bg_host_d), rm_targets)
            self.assertIn(str(broken_host_d_link), rm_targets)
            self.assertNotIn(str(layout.system / "plx-bg.slice"), rm_targets)
            stale_bg_host_d.unlink()
            broken_host_d_link.unlink()

            # After removal, --check reports 0 drift!
            self.assertEqual(install.drift(values, layout), [])

    def test_pg_upkeep_load_threshold_and_resumable_deferral(self) -> None:
        from operating.pg import chunked, maintenance

        self.assertEqual(maintenance.REINDEX_MAX_LOAD, 24.0)
        self.assertEqual(maintenance.BLOAT_REPACK_MAX_LOAD, 24.0)
        self.assertTrue(issubclass(chunked.DeferResumable, RuntimeError))

        # Verify _reindex_one raises DeferResumable (subclass of RuntimeError) on sustained high load
        class _FakeConn:
            def execute(self, sql, params=None):
                cur = mock.MagicMock()
                if "to_regclass" in sql:
                    cur.fetchone.return_value = (False,)
                elif "pg_index" in sql:
                    cur.fetchall.return_value = []
                elif "pg_relation_size" in sql:
                    cur.fetchone.return_value = (1024 * 1024,)
                elif "pgstatindex" in sql:
                    cur.fetchone.return_value = (10, 1, 0, 90, 20.0)
                return cur

        with self.assertRaises(chunked.DeferResumable) as ctx:
            maintenance._reindex_one(
                _FakeConn(), "public.big_idx", 50.0, 10, 24.0, 0.0,
                load=lambda: 26.5, sleep=lambda _: None,
            )
        self.assertIn("reindex_load_high", str(ctx.exception))


class PackageAccuracyAndTruncationTests(unittest.TestCase):
    def _tool(self, responder):
        from operating import ontology_tools_packages as pkg

        class _Cur:
            def __init__(self, cols, rows):
                self.description = [(c,) for c in cols]
                self._rows = list(rows)

            def fetchall(self):
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _PG:
            def __init__(self):
                self.sqls: list[str] = []

            def execute(self, sql, params=None):
                self.sqls.append(sql)
                cols, rows = responder(sql, params)
                return _Cur(cols, rows)

            def transaction(self):
                return mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: False)

        pg = _PG()
        tool = pkg.PackageTools(base=SimpleNamespace())
        tool._run_scoped = lambda actor, work: work(pg)
        return tool, pg

    def test_enrich_customers_uses_exact_group_by_and_partition_row_number_never_shared_limit(self) -> None:
        from operating import ontology_tools_packages as pkg

        c1, c2 = "api://cust/1@v1", "api://cust/2@v1"

        def responder(sql, params):
            if "FROM customer_balances" in sql:
                return (
                    ["customer_handle", "document_number", "document_type", "document_date",
                     "due_date", "amount_due", "amount_due_currency", "original_amount",
                     "original_amount_currency", "live_days_overdue", "order_number",
                     "customer_po", "handle", "withheld"],
                    [],
                )
            if "FROM sales_orders" in sql and "GROUP BY customer_handle, value_currency" in sql:
                # Customer 1 has 250 open orders, Customer 2 has 4 open orders (beyond row 200!)
                return (
                    ["customer_handle", "value_currency", "order_count", "total_value"],
                    [
                        (c1, "CAD", 250, Decimal("125000.00")),
                        (c2, "USD", 4, Decimal("8400.50")),
                    ],
                )
            if "FROM sales_orders" in sql and "ROW_NUMBER() OVER" in sql:
                return (
                    ["customer_handle", "order_number", "customer_po", "order_date",
                     "required_date", "status", "open_state", "days_late", "value",
                     "value_currency", "handle", "withheld"],
                    [
                        (c1, f"SO-1-{i}", None, dt.date(2026, 11, 1), dt.date(2026, 11, 15),
                         "open", "live", 0, Decimal("500.00"), "CAD", f"api://so/1-{i}", [])
                        for i in range(10)
                    ] + [
                        (c2, f"SO-2-{i}", None, dt.date(2026, 11, 2), dt.date(2026, 11, 20),
                         "open", "live", 0, Decimal("2100.125"), "USD", f"api://so/2-{i}", [])
                        for i in range(4)
                    ],
                )
            if "FROM shipments" in sql and "ROW_NUMBER() OVER" in sql:
                return (
                    ["customer_handle", "shipment_number", "ship_date", "order_number",
                     "required_date", "on_time", "days_late", "carrier", "status", "handle", "withheld"],
                    [(c2, "SH-201", dt.date(2026, 11, 10), "SO-2-0", dt.date(2026, 11, 12),
                      True, 0, "Carrier X", "shipped", "api://sh/201", [])],
                )
            raise AssertionError(f"Unexpected SQL: {sql}")

        tool, pg = self._tool(responder)
        out = tool._enrich_customers(
            pg,
            [
                {"name": "Alpha Co", "handle": c1, "party_handles": [c1]},
                {"name": "Beta Co", "handle": c2, "party_handles": [c2]},
            ],
            include_contact=False,
            internal_doms=[],
            withheld=set(),
        )
        # Ensure NO shared LIMIT 200 or LIMIT 100 was used on sales_orders / shipments
        for q in pg.sqls:
            if "sales_orders" in q or "shipments" in q:
                self.assertNotIn("LIMIT 200", q)
                self.assertNotIn("LIMIT 100", q)

        a, b = out[0], out[1]
        self.assertEqual(a["open_sales_orders"]["count"], 250)
        self.assertEqual(a["open_sales_orders"]["total_by_currency"], {"CAD": "125000.00"})
        self.assertEqual(len(a["open_sales_orders"]["orders"]), 10)
        self.assertTrue(a["open_sales_orders"]["orders_truncated"])
        # Party #2 past row 200 gets exact count & currency total (NEVER silent 0 / $0.00!)
        self.assertEqual(b["open_sales_orders"]["count"], 4)
        self.assertEqual(b["open_sales_orders"]["total_by_currency"], {"USD": "8400.50"})
        self.assertEqual(len(b["open_sales_orders"]["orders"]), 4)
        self.assertNotIn("orders_truncated", b["open_sales_orders"])
        self.assertEqual(len(b["recent_shipments"]), 1)

    def test_enrich_suppliers_uses_exact_group_by_and_partition_row_number(self) -> None:
        from operating import ontology_tools_packages as pkg

        s1, s2 = "api://sup/1@v1", "api://sup/2@v1"

        def responder(sql, params):
            if "FROM supplier_balances" in sql:
                return (
                    ["supplier_handle", "document_number", "document_type", "document_date",
                     "due_date", "amount_due", "amount_due_currency", "original_amount",
                     "original_amount_currency", "live_days_overdue", "po_number",
                     "payee_class", "handle", "withheld"],
                    [],
                )
            if "FROM purchase_orders" in sql and "GROUP BY supplier_handle, total_currency" in sql:
                return (
                    ["supplier_handle", "total_currency", "order_count", "total_value"],
                    [
                        (s1, "CAD", 220, Decimal("88000.00")),
                        (s2, "EUR", 3, Decimal("4500.25")),
                    ],
                )
            if "FROM purchase_orders" in sql and "ROW_NUMBER() OVER" in sql:
                return (
                    ["supplier_handle", "po_number", "supplier_po_number", "order_date",
                     "requested_date", "promised_date", "status", "verdict", "days_late",
                     "total", "total_currency", "handle", "withheld"],
                    [
                        (s2, "PO-201", None, dt.date(2026, 11, 3), dt.date(2026, 11, 20),
                         None, "open", "on_track", 0, Decimal("1500.00"), "EUR", "api://po/201", [])
                    ],
                )
            raise AssertionError(f"Unexpected SQL: {sql}")

        tool, pg = self._tool(responder)
        out = tool._enrich_suppliers(
            pg,
            [
                {"name": "Supplier One", "handle": s1, "party_handles": [s1]},
                {"name": "Supplier Two", "handle": s2, "party_handles": [s2]},
            ],
            include_contact=False,
            internal_doms=[],
            withheld=set(),
        )
        for q in pg.sqls:
            if "purchase_orders" in q:
                self.assertNotIn("LIMIT 200", q)
        self.assertEqual(out[0]["open_purchase_orders"]["count"], 220)
        self.assertEqual(out[0]["open_purchase_orders"]["total_by_currency"], {"CAD": "88000.00"})
        self.assertEqual(out[1]["open_purchase_orders"]["count"], 3)
        self.assertEqual(out[1]["open_purchase_orders"]["total_by_currency"], {"EUR": "4500.25"})

    def test_all_packages_report_limit_plus_one_truncation_and_package_grounded_rejects_it(self) -> None:
        from operating import ontology_tools_packages as pkg
        from operator_api import ask_inspect

        # 1) pricing_catalog_brief with limit=2 returning 3 products -> truncated=True, truncated_sections=["products"]
        def price_responder(sql, params):
            if "interval '18 months'" in sql:
                return (["d"], [(dt.date(2025, 6, 1),)])
            if "FROM products" in sql:
                self.assertEqual(params["_cap_plus"], 3)
                cols = [
                    "item_code", "name", "item_type", "category", "uom", "active", "blocked",
                    "unit_cost", "unit_cost_currency", "unit_price", "unit_price_currency",
                    "on_hand", "on_hand_unit", "source_systems", "handle", "withheld",
                ]
                rows = [
                    (f"ITEM-{i}", f"Product {i}", "FG", "Cat", "EA", True, False,
                     Decimal("5.00"), "CAD", Decimal("10.00"), "CAD", Decimal("10"), "EA",
                     "bc", f"api://prod/{i}", [])
                    for i in range(3)
                ]
                return cols, rows
            raise AssertionError(f"Unexpected SQL: {sql}")

        tool, _ = self._tool(price_responder)
        out = tool.call(pkg.PRICING_BRIEF, {"query": "Product", "limit": 2}, actor=None)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["truncated_sections"], ["products"])
        self.assertEqual(len(out["products"]), 2)

        # 2) package_grounded MUST return False when truncated=True OR truncated_sections is non-empty!
        ev_trunc_flag = {
            "type": "tool_call",
            "name": pkg.PRICING_BRIEF,
            "result": json.dumps(out),
        }
        self.assertFalse(ask_inspect.package_grounded([ev_trunc_flag]))

        ev_sections_only = {
            "type": "tool_call",
            "name": pkg.PO_PACKAGE,
            "result": json.dumps({
                "ok": True,
                "truncated": False,
                "truncated_sections": ["lines"],
                "purchase_orders": [{"po_number": "PO-1"}],
            }),
        }
        self.assertFalse(ask_inspect.package_grounded([ev_sections_only]))
        self.assertFalse(ask_inspect.single_package_only([ev_sections_only]))

        ev_clean = {
            "type": "tool_call",
            "name": pkg.PO_PACKAGE,
            "result": json.dumps({
                "ok": True,
                "truncated": False,
                "purchase_orders": [{"po_number": "PO-1"}],
            }),
        }
        self.assertTrue(ask_inspect.package_grounded([ev_clean]))


class DoorOwnerOnlyAndMigrationTests(unittest.TestCase):
    def test_owner_only_materializes_handles_once_before_lock_and_skips_lock_when_empty(self) -> None:
        from operating.pg import door

        class _TraceConn:
            def __init__(self, has_rows: bool):
                self.has_rows = has_rows
                self.stmts: list[str] = []

            def execute(self, sql, params=None):
                self.stmts.append(sql)
                cur = mock.MagicMock()
                cur.rowcount = 3 if self.has_rows else 0
                cur.fetchone.return_value = (self.has_rows,)
                return cur

        handles_sql = "SELECT l.handle FROM biz.lineage l WHERE l.view = %(view)s AND EXISTS (SELECT 1)"

        # Case 1: rows match -> handles_sql runs ONCE into _door_handles BEFORE LOCK TABLE
        conn = _TraceConn(has_rows=True)
        moved = door.owner_only(conn, "biz", "biz.emails", handles_sql, {"view": "emails"})
        self.assertEqual(moved, 3)

        scan_idxs = [i for i, s in enumerate(conn.stmts) if "biz.lineage" in s]
        lock_idxs = [i for i, s in enumerate(conn.stmts) if "LOCK TABLE" in s]
        pk_idxs = [i for i, s in enumerate(conn.stmts) if "ADD PRIMARY KEY (handle)" in s]
        analyze_idxs = [i for i, s in enumerate(conn.stmts) if "ANALYZE pg_temp._door_handles" in s]
        update_idxs = [i for i, s in enumerate(conn.stmts) if "UPDATE biz.emails" in s]

        self.assertEqual(len(scan_idxs), 1, "handles_sql must execute ONCE, never twice!")
        self.assertEqual(len(lock_idxs), 1)
        self.assertLess(scan_idxs[0], lock_idxs[0], "lineage scan must finish BEFORE LOCK TABLE")
        self.assertLess(pk_idxs[0], lock_idxs[0])
        self.assertLess(analyze_idxs[0], lock_idxs[0])
        self.assertIn("pg_temp._door_handles", conn.stmts[update_idxs[0]])
        self.assertNotIn("biz.lineage", conn.stmts[update_idxs[0]])

        # Case 2: 0 rows match -> LOCK TABLE is never acquired at all
        empty_conn = _TraceConn(has_rows=False)
        moved_empty = door.owner_only(empty_conn, "biz", "biz.emails", handles_sql, {"view": "emails"})
        self.assertEqual(moved_empty, 0)
        self.assertFalse(any("LOCK TABLE" in s for s in empty_conn.stmts))

    def test_applied_owned_object_id_idx_migration_exists(self) -> None:
        mig = ROOT / "operating/pg/migrations/0105_applied_owned_object_id_idx.sql"
        self.assertTrue(mig.is_file())
        sql = mig.read_text()
        self.assertIn("CREATE INDEX IF NOT EXISTS applied_owned_object_id_idx", sql)
        self.assertIn("ON ontology.applied_owned (object_id)", sql)


class SimpleAskFastBypassSearchTimeoutsAndDisplayNumbersTests(unittest.TestCase):
    def test_simple_ask_retired_fast_bypass_cannot_skip_sync_cover(self) -> None:
        from operator_api import simple_ask

        chk = simple_ask.Checking(
            asker=None, question="Test?", emit=lambda *a: None, fast=True,
        )
        self.assertFalse(chk.fast)
        src = (ROOT / "operator_api/simple_ask.py").read_text()
        self.assertNotIn('fast=(ask_mode == "fast")', src)
        self.assertNotIn('"ask_mode_fast"', src)

    def test_records_search_propagates_subleg_timeouts_as_timed_out_sources_and_gaps(self) -> None:
        import psycopg
        from operating.ontology_tools_sql import SqlTool

        class _TimeoutError(psycopg.Error):
            sqlstate = "57014"

        tool = SqlTool(base=SimpleNamespace())
        timeouts: list[str] = []
        failures: list[str] = []

        # Simulate _typed_label_candidates, _records_chunks, _records_stemmed timing out
        class _FailConn:
            dsn = None
            _lock = mock.MagicMock()

            @property
            def _pg(self):
                pg = mock.MagicMock()
                pg.closed = False
                pg.info.transaction_status = 0
                pg.transaction.return_value.__enter__ = lambda s: s
                pg.transaction.return_value.__exit__ = lambda *a: False
                pg.execute.side_effect = _TimeoutError("canceling statement due to statement timeout")
                return pg

        conn = _FailConn()
        bound = {"q": "packaging", "w0": "%packaging%", "since": None, "until": None, "k": 11, "off": 0}
        dated = {"since": False, "until": False}
        self.assertEqual(
            tool._typed_label_candidates(conn, ["packaging"], bound, ["SharePointListItem"], 50, dated,
                                         timeouts=timeouts, failures=failures),
            [],
        )
        self.assertEqual(
            tool._records_chunks(conn, None, None, bound, ["packaging"], dated, set(), 10, lambda *a: [],
                                 kinds=("list_item",), timeouts=timeouts, failures=failures),
            [],
        )
        self.assertEqual(
            tool._records_stemmed(conn, bound, dated, set(), 10, lambda *a: [],
                                  timeouts=timeouts, failures=failures),
            [],
        )
        self.assertEqual(timeouts, ["typed_label", "chunks", "stem"])
        self.assertEqual(failures, [])

        out = tool._apply_subleg_gaps(
            {"documents": [], "searched": {"sources": ["records"]}, "gaps": [],
             "completeness": {"complete": True, "truncated": False, "returned": 0, "next_cursor": None}},
            "records", timeouts, failures,
        )
        self.assertEqual(out["timed_out_sources"], ["records"])
        self.assertFalse(out["completeness"]["complete"])
        self.assertEqual(out["completeness"]["reason"], "query_timeout")
        self.assertEqual(len(out["gaps"]), 1)
        self.assertEqual(out["gaps"][0]["reason"], "query_timeout")
        self.assertIn("typed_label", out["gaps"][0]["detail"])
        self.assertIn("chunks", out["gaps"][0]["detail"])
        self.assertIn("stem", out["gaps"][0]["detail"])

        # Re-gate ToolError("query_timeout", ...) inside _records_chunks also propagates (Nit 2)
        from operating.ontology_tools_identity import ToolError

        class _ChunkCandConn:
            dsn = None
            _lock = mock.MagicMock()

            @property
            def _pg(self):
                pg = mock.MagicMock()
                pg.closed = False
                pg.info.transaction_status = 0
                pg.transaction.return_value.__enter__ = lambda s: s
                pg.transaction.return_value.__exit__ = lambda *a: False

                def _exec(sql, params=None):
                    cur = mock.MagicMock()
                    if "to_regclass" in sql:
                        cur.fetchone.return_value = ("search.chunks",)
                    else:
                        cur.fetchall.return_value = [
                            ("Record:1", "mc_task", None, "Task 1", None, "packaging task")
                        ]
                    return cur

                pg.execute.side_effect = _exec
                return pg

        rg_timeouts: list[str] = []
        rg_failures: list[str] = []

        def _timeout_read(*_a, **_kw):
            raise ToolError("query_timeout", "statement timeout during re-gate")

        self.assertEqual(
            tool._records_chunks(
                _ChunkCandConn(), None, None, bound, ["packaging"], dated, set(), 10, _timeout_read,
                kinds=("mc_task",), timeouts=rg_timeouts, failures=rg_failures,
            ),
            [],
        )
        self.assertEqual(rg_timeouts, ["chunks:records"])
        self.assertEqual(rg_failures, [])

    def test_display_numbers_wired_in_sql_rows_and_ask_refs_without_altering_decimal_math(self) -> None:
        from operating import ontology_tools_sql_rows as sql_rows
        from operator_api import ask_refs

        # 1) SQL float artefact cleaned; small/large floats stay fixed-point (never scientific notation);
        #    non-finite floats stay safe strings; Decimal preserved exact
        self.assertEqual(sql_rows._cell(116.25000000000001), ("116.25", False))
        self.assertEqual(sql_rows._cell(0.30000000000000004), ("0.30", False))
        self.assertEqual(sql_rows._cell(1.5), ("1.5", False))
        self.assertEqual(sql_rows._cell(1e-5), ("0.00001", False))
        self.assertEqual(sql_rows._cell(1e20), ("100000000000000000000", False))
        self.assertEqual(sql_rows._cell(float("nan")), ("nan", False))
        self.assertEqual(sql_rows._cell(float("inf")), ("inf", False))
        self.assertEqual(sql_rows._cell(Decimal("116.25000000000001")), ("116.25000000000001", False))
        self.assertEqual(sql_rows._plain(2.9999999999999996), "3.00")
        self.assertEqual(sql_rows._plain(1e-5), "0.00001")
        self.assertEqual(sql_rows._plain(1e20), "100000000000000000000")
        self.assertEqual(sql_rows._plain(float("nan")), "nan")
        self.assertEqual(sql_rows._plain(float("inf")), "inf")
        # Fixed-point small/large floats trace cleanly in ask_refs._numbers_in
        self.assertIn(Decimal("0.00001"), ask_refs._numbers_in(sql_rows._plain(1e-5)))
        self.assertIn(Decimal("100000000000000000000"), ask_refs._numbers_in(sql_rows._plain(1e20)))

        # 2) ask_refs cleans float artefacts in prose & text cells while preserving fenced code blocks
        #    and tracing cleaned numerals against raw float-artefact evidence!
        rid = "sql://" + ("a" * 20)
        ev = {
            "type": "tool_call",
            "name": "plx.sql",
            "result": {
                "result": rid,
                "columns": ["unit_cost", "note"],
                "rows": [
                    {"cite": f"{rid}#row=0", "cells": ["116.25000000000001", {"untrusted_text": "cost 0.30000000000000004"}]},
                ],
                "profile": {
                    "rows": 1,
                    "columns": [
                        {"column": "unit_cost", "sum": "116.25000000000001"},
                        {"column": "note"},
                    ],
                },
            },
        }
        rendered = ask_refs.render(
            f"Unit cost is {{{{{rid}#row=0.unit_cost}}}} CAD (raw 116.25000000000001, clean 116.25; "
            f"note: {{{{{rid}#row=0.note}}}}).\n```json\n{{\"exact\": 116.25000000000001}}\n```",
            [ev],
        )
        self.assertEqual(rendered.bad, [])
        self.assertEqual(rendered.untraced, [])
        self.assertIn("Unit cost is 116.25 CAD (raw 116.25, clean 116.25; note: cost 0.30).", rendered.text)
        # Fenced block remains untouched
        self.assertIn('{"exact": 116.25000000000001}', rendered.text)


if __name__ == "__main__":
    unittest.main()
