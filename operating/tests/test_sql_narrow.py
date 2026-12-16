"""plx.sql's index narrowing over the communications views (``ontology_tools_sql_narrow``,
``operating.pg.sql_narrow``), on the mail parity fixture (``test_biz_comms.EmailsThroughTheDoor``:
three mailboxes, readers holding one, two or all three, senders of 1, 10 and 60 messages, the
bodies' real word index).

Checked at the boundary:
* every statement returns exactly the rows it returns as written, for every reader, and the
  statements an index serves were sent narrowed (the 1/10/60 senders counted exactly);
* ``narrow`` and ``mentions`` called by a restricted reader's own transaction return only
  handles that reader's guarded view shows, and nothing with the settings unset (fail closed);
  the model cannot call ``narrow`` at all;
* ``mentions`` finds exactly the mail plx.search finds for the same words, read the old way
  and through the comms text sidecar;
* a malformed ``mentions`` call, an unknown view, or words with nothing to search are refused;
* shapes the rewrite must not touch (OR with a plain predicate, a CTE named like a view, a
  CASE, ``a AND b OR c``, two FROM items with an unqualified column) are sent as written.

Evidence label: injected-transport (no network, made-up ids and addresses)."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from operating import ontology_tools_sql as ts
from operating import ontology_tools_sql_narrow as narrowing
from operating.pg import sql_views
from operating.tests import test_biz_comms as tbc
from operating.tests import test_table_mail_parity as tmp

READERS = (tmp.NARROW, tmp.MID, tmp.OWNER)


def _cell(value):
    return value["untrusted_text"] if isinstance(value, dict) else value


class NarrowedMail(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg import comm_text
        from operating.pg.migrate import MIGRATIONS_DIR
        tbc.EmailsThroughTheDoor.setUpClass.__func__(cls)
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            # the store's role the functions run as (the cluster's: another module may race)
            if not pg.execute("SELECT 1 FROM pg_roles WHERE rolname = 'plx_api'").fetchone():
                try:
                    pg.execute("CREATE ROLE plx_api NOLOGIN")
                except psycopg.errors.DuplicateObject:
                    pass
            for name in ("0074_comm_text.sql", "0075_comm_text_parts.sql"):
                pg.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
            # the trigram indexes the live store has (``comms_indexes``: one list)
            from operating.pg import comms_indexes
            pg.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            for method, key in comms_indexes.for_table("emails"):
                if "gin_trgm_ops" in key:   # the fixture's build ran before the extension
                    pg.execute(f"CREATE INDEX ON biz.emails USING {method} ({key})")
            pg.execute("GRANT USAGE ON SCHEMA biz, ontology TO plx_api")
            pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA biz, ontology TO plx_api")
        # the guarded schema's grants to the store's role and the functions, now it exists
        sql_views.install(cls.dsn)
        narrowing.forget()
        cls.comm_text = comm_text

    @classmethod
    def tearDownClass(cls):
        narrowing.forget()
        tbc.EmailsThroughTheDoor.tearDownClass.__func__(cls)

    tool = tbc.EmailsThroughTheDoor.tool
    search = tbc.EmailsThroughTheDoor.search
    found = tbc.EmailsThroughTheDoor.found

    def run_sql(self, actor, sql, *, narrowed=True):
        """(the rows as sorted JSON, the statements sent)."""
        sent = []
        real = narrowing.prepare

        def prepare(text, *a, **k):
            out = real(text, *a, **k) if narrowed else text
            sent.append(out)
            return out
        with mock.patch.object(ts, "_people_tag", return_value=self.tag), \
                mock.patch.object(narrowing, "prepare", prepare):
            out = self.tool().call("plx.sql", {"sql": sql}, actor)
        self.assertNotIn("error", out, out)
        self.assertFalse(out["truncated"])
        rows = sorted(json.dumps([_cell(c) for c in r["cells"]], default=str)
                      for r in out["rows"])
        return rows, sent

    def handles(self, actor):
        rows, _ = self.run_sql(actor, "SELECT handle FROM emails", narrowed=False)
        return {json.loads(r)[0] for r in rows}

    def test_rows_are_exactly_the_statements_and_indexed_ones_are_narrowed(self):
        cases = (
            ("SELECT handle, subject FROM emails WHERE subject ILIKE '%note%'", True),
            ("SELECT handle FROM emails WHERE sender ILIKE '%@vendor.example' "
             "AND received_at >= '2000-01-01' AND received_at < '2100-01-01'", True),
            ("SELECT handle FROM emails WHERE said ~* 'agree' OR subject ~* 'Order note'", True),
            ("SELECT handle FROM emails WHERE subject ILIKE ANY(ARRAY['%sales%', '%finance%'])",
             True),
            # looked up only while the view cannot read it by its own index (migration 0051)
            ("SELECT handle FROM emails WHERE domains && ARRAY['vendor.example'] "
             "AND received_at BETWEEN '2000-01-01' AND '2100-01-01'", None),
            ("SELECT e.handle FROM emails e JOIN emails f ON f.thread = e.thread "
             "WHERE e.subject ILIKE '%Bulk 10 %' AND (f.sender ILIKE '%bulk10%' OR "
             "f.sender ILIKE '%bulk1@%')", True),
            # not narrowed: an OR with a plain predicate, a negation
            # (``emails`` is one row per message: a copy's mailbox is ``email_copies``')
            ("SELECT handle FROM emails WHERE subject ILIKE '%note%' OR thread = 'nobody'",
             False),
            ("SELECT handle FROM email_copies WHERE subject ILIKE '%note%' OR mailbox = "
             "'nobody'", False),
            ("SELECT handle FROM emails WHERE subject NOT ILIKE '%note%'", False),
        )
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            pushed = narrowing.indexed(pg, "biz", sql_views.guarded_schema()).pushed
        for actor in READERS:
            for sql, narrows in cases:
                narrows = (not pushed) if narrows is None else narrows
                with self.subTest(actor=sorted(actor.principals), sql=sql):
                    narrowing.forget()
                    got, sent = self.run_sql(actor, sql)
                    plain, _ = self.run_sql(actor, sql, narrowed=False)
                    self.assertEqual(got, plain)
                    # narrowed: the handles read once and sent as a constant beside it
                    self.assertEqual(".handle = ANY(" in sent[0], narrows, sent[0])
                    self.assertNotIn("narrow(", sent[0])
        # the cases hold rows: a narrowed read that found nothing would prove nothing
        rows, _ = self.run_sql(tmp.OWNER, cases[0][0])
        self.assertGreater(len(rows), 60)

    def test_an_array_condition_the_view_reads_by_its_index_gets_no_lookup(self):
        """With migration 0051's LEAKPROOF text[] && / @> (``Indexed.pushed``) the planner reads
        a view's array condition by the column's index below the guard: that item gets no
        lookup (12-03 replay: lookups of 1.6-4.8 s beside a 0.1-0.25 s read), an item with
        only text conditions keeps its lookups, and every reader's rows are the statement's."""
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        narrowing.forget()
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            if not narrowing.indexed(pg, "biz", sql_views.guarded_schema()).pushed:
                if not pg.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
                                  ).fetchone()[0]:
                    self.skipTest("migration 0051 needs a superuser")
                pg.execute((MIGRATIONS_DIR / "0051_text_array_ops.sql").read_text(
                    encoding="utf-8"))

                def undo():
                    with psycopg.connect(self.dsn, autocommit=True) as pg:
                        pg.execute("ALTER OPERATOR FAMILY array_ops USING gin DROP OPERATOR 1 "
                                   "(text[], text[]), OPERATOR 2 (text[], text[])")
                        pg.execute("DROP SCHEMA plx_ops CASCADE")
                    narrowing.forget()
                self.addCleanup(undo)
                narrowing.forget()
            self.assertTrue(narrowing.indexed(pg, "biz", sql_views.guarded_schema()).pushed)
        cases = (
            ("SELECT handle FROM emails WHERE domains && ARRAY['vendor.example'] "
             "AND received_at BETWEEN '2000-01-01' AND '2100-01-01'", False),
            ("SELECT handle, subject FROM emails WHERE domains @> ARRAY['vendor.example'] "
             "AND subject ILIKE '%note%'", False),
            ("SELECT handle FROM emails WHERE domains && ARRAY['vendor.example'] "
             "OR domains && ARRAY['nowhere.example']", False),
            # an OR with a text arm: no index of the view's own reads it whole
            ("SELECT handle FROM emails WHERE domains && ARRAY['vendor.example'] "
             "OR subject ILIKE '%note%'", True),
            ("SELECT handle, subject FROM emails WHERE subject ILIKE '%note%'", True),
        )
        for actor in READERS:
            for sql, narrows in cases:
                with self.subTest(actor=sorted(actor.principals), sql=sql):
                    got, sent = self.run_sql(actor, sql)
                    plain, _ = self.run_sql(actor, sql, narrowed=False)
                    self.assertEqual(got, plain)
                    self.assertEqual(".handle = ANY(" in sent[0], narrows, sent[0])
        rows, _ = self.run_sql(tmp.OWNER, cases[1][0])
        self.assertGreater(len(rows), 0)

    def test_senders_of_1_10_60_messages_are_counted_exactly(self):
        for n in (1, 10, 60):
            for actor, want in ((tmp.NARROW, 0), (tmp.MID, n), (tmp.OWNER, n)):
                with self.subTest(n=n, actor=sorted(actor.principals)):
                    rows, sent = self.run_sql(
                        actor, f"SELECT count(*) FROM emails WHERE sender ILIKE '%bulk{n}@%'")
                    self.assertIn("emails.handle = ANY(", sent[0])
                    self.assertEqual(int(json.loads(rows[0])[0]), want)

    def scoped(self, actor, sql, *, unset=False):
        """``sql`` read in ``actor``'s own plx.sql transaction (role, door, settings)."""
        tool = self.tool()
        with mock.patch.object(ts, "_people_tag", return_value=self.tag):
            conn, scope = tool._reader(actor)
            extra = tool._comms_settings(scope, actor)
            if unset:
                extra = {k: "" if k == "plx.reader_people" else None for k in extra}
                extra = {k: v for k, v in extra.items() if v is not None}
            door = ts.Door(ts.reader_grant(scope, full=tool._full(actor)))
            with ts._lent(conn) as pg:
                return ts.scoped_read(pg, door, lambda p: p.execute(sql).fetchall(), 0,
                                      extra=extra)

    def test_a_restricted_reader_calling_the_functions_sees_only_its_own_rows(self):
        from operating.pg import comms_search
        g = sql_views.guarded_schema()
        q = comms_search.tsquery("note")
        calls = (f"SELECT unnest({g}.narrow('emails', 'subject', '~~*', '%note%', NULL, NULL, "
                 "NULL))",
                 f"SELECT unnest({g}.narrow('emails', 'domains', '&&', "
                 "ARRAY['vendor.example', 'outside.example'], NULL, NULL, NULL))",
                 f"SELECT unnest({g}.mentions('emails', {sql_views._literal(q)}::tsquery))")
        everyone = set()
        for actor in READERS:
            mine = self.handles(actor)
            for call in calls:
                with self.subTest(actor=sorted(actor.principals), call=call):
                    got = {r[0] for r in self.scoped(actor, call)}
                    self.assertTrue(got, call)
                    self.assertLessEqual(got, mine)
                    everyone |= got
        # the narrowest reader gets fewer than all readers together: the door decided it
        self.assertLess({r[0] for r in self.scoped(tmp.NARROW, calls[0])}, everyone)
        # within: only among the handles given (an earlier condition's)
        some = sorted({r[0] for r in self.scoped(tmp.OWNER, calls[0])})[:2]
        inside = {r[0] for r in self.scoped(tmp.OWNER, calls[0].replace(
            "NULL, NULL, NULL", "NULL, NULL, " + sql_views._literal("{" + ",".join(
                '"' + h + '"' for h in some) + "}") + "::text[]"))}
        self.assertEqual(inside, set(some))
        # the settings unset: nothing (the guarded view's own fail-closed rule)
        for call in calls:
            with self.subTest(unset=call):
                try:
                    got = self.scoped(tmp.OWNER, call, unset=True)
                except Exception:   # noqa: BLE001 - a refused read is closed too
                    got = []
                self.assertEqual({r[0] for r in got} - {None}, set())
        # the model cannot call narrow: only mentions is on the checker's list
        with mock.patch.object(ts, "_people_tag", return_value=self.tag):
            out = self.tool().call("plx.sql", {"sql": "SELECT narrow('emails', 'subject', "
                                               "'~~*', '%note%', NULL, NULL, NULL)"},
                                   tmp.OWNER)
        self.assertEqual(out["error"]["code"], "invalid_sql", out)

    def test_mentions_finds_what_plx_search_finds_old_way_and_through_the_sidecar(self):
        import psycopg
        words = ("agreed", "note", "samples")
        for phase in ("old way", "sidecar"):
            if phase == "sidecar":
                self.comm_text.build(self.dsn, views=["emails"], log=lambda *a, **k: None)
                with psycopg.connect(self.dsn, autocommit=True) as pg:
                    self.assertTrue(pg.execute("SELECT count(*) FROM biz.comm_text WHERE "
                                               "view = 'emails'").fetchone()[0])
                    pg.execute("GRANT SELECT ON ALL TABLES IN SCHEMA biz TO plx_api")
            for actor in READERS:
                for word in words:
                    with self.subTest(phase=phase, actor=sorted(actor.principals), word=word):
                        rows, sent = self.run_sql(
                            actor, f"SELECT handle FROM emails WHERE handle = ANY("
                                   f"mentions('emails', '{word}'))")
                        self.assertNotIn("mentions(", sent[0])   # read once, a constant
                        got = {json.loads(r)[0] for r in rows}
                        self.assertEqual(got, self.found(actor, query=word))
        rows, _ = self.run_sql(tmp.OWNER, "SELECT handle FROM emails WHERE handle = ANY("
                                          "mentions('emails', 'agreed'))")
        self.assertTrue(rows)

    def test_mentions_is_refused_under_a_replay_of_a_past_moment(self):
        import datetime as dt
        with mock.patch.object(ts, "_people_tag", return_value=self.tag), \
                mock.patch.object(ts, "_ceiling",
                                  return_value=dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)):
            out = self.tool().call("plx.sql", {"sql": "SELECT handle FROM emails WHERE handle "
                                               "= ANY(mentions('emails', 'note'))"}, tmp.OWNER)
        self.assertEqual(out.get("error", {}).get("code"), "not_ready", out)

    def test_a_malformed_mentions_call_is_refused(self):
        bad = ("SELECT handle FROM emails WHERE handle = ANY(mentions('emails', subject))",
               "SELECT handle FROM emails WHERE handle = ANY(mentions('records', 'note'))",
               "SELECT handle FROM emails WHERE handle = ANY(mentions('emails', '!!!'))",
               "SELECT handle FROM emails WHERE handle = ANY(mentions('emails'))")
        for sql in bad:
            with self.subTest(sql=sql), \
                    mock.patch.object(ts, "_people_tag", return_value=self.tag):
                out = self.tool().call("plx.sql", {"sql": sql}, tmp.OWNER)
                self.assertEqual(out.get("error", {}).get("code"), "invalid_sql", out)


class RewriteLeavesAlone(unittest.TestCase):
    """Shapes whose rows a narrowing could change are sent exactly as written."""
    IX = narrowing.Indexed(frozenset({("emails", "subject"), ("emails", "said")}),
                           frozenset({("emails", "domains")}), True, True)

    def test_unsafe_shapes_are_sent_as_written(self):
        for sql in (
                # a CTE named like the view: its rows are not the view's
                "WITH emails AS (SELECT handle, lower(subject) AS subject FROM emails) "
                "SELECT handle FROM emails WHERE subject ILIKE '%x%'",
                # the AND inside a CASE is no condition of the WHERE
                "SELECT handle FROM emails WHERE CASE WHEN mailbox = 'a' AND subject ILIKE "
                "'%x%' THEN true ELSE false END",
                # a AND b OR c is (a AND b) OR c
                "SELECT handle FROM emails WHERE subject ILIKE '%x%' AND said ILIKE '%y%' "
                "OR mailbox = 'a'",
                # two FROM items: an unqualified column is not bound to a view
                "SELECT e.handle FROM emails e, unnest(e.records) r WHERE subject ILIKE '%x%'",
                # a column alias list renames the view's columns
                "SELECT handle FROM emails AS e(a, b) WHERE e.subject ILIKE '%x%'",
                # no index serves the column; a column compared with a column
                "SELECT handle FROM emails WHERE thread ILIKE '%x%'",
                "SELECT handle FROM emails WHERE subject ILIKE said"):
            with self.subTest(sql=sql):
                self.assertEqual(narrowing.rewrite(sql, self.IX, "biz_sql"), sql)

    def test_a_window_and_each_condition_are_kept_beside_the_lookup(self):
        sql = ("SELECT handle FROM emails WHERE received_at >= '2026-07-14' AND "
               "(subject ILIKE '%a%' OR said ~* 'b') AND domains && ARRAY['x.com']")
        out = narrowing.rewrite(sql, self.IX, "biz_sql")
        self.assertTrue(out.startswith("SELECT handle FROM emails WHERE (received_at >= "
                                       "'2026-07-14' AND (subject ILIKE '%a%' OR said ~* 'b') "
                                       "AND domains && ARRAY['x.com']) AND "), out)
        self.assertEqual(out.count("biz_sql.narrow("), 3, out)
        self.assertEqual(out.count("'2026-07-14'::timestamptz"), 3, out)

    def test_an_item_with_a_pushed_array_condition_is_sent_as_written(self):
        ix = narrowing.Indexed(self.IX.text, self.IX.array, True, True, pushed=True)
        for sql in (
                "SELECT handle FROM emails WHERE received_at >= '2026-07-14' AND "
                "(subject ILIKE '%a%' OR said ~* 'b') AND domains && ARRAY['x.com']",
                "SELECT handle FROM emails WHERE (domains && ARRAY['x.com'] AND subject "
                "ILIKE '%a%') OR domains @> ARRAY['y.com']",
                # a lateral's array condition on the outer row: read by the index per row
                "WITH c(h) AS (VALUES ('x')) SELECT * FROM c CROSS JOIN LATERAL (SELECT * "
                "FROM emails e WHERE e.domains @> ARRAY[c.h] AND e.subject ILIKE ANY "
                "(ARRAY['%a%', '%b%']) ORDER BY e.received_at DESC LIMIT 1) e"):
            with self.subTest(sql=sql):
                self.assertEqual(narrowing.rewrite(sql, ix, "biz_sql"), sql)
        # a text condition alone, or OR-ed with an array one, is still looked up
        for sql, n in (("SELECT handle FROM emails WHERE subject ILIKE '%a%'", 1),
                       ("SELECT handle FROM emails WHERE domains && ARRAY['x.com'] OR "
                        "subject ILIKE '%a%'", 2)):
            with self.subTest(sql=sql):
                self.assertEqual(narrowing.rewrite(sql, ix, "biz_sql").count(
                    "biz_sql.narrow("), n)


class _FakeCursor:
    def __init__(self, cols, rows):
        self.description = [(c,) for c in cols]
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class NestedSeqScanPlanGuardTests(unittest.TestCase):
    def test_switches_to_hash_join_on_nested_loop_seq_scan_and_restores_on_non_equijoin(self):
        from operating import ontology_tools_sql_narrow as narrow

        bad_plan = [{
            "Plan": {
                "Node Type": "Nested Loop",
                "Total Cost": 34718.5,
                "Plans": [
                    {"Node Type": "Subquery Scan", "Total Cost": 1876.8, "Plan Rows": 1},
                    {"Node Type": "Seq Scan", "Relation Name": "sales_invoice_lines", "Total Cost": 32792.9},
                ],
            }
        }]
        hash_plan = [{
            "Plan": {
                "Node Type": "Hash Join",
                "Total Cost": 34699.9,
                "Plans": [
                    {"Node Type": "Seq Scan", "Relation Name": "sales_invoice_lines", "Total Cost": 32792.9},
                    {"Node Type": "Hash", "Total Cost": 1876.8},
                ],
            }
        }]
        disabled_plan = [{
            "Plan": {
                "Node Type": "Nested Loop",
                "Total Cost": 10000034724.6,
                "Plans": [
                    {"Node Type": "Subquery Scan", "Total Cost": 1876.8},
                    {"Node Type": "Seq Scan", "Relation Name": "sales_invoice_lines", "Total Cost": 32792.9},
                ],
            }
        }]
        self.assertTrue(narrow.has_nested_seq_scan(bad_plan[0]["Plan"]))
        self.assertFalse(narrow.has_nested_seq_scan(hash_plan[0]["Plan"]))

        class _FakeExplainPG:
            def __init__(self, alt):
                self.alt = alt
                self.stmts: list[str] = []

            def execute(self, sql, params=None):
                self.stmts.append(sql)
                return _FakeCursor(["QUERY PLAN"], [(self.alt,)])

        pg_ok = _FakeExplainPG(hash_plan)
        got = narrow.avoid_nested_seq_scan(pg_ok, "SELECT 1", bad_plan)
        self.assertEqual(got, hash_plan)
        self.assertEqual(pg_ok.stmts[0], "SET LOCAL enable_nestloop = off")
        self.assertNotIn("SET LOCAL enable_nestloop = on", pg_ok.stmts)

        pg_fallback = _FakeExplainPG(disabled_plan)
        got2 = narrow.avoid_nested_seq_scan(pg_fallback, "SELECT 1", bad_plan)
        self.assertEqual(got2, bad_plan)
        self.assertIn("SET LOCAL enable_nestloop = off", pg_fallback.stmts)
        self.assertIn("SET LOCAL enable_nestloop = on", pg_fallback.stmts)


if __name__ == "__main__":
    unittest.main()
