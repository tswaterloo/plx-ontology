"""Learning, scoring and eval bar an item a partner took part in; serving does not (owner
rule 2026-11-21). A staff reply on a thread with a partner in To or Cc must never teach style
or memory (``learning.admit``), while the same item is served to readers. Synthetic ids."""
from __future__ import annotations

import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from integrations.people_exclusion import PeopleExclusion
from operating import learning as L
from operating import learning_signals as ls
from operating.chunking.permissions import Exclusion

PARTNER = "11111111-1111-4111-8111-111111111111"
STAFF = "22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def people() -> Exclusion:
    guard = PeopleExclusion([PARTNER])
    guard.attach_directory([(PARTNER, "partner@example-plx.com", ["partner@example-plx.com"]),
                            (STAFF, "staff@example-plx.com", ["staff@example-plx.com"])])
    return Exclusion(guard, directory={"partner@example-plx.com": PARTNER,
                                       "staff@example-plx.com": STAFF},
                     internal_domains=["example-plx.com"])


def guard() -> L.Guard:
    """The learning guard over the people exclusion, as ``Guard.from_env`` builds it."""
    return L.Guard(None, clear=people().for_tuning().identity_clear)


def signals(**event):
    item = {"item_id": "i1", "event_id": "e1", "owner": STAFF, "autopilot": "customer_request",
            "state": "done", "body": {"prepared": {}}, "created_at": "2026-12-08T10:00:00Z"}
    ev = {"sender": "buyer@outside.example", "channel": "mail", "conversation_id": "c1",
          "subject": "Order", "at": "2026-12-08T09:00:00Z", **event}
    return ls.item_signals([item], {"e1": ev}, now=NOW, thread_people={},
                           reply_of=lambda i, e: ("r1", "2026-12-08T11:00:00Z",
                                                  "Hi,\n\nThanks, shipping Friday.\n\nAna"))


class PartnerBar(unittest.TestCase):
    def test_a_staff_reply_with_a_partner_cc_is_barred_from_learning_but_served(self):
        for field in ("to", "cc", "attendees", "members"):
            with self.subTest(field=field):
                made = signals(**{field: ["partner@example-plx.com"]})
                self.assertTrue(made)
                self.assertIn("partner@example-plx.com", made[0].people)
                kept, dropped = L.admit(made, guard())
                self.assertEqual((kept, dropped["counterpart_not_cleared"]), ([], len(made)))
        clean = signals(cc=["staff@example-plx.com"])
        kept, _ = L.admit(clean, guard())
        self.assertEqual(len(kept), len(clean))

    def test_the_thread_names_a_partner_even_when_the_event_does_not(self):
        item = signals()
        made = ls.item_signals(
            [{"item_id": "i1", "event_id": "e1", "owner": STAFF, "autopilot": "x",
              "state": "done", "body": {"prepared": {}}, "created_at": "2026-12-08T10:00:00Z"}],
            {"e1": {"sender": "buyer@outside.example", "channel": "mail",
                    "conversation_id": "c1", "at": "2026-12-08T09:00:00Z"}},
            now=NOW, thread_people={"c1": ("partner@example-plx.com",)},
            reply_of=lambda i, e: ("r1", "2026-12-08T11:00:00Z", "Thanks."))
        self.assertTrue(item and made)
        kept, dropped = L.admit(made, guard())
        self.assertEqual(kept, [])

    def test_serving_clears_the_same_participant(self):
        self.assertTrue(people().participant_clear("partner@example-plx.com"))
        self.assertFalse(people().for_tuning().participant_clear("partner@example-plx.com"))

    def test_every_learning_scoring_and_eval_entry_point_builds_its_people_for_tuning(self):
        files = ("operating/learning.py", "operating/learning_signals.py",
                 "scripts/learning_replay.py", "operating/payables_score.py",
                 "operating/receivables_score.py", "operating/assist_nightly.py",
                 "scripts/measure_collection_drafts.py", "evals/assist_rescore.py")
        for name in files:
            with self.subTest(name):
                text = (ROOT / name).read_text("utf-8")
                for m in re.finditer(r"[^\n]*pe\._people\([^\n]*", text):
                    line = m.group(0)
                    self.assertTrue("for_tuning()" in line or "_tuning(" in line, (name, line))


if __name__ == "__main__":
    unittest.main()
