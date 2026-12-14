"""The work a message leaves its reader (``operating.autopilot_message_work``, registry
``message_work``): the model pass's reading makes the item, in its own words (its ``why``);
a SCRIPTED pass (``ReadingModel``) on the replay fixture's mail. Evidence: isolated-fixture."""
from __future__ import annotations

import unittest

from datetime import timedelta

from operating import autopilot as ap
from operating import autopilot_replay as rp
from operating import proactive_engine as pe
from operating.tests import test_autopilot_replay as trp
from operating.tests.autopilot_rules_model import ReadingModel as _Stub
from operating.tests.test_autopilot_replay import DAY, OURS, people

WORK = "process the BOL for today's pickup"


class MessageWork(trp.WaitingOnYou):
    BOL = "BOL attached for today's pickup, 7 pallets."
    AUTO = "Your shipment has been picked up. Track it here."
    NOTE = "Thanks, all good on our side."

    def work_items(self) -> list[dict]:
        q = self.queue_file()
        return [i for i in q.items(None) if i["autopilot"] == "message_work"]

    def test_cardinality_only_fyi_with_work_from_a_known_sender_makes_the_to_do(self):
        """Each message read once by the model; only one it read as FYI with work named makes
        the to-do, titled in the model's own words, holding the to-do and the message link;
        one read as owed a reply goes to the reply item, an automated one and an FYI with no
        work make nothing. N=1/10/60: no item lost or doubled."""
        kinds = {self.BOL: ("fyi", WORK), self.REQUEST: ("reply", ""),
                 self.AUTO: ("automated", "track the shipment"), self.NOTE: ("fyi", "")}
        texts = (self.BOL, self.REQUEST, self.AUTO, self.NOTE)
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.setUp()
                self.correspondent()
                for i in range(n):
                    self.thread(i, ask=texts[i % 4], earlier=False)
                self.store()
                model = _Stub(kinds)
                out = self.mail_run(model)
                want = (n + 3) // 4
                self.assertEqual(sorted(model.asked), sorted(texts[i % 4] for i in range(n)))
                self.assertEqual(out["prepared_by_autopilot"].get("message_work", 0), want)
                self.assertEqual(out["prepared_by_autopilot"].get("reply_prep", 0),
                                 (n + 2) // 4)
                got = self.work_items()
                self.assertEqual(len(got), want)
                self.assertEqual(len({i["event_id"] for i in got}), want)
                for item in got:
                    prepared = item["body"]["prepared"]
                    self.assertEqual(prepared["kind"], "todo")
                    self.assertEqual(prepared["todos"], [{"system": "", "record": "",
                                                          "what": WORK}])
                    self.assertTrue(prepared["summary"].startswith("Process the BOL"))
                    self.assertIn(WORK.split()[1], item["title"].lower())
                    self.assertEqual(prepared["links"][0]["label"], "Open the message")

    def test_no_model_no_item(self):
        """The item stands on the model's reading alone: with no model the same mail makes
        no to-do (nothing else decides); read FYI with work named, it does."""
        for case in ("no_model", "known"):
            with self.subTest(case=case):
                self.setUp()
                self.correspondent()
                self.thread(0, ask=self.BOL, earlier=False)
                self.store()
                out = self.mail_run(None if case == "no_model" else
                                    _Stub({self.BOL: ("fyi", WORK)}))
                self.assertEqual(out["prepared_by_autopilot"].get("message_work", 0),
                                 1 if case == "known" else 0, case)

    def mail_run(self, model):
        st = pe._Store(self.dir / "s.sqlite", threads=1)
        try:
            return rp.replay(st, people(), role=f"person:{OURS}", out=self.dir / "out",
                             since=DAY, until=DAY + timedelta(days=1), roles={},
                             config=rp.load_config(), environ={},
                             end=DAY + timedelta(days=10), probe=lambda: 64.0,
                             proposer=model)
        finally:
            st.close()


class Switch(unittest.TestCase):
    def test_the_to_dos_are_their_own_choice_off_for_everyone_until_turned_on(self):
        """A person turns message to-dos on or off on their own (``DRAFT_CHOICES``), apart
        from replies; no Draft file turns them on for anyone (owner and Vince included)."""
        import json as _json
        from operating import autopilot_write as aw, workflows as wf
        self.assertEqual(wf.of_item("message_work", {"subject": "PO 4410", "text": "x"}),
                         "message_todos")
        self.assertIn("message_todos", wf.names())
        self.assertEqual(aw.draft_choice("message_todos"), ("message_todos",))
        others = [f for cid, _l, flows in aw.DRAFT_CHOICES if cid != "message_todos"
                  for f in flows]
        self.assertNotIn("message_todos", others)
        draft = _json.loads((ap.REGISTRY_FILE.parent / "autopilot_draft.json").read_text())
        self.assertFalse(any("message_todos" in v for v in draft["people"].values()))


# only this module's tests: the fixture's own run in its module
for _name in dir(trp.WaitingOnYou):
    if _name.startswith("test") and _name not in MessageWork.__dict__:
        setattr(MessageWork, _name, None)
del _name


if __name__ == "__main__":
    unittest.main()
