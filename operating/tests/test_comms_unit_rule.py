"""The AI's guarded mail door view (``email_copies``, one row per mailbox copy; the Ask's
``emails`` reads only it) tests a row's unit by ``comms_unit_op.UNIT_OP`` (no index
serves it, sized as nearly every row), on the mail parity fixture of ``test_biz_comms``
(``EmailsThroughTheDoor``: three mailboxes); a person's own views keep the indexed rule.
Evidence label: injected-transport (made-up mail)."""
from __future__ import annotations

import json
import re
import unittest

from operating.pg import business_comms as bc
from operating.pg import business_views as bv
from operating.pg import sql_views
from operating.tests import test_biz_comms as tbc


class UnitRule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tbc.EmailsThroughTheDoor.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        tbc.EmailsThroughTheDoor.tearDownClass.__func__(cls)

    def _as_reader(self, pg, held: list) -> None:
        """``pg``'s transaction as plx.sql's role with a reader's settings holding the comms
        units of the audience keys ``held``, the owner's people rule."""
        from ontology.store_ddl import MARKING_SETS
        from operating.pg.access_classes import OWNER_KEY
        for name, value in (("plx.reader_audience", json.dumps(list(held) + [OWNER_KEY])),
                            ("plx.reader_marks", json.dumps(sorted(MARKING_SETS))),
                            ("plx.reader_hidden", "[]"), ("plx.reader_people", self.tag),
                            ("search_path", f"{sql_views.guarded_schema()}, pg_catalog"),
                            ("role", sql_views.ROLE)):
            pg.execute("SELECT set_config(%s, %s, true)", (name, value))

    def test_attachment_floor_keeps_the_guarded_order_across_date_slices(self):
        import psycopg
        from unittest import mock
        from operating.pg import comms_search as cs, rls

        g = sql_views.guarded_schema()
        tool = tbc.EmailsThroughTheDoor.tool(self)
        with psycopg.connect(self.dsn) as pg, pg.transaction(force_rollback=True):
            # The newest dates contain only inaccessible rows. All the
            # eligible copies tie, including the two copies of one message.
            pg.execute(f"UPDATE {bv.SCHEMA}.emails SET attachments = 1, "
                       "received_at = '2026-09-20T12:00:00Z'")
            pg.execute(f"UPDATE {bv.SCHEMA}.emails SET ai_ok = false, "
                       "received_at = '2026-09-21T12:00:00Z' WHERE handle IN "
                       f"(SELECT handle FROM {bv.SCHEMA}.emails ORDER BY handle LIMIT 2)")
            with pg.transaction(force_rollback=True):
                self._as_reader(pg, [])
                self.assertIsNone(cs.attachment_dates(pg, g))
            self.assertIsNone(cs.attachment_dates(pg, sql_views.person_schema()))
            with mock.patch.object(rls, "dates_views", return_value={"emails": "pg_temp.missing"}):
                self.assertIsNone(cs.attachment_dates(pg, g))
            with mock.patch.object(rls, "dates_views", return_value={}):
                dates = cs.attachment_dates(pg, g)
            self.assertEqual(dates, f"{bv.SCHEMA}.emails")

            for actor in tbc.READERS:
                with mock.patch.object(tbc.ts, "_people_tag", return_value=self.tag):
                    _, settings = tool._comms_reader(actor)
                for key, value in settings.items():
                    pg.execute("SELECT set_config(%s, %s, true)", (key, value))
                visible = pg.execute(
                    f"SELECT received_at, handle FROM {g}.email_copies WHERE attachments > 0 "
                    "ORDER BY received_at DESC, handle DESC").fetchall()
                self.assertGreater(len(visible), 2)
                for multiplier in (1, len(visible) + 1):
                    # Force respectively an empty recent slice and a split
                    # below the last candidate. Check a cursor inside the tie.
                    with self.subTest(multiplier=multiplier, reader=actor.principals), \
                            mock.patch.object(cs, "PLAIN_FLOOR_MULT", multiplier):
                        for start in (0, 2, len(visible) - 1, len(visible)):
                            params = {"walk": 2, "since": "2026-09-20", "until": "2026-09-22"}
                            if start:
                                params["c_at"], params["c_h"] = visible[start - 1]
                            flags = dict(guarded=g, party_kind=None, since=True,
                                         until=True, after=bool(start))
                            rows = visible[start:start + params["walk"]]
                            want = (*rows[-1], len(rows)) if rows else None
                            for source in (None, dates):
                                query = cs.attachment_floor_sql(**flags, dates=source)
                                self.assertEqual(pg.execute(query, params).fetchone(), want)

    def test_the_unit_rule_is_sized_whole_and_read_by_no_index(self):
        """In the AI's views a reader's held units are one test on the row (``bc.UNIT_OP``)
        that no index serves and the planner sizes as nearly every row: as ``unit = ANY(<held
        units>)`` it was sized at a few rows whatever the reader held, so the (unit,
        received_at) index was read into a bitmap beside every other index of a statement, the
        whole table's for a reader holding every unit (12-03: 190 ms per lateral probe, 16-25 s
        statements). The rows stay the rule's: every unit, one unit, none."""
        import psycopg
        g = sql_views.guarded_schema()
        with psycopg.connect(self.dsn) as pg:
            # the door is the per-copy view (``email_copies``); the Ask's ``emails`` (one row
            # per message) shows that door's rows only, and reads the table only to look a
            # row's other copies up, each lookup under the door's own unit rule
            ddl = pg.execute("SELECT pg_get_viewdef(%s::regclass)",
                             (f"{g}.email_copies",)).fetchone()[0]
            self.assertIn(bc.GUARD_SCHEMA + ".<@", ddl)
            self.assertNotRegex(ddl, r"unit = ANY")
            ident = pg.execute("SELECT pg_get_viewdef(%s::regclass)",
                               (f"{g}.emails",)).fetchone()[0]
            # its rows: the reader's copies; joined to the copies outranked inside the units
            # the reader holds (``comms_ranks``), read by the same held units
            self.assertRegex(ident, rf"FROM \(?{g}\.email_copies c\s")
            self.assertRegex(ident, rf"FROM {bv.SCHEMA}\.email_outranked o\s+WHERE "
                                    r"\(o\.outranked && \( SELECT COALESCE\(range_agg\("
                                    r"int4range\(u\.unit")
            lookups = re.findall(rf"FROM {bv.SCHEMA}\.emails (\w+)", ident)
            self.assertTrue(lookups)
            self.assertEqual(set(lookups), {"d"})   # never the rows shown
            self.assertEqual(ident.count(f"(d.unit OPERATOR({bc.GUARD_SCHEMA}.<@)"),
                             len(lookups))
            self.assertEqual({r[0] for r in pg.execute(
                "SELECT DISTINCT c.relname FROM pg_depend d JOIN pg_rewrite r ON r.oid = "
                "d.objid JOIN pg_class c ON c.oid = d.refobjid WHERE r.ev_class = %s::regclass "
                "AND c.oid <> %s::regclass AND c.relkind IN ('r', 'v', 'm', 'p')",
                (f"{g}.emails", f"{g}.emails")).fetchall()},
                {"email_copies", "emails", "email_outranked", "comms_units", "state",
                 "people_excluded_state", "people_excluded_objects", "own_issued_documents"})
            # a person's own views keep the rule their unit index serves (their pages list a
            # staff reader's own mailboxes newest first)
            person = bc.view_ddl(bv.VIEWS["emails"], bv.SCHEMA, sql_views.person_schema(),
                                 ai=False)
            self.assertIn("t.unit = ANY(ARRAY(SELECT u.unit FROM", person)
            self.assertNotIn(bc.UNIT_OP, person)
            indexed = [r[0] for r in pg.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = %s AND tablename = "
                "'emails' AND indexdef ~ '\\(unit'", (bv.SCHEMA,)).fetchall()]
            self.assertTrue(indexed, "the fixture's mail table has its (unit, ...) index")
            whole = pg.execute(f"SELECT count(*) FROM {bv.SCHEMA}.emails").fetchone()[0]
            keys = dict(pg.execute(f"SELECT audience_key, count(*) FROM {bv.SCHEMA}.emails e "
                                   f"JOIN {bv.SCHEMA}.comms_units u USING (unit) GROUP BY 1"
                                   ).fetchall())
            self.assertGreater(len(keys), 1, keys)
            self.assertEqual(sum(keys.values()), whole)
            one = min(keys)
            for held, rows in ((list(keys), whole), ([one], keys[one]), ([], 0)):
                with self.subTest(held=len(held)), pg.transaction(force_rollback=True):
                    self._as_reader(pg, held)
                    pg.execute("SET LOCAL enable_seqscan = off")
                    (plan,) = pg.execute("EXPLAIN (FORMAT JSON) SELECT handle FROM "
                                         "email_copies").fetchone()
                    text = json.dumps(plan)
                    self.assertNotRegex(text, r'"(Index|Recheck) Cond": "[^"]*\bunit\b', text)
                    self.assertEqual(pg.execute("SELECT count(*) FROM email_copies"
                                                ).fetchone()[0], rows)
            # the rule alone is sized as nearly every row, whatever the units held
            pg.execute(f"ANALYZE {bv.SCHEMA}.emails")
            sized = {}
            for held in ("'{}'", "'{[1,2]}'", "'{[0,2147483646]}'"):
                (plan,) = pg.execute(f"EXPLAIN (FORMAT JSON) SELECT 1 FROM {bv.SCHEMA}.emails t "
                                     f"WHERE t.unit {bc.UNIT_OP} {held}::int4multirange"
                                     ).fetchone()
                sized[held] = plan[0]["Plan"]["Plan Rows"]
            self.assertTrue(all(n >= 0.95 * whole for n in sized.values()), (sized, whole))


if __name__ == "__main__":
    unittest.main()
