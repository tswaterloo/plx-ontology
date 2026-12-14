"""Meeting follow-ups from the captured calendars (``autopilot.owners_of`` rule
"organizer"). Evidence: isolated-fixture."""
from __future__ import annotations

import json
import unittest
from datetime import timedelta

from operating import autopilot as ap
from operating.tests.test_autopilot import NOW, OURS, OURS_OID, OUTSIDE, Fixture
from operating.tests.test_proactive_engine import EXCLUDED_OID

BOSS = "boss@synth-tenant.example"     # the fixture exclusion's excluded person


class OutsideOrganizer(Fixture):
    def test_a_meeting_organized_outside_is_followed_up_by_its_calendars_person(self):
        """Captured calendars 11-06..21: 19 of 20 meetings with an outside attendee were
        organized outside the company, so the organizer rule made no follow-up for them.
        Such a meeting goes to the person whose calendar holds it; one a colleague
        organized stays the colleague's (no copy for the attendee)."""
        w = self.w
        got = {}
        for who in (OUTSIDE, "colleague@" + OURS.split("@")[1]):
            meeting = w.obj("Meeting", {"mailbox": OURS_OID, "subject": "Review " + who,
                                        "organizer": json.dumps({"address": who}),
                                        "attendees": json.dumps([{"address": OUTSIDE}]),
                                        "end": ap._iso(NOW - timedelta(hours=1))})
            w.link("Meeting.with_customer", meeting, self.customer)
            got[who] = self.cycle([meeting], now=NOW)["prepared"].get("meeting_followup", 0)
        self.assertEqual(list(got.values()), [1, 0])


    def meeting(self, *, mailbox=OURS_OID, organizer=OUTSIDE, attendees=(OUTSIDE,)):
        m = self.w.obj("Meeting", {"mailbox": mailbox, "subject": "Review",
                                   "organizer": json.dumps({"address": organizer}),
                                   "attendees": json.dumps([{"address": a} for a in attendees]),
                                   "end": ap._iso(NOW - timedelta(hours=1))})
        self.w.link("Meeting.with_customer", m, self.customer)
        return m

    def reasons(self):
        return {r[0] for r in self.queue().conn.execute(
            "SELECT reason FROM events WHERE event_type = 'meeting.ended'")}

    def test_a_partners_own_calendar_makes_nothing_their_taking_part_withholds_nothing(self):
        """Business rule (11-21, decided again 12-09, ``Exclusion.participant_clear``): the two
        partners are excluded only as OWNERS of the data read (their own mailbox or
        calendar: never read, no item names it); someone who merely took part in a meeting is
        never skipped. A partner attending a meeting on our person's calendar: followed up like
        any other; a meeting they organized is theirs by the organizer rule, and nobody
        else's; the same meeting without them is followed up."""
        out = self.cycle([self.meeting(attendees=(OUTSIDE,))], now=NOW)
        self.assertEqual(out["prepared"].get("meeting_followup"), 1, out)
        self.setUp()
        out = self.cycle([self.meeting(mailbox=EXCLUDED_OID)], now=NOW)
        self.assertNotIn("meeting_followup", out["prepared"])
        self.assertNotIn(EXCLUDED_OID, json.dumps(self.queue().items()).lower())
        self.setUp()
        out = self.cycle([self.meeting(organizer=BOSS)], now=NOW)
        self.assertNotIn("meeting_followup", out["prepared"])   # the organizer's, not ours
        self.setUp()
        out = self.cycle([self.meeting(attendees=(OUTSIDE, BOSS))], now=NOW)
        self.assertEqual(out["prepared"].get("meeting_followup"), 1, out)
        (item,) = self.queue().items()
        self.assertEqual(item["owner"], OURS_OID)
        self.assertNotIn("participants_not_cleared", self.reasons())

    def test_a_calendar_of_no_known_person_makes_nothing(self):
        # a shared or unknown calendar (its id not one of our people's mailboxes)
        out = self.cycle([self.meeting(mailbox="00000000-0000-4000-8000-0000000000c9")],
                         now=NOW)
        self.assertNotIn("meeting_followup", out["prepared"])
        self.assertTrue({r for r in self.reasons() if r and "not_organizer_copy" in r}, out)


# downstream of the decision: cycles here are decided by the old rules, scripted
# (``autopilot_rules_model``); who decides is tested in ``test_autopilot_propose``
from operating.tests.autopilot_rules_model import rules_decide  # noqa: E402
setUpModule, tearDownModule = rules_decide()


if __name__ == "__main__":
    unittest.main()
