"""Wave 30D regression tests: Private-45 breakthrough architecture fixes
(100% synthetic fixtures; zero hardcoded real entities/POs/items)."""
from __future__ import annotations

import datetime as dt
import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating import measures as ms
from operating import name_finder
from operating import ontology_tools_sql as sqlt
from operating import ontology_tools_sql_catalog as sql_cat
from operating import project_sources as ps
from operating.pg import business_views as bv
from operating.pg import business_views_chain_extra as bvce
from operating.pg import business_views_work as bvw
from operating.pg import comms_search as cs
from operating.projects_roadmap import ProjectsRoadmapStore
from operator_api import simple_ask as sa

ROOT = Path(__file__).resolve().parents[2]


class MeasureExclusionsSurfacingTests(unittest.TestCase):
    def test_measures_json_defaults_unchanged(self) -> None:
        # nothing_outstanding stays off in every measure (left out, said beside); bc_pilot is on
        # (12-09): one default for BC pilot records, orders and invoices alike, counted in and
        # flagged, left out only when a reader asks (the parameter off)
        po_measures = {"late_purchase_orders", "open_purchase_orders", "purchases_ordered",
                       "purchase_orders_placed", "purchases_by_category"}
        seen = set()
        for mid, entry in ms.base_measures().items():
            for p in ms.parameters_of(entry):
                if p.get("id") == "nothing_outstanding":
                    self.assertFalse(p.get("default", False), (mid, p["id"]))
                if p.get("id") == "bc_pilot":
                    self.assertTrue(p.get("default", False), (mid, p["id"]))
                    seen.add(mid)
        self.assertLessEqual(po_measures, seen)

    def test_excluded_of_handles_zero_single_and_multicurrency_rows(self) -> None:
        param = {"id": "bc_pilot", "says": "Business Central pilot rows"}
        # Missing row_count column -> None (uncounted)
        self.assertEqual(ms.excluded_of(param, ["value"], [["10"]])["n"], None)
        # Zero rows -> n=0
        self.assertEqual(
            ms.excluded_of(param, ["currency", "value", "row_count"], []),
            {"parameter": "bc_pilot", "says": "Business Central pilot rows", "n": 0, "value": None},
        )
        # Single row -> exact scalar
        self.assertEqual(
            ms.excluded_of(param, ["currency", "value", "row_count"], [["CAD", "500.00", "4"]]),
            {"parameter": "bc_pilot", "says": "Business Central pilot rows", "n": 4, "value": "500.00"},
        )
        # Multi-currency rows -> summed n + split currency dict (never None!)
        multi = ms.excluded_of(
            param,
            ["currency", "value", "row_count"],
            [["CAD", "500.00", "4"], ["USD", "250.00", "3"]],
        )
        self.assertEqual(multi["n"], 7)
        self.assertEqual(multi["value"], {"CAD": "500.00", "USD": "250.00"})

        # Non-zero key column position (after value/row_count/unread_cells)
        reordered = ms.excluded_of(
            param,
            ["value", "row_count", "unread_cells", "currency"],
            [["500.00", "4", "0", "CAD"], ["250.00", "3", "0", "USD"]],
        )
        self.assertEqual(reordered["n"], 7)
        self.assertEqual(reordered["value"], {"CAD": "500.00", "USD": "250.00"})


class ProjectSourcesAndMCProjectViewTests(unittest.TestCase):
    def test_door_read_prefers_record_door_now_omits_comms_and_falls_back_to_sql_reader(self) -> None:
        calls: list[dict] = []

        class InsufficientPrivilege(Exception):
            pass

        def fake_scoped_read(pg, door, work, seconds, *, person=False, lock_ms=2000, extra=None,
                             raw=False):
            calls.append({"person": person, "lock_ms": lock_ms, "extra": extra, "raw": raw})
            if person:
                raise InsufficientPrivilege("permission denied for role plx_page_reader")
            return work(pg)

        class _FakePg:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        class _FakePool:
            def connection(self):
                return _FakePg()

        used_fast = []
        doors = SimpleNamespace(
            get=lambda _r: None,
            record_door_now=lambda _r: used_fast.append(1) or (SimpleNamespace(grant="g"), "dsn", {"comms": "x"}),
            decide_now=lambda _r: (_ for _ in ()).throw(AssertionError("should use record_door_now first")),
        )
        backend = SimpleNamespace(doors=doors)
        with mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=fake_scoped_read), \
                mock.patch("operating.page_reads.pool_for", return_value=_FakePool()):
            res, why = ps._door_read(backend, object(), lambda _pg: "ok-rows")

        self.assertEqual(res, "ok-rows")
        self.assertIsNone(why)
        self.assertEqual(used_fast, [1])
        self.assertEqual([c["person"] for c in calls], [True, False])
        self.assertTrue(all(c["extra"] is None for c in calls))
        # the fixed reads over the raw records go as the internal role (C9)
        self.assertTrue(all(c["raw"] for c in calls))

    def test_door_read_and_decide_door_handle_real_scoped_read_toolerror_translation(self) -> None:
        import psycopg
        from operating.page_reads import PageReads

        roles_tried: list[str] = []

        class _FakePg:
            isolation_level = None
            read_only = False
            closed = False
            info = SimpleNamespace(transaction_status=0)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            @contextmanager
            def transaction(self):
                yield

            def execute(self, sql: str, params=None):
                if "set_config" in sql and params:
                    role = params[-1]
                    roles_tried.append(role)
                    if role in ("plx_page_reader", "plx_page_internal"):
                        raise psycopg.errors.InsufficientPrivilege(
                            f'permission denied to set role "{role}"'
                        )
                    return SimpleNamespace(fetchone=lambda: (role,))
                if "current_user" in sql:
                    return SimpleNamespace(fetchone=lambda: (roles_tried[-1], "on"))
                return SimpleNamespace(fetchone=lambda: None)

        class _FakePool:
            def connection(self):
                return _FakePg()

        fake_door = sqlt.Door("grant-1")
        doors = SimpleNamespace(get=lambda _r: (fake_door, "dsn", None))
        with mock.patch("operating.page_reads.pool_for", return_value=_FakePool()), \
                mock.patch("operating.ontology_tools_sql._decide", return_value={"settings": {}}), \
                mock.patch("operating.crypto.comms.keys_needed", return_value=False):
            # 1. project_sources._door_read via REAL scoped_read (translates InsufficientPrivilege -> ToolError("not_readable"))
            res, why = ps._door_read(SimpleNamespace(doors=doors), object(), lambda _pg: "ok-via-sql-role")
            self.assertEqual(res, "ok-via-sql-role")
            self.assertIsNone(why)
            # the fixed reads over the raw records: each side's internal role (C9)
            self.assertEqual(roles_tried, ["plx_page_internal", "plx_sql_internal"])

            # 2. PageReads._decide_door via REAL scoped_read
            roles_tried.clear()
            pr = PageReads(base=SimpleNamespace())
            with mock.patch("operating.ontology_tools_sql.reader_door", return_value=fake_door), \
                    mock.patch.object(pr, "_dsn", return_value="dsn"), \
                    mock.patch("operating.page_reads.door_stamp", return_value=42):
                out = pr._decide_door(actor=object(), records_only=True)
            self.assertEqual(out, {"door": "decided"})
            self.assertEqual(roles_tried, ["plx_page_reader", "plx_sql_reader"])

    def test_sql_host_fallback_prefers_public_host_for_and_fails_closed_without_session(self) -> None:
        used_public: list[bool] = []

        class _FakeHost:
            def call(self, _tool: str, args: dict):
                if "FROM records" in args["sql"]:
                    return {"columns": ["type", "handle", "label", "changed_at", "fields"], "rows": [], "truncated": False}
                return {"columns": ["name", "email", "person_id"], "rows": [], "truncated": False}

            def close(self):
                pass

        asker = SimpleNamespace(
            host_for=lambda _s: used_public.append(True) or _FakeHost(),
            _host_for=lambda _s: (_ for _ in ()).throw(AssertionError("should prefer public host_for")),
        )
        rows, why = ps._sql_host_read_rows(
            SimpleNamespace(agent_ask=asker),
            SimpleNamespace(session=object()),
        )
        self.assertIsNotNone(rows)
        self.assertIsNone(why)
        self.assertEqual(used_public, [True])

        # Fail closed when reader.session is None
        rows_none, why_none = ps._sql_host_read_rows(
            SimpleNamespace(agent_ask=asker),
            SimpleNamespace(session=None),
        )
        self.assertIsNone(rows_none)
        self.assertEqual(why_none, "no_sql_host")

    def test_read_rows_falls_back_to_agent_ask_sql_host_when_no_doors(self) -> None:
        closed = []

        class _FakeHost:
            def call(self, tool_name: str, args: dict):
                self.assert_sql = (tool_name, args)
                sql = args["sql"]
                if "FROM records" in sql:
                    return {
                        "columns": ["type", "handle", "label", "changed_at", "fields"],
                        "rows": [{
                            "cite": "sql://a#row=0",
                            "cells": [
                                "MCProject",
                                "mc://live/projects/PRJ-1@v1",
                                "Alpha Launch",
                                None,
                                json.dumps({"project_id": "PRJ-1", "name": "Alpha Launch", "health": "on_track", "status": "active"}),
                            ],
                        }],
                        "truncated": False,
                    }
                return {
                    "columns": ["name", "email", "person_id"],
                    "rows": [{"cite": "sql://b#row=0", "cells": ["Alex Doe", "alex@example.com", "oid-1"]}],
                    "truncated": False,
                }

            def close(self):
                closed.append(True)

        backend = SimpleNamespace(
            doors=None,
            agent_ask=SimpleNamespace(_host_for=lambda _s: _FakeHost()),
        )
        reader = SimpleNamespace(key="r1", session=object())
        rows, why = ps.read_rows(backend, reader)
        self.assertIsNone(why)
        assert rows is not None
        self.assertEqual(len(rows.mc_projects), 1)
        self.assertEqual(rows.mc_projects[0]["fields"]["health"], "on_track")
        self.assertEqual(len(rows.staff), 1)
        self.assertEqual(closed, [True])

    def test_mission_control_items_exposes_mcproject_health_owner_status_and_preserves_tasks(self) -> None:
        v = bv.VIEWS["mission_control_items"]
        cols = {c.name for c in v.cols}
        for col in ("item_id", "item_kind", "project", "title", "status", "health", "owner", "target", "description"):
            self.assertIn(col, cols)
        self.assertIn("MCProject", v.reads)
        self.assertIn("item_kind ['project'", sql_cat.RULES_GENERIC)
        self.assertIn("health", sql_cat.RULES_GENERIC)

        proj_rec = bv.Rec("MCProject:1", "MCProject", "mission_control.projects", "mc:op/projects/PRJ-9")
        proj_rec.handles["mc://op/projects/PRJ-9@1"] = "[]"
        for k, val in (
            ("project_id", "PRJ-9"),
            ("name", "Q4 Cutover"),
            ("owner", "sam@example.com"),
            ("health", "risk"),
            ("status", "active"),
            ("target", "2026-12-15"),
            ("description", "Ship cutover checklist"),
        ):
            proj_rec.cells[k] = [bv.Cell(val, None, None, k, 1, "[]", "mc://op/projects/PRJ-9@1")]

        task_rec = bv.Rec("MCTask:1", "MCTask", "mission_control.tasks", "mc:op/tasks/PRJ-9")
        task_rec.handles["mc://op/tasks/TASK-7@1"] = "[]"
        for k, val in (("task_id", "TASK-7"), ("title", "Verify cutover"), ("stage", "progress")):
            task_rec.cells[k] = [bv.Cell(val, None, None, k, 1, "[]", "mc://op/tasks/TASK-7@1")]

        def fake_work_records(_rd, obj_type, _props, _schemes):
            if obj_type == "MCProject":
                return {"MCProject:1": proj_rec}
            if obj_type == "MCTask":
                return {"MCTask:1": task_rec}
            return {}

        with mock.patch.object(bvw, "_work_records", side_effect=fake_work_records):
            out = list(bvw._mission_control_items(SimpleNamespace(), dt.date(2026, 12, 4)))

        by_kind = {r.values["item_kind"]: r for r in out}
        self.assertEqual(set(by_kind), {"project", "task"})
        proj = by_kind["project"].values
        self.assertEqual(proj["item_id"], "PRJ-9")
        self.assertEqual(proj["title"], "Q4 Cutover")
        self.assertEqual(proj["health"], "risk")
        self.assertEqual(proj["owner"], "sam@example.com")
        self.assertEqual(proj["status"], "active")
        self.assertEqual(proj["target"], "2026-12-15")
        self.assertEqual(proj["description"], "Ship cutover checklist")
        self.assertEqual(proj["due_date"], dt.date(2026, 12, 15))
        # Per-project MC ACL preserved on project row
        self.assertIn("mc:op/projects/PRJ-9", by_kind["project"].audience)
        # Task row still carries null health/target without breaking existing queries
        self.assertIsNone(by_kind["task"].values["health"])
        self.assertEqual(by_kind["task"].values["status"], "progress")


class SharePointSearchOptimizationTests(unittest.TestCase):
    def test_search_sql_header_only_skips_chunk_words_and_preserves_guarded_view(self) -> None:
        sql_hdr = cs.search_sql(
            ["sharepoint_files"],
            guarded="biz_sql",
            biz="biz",
            query=True,
            party_kind=None,
            since=False,
            until=False,
            cursor=False,
            direct=frozenset({("sharepoint_files", 1)}),
            header_only=True,
        )
        self.assertIn("biz_sql.sharepoint_files", sql_hdr)
        self.assertIn("1 AS tier", sql_hdr)
        self.assertNotIn("0 AS tier", sql_hdr)
        self.assertNotIn("wm AS MATERIALIZED", sql_hdr)

        sql_body = cs.search_sql(
            ["sharepoint_files"],
            guarded="biz_sql",
            biz="biz",
            query=True,
            party_kind=None,
            since=False,
            until=False,
            cursor=False,
            direct=frozenset({("sharepoint_files", 0)}),
            body_only=True,
        )
        self.assertIn("biz_sql.sharepoint_files", sql_body)
        self.assertIn("0 AS tier", sql_body)
        self.assertNotIn("1 AS tier", sql_body)
        self.assertIn("b.ai_ok", sql_body)
        self.assertEqual(cs.SHAREPOINT_COMMON_CHUNKS, 8000)

    def test_sharepoint_two_phase_restores_statement_timeout_symmetrically(self) -> None:
        executed_sql: list[str] = []

        class _FakePg:
            def __init__(self, fail_body: bool) -> None:
                self.fail_body = fail_body

            @contextmanager
            def transaction(self):
                yield

            def execute(self, sql: str, params=None):
                executed_sql.append(sql)
                if "plainto_tsquery" in sql:
                    return SimpleNamespace(fetchall=lambda: [("",)], fetchone=lambda: ("",))
                if f"{sqlt.SP_TEXT_MAX_MS}ms" in sql:
                    return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)
                if "SET LOCAL statement_timeout" in sql or "RESET statement_timeout" in sql:
                    return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)
                if "0 AS tier" in sql and self.fail_body:
                    class QueryCanceled(Exception):
                        pass
                    raise QueryCanceled("canceling statement due to statement timeout")
                if "1 AS tier" in sql:
                    return SimpleNamespace(fetchall=lambda: [("sharepoint_files", "sp://1", "Price List", None, dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc), None, None, None, 0, None, 1, 1)])
                if "0 AS tier" in sql:
                    return SimpleNamespace(fetchall=lambda: [])
                return SimpleNamespace(fetchall=lambda: [], fetchone=lambda: None)

        tool = sqlt.SqlTool(SimpleNamespace(item_gate=object()))
        for fail_body in (False, True):
            executed_sql.clear()
            pg = _FakePg(fail_body=fail_body)
            with mock.patch.object(tool, "_comms_reader", return_value=(object(), {})), \
                    mock.patch.object(tool, "_files_reader", return_value=True), \
                    mock.patch.object(tool, "_meaning_started", return_value=None), \
                    mock.patch.object(tool, "_gated_files", side_effect=lambda rows, *a: (list(rows), None)), \
                    mock.patch.object(tool, "_comms_widened", return_value=([], None)), \
                    mock.patch.object(tool, "_comms_scoped", side_effect=lambda _c, _s, fn, _a: fn(pg)), \
                    mock.patch("operating.pg.comms_search.served", return_value=(["sharepoint_files"], {}, False)), \
                    mock.patch("operating.pg.comms_search.reads_plan", return_value=(frozenset({("sharepoint_files", 1)}), 1)), \
                    mock.patch("operating.pg.rls.dates_views", return_value={}), \
                    mock.patch("operating.pg.rls.words_rows", return_value=None), \
                    mock.patch("operating.ontology_tools_sql.data_as_of", return_value={"as_of": "2026-12-04"}):
                out = tool.comms_search({"query": "Price List", "sources": ["sharepoint"], "limit": 5}, actor=object())
            self.assertEqual(len(out["documents"]), 1)
            timeout_stmts = [s for s in executed_sql if "statement_timeout" in s]
            # Initial outer timeout -> Pass-2 (the file-text budget) -> symmetric restore of
            # outer timeout
            self.assertGreaterEqual(len(timeout_stmts), 3, timeout_stmts)
            self.assertEqual(timeout_stmts[1],
                             f"SET LOCAL statement_timeout = '{sqlt.SP_TEXT_MAX_MS}ms'")
            self.assertEqual(timeout_stmts[2], timeout_stmts[0])
            # a Pass-2 timeout keeps the names' hit and says the files' text was not read
            unread = [g for g in out["gaps"] if g.get("subject") == "sharepoint"]
            self.assertEqual(len(unread), 1 if fail_body else 0, out["gaps"])
            if fail_body:
                self.assertEqual(unread[0]["reason"], "query_timeout")
                self.assertIn("file text", unread[0]["detail"])
                self.assertEqual(out["timed_out_sources"], ["sharepoint"])


class CertificatesOfAnalysisViewTests(unittest.TestCase):
    def test_certificates_of_analysis_registered_in_views_catalog_and_name_finder(self) -> None:
        self.assertIn("certificates_of_analysis", bv.VIEWS)
        v = bv.VIEWS["certificates_of_analysis"]
        cols = {c.name for c in v.cols}
        for col in ("product", "product_code", "lot", "manufacture_date", "document_date", "supplier", "customer"):
            self.assertIn(col, cols)
        self.assertFalse(v.covers)
        self.assertIn("certificates_of_analysis", sqlt._dictionary())
        self.assertIn("certificates_of_analysis", sql_cat.RULES_GENERIC)
        nf_views = {e[1] for e in name_finder.ENTITIES}
        self.assertIn("certificates_of_analysis", nf_views)
        self.assertIn("certificates_of_analysis", name_finder.OPTIONAL_VIEWS)

    def test_certificates_of_analysis_builds_rows_with_direct_and_linked_parties(self) -> None:
        coa = bv.Rec("CertificateOfAnalysis:1", "CertificateOfAnalysis", "sharepoint.certificates_of_analysis", "sp:qa")
        coa.handles["sharepoint://drive/coa-1@v1"] = "[]"
        for k, val in (
            ("product", "Synthetic Surfactant X"),
            ("product_code", "RAW-999"),
            ("lot", "LOT-2026-01"),
            ("manufacture_date", "2026-10-01"),
            ("document_date", "2026-10-05"),
        ):
            coa.cells[k] = [bv.Cell(val, None, None, k, 1, "[]", "sharepoint://drive/coa-1@v1")]

        sup = bv.Rec("Supplier:1", "Supplier", "portal.app_supplier", "biz:all")
        sup.handles["api://sup/1@1"] = "[]"
        sup.cells["name"] = [bv.Cell("Synth Chem Co", None, None, "name", 1, "[]", "api://sup/1@1")]
        cust = bv.Rec("Customer:1", "Customer", "portal.app_customer", "biz:all")
        cust.handles["api://cust/1@1"] = "[]"
        cust.cells["name"] = [bv.Cell("Demo Retail Inc", None, None, "name", 1, "[]", "api://cust/1@1")]
        po = bv.Rec("PurchaseOrder:1", "PurchaseOrder", "portal.app_purchase_order", "biz:all")
        so = bv.Rec("SalesOrder:1", "SalesOrder", "portal.app_sales_order", "biz:all")

        class _StubRd:
            def records(self, t, _props):
                if t == "PurchaseOrder":
                    return {"PurchaseOrder:1": po}
                if t == "SalesOrder":
                    return {"SalesOrder:1": so}
                return {}

            def linked(self, lt, _a, _b):
                if lt == bvce.PO_SUPPLIER_LINK:
                    return {"PurchaseOrder:1": [("Supplier:1", "[]")]}
                if lt == "SalesOrder.ordered_by":
                    return {"SalesOrder:1": [("Customer:1", "[]")]}
                return {}

        # d092bd347e: an order's supplier through its Sage PO invoices is its own read; none here
        with mock.patch.object(bvce, "billed_suppliers", return_value={}), \
                mock.patch.object(bvce, "_doc_records", return_value={"CertificateOfAnalysis:1": coa}), \
                mock.patch.object(bvce, "_doc_clusters", return_value=[bv.Thing([coa])]), \
                mock.patch.object(bvce, "supplier_things", return_value=({"Supplier:1": sup}, {"Supplier:1": bv.Thing([sup])})), \
                mock.patch.object(bvce, "customer_things", return_value=({"Customer:1": cust}, {"Customer:1": bv.Thing([cust])})), \
                mock.patch.object(
                    bvce,
                    "_doc_linked",
                    side_effect=lambda _rd, lt, *_a, **_kw: (
                        {"CertificateOfAnalysis:1": [("PurchaseOrder:1", "[]")]}
                        if lt == bvce.COA_PO_LINK
                        else {"CertificateOfAnalysis:1": [("SalesOrder:1", "[]")]}
                        if lt == bvce.COA_SO_LINK
                        else {}
                    ),
                ):
            rows = list(bvce._certificates_of_analysis(_StubRd(), dt.date(2026, 12, 4)))

        self.assertEqual(len(rows), 1)
        vals = rows[0].values
        self.assertEqual(vals["product"], "Synthetic Surfactant X")
        self.assertEqual(vals["product_code"], "RAW-999")
        self.assertEqual(vals["lot"], "LOT-2026-01")
        self.assertEqual(vals["manufacture_date"], dt.date(2026, 10, 1))
        self.assertEqual(vals["document_date"], dt.date(2026, 10, 5))
        self.assertEqual(vals["supplier"], "Synth Chem Co")
        self.assertEqual(vals["customer"], "Demo Retail Inc")

    def test_certificates_of_analysis_propagates_two_hop_intermediate_lineage_and_markings(self) -> None:
        coa = bv.Rec("CertificateOfAnalysis:2", "CertificateOfAnalysis", "sharepoint.certificates_of_analysis", "sp:qa")
        coa.handles["sharepoint://drive/coa-2@v1"] = "[]"
        coa.cells["product"] = [bv.Cell("Base Oil Z", None, None, "product", 1, "[]", "sharepoint://drive/coa-2@v1")]

        sup = bv.Rec("Supplier:2", "Supplier", "portal.app_supplier", "biz:all")
        sup.handles["api://sup/2@1"] = "[]"
        sup.cells["name"] = [bv.Cell("Synth Chem Co", None, None, "name", 1, "[]", "api://sup/2@1")]

        cust = bv.Rec("Customer:2", "Customer", "portal.app_customer", "biz:all")
        cust.handles["api://cust/2@1"] = "[]"
        cust.cells["name"] = [bv.Cell("Demo Retail Inc", None, None, "name", 1, "[]", "api://cust/2@1")]

        po = bv.Rec("PurchaseOrder:2", "PurchaseOrder", "portal.app_purchase_order", "po:restricted")
        po.handles["api://po/2@1"] = '["finance"]'
        so = bv.Rec("SalesOrder:2", "SalesOrder", "portal.app_sales_order", "so:restricted")
        so.handles["api://so/2@1"] = '["pii"]'

        class _StubRd:
            def records(self, t, _props):
                if t == "PurchaseOrder":
                    return {"PurchaseOrder:2": po}
                if t == "SalesOrder":
                    return {"SalesOrder:2": so}
                return {}

            def linked(self, lt, _a, _b):
                if lt == bvce.PO_SUPPLIER_LINK:
                    return {"PurchaseOrder:2": [("Supplier:2", "[]")]}
                if lt == "SalesOrder.ordered_by":
                    return {"SalesOrder:2": [("Customer:2", "[]")]}
                return {}

        # d092bd347e: an order's supplier through its Sage PO invoices is its own read; none here
        with mock.patch.object(bvce, "billed_suppliers", return_value={}), \
                mock.patch.object(bvce, "_doc_records", return_value={"CertificateOfAnalysis:2": coa}), \
                mock.patch.object(bvce, "_doc_clusters", return_value=[bv.Thing([coa])]), \
                mock.patch.object(bvce, "supplier_things", return_value=({"Supplier:2": sup}, {"Supplier:2": bv.Thing([sup])})), \
                mock.patch.object(bvce, "customer_things", return_value=({"Customer:2": cust}, {"Customer:2": bv.Thing([cust])})), \
                mock.patch.object(
                    bvce,
                    "_doc_linked",
                    side_effect=lambda _rd, lt, *_a, **_kw: (
                        {"CertificateOfAnalysis:2": [("PurchaseOrder:2", '["confidential"]')]}
                        if lt == bvce.COA_PO_LINK
                        else {"CertificateOfAnalysis:2": [("SalesOrder:2", '["internal_note"]')]}
                        if lt == bvce.COA_SO_LINK
                        else {}
                    ),
                ):
            (row,) = list(bvce._certificates_of_analysis(_StubRd(), dt.date(2026, 12, 4)))

        # Both intermediate PO and SO audiences, lineage reads, version marks, and first-hop link marks propagate
        self.assertIn("po:restricted", row.audience)
        self.assertIn("so:restricted", row.audience)
        self.assertIn("PurchaseOrder:2", row.reads)
        self.assertIn("SalesOrder:2", row.reads)
        self.assertIn('["finance"]', row.marks)
        self.assertIn('["pii"]', row.marks)
        self.assertIn('["confidential"]', row.marks)
        self.assertIn('["internal_note"]', row.marks)

    def test_names_lookup_includes_coa_when_served_and_excludes_when_absent(self) -> None:
        seen_sqls: list[str] = []
        tool = sqlt.SqlTool(SimpleNamespace())

        def fake_inner_call(self_t, args, actor, internal=False):
            if "sql" in args:
                self.assertIs(internal, True)
                seen_sqls.append(args["sql"])
                return {"columns": ["kind"], "rows": [], "scope": "names"}
            return orig_call(self_t, args, actor, internal=internal)

        orig_call = sqlt.SqlTool._call
        with mock.patch.object(tool, "_reader", return_value=(None, None)), \
                mock.patch.object(tool, "_store_handles", return_value=None), \
                mock.patch.object(tool, "_sharepoint_lists_for_actor", return_value=[]), \
                mock.patch.object(sqlt.SqlTool, "_call", fake_inner_call):
            # 1. When certificates_of_analysis IS served -> included in SQL
            with mock.patch.object(sqlt, "served_views", return_value=frozenset({"customers", "certificates_of_analysis"})):
                seen_sqls.clear()
                orig_call(tool, {"names": "surfactant"}, actor=object())
            self.assertEqual(len(seen_sqls), 1)
            self.assertIn("FROM certificates_of_analysis", seen_sqls[0])

            # 2. When certificates_of_analysis is NOT served -> excluded cleanly
            with mock.patch.object(sqlt, "served_views", return_value=frozenset({"customers", "products"})):
                seen_sqls.clear()
                orig_call(tool, {"names": "surfactant"}, actor=object())
            self.assertEqual(len(seen_sqls), 1)
            self.assertNotIn("certificates_of_analysis", seen_sqls[0])


class PlxBgSliceAndPromptBudgetTests(unittest.TestCase):
    def test_plx_bg_slice_memory_limits_raised_cleanly(self) -> None:
        # the sizes follow the jobs' measured concurrent peak (raised 12-14 to 22G/26G, then
        # max 24G): this checks the
        # shape (a soft limit under the hard one, never back under the 16G the jobs outgrew),
        # not one day's numbers
        import re
        text = (ROOT / "deploy/systemd/plx-bg.slice").read_text(encoding="utf-8")
        gb = {k: int(v) for k, v in re.findall(r"^(MemoryHigh|MemoryMax)=(\d+)G$", text, re.M)}
        self.assertEqual(sorted(gb), ["MemoryHigh", "MemoryMax"], text)
        self.assertGreater(gb["MemoryHigh"], 16)
        self.assertLess(gb["MemoryHigh"], gb["MemoryMax"])
        self.assertIn("MemorySwapMax=512M", text)
        self.assertIn("CPUWeight=15", text)
        self.assertIn("IOWeight=10", text)

if __name__ == "__main__":
    unittest.main()
