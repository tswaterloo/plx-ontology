"""One person's bad model reply does not fail the nightly people map. A reply with no JSON
object is asked for once more; a person who still fails keeps their notes and read-through
mark and is named in the summary; the run fails only when most of the people asked fail.
Evidence label: injected-transport (fake model spawn, fake store, made-up people)."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from operating import people_evidence as pe
from operator_api import people_map as pm


def reply(text):
    return json.dumps({"result": text, "total_cost_usd": 0.01})


class RetryTests(unittest.TestCase):
    def call(self, answers):
        seen = []

        def spawn(argv, env, timeout, prompt):
            seen.append(prompt)
            return answers[len(seen) - 1]
        with mock.patch("operating.agent_environment.agent_environment", lambda e: {}):
            return pm.ClaudeCall("m", spawn=spawn)("p"), seen

    def test_retried_once_then_answers(self):
        (parsed, _), seen = self.call([reply("sorry, no"), reply('{"notes": []}')])
        self.assertEqual(parsed, {"notes": []})
        self.assertEqual(len(seen), 2)

    def test_second_failure_raises_after_exactly_two_asks(self):
        seen = []

        def spawn(argv, env, timeout, prompt):
            seen.append(1)
            return reply("still prose")
        with mock.patch("operating.agent_environment.agent_environment", lambda e: {}):
            with self.assertRaises(pm.ModelFailed):
                pm.ClaudeCall("m", spawn=spawn)("p")
        self.assertEqual(len(seen), 2)

    def test_other_failures_are_not_asked_again(self):
        seen = []

        def spawn(argv, env, timeout, prompt):
            seen.append(1)
            raise RuntimeError("down")
        with mock.patch("operating.agent_environment.agent_environment", lambda e: {}):
            with self.assertRaises(pm.ModelFailed):
                pm.ClaudeCall("m", spawn=spawn)("p")
        self.assertEqual(len(seen), 1)


class RunRuleTests(unittest.TestCase):
    def test_share_rule(self):
        self.assertFalse(pm.run_failed({"asked": 65, "failed": 1}))
        self.assertFalse(pm.run_failed({"asked": 1, "failed": 1}))     # exactly half
        self.assertTrue(pm.run_failed({"asked": 1, "failed": 2}))
        self.assertFalse(pm.run_failed({"asked": 0, "failed": 0}))
        self.assertTrue(pm.run_failed({"asked": 0, "failed": 1}))      # everyone failed

    def study(self, n, bad):
        people = [pe.Person(oid=f"o{i}", name=f"P{i}", email=f"p{i}@x.test") for i in range(n)]
        marks = {}

        class Store:
            def person(self, oid): return {"read_through": None}
            def keep_person(self, oid, **kw):
                if "read_through" in kw:
                    marks[oid] = kw["read_through"]
            def about(self, oid): return []
            def fade_stale(self, oid, before): return []

        def evidence(conn, group, **kw):
            return {p.oid: mock.Mock(total=lambda: 3, withheld={}, read_at="2026-12-17",
                                     since="2026-09-01") for p in group}

        def model(prompt):
            if f'"P{bad}"' in prompt:
                raise pm.ModelFailed("the model's reply held no JSON object")
            return {}, {"cost_usd": 0.0}
        with mock.patch.object(pm.pe, "gather", evidence), \
             mock.patch.object(pm, "with_aliases", lambda s, p: {}), \
             mock.patch.object(pm, "prompt_for",
                               lambda ev, notes, since, chars: (f'"{ev.person_name}"', {})), \
             mock.patch.object(pm, "apply", lambda *a, **k: {}):
            # give each fake evidence its person's name for the prompt
            real = evidence

            def named(conn, group, **kw):
                out = real(conn, group, **kw)
                for p in group:
                    out[p.oid].person_name = p.name
                return out
            with mock.patch.object(pm.pe, "gather", named):
                return pm.study(Store(), None, people, model=model, guard=None), marks

    def test_one_failure_is_reported_and_does_not_fail_the_run(self):
        for n in (1, 10, 60):
            ran, marks = self.study(n, bad=0 if n > 1 else 99)
            self.assertEqual(len(ran["by_person"]), n)
            if n > 1:
                self.assertEqual([f["person"] for f in ran["failed_people"]], ["o0"])
                self.assertNotIn("o0", marks)          # keeps its previous read-through mark
                self.assertEqual(ran["asked"], n - 1)
                self.assertFalse(pm.run_failed(ran))


if __name__ == "__main__":
    unittest.main()
