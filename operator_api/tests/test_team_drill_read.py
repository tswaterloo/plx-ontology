"""A Team drill-down's open items (``TeamViewMixin._pg_team_person_items``), read from a
throwaway Postgres: every open MC task and approval the person is on comes back (no row cut,
no LIMIT: 12-11, it was ``LIMIT 60``), all of them reach the panel, and a read that fails is
said as not read (``items_unread``), never "nothing open".

The reader's door (``scoped_read``'s grant and settings) is stood in by running the statement
as written on the scratch database: the door is ``scoped_read``'s own tests' subject.
SYNTHETIC rows. Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import contextlib
import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from operating.pg import business_views as bv
from operating.pg import scratch_db, sql_views
from operator_api import team_view as tv

scratch_db.use_test_cluster()

PERSON = "ana@petra.example"
PAGE = sql_views.page_schema(bv.SCHEMA)


class DrillRead(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        cls.name, cls.dsn = scratch_db.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute(f"CREATE SCHEMA {PAGE}")
            pg.execute(f"CREATE TABLE {PAGE}.records (type text, handle text, label text, "
                       "fields jsonb)")
            pg.execute("CREATE SCHEMA ontology")
            pg.execute("CREATE TABLE ontology.objects (object_id text, object_type text)")
            pg.execute("CREATE TABLE ontology.object_versions (object_id text, l1_handle text, "
                       "superseded_at timestamptz)")

    @classmethod
    def tearDownClass(cls) -> None:
        scratch_db.drop_db(cls.name)

    def setUp(self) -> None:
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute(f"TRUNCATE {PAGE}.records")
        self.me = SimpleNamespace(doors=SimpleNamespace(
            get=lambda reader: (SimpleNamespace(grant=None), self.dsn)))

        @contextlib.contextmanager
        def connection():
            import psycopg
            with psycopg.connect(self.dsn) as conn:
                yield conn

        def scoped_read(pg, door, work, seconds, *, after=None, **_kw):
            got = work(pg)
            return got, (after(pg, got) if after else None)
        for target, value in (
                ("operating.ontology_tools_sql.scoped_read", scoped_read),
                ("operating.ontology_tools_sql.Door", lambda grant: None),
                ("operating.page_reads.pool_for",
                 lambda dsn: SimpleNamespace(connection=connection))):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tasks(self, n: int, *, done: int = 0) -> None:
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            for i in range(n + done):
                pg.execute(f"INSERT INTO {PAGE}.records VALUES (%s, %s, %s, %s)", (
                    "MCApproval" if i % 7 == 0 else "MCTask", f"mc://t/{i}", f"Task {i}",
                    json.dumps({"assignee": PERSON, "title": f"Task {i}",
                                "status": "done" if i >= n else "open",
                                "created_at": f"2026-11-{1 + i % 28:02d}"})))

    def read(self):
        return tv.TeamViewMixin._pg_team_person_items(
            self.me, SimpleNamespace(key=f"probe-{id(self)}"), person_name="Ana",
            match_tokens={PERSON}, today=date(2026, 12, 11))

    def test_every_open_item_comes_back_none_lost_or_doubled(self) -> None:
        for n in (1, 10, 60, 61, 250):
            with self.subTest(n=n):
                self.setUp()
                self.tasks(n, done=3)          # the closed ones are not open work
                got = self.read()
                self.assertEqual(len(got), n)
                self.assertEqual(len({r["id"] for r in got}), n)

    def test_the_panel_lists_every_item_it_read(self) -> None:
        rows = [{"id": f"pg-rec:MCTask:{i}", "bucket": "tasks", "kind": "mc_task_stuck",
                 "title": f"Task {i}", "counterpart": None, "age_days": i,
                 "channel": "mission_control", "waiting_on": "Ana", "snippet": None,
                 "record_id": None, "record_type": "MCTask"} for i in range(250)]
        detail = self.panel(rows, counted=250)
        self.assertEqual((len(detail.items), detail.truncated, detail.withheld), (250, False, 0))
        # read fewer than counted: the rest are said as not shown, never dropped quietly
        self.assertEqual(self.panel(rows[:240], counted=250).withheld, 10)

    def test_a_read_that_fails_says_unread_never_nothing_open(self) -> None:
        import psycopg
        self.tasks(3)
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute(f"ALTER TABLE {PAGE}.records RENAME TO records_gone")
        self.addCleanup(self._restore)
        with self.assertLogs("operator_api.team_view", "WARNING"):
            self.assertIsNone(self.read())
        detail = self.panel(None, counted=3)
        self.assertEqual((detail.items, detail.items_unread, detail.withheld), ([], True, 0))

    def _restore(self) -> None:
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute(f"ALTER TABLE {PAGE}.records_gone RENAME TO records")

    def panel(self, rows, *, counted: int):
        """``team_person`` for one person whose door read answers ``rows`` (None: unread)."""
        oid = "11111111-2222-3333-4444-555555555555"
        key = tv.key_of(oid)
        row = {"name": "Ana", "days": {}, "with": {}, "hours": [0] * 24, "roles": [],
               "reply": {}, "reply_n": {}, "reply_weeks": [], "addresses": [PERSON]}
        me = SimpleNamespace(
            _team_parts=lambda reader: (True, frozenset(), lambda o: False,
                                        {"window": {"to": date.today().isoformat()}},
                                        {oid: {"tasks": counted}}, {}, {oid: row}, [oid], True,
                                        {}))
        with mock.patch.object(tv, "person_row", return_value={
                "key": key, "name": "Ana", "self": False, "team": None, "roles": [], "d7": {},
                "d28": {}, "awaiting_reply": 0, "tasks": counted, "alerts": 0,
                "alerts_closed": 0, "replies_28": 0, "trend": [], "hours": []}), \
                mock.patch.object(tv.TeamViewMixin, "_pg_team_person_items",
                                  lambda *_a, **_k: rows):
            return tv.TeamViewMixin.team_person(me, object(), key)


if __name__ == "__main__":
    unittest.main()
