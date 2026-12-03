"""Unit tests for ``operating.calendar_filter`` and its integration into
``operating.briefs.upcoming_meetings_pg``."""
from __future__ import annotations

import datetime as dt
import unittest

from operating import briefs as br
from operating import calendar_filter as cf


class CalendarFilterTest(unittest.TestCase):
    def test_clean_location_strips_html_and_unwraps_safelinks(self) -> None:
        self.assertIsNone(cf.clean_location(None))
        self.assertIsNone(cf.clean_location("   "))
        self.assertEqual(
            cf.clean_location("<p>Miller Thomson LLP | 40 King St W &amp; Bay</p>"),
            "Miller Thomson LLP | 40 King St W & Bay",
        )
        safelink = (
            "https://can01.safelinks.protection.outlook.com/?url="
            "https%3A%2F%2Furl.avanan.click%2Fv2%2Fr03%2F___"
            "https%3A%2F%2Fglobal.gotowebinar.com%2Fjoin%2F123%2F456___"
            ".token&data=05"
        )
        self.assertEqual(
            cf.clean_location(safelink),
            "https://global.gotowebinar.com/join/123/456",
        )

    def test_solo_non_business_noise_is_filtered_out(self) -> None:
        solo_bad = [
            ("Focus time", "ship@petrasoap.com", [], False, False, None),
            ("Lunch", "ship@petrasoap.com", [], False, False, None),
            ("Catch up on messages", "ship@petrasoap.com", ["ship@petrasoap.com"], False, False, None),
            ("Talk to Jesse", "ali@petrasoap.com", ["ali@petrasoap.com"], False, False, None),
            ("busy - weekly", "stephen@petrasoap.com", [], False, False, None),
            ("Vacation Day", "erin@petrasoap.com", ["erin@petrasoap.com"], True, False, None),
            ("Luis Off", "ali@petrasoap.com", ["ali@petrasoap.com"], True, False, None),
            ("Sick Day", "erin@petrasoap.com", ["erin@petrasoap.com"], True, False, None),
            ("Christmas Day", "vince@petrasoap.com", [], True, False, "Canada"),
            ("Boxing Day Bank Holiday", "laura@petrasoap.com", [], True, False, "Canada"),
            ("New Year's Eve", "ali@petrasoap.com", [], True, False, "United States"),
            ("Stefan's Birthday!", "ali@petrasoap.com", ["ali@petrasoap.com"], False, False, None),
            ("Fan fest tickets", "venessa@petrasoap.com", [], False, False, None),
            ("Canceled: Weekly Ops", "vince@petrasoap.com", ["ross@petrasoap.com"], False, True, None),
            ("", "vince@petrasoap.com", ["ross@petrasoap.com"], False, False, None),
        ]
        for subj, org, atts, allday, online, loc in solo_bad:
            self.assertFalse(
                cf.is_business_meeting(
                    subj, organizer=org, attendees=atts,
                    is_all_day=allday, is_online=online, location=loc,
                ),
                f"expected non-business: {subj!r}",
            )

    def test_real_business_meetings_and_operational_blocks_are_kept(self) -> None:
        good = [
            # Multi-attendee meetings (even with informal titles like Lunch with a customer)
            ("Progress Huddle", "vince@petrasoap.com", ["vince@petrasoap.com", "ross@petrasoap.com"], False, True, "Microsoft Teams Meeting", [], [], []),
            ("Lunch", "vince@petrasoap.com", ["vince@petrasoap.com", "buyer@customer.com"], False, False, "Bistro", [], [], []),
            # Linked to business records or parties
            ("Focus time", "vince@petrasoap.com", [], False, False, None, ["po://1"], [], []),
            # Specific solo operational sessions
            ("Filling line C&S", "stefan@petrasoap.com", ["stefan@petrasoap.com"], False, False, None, [], [], []),
            ("Stability Testing", "giulia@petrasoap.com", [], False, False, None, [], [], []),
            ("Label verification for AOs", "stefan@petrasoap.com", ["stefan@petrasoap.com"], False, False, None, [], [], []),
            ("Lab weekly calibration", "stefan@petrasoap.com", ["stefan@petrasoap.com"], False, False, None, [], [], []),
            ("ACH Payment to ITC", "sarah@petrasoap.com", ["sarah@petrasoap.com"], False, False, None, [], [], []),
            ("Warehouse Meeting - KPI Prep and Share", "ricardo@petrasoap.com", ["ricardo@petrasoap.com"], False, True, "Microsoft Teams Meeting", [], [], []),
            ("Colonial Chemical: Salt-Thickened Formulations Webinar", "erin@petrasoap.com", ["erin@petrasoap.com"], False, False, "https://global.gotowebinar.com/join/1", [], [], []),
        ]
        for subj, org, atts, allday, online, loc, recs, cust, supp in good:
            self.assertTrue(
                cf.is_business_meeting(
                    subj, organizer=org, attendees=atts,
                    is_all_day=allday, is_online=online, location=loc,
                    records=recs, customers=cust, suppliers=supp,
                ),
                f"expected business meeting: {subj!r}",
            )

    def test_upcoming_meetings_pg_filters_noise_and_cleans_location(self) -> None:
        from integrations.people_exclusion import PeopleExclusion

        guard = PeopleExclusion([])
        guard.attach_directory([
            ("00000000-0000-4000-8000-0000000000c1", "me@synth.example", ["me@synth.example"]),
            ("00000000-0000-4000-8000-0000000000c2", "col@synth.example", ["col@synth.example"]),
        ])
        start = dt.datetime(2026, 12, 10, 15, 0, tzinfo=dt.timezone.utc)
        end = dt.datetime(2026, 12, 10, 15, 30, tzinfo=dt.timezone.utc)
        rows = [
            # Noise: solo Focus time -> dropped
            ("h-focus", ["CalendarEvent:x:focus"], start, end, "Focus time", "me@synth.example",
             [], None, False, False, True, False, "uid-f", "me@synth.example",
             ["meetings:calendar:me"], ["[]"], [], []),
            # Noise: solo Catch up on messages -> dropped
            ("h-catch", ["CalendarEvent:x:catch"], start, end, "Catch up on messages", "me@synth.example",
             ["me@synth.example"], None, False, False, True, False, "uid-c", "me@synth.example",
             ["meetings:calendar:me"], ["[]"], [], []),
            # Noise: all-day holiday -> dropped
            ("h-hol", ["CalendarEvent:x:hol"], start, end, "Christmas Day", "me@synth.example",
             [], "Canada", False, False, True, True, "uid-h", "me@synth.example",
             ["meetings:calendar:me"], ["[]"], [], []),
            # Real meeting with HTML location -> kept and cleaned
            ("h-real", ["CalendarEvent:x:real"], start, end, "Cosmetics Alliance Breakfast", "me@synth.example",
             ["me@synth.example", "col@synth.example"], "<p>Miller Thomson LLP | 40 King St W</p>",
             False, False, True, False, "uid-r", "me@synth.example",
             ["meetings:calendar:me"], ["[]"], [], []),
        ]

        class _Cur:
            def __init__(self, data):
                self._data = data
            def fetchone(self):
                return self._data[0] if self._data else None
            def fetchall(self):
                return list(self._data)

        class _Pg:
            def execute(self, sql, params=None):
                if "to_regclass('biz.meetings')" in sql:
                    return _Cur([(False,)])
                if "FROM biz.meetings" in sql:
                    return _Cur(rows)
                return _Cur([(None,)])

        got = br.upcoming_meetings_pg(
            _Pg(), frozenset({"ops"}),
            may_read=lambda _k: True, people=guard,
            now=dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc),
            reader={"me@synth.example"},
        )
        self.assertEqual([e["label"] for e in got], ["Cosmetics Alliance Breakfast"])
        self.assertEqual(got[0]["location"], "Miller Thomson LLP | 40 King St W")


if __name__ == "__main__":
    unittest.main()
