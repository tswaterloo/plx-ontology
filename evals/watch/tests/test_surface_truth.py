"""Unit tests for ``evals.watch.surface_truth`` daily per-surface truth checker.

Proves both clean (all 7 surfaces passing) and degraded (pilot leak, non-live sales order
alert, stale po_chase) paths produce exact ``n of m`` counts, ``below_bar`` / ``page_alert``
flags, and ``SCORE-1202.md``-compatible markdown table rows.

Evidence: isolated-fixture.
"""
from __future__ import annotations

import datetime as dt
import unittest

from evals.watch import surface_truth as st


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakePG:
    """Minimal read-only PG stand-in matching the queries in ``evals.watch.surface_truth``."""

    def __init__(
        self,
        *,
        late_pos: int = 2,
        po_late_alerts: int = 2,
        po_pilot_leaks: int = 0,
        so_alerts_open: int = 10,
        so_non_live_leaks: int = 0,
        stale_po_chase: bool = False,
        unactionable_promise: bool = False,
        pilot_flagged: int = 0,
        model_alerts: int = 3,
        model_alert_orphans: int = 0,
        retired_rule_alerts: int = 0,
    ) -> None:
        self.pilot_flagged = pilot_flagged
        # the open alerts as the model judged them (rule model_alert, 12-09): how many, how
        # many name no record the business model holds, and open rows of a retired rule
        self.model_alerts = model_alerts
        self.model_alert_orphans = model_alert_orphans
        self.retired_rule_alerts = retired_rule_alerts
        self.late_pos = late_pos
        self.po_late_alerts = po_late_alerts
        self.po_pilot_leaks = po_pilot_leaks
        self.so_alerts_open = so_alerts_open
        self.so_non_live_leaks = so_non_live_leaks
        self.stale_po_chase = stale_po_chase
        self.unactionable_promise = unactionable_promise

    def execute(self, sql: str, params=None):
        s = " ".join(sql.split())
        if s.startswith("SELECT to_regclass"):
            return _FakeCursor([(True,)])
        if "FROM biz.alerts a WHERE a.state = 'open' AND a.rule = %s AND NOT EXISTS" in s:
            return _FakeCursor([(self.model_alert_orphans,)])
        if s.endswith("FROM biz.alerts WHERE state = 'open' AND rule = %s"):
            return _FakeCursor([(self.model_alerts,)])
        if s.endswith("FROM biz.alerts WHERE state = 'open' AND rule <> %s"):
            return _FakeCursor([(self.retired_rule_alerts,)])
        if "SELECT count(DISTINCT p.handle) FROM biz.purchase_orders" in s:
            return _FakeCursor([(self.late_pos,)])
        if "SELECT count(DISTINCT handle) FROM biz.alerts WHERE rule = 'po_late'" in s:
            return _FakeCursor([(self.po_late_alerts,)])
        if "WHERE a.rule = 'po_late' AND a.state = 'open' AND NOT (" in s:
            return _FakeCursor([(self.po_pilot_leaks,)])
        if "WHERE a.rule = 'po_late' AND a.state = 'open'" in s and "coalesce(p.pilot, false)" in s:
            return _FakeCursor([(self.pilot_flagged,)])
        if "SELECT p.handle, p.po_number, p.supplier, p.source_systems" in s:
            return _FakeCursor([
                ("bc://production/c1/purchaseOrders/u1@v1", "PO1001", "Alpha Ltd", "bc"),
                ("api://public.app_purchase_order/%7B%22id%22%3A%22p2%22%7D@v1", "PO1002", "Beta Inc", "portal"),
            ])
        if "SELECT count(*) FROM biz.alerts WHERE state = 'open' AND rule = ANY" in s:
            rules = params[0] if params else []
            if "po_late" in rules:
                return _FakeCursor([(self.po_late_alerts,)])
            return _FakeCursor([(self.so_alerts_open,)])
        if "JOIN biz.purchase_orders p ON p.handle = a.handle" in s and "AND NOT (" in s:
            return _FakeCursor([(self.po_pilot_leaks,)])
        if "JOIN biz.purchase_orders p ON p.handle = a.handle" in s and "coalesce(p.pilot, false)" in s:
            return _FakeCursor([(self.pilot_flagged,)])
        if "JOIN biz.sales_orders s ON s.handle = a.handle" in s:
            return _FakeCursor([(self.so_non_live_leaks,)])
        if "SELECT person_id, name FROM biz.staff WHERE lower(email) = %s LIMIT 1" in s:
            email = params[0]
            return _FakeCursor([(f"pid-{email}", email.split("@")[0].title())])
        if "SELECT person_id, name, department FROM biz.staff WHERE lower(email) = %s" in s:
            email = params[0]
            return _FakeCursor([(f"pid-{email}", email.split("@")[0].title(), "Ops")])
        if "FROM assist.matter_items m WHERE m.owner_person = %s" in s:
            assert "matter_places" not in s   # the stale placements are never read
            rows = [
                (
                    "m-good-1", "conversation", "Reply to supplier about ETA",
                    "Supplier asked to confirm dock window", "reply", None,
                    {"reasons": ["asked for dock window"], "links": [{"href": "/source?handle=x"}]}, "now",
                ),
            ]
            if self.stale_po_chase:
                rows.append((
                    "m-stale", "record", "Chase Vendor on PO 555", "Their date passed",
                    "new_message", None,
                    {"check": {"finding": "po_chase"}, "reasons": ["1 supplier invoice(s) in AP"]}, "now",
                ))
            if self.unactionable_promise:
                rows.append((
                    "m-noop", "promise", "You said: printing now", "printing now",
                    "nothing", None, {}, "now",
                ))
            return _FakeCursor(rows)
        if "SELECT s.name, m.matter_id, m.kind, m.title, m.detail, m.next_act, m.due_at, m.sources" in s:
            rows = [
                (
                    "Vince", "m-good-1", "conversation", "Reply to supplier about ETA",
                    "Supplier asked to confirm dock window", "reply", None,
                    {"reasons": ["asked for dock window"], "links": [{"href": "/source?handle=x"}]},
                ),
                (
                    "Ross", "m-prom-dated", "promise", "You said: Set up courier waybill tomorrow",
                    "Set up courier waybill tomorrow", "nothing",
                    dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc),
                    {"links": [{"href": "/source?handle=y"}]},
                ),
            ]
            if self.unactionable_promise:
                rows.append((
                    "Jesse", "m-noop", "promise", "You said: printing now",
                    "printing now", "nothing", None, {},
                ))
            return _FakeCursor(rows)
        if "SELECT amount_due_currency, round(sum(amount_due), 2) FROM biz.customer_balances" in s:
            return _FakeCursor([("CAD", "1000.00"), ("USD", "2500.00")])
        if "GROUP BY po_number HAVING count(DISTINCT handle) > 1" in s:
            return _FakeCursor([(
                "PO100999",
                ["bc://production/c1/purchaseOrders/u1@v1", "api://public.app_purchase_order/%7B%22id%22%3A%22p9%22%7D@v1"],
                ["Alpha Ltd", "Beta Inc"],
                ["bc", "portal"],
            )])
        if "SELECT handle FROM biz.purchase_orders LIMIT 5" in s:
            return _FakeCursor([("api://public.app_purchase_order/%7B%22id%22%3A%22p9%22%7D@v1",)])
        if "SELECT handle FROM biz.emails WHERE handle IS NOT NULL LIMIT 5" in s:
            return _FakeCursor([("graph-mail://box/m1",)])
        if "GROUP BY 1 HAVING count(*) > 1" in s:
            return _FakeCursor([(0,)])
        if "SELECT count(*) FROM biz.staff WHERE email IS NOT NULL" in s:
            return _FakeCursor([(4,)])
        raise AssertionError(f"unexpected SQL in fake PG: {s}")


class SurfaceTruthTests(unittest.TestCase):
    def test_a_pilot_po_alert_is_counted_and_flagged_never_a_leak(self) -> None:
        # 12-04: a BC pilot purchase order is a real order; an alert on one the measures count
        # passes and is said as flagged, and every PO alert rule reads its measure's rows
        report = st.run(_FakePG(pilot_flagged=1), pilots=("vince@petrasoap.com",))
        self.assertTrue(report["overall"]["all_ok"], report["below_bar"])
        home, alerts = report["surfaces"]["home"], report["surfaces"]["alerts"]
        self.assertEqual(home["details"]["home_po_late_pilot_flagged"], 1)
        # alerts are the model's judgement since 12-09 (8a37c267ee): checked by whether each
        # names a record the business model holds, not against the retired PO rules
        self.assertEqual({k: alerts["details"][k] for k in (
            "model_alerts_open", "model_alerts_without_record", "other_rule_alerts_open")},
            {"model_alerts_open": 3, "model_alerts_without_record": 0,
             "other_rule_alerts_open": 0})
        self.assertEqual(alerts["issues"], [])

    def test_clean_run_passes_all_seven_surfaces_and_formats_score_row(self) -> None:
        pg = _FakePG()
        report = st.run(pg, pilots=("vince@petrasoap.com", "ross@petrasoap.com"))
        self.assertEqual(report["schema"], st.SCHEMA)
        self.assertEqual(set(report["surfaces"]), set(st.SURFACES))
        self.assertTrue(report["overall"]["all_ok"], report["below_bar"])
        self.assertFalse(report["page_alert"])
        self.assertEqual(report["below_bar"], [])

        row = st.format_score_row(report, stamp="2026-12-03 14:00")
        self.assertIn("| 2026-12-03 14:00 |", row)
        self.assertIn("home ", row)
        self.assertIn("needs-you ", row)
        self.assertNotIn("!", row)

    def test_degraded_surfaces_flag_below_bar_and_page_alert(self) -> None:
        pg = _FakePG(
            po_pilot_leaks=1,
            so_non_live_leaks=3,
            stale_po_chase=True,
            unactionable_promise=True,
            model_alert_orphans=2,
            retired_rule_alerts=1,
        )
        report = st.run(pg, pilots=("vince@petrasoap.com",))
        issues = report["surfaces"]["alerts"]["issues"]
        self.assertIn("2 of 3 open model alerts name no record the business model holds",
                      issues)
        self.assertIn("1 open alerts of a retired rule are still in the table", issues)
        self.assertTrue(report["page_alert"])
        self.assertFalse(report["overall"]["all_ok"])
        flagged = {b["surface"] for b in report["below_bar"]}
        self.assertTrue({"home", "alerts", "needs_you", "assist"} <= flagged, flagged)

        row = st.format_score_row(report, stamp="2026-12-03 14:00")
        self.assertIn("alerts ", row)
        self.assertIn("!", row)


if __name__ == "__main__":
    unittest.main()
