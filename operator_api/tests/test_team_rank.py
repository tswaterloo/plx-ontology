"""Team standing (owner 12-08: people, not boxes): each person's own figures in words, never a
score, a rank, or a comparison inside a role, team or title group; talk is never counted as
work done.

SYNTHETIC people. Evidence: ``isolated-fixture``."""
from __future__ import annotations

import unittest

from operator_api import models as m
from operator_api.team_rank import standings


def person(key, name, role, **kw):
    return m.TeamPerson(key=key, name=name, roles=[role] if role else [], **kw)


class Standing(unittest.TestCase):
    def test_figures_only_no_rank_no_role_and_talk_is_not_work(self):
        people = [
            person("a", "Talker", "Quality", d28={"mail_sent": 900, "teams": 900, "meetings": 50}),
            person("b", "Closer", "Quality", alerts_closed=20, replies_28=30,
                   d28={"mail_sent": 5, "portal": 40, "sharepoint": 10}),
            person("c", "Desk", None, alerts_closed=1, d28={"mail_sent": 3000}),
        ]
        st = standings(people)
        self.assertEqual(set(st), {"a", "b", "c"})     # nobody left out for having no role
        self.assertEqual(st["b"].handled, 50)        # portal + sharepoint; mail never
        self.assertEqual(st["a"].handled, 0)
        self.assertIn("Closed 20 asks", st["b"].why)
        self.assertNotIn("900", st["a"].why)
        fields = set(m.TeamStanding.model_fields)
        self.assertFalse(fields & {"role", "compared_with", "of", "output_rank", "need_rank"})
        for s in st.values():
            self.assertNotRegex(s.why, r"\d+ of \d+|among|role")

    def test_waiting_and_reply_time_said_and_unknown_is_never_fast(self):
        people = [
            person("a", "Swamped", "Purchasing", awaiting_reply=20, tasks=3, reply_minutes_28=600),
            person("c", "Silent", "Purchasing", awaiting_reply=1),
        ]
        st = standings(people)
        self.assertEqual(st["a"].waiting, 23)
        self.assertIn("median reply 10.0 h", st["a"].why)
        self.assertIn("23 waiting on them now", st["a"].why)
        self.assertIn("no reply on record", st["c"].why)

    def test_untracked_system_work_is_said_never_a_dead_zero(self):
        people = [person("a", "Leader", "Quality", alerts_closed=52, replies_28=88,
                         awaiting_reply=120, tasks=15, reply_minutes_28=72,
                         d28={"mail_sent": 40})]
        st = standings(people)
        self.assertNotIn("handled 0 records", st["a"].why.lower())
        self.assertIn("not measured yet", st["a"].why.lower())
        self.assertIn("135 waiting on them now", st["a"].why)

    def test_7_day_window_uses_7_day_figures(self):
        people = [person("b", "Sam", None, alerts_closed=2, alerts_closed_7=9, replies_28=4,
                         replies_7=12, reply_minutes_7=45, d7={"portal": 14}, d28={"portal": 15})]
        st7 = standings(people, days=7)
        self.assertEqual((st7["b"].closed, st7["b"].replies, st7["b"].handled), (9, 12, 14))
        self.assertIn("in 7 days", st7["b"].why)
        self.assertIn("median reply 45 min", st7["b"].why)

    def test_cardinality_no_row_lost_or_duplicated(self):
        for n in (1, 10, 60):
            people = [person(f"k{i}", f"P{i}", None if i % 3 else "Quality", alerts_closed=i)
                      for i in range(n)]
            self.assertEqual(sorted(standings(people)), sorted(p.key for p in people))


if __name__ == "__main__":
    unittest.main()
