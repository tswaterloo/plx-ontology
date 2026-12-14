"""Wave 26B unit tests covering all 5 architectural fixes:
1. First-class ``biz.sharepoint_list_items`` & ``biz.mission_control_items`` views + ACL parity + catalog
2. ``Test Customer`` filtering (``test_records.py``, ``sales_invoices``, ``sales_invoice_lines``,
   ``sales_orders``, ``measures.json``), missing view columns (``supplier_po_number``, ``customer_code``),
   and ``sales_orders`` cross-system twin linkage
3. 1,000-row SQL cap + loud truncation metadata, safe read-only PG functions, measure ``default_filters``,
   and ``sales_order_lines JOIN sales_orders`` nested-loop join plan guard
4. ``plx.purchase_order_package`` ``_fit_budget()`` post-firewall envelope sizing (with
   ``pilot_purchase_orders`` + preserved ``status_counts`` & ``draft_purchase_orders``)
5. ``plx.search`` ``paged()`` shared outer deadline + in-memory trim without slow retry stacking
"""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
import time
import unittest
from unittest import mock

from ontology.json_contract import validate
from operating import measures as mmod
from operating import ontology_tools_packages as pkg
from operating import ontology_tools_search as ots
from operating import ontology_tools_sql as sqlt
from operating import ontology_tools_sql_catalog as sql_cat
from operating import ontology_tools_sql_check as sql_chk
from operating import ontology_tools_sql_narrow as sql_narrow
from operating import ontology_tools_sql_rows as sql_rows
from operating import test_records as tr
from operating.pg import access_classes as ac
from operating.pg import business_views as bv
from operating.pg import business_views_shipments as bvs_ship
from operating.pg import business_views_supply as bvs_sup
from operating.pg import business_views_work as bvw


def _cell(value, *, prop="x", num=None, currency=None, marks="[]", handle="api://h"):
    return bv.Cell(
        value=value, num=num, currency=currency, field_path=prop,
        recorded_at=None, marks=marks, handle=handle, unit=None, tax_basis=None, lineage="test",
    )


def _rec(oid, otype, binding, cells, *, aud="api:public.test", handle=None,
         lineages=None, vm="[]"):
    r = bv.Rec(oid, otype, binding, aud)
    r.handles[handle or f"api://{oid}"] = vm
    if lineages:
        r.lineages.update(lineages)
    for k, c in cells.items():
        r.cells[k] = [c]
    return r


class _StubReader(bv.Reader):
    def __init__(self, by_type, *, links=None, linked=None, id_types=None):
        super().__init__(None, None)
        self._by_type = by_type
        self._links = list(links or ())
        self._linked = linked or {}
        self._id_types = id_types or {}

    def records(self, object_type, props=None, *, include_empty=False):
        return dict(self._by_type.get(object_type, {}))

    def ids(self, object_type):
        return {oid: r.audience_key for oid, r in self._by_type.get(object_type, {}).items()}

    def identity_types(self, object_type):
        return list(self._id_types.get(object_type, ()))

    def link_rows(self, link_types, tiers=None):
        lt = set(link_types)
        ts = None if tiers is None else set(tiers)
        return [row for row in self._links if row[3] in lt and (ts is None or row[4] in ts)]

    def linked(self, link_type, ends, targets, tiers=None):
        raw = self._linked.get(link_type, {})
        return {k: [(t, m) for t, m in v if t in targets] for k, v in raw.items() if k in ends}


# --------------------------------------------------------------------------- Fix 1

class FirstClassWorkViewsTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 4)

    def test_views_registered_with_expected_schema_and_catalog_guidance(self) -> None:
        self.assertIn("sharepoint_list_items", bv.VIEWS)
        self.assertIn("mission_control_items", bv.VIEWS)
        self.assertEqual(bv.SQL_TYPES["jsonb"], "jsonb")

        sp = bv.VIEWS["sharepoint_list_items"]
        sp_cols = {c.name: c.kind for c in sp.cols}
        for col in ("list_id", "list_name", "site", "item_id", "item_type", "title",
                    "status", "owner", "assigned_to", "due_date", "updated_at",
                    "web_url", "source_system", "fields"):
            self.assertIn(col, sp_cols)
        self.assertEqual(sp_cols["fields"], "jsonb")
        self.assertFalse(sp.covers)

        mc = bv.VIEWS["mission_control_items"]
        mc_cols = {c.name: c.kind for c in mc.cols}
        for col in ("item_id", "item_kind", "project", "bucket", "title", "status",
                    "priority", "owner", "assigned_to", "due_date", "completed_at",
                    "updated_at", "source_system", "fields"):
            self.assertIn(col, mc_cols)
        self.assertEqual(mc_cols["fields"], "jsonb")
        self.assertFalse(mc.covers)

        self.assertIn("sharepoint_list_items", sql_cat.RULES_GENERIC)
        self.assertIn("mission_control_items", sql_cat.RULES_GENERIC)
        self.assertIn("sharepoint_list_items", sql_cat.GENERIC_ABOUT["records"][0])
        self.assertIn("mission_control_items", sql_cat.GENERIC_ABOUT["records"][0])

    def test_sharepoint_list_items_unpacks_fields_and_preserves_full_key_and_marks(self) -> None:
        sp_h = "sharepoint-list://site-a/list-1/42@g1-10"
        sp_rec = _rec(
            "SharePointListItem:gen.sharepoint.list_items:42",
            "SharePointListItem",
            "gen.sharepoint.list_items",
            {
                "id": _cell("42", handle=sp_h),
                "sharepoint_ids_list_id": _cell("list-guid-42", handle=sp_h),
                "web_url": _cell(
                    "https://example.sharepoint.com/sites/OpsSite/Lists/Daily%20Attendance/42_.000",
                    handle=sp_h,
                ),
                "created_by": _cell(json.dumps({"user": {"displayName": "Alex Ops"}}), handle=sp_h),
                "last_modified_date_time": _cell("2026-12-01T14:30:00Z", handle=sp_h),
                "fields": _cell(json.dumps({
                    "Title": "Shift Check",
                    "Status": "Present",
                    "Person": "Sam Worker",
                    "Date": "2026-12-01",
                    "CustomScore": "98",
                    "@odata.etag": "etag1",
                    "_UIVersionString": "1.0",
                }), handle=sp_h),
            },
            aud="sharepoint-list:site-a/list-guid-42",
            handle=sp_h,
        )
        exp_h = "sharepoint-list://site-b/exp-1/9@g1-11"
        exp_rec = _rec(
            "ExpenseReceipt:sharepoint.expense_receipts:9",
            "ExpenseReceipt",
            "sharepoint.expense_receipts",
            {
                "title": _cell("Travel Receipt", handle=exp_h),
                "vendor": _cell("Transit Co", handle=exp_h),
                "doc_date": _cell("2026-11-29", handle=exp_h),
                "amount": _cell("45.00", num=Decimal("45.00"), currency="CAD",
                               marks='["finance"]', handle=exp_h),
                "paid_by": _cell("Jordan", marks='["pii"]', handle=exp_h),
                "list_id": _cell("exp-list-1", handle=exp_h),
                "web_url": _cell("https://example.sharepoint.com/sites/Finance/Lists/Expenses/9_.000",
                                 handle=exp_h),
            },
            aud="sharepoint-list:site-b/exp-list-1",
            handle=exp_h,
        )

        def fake_work_records(rd, otype, props, schemes):
            if otype == "SharePointListItem":
                return {sp_rec.object_id: sp_rec}
            if otype == "ExpenseReceipt":
                return {exp_rec.object_id: exp_rec}
            return {}

        with mock.patch.object(bvw, "_work_records", side_effect=fake_work_records):
            rows = list(bvw._sharepoint_list_items(_StubReader({}), self.AS_OF))

        self.assertEqual(len(rows), 2)
        r0 = next(r for r in rows if r.values["item_type"] == "SharePointListItem")
        self.assertEqual(r0.values["list_name"], "Daily Attendance")
        self.assertEqual(r0.values["site"], "OpsSite")
        self.assertEqual(r0.values["item_id"], "42")
        self.assertEqual(r0.values["title"], "Shift Check")
        self.assertEqual(r0.values["status"], "Present")
        self.assertEqual(r0.values["owner"], "Alex Ops")
        self.assertEqual(r0.values["assigned_to"], "Sam Worker")
        self.assertEqual(r0.values["due_date"], dt.date(2026, 12, 1))
        self.assertIn(ac.FULL_KEY, r0.audience)
        self.assertIn("sharepoint-list:site-a/list-guid-42", r0.audience)
        unpacked = json.loads(r0.values["fields"])
        self.assertEqual(unpacked["CustomScore"], "98")
        self.assertNotIn("@odata.etag", unpacked)
        self.assertNotIn("_UIVersionString", unpacked)

        r1 = next(r for r in rows if r.values["item_type"] == "ExpenseReceipt")
        self.assertEqual(r1.values["list_name"], "Expenses")
        self.assertEqual(r1.values["owner"], "Jordan")
        self.assertIn(ac.FULL_KEY, r1.audience)
        self.assertEqual(json.loads(r1.col_marks["owner"]), ["pii"])
        self.assertEqual(json.loads(r1.col_marks["fields"]), ["finance", "pii"])

    def test_mission_control_items_preserves_mc_project_acl_and_planner_full_key(self) -> None:
        mc_h = "mc://live/tasks/TASK-900@g1-1"
        mc_task = _rec(
            "MCTask:mission_control.tasks:900",
            "MCTask",
            "mission_control.tasks",
            {
                "task_id": _cell("TASK-900", handle=mc_h),
                "title": _cell("Verify warehouse inventory", handle=mc_h),
                "stage": _cell("in_progress", handle=mc_h),
                "bucket": _cell("BKT-OPS", handle=mc_h),
                "priority": _cell("high", handle=mc_h),
                "assignee": _cell("None", marks='["pii"]', handle=mc_h),
                "accountable_owner": _cell("ops-lead@example.com", marks='["pii"]', handle=mc_h),
                "due_date": _cell("2026-12-10", handle=mc_h),
            },
            aud="mc:live/tasks/PRJ-OPS-CORE",
            handle=mc_h,
        )
        pl_h = "planner-task://plan-1/pt-77@g1-2"
        pl_task = _rec(
            "PlannerTask:meetings.planner_tasks:77",
            "PlannerTask",
            "meetings.planner_tasks",
            {
                "id": _cell("pt-77", handle=pl_h),
                "plan_id": _cell("plan-1", handle=pl_h),
                "plan_title": _cell("Ops Weekly", handle=pl_h),
                "bucket_name": _cell("Action Items", handle=pl_h),
                "title": _cell("Order calibration weights", handle=pl_h),
                "percent_complete": _cell("50", handle=pl_h),
                "priority": _cell("3", handle=pl_h),
                "due_at": _cell("2026-12-15T10:00:00Z", handle=pl_h),
            },
            aud="meetings:plan:plan-1",
            handle=pl_h,
        )

        def fake_work_records(rd, otype, props, schemes):
            if otype == "MCTask":
                return {mc_task.object_id: mc_task}
            if otype == "PlannerTask":
                return {pl_task.object_id: pl_task}
            return {}

        with mock.patch.object(bvw, "_work_records", side_effect=fake_work_records):
            rows = list(bvw._mission_control_items(_StubReader({}), self.AS_OF))

        self.assertEqual(len(rows), 2)
        rt = next(r for r in rows if r.values["item_kind"] == "task")
        self.assertEqual(rt.values["project"], "PRJ-OPS-CORE")
        self.assertEqual(rt.values["status"], "in_progress")
        self.assertIsNone(rt.values["assigned_to"])  # literal "None" cleaned to NULL
        self.assertEqual(rt.values["owner"], "ops-lead@example.com")
        self.assertEqual(rt.audience, {"mc:live/tasks/PRJ-OPS-CORE"})
        self.assertNotIn(ac.FULL_KEY, rt.audience)
        self.assertEqual(json.loads(rt.col_marks["owner"]), ["pii"])
        self.assertEqual(json.loads(rt.col_marks["fields"]), ["pii"])

        rp = next(r for r in rows if r.values["item_kind"] == "planner_task")
        self.assertEqual(rp.values["project"], "Ops Weekly")
        self.assertEqual(rp.values["status"], "in_progress")
        self.assertEqual(rp.values["priority"], "important")
        self.assertEqual(rp.values["due_date"], dt.date(2026, 12, 15))
        self.assertIn(ac.FULL_KEY, rp.audience)
        self.assertIn("meetings:plan:plan-1", rp.audience)


# --------------------------------------------------------------------------- Fix 2

class TestRecordsRevenueAndColumnsTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 4)

    def test_test_name_positive_and_negative_cases(self) -> None:
        for positive in (
            "Test Customer",
            "TEST CUSTOMER",
            "test customer 2",
            "Test Account",
            "Test Vendor LLC",
            "Test Supplier",
            "Test Client Corp",
            "TEST",
            "Laura TEST",
        ):
            self.assertTrue(tr.is_test([], parties=[positive]), f"must flag {positive!r}")

        for real_name in (
            "Test Kitchen Inc",
            "Materials Testing Lab",
            "Latest Trends",
            "XYZ Lab Test",
            "Covid test",
            "Contest Corp",
            "ProTest Labs",
            "Quality Testing Services",
        ):
            self.assertFalse(tr.is_test([], parties=[real_name]), f"must NOT flag {real_name!r}")

    def test_invoice_heads_excludes_test_customer_by_default_and_keeps_real_names(self) -> None:
        cust_test = _rec("Customer:bc.customers:t1", "Customer", "bc.customers",
                         {"name": _cell("Test Customer"), "code": _cell("C00410")})
        cust_real = _rec("Customer:portal.sage_ar_customer:r1", "Customer", "portal.sage_ar_customer",
                         {"name": _cell("Test Kitchen Inc"), "code": _cell("TK001")})
        inv_test = _rec("SalesInvoice:bc.sales_invoices:t1", "SalesInvoice", "bc.sales_invoices",
                        {"bc_number": _cell("PS-INV999"), "subtotal": _cell("100", num=Decimal("100"), currency="CAD")})
        inv_real = _rec("SalesInvoice:portal.sage_oe_invoice_header:r1", "SalesInvoice",
                        "portal.sage_oe_invoice_header",
                        {"invoice_number": _cell("IN900001"), "subtotal": _cell("250", num=Decimal("250"), currency="CAD")})
        rd = _StubReader(
            {
                "Customer": {cust_test.object_id: cust_test, cust_real.object_id: cust_real},
                "SalesInvoice": {inv_test.object_id: inv_test, inv_real.object_id: inv_real},
            },
            linked={
                "SalesInvoice.billed_to": {
                    inv_test.object_id: [(cust_test.object_id, "[]")],
                    inv_real.object_id: [(cust_real.object_id, "[]")],
                },
            },
        )
        heads = bv._invoice_heads(rd)
        self.assertNotIn(inv_test.object_id, heads)
        self.assertIn(inv_real.object_id, heads)
        self.assertFalse(heads[inv_real.object_id].values["is_test"])

        # Opt-in include_test=True still tags is_test=True cleanly
        all_heads = bv._invoice_heads(rd, include_test=True)
        self.assertIn(inv_test.object_id, all_heads)
        self.assertTrue(all_heads[inv_test.object_id].values["is_test"])

    def test_sales_orders_exposes_is_test_and_cross_system_linked_twins(self) -> None:
        cust = _rec("Customer:portal.sage_ar_customer:c1", "Customer", "portal.sage_ar_customer",
                    {"name": _cell("Botanical Co"), "code": _cell("BOT01")})
        so_sage = _rec(
            "SalesOrder:portal.sage_oe_order_header:1", "SalesOrder", "portal.sage_oe_order_header",
            {
                "order_number": _cell("OR900100"),
                "customer_po": _cell("PO-777"),
                "order_date": _cell("2026-01-10"),
                "sage_complete_code": _cell("1"),
                "sage_order_type": _cell("1"),
            },
            lineages={"sage_bronze"},
        )
        so_fm = _rec(
            "SalesOrder:portal.fm_order_entry:1", "SalesOrder", "portal.fm_order_entry",
            {
                "customer_po": _cell("PO-777"),
                "status": _cell("Shipped"),
            },
            lineages={"fm_bronze"},
        )
        so_portal = _rec(
            "SalesOrder:portal.app_sales_order:1", "SalesOrder", "portal.app_sales_order",
            {
                "order_number": _cell("SO-FM-99"),
                "customer_po": _cell("PO-777"),
                "order_date": _cell("2026-01-10"),
                "status": _cell("Shipped"),
            },
            lineages={"gold_native_staging"},
        )
        rd = _StubReader(
            {
                "Customer": {cust.object_id: cust},
                "SalesOrder": {
                    so_sage.object_id: so_sage,
                    so_fm.object_id: so_fm,
                    so_portal.object_id: so_portal,
                },
                "SalesOrderLine": {},
                "SalesInvoice": {},
                "Shipment": {},
            },
            links=[
                (so_fm.object_id, so_sage.object_id, "[]", "SalesOrder.erp_order", "corroborated"),
                (so_portal.object_id, so_fm.object_id, "[]", "SalesOrder.same_record_as", "verified"),
            ],
            linked={
                "SalesOrder.ordered_by": {
                    so_sage.object_id: [(cust.object_id, "[]")],
                    so_fm.object_id: [(cust.object_id, "[]")],
                    so_portal.object_id: [(cust.object_id, "[]")],
                },
            },
            id_types={"SalesOrder": ["SalesOrder.same_record_as", "SalesOrder.erp_order"]},
        )
        rows = list(bv._sales_orders(rd, self.AS_OF))
        by_num = {r.values.get("order_number"): r for r in rows}
        sage_row = by_num["OR900100"]
        portal_row = by_num["SO-FM-99"]

        self.assertFalse(sage_row.values["is_test"])
        self.assertEqual(sage_row.values["linked_systems"], "filemaker,portal,sage")
        self.assertIn("SO-FM-99", sage_row.values["linked_orders"])
        self.assertIn("filemaker", sage_row.values["linked_orders"])
        self.assertEqual(portal_row.values["linked_systems"], "filemaker,portal,sage")
        self.assertIn("OR900100", portal_row.values["linked_orders"])
        # ACL enforcement: peer record ids recorded on linked_systems & linked_orders
        self.assertIn(so_portal.object_id, sage_row.col_reads["linked_orders"])
        self.assertIn(so_fm.object_id, sage_row.col_reads["linked_orders"])

    def test_missing_view_columns_declared_on_purchase_order_lines_and_shipments(self) -> None:
        pol_cols = {c.name for c in bv.VIEWS["purchase_order_lines"].cols}
        self.assertIn("supplier_po_number", pol_cols)
        ship_cols = {c.name for c in bv.VIEWS["shipments"].cols}
        self.assertIn("customer_code", ship_cols)
        si_cols = {c.name for c in bv.VIEWS["sales_invoices"].cols}
        sil_cols = {c.name for c in bv.VIEWS["sales_invoice_lines"].cols}
        so_cols = {c.name for c in bv.VIEWS["sales_orders"].cols}
        self.assertIn("is_test", si_cols)
        self.assertIn("is_test", sil_cols)
        self.assertIn("is_test", so_cols)
        self.assertIn("linked_systems", so_cols)
        self.assertIn("linked_orders", so_cols)

    def test_measures_exclude_is_test_and_count_revenue_pilot_unless_asked_not_to(self) -> None:
        # 12-05: test records are left out by the one record class, a stated parameter
        # (test_records, off by default) every measure over a business record view carries
        ms = mmod.base_measures()
        # the stored class, read plain over the view (never the is_test flag or a row read)
        test = "coalesce({0}.record_class, '') = 'test'"
        for mid in ("revenue", "gross_margin", "units_sold", "invoices_issued",
                    "orders_booked", "open_orders"):
            m = ms[mid]
            params = {p["id"]: p for p in mmod.parameters_of(m)}
            self.assertEqual((params["test_records"]["excludes_where"],
                              params["test_records"]["default"]),
                             (test.format(m["view"]), False), mid)
            self.assertNotIn("is_test", m["where"], mid)
            self.assertEqual(m["version"], mmod.version(m), mid)
        sql_rev, entry_rev = mmod.statement("revenue")
        self.assertIn(f"({test.format('sales_invoice_lines')}) IS NOT TRUE", sql_rev)
        # a pilot record is counted by default; the exclusion is the named parameter bc_pilot, the
        # record class too (``measures.bc_pilot_sql``), never the raw flag
        self.assertNotIn(f"{mmod.bc_pilot_sql('sales_invoice_lines')} IS NOT TRUE", sql_rev)
        sql_off, entry_off = mmod.statement("revenue", parameters={"bc_pilot": False})
        self.assertIn(f"{mmod.bc_pilot_sql('sales_invoice_lines')} IS NOT TRUE", sql_off)
        self.assertNotIn("(pilot) IS NOT TRUE", sql_off)
        self.assertIn("default_filters", entry_rev)
        self.assertFalse(any(e["parameter"] == "bc_pilot"
                             for e in entry_rev["default_filters"]["active_exclusions"]))
        self.assertTrue(any(e["parameter"] == "bc_pilot"
                            for e in entry_off["default_filters"]["active_exclusions"]))


# --------------------------------------------------------------------------- Fix 3

class SqlCapFunctionsMeasuresAndJoinPlanTests(unittest.TestCase):
    def test_grouped_aggregate_returns_over_200_rows_and_loud_truncation_metadata(self) -> None:
        self.assertGreaterEqual(sql_rows.SHOWN_ROWS, 1000)
        # 350 compact grouped rows fit within MAX_BYTES and are NOT silently truncated at 200
        compact_rows = [(f"CUST-{i:04d}", "CAD", Decimal(f"{1000 + i}.00")) for i in range(350)]
        shown, cut, _ = sql_rows._shown("sql://0123456789abcdef0123", ["customer", "cur", "rev"],
                                        compact_rows, 0, {})
        self.assertFalse(cut)
        self.assertEqual(len(shown), 350)

        # Contract validates 350 rows cleanly
        contracts = json.loads(
            (Path(__file__).resolve().parents[1] / "ontology_tool_contracts.json").read_text("utf-8")
        )
        tool = sqlt.SqlTool(None)
        fake_got = {
            "cols": ["customer", "cur", "rev"],
            "rows": compact_rows,
            "stopped": False,
            "built": "2026-12-04T00:00:00+00:00",
            "profile": {"rows": 350, "exact": True, "columns": []},
            "sources": [],
            "read_at": "2026-12-04T00:00:00+00:00",
            "views": ["sales_invoice_lines"],
            "withheld": {},
        }
        presented = tool._present("SELECT customer, cur, rev FROM sales_invoice_lines",
                                  fake_got, None, time.monotonic())
        self.assertEqual(presented["row_count"], 350)
        self.assertFalse(presented["truncated"])
        self.assertEqual(validate(presented, contracts["tools"]["plx.sql"]["output"], root=contracts), [])

        # Over-limit result emits loud truncation metadata (total_rows, shown_rows, WARNING note)
        big_rows = [(f"CUST-{i:04d}", "CAD", Decimal(f"{i}.00")) for i in range(1500)]
        fake_got_big = {**fake_got, "rows": big_rows, "profile": {"rows": 1500, "exact": True, "columns": []}}
        presented_big = tool._present("SELECT customer, cur, rev FROM sales_invoice_lines",
                                      fake_got_big, None, time.monotonic())
        self.assertTrue(presented_big["truncated"])
        self.assertEqual(presented_big["total_rows"], 1500)
        self.assertEqual(presented_big["shown_rows"], len(presented_big["rows"]))
        self.assertLess(presented_big["shown_rows"], 1500)
        self.assertIn("WARNING: TRUNCATED RESULT", presented_big["note"])

    def test_safe_readonly_pg_functions_allowed_and_dangerous_blocked(self) -> None:
        safe_queries = [
            "SELECT array_to_string(array_agg(DISTINCT customer), ', ') FROM sales_orders",
            "SELECT string_agg(order_number, ', ') FROM sales_orders",
            "SELECT regexp_replace(customer, '[^A-Za-z0-9 ]', '', 'g') FROM sales_orders",
            "SELECT coalesce(nullif(customer, ''), 'unknown'), greatest(1, 2), least(1, 2) FROM sales_orders",
            "SELECT jsonb_array_elements_text(fields->'tags') FROM sharepoint_list_items",
            "SELECT jsonb_path_exists(fields, '$.Status') FROM sharepoint_list_items",
            "SELECT regexp_split_to_array(order_number, '-') FROM sales_orders",
            "SELECT any_value(status) FROM sales_orders",
        ]
        for q in safe_queries:
            self.assertTrue(sql_chk.check(q), q)

        blocked_queries = [
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT pg_sleep(5)",
            "SELECT set_config('plx.held', '{[1,100)}', true)",
            "SELECT current_setting('plx.held', true)",
            "SELECT dblink('dbname=x', 'SELECT 1')",
            "SELECT lo_import('/etc/passwd')",
            "SELECT version()",
            "SELECT query_to_xml('SELECT 1', true, true, '')",
        ]
        for q in blocked_queries:
            with self.assertRaises(sqlt.ToolError, msg=q):
                sql_chk.check(q)

    def test_named_measures_surface_default_filters_summary(self) -> None:
        for mid in ("open_orders", "orders_booked", "purchases_ordered", "revenue"):
            _, entry = mmod.statement(mid)
            df = entry.get("default_filters")
            self.assertIsInstance(df, dict, mid)
            self.assertTrue(df.get("summary"), mid)
            self.assertIsInstance(df.get("active_exclusions"), list, mid)
        _, oo = mmod.statement("open_orders")
        self.assertIn("nothing_outstanding=false", oo["default_filters"]["summary"])

    def test_nested_loop_outer_seq_scan_with_join_filter_triggers_hash_join(self) -> None:
        # Exact p31 shape: outer costly Seq Scan on sales_order_lines + inner Materialize ->
        # Subquery Scan -> Index Scan on sales_orders with a cartesian Join Filter.
        p31_plan = [{
            "Plan": {
                "Node Type": "Nested Loop",
                "Join Filter": "(t.order_handle = o.handle)",
                "Total Cost": 27375.03,
                "Plans": [
                    {"Node Type": "Seq Scan", "Relation Name": "sales_order_lines", "Total Cost": 27035.31},
                    {
                        "Node Type": "Materialize",
                        "Total Cost": 167.14,
                        "Plans": [{
                            "Node Type": "Subquery Scan",
                            "Total Cost": 167.11,
                            "Plans": [{"Node Type": "Index Scan", "Relation Name": "sales_orders", "Total Cost": 167.05}],
                        }],
                    },
                ],
            }
        }]
        hash_plan = [{
            "Plan": {
                "Node Type": "Hash Join",
                "Total Cost": 27226.75,
                "Plans": [
                    {"Node Type": "Seq Scan", "Relation Name": "sales_order_lines", "Total Cost": 27035.31},
                    {"Node Type": "Hash", "Total Cost": 167.11},
                ],
            }
        }]
        self.assertTrue(sql_narrow.has_nested_seq_scan(p31_plan[0]["Plan"]))

        seen_sql: list[str] = []

        class _FakePg:
            def execute(self, sql):
                seen_sql.append(sql)
                return mock.Mock(fetchone=lambda: (hash_plan,))

        got = sql_narrow.avoid_nested_seq_scan(_FakePg(), "SELECT 1", p31_plan)
        self.assertEqual(got[0]["Plan"]["Node Type"], "Hash Join")
        self.assertIn("SET LOCAL enable_nestloop = off", seen_sql)
        self.assertNotIn("SET LOCAL enable_nestloop = on", seen_sql)


# --------------------------------------------------------------------------- Fix 4

class PurchaseOrderPackageBudgetTests(unittest.TestCase):
    def test_large_supplier_package_with_pilot_pos_fits_mcp_envelope_and_preserves_summary(self) -> None:
        from operating import mcp_server

        pos = []
        for i in range(45):
            st = "open" if i < 3 else ("draft" if i < 7 else "closed")
            pos.append({
                "po_number": f"PO-{2000 + i}",
                "supplier_po_number": f"FM-{5000 + i}",
                "supplier": "Specialty Ingredients Ltd.",
                "order_date": f"2026-{(i % 12) + 1:02d}-10",
                "status": st,
                "verdict": "late" if st == "open" else "closed",
                "total": f"{1200 + i * 10}.00",
                "total_currency": "USD",
                "source_systems": "filemaker,portal",
                "pilot": False,
                "handle": f"api://public.app_purchase_order/po-{i:03d}@v1",
                "verdict_reason": "Detailed status explanation " * 8,
            })
        pilot_pos = [
            {
                "po_number": f"BC-PO-{3000 + i}",
                "supplier_po_number": None,
                "supplier": "Specialty Ingredients Ltd.",
                "order_date": f"2026-11-{(i % 28) + 1:02d}",
                "status": "draft" if i < 2 else "open",
                "verdict": "draft" if i < 2 else "on_time",
                "total": f"{500 + i * 25}.00",
                "total_currency": "CAD",
                "source_systems": "bc",
                "pilot": True,
                "handle": f"bc://prod/co1/purchaseOrders/p-{i:03d}@v1",
            }
            for i in range(20)
        ]
        lines = [
            {
                "po_number": f"PO-{2000 + (i % 45)}",
                "item_code": f"RM-{i:04d}",
                "description": f"Raw ingredient lot specification line {i} " + ("detail " * 12),
                "ordered_quantity": "100",
                "unit_price": "12.50",
                "unit_price_currency": "USD",
                "line_total": "1250.00",
                "line_total_currency": "USD",
                "handle": f"api://public.app_purchase_order_line/ln-{i:03d}@v1",
            }
            for i in range(80)
        ]
        draft_pos = [
            {
                "po_number": r["po_number"],
                "supplier_po_number": r.get("supplier_po_number"),
                "order_date": r["order_date"],
                "total": r["total"],
                "total_currency": r["total_currency"],
                "pilot": r["pilot"],
                "handle": r["handle"],
            }
            for r in [*pos, *pilot_pos]
            if r["status"] == "draft"
        ]
        raw = {
            "ok": True,
            "as_of": "2026-12-04",
            "summary": {
                "po_count": len(pos),
                "pilot_po_count": len(pilot_pos),
                "status_counts": {
                    "open": 3 + 18, "draft": 4 + 2, "closed": 38, "unknown": 0,
                    "pilot": 20, "non_pilot_total": 45, "total": 65,
                },
                "draft_purchase_orders": draft_pos,
                "line_count": len(lines),
                "po_totals_by_currency": {"USD": "63900.00"},
                "pilot_totals_by_currency": {"CAD": "14750.00"},
            },
            "purchase_orders": pos,
            "pilot_purchase_orders": pilot_pos,
            "lines": lines,
            "receipts": [],
            "receipt_lines": [],
            "supplier_invoices": [],
            "freight_and_customs": {"freight_bills": [], "carrier_broker_ap_invoices": [], "linked_chain_records": []},
            "po_events": [],
            "emails": [],
            "teams_messages": [],
            "attachments": [],
            "withheld_columns": [],
            "partial": False,
        }
        # Confirm raw payload would have blown way past MAX_RESULT_BYTES before our fix
        self.assertGreater(pkg._envelope_budget_bytes(raw, pkg.PO_PACKAGE), mcp_server.MAX_RESULT_BYTES)

        # 12-04: the Ask's own bound holds it whole, every pilot order listed
        import copy
        from operating.tests import result_window
        whole = pkg._finalize_package(copy.deepcopy(raw), pkg.PO_PACKAGE)
        self.assertFalse(whole.get("truncated"))
        self.assertEqual(len(whole["pilot_purchase_orders"]), len(pilot_pos))
        self.assertLessEqual(pkg._envelope_budget_bytes(whole, pkg.PO_PACKAGE),
                             pkg._PACKAGE_ENVELOPE_BUDGET_BYTES)
        # past its budget (the small window) it is cut, said, and its summary kept
        final = result_window.finalize_small(raw, pkg.PO_PACKAGE)
        env_bytes = pkg._envelope_budget_bytes(final, pkg.PO_PACKAGE)
        self.assertLessEqual(env_bytes, result_window.SMALL_PACKAGE_ENVELOPE_BYTES)
        self.assertLessEqual(env_bytes + 4000, mcp_server.MAX_RESULT_BYTES)  # capture-label headroom!
        self.assertTrue(final.get("truncated"))
        # Exact top-level summary counts AND full draft PO list MUST survive trimming
        self.assertEqual(final["summary"]["status_counts"]["draft"], 6)
        self.assertEqual(final["summary"]["status_counts"]["pilot"], 20)
        self.assertEqual(len(final["summary"]["draft_purchase_orders"]), 6)
        self.assertEqual(
            {d["po_number"] for d in final["summary"]["draft_purchase_orders"]},
            {d["po_number"] for d in draft_pos},
        )


# --------------------------------------------------------------------------- Fix 5

class SearchPagedDeadlineAndTrimTests(unittest.TestCase):
    def test_slow_or_timed_out_paged_trims_in_memory_without_retry(self) -> None:
        calls: list[dict] = []

        def slow_search(args):
            calls.append(dict(args))
            time.sleep(0.18)
            docs = [
                {
                    "citation": f"graph-mail://box/{i:04d}",
                    "kind": "email",
                    "date": "2026-12-01",
                    "snippet": {"untrusted_text": "z" * 1800},
                }
                for i in range(40)
            ]
            return {
                "documents": docs,
                "searched": {"sources": ["graph_mail", "sharepoint"]},
                "gaps": [],
                "timed_out_sources": ["sharepoint"],
                "completeness": {
                    "complete": False, "truncated": True, "returned": len(docs),
                    "next_cursor": "c1:40", "reason": "page_cap",
                },
                "coverage": {"shown": len(docs), "matched": None,
                             "matched_basis": "not counted: more items match than this page lists; its cursor continues them",
                             "sources": ["graph_mail", "sharepoint"]},
            }

        fits = lambda r: ots._encoded(r) <= 15_000
        with mock.patch.object(ots, "OUTER_TIMEOUT_SECONDS", 0.5):
            t0 = time.monotonic()
            got = ots.paged(slow_search, {"query": "broad", "limit": 50}, fits)
            elapsed = time.monotonic() - t0

        # Zero retry loops on slow/timed-out search — trimmed in memory in <1ms!
        self.assertEqual(len(calls), 1)
        self.assertLess(elapsed, 0.45)
        self.assertTrue(fits(got))
        self.assertGreater(len(got["documents"]), 0)
        self.assertLess(len(got["documents"]), 40)
        self.assertEqual(got["completeness"]["reason"], "result_trimmed")
        self.assertTrue(got["completeness"]["truncated"])
        self.assertEqual(got["completeness"]["returned"], len(got["documents"]))
        self.assertEqual(got["coverage"]["shown"], len(got["documents"]))

    def test_paged_shares_single_outer_deadline_with_run(self) -> None:
        seen_deadlines: list[float | None] = []

        def spy_search(args):
            seen_deadlines.append(ots._PAGED_DEADLINE.get())
            return {
                "documents": [{"citation": "graph-mail://box/1", "kind": "email",
                               "snippet": {"untrusted_text": "short"}}],
                "searched": {"sources": ["graph_mail"]},
                "gaps": [],
                "completeness": {"complete": True, "truncated": False, "returned": 1},
            }

        with mock.patch.object(ots, "OUTER_TIMEOUT_SECONDS", 5.0):
            t0 = time.monotonic()
            ots.paged(spy_search, {"query": "quick"}, lambda r: True)
            self.assertIsNone(ots._PAGED_DEADLINE.get())  # cleanly reset in finally
        self.assertEqual(len(seen_deadlines), 1)
        self.assertIsNotNone(seen_deadlines[0])
        self.assertAlmostEqual(seen_deadlines[0] - t0, 5.0, delta=0.5)


# --------------------------------------------------------------------------- Neon Review Regressions

class NeonReviewRegressionTests(unittest.TestCase):
    AS_OF = dt.date(2026, 12, 4)

    def test_p0_1_covered_ver_watermark_fail_closed_and_gating(self) -> None:
        class _FakeCursor:
            def __init__(self, row):
                self._row = row

            def fetchone(self):
                return self._row

        class _FakeConn:
            def __init__(self, covered_ver, *, raise_err=False):
                self._covered_ver = covered_ver
                self._raise_err = raise_err

            def execute(self, sql, params=None):
                if self._raise_err:
                    raise RuntimeError("relation ontology.people_excluded_state does not exist")
                return _FakeCursor((self._covered_ver,))

        raw_rows = [
            {
                "object_id": "sp1", "binding_id": "gen.sp", "audience_key": "sp:1",
                "ver": 100, "l1_handle": "sharepoint-list://s/l/1", "vm": "[]",
                "lineage": "sp", "property": "id", "field_path": "id", "value": "1",
                "value_num": None, "currency": None, "recorded_at": None,
                "km": "[]", "unit": None, "tax_basis": None,
            },
            {
                "object_id": "sp2", "binding_id": "gen.sp", "audience_key": "sp:1",
                "ver": 101, "l1_handle": "sharepoint-list://s/l/2", "vm": "[]",
                "lineage": "sp", "property": "id", "field_path": "id", "value": "2",
                "value_num": None, "currency": None, "recorded_at": None,
                "km": "[]", "unit": None, "tax_basis": None,
            },
            {
                "object_id": "mc1", "binding_id": "mc.t", "audience_key": "mc:p",
                "ver": 999, "l1_handle": "mc://p/t1", "vm": "[]",
                "lineage": "mc", "property": "task_id", "field_path": "task_id", "value": "t1",
                "value_num": None, "currency": None, "recorded_at": None,
                "km": "[]", "unit": None, "tax_basis": None,
            },
        ]

        class _WorkReader(bv.Reader):
            def __init__(self, conn):
                super().__init__(conn, None)

            def removed(self, object_type):
                return frozenset()

            def hidden(self):
                return frozenset()

            def _rows(self, sql, params):
                return list(raw_rows)

        # Missing / erroring state -> fail closed for non-business schemes
        rd_err = _WorkReader(_FakeConn(None, raise_err=True))
        self.assertEqual(bvw._work_records(rd_err, "SharePointListItem", ("id",), ("sharepoint-list",)), {})
        # NULL covered_ver -> fail closed for non-business schemes, but mc:// (BUSINESS_SCHEMES) passes!
        rd_null = _WorkReader(_FakeConn(None))
        self.assertEqual(bvw._work_records(rd_null, "SharePointListItem", ("id",), ("sharepoint-list",)), {})
        mc_got = bvw._work_records(rd_null, "MCTask", ("task_id",), ("mc",))
        self.assertIn("mc1", mc_got)
        # covered_ver = 100 -> admits ver <= 100 (sp1), skips ver > 100 (sp2)
        rd_ok = _WorkReader(_FakeConn(100))
        sp_got = bvw._work_records(rd_ok, "SharePointListItem", ("id",), ("sharepoint-list",))
        self.assertEqual(set(sp_got), {"sp1"})

    def test_p0_2_version_level_markings_never_dropped_across_all_work_types(self) -> None:
        sp = _rec("sp1", "SharePointListItem", "gen.sp", {
            "id": _cell("1", handle="sharepoint-list://s/l/1"),
            "fields": _cell(json.dumps({"Title": "T"}), handle="sharepoint-list://s/l/1"),
        }, aud="sp:1", handle="sharepoint-list://s/l/1", vm='["pii"]')
        exp = _rec("exp1", "ExpenseReceipt", "gen.sp", {
            "merchant_name": _cell("Cafe", handle="sharepoint-list://s/l/2"),
        }, aud="sp:exp", handle="sharepoint-list://s/l/2", vm='["finance","pii"]')
        vie = _rec("vie1", "VendorInvoiceEntry", "gen.sp", {
            "vendor": _cell("Acme", handle="sharepoint-list://s/l/3"),
        }, aud="sp:vie", handle="sharepoint-list://s/l/3", vm='["finance"]')
        mct = _rec("mct1", "MCTask", "mc.tasks", {
            "task_id": _cell("t1", handle="mc://p/t1"),
            "title": _cell("Do X", handle="mc://p/t1"),
        }, aud="mc:p", handle="mc://p/t1", vm='["pii"]')
        mca = _rec("mca1", "MCApproval", "mc.approvals", {
            "gate_id": _cell("g1", handle="mc://p/g1"),
        }, aud="mc:p", handle="mc://p/g1", vm='["finance"]')
        pl = _rec("pl1", "PlannerTask", "gen.planner", {
            "task_id": _cell("pt1", handle="planner-task://plan/pt1"),
            "title": _cell("Plan X", handle="planner-task://plan/pt1"),
        }, aud="pl:1", handle="planner-task://plan/pt1", vm='["pii"]')

        by_type = {
            "SharePointListItem": {"sp1": sp},
            "ExpenseReceipt": {"exp1": exp},
            "VendorInvoiceEntry": {"vie1": vie},
            "MCTask": {"mct1": mct},
            "MCApproval": {"mca1": mca},
            "PlannerTask": {"pl1": pl},
        }
        rd = _StubReader(by_type)
        with mock.patch.object(bvw, "_work_records", side_effect=lambda _rd, otype, _p, _s: by_type.get(otype, {})):
            sp_rows = {r.objects[0]: r for r in bvw._sharepoint_list_items(rd, self.AS_OF)}
            mc_rows = {r.objects[0]: r for r in bvw._mission_control_items(rd, self.AS_OF)}

        self.assertIn('["pii"]', sp_rows["sp1"].marks)
        self.assertIn('["finance","pii"]', sp_rows["exp1"].marks)
        self.assertIn('["finance"]', sp_rows["vie1"].marks)
        self.assertIn('["pii"]', mc_rows["mct1"].marks)
        self.assertIn('["finance"]', mc_rows["mca1"].marks)
        self.assertIn('["pii"]', mc_rows["pl1"].marks)

    def test_p0_3_sharepoint_owner_fallback_preserves_created_by_pii_marking(self) -> None:
        h = "sharepoint-list://site/list/7"
        sp = _rec("sp7", "SharePointListItem", "gen.sp", {
            "id": _cell("7", handle=h),
            "created_by": _cell(json.dumps({"user": {"displayName": "Jane Secret"}}),
                                marks='["pii"]', handle=h),
            "fields": _cell(json.dumps({"Title": "Item 7", "Owner": {}}),
                            marks="[]", handle=h),
        }, aud="sp:1", handle=h)
        rd = _StubReader({"SharePointListItem": {"sp7": sp}})
        with mock.patch.object(bvw, "_work_records", side_effect=lambda _rd, otype, _p, _s: {"sp7": sp} if otype == "SharePointListItem" else {}):
            rows = list(bvw._sharepoint_list_items(rd, self.AS_OF))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].values["owner"], "Jane Secret")
        self.assertEqual(rows[0].col_marks.get("owner"), '["pii"]')

    def test_p1_4_merge_col_marks_canonical_compact_json_in_marking_sets(self) -> None:
        from ontology import store_ddl
        h = "sharepoint-list://site/list/9"
        exp = _rec("exp9", "ExpenseReceipt", "gen.sp", {
            "vendor": _cell("Hotel", marks='["finance"]', handle=h),
            "paid_by": _cell("Alice", marks='["pii"]', handle=h),
        }, aud="sp:exp", handle=h)
        rd = _StubReader({"ExpenseReceipt": {"exp9": exp}})
        with mock.patch.object(bvw, "_work_records", side_effect=lambda _rd, otype, _p, _s: {"exp9": exp} if otype == "ExpenseReceipt" else {}):
            rows = list(bvw._sharepoint_list_items(rd, self.AS_OF))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].col_marks["fields"], '["finance","pii"]')
        self.assertIn(rows[0].col_marks["fields"], store_ddl.MARKING_SETS)

    def test_p1_5_currency_audit_margin_sql_reads_the_class_over_its_alias(self) -> None:
        from operating import currency_audit, governed_truth
        margin_where = governed_truth.governed_where("gross_margin", alias="l")
        rendered = currency_audit._MARGIN_AUDIT_SQL.format(schema="biz_sql", margin_where=margin_where,
                                                      **currency_audit._FX_SQL)
        self.assertIn(mmod.record_class_sql("l"), rendered)
        self.assertNotIn("sales_invoice_lines.record_class", rendered)
        self.assertNotIn("to_jsonb", rendered)

        executed_sqls: list[str] = []

        class _FakeCur:
            description = ()

            def fetchall(self):
                return []

        class _FakePg:
            def execute(self, sql, params=None):
                executed_sqls.append(sql)
                return _FakeCur()

        currency_audit.load_currency_audit_from_pg(_FakePg(), guarded_schema="biz_sql", year=2026)
        margin_sql = [s for s in executed_sqls if "margin_usd" in s][0]
        self.assertIn(mmod.record_class_sql("l"), margin_sql)
        self.assertNotIn("sales_invoice_lines.record_class", margin_sql)

    def test_p1_6_sales_orders_linked_orders_and_systems_propagate_peer_acl(self) -> None:
        sage = _rec("so_s", "SalesOrder", "portal.sage_oe_order_header", {
            "order_number": _cell("SO-100", handle="api://s/100"),
            "customer_po": _cell("PO-100", handle="api://s/100"),
            "order_date": _cell("2026-11-01", handle="api://s/100"),
        }, aud="api:sage", handle="api://s/100")
        portal = _rec("so_p", "SalesOrder", "portal.app_order", {
            "order_number": _cell("SO-P-100", handle="api://p/100"),
            "customer_po": _cell("PO-100", handle="api://p/100"),
            "order_date": _cell("2026-11-01", handle="api://p/100"),
        }, aud="api:portal", handle="api://p/100")
        sage_order = bv.Order(
            thing=bv.Thing([sage]), status="closed", reason=None, wanted=None, value=None,
            lines=[], carrier=None, reads={}, link_marks=set(),
        )
        portal_order = bv.Order(
            thing=bv.Thing([portal], link_marks={'["pii"]'}),
            status="open", reason=None, wanted=None, value=None,
            lines=[], carrier=None,
            reads={"inv_secret": {"api://inv/1"}, "ship_aud_only": set()},
            link_marks={'["finance"]'},
        )
        fake_model = {
            "orders": {"so_s": sage_order, "so_p": portal_order},
            "settle_days": 30,
            "solid_twins": {"so_s": (["so_p"], {'["hr"]'})},
        }
        rd = _StubReader({"SalesOrder": {"so_s": sage, "so_p": portal}})
        with mock.patch.object(bv, "sales_orders_model", return_value=fake_model), \
             mock.patch.object(bv, "customer_things", return_value=({}, {})):
            rows = {r.objects[0]: r for r in bv._sales_order_rows(rd, self.AS_OF)}
        srow = rows["so_s"]
        self.assertIn("inv_secret", srow.col_reads["linked_orders"])
        self.assertIn("api://inv/1", srow.col_reads["linked_orders"]["inv_secret"])
        self.assertIn("ship_aud_only", srow.col_reads["linked_orders"])
        self.assertIn('["finance"]', srow.col_link_marks["linked_orders"])
        self.assertIn('["pii"]', srow.col_link_marks["linked_orders"])
        self.assertIn('["hr"]', srow.col_link_marks["linked_orders"])
        self.assertIn('["pii"]', srow.col_link_marks["linked_systems"])
        self.assertIn('["hr"]', srow.col_link_marks["linked_systems"])

    def test_p1_7_read_clean_preserves_derived_values_without_cell_and_mcapproval_title_cell(self) -> None:
        h = "sharepoint-list://site-x/list-y/42@g1"
        sp = _rec("sp42", "SharePointListItem", "gen.sp", {
            "web_url": _cell("https://contoso.sharepoint.com/sites/Ops/Lists/QA%20Log/42_.000", handle=h),
            "fields": _cell(json.dumps({"Title": "Check"}), handle=h),
        }, aud="sp:1", handle=h)
        mca = _rec("mca7", "MCApproval", "mc.approvals", {
            "gate_id": _cell("g-7", marks="[]", handle="mc://p/g7"),
            "reason": _cell("   ", marks='["pii"]', handle="mc://p/g7"),
        }, aud="mc:p", handle="mc://p/g7")
        by_type = {"SharePointListItem": {"sp42": sp}, "MCApproval": {"mca7": mca}}
        rd = _StubReader(by_type)
        with mock.patch.object(bvw, "_work_records", side_effect=lambda _rd, otype, _p, _s: by_type.get(otype, {})):
            sp_rows = list(bvw._sharepoint_list_items(rd, self.AS_OF))
            mc_rows = list(bvw._mission_control_items(rd, self.AS_OF))
        self.assertEqual(sp_rows[0].values["item_id"], "42")
        self.assertEqual(sp_rows[0].values["list_name"], "QA Log")
        self.assertEqual(mc_rows[0].values["title"], "Approval g-7")
        self.assertNotIn("title", mc_rows[0].col_marks)

    def test_nits_scan_sql_narrow_guard_search_trim_and_packages_pass1_budget(self) -> None:
        # Nit 1: _trim_documents_in_memory keeps single-doc result untouched & _has_live_cursor removed
        self.assertFalse(hasattr(ots, "_has_live_cursor"))
        one_doc = {"documents": [{"citation": "graph-mail://x/1", "snippet": "a"}],
                   "completeness": {"complete": True, "returned": 1}}
        self.assertIs(ots._trim_documents_in_memory(one_doc, lambda _r: False), one_doc)

        # Nit 2: tiny low-cost Materialize does not trigger has_nested_seq_scan
        tiny_plan = {
            "Node Type": "Nested Loop",
            "Join Filter": "(a.id = b.id)",
            "Plans": [
                {"Node Type": "Index Scan", "Total Cost": 12.0},
                {"Node Type": "Materialize", "Total Cost": 1.5,
                 "Plans": [{"Node Type": "Index Scan", "Total Cost": 1.2}]},
            ],
        }
        self.assertFalse(sql_narrow.has_nested_seq_scan(tiny_plan))
        costly_plan = {
            "Node Type": "Nested Loop",
            "Join Filter": "(a.id = b.id)",
            "Plans": [
                {"Node Type": "Index Scan", "Total Cost": 12.0},
                {"Node Type": "Materialize", "Total Cost": 5000.0,
                 "Plans": [{"Node Type": "Index Scan", "Total Cost": 4500.0}]},
            ],
        }
        self.assertTrue(sql_narrow.has_nested_seq_scan(costly_plan))

        # Nit 4: measures._scan() reads the record class as the plain column (the CTE projects
        # record_class, the measures read it over the CTE's alias), no whole-row read of the
        # invoice lines and no is_test column in their CTE SELECT
        scan_sql, _entry = mmod.statement(mmod.SCAN, unusual=True)
        sqlt.check(scan_sql, allowed_schema="")
        self.assertNotIn("to_jsonb(sales_invoice_lines)", scan_sql)
        self.assertNotIn("sales_invoice_lines.record_class", scan_sql)
        self.assertRegex(scan_sql, r"coalesce\(w\d+\.record_class, ''\) = 'test'")
        cte_head = scan_sql.split("FROM sales_invoice_lines", 1)[0].rsplit("SELECT ", 1)[-1]
        self.assertIn("record_class", cte_head)
        self.assertNotIn("is_test", cte_head)

        # Nit 3: Pass 1 truncation_note cannot push payload over tight budget
        payload = {
            "customers": [{
                "name": "Acme",
                "balances": {"top_overdue_invoices": [{"id": "inv-1"}]},
                "pad": "x" * 100,
            }],
        }
        tight_chars = pkg._firewalled_len(
            {"customers": [{"name": "Acme", "balances": {"top_overdue_invoices": []}, "pad": "x" * 100}]},
            pkg.PARTY_BRIEF,
        ) + 20
        fitted = pkg._fit_budget(payload, pkg.PARTY_BRIEF, max_chars=tight_chars, max_envelope_bytes=None)
        self.assertLessEqual(pkg._firewalled_len(fitted, pkg.PARTY_BRIEF), tight_chars)


if __name__ == "__main__":
    unittest.main()
