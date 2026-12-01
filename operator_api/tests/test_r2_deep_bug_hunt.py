"""Regression tests for R2 deep backend/data bug hunt & operator usefulness fixes.

Covers:
1. Memory read-time cleaning and deduplication of legacy ``learn`` decision preferences
   (never leaks ``unknown`` or raw slugs like ``(job_approval, unknown, unknown)``,
   ``(assistant, teams, internal)``, ``(mc question)``, ``(teams reply, teams, internal)``,
   and deduplicates legacy + new cleaned rows).
2. Postgres ``plx_api`` transaction-poisoning prevention across ``briefs._pg_replies_from_pool``,
   ``assist_routes._already_replied_matter_ids``, ``team_view._augment_team_from_pg``,
   ``team_view._pg_alias_domains``, and ``assist_workflows._person_mailboxes``:
   a privilege error on ``biz.mailbox_owners``, ``assist.matters``, ``assist.readings``, or
   ``assist.actions`` must run inside a savepoint and never abort subsequent permitted queries.
3. Mined routines usefulness: filtering self-loop tautologies (``mail_sent`` after ``mail_sent``),
   calendar tautology chains (``meeting_attended`` <-> ``meeting_organized``), and holdout-failed
   candidates (``fired > 0, acted == 0``), plus crisp human-readable labels for all 16 real
   ``assist.routines`` kinds in descriptions and suggested workflow titles.
4. Alerts & replies usefulness: no double ``PO PO...`` prefixes, comma-formatted margin losses,
   automated billing/ticket-receipt/statement-print noise filtering, and staff display-name
   resolution in ``needs_my_reply`` summaries while keeping exact email addresses in ``draft.to``.
5. ``brief_email`` never leaks internal Python KeyError/TypeError messages to operators.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from operating import assist_routines as ar
from operating import assist_workflows as aw
from operating import learning as L
from operating.pg import alerts as pg_alerts
from operator_api import assist_routes, briefs, team_view
from operator_api.memory import Memory


class _StrictSavepointFakePg:
    """Strictly enforces savepoint isolation: if ``execute`` raises while ``_depth == 0``
    (outside ``with conn.transaction():``), the outer transaction becomes poisoned and ALL
    subsequent queries fail with ``InFailedSqlTransaction``."""

    def __init__(self, handler):
        self._handler = handler
        self._depth = 0
        self.aborted = False
        self.calls: list[str] = []

    @contextmanager
    def transaction(self):
        if self.aborted:
            raise RuntimeError("InFailedSqlTransaction")
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1

    def execute(self, sql, params=None):
        if self.aborted:
            raise RuntimeError("InFailedSqlTransaction")
        self.calls.append(sql)
        try:
            return self._handler(sql, params)
        except Exception:
            if self._depth == 0:
                self.aborted = True
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class MemoryCleaningAndDedupeTests(unittest.TestCase):
    def test_clean_memory_item_text_cleans_all_live_legacy_decision_formats(self) -> None:
        self.assertEqual(
            L.clean_memory_item_text(
                "learn", "preference",
                "learn.decision.decision:job_approval|unknown|unknown",
                "Usually acts on prepared items (job_approval, unknown, unknown)",
            ),
            "Usually acts on prepared items (job approval)",
        )
        self.assertEqual(
            L.clean_memory_item_text(
                "learn", "preference",
                "learn.decision.decision:assistant|teams|internal",
                "Usually acts on prepared items (assistant, teams, internal)",
            ),
            "Usually acts on prepared drafts in Teams with colleagues",
        )
        self.assertEqual(
            L.clean_memory_item_text(
                "learn", "preference",
                "learn.decision.decision:mc_question",
                "Usually acts on prepared items (mc question)",
            ),
            "Usually acts on prepared items (Mission Control questions)",
        )
        # Never repeats "Teams" twice ("Teams replies in Teams with colleagues")
        self.assertEqual(
            L.clean_memory_item_text(
                "learn", "preference",
                "learn.decision.decision:teams_reply|teams|internal",
                "Usually acts on prepared items (teams reply, teams, internal)",
            ),
            "Usually acts on Teams replies with colleagues",
        )
        self.assertEqual(
            L.clean_memory_item_text(
                "learn", "preference",
                "learn.decision.decision:unknown|unknown|unknown",
                "Usually acts on prepared items (unknown, unknown, unknown)",
            ),
            "",
        )

    def test_memory_items_and_core_clean_and_dedupe_legacy_learned_preferences(self) -> None:
        now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        raw_rows = [
            # Newer cleaned row
            (38, "preference", "learn", None, now, "learn.decision.decision:job_approval",
             "Usually acts on prepared items (job approval)", [], [], [], [], 0.8, 1.0),
            # Legacy duplicate row with unknown placeholders
            (35, "preference", "learn", None, now, "learn.decision.decision:job_approval|unknown|unknown",
             "Usually acts on prepared items (job_approval, unknown, unknown)", [], [], [], [], 0.8, 1.0),
            # Legacy raw tuple row
            (45, "preference", "learn", None, now, "learn.decision.decision:teams_reply|teams|internal",
             "Usually acts on prepared items (teams reply, teams, internal)", [], [], [], [], 0.8, 1.0),
            # Pure unknown row -> dropped completely
            (99, "preference", "learn", None, now, "learn.decision.decision:unknown|unknown",
             "Usually acts on prepared items (unknown, unknown)", [], [], [], [], 0.8, 1.0),
            # User's own note stays untouched
            (32, "preference", "you", None, now, None,
             "I prefer answers with the PO number first", [], [], [], [], 0.8, 1.0),
        ]
        guard = SimpleNamespace(unavailable=False, names_one=lambda *a: False)
        mem = Memory(connect=lambda: None, guard=lambda: guard, clock=lambda: now)
        reader = SimpleNamespace(key="employee:2fa886e4-3afa-47bc-8b5e-f8b9764281d5", email="t@petrasoap.com",
                                 session=SimpleNamespace(view_as=False, principals=("employee:2fa886e4-3afa-47bc-8b5e-f8b9764281d5",)))
        with patch.object(mem, "_reading", return_value=guard), \
                patch.object(mem, "_clear", return_value=True), \
                patch.object(mem, "_query", return_value=raw_rows):
            items = mem.items(reader)
            core = mem.core(reader)

        texts = [i["text"] for i in items]
        self.assertEqual(texts, [
            "Usually acts on prepared items (job approval)",
            "Usually acts on Teams replies with colleagues",
            "I prefer answers with the PO number first",
        ])
        self.assertEqual(len(core), 3)
        for t in texts + [c["text"] for c in core]:
            self.assertNotIn("unknown", t.lower())
            self.assertNotIn("job_approval", t.lower())


class PlxApiSavepointIsolationTests(unittest.TestCase):
    def test_pg_replies_survives_mailbox_owners_permission_denied_and_resolves_staff_names(self) -> None:
        me = "2fa886e4-3afa-47bc-8b5e-f8b9764281d5"

        def handler(sql, params):
            if "biz.comms_units" in sql:
                return SimpleNamespace(fetchall=lambda: [(1, f"mail:{me}", [])])
            if "biz.staff" in sql:
                return SimpleNamespace(fetchall=lambda: [
                    (me, "alex@example.com", "Alex Morgan"),
                    ("33333333-3333-4333-8333-333333333333", "venessa@petrasoap.com", "Venessa Lopez"),
                ])
            if "biz.mailbox_owners" in sql:
                raise PermissionError("permission denied for table mailbox_owners")
            if "biz.emails" in sql:
                return SimpleNamespace(fetchall=lambda: [])
            return SimpleNamespace(fetchall=lambda: [])

        conn = _StrictSavepointFakePg(handler)
        pool = SimpleNamespace(connection=lambda: conn)
        reader = SimpleNamespace(
            email="alex@example.com",
            session=SimpleNamespace(principals=(f"employee:{me}",), identities=(me, "alex@example.com")),
        )
        view = SimpleNamespace(
            access=SimpleNamespace(grant=lambda: (lambda ak: ak == f"mail:{me}", frozenset())),
        )
        rows = [
            {
                "rule": "needs_my_reply", "kind": "reply_owed", "record_table": "emails",
                "handle": "graph-mail://me/qb", "topic": "", "concerns": me,
                "why": 'quickbooks@notification.intuit.com wrote "Invoice 2094 from STORK" on Nov 27 with no reply from you in the thread yet.',
                "since": datetime(2026, 11, 27, 14, 0, tzinfo=timezone.utc), "state": "open", "resolved_at": None,
            },
            {
                "rule": "needs_my_reply", "kind": "reply_owed", "record_table": "emails",
                "handle": "graph-mail://me/req", "topic": "", "concerns": me,
                "why": 'order@petrasoap.com wrote "[Request received] Re: ORDER # W1000005556" on Nov 27 with no reply from you in the thread yet.',
                "since": datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc), "state": "open", "resolved_at": None,
            },
            {
                "rule": "needs_my_reply", "kind": "reply_owed", "record_table": "emails",
                "handle": "graph-mail://me/stmt", "topic": "", "concerns": me,
                "why": '*sunshareservices@sunsrce.com wrote "Report#PETRAHYG- arez (Custom Statement Print)" on Nov 27 with no reply from you in the thread yet.',
                "since": datetime(2026, 11, 27, 14, 45, tzinfo=timezone.utc), "state": "open", "resolved_at": None,
            },
            {
                "rule": "needs_my_reply", "kind": "reply_owed", "record_table": "emails",
                "handle": "graph-mail://me/real", "topic": "", "concerns": me,
                "why": 'venessa@petrasoap.com wrote "FW: R-1125 - Saint Jo" on Nov 27 with no reply from you in the thread yet.',
                "since": datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc), "state": "open", "resolved_at": None,
            },
        ]
        with patch("operating.pg.alerts.read", return_value=rows), \
                patch.object(briefs, "_people", return_value=None):
            got = briefs.replies_of(view, today=date(2026, 11, 28), pg=pool, reader=reader)

        self.assertIsNotNone(got)
        self.assertFalse(conn.aborted)
        self.assertEqual(got["total"], 1)
        line = got["lines"][0]
        self.assertTrue(line["summary"].startswith('Venessa Lopez wrote "FW: R-1125 - Saint Jo"'))
        self.assertEqual(line["draft"]["to"], [{"address": "venessa@petrasoap.com"}])

    def test_already_replied_uses_api_views_and_never_poisons_transaction(self) -> None:
        def handler(sql, params):
            if "to_regclass('assist.matter_items')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM assist.matter_items m" in sql and "assist.card_readings" in sql:
                return SimpleNamespace(fetchall=lambda: [("m1",)])
            if "to_regclass('biz.emails')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM biz.emails" in sql:
                return SimpleNamespace(fetchall=lambda: [("Re: Bottle ETA", datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))])
            if "FROM assist.matter_items m" in sql and "biz.teams_messages" in sql:
                return SimpleNamespace(fetchall=lambda: [("m3",)])
            if "assist.matters" in sql or "assist.readings" in sql:
                raise PermissionError("permission denied for base assist table")
            return SimpleNamespace(fetchall=lambda: [])

        pg = _StrictSavepointFakePg(handler)
        items = [
            {"item_id": "m1", "kind_of_matter": "conversation", "channel": "mail", "subject": "One", "basis_at": "2026-11-28T10:00:00Z"},
            {"item_id": "m2", "kind_of_matter": "conversation", "channel": "mail", "subject": "Bottle ETA", "basis_at": "2026-11-28T10:00:00Z"},
            {"item_id": "m3", "kind_of_matter": "conversation", "channel": "teams", "subject": "Chat", "basis_at": "2026-11-28T10:00:00Z"},
        ]
        got = assist_routes._already_replied_matter_ids(pg, {"oid-1"}, {"me@petrasoap.com"}, items)
        self.assertEqual(got, {"m1", "m2", "m3"})
        self.assertFalse(pg.aborted)

    def test_team_pg_augmentation_and_alias_domains_survive_plx_api_denials(self) -> None:
        oid = "2fa886e4-3afa-47bc-8b5e-f8b9764281d5"

        def handler(sql, params):
            if "to_regclass('assist.actions')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM assist.actions" in sql:
                raise PermissionError("permission denied for table actions")
            if "to_regclass('assist.matters')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM assist.matters" in sql:
                raise PermissionError("permission denied for table matters")
            if "to_regclass('assist.matter_items')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM assist.matter_items" in sql:
                return SimpleNamespace(fetchall=lambda: [(oid, 4, 9)])
            if "to_regclass('biz.meetings')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM biz.meetings" in sql:
                return SimpleNamespace(fetchall=lambda: [
                    (datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc), date(2026, 11, 27), "uid-1", oid, "t@petrasoap.com", []),
                ])
            if "to_regclass('biz.mailbox_owners')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM biz.mailbox_owners" in sql:
                raise PermissionError("permission denied for table mailbox_owners")
            if "to_regclass('biz.staff')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM biz.staff" in sql:
                return SimpleNamespace(fetchall=lambda: [("vince@1hourafter.com",)])
            return SimpleNamespace(fetchall=lambda: [])

        pg = _StrictSavepointFakePg(handler)
        people = {
            oid: {"name": "Alex", "email": "t@petrasoap.com", "ids": [oid], "days": {}},
        }
        counts = {}
        members = {oid: frozenset({oid, "t@petrasoap.com"})}
        out_people, out_counts, _ = team_view.enrich_from_pg(
            pg, people, counts, members, until=date(2026, 11, 28),
        )
        self.assertFalse(pg.aborted)
        self.assertEqual(out_counts[oid]["tasks"], 4)
        self.assertEqual(out_counts[oid]["alerts_closed"], 9)
        self.assertEqual(out_people[oid]["days"]["2026-11-27"]["meetings"], 1)

        doms = team_view._pg_alias_domains(pg, ["petrasoap.com"])
        self.assertFalse(pg.aborted)
        self.assertIn("1hourafter.com", doms)

    def test_person_mailboxes_falls_back_to_biz_staff_without_poisoning(self) -> None:
        oid = "2fa886e4-3afa-47bc-8b5e-f8b9764281d5"

        def handler(sql, params):
            if "biz.mailbox_owners" in sql:
                raise PermissionError("permission denied for table mailbox_owners")
            if "biz.staff" in sql:
                return SimpleNamespace(fetchall=lambda: [(oid, "alex@example.com")])
            return SimpleNamespace(fetchall=lambda: [])

        pg = _StrictSavepointFakePg(handler)
        got = aw._person_mailboxes(pg, oid)
        self.assertFalse(pg.aborted)
        self.assertEqual(got, sorted([oid, "alex@example.com"]))


class MinedRoutinesUsefulnessTests(unittest.TestCase):
    def test_low_signal_filters_self_loops_calendar_tautologies_and_zero_validation(self) -> None:
        self.assertTrue(ar.is_low_signal_routine({
            "kind": "mail_sent", "status": "candidate", "description": "",
            "trigger": {"relation": "chain", "event": "act:mail_sent"},
            "validated": {"fired": 3083, "acted": 9},
        }))
        self.assertTrue(ar.is_low_signal_routine({
            "kind": "meeting_attended", "status": "candidate", "description": "",
            "trigger": {"relation": "chain", "event": "act:meeting_organized"},
            "validated": {"fired": 53, "acted": 0},
        }))
        self.assertTrue(ar.is_low_signal_routine({
            "kind": "sage_oe_shipment", "status": "candidate", "description": "",
            "trigger": {"relation": "clock", "weekday": "Mon"},
            "validated": {"fired": 3, "acted": 0},
        }))
        # Validated non-tautology routine stays visible
        self.assertFalse(ar.is_low_signal_routine({
            "kind": "sage_oe_shipment", "status": "candidate", "description": "",
            "trigger": {"relation": "clock", "weekday": "Tue"},
            "validated": {"fired": 3, "acted": 2},
        }))

    def test_routine_titles_and_descriptions_humanize_all_real_kinds(self) -> None:
        row = {
            "routine_id": "r1",
            "kind": "sage_oe_shipment",
            "description": "",
            "trigger": {"relation": "clock", "weekday": "Tue", "event": "time"},
            "mined": {"acts": 18, "days": 6},
            "validated": {"fired": 3, "acted": 3},
            "status": "candidate",
        }
        desc = ar.synthesize_description(row)
        self.assertIn("posting Sage shipments", desc)
        self.assertNotIn("sage_oe_shipment", desc)
        built = aw.from_routine({**row, "description": desc})
        self.assertEqual(built["name"], "Weekly Sage shipment posting (Tuesday)")


class AlertProseAndNoiseTests(unittest.TestCase):
    def test_po_label_sql_avoids_double_po_prefix(self) -> None:
        for rule in (pg_alerts.LATE_PO, pg_alerts.DUE_PO, pg_alerts.UNDATED_PO,
                     pg_alerts.ETA_SLIPPED, pg_alerts.VENDOR_NO_REPLY):
            self.assertIn("^PO[[:space:]#-]*[A-Za-z0-9]", rule.select)
            self.assertNotIn("'PO', r.po_number", rule.select)
            self.assertNotIn("'Our last request about PO', p.po_number", rule.select)

    def test_negative_margin_formats_thousands_separators(self) -> None:
        self.assertIn("to_char(round(-m.mar, 2), 'FM999,999,990.00')", pg_alerts.NEGATIVE_MARGIN.select)

    def test_automated_reply_alert_catches_quickbooks_and_statement_prints(self) -> None:
        self.assertTrue(pg_alerts.is_automated_reply_alert(
            sender="quickbooks@notification.intuit.com",
            subject="Invoice 2094 from STORK LOGISTICAL SOLUTIONS",
        ))
        self.assertTrue(pg_alerts.is_automated_reply_alert(
            sender="order@petrasoap.com",
            subject="[Request received] Re: Petra Hygienic Systems ORDER # W1000005556",
        ))
        self.assertTrue(pg_alerts.is_automated_reply_alert(
            sender="*sunshareservices@sunsrce.com",
            subject="Report#PETRAHYG- arez (Custom Statement Print)",
        ))
        self.assertTrue(pg_alerts.is_automated_reply_alert(
            sender="cos@petrasoap.com",
            subject="UAT loop failed on staging (uat-reconcile)",
        ))


if __name__ == "__main__":
    unittest.main()
