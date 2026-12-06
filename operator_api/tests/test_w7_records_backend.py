"""Regression tests for W7 Records, Sage SO disambiguation, Cold Speed, View-As /api/late,
PO 100597 currency/evidence/Sources, Weekly Review 159d, and Cmd+K PO100090."""
from __future__ import annotations

import datetime as dt
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from operator_api import app as api_app
from operator_api import backend as be
from operator_api import backend_screens
from operator_api import briefs
from operator_api import doors as doors_mod
from operator_api import explorer
from operator_api import models as m
from operator_api import page_sql
from operator_api import po_closing
from operator_api import presentation
from operator_api import served
from operator_api import suggest
from operator_api import trail


class W7RecordsBackendTests(unittest.TestCase):
    def test_order_line_facts_strips_fields_from_reused_header_source(self) -> None:
        """Reusing the parent PO's header Source on Line 1 must strip `fields` so frontend
        `factMap()` never inherits `fields={'currency': 'CAD'}` onto `Line 1` and overwrites
        `Details -> Currency` with the line item description."""
        header_src = m.Source(
            system="Portal",
            handle="api://public.app_purchase_order/p1",
            label="Portal PO 100597",
            fields={"currency": "CAD"},
        )
        facts = [
            m.Fact(text="Currency: CAD", sources=[header_src], check="read_from_record"),
            m.Fact(text="Total cost: $0.00 CAD", sources=[header_src], check="read_from_record"),
        ]
        page = {
            "around": {
                "hops": [{
                    "result": {
                        "objects": [{
                            "object_id": "PurchaseOrderLine:portal.app_purchase_order_item:l1",
                            "object_type": "PurchaseOrderLine",
                        }]
                    }
                }]
            }
        }
        line_card = {
            "object": {"display": "SKINectura"},
            "values": [
                {"property": "description", "value": "SKINectura",
                 "citation": {"l1_handle": "api://public.app_purchase_order_item/l1"}},
                {"property": "ordered_quantity", "value": "1"},
                {"property": "uom", "value": "ea"},
                {"property": "unit_cost", "value": "1559.00", "currency": "CAD"},
                {"property": "line_total", "value": "1559.00", "currency": "CAD"},
            ],
        }
        view = SimpleNamespace(_call=lambda tool, args: line_card)
        fake_backend = SimpleNamespace(
            _source=lambda v, h, **kw: m.Source(
                system="Portal", handle=h, label="Portal PO line", fields=kw.get("fields") or {}
            )
        )
        out = be._order_line_facts(
            fake_backend, view, "PurchaseOrder", page,
            [{"property": "total_cost", "value": "0"}],
            facts, "CAD",
        )
        line_fact = next(f for f in out if f.text.startswith("Line 1:"))
        self.assertIn("SKINectura", line_fact.text)
        self.assertEqual(line_fact.sources[0].handle, header_src.handle)
        self.assertEqual(line_fact.sources[0].fields, {})
        total_fact = next(f for f in out if f.text.startswith("Total cost:"))
        self.assertIn("$1,559.00 CAD", total_fact.text)
        self.assertEqual(total_fact.sources[0].fields, {})

    def test_a_sum_over_priced_po_lines_says_how_many_lines_it_leaves_out(self) -> None:
        """The order header holds 0, so the page sums its lines. A line the view does not trust
        has no price (NULL): it adds nothing, and the sum says so, never silently."""
        facts = [m.Fact(text="Total cost: $0.00 CAD", sources=[], check="read_from_record")]
        rows = [{"handle": "h1", "item_code": "A", "ordered_quantity": "2", "unit_price": "3",
                 "unit_price_currency": "CAD", "line_total": "6", "line_total_currency": "CAD"},
                {"handle": "h2", "item_code": "B", "ordered_quantity": "5", "unit_price": None,
                 "line_total": None},
                {"handle": "h3", "item_code": "C", "ordered_quantity": "1", "unit_price": None,
                 "line_total": None}]
        fake_backend = SimpleNamespace(_source=lambda v, h, **kw: m.Source(
            system="Portal", handle=h, label="line", fields={}))
        with mock.patch.object(be, "plx_page_resolve", return_value="po-h"), \
                mock.patch.object(be, "plx_page_rows", return_value=(
                    {"po_lines_by_number": rows}, {})):
            out = be._order_line_facts(
                fake_backend, SimpleNamespace(_call=lambda t, a: {}), "PurchaseOrder",
                {"object_id": "PurchaseOrder:portal.app_purchase_order:p1"},
                [{"property": "po_number", "value": "PO-1"}, {"property": "total_cost",
                                                                "value": "0"}], facts, "CAD")
        total = next(f for f in out if f.text.startswith("Total cost:"))
        # said as the PO page says it: no verified total, the priced lines beside, the count left out
        self.assertEqual(
            "Total cost: no verified total. The priced "
            "lines come to $6.00 CAD (from 1 line item; order header holds $0.00). "
            "2 of 3 lines have no verified price and are counted in no sum.", total.text)

    def test_trail_clean_trim_strips_filemaker_seed_and_never_slices_mid_clause(self) -> None:
        raw = (
            "no planned (requested-by) date is recorded in any source; "
            "a supplier promise is never put in its place: Portal header Pending, "
            "lines received 0 of 1 EA (the FileMaker import seeds 0), "
            "FileMaker items: 0 received or closed, 0 partly received, 1 not received, "
            "a FileMaker ordered total of 1; FileMaker header Pending, lines received 0 of 1 EA"
        )
        trimmed = trail._clean_trim(raw, 300)
        self.assertNotIn("the FileMaker import seeds 0", trimmed)
        self.assertFalse(trimmed.endswith("; FileMaker"))
        self.assertFalse(trimmed.endswith("; FileMaker…"))
        self.assertLessEqual(len(trimmed), 300)
        # Also verify presentation.shown_words strips a dangling truncated "; FileMaker"
        self.assertFalse(presentation.shown_words("ordered total of 1; FileMaker").endswith("; FileMaker"))

    def test_choices_appends_record_param_and_system_label_for_plain_ids(self) -> None:
        sage_oid = 'SalesOrder:portal.sage_oe_order_header:{"orduniq":"8079883"}'
        portal_oid = 'SalesOrder:portal.app_sales_order:{"id":"44fc833b-9199-4982-8ed2-6b75acf3de4f"}'
        sage_handle = 'api://sage.oe_order_header/%7B%22orduniq%22%3A%228079883%22%7D@abc-1'

        def fake_resolve(_b, _r, kind, oid):
            if oid == sage_oid:
                return sage_handle
            raise page_sql.NotFound(kind)

        def fake_read(_b, _r, reads):
            return ({"sales_order": [{
                "order_number": "OR1000154542",
                "customer": 'FURGENICS " Canada"',
                "source_systems": "sage",
                "status": "open",
            }]}, {})

        fake_worker = SimpleNamespace(
            run=lambda r, fn, **kw: {portal_oid: {"display": "OR1000154542"}},
            warm_for=lambda r: True,
        )
        fake_backend = SimpleNamespace(access_worker=fake_worker, reads=fake_worker)
        with mock.patch.object(page_sql, "on", return_value=True), \
                mock.patch.object(page_sql, "resolve", side_effect=fake_resolve), \
                mock.patch.object(page_sql, "read", side_effect=fake_read):
            refs = page_sql.choices(fake_backend, SimpleNamespace(), [sage_oid, portal_oid])
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[0].object_id, sage_oid)
        self.assertIn("record=", refs[0].open_url)
        self.assertIn("portal.sage_oe_order_header", refs[0].open_url)
        self.assertEqual(refs[1].object_id, portal_oid)
        self.assertIn("(Portal)", refs[1].label)

    def test_served_biz_page_card_fallback_for_visible_portal_so_and_404_on_mismatch(self) -> None:
        portal_oid = 'SalesOrder:portal.app_sales_order:{"id":"44fc833b-9199-4982-8ed2-6b75acf3de4f"}'
        card = {
            "status": "card",
            "card": {
                "object": {"object_type": "SalesOrder", "display": "OR1000154542"},
                "values": [
                    {"property": "order_number", "value": "OR1000154542",
                     "citation": {"l1_handle": "api://public.app_sales_order/1"}},
                    {"property": "status", "value": "ready_to_ship"},
                    {"property": "currency", "value": "CAD"},
                    {"property": "total_amount", "value": "149.10"},
                    {"property": "order_date", "value": "2026-11-25"},
                ],
            },
        }
        fake_backend = SimpleNamespace(
            reads=SimpleNamespace(run=lambda r, fn, **kw: fn(SimpleNamespace(card=lambda oid: card)))
        )
        with mock.patch.object(page_sql, "on", return_value=True), \
                mock.patch.object(page_sql, "resolve", side_effect=page_sql.NotFound("sales_order")):
            got = served.biz_page(fake_backend, SimpleNamespace(), "sales_order", record=portal_oid)
        self.assertEqual(got.kind, "sales_order")
        self.assertEqual(got.title, "OR1000154542")
        self.assertEqual(served.SRC.get(), "card")
        # Wrong type still fails closed with 404
        with mock.patch.object(page_sql, "on", return_value=True), \
                mock.patch.object(page_sql, "resolve", side_effect=page_sql.NotFound("purchase_order")):
            with self.assertRaises(served.errors.UserFacing) as ctx:
                served.biz_page(fake_backend, SimpleNamespace(), "purchase_order", record=portal_oid)
        self.assertEqual(ctx.exception.status, 404)

    def test_doors_decide_single_flight_coalesces_concurrent_view_as_requests(self) -> None:
        calls = 0
        calls_lock = threading.Lock()

        def slow_grant(_view):
            nonlocal calls
            with calls_lock:
                calls += 1
            time.sleep(0.08)
            return (SimpleNamespace(grant="g1"), "postgresql:///plx", 7, {})

        class FakeWorker:
            def run(self, _reader, fn):
                return fn(None)

        d = doors_mod.Doors(SimpleNamespace(access_worker=FakeWorker()))
        reader = SimpleNamespace(
            session=SimpleNamespace(
                tenant="t1", principals=("u:diane",), clearance="std",
                access=None, service=None, view_as=True,
            ),
            mode="entra",
        )
        results: list[bool] = []
        with mock.patch("operating.page_reads.grant_ahead", side_effect=slow_grant):
            threads = [
                threading.Thread(target=lambda: results.append(d.decide(reader)))
                for _ in range(5)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(results, [True] * 5)
        self.assertEqual(calls, 1)

    def test_hot_read_cache_includes_explore_and_suggestions_30s_ttl(self) -> None:
        self.assertEqual(api_app._HotReadCache.ttl_for("/api/explore/PurchaseOrder/123"), 30.0)
        self.assertEqual(api_app._HotReadCache.ttl_for("/api/suggestions"), 30.0)
        self.assertIn(("/api/suggestions", ""), api_app._WARM_PRIMARY_ENDPOINTS)

    def test_explorer_uses_concise_response_format(self) -> None:
        seen_formats: list[str] = []

        class FakeView:
            def _call(self, name, args):
                seen_formats.append(args.get("response_format"))
                if name == "plx.object":
                    return {
                        "object": {"object_type": "PurchaseOrder", "display": "PO 100597"},
                        "linked_counts": [{"link_type": "PurchaseOrder.for_supplier", "direction": "forward", "count": 1}],
                    }
                return {"objects": [], "edges": [], "gaps": [], "completeness": {"complete": True}}

        explorer.explore(FakeView(), "PurchaseOrder:portal:1", open_url=lambda t, i: f"/object/{t}/{i}")
        self.assertEqual(seen_formats, ["concise", "concise"])

    def test_weekly_review_reconciles_stale_cached_157d_to_live_159d(self) -> None:
        cached_brief = m.Brief(
            kind="weekly",
            title="Weekly review",
            as_of="2026-11-28T10:00:00Z",
            basis="Weekly ops review",
            sections=[
                m.BriefSection(
                    key="late_pos",
                    title="Late purchase orders (open now)",
                    state="shown",
                    rows=[m.BriefRow(label="PO 106001", detail="DSM, 157 days late, needed 2026-06-24")],
                )
            ],
        )
        live_late = m.LateList(
            total=1,
            offset=0,
            items=[
                m.LatePo(
                    object_id="PurchaseOrder:bc:106001",
                    label="PO 106001",
                    supplier="DSM",
                    due_date="2026-06-24",
                    days_late=157,  # even if stale 157, reconciled live to 159 on 2026-11-30
                    reason="Needed by 2026-06-24, still open",
                    open_url="/po/106001",
                )
            ],
        )
        fake_self = SimpleNamespace(
            data_dir=None,
            _serving=lambda *a, **kw: cached_brief,
            _screen_inputs=lambda **kw: None,
            late_list=lambda reader, limit=None: live_late,
        )
        from operating.pg import business_views as bv
        with mock.patch.object(bv, "today", return_value=dt.date(2026, 11, 30)):
            out = backend_screens.ScreensMixin.weekly_review(fake_self, SimpleNamespace(key="r1"), None)
        late_sec = next(s for s in out.sections if s.key == "late_pos")
        self.assertIn("159 days late", late_sec.rows[0].detail or "")

    def test_suggest_duplicate_po100090_ranks_open_bc_first_with_system_status_sublabel(self) -> None:
        bc_oid = 'PurchaseOrder:bc.purchase_orders:{"id":"41d2dd81"}'
        portal_oid = 'PurchaseOrder:portal.app_purchase_order:{"id":"cmunel0e"}'
        rows = [
            (1, portal_oid, "purchase_order", "PO100090", ["PO100090"], True, True, True, True, 1.0),
            (1, bc_oid, "purchase_order", "PO100090", ["PO100090"], True, True, True, True, 1.0),
        ]
        order_meta = {
            bc_oid: {"status": "open", "party": "Ningbo Passen Packaging Products Co. Ltd"},
            portal_oid: {"status": "closed", "party": "Multi-Mold Plastics INC"},
        }
        got = suggest.suggestions(rows, 8, same_record=lambda ids: set(), order_meta=order_meta)
        self.assertEqual([g.object_id for g in got], [bc_oid, portal_oid])
        self.assertIn("BC · Open · Ningbo Passen Packaging Products Co. Ltd", got[0].sublabel or "")
        self.assertIn("Portal · Closed · Multi-Mold Plastics INC", got[1].sublabel or "")


if __name__ == "__main__":
    unittest.main()
