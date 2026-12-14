"""Promises and waits (``operating.assist_waits``) on Postgres: a sent message whose reading holds
a ``waiting_on`` or a ``promise`` opens a matter for the sender; with no date stated the matter is
due after THEIR measured lag (no fixed number of days), a person with no history is asked at
once; a wait is out of the list until due; a wait or a promise closes only when the settle judge
reads a later message as settling it (``assist_settle``), never by age or a shared title; a moved
basis opens it again.
Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import unittest

from operating import assist_matters as am
from operating.crypto import app_seal
from operating.tests import test_assist_matters as base

NOW, ANN, BOB, OUT = base.NOW, base.ANN, base.BOB, base.OUT
REAL = dt.datetime.now(dt.timezone.utc)


class Waits(unittest.TestCase):
    setUpClass = classmethod(base.Matters.setUpClass.__func__)
    setUp = base.Matters.setUp
    biz_tables = base.Matters.biz_tables
    mail = base.Matters.mail
    cycle = base.Matters.cycle

    def sent(
        self,
        thread,
        at,
        *,
        wait="",
        promise="",
        counterpart="Croda",
        due=None,
        needs_act=False,
        actor_person=None,
        actor_basis="",
        act="",
        summary="s",
        quote="q",
        from_side="",
    ):
        h = self.mail(thread, "ann@ours.example", [OUT], at=at, box=ANN)
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, read_ver, "
            "needs_act, act, act_class, summary, quote, status, sender_person, actor_person, actor_basis, "
            "waiting_on, promise, counterpart, due, from_side) VALUES ('emails', %s, %s, %s, %s, 2, %s, %s, "
            "'reply', %s, %s, 'ok', %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                h, [h], thread, at, needs_act, act, summary, quote,
                ANN, actor_person, actor_basis, wait, promise, counterpart, due, from_side,
            ),
        )
        return h

    def reply(self, thread, sender, at, box):
        return self.mail(thread, sender, ["ann@ours.example"], at=at, box=box)

    later = base.Matters.later
    settle = base.Matters.settle

    def row(self, kind):
        return self.pg.execute("SELECT state, done_reason, next_act, due_at, title, detail FROM "
                               "assist.matters WHERE kind = %s", (kind,)).fetchone()

    def listed(self, kind):
        got = am.as_items(self.pg, [ANN], shown=True, door=lambda items: {i["item_id"] for i in items},
                          all_ages=True)["items"]
        return [i for i in got if i["kind_of_matter"] == kind]

    def test_no_history_asks_the_person_at_once_instead_of_a_default(self):
        self.sent("t1", REAL - dt.timedelta(hours=2), wait="the COA from Croda")
        self.cycle()
        state, _why, act, due, title, detail = self.row("wait")
        self.assertEqual((state, act, due), ("open", "ask_person", None))
        self.assertEqual(title, "Waiting for the COA from Croda")
        self.assertIn("when should it be looked for", detail)
        self.assertEqual(len(self.listed("wait")), 1)               # shown now, not after a guess

    def test_the_due_time_is_the_persons_own_measured_lag_and_a_wait_hides_until_then(self):
        for i in range(3):                    # three earlier waits, each answered after 2 days
            t = REAL - dt.timedelta(days=30 + i * 3)
            self.sent(f"old{i}", t, wait="a quote")
            self.reply(f"old{i}", OUT, t + dt.timedelta(days=2), ANN)
        self.sent("new", REAL - dt.timedelta(hours=1), wait="the COA")
        self.cycle()
        rows = self.pg.execute("SELECT subject_key, state, due_at, next_act FROM assist.matters "
                               "WHERE kind = 'wait' AND subject_key = 'new'").fetchall()
        [(_, state, due, act)] = rows
        self.assertEqual((state, act), ("open", "new_message"))
        gap = (due - (REAL - dt.timedelta(hours=1))).total_seconds()
        self.assertAlmostEqual(gap, 2 * 86400, delta=60)             # the measured 2 days, no constant
        # (the three earlier waits stay open: an answer closes one only when the settle judge
        # reads it so, audit 12-08 F3; only the new one is looked at here)
        coa = lambda: [i["summary"] for i in self.listed("wait") if "COA" in i["summary"]]  # noqa: E731
        self.assertEqual(coa(), [])                                  # not due: out of the list
        self.pg.execute("UPDATE assist.matters SET due_at = now() - interval '1 minute' "
                        "WHERE subject_key = 'new'")                 # the day comes
        self.assertEqual(coa(), ["Waiting for the COA from Croda"])

    def test_a_stated_date_wins_and_only_a_message_read_as_settling_it_closes_a_wait_or_promise(self):
        """Audit 12-08 F3: an out-of-office reply closed a wait, a "Thanks, noted" kept a
        promise. Now the settle judge reads the later message against the wait or promise."""
        self.sent("w", REAL - dt.timedelta(days=3), wait="the COA", due=(REAL - dt.timedelta(days=1)).date())
        self.sent("p", REAL - dt.timedelta(days=3), promise="send the specs tomorrow")
        self.cycle()
        self.assertEqual(self.row("wait")[0], "open")
        self.assertEqual(self.row("promise")[0], "open")
        ooo = self.reply("w", OUT, REAL - dt.timedelta(days=2), ANN)            # their auto-reply
        noted = self.mail("p", "ann@ours.example", [OUT], at=REAL - dt.timedelta(days=2), box=ANN)
        self.later(ooo, thread="w", sender=None, at=REAL - dt.timedelta(days=2))
        self.later(noted, thread="p", sender=ANN, at=REAL - dt.timedelta(days=2))
        self.cycle()                                                          # no rule closes
        out = self.settle(set(), texts={ooo: "I am out of the office until Monday.",
                                        noted: "Thanks, noted."})
        self.assertEqual((out["due"], out["kept_open"], out["closed"]), (2, 2, 0))
        self.assertEqual((self.row("wait")[0], self.row("promise")[0]), ("open", "open"))
        coa = self.reply("w", OUT, REAL - dt.timedelta(days=1), ANN)            # they answered
        specs = self.mail("p", "ann@ours.example", [OUT], at=REAL - dt.timedelta(days=1), box=ANN)
        self.later(coa, thread="w", sender=None, at=REAL - dt.timedelta(days=1))
        self.later(specs, thread="p", sender=ANN, at=REAL - dt.timedelta(days=1))
        self.settle({coa, specs}, texts={coa: "The COA is attached.", specs: "Specs attached."})
        self.assertEqual(self.row("wait")[:2], ("done", "answered"))
        self.assertEqual(self.row("promise")[:2], ("done", "kept"))
        self.assertEqual(self.listed("wait"), [])
        note = self.pg.execute(f"SELECT verify_note FROM {app_seal.relation('assist.matters', named=True)} "
                               "WHERE kind = 'wait'").fetchone()[0]
        self.assertIn("The COA is attached.", note)                          # the reason is kept

    def test_no_wait_or_promise_is_closed_by_age_or_merged_by_its_title(self):
        """Audit 12-08 F2, F5: 30 quiet days closed a wait; two waits with one title and
        counterpart in different threads were merged."""
        old = REAL - dt.timedelta(days=60)
        self.sent("a", old, wait="a quote")
        self.sent("b", old + dt.timedelta(days=1), wait="a quote")
        self.cycle()
        am.cycle(self.pg, now=REAL + dt.timedelta(days=90), environ={})
        self.assertEqual(self.pg.execute("SELECT count(*) FROM assist.matters WHERE kind = 'wait' "
                                         "AND state = 'open'").fetchone()[0], 2)

    def test_self_wait_and_agent_messages_are_skipped_and_titles_never_double_from(self):
        from operating import assist_waits as aw
        # Title deduplication and trailing generic clause cleanup
        self.assertEqual(
            aw.build_wait_title("PO and deposit from Josh at KBM Resorts", "KBM Resorts (Josh)"),
            "Waiting for PO and deposit from Josh at KBM Resorts",
        )
        self.assertEqual(
            aw.build_wait_title("the COA, from them", "Croda"),
            "Waiting for the COA from Croda",
        )
        self.assertEqual(
            aw.build_wait_title("pricing update, from our side", ""),
            "Waiting for pricing update",
        )
        # Self-wait and agent self-notifications must never open a wait matter
        self.sent("self-w", REAL - dt.timedelta(hours=2), wait="signed quote", counterpart="Ann")
        self.sent(
            "agent-w",
            REAL - dt.timedelta(hours=2),
            wait="follow up",
            counterpart="Croda",
            summary="Agent reports sync complete",
            quote="Workbench can now run",
        )
        self.cycle()
        self.assertIsNone(self.row("wait"))

    def test_inbound_or_self_directed_asks_never_create_inverted_wait_matters(self):
        """NY1: when the reader is the one asked to confirm/reply/decide, never open a wait
        matter ('Waiting for Bushbalm') — and close any already-open inverted wait."""
        from operating import assist_waits as aw
        from operating import assist_readings as ar

        staff = {ANN: "Ann Patel", "ann@ours.example": "Ann Patel"}
        # Inbound ask / self-directed asks are inverted waits
        self.assertTrue(aw.is_inverted_wait(
            ANN, "confirmation of dates", "Bushbalm",
            needs_act=True, actor_person=ANN, promise="", from_side="us",
            staff_names=staff, mine_addrs=["ann@ours.example"],
        ))
        self.assertTrue(aw.is_inverted_wait(
            ANN, "current statement from us", "Life Time",
            needs_act=False, actor_person=None, promise="", from_side="us",
            staff_names=staff, mine_addrs=["ann@ours.example"],
        ))
        self.assertTrue(aw.is_inverted_wait(
            ANN, "Ann's decision on the report", "",
            needs_act=False, actor_person=None, promise="", from_side="us",
            staff_names=staff, mine_addrs=["ann@ours.example"],
        ))
        self.assertTrue(aw.is_inverted_wait(
            ANN, "confirmation whether we proceed this year", "Ryan Wang",
            needs_act=False, actor_person=None, promise="", from_side="us",
            staff_names=staff, mine_addrs=["ann@ours.example"],
        ))
        self.assertTrue(aw.is_inverted_wait(
            ANN, "approval of pricing", "Customer Co",
            needs_act=False, actor_person=None, promise="", from_side="customer",
            staff_names=staff, mine_addrs=["ann@ours.example"],
        ))
        # Genuine outbound wait (other party owes the reply) stays valid
        self.assertFalse(aw.is_inverted_wait(
            ANN, "clean copy for signature", "Bushbalm",
            needs_act=True, actor_person=None, promise="", from_side="us",
            staff_names=staff, mine_addrs=["ann@ours.example"],
        ))
        # Genuine third-party dependency wait alongside a promise stays valid
        self.assertFalse(aw.is_inverted_wait(
            ANN, "ETA from supplier", "Croda",
            needs_act=True, actor_person=ANN, promise="Send ETA once supplier replies",
            from_side="us", staff_names=staff, mine_addrs=["ann@ours.example"],
        ))

        # End-to-end on Postgres: inverted reading creates no wait, genuine outbound wait does
        t = REAL - dt.timedelta(hours=2)
        self.sent(
            "inv-ask",
            t,
            wait="confirmation of cover dates",
            counterpart="Bushbalm",
            needs_act=True,
            actor_person=ANN,
            actor_basis="resolved",
            act="confirm cover dates with Bushbalm",
            summary="Bushbalm asks Ann to confirm dates",
            quote="please confirm dates",
            from_side="us",
        )
        # Pre-existing open inverted wait on the same thread gets closed automatically
        am.prepare_keys(self.pg, [ANN])
        self.pg.execute(
            "WITH x(matter_id, owner_person, sources, basis_at, title, detail) AS ("
            "  VALUES ('inv-existing'::text, %s::text, '{\"readings\":[]}'::jsonb, %s::timestamptz, "
            "          'Waiting for Bushbalm'::text, 'stale'::text)"
            ") "
            "INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, sources, basis_at, "
            "title, detail, next_act, state, counterpart) "
            "SELECT x.matter_id, x.owner_person, 'wait', 'inv-ask', "
            f"{app_seal.sealed_sql('x.sources', 'assist.matters', 'sources', 'x')}, x.basis_at, "
            f"{app_seal.sealed_sql('x.title', 'assist.matters', 'title', 'x')}, "
            f"{app_seal.sealed_sql('x.detail', 'assist.matters', 'detail', 'x')}, "
            "'ask_person', 'open', 'Bushbalm' FROM x",
            (ANN, t - dt.timedelta(hours=4)),
        )
        self.sent("gen-wait", t, wait="clean QA copy", counterpart="Bushbalm")
        self.cycle()
        inv_row = self.pg.execute(
            "SELECT state, done_reason FROM assist.matters WHERE matter_id = 'inv-existing'"
        ).fetchone()
        self.assertEqual(inv_row, ("done", "inverted_direction"))
        open_waits = self.pg.execute(
            "SELECT subject_key, title FROM "
            f"{app_seal.relation('assist.matters', named=True)} "
            "WHERE kind = 'wait' AND state = 'open'"
        ).fetchall()
        self.assertEqual(open_waits, [("gen-wait", "Waiting for clean QA copy from Bushbalm")])

        # Reading parser clears waiting_on when actor_person == sender_person and no promise
        msg = {
            "view": "emails",
            "said": t,
            "subject": "FW: Confirm dates",
            "text": "Bushbalm asks Ann to confirm the cover dates.",
            "people": [
                {"label": "P1", "role": "sender", "side": "us", "name": "Ann Patel", "ident": "ann@ours.example", "persons": [ANN], "basis": "email"},
                {"label": "P2", "role": "to", "side": "customer", "name": "Julie", "ident": OUT},
            ],
        }
        reply_json = (
            '[{"n": 1, "needs_act": true, "actor": "P1", "also": [], '
            '"act": "confirm the cover dates", "act_class": "reply", "due": "", '
            '"promise": "", "waiting_on": "confirmation of cover dates", '
            '"counterpart": "Bushbalm", "records": [], "summary": "Confirm dates.", '
            '"quote": "confirm the cover dates", "answers_earlier": false, "items": []}]'
        )
        parsed = ar.parse(reply_json, [msg])[0]
        self.assertEqual(parsed["waiting_on"], "")


if __name__ == "__main__":
    unittest.main()
