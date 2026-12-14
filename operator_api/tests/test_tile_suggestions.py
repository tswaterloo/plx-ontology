"""Insights suggestions made by a model from what the person does (``operator_api.tile_suggestions``):
made once per person in the background, kept, refreshed rarely, from the person's own reading only,
never on a request. Evidence: isolated-fixture (an injected model; no process is spawned)."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from operator_api import tile_suggestions as ts
from operator_api import tiles
from operator_api.tests.test_tiles import A, B, REV, Harness

DAY = 86400.0


class Made(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.chats = {A: ["Which POs are late for Acme?"], B: ["Secret of B: payroll"]}
        self.did = {A: [{"kind": "record", "verb": "opened", "title": "Quote 4411"}]}
        wl = self.h.backend.work_log
        wl.chats = lambda key, limit=100: [{"title": t} for t in self.chats.get(key, [])]
        wl.events = lambda reader, limit=50: (self.did.get(reader, []), len(self.did.get(reader, [])))
        self.h.backend.notebook_store = None
        self.prompts: list[str] = []
        self.reply = json.dumps({"questions": [
            {"question": "Which Acme purchase orders are late?", "why": "you asked about Acme POs"},
            {"question": "What changed on quote 4411?", "why": "you opened it"}]})

        def model(prompt):
            self.prompts.append(prompt)
            return self.reply
        self.model = model
        patch = mock.patch("operator_api.notebook.about_person",
                           lambda backend, who, oid: {"notes": [], "questions": []})
        patch.start()
        self.addCleanup(patch.stop)

    def readers(self, *keys):
        return {k[-8:]: self.h.who(k) for k in keys}

    def run_once(self, *keys, now=1000.0):
        return ts.refresh_due(self.h.backend, self.readers(*keys), self.model, now=now)

    def board(self, key):
        # a made suggestion is offered as a question (kind default, owner 12-09), apart from
        # the catalogue's questions
        catalogue = {tiles.default_id(q["id"]) for q in tiles.catalogue()["questions"]}
        return [t for t in tiles.board(self.h.backend, self.h.who(key))["tiles"]
                if t["kind"] == "default" and t["id"] not in catalogue]

    def test_made_from_the_persons_own_reading_kept_and_shown_without_a_model_call_on_view(self):
        self.assertEqual(self.board(A), [])
        self.run_once(A)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual([t["question"] for t in self.board(A)],
                         ["Which Acme purchase orders are late?", "What changed on quote 4411?"])
        self.assertEqual(len(self.prompts), 1, "viewing the board makes no model call")
        sent = self.prompts[0]
        self.assertIn("Which POs are late for Acme?", sent)
        self.assertIn("Quote 4411", sent)
        self.assertNotIn("payroll", sent)
        self.assertEqual(self.board(B), [], "B's board holds nothing made for A")

    def test_made_once_refreshed_only_after_the_refresh_days(self):
        self.run_once(A)
        self.run_once(A, now=1000.0 + 13 * DAY)
        self.assertEqual(len(self.prompts), 1)
        self.run_once(A, now=1000.0 + 15 * DAY)
        self.assertEqual(len(self.prompts), 2)

    def test_a_failed_attempt_is_said_keeps_the_held_set_and_waits_before_trying_again(self):
        self.reply = "not json"
        out = self.run_once(A)
        self.assertEqual(out["failed"], 1)
        held = ts.TileStore(self.h.backend.data_dir).suggestions(A)
        self.assertIsNone(held["made_at"])
        self.assertTrue(held["note"])
        self.run_once(A, now=1000.0 + 3600)
        self.assertEqual(len(self.prompts), 1)
        self.reply = json.dumps({"questions": [{"question": "Q one?", "why": None}]})
        self.run_once(A, now=1000.0 + 7 * 3600)
        self.assertEqual([t["question"] for t in self.board(A)], ["Q one?"])
        self.reply = "garbage"
        self.run_once(A, now=1000.0 + 20 * DAY)   # a failed refresh keeps the set held
        self.assertEqual([t["question"] for t in self.board(A)], ["Q one?"])

    def test_nobody_with_nothing_to_read_reaches_the_model(self):
        self.chats[A], self.did[A] = [], []
        self.h.store.remove(A, REV)   # the harness's own tile is something of A's to read
        out = self.run_once(A)
        self.assertEqual(out["nothing_to_read"], 1)
        self.assertEqual(self.prompts, [])

    def test_viewing_as_and_unknown_replies_fail_closed(self):
        viewer = self.h.who(A, view_as=True)
        ts.refresh_due(self.h.backend, {"a": viewer}, self.model, now=1.0)
        self.assertEqual(self.prompts, [])
        self.assertEqual(tiles.suggested(self.h.backend, viewer), ([], None))
        for bad in ('{"questions": "x"}', '{"questions": [1, {"question": ""}]}', "", None):
            self.assertEqual(ts.parse(bad, set()), [])

    def test_one_person_per_pass_and_each_person_gets_their_turn(self):
        self.run_once(A, B)
        self.assertEqual(len(self.prompts), 1)
        self.run_once(A, B, now=1001.0)
        self.assertEqual(len(self.prompts), 2)
        self.run_once(A, B, now=1002.0)
        self.assertEqual(len(self.prompts), 2)

    def test_the_prompt_says_what_it_left_out_and_a_made_question_is_not_a_taken_one(self):
        self.did[A] = [{"kind": "record", "verb": "opened", "title": f"R{i}"} for i in range(50)]
        ctx = ts.context(self.h.backend, self.h.who(A), ts.TileStore(self.h.backend.data_dir))
        self.assertEqual(len(ctx["recent_work"]), ts.DID)
        self.assertEqual(ctx["left_out_of_this_list"]["did"], 20)
        self.assertEqual(ts.parse(self.reply, {"which acme purchase orders are late?"}),
                         [{"question": "What changed on quote 4411?", "why": "you opened it"}])


if __name__ == "__main__":
    unittest.main()
