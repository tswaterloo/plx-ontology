"""12-05 walk of record pages reached from sources: an all-day calendar event shown as
"31 Oct 8:00 PM -> 1 Nov 8:00 PM ET"; a Planner task's Created by / Completed by as raw
directory ids. The source read's values as the page receives them.

SYNTHETIC rows on a throwaway database. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import datetime as dt
import json
import unittest

from operating.pg import scratch_db
from operator_api import backend_screens as bs

scratch_db.use_test_cluster()

UTC = dt.timezone.utc
ET = dt.timezone(dt.timedelta(hours=-4))
RICARDO = "bdc76b9a-c264-41dd-97e0-710034ed760d"
ROSS = "ea0fa97c-d9d1-4f5b-b7f8-472ba4f48025"
STRANGER = "11111111-2222-3333-4444-555555555555"


class CalendarWhen(unittest.TestCase):
    def test_an_all_day_event_is_its_days_in_the_captures_zone(self):
        # Graph keeps it at UTC midnight; Postgres hands it back in the reader's zone
        start = dt.datetime(2023, 11, 1, tzinfo=UTC).astimezone(ET)
        self.assertEqual(bs.calendar_when(start, start + dt.timedelta(days=1), True),
                         {"all_day": True, "start_date": "2023-11-01", "end_date": "2023-11-01"})
        self.assertEqual(bs.calendar_when(start, start + dt.timedelta(days=3), True)["end_date"], "2023-11-03")
        self.assertEqual(bs.calendar_when(start, None, True)["end_date"], "2023-11-01")

    def test_a_timed_event_keeps_its_instants(self):
        start = dt.datetime(2023, 11, 1, 14, 0, tzinfo=UTC)
        for flag in (False, None):
            with self.subTest(flag=flag):
                got = bs.calendar_when(start, start + dt.timedelta(hours=1), flag)
                self.assertEqual(got, {"start_at": "2023-11-01T14:00:00+00:00", "end_at": "2023-11-01T15:00:00+00:00"})


class PeopleNamed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.name, cls.dsn = scratch_db.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute("CREATE SCHEMA page")
            pg.execute("CREATE TABLE page.staff (name text, email text, person_id text)")
            pg.execute("INSERT INTO page.staff VALUES ('Ricardo Savelli Fuzito', 'r@x', %s), "
                       "('Ross Pennino', 'ross@x', %s), (NULL, 'n@x', %s)", (RICARDO, ROSS.upper(), STRANGER))
            pg.execute("CREATE SCHEMA empty")

    @classmethod
    def tearDownClass(cls):
        scratch_db.drop_db(cls.name)

    def named(self, fields, schema="page"):
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            return bs.people_named(pg, schema, fields)

    def test_directory_ids_become_names_in_values_and_lists(self):
        got = self.named({"created_by": RICARDO, "completed_by": RICARDO.upper(),
                          "assignees": json.dumps([ROSS, STRANGER]), "plan_id": "1BAzPAAbG0asDNFX3MfuQWQAEvcz",
                          "title": "Material: TEST", "priority": "7"})
        self.assertEqual((got["created_by"], got["completed_by"]), ("Ricardo Savelli Fuzito",) * 2)
        # an id the directory does not name (or the reader may not see) stays as it is
        self.assertEqual(json.loads(got["assignees"]), ["Ross Pennino", STRANGER])
        self.assertEqual((got["plan_id"], got["title"], got["priority"]),
                         ("1BAzPAAbG0asDNFX3MfuQWQAEvcz", "Material: TEST", "7"))

    def test_no_ids_no_read_and_a_failed_read_leaves_the_ids(self):
        class NoConn:
            def execute(self, *a, **k):
                raise AssertionError("read with no ids")
        self.assertEqual(bs.people_named(NoConn(), "page", {"title": "x", "n": 3}), {"title": "x", "n": 3})
        with self.assertLogs("operator_api.backend_screens", "WARNING"):
            got = self.named({"created_by": RICARDO}, schema="empty")
        self.assertEqual(got, {"created_by": RICARDO})

    def test_cardinality_every_value_kept(self):
        for n in (1, 10, 60):
            fields = {f"f{i}": (RICARDO if i % 2 else f"v{i}") for i in range(n)}
            got = self.named(fields)
            self.assertEqual(set(got), set(fields), n)
            self.assertEqual(sum(v == "Ricardo Savelli Fuzito" for v in got.values()), n // 2, n)


if __name__ == "__main__":
    unittest.main()
