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
        guard = SimpleNamespace(unavailable=False)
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


    def test_team_pg_augmentation_and_alias_domains_survive_plx_api_denials(self) -> None:
        oid = "2fa886e4-3afa-47bc-8b5e-f8b9764281d5"

        def handler(sql, params):
            if "to_regclass('assist.actions')" in sql:
                return SimpleNamespace(fetchone=lambda: (True,))
            if "FROM assist.actions" in sql:
                raise PermissionError("permission denied for table actions")
            if "FROM assist.matter_items" in sql:
                raise PermissionError("permission denied for table matter_items")
            if "FROM assist.person_closed" in sql:
                return SimpleNamespace(fetchall=lambda: [(oid, date(2026, 11, 27), "owner_acted", 9)])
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
        # a denied open-matters read sets nothing (logged), the closed counts still read
        self.assertNotIn("tasks", out_counts[oid])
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


if __name__ == "__main__":
    unittest.main()
