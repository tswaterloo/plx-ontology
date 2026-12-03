"""Needs you, arranged by what the person actually does (owner 12-02): the visible list holds what
to act on now, ranked by the learned share of asks the person acts on; waits surface only when a
nudge is due (step: chase); quiet, answered-on or handled items fold into "Older, maybe done";
recurring Planner series and app/bulk notices fold into "Recurring and notices"; nothing is
dropped. The step of a direct ask is reply / decide / do, never the plan's "forward". A merged
promise never becomes a matter's basis. Evidence: isolated-fixture (synthetic profiles and facts)."""
from __future__ import annotations

import contextlib
import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import needs_rank as nr
from operating.assist_waits import _build_conv_enrichment

NOW = dt.datetime(2026, 12, 2, 15, 0, tzinfo=dt.timezone.utc)
DAY = dt.timedelta(days=1)


def prof(**kw) -> nr.Profile:
    p = nr.Profile(person="p1", asks=100, acted=50, horizon=5 * DAY, horizon_basis="own", manager="boss")
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def fact(mid="m1", *, kind="conversation", age=1.0, touched=None, due=None, asker="staff:x", cls="colleague",
         act_class="reply", next_act="reply", plan_status="none", plan_why="", title="An ask", asks=1,
         after=None, notice=False, records=0) -> nr.Fact:
    basis = NOW - age * DAY
    a_at, a_asks, a_sender, a_summary = after if after else (None, None, "", "")
    return nr.Fact(matter_id=mid, kind=kind, basis_at=basis, touched_at=touched or basis, next_act=next_act,
                   plan_status=plan_status, plan_why=plan_why, title=title, due_at=due, asker=asker,
                   asker_class=cls, act_class=act_class, records=records, asks=asks, after_at=a_at,
                   after_asks=a_asks, after_sender=a_sender, after_summary=a_summary, after_actor="",
                   notice=notice)


class PlaceTest(unittest.TestCase):
    def test_every_matter_lands_in_exactly_one_group_and_none_is_lost(self):
        p = prof()
        series = {nr.series_key("Conductivity calibration - 06-08-2026"): 7}
        cases = {
            "now": fact("a", age=1),
            "older_quiet": fact("b", age=30),
            "older_handled": fact("c", age=1, plan_status="planned", next_act="nothing",
                                  plan_why="Later messages show it was sent. Nothing left."),
            "older_thread": fact("d", age=2, after=(NOW - DAY, False, "x2", "Becky thanks the team for the HS code.")),
            "recurring": fact("e", kind="task", title="Conductivity calibration - 06-15-2026", age=100),
            "notice": fact("f", age=0.5, notice=True),
            "waiting": fact("g", kind="wait", age=3, due=NOW - DAY),
            "later_wait": fact("h", kind="wait", age=1, due=NOW + 2 * DAY),
            "later_task": fact("i", kind="task", title="Pipette calibration", age=300, due=NOW + 300 * DAY),
            "older_wait": fact("j", kind="wait", age=90, due=NOW - 80 * DAY),
        }
        got = {k: nr.place(f, p, series, NOW) for k, f in cases.items()}
        want = {"now": "now", "older_quiet": "older", "older_handled": "older", "older_thread": "older",
                "recurring": "recurring", "notice": "recurring", "waiting": "waiting", "later_wait": "later",
                "later_task": "later", "older_wait": "older"}
        self.assertEqual({k: v.group for k, v in got.items()}, want)
        # each fold says why, in words the person reads, and never carries sealed text (the plan's
        # why, a message summary): the reasons are stored for the API (assist.matter_places)
        self.assertTrue(got["older_handled"].reasons[0].startswith("looks handled"))
        self.assertTrue(got["older_thread"].reasons[0].startswith("the thread went on without asking you"))
        for p in got.values():
            self.assertFalse(any("Later messages show" in r or "Becky" in r for r in p.reasons), p.reasons)
        self.assertIn("you act on asks within 5 days", got["older_quiet"].reasons[0])
        self.assertEqual((got["waiting"].step, got["waiting"].reasons), ("chase", ["a nudge is due"]))

    def test_the_horizon_is_the_persons_own_so_the_same_age_folds_for_one_and_not_the_other(self):
        f = fact(age=4)
        self.assertEqual(nr.place(f, prof(horizon=5 * DAY), {}, NOW).group, "now")
        self.assertEqual(nr.place(f, prof(horizon=2.7 * DAY), {}, NOW).group, "older")
        # movement on the thread (a later message, an act) keeps it current
        self.assertEqual(nr.place(fact(age=30, touched=NOW - DAY), prof(horizon=2 * DAY), {}, NOW).group, "now")
        # a stated due date still ahead keeps it current however old the ask is
        self.assertEqual(nr.place(fact(age=30, due=NOW + DAY), prof(horizon=2 * DAY), {}, NOW).group, "now")

    def test_rank_follows_what_the_person_acts_on_and_chasers(self):
        p = prof(by_asker={"staff:always": (20, 19), "staff:never": (20, 0)})
        always = nr.place(fact(asker="staff:always"), p, {}, NOW)
        never = nr.place(fact(asker="staff:never"), p, {}, NOW)
        self.assertGreater(always.score, never.score)
        self.assertIn("you replied to 19 of 20 of their asks", always.reasons)
        chased = nr.place(fact(asker="staff:never", asks=3), p, {}, NOW)
        self.assertGreater(chased.score, never.score)
        self.assertIn("asked 3 times since you last wrote", chased.reasons)
        # an unknown asker takes their kind's share: a manager the person always answers ranks up
        q = prof(by_class={"manager": (10, 10), "outside": (10, 1)})
        self.assertGreater(nr.place(fact(asker="staff:new", cls="manager"), q, {}, NOW).score,
                           nr.place(fact(asker="name:new", cls="outside"), q, {}, NOW).score)

    def test_a_task_seen_once_is_not_a_series(self):
        self.assertEqual(nr.place(fact(kind="task", title="Annual product review - 08-05-2026"),
                                  prof(), {nr.series_key("Annual product review - 08-05-2026"): 1}, NOW).group, "now")
        self.assertEqual(nr.series_key("Monthly 3M swabs - 06-27-2026"), nr.series_key("Monthly 3M swabs - 07-27-2026"))

    def test_no_horizon_on_record_folds_nothing_by_age(self):
        self.assertEqual(nr.place(fact(age=400), prof(horizon=None, horizon_basis="none"), {}, NOW).group, "now")


class StoredTest(unittest.TestCase):
    def test_the_migration_is_the_ddl_and_the_api_may_read_only_the_results(self):
        from operating.pg.migrate import MIGRATIONS_DIR
        text = (MIGRATIONS_DIR / "0101_assist_matter_places.sql").read_text(encoding="utf-8")
        self.assertTrue(all(stmt in text for stmt in nr.places_ddl()))
        self.assertIn("GRANT SELECT ON assist.matter_places, assist.person_profiles TO plx_api", text)
        self.assertNotRegex(text, r"GRANT[^;]*assist\.(?:readings|actions|matters)\b")


class StepTest(unittest.TestCase):
    def test_a_direct_ask_is_reply_decide_or_do_never_the_plans_forward(self):
        self.assertEqual(nr.step_of("conversation", "reply", "forward"), "reply")
        self.assertEqual(nr.step_of("conversation", "decide", "forward"), "decide")
        self.assertEqual(nr.step_of("conversation", "do", "ask_person"), "do")
        # records named in the message do not make an investigation an entry (12-02 judge)
        self.assertEqual(nr.step_of("conversation", "do", "system_write", records=2), "do")
        self.assertEqual(nr.step_of("conversation", "system_entry", "reply"), "enter")
        # the reading itself says the act is forwarding: forward stands
        self.assertEqual(nr.step_of("conversation", "forward", "forward"), "forward")
        # no reading class: the matter's typed act, "nothing" never a step
        self.assertEqual(nr.step_of("conversation", "", "attach"), "send")
        self.assertEqual(nr.step_of("conversation", "", "nothing"), "do")
        # a wait is chased; a promise or an assigned Planner task is done, never "Decide"
        self.assertEqual((nr.step_of("wait", "reply", "reply"), nr.step_of("promise", "", "reply"),
                          nr.step_of("task", "", "ask_person"), nr.step_of("task", "", "system_write")),
                         ("chase", "do", "do", "do"))
        self.assertTrue(set(nr._FROM_READING.values()) | set(nr._FROM_NEXT_ACT.values()) <= set(nr.STEP_WORDS))
        self.assertNotIn("Do it", nr.STEP_WORDS.values())

    def test_concrete_step_label_replaces_vague_do_it_with_verb_plus_object(self):
        self.assertEqual(nr.concrete_step_label("reply", person="Julie"), "Reply to Julie")
        self.assertEqual(nr.concrete_step_label("do", next_act="reply", person="Cora"), "Reply to Cora")
        self.assertEqual(nr.concrete_step_label("do", title="Approve pricing change", line="Please approve"), "Approve pricing")
        self.assertEqual(nr.concrete_step_label("send", title="Send COA to customer"), "Send COA")
        self.assertEqual(nr.concrete_step_label("write", person="Bushbalm"), "Follow up with Bushbalm")
        self.assertEqual(nr.concrete_step_label("do", person="Vince", line="Confirm cover dates"), "Confirm with Vince")
        self.assertEqual(nr.concrete_step_label("do", object_type="PurchaseOrder", line="Check late arrival"), "Review PO")
        self.assertEqual(nr.concrete_step_label("enter", object_type="SalesOrder"), "Update order")
        self.assertEqual(nr.concrete_step_label("do", kind="task", title="Misc item"), "Complete task")
        for step in nr.STEP_WORDS:
            self.assertNotEqual(nr.concrete_step_label(step), "Do it")


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class ProfileTest(unittest.TestCase):
    def setUp(self):
        nr._cached_for_tests()

    def pg(self, asks, everyone=86400.0 * 3):
        def execute(sql, params=None):
            if sql == nr._MANAGER_SQL:
                return Rows([("Boss",)])
            if sql == nr._ASKS_SQL:
                return Rows(asks)
            if sql == nr._EVERYONE_SQL:
                return Rows([(everyone,)])
            raise AssertionError(sql)
        return SimpleNamespace(execute=execute)

    def test_horizon_and_shares_are_learned_from_the_persons_own_acts(self):
        hour = 3600.0
        asks = [("boss", None, None, None, hour * (i + 1)) for i in range(20)] + \
               [(None, "7", "acme", "customer", None) for _ in range(10)]
        p = nr.profile(self.pg(asks), "P1")
        self.assertEqual((p.asks, p.acted, p.horizon_basis), (30, 20, "own"))
        self.assertAlmostEqual(p.horizon.total_seconds() / hour, 18.1, places=1)   # the 90th of 1..20 hours
        self.assertEqual(p.by_class["manager"], (20, 20))
        self.assertEqual(p.by_asker["party:7"], (10, 0))
        share, n, k = p.share("party:7", "customer")
        self.assertLess(share, 0.1)
        self.assertEqual((n, k), (10, 0))

    def test_too_few_acts_of_their_own_take_everyones_horizon_and_say_so(self):
        p = nr.profile(self.pg([("x", None, None, None, 60.0)]), "P2")
        self.assertEqual((p.horizon_basis, p.horizon), ("everyone", dt.timedelta(days=3)))
        self.assertIn("(as most people here do)", nr.place(fact(age=9), p, {}, NOW).reasons[0])


class PromiseMergeTest(unittest.TestCase):
    def test_a_merged_promise_never_becomes_the_matters_basis(self):
        conv = {"matter_id": "m", "sources": {"readings": [["emails", "ask1"], ["emails", "ask2"]]},
                "due_at": None, "next_act": "reply", "counterpart": "", "counterpart_party": None, "detail": ""}
        got = _build_conv_enrichment(conv, promise_text="I will send it", promise_reading=("emails", "mine"),
                                     due_at=None, has_explicit_due=False, next_act="reply", counterpart="",
                                     counterpart_party=None)
        self.assertEqual(got["sources"]["readings"][-1], ["emails", "ask2"])
        self.assertIn(["emails", "mine"], got["sources"]["readings"])


if __name__ == "__main__":
    unittest.main()
