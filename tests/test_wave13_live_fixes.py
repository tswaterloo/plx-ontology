"""Wave 13 regression tests: Assist own-mail audience door, matter_items view lock
avoidance, Finance measure scope gating, and PO lifecycle copy hygiene."""
from __future__ import annotations

import datetime as dt
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from operating.assist_matters import ensure_items_view
from operating.autopilot_reading import audiences_readable, may_show
from operating.purchasing_loop import EvidenceCitation, LifecycleEvent, prepared_updates
from operator_api.insights import Spec, _dept_filtered_specs


class TestOwnMailAudienceDoor(unittest.TestCase):
    def test_co_recipient_mail_allowed_when_reader_holds_one_mailbox_and_cited_handles_pass(self) -> None:
        item = {
            "audiences": ["mail:colleague-oid", "mail:reader-oid"],
            "markings": [],
            "mail_handle_groups": [["email://msg-1"]],
        }
        may_read = lambda a: a == "mail:reader-oid"
        self.assertTrue(audiences_readable(item["audiences"], may_read,
                                           mail_handle_groups=item["mail_handle_groups"]))
        self.assertTrue(
            may_show(
                item,
                may_read=may_read,
                held=set(),
                refused={"email://msg-1": None},
                cited=["email://msg-1"],
            )
        )

    def test_stranger_mail_blocked(self) -> None:
        item = {
            "audiences": ["mail:alice-oid", "mail:bob-oid"],
            "markings": [],
            "mail_handle_groups": [["email://msg-2"]],
        }
        may_read = lambda a: a == "mail:reader-oid"
        self.assertFalse(audiences_readable(item["audiences"], may_read,
                                            mail_handle_groups=item["mail_handle_groups"]))
        self.assertFalse(
            may_show(
                item,
                may_read=may_read,
                held=set(),
                refused={"email://msg-2": None},
                cited=["email://msg-2"],
            )
        )

    def test_mixed_mail_and_restricted_non_mail_audience_fails_closed(self) -> None:
        item = {
            "audiences": ["mail:reader-oid", "mc:live/approvals/restricted"],
            "markings": [],
            "mail_handle_groups": [["email://msg-3"]],
        }
        may_read = lambda a: a == "mail:reader-oid"
        self.assertFalse(audiences_readable(item["audiences"], may_read,
                                            mail_handle_groups=item["mail_handle_groups"]))
        self.assertFalse(
            may_show(
                item,
                may_read=may_read,
                held=set(),
                refused={"email://msg-3": None},
                cited=["email://msg-3"],
            )
        )

    def test_refused_cited_handle_still_blocks_even_when_mail_audience_matches(self) -> None:
        item = {
            "audiences": ["mail:colleague-oid", "mail:reader-oid"],
            "markings": [],
            "mail_handle_groups": [["email://msg-ok"], ["email://msg-private"]],
        }
        may_read = lambda a: a == "mail:reader-oid"
        self.assertFalse(
            may_show(
                item,
                may_read=may_read,
                held=set(),
                refused={"email://msg-ok": None, "email://msg-private": "denied"},
                cited=["email://msg-ok", "email://msg-private"],
            )
        )


class _FakeCur:
    def __init__(self, val):
        self._val = val

    def fetchone(self):
        return self._val


class _FakeTx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakePg:
    def __init__(self, viewdef: str | None):
        self.viewdef = viewdef
        self.executed: list[str] = []

    def transaction(self):
        return _FakeTx()

    def execute(self, sql: str, *args):
        self.executed.append(sql)
        if "to_regclass('biz.emails')" in sql:
            return _FakeCur((True,))
        if "pg_get_viewdef" in sql:
            return _FakeCur((self.viewdef,))
        return _FakeCur((None,))


class TestEnsureItemsViewNoLock(unittest.TestCase):
    def test_skips_create_or_replace_when_full_view_already_installed(self) -> None:
        pg = _FakePg(
            "SELECT m.matter_id, e.sender, t.sender, m.touched_at, "
            "(SELECT max(l.at) FROM assist.matter_log l) AS requested_at, "
            "'[]'::jsonb AS mail_handle_groups "
            "FROM assist.matters m LEFT JOIN biz.emails e ON true "
            "LEFT JOIN biz.teams_messages t ON true"
        )
        self.assertEqual(ensure_items_view(pg), "full")
        self.assertFalse(
            any("CREATE OR REPLACE VIEW" in s for s in pg.executed),
            f"unexpected DDL on steady-state view: {pg.executed}",
        )

    def test_rebuilds_with_lock_timeout_when_view_missing_columns(self) -> None:
        pg = _FakePg("SELECT m.matter_id FROM assist.matters m")
        self.assertEqual(ensure_items_view(pg), "full")
        self.assertTrue(any("lock_timeout" in s for s in pg.executed))
        self.assertTrue(any("CREATE OR REPLACE VIEW" in s for s in pg.executed))


class TestPoUpdateCopyHygiene(unittest.TestCase):
    def test_no_double_po_prefix_and_humanized_shipped_date(self) -> None:
        ev = LifecycleEvent(
            kind="shipped",
            date=dt.date(2026, 11, 12),
            said=dt.datetime(2026, 11, 12, 15, 0, tzinfo=dt.timezone.utc),
            quote="Shipped via UPS",
            confidence="high",
            citation=EvidenceCitation(
                kind="email",
                handle="email://po-ship-1",
                label="Shipment confirmation",
                date="2026-11-12",
                snippet="Shipped via UPS",
            ),
            tracking="1Z999AA10123456784",
        )
        updates = prepared_updates(
            po_number="PO100524",
            po_handle='api://public.app_purchase_order/{"id":"po_abc"}',
            supplier="Acme Packaging",
            status="open",
            pilot=False,
            promised_date=None,
            requested_date=None,
            events=[ev],
            has_receipt=False,
            has_ap_invoice=False,
        )
        self.assertEqual(len(updates), 1)
        u = updates[0]
        self.assertEqual(u.title, "Update PO 100524 in the Portal")
        self.assertNotIn("PO PO", u.title)
        self.assertNotIn("PO PO", u.reason)
        self.assertNotIn("shippedAt", u.reason)
        self.assertNotIn("T12:00:00.000Z", u.reason)
        self.assertIn("tracking number 1Z999AA10123456784", u.reason)
        self.assertIn("shipped 2026-11-12", u.reason)
        # Machine write proposal still keeps exact Portal API schema
        change = u.proposal["arguments"]["change"]
        self.assertEqual(change["trackingNumber"], "1Z999AA10123456784")
        self.assertEqual(change["shippedAt"], "2026-11-12T12:00:00.000Z")


class TestFinanceMeasuresDeptScope(unittest.TestCase):
    def _spec(self, iid: str, group: str) -> Spec:
        return Spec(id=iid, title=iid, about=iid, sql="SELECT 1", chart="line", group=group, scope="everyone")

    def test_finance_measures_hidden_for_production_purchasing_quality_but_kept_for_finance_and_exec(self) -> None:
        specs = [
            self._spec("measure_revenue", "Measures: Finance"),
            self._spec("measure_gross_margin", "Measures: Finance"),
            self._spec("measure_batches_produced", "Measures: Production"),
            self._spec("measure_purchases_ordered", "Measures: Purchasing"),
            self._spec("stock_vs_open_orders", "Operations"),
        ]
        backend = SimpleNamespace()
        reader = SimpleNamespace()
        for dept in ("production", "purchasing", "quality"):
            with patch("operator_api.home_needs.reader_primary_role", return_value=dept):
                kept = [s.id for s in _dept_filtered_specs(backend, reader, specs, everyone=False)]
            self.assertNotIn("measure_revenue", kept)
            self.assertNotIn("measure_gross_margin", kept)
            self.assertIn("measure_batches_produced", kept)
        with patch("operator_api.home_needs.reader_primary_role", return_value="finance"):
            kept_fin = [s.id for s in _dept_filtered_specs(backend, reader, specs, everyone=False)]
        self.assertIn("measure_revenue", kept_fin)
        with patch("operator_api.home_needs.reader_primary_role", return_value="production"):
            kept_exec = [s.id for s in _dept_filtered_specs(backend, reader, specs, everyone=True)]
        self.assertIn("measure_revenue", kept_exec)


if __name__ == "__main__":
    unittest.main()
