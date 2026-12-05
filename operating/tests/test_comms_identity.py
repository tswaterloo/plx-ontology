"""The Ask's mail and meetings by what a row is (``operating.pg.comms_identity``): the
names, the identity statement's shape, and what the catalogue, the conventions, the
measures and the built-in insights say and read. Evidence label: isolated (no data)."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from operating.pg import comms_identity as ci

ROOT = Path(__file__).resolve().parents[2]


class Names(unittest.TestCase):
    def test_the_asks_schema_names_copies_apart_and_a_persons_keeps_the_table(self):
        self.assertEqual(ci.door_rel("biz_sql", "emails"), "biz_sql.email_copies")
        self.assertEqual(ci.door_rel("biz_sql", "meetings"), "biz_sql.meeting_copies")
        # the built-in insights' shared copies stand under the Ask's names
        self.assertEqual(ci.door_view("pg_temp", "emails"), "email_copies")
        self.assertEqual(ci.door_rel("biz_person", "emails"), "biz_person.emails")
        self.assertEqual(ci.door_rel("biz_sql", "teams_messages"), "biz_sql.teams_messages")
        self.assertEqual(ci.TABLE_OF, {"email_copies": "emails", "meeting_copies": "meetings"})


class Layout(unittest.TestCase):
    """A release reads this layout before its views are made (``sql_views.follow``): over
    a schema with one per-copy view under the table's own name, a copies name reads that
    view and an identity statement is refused, never answered one row per copy."""

    def test_a_copies_name_reads_the_old_per_copy_view(self):
        sql = "SELECT count(*) FROM email_copies WHERE mailbox = 'x'"
        got = ci.per_copy_layout(sql, "biz_sql", frozenset({"meetings"}))
        self.assertTrue(got.startswith("WITH email_copies AS NOT MATERIALIZED (SELECT * FROM "
                                       "biz_sql.emails)"))
        self.assertIn(sql, got)
        self.assertEqual(ci.per_copy_layout(sql, "biz_sql", frozenset(ci.COPIES)), sql)

    def test_an_identity_statement_is_refused_until_its_views_are_made(self):
        for sql, table in (("SELECT count(*) FROM emails", "emails"),
                           ("select * from Meetings m", "meetings")):
            with self.subTest(sql=sql), self.assertRaises(ci.NotServed) as got:
                ci.per_copy_layout(sql, "biz_sql", frozenset())
            self.assertEqual(got.exception.table, table)
        # a replay's ceiling reads the copies views by name: refused too
        with self.assertRaises(ci.NotServed):
            ci.per_copy_layout("SELECT 1 FROM email_copies", "biz_sql", frozenset(),
                               bounded=True)
        # a name that merely contains one is not one
        self.assertEqual(ci.per_copy_layout("SELECT 1 FROM emails_seen", "biz_sql",
                                            frozenset()), "SELECT 1 FROM emails_seen")

    def test_a_reader_of_copies_reads_the_view_the_schema_has(self):
        class Pg:
            info = type("I", (), {"host": "h", "port": 1, "dbname": "d"})()

            def __init__(self, names):
                self.names, self.asked = names, 0

            def execute(self, sql, args):
                self.asked += 1
                return type("R", (), {"fetchall": lambda _: [(n,) for n in self.names]})()
        ci.forget()
        self.addCleanup(ci.forget)
        old = Pg([])
        self.assertEqual(ci.copies_rel(old, "biz_sql", "emails"), "biz_sql.emails")
        self.assertEqual(ci.copies_rel(old, "biz_person", "emails"), "biz_person.emails")
        new = Pg(["email_copies", "meeting_copies"])
        new.info = type("I", (), {"host": "h", "port": 2, "dbname": "d"})()
        self.assertEqual(ci.copies_rel(new, "biz_sql", "emails"), "biz_sql.email_copies")
        ci.copies_rel(new, "biz_sql", "meetings")
        self.assertEqual(new.asked, 1)   # a schema serving every copies view: asked once
        ci.copies_rel(old, "biz_sql", "emails")
        self.assertEqual(old.asked, 2)   # one that does not: asked again (it moves forward)


class Statement(unittest.TestCase):
    def ddl(self, view):
        from operating.pg import business_views as bv
        return ci.view_ddl(view, "biz_sql", [c.name for c in bv.VIEWS[view].cols])

    def test_an_identity_view_reads_the_readers_copy_view_alone(self):
        for view, copies in ci.COPIES.items():
            with self.subTest(view=view):
                ddl = self.ddl(view)
                self.assertTrue(ddl.startswith(f"CREATE VIEW biz_sql.{view} AS SELECT"))
                read = set(re.findall(r"FROM ([a-z_]+\.[a-z_]+)", ddl))
                self.assertEqual(read, {f"biz_sql.{copies}"})   # never the stored table
                self.assertNotIn("biz.", ddl)
                for col in ci.PER_COPY[view]:
                    self.assertNotRegex(ddl, rf'c\."{col}"')
                self.assertIn("AS mailboxes", ddl)
                self.assertIn("AS copies", ddl)

    def test_its_identity_and_representative(self):
        mail = self.ddl("emails")
        self.assertIn("d.message_id = c.message_id", mail)
        self.assertIn("nullif(c.message_id, '') IS NOT NULL", mail)   # no id: a row alone
        # the copy the search cites: the latest received, then the highest handle (a copy
        # with no time last)
        self.assertIn("ELSE NOT EXISTS (SELECT 1 FROM biz_sql.email_copies d WHERE "
                      "nullif(c.message_id, '') IS NOT NULL AND d.message_id = c.message_id "
                      "AND (d.received_at, d.handle) > (c.received_at, c.handle)", mail)
        self.assertIn("WHEN c.received_at IS NULL THEN NOT EXISTS", mail)
        self.assertEqual(ci.RANK["emails"]("t"), "t.received_at DESC NULLS LAST, t.handle DESC")
        meet = self.ddl("meetings")
        self.assertIn("d.ical_uid = c.ical_uid AND d.start_at = c.start_at", meet)
        self.assertIn("AS from_organizer", meet)
        self.assertEqual(ci.stated_identity("emails"), "message_id")
        self.assertEqual(ci.stated_identity("meetings"), "ical_uid, start_at")


    def test_the_asks_view_looks_copies_up_in_the_table_through_the_doors_conditions(self):
        """The Ask's schema: the copies view, the stored table under the very conditions
        of the door (never anything else of it) and the outranked copies' table."""
        from operating.pg import business_comms, business_views as bv
        for view, copies in ci.COPIES.items():
            with self.subTest(view=view):
                rel, door = ci.table_probe(view, "biz", "biz_sql")
                side, held = ci.side_probe(view, "biz", "biz_sql")
                ddl = ci.view_ddl(view, "biz_sql", [c.name for c in bv.VIEWS[view].cols],
                                  probe=(rel, door), ranks=(side, held))
                self.assertEqual(door, business_comms._where(bv.VIEWS[view], "biz", "biz_sql",
                                                             ai=True, a="d")[0])
                for cond in door:
                    self.assertIn(cond, ddl)
                self.assertIn(f"FROM biz.{view} d WHERE", ddl)
                self.assertIn(f"LEFT JOIN (SELECT o.handle FROM {side} o WHERE o.outranked && "
                              f"{held}) r ON r.handle = c.handle", ddl)
                self.assertIn("WHEN r.handle IS NULL THEN true", ddl)
                self.assertEqual(f"d.unit {business_comms.UNIT_OP} {held}", door[0])
                self.assertNotIn(f"FROM biz.{view} c", ddl)   # every row: the reader's copy


class Told(unittest.TestCase):
    """What the Ask reads about the views states a row's identity, and no rule tells it to
    count distinct keys."""

    def test_the_catalogue_states_one_row_per_message_and_meeting(self):
        from operating import ontology_tools_sql_catalog as cat
        d = cat._dictionary()
        self.assertIn("ONE ROW PER MESSAGE", d["emails"]["about"])
        self.assertIn("ONE ROW PER MEETING", d["meetings"]["about"])
        for view in ("emails", "meetings"):
            cols = d[view]["columns"]
            self.assertIn("mailboxes", cols)
            self.assertIn("copies", cols)
            self.assertFalse(set(ci.PER_COPY[view]) & set(cols), view)
        self.assertIn("ONE ROW PER MAILBOX COPY", d["email_copies"]["about"])
        self.assertIn("mailbox", d["email_copies"]["columns"])
        self.assertIn("owner_role", d["email_copies"]["columns"])
        self.assertIn("is_organizer", d["meeting_copies"]["columns"])
        from operating.pg import capture_coverage
        self.assertIn(capture_coverage.VIEW, d)
        self.assertEqual(d[capture_coverage.VIEW]["about"], capture_coverage.ASK_DOC[0])
        for name in ("email_copies", "meeting_copies", "mail_coverage"):
            self.assertIn(name, cat.COMMS_DERIVED)
        self.assertIn("emails is one row per message", cat.RULES)
        self.assertNotIn("counted by DISTINCT message_id", cat.RULES)

    def test_the_conventions_count_rows_not_distinct_keys(self):
        conv = (ROOT / "operating" / "conventions.json").read_text(encoding="utf-8")
        self.assertNotRegex(conv, r"(?i)count(\(| )distinct (message_id|ical_uid)")
        self.assertIn("mail_coverage", conv)

    def test_measures_and_insights_read_copy_columns_from_the_copy_views(self):
        """A statement naming a copy-level column (whose mailbox, the owner's place, the
        reply) reads it from ``email_copies``: an alias of ``emails`` (one row per message)
        never carries one."""
        from operating import measures
        statements = {f"measure:{k}": m.get("sql") or "" for k, m in
                      measures.base_measures().items()}
        for m in measures.base_measures().values():
            if m.get("view") == "emails":
                text = " ".join(str(m.get(k) or "") for k in ("value", "where", "per", "date"))
                for col in ci.PER_COPY["emails"]:
                    self.assertNotRegex(text, rf"\b{col}\b", m["id"])
        raw = json.loads((ROOT / "operator_api" / "insights_builtin.json").read_text(
            encoding="utf-8"))
        statements.update({f"insight:{i['id']}": i.get("sql") or "" for i in raw["insights"]})
        checked = 0
        for name, sql in statements.items():
            for view, alias in re.findall(r"(?i)\b(?:from|join)\s+(emails|meetings)\s+"
                                          r"(?!where\b|group\b|order\b|limit\b)([a-z_]\w*)",
                                          sql):
                checked += 1
                for col in ci.PER_COPY[view.lower()]:
                    self.assertNotRegex(sql, rf"\b{alias}\.{col}\b", name)
        self.assertTrue(checked)
        for mid in ("awaiting_reply_by_person", "open_alerts_by_person"):
            self.assertIn("FROM email_copies", statements[f"measure:{mid}"])
            self.assertNotIn("FROM emails ", statements[f"measure:{mid}"])
        self.assertEqual(measures.base_measures()["mail_received"]["view"], "email_copies")


if __name__ == "__main__":
    unittest.main()
