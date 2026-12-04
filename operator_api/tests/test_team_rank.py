"""Team standing (owner 12-02): people rank by work closed and handled and by need, inside their
own role, never by message volume, and each row says why.

SYNTHETIC people. Evidence: ``isolated-fixture``; on the live Team view (12-02) the closed and
waiting figures of 5 people matched the alert inbox exactly."""
from __future__ import annotations

import unittest

from operator_api import models as m
from operator_api.team_rank import standings


def person(key, name, role, **kw):
    return m.TeamPerson(key=key, name=name, roles=[role] if role else [], **kw)


class Standing(unittest.TestCase):
    def test_volume_of_talk_never_ranks_and_roles_are_compared_apart(self):
        people = [
            person("a", "Talker", "Quality", d28={"mail_sent": 900, "teams": 900, "meetings": 50}),
            person("b", "Closer", "Quality", alerts_closed=20, replies_28=30,
                   d28={"mail_sent": 5, "portal": 40, "sharepoint": 10}),
            person("c", "Desk", "Customer service", alerts_closed=1, d28={"mail_sent": 3000}),
            person("d", "Desk 2", "Customer service", alerts_closed=50, d28={"sage": 200}),
        ]
        st = standings(people)
        self.assertEqual((st["b"].output_rank, st["a"].output_rank), (1, 2))
        self.assertEqual((st["d"].output_rank, st["c"].output_rank), (1, 2))
        self.assertEqual(st["a"].of, 2)
        self.assertEqual(st["b"].handled, 50)        # portal + sharepoint; mail never
        self.assertEqual(st["a"].handled, 0)
        self.assertIn("closed 20 asks", st["b"].why.lower())
        self.assertIn("1 of 2", st["b"].why)
        self.assertNotIn("900", st["a"].why)

    def test_need_is_load_and_slowness_and_unknown_is_never_fast(self):
        people = [
            person("a", "Swamped", "Purchasing", awaiting_reply=20, tasks=3, reply_minutes_28=600),
            person("b", "Clear", "Purchasing", awaiting_reply=1, reply_minutes_28=20),
            person("c", "Silent", "Purchasing", awaiting_reply=1),
        ]
        st = standings(people)
        self.assertEqual(st["a"].need_rank, 1)
        self.assertEqual(st["a"].waiting, 23)
        self.assertIn("median reply 10.0 h", st["a"].why)
        self.assertIn("no reply on record", st["c"].why)
        self.assertLess(st["b"].need_rank, 4)

    def test_one_person_in_a_role_is_compared_with_everyone_and_says_so(self):
        people = [person("a", "Solo", "R&D", alerts_closed=3), person("b", "Other", "Quality"),
                  person("c", "Third", "Quality", alerts_closed=9)]
        st = standings(people)
        self.assertEqual(st["a"].of, 3)
        self.assertIn("everyone (only one in this role)", st["a"].compared_with)
        self.assertEqual(st["b"].of, 2)

    def test_no_contradicting_copy_or_dead_zero_handled_when_system_work_untracked(self):
        people = [
            person("a", "Leader", "Quality", alerts_closed=52, replies_28=88,
                   awaiting_reply=120, tasks=15, reply_minutes_28=72, d28={"mail_sent": 40}),
            person("b", "Peer", "Quality", alerts_closed=10, replies_28=15,
                   awaiting_reply=5, reply_minutes_28=40, d28={"mail_sent": 20}),
        ]
        st = standings(people)
        self.assertNotIn("every one on record", st["a"].why.lower())
        self.assertNotIn("handled 0 records", st["a"].why.lower())
        self.assertIn("not measured yet", st["a"].why.lower())
        self.assertIn("135 currently waiting", st["a"].why.lower())
        self.assertEqual(st["a"].output_rank, 1)

    def test_role_of_falls_back_to_job_title_title_or_department(self):
        from types import SimpleNamespace
        from operator_api.team_rank import role_of
        self.assertEqual(role_of(SimpleNamespace(roles=[], team=None, job_title="Buyer")), "Buyer")
        self.assertEqual(role_of(SimpleNamespace(roles=[], team=None, title="Scheduler")), "Scheduler")
        self.assertEqual(role_of(SimpleNamespace(roles=[], team=None, department="Operations")), "Operations")
        self.assertEqual(role_of(SimpleNamespace(roles=[], team=None)), "No role")

    def test_unassigned_prose_never_prints_no_role_and_7d_window_uses_7d_figures(self):
        people = [
            person(
                "a",
                "Pat Unassigned",
                None,
                alerts_closed=18,
                alerts_closed_7=4,
                replies_28=25,
                replies_7=6,
                reply_minutes_28=180,
                reply_minutes_7=45,
                d7={"portal": 5},
                d28={"portal": 22},
                awaiting_reply=3,
            ),
            person(
                "b",
                "Sam Unassigned",
                None,
                alerts_closed=2,
                alerts_closed_7=9,
                replies_28=4,
                replies_7=12,
                reply_minutes_28=30,
                reply_minutes_7=120,
                d7={"portal": 14},
                d28={"portal": 15},
                awaiting_reply=1,
            ),
        ]
        st28 = standings(people, days=28)
        st7 = standings(people, days=7)

        # Unassigned staff never print "No role" in prose or compared_with
        self.assertEqual(st28["a"].compared_with, "Unassigned")
        self.assertEqual(st28["a"].role, "Unassigned")
        self.assertNotIn("No role", st28["a"].why)
        self.assertIn("among unassigned staff", st28["a"].why)
        self.assertIn("in 28 days", st28["a"].why)

        # 7-day standing uses 7d figures, 7d ranks, and "in 7 days" prose
        self.assertEqual(st7["b"].output_rank, 1)
        self.assertEqual(st7["a"].output_rank, 2)
        self.assertEqual(st7["b"].closed, 9)
        self.assertEqual(st7["b"].replies, 12)
        self.assertEqual(st7["b"].handled, 14)
        self.assertIn("in 7 days", st7["b"].why)
        self.assertNotIn("in 28 days", st7["b"].why)
        self.assertIn("median reply 45 min", st7["a"].why)
        self.assertIn("among unassigned staff", st7["b"].why)
        self.assertNotIn("No role", st7["b"].why)


if __name__ == "__main__":
    unittest.main()
