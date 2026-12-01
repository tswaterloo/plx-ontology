"""Focused unit tests for cold-click latency optimizations across operator_api and operating."""
from __future__ import annotations

import contextlib
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating import captured_originals as co
from operating import page_reads as pr
from operator_api import backend as bk
from operator_api import briefs as api_briefs
from operator_api import models as m
from operator_api import page_sql


class ColdClickSqlShapeTests(unittest.TestCase):
    def test_late_po_stale_materializes_base_before_stale_subplans(self):
        # Prevents Postgres from pushing STALE correlated subplans across all 11k+ POs
        # before joining against the tiny set of open po_late alerts.
        for name in ("alerts_late_po_stale_count", "alerts_late_po_stale_list"):
            sql = pr.QUERIES[name].sql
            self.assertIn("WITH base AS MATERIALIZED", sql, name)
            self.assertIn("FROM base", sql, name)

    def test_alerts_impact_top_materializes_recent_lines_once(self):
        # Prevents Postgres from re-scanning biz_page.sales_invoice_lines per alert row
        # in a nested loop under the security_barrier view.
        sql = pr.QUERIES["alerts_impact_top"].sql
        self.assertIn("WITH a AS MATERIALIZED", sql)
        self.assertIn("pairs AS MATERIALIZED", sql)
        self.assertIn("recent_lines AS MATERIALIZED", sql)
        self.assertIn("s AS MATERIALIZED", sql)
        self.assertIn("l.customer_handle IN (SELECT handle FROM pairs)", sql)
        self.assertIn("l.item_code IN (SELECT item_code FROM pairs)", sql)


class BriefingReuseTests(unittest.TestCase):
    def test_briefing_without_tests_reuses_door_subject_and_counterpart_without_n_plus_1(self):
        # SQL alert items carry door-scoped subject_label and counterpart; briefing_without_tests
        # must reuse them directly instead of calling card_words per item.
        view = mock.MagicMock()
        view._call.side_effect = AssertionError("should not call plx.object for door-labeled items")
        briefing = {
            "status": "read",
            "items": [
                {
                    "id": "a1",
                    "object_type": "PurchaseOrder",
                    "object_id": "PurchaseOrder:bc.purchase_orders:1",
                    "subject_label": "PO-1042",
                    "counterpart": "Acme Packaging",
                },
                {
                    "id": "a2",
                    "object_type": "Customer",
                    "object_id": "Customer:bc.customers:9",
                    "subject_label": "Test Sandbox Customer",
                },
            ],
        }
        cleaned, labels = bk.briefing_without_tests(view, briefing, frozenset({"test sandbox customer"}))
        self.assertEqual(len(cleaned["items"]), 1)
        self.assertEqual(cleaned["items"][0]["id"], "a1")
        self.assertEqual(labels["PurchaseOrder:bc.purchase_orders:1"], "PO-1042")


class AlertBriefingGroupsBatchTests(unittest.TestCase):
    def test_alert_briefing_groups_items_batches_into_single_door_read(self):
        scope = SimpleNamespace(
            enabled={"po_late", "lot_on_hold", "quality_hold_aging"},
            routing=SimpleNamespace(basis="owner", departments=frozenset(), owner=True),
            visit=None,
        )
        fake_rows = [
            {"rule": "lot_on_hold", "kind": "quality_hold", "record_table": "batches",
             "handle": "h1", "topic": "t1", "why": "Batch on hold", "since": None, "first_seen": None,
             "subject": "Batch 1"},
            {"rule": "quality_hold_aging", "kind": "quality_hold", "record_table": "batches",
             "handle": "h2", "topic": "t2", "why": "Aging hold", "since": None, "first_seen": None,
             "subject": "Batch 2"},
        ]
        fake_runs = {
            "lot_on_hold": (True, None),
            "quality_hold_aging": (False, None),
        }
        with mock.patch.object(page_sql, "reader_scope", return_value=scope), \
             mock.patch.object(page_sql, "alert_types", return_value=["lot_on_hold", "quality_hold_aging"]), \
             mock.patch.object(page_sql, "routed", return_value=True), \
             mock.patch.object(page_sql, "alerts_read", return_value=(
                 {"lot_on_hold": 1, "quality_hold_aging": 1}, fake_rows, {}, fake_runs
             )) as read_mock:
            items, stale = page_sql.alert_briefing_groups_items(
                mock.MagicMock(), mock.MagicMock(), ["lot_on_hold", "quality_hold_aging"]
            )
        self.assertEqual(read_mock.call_count, 1)
        self.assertEqual(stale, ["quality_hold_aging"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].event_type, "lot_on_hold")


class _FakeAlertsCache:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def put(self, key, val):
        self.data[key] = val


class WeeklyAlertsCacheAndSameNameTests(unittest.TestCase):
    def test_weekly_review_of_reuses_alerts_cache_across_weeks(self):
        cache = _FakeAlertsCache()
        view = mock.MagicMock()
        view._request.side_effect = lambda: contextlib.nullcontext()
        fake_alerts = {"status": "read", "with_resolved": True, "gaps": []}
        with mock.patch.object(api_briefs, "_held", return_value=frozenset({"ops"})), \
             mock.patch.object(api_briefs, "_decide", return_value=lambda hs: {h: None for h in hs}), \
             mock.patch.object(api_briefs, "_people", return_value=SimpleNamespace(unavailable=None)), \
             mock.patch.object(api_briefs, "_alerts", return_value=fake_alerts) as alerts_mock, \
             mock.patch.object(bk, "reader_key", return_value=("k", "weekly_alerts_resolved")), \
             mock.patch.object(api_briefs.br, "weekly_review", return_value={"sections": [], "gaps": []}):
            api_briefs.weekly_review_of(view, week=dt.date(2026, 11, 23), alerts_cache=cache)
            api_briefs.weekly_review_of(view, week=dt.date(2026, 11, 16), alerts_cache=cache)
        self.assertEqual(alerts_mock.call_count, 1)

    def test_same_name_passes_exact_only_true_to_pg_suggest(self):
        from operator_api.backend_screens import ScreensMixin

        class FakeBackend(ScreensMixin):
            pg_dsn = "postgresql:///plx"

            def __init__(self):
                self.calls = []

            def _pg_suggest(self, reader, q, limit, *, members=None, exact_only=False):
                self.calls.append((q, limit, exact_only))
                return [
                    SimpleNamespace(type="Customer", object_id="Customer:bc:1",
                                    label="Acme Corp", sublabel="BC", open_url="/1"),
                    SimpleNamespace(type="Customer", object_id="Customer:sage:1",
                                    label="Acme Corp", sublabel="Sage", open_url="/2"),
                ]

        be = FakeBackend()
        page = SimpleNamespace(
            type="Customer",
            object_id="Customer:bc:1",
            label="Acme Corp",
            customer=None,
        )
        hits = be.same_name(mock.MagicMock(), page)
        self.assertEqual(len(be.calls), 1)
        self.assertTrue(be.calls[0][2])
        self.assertEqual([h.object_id for h in hits], ["Customer:sage:1"])


class SharePointSourceLookupCacheTests(unittest.TestCase):
    def test_sharepoint_lookup_caches_and_invalidates_on_db_write(self):
        from integrations import capture_sharepoint as cs

        with tempfile.TemporaryDirectory(prefix="sp-cache-test-") as td:
            root = Path(td)
            db_dir = root / cs.STORE_DIR
            db_dir.mkdir(parents=True, exist_ok=True)
            db_file = db_dir / cs.DB_FILE
            db_file.write_bytes(b"v1")

            calls = 0

            class FakeStore:
                def __init__(self, version: str):
                    self._v = version

                def current(self, drive: str, item: str):
                    nonlocal calls
                    calls += 1
                    return {"l1_handle": f"sp:{drive}:{item}:{self._v}",
                            "content_sha256": f"sha-{self._v}", "text_status": "ok"}

                def close(self):
                    pass

            lookup = co.SourceLookup(state_dir=root, sharepoint_dir=root)
            with mock.patch.object(cs.SharePointCaptureStore, "open_read_only",
                                   side_effect=[FakeStore("1"), FakeStore("2")]):
                r1 = lookup.sharepoint([("d1", "i1")])
                r2 = lookup.sharepoint([("d1", "i1")])
                self.assertEqual(calls, 1)
                self.assertEqual(r1, r2)
                self.assertEqual(r1[("d1", "i1")]["l1_handle"], "sp:d1:i1:1")
                # Modify capture DB file size -> stamp changes -> immediate cache miss
                db_file.write_bytes(b"v2-updated-bytes")
                r3 = lookup.sharepoint([("d1", "i1")])
                self.assertEqual(calls, 2)
                self.assertEqual(r3[("d1", "i1")]["l1_handle"], "sp:d1:i1:2")


class QuickRecordPageOptimizationTests(unittest.TestCase):
    def test_skip_page_mentions_and_snapshot_doc_pages_are_scoped_and_reset(self):
        from operating import ontology_tools_policy as otp

        self.assertFalse(otp.page_mentions_skipped())
        self.assertIsNone(otp.snapshot_doc_pages())
        with otp.snapshot_reads(), otp.skip_page_mentions():
            self.assertTrue(otp.page_mentions_skipped())
            pages = otp.snapshot_doc_pages()
            self.assertIsInstance(pages, dict)
            pages[("k",)] = "val"
            self.assertIs(otp.snapshot_doc_pages(), pages)
        self.assertFalse(otp.page_mentions_skipped())
        self.assertIsNone(otp.snapshot_doc_pages())

    def test_order_state_reuses_root_card_and_skips_zero_count_links(self):
        from operator_api import page_parts as pp

        calls = []

        class FakeView:
            def _call(self, tool, args):
                calls.append((tool, args))
                return {}

        class FakeBackend:
            def _source(self, view, h, **kw):
                return m.Source(system="Portal", handle=h, label=h, open_url="/")

        oid = 'SalesOrder:bc.sales_orders:{"id":"so-1"}'
        page = {
            "card": {
                "values": [
                    {"property": "status", "value": "Open", "citation": {"l1_handle": "api://bc/so-1"}},
                ],
                "linked_counts": [
                    {"link_type": "SalesOrder.ordered_by", "direction": "forward", "count": 1},
                ],
            }
        }
        fact = pp.order_state(FakeBackend(), FakeView(), oid, page=page)
        self.assertIsNotNone(fact)
        self.assertIn("Open", fact.text)
        # Zero extra plx.object or plx.around calls needed when linked_counts shows no twins/fulfilments
        self.assertEqual(calls, [])

    def test_freshness_reuses_ttl_cache_for_record_pages_with_base_and_handles(self):
        import datetime as _dt
        from operator_api.backend_warm import WarmMixin

        class FakeWarm(WarmMixin):
            def __init__(self):
                import threading
                self._lock = threading.Lock()
                self.state_dir = Path("/tmp")
                self.freshness_seconds = 60.0
                self.clock = lambda: _dt.datetime(2026, 11, 30, 12, 0, tzinfo=_dt.timezone.utc)
                self.fresh_calls = 0

            def _freshness(self, base=None, *, handles=()):
                self.fresh_calls += 1
                return m.Freshness(as_of="2026-11-30T11:55:00+00:00", label="Data as of 30 Nov")

        be = FakeWarm()
        f1 = be.freshness()
        f2 = be.freshness({"store": {"built_at": "2026-11-30T11:50:00Z"}}, handles=("api://bc/1",))
        self.assertEqual(be.fresh_calls, 1)
        self.assertEqual(f1.as_of, f2.as_of)


if __name__ == "__main__":
    unittest.main()
