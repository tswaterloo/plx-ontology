"""Regression tests for Track 1 API & records integrity fixes:
- /api/replies (_pg_replies) accepting callable may_read from HostAccess.grant()
- plx.object capping linked_beyond / identity / conflicts / linked_counts / gaps to contract limits
- Calendar, Planner, Teams, and Mission Control system_of / record_words labels
- Raw ERP type labels in titles.type_words / page_title and explorer.kind_label
- Records list enum formatting and fallback clickable href when column 0 is empty
- alert_briefing late_total consistency with /api/sidebar and /api/late
"""
from __future__ import annotations

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

from operator_api import briefs, doc_fill_api, explorer, page_core, page_sql, serving, titles


class PgRepliesCallableGrantTest(unittest.TestCase):
    """BriefsMixin._pg_replies must work with HostAccess.grant() returning (Callable, frozenset)."""

    def _make_backend(self, unit_rows, alert_rows):
        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, *args, **kwargs):
                if "biz.comms_units" in sql:
                    return SimpleNamespace(fetchall=lambda: list(unit_rows))
                return SimpleNamespace(fetchall=lambda: [])

        class _FakePool:
            def connection(self):
                return _FakeConn()

        class _Backend(briefs.BriefsMixin):
            pg_dsn = "postgresql:///fake"

            def pg(self):
                return _FakePool()

            def today(self):
                return dt.date(2026, 11, 28)

            @staticmethod
            def _my_oids(_reader):
                return frozenset({"2fa886e4-3afa-47bc-8b5e-f8b9764281d5"})

        return _Backend()

    def test_callable_may_read_does_not_crash_and_filters_units(self):
        unit_rows = [
            (10, "mail-any:allowed", []),
            (11, "mail-any:denied", []),
            (12, "mail-any:allowed", ["finance"]),
        ]
        alert_rows = [{
            "rule": "needs_my_reply",
            "kind": "reply_owed",
            "handle": "graph-mail://box/m1@1",
            "why": 'alice@example.com wrote "Order update" on Nov 26 with no reply yet.',
            "since": dt.datetime(2026, 11, 26, 14, 0, tzinfo=dt.timezone.utc),
        }]
        backend = self._make_backend(unit_rows, alert_rows)
        view = SimpleNamespace(
            access=SimpleNamespace(grant=lambda: (lambda ak: ak == "mail-any:allowed", frozenset()))
        )
        seen_units = {}

        def fake_read(_conn, **kwargs):
            seen_units["units"] = kwargs["units"]
            return alert_rows

        with mock.patch("operating.pg.alerts.read", side_effect=fake_read), \
                mock.patch.object(briefs, "_people", return_value=None):
            got = backend._pg_replies(SimpleNamespace(session=SimpleNamespace()), view)

        self.assertIsNotNone(got)
        self.assertEqual(seen_units["units"], [10])
        self.assertEqual(got["total"], 1)
        self.assertEqual(got["lines"][0]["object_id"], "graph-mail://box/m1@1")

    def test_iterable_may_read_still_works(self):
        unit_rows = [(7, "mail-any:allowed", [])]
        backend = self._make_backend(unit_rows, [])
        view = SimpleNamespace(
            access=SimpleNamespace(grant=lambda: (frozenset({"mail-any:allowed"}), frozenset()))
        )
        with mock.patch("operating.pg.alerts.read", return_value=[]), \
                mock.patch.object(briefs, "_people", return_value=None):
            got = backend._pg_replies(SimpleNamespace(session=SimpleNamespace()), view)
        self.assertIsNotNone(got)
        self.assertEqual(got["total"], 0)

    def test_none_or_empty_may_read_fails_closed(self):
        backend = self._make_backend([], [])
        for grant_val in ((None, frozenset()), (set(), frozenset())):
            view = SimpleNamespace(access=SimpleNamespace(grant=lambda v=grant_val: v))
            self.assertIsNone(backend._pg_replies(SimpleNamespace(session=SimpleNamespace()), view))


class SourceSystemAndWordsTest(unittest.TestCase):
    """Calendar, Planner, Teams, and Mission Control handles report accurate systems & labels."""

    def test_calendar_planner_teams_mc_system_and_words(self):
        cal = "calendar-event://29e05178-0bd1-49b9-be6e-b01be1975f70/AAMk123@v1"
        plan = "planner-task://1BAzPAAbG0as/06HUew@v1"
        mc_app = "mc://live/approvals/apg_002bf501@v1"
        mc_task = "mc://live/tasks/tsk_123@v1"
        teams_chat = "teams-chat://19%3Aabc/1714489@v1"
        teams_ch = "teams-channel://team-1/19%3Axyz@v1"

        self.assertEqual(serving.system_of(cal), "Calendar")
        self.assertEqual(doc_fill_api.system_of(cal), "Calendar")
        self.assertEqual(serving.record_words(cal), "Calendar event")

        self.assertEqual(serving.system_of(plan), "Planner")
        self.assertEqual(doc_fill_api.system_of(plan), "Planner")
        self.assertEqual(serving.record_words(plan), "Planner task")

        self.assertEqual(serving.system_of(mc_app), "MC")
        self.assertEqual(serving.record_words(mc_app), "MC approval")
        self.assertEqual(serving.record_words(mc_task), "MC task")

        self.assertEqual(doc_fill_api.system_of(teams_chat), "Teams")
        self.assertEqual(doc_fill_api.system_of(teams_ch), "Teams")


class RawBusinessLabelDisplayTest(unittest.TestCase):
    """Raw ERP types render their declared business names in titles and explorer groups."""

    def test_titles_and_explorer_use_raw_business_labels(self):
        self.assertEqual(titles.type_words("RelSageGlJeHeader"), "GL journal entry")
        self.assertEqual(titles.type_words("RelSageApPjh"), "AP posted transaction")
        self.assertEqual(
            titles.page_title(
                "RelSageGlJeHeader",
                None,
                'RelSageGlJeHeader:gen.sage.gl_je_header:{"id":"1"}',
                [],
                lambda x: x,
                linked=[("entry", "RelSageApPjh", "PY00024050")],
            ),
            "GL journal entry, AP posted transaction PY00024050",
        )
        self.assertEqual(
            explorer.kind_label("RelSageArCuso.customer", "reverse", "RelSageArCuso"),
            "AR customer optional field: customer",
        )
        # Standard types unchanged
        self.assertEqual(titles.type_words("PurchaseOrderLine"), "Purchase order line")
        self.assertEqual(
            explorer.kind_label("SalesOrder.ordered_by", "reverse", "SalesOrder"),
            "Sales order: ordered by",
        )


class RecordsListDisplayAndHrefTest(unittest.TestCase):
    """Records list formats enum columns cleanly and preserves clickable href when col 0 is empty."""

    def test_enum_formatting_in_page_core_and_page_sql(self):
        self.assertEqual(page_core.clean_enum("unknown", "verdict"), "Unknown")
        self.assertEqual(page_core.clean_enum("late", "verdict"), "Late")
        self.assertEqual(page_core.clean_enum("neither", "verdict"), "Neither")
        self.assertEqual(page_core.clean_enum("current", "aging_bucket_cell"), "Not yet due")
        self.assertEqual(page_core.clean_enum("over 90", "aging_bucket_cell"), "Over 90 days")
        self.assertEqual(page_core.clean_enum("NONE", "status"), "None")
        self.assertEqual(page_core.clean_enum("lead", "status"), "Lead")
        self.assertEqual(page_core.clean_enum("forwarder", "quote_kind"), "Forwarder")
        for col in ("verdict", "po_status", "order_status", "aging_bucket",
                    "pick_request_status", "qc_status", "quote_kind", "blocked"):
            self.assertIn(col, page_sql._LIST_ENUM_COLS)

    def test_record_list_falls_back_href_when_first_column_is_null(self):
        fake_rows = {
            "list__receipt_lines__received_date__desc": [{
                "handle": "api://public.fm_receipt_raw_material/1@v1",
                "receipt_number": None,
                "received_date": dt.date(2026, 11, 25),
                "po_number": "PO100503",
                "product": "Sodium Laureth Sulfate",
                "item_code": "R-0434",
                "received_quantity": 10,
                "unit_cost": None,
                "unit_cost_currency": None,
                "expiry_date": dt.date(2027, 9, 9),
            }],
            "list__receipt_lines__count": [{"n": 1}],
            "views_as_of": [{"view": "receipt_lines", "built_at": "2026-11-28T12:00:00Z"}],
        }
        fake_ids = {
            "api://public.fm_receipt_raw_material/1@v1": {
                "object_type": "ReceiptLine",
                "object_id": 'ReceiptLine:portal.fm_receipt_raw_material:{"id":1}',
            }
        }
        with mock.patch("operator_api.page_sql.read", return_value=(fake_rows, fake_ids)):
            got = page_sql.record_list(SimpleNamespace(), SimpleNamespace(), "receipt_lines", with_filters=False)
        row = got.table.rows[0]
        # Column 0 (receipt_number) is null, column 1 (received_date) is a date,
        # so the clickable href lands on column 2 (po_number, first populated text column).
        self.assertIsNone(row[0].href)
        self.assertEqual(row[2].text, "PO100503")
        self.assertIn("/object/ReceiptLine/", row[2].href)


class AlertBriefingLateTotalTest(unittest.TestCase):
    """alert_briefing sets late_total consistently with /api/sidebar and /api/late."""

    def test_alert_briefing_sets_late_total_when_po_late_is_fresh(self):
        now = dt.datetime.now(dt.timezone.utc)
        scope = page_sql.ReaderScope(
            visit=None,
            routing=SimpleNamespace(routes=lambda _d: True, everything=True, is_owner=True, basis="owner_open"),
            enabled=(),
        )
        counts = {"po_late": 3, "lot_on_hold": 2}
        runs = {"po_late": (True, now), "lot_on_hold": (True, now)}
        with mock.patch("operator_api.page_sql.reader_scope", return_value=scope), \
             mock.patch("operator_api.page_sql.alert_types", return_value=["po_late", "lot_on_hold"]), \
             mock.patch("operator_api.page_sql.alerts_read_with_impact", return_value=(counts, [], {}, runs, [])):
            got = page_sql.alert_briefing(SimpleNamespace(), SimpleNamespace())
        self.assertEqual(got.late_total, 3)

        # When po_late is stale, late_total stays None (never stale or 0).
        runs_stale = {"po_late": (False, now), "lot_on_hold": (True, now)}
        with mock.patch("operator_api.page_sql.reader_scope", return_value=scope), \
             mock.patch("operator_api.page_sql.alert_types", return_value=["po_late", "lot_on_hold"]), \
             mock.patch("operator_api.page_sql.alerts_read_with_impact", return_value=(counts, [], {}, runs_stale, [])):
            got_stale = page_sql.alert_briefing(SimpleNamespace(), SimpleNamespace())
        self.assertIsNone(got_stale.late_total)


class ObjectContractCapsTest(unittest.TestCase):
    """plx.object caps linked_beyond (40), identity (50), conflicts (50), linked_counts (100), gaps (50)."""

    def test_object_caps_linked_beyond_and_identity_to_contract(self):
        from operating import ontology_tools as ot
        from operating.ontology_tools_policy import Actor, MAX_BEYOND, ReadPolicy

        # Build a minimal stub OntologyTools instance and call _object directly.
        oid = 'Customer:portal.sage_ar_customer:{"idcust":"WOOD03%20%20%20%20%20%20"}'
        beyond_55 = [
            {"via": "RelSageArIbh.customer", "link_type": f"RelSageArIbh.rel_{i}",
             "direction": "forward", "count": i + 1}
            for i in range(55)
        ]
        identity_60 = [
            {"link_id": f"l{i}", "link_type": "Customer.same_record_as",
             "from": oid, "to": f'Customer:bc.customers:{{"id":"{i}"}}',
             "tier": "verified", "reason": []}
            for i in range(60)
        ]
        linked_120 = [
            {"link_type": f"SalesOrder.link_{i}", "direction": "reverse", "count": 1,
             "tiers": {"verified": 1}}
            for i in range(120)
        ]
        fake_store = SimpleNamespace(
            objects=lambda _ids: {oid: {"object_id": oid, "object_type": "Customer"}},
            scoped_currency=lambda _s, rows: rows,
            values=lambda _ids: [],
            removals=lambda _ids, _at: {},
        )
        tools = ot.OntologyTools.__new__(ot.OntologyTools)
        tools.store = fake_store
        tools.schema = None
        tools.reviews = None
        tools.limits = {"max_untrusted_text_chars": 2000, "max_result_bytes": 250_000}
        tools.policy = ReadPolicy("plx", {}, unrestricted=True)
        tools._as_known_at = lambda _a: dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        tools._scope = lambda _actor, _at: SimpleNamespace(holds=lambda _m: True)
        tools._store_meta = lambda: {}
        tools._visible_versions = lambda _s, _ids: {
            oid: {"l1_handle": "api://sage.ar_customer/x@1", "lineage": "sage_bronze"}
        }
        tools._links = lambda _s, _oid, _det: (list(identity_60), list(linked_120), [], [])
        tools._beyond = lambda _s, _oid: list(beyond_55)
        tools._dropped_version_gaps = lambda _ids, _m: []
        tools._unparsed_value_gaps = lambda *_args: {}
        tools._meta = lambda *_args: {"store_generation": "g1", "as_known_at": "2026-11-28T00:00:00Z", "sources": []}
        tools._freshness_gaps = lambda *_args: []
        tools._displays = lambda _s, _ids: {oid: {"untrusted_text": "# 1 WOOD CONDOMINIUM"}}
        tools._derived = lambda *_args: ([], None)
        tools._twins_named = lambda *_args: []

        actor = Actor("plx", frozenset({"employee:2fa886e4-3afa-47bc-8b5e-f8b9764281d5"}))
        with mock.patch("operating.attested_conflicts.label_reads"), \
             mock.patch("operating.attested_conflicts.conflicts", return_value=([], [], [])):
            res = tools._object({"object_id": oid, "response_format": "detailed"}, actor)

        self.assertEqual(len(res["linked_beyond"]), MAX_BEYOND)
        self.assertEqual(len(res["identity"]), ot.MAX_IDENTITY)
        self.assertEqual(len(res["linked_counts"]), 100)
        self.assertLessEqual(len(res["gaps"]), 50)
        self.assertTrue(any(g["reason"] == "identity_truncated" for g in res["gaps"]))


if __name__ == "__main__":
    unittest.main()
