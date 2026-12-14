"""The fixed-threshold alert rules are retired (owner 12-09): every reader of their rows reads
the model's judgement instead, and the late purchase orders read their own view.

Boundary checks: what the Alerts tab, Home's at-risk lines, the reply list, the late list and
the Assist workflow triggers serve, and that none of them goes silently empty when the
judgement cannot be read."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
import unittest
from unittest import mock

from operating import needs_judgement as nj
from operator_api import briefs, late_page as lp, models as m, page_sql as ps
from operator_api.errors import UserFacing


def _alert(handle: str, when: str, since: str, title: str) -> dict:
    return {"rule": "model_alert", "kind": "model_alert", "record_table": "records",
            "handle": handle, "topic": "", "concerns": "a@x.test", "why": f"{title}: because",
            "since": since, "state": "open",
            "judged": {"title": title, "when": when, "evidence": ["quoted words"]},
            "cited": [{"handle": handle, "label": f"Order {handle}", "type": "SalesOrder",
                       "system": "portal"}]}


def _part(status: str, note: str = "") -> m.HomeNeedPart:
    return m.HomeNeedPart(source="alerts", label="Records", status=status, note=note or None,
                          as_of="2026-12-09T16:15:00+00:00")


SCOPE = SimpleNamespace(visit=None, routing=None, enabled=())


class AlertsTab(unittest.TestCase):
    def briefing(self, rows, part):
        with mock.patch.object(ps, "reader_scope", return_value=SCOPE), \
                mock.patch("operator_api.needs_you.record_alerts", return_value=(rows, part)), \
                mock.patch.object(ps, "read", side_effect=AssertionError("no rule rows")):
            return ps.alert_briefing(object(), object(), top=7)

    def test_lists_the_readers_model_alerts_in_the_models_order(self):
        rows = [_alert("h-later", "later", "2026-12-09T10:00:00+00:00", "Later one"),
                _alert("h-now", "now", "2026-12-09T09:00:00+00:00", "Now one"),
                _alert("h-today", "today", "2026-12-09T11:00:00+00:00", "Today one")]
        got = self.briefing(rows, _part("ok"))
        self.assertEqual(got.status, "read")
        self.assertEqual(got.count, 3)
        self.assertEqual([i.object_id for i in got.items], ["h-now", "h-today", "h-later"])
        self.assertEqual({i.event_type for i in got.items}, {"model_alert"})
        self.assertEqual([(g.event_type, g.count) for g in got.groups], [("model_alert", 3)])
        self.assertEqual(got.items[0].subject_label, "Order h-now")

    def test_nothing_judged_yet_is_said_and_a_failed_read_is_never_empty(self):
        none = self.briefing([], _part("not_run", "the record changes have not been judged yet"))
        # a status the frozen UI words ("hasn't run on this server"), never "Nothing open"
        self.assertEqual((none.status, none.count, none.groups), ("not_configured", 0, []))
        self.assertIn("not been judged yet", none.routing_basis)
        ran_badly = self.briefing([], _part("partial", "the last judging run says failed"))
        self.assertEqual(ran_badly.status, "unavailable")
        self.assertIn("says failed", ran_badly.routing_basis)
        # judged well and nothing open: the one honest empty
        quiet = self.briefing([], _part("ok"))
        self.assertEqual((quiet.status, quiet.count), ("read", 0))
        # a failed run with alerts still open shows them, said
        some = self.briefing([_alert("h1", "now", "2026-12-09T09:00:00+00:00", "One")],
                             _part("partial", "the last judging run says failed"))
        self.assertEqual((some.status, some.count), ("read", 1))
        self.assertIn("says failed", some.routing_basis)
        failed = self.briefing([], _part("failed", "your access could not be decided now"))
        self.assertEqual(failed.status, "unavailable")
        off = self.briefing([], _part("off", "business records are not connected here"))
        self.assertEqual(off.status, "not_configured")

    def test_a_retired_rule_type_pages_nothing_and_never_reads_its_rows(self):
        with mock.patch.object(ps, "read", side_effect=AssertionError("no rule rows")):
            got = ps.alert_briefing_items(object(), object(), "po_late")
        self.assertEqual((got.total, got.items), (0, []))

    def test_the_model_type_pages_and_a_failed_read_raises(self):
        rows = [_alert(f"h{i}", "soon", f"2026-12-0{i}T00:00:00+00:00", f"T{i}")
                for i in range(1, 6)]
        with mock.patch.object(ps, "reader_scope", return_value=SCOPE), \
                mock.patch("operator_api.needs_you.record_alerts",
                           return_value=(rows, _part("ok"))):
            got = ps.alert_briefing_items(object(), object(), "model_alert", offset=2, limit=2)
        self.assertEqual((got.total, len(got.items), got.more), (5, 2, True))
        with mock.patch.object(ps, "reader_scope", return_value=SCOPE), \
                mock.patch("operator_api.needs_you.record_alerts",
                           return_value=([], _part("failed"))):
            with self.assertRaises(UserFacing):
                ps.alert_briefing_items(object(), object(), "model_alert")


class HomeAndLate(unittest.TestCase):
    def test_the_late_list_reads_only_its_own_view(self):
        asked = []

        def read(_b, _r, reads, ids=False):
            asked.extend(r["name"] for r in reads)
            rows = {r["name"]: [] for r in reads}
            rows["late_po_count"] = [{"late": 2}]
            rows["views_as_of"] = [{"view": "purchase_orders", "built_at": None}]
            return rows, {}
        with mock.patch.object(ps, "read", side_effect=read), \
                mock.patch("operator_api.po_closing.params",
                           return_value={"closed": "", "bc_pilot": True}):
            got = lp.late_page(object(), object())
        self.assertEqual(got.total, 2)
        self.assertFalse([n for n in asked if "alert" in n], asked)

    def test_home_at_risk_is_the_judgement_and_unknown_when_it_cannot_be_read(self):
        """Home's at-risk lines are the model's alerts; the late purchase orders are never
        read here (they are the model's pinned answer, ``panel_answers.late_count``)."""
        rows = [_alert("h1", "today", "2026-12-09T10:00:00+00:00", "Check order")]
        late = mock.Mock(side_effect=AssertionError("Home read the late view"))
        with mock.patch.object(ps, "late_page", late), \
                mock.patch("operator_api.needs_you.record_alerts",
                           return_value=(rows, _part("ok"))):
            risk, risk_total, _ran = ps.alert_home(object(), object())
        self.assertEqual(risk_total, 1)
        self.assertEqual((risk[0].label, risk[0].kind), ("Check order", "model_alert"))
        with mock.patch.object(ps, "late_page", late), \
                mock.patch("operator_api.needs_you.record_alerts",
                           return_value=([], _part("failed"))):
            got = ps.alert_home(object(), object())
        self.assertIsNone(got[1])   # unknown, never "0 at risk"
        for part in (_part("not_run", "not judged yet"), _part("partial", "run says failed")):
            with mock.patch.object(ps, "late_page", late), \
                    mock.patch("operator_api.needs_you.record_alerts", return_value=([], part)):
                self.assertIsNone(ps.alert_home(object(), object())[1], part.status)
        late.assert_not_called()

    def test_suggestion_cards_come_from_the_late_view_and_retired_types_are_named(self):
        po = m.LatePo(object_id="PurchaseOrder:1", label="PO 1", supplier="S", days_late=4,
                      reason="4 days past", open_url="/r/1")
        with mock.patch.object(ps, "late_page", return_value=lp.LatePage(1, [po], None, [])):
            got = ps.alert_suggestion_items(object(), object(), {"po_late", "negative_margin"})
        self.assertEqual([i["object_id"] for i in got["items"]], ["PurchaseOrder:1"])
        self.assertEqual(got["unavailable_types"], ["negative_margin"])
        self.assertFalse(got["complete"])


class Replies(unittest.TestCase):
    def backend(self):
        b = briefs.BriefsMixin()
        b.today = lambda: dt.date(2026, 12, 9)
        return b

    def test_the_reply_list_is_the_judged_messages_only(self):
        msg = nj.Need(key="event:e1", source="message", title="Answer the price question",
                      why=("They asked twice",), when="today", at="2026-12-07T12:00:00+00:00",
                      sender="buyer@cust.test", channel="mail", event_id="e1",
                      records=("h-so",))
        done = nj.Need(key="event:e2", source="message", title="Already answered", why=(),
                       when="now", at="2026-12-08T12:00:00+00:00", event_id="e2")
        rec = nj.Need(key="alert:h", source="record", title="A record", why=("x",))
        with mock.patch("operator_api.needs_you._events",
                        return_value=([msg, done, rec], _part("ok"), {"event:e2": "wrote"})):
            got = self.backend()._judged_replies(object())
        self.assertEqual([x["id"] for x in got["lines"]], ["need:e1"])
        line = got["lines"][0]
        self.assertEqual((line["days"], line["citations"]), (2, ["h-so"]))
        self.assertEqual(line["draft"]["to"], [{"address": "buyer@cust.test"}])

    def test_nothing_read_is_said_not_read_never_an_empty_list(self):
        for status in ("not_run", "partial", "off"):
            with mock.patch("operator_api.needs_you._events",
                            return_value=([], _part(status), {})):
                self.assertIsNone(self.backend()._judged_replies(object()), status)
        with mock.patch("operator_api.needs_you._events", return_value=([], _part("ok"), {})):
            got = self.backend()._judged_replies(object())
        self.assertEqual((got["total"], got["lines"]), (0, []))   # read well: really none

    def test_an_unreadable_judgement_is_not_an_empty_list(self):
        with mock.patch("operator_api.needs_you._events", side_effect=RuntimeError("down")):
            self.assertIsNone(self.backend()._judged_replies(object()))
        b = self.backend()
        b._judged_replies = lambda reader: None
        with self.assertRaises(UserFacing):
            b.reply_triage(object())


class DecidedApprovals(unittest.TestCase):
    """A reply line about a Mission Control approval that Mission Control already decided
    (approved, withdrawn, ...) owes nothing and leaves the list; a pending one, an unknown
    one, a line about anything else, or an unread status keeps its line."""

    OIDS = {g: 'MCApproval:mission_control.approvals:{"id":"%s","scope":"live"}' % g
            for g in ("apg_done", "apg_wait", "apg_new")}

    def backend(self, rows=None, fail=False):
        class Conn:
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def execute(s, sql, params):
                if fail:
                    raise RuntimeError("down")
                assert "biz.mission_control_items" in sql
                return SimpleNamespace(fetchall=lambda: [r for r in rows if r[0] in params[0]])
        b = briefs.BriefsMixin()
        b.pg_dsn = "x"
        b.pg = lambda: SimpleNamespace(connection=lambda: Conn())
        lines = [{"object_id": self.OIDS[g]} for g in ("apg_done", "apg_wait", "apg_new")]
        lines.append({"object_id": "Email:mail:abc"})
        b._judged_replies = lambda reader: {"as_of": "2026-12-14", "total": len(lines),
                                            "lines": lines, "sent": 0, "writes": 0}
        return b

    def test_decided_lines_leave_and_the_rest_stay(self):
        b = self.backend(rows=[("apg_done", "approved"), ("apg_wait", "pending")])
        got = b._decided_at_source(b._judged_replies(None)["lines"])
        self.assertEqual(got, {self.OIDS["apg_done"]})

    def test_an_unread_status_keeps_every_line(self):
        b = self.backend(fail=True)
        self.assertEqual(b._decided_at_source(b._judged_replies(None)["lines"]), set())

    def test_the_gate_id_is_read_from_the_object_id_only(self):
        self.assertEqual(briefs.mc_approval_gate(self.OIDS["apg_done"]), "apg_done")
        for other in ("Email:mail:abc", "MCApproval:t:notjson", None, ""):
            self.assertIsNone(briefs.mc_approval_gate(other))


class WorkflowTriggers(unittest.TestCase):
    def test_po_late_and_qc_hold_read_facts_and_customer_change_the_owners_judgement(self):
        from operating import assist_workflows as aw
        seen = []

        class PG:
            def execute(self, sql, params=None):
                seen.append(sql)
                return SimpleNamespace(fetchall=lambda: [])
        door = SimpleNamespace(authorized=True, person="a@x.test", identities=frozenset(),
                               table_sql=lambda cols, alias="": ("", []),
                               alert_sql=lambda cols, alias="a": ("", []))
        since = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
        with mock.patch.object(aw, "_table_columns", return_value=set()):
            aw._match_late_pos(PG(), since=since, filter_text="", instr="", door=door)
            aw._match_holds(PG(), since=since, filter_text="", instr="", door=door)
            aw._match_own_alerts(PG(), since=since, filter_text="", record_type="Customer",
                                 dk_prefix="c", note_prefix="n", instr="", door=door)
        late, holds, own = seen
        self.assertIn("FROM biz.purchase_orders", late)
        self.assertIn("verdict = 'late'", late)
        self.assertIn("b.on_hold IS TRUE", holds)
        self.assertNotIn("biz.alerts", late + holds)
        self.assertIn("a.private IS TRUE", own)
        self.assertIn("lower(a.concerns) = ANY", own)
        closed = SimpleNamespace(authorized=False)
        self.assertEqual(aw._match_late_pos(PG(), since=since, filter_text="", instr="",
                                            door=closed), [])


if __name__ == "__main__":
    unittest.main()
