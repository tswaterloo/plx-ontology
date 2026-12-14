"""Rel* records and their links read from the source systems' own rows (``operating.rel_rows``,
owner 12-14: the Rel* mirror rows of records / record_links / lineage go), at the boundary a
reader meets: ``plx.sql {"chain": ...}`` (the record card is its one-hop read) over a real
source copy (``raw_sources.sync`` into the generic fixture's Postgres, the committed marking
rules, the reader's door).

Checked: a header's lines are found from the lines' own key cells and a line's header from its
own, every one once at N = 1, 10, 60 (none lost, none twice); a key written "1.0" is the key 1
(the projection's integer_id rule); an N:1 key naming two headers is listed at the lead tier
and not walked; a row the source no longer holds is no record and no link; a link's business
end is shown only to a reader whose records show it; a reader the source table is not open to
is told so; the Rel* mirror rows' links are never read (a stored link of a computed type is not
shown). Also: the loose lookup key is the same in SQL and Python and every declared compare
mode's value shares it with its cell; what stays in records is exactly what a stored link or a
named reader needs. Evidence label: isolated-fixture."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from operating import ontology_tools_sql as ts
from operating import rel_rows
from operating.pg import raw_sources as rs
from operating.tests import test_generic_views as tgv
from operating.tests.test_generic_views import FULL, NOBODY, OPS, TAG, Fixture, obj

IBH, IBD, CUST = "sage.ar_ibh", "sage.ar_ibd", "sage.ar_customer"
COLUMNS = {IBH: ["_sage_pk", "cntbtch", "cntitem", "idcust", "idinvc"],
           IBD: ["_sage_pk", "cntbtch", "cntitem", "cntline"],
           CUST: ["idcust", "namecust"]}
KEYS = {IBH: ["_sage_pk"], IBD: ["_sage_pk"], CUST: ["idcust"]}
CUSTOMER = f"api://{CUST}/x@0000000000000001-1"   # the C1 customer record's handle


def _key(relation, row):
    return json.dumps({k: row[k] for k in KEYS[relation]}, sort_keys=True,
                      separators=(",", ":"))


def handle(relation, row):
    return rs.source_key(relation, _key(relation, row))


HEADERS = {n: {"_sage_pk": f"1|{i}", "cntbtch": 1, "cntitem": i, "idcust": "C1   ",
               "idinvc": f"IN{i}"} for i, n in enumerate((1, 10, 60), start=1)}
TWINS = [{"_sage_pk": f"2|1{x}", "cntbtch": 2, "cntitem": 1, "idcust": "C9", "idinvc": f"T{x}"}
         for x in "ab"]
# a customer whose code Sage serves as a string of digits: its record id keeps the string
DIGITS = {"_sage_pk": "3|1", "cntbtch": 3, "cntitem": 1, "idcust": "1001", "idinvc": "D1"}
# a header with two lines, one of them an excluded person's row (the people rule: owner only)
PEOPLE = {"_sage_pk": "4|1", "cntbtch": 4, "cntitem": 1, "idcust": "C9", "idinvc": "P1"}
PEOPLE_LINES = [{"_sage_pk": f"4|1|{k}", "cntbtch": 4, "cntitem": 1, "cntline": k}
                for k in range(2)]
LINES = [{"_sage_pk": f"1|{i}|{k}", "cntbtch": "1.0" if (n, k) == (10, 0) else 1, "cntitem": i,
          "cntline": k} for i, n in enumerate((1, 10, 60), start=1) for k in range(n)]
GONE = {"_sage_pk": "1|1|99", "cntbtch": 1, "cntitem": 1, "cntline": 99}
TO_TWINS = {"_sage_pk": "2|1|1", "cntbtch": 2, "cntitem": 1, "cntline": 1}


def mirror(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE relation_state (relation TEXT PRIMARY KEY, columns_json TEXT, "
        "key_columns_json TEXT, catalog_entry_json TEXT, last_refresh_at TEXT, row_count INT);"
        "CREATE TABLE relation_change (relation TEXT PRIMARY KEY, n INT);"
        "CREATE TABLE row_current (relation TEXT, key_json TEXT, run_index INT, row_json TEXT, "
        "row_digest TEXT, first_seen_at TEXT, missing_from_source_since TEXT, "
        "deleted_in_source TEXT, PRIMARY KEY (relation, key_json, run_index));")
    rows = {IBH: [*HEADERS.values(), *TWINS, DIGITS, PEOPLE],
            IBD: [*LINES, GONE, TO_TWINS, *PEOPLE_LINES],
            CUST: [{"idcust": "C1", "namecust": "Cee One"}, {"idcust": "1001", "namecust": "Digits"}]}
    for relation, got in rows.items():
        c.execute("INSERT INTO relation_state VALUES (?, ?, ?, ?, ?, ?)",
                  (relation, json.dumps(COLUMNS[relation]), json.dumps(KEYS[relation]),
                   json.dumps({"since": None}), "2026-12-10T10:00:00Z", len(got)))
        c.execute("INSERT INTO relation_change VALUES (?, 1)", (relation,))
        for row in got:
            text = json.dumps(row)
            c.execute("INSERT INTO row_current VALUES (?, ?, 0, ?, ?, ?, ?, NULL)",
                      (relation, _key(relation, row), text,
                       hashlib.sha256(text.encode()).hexdigest(), "2026-12-01T00:00:00Z",
                       "2026-12-05T00:00:00Z" if row is GONE else None))
    c.commit()
    c.close()


_BUILD = tgv.build


def build_with_customer():
    s, ids = _BUILD()
    # the business end of the headers' customer link: a finance-marked record (OPS lacks it)
    c1 = obj(s, "Customer", "portal.sage_ar_customer", '{"idcust":"C1"}', {"name": "Cee One"},
             markings='["finance"]', handle=CUSTOMER)
    obj(s, "Customer", "portal.sage_ar_customer", '{"idcust":"1001"}', {"name": "Digits"},
        handle=f"api://{CUST}/d@0000000000000001-1")
    # a stored mirror link of a computed type: never read (the mirror rows go)
    stale = obj(s, "Customer", "portal.app_customer", "stale1", {"name": "Stale Co"})
    s.link("stale", "RelSageArIbh.customer", stale, c1, "verified")
    s.conn.commit()
    return s, ids


class RelRowsThroughTheDoor(Fixture, unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        with mock.patch.object(tgv, "build", build_with_customer):
            super().setUpClass()
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "0128_raw_sources.sql").read_text())
            c.execute((MIGRATIONS_DIR / "0134_link_key.sql").read_text())
            c.execute((MIGRATIONS_DIR / "0136_link_candidates.sql").read_text())
            c.execute("INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, "
                      "reason) VALUES (%s, %s, 'participant')",
                      (handle(IBD, PEOPLE_LINES[1]) + "@5a1c29f59e06162d-7",
                       cls.ids["excluded"]))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state = Path(cls.tmp.name)
        (cls.state / rs.MIRROR).parent.mkdir(parents=True, exist_ok=True)
        mirror(cls.state / rs.MIRROR)
        got = rs.sync(cls.dsn, cls.state, workers=1, pressure=0)
        assert not [r.error for r in got if r.error], got

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        ts._RAW_CATALOG[:] = [None, 0.0]

    def chain(self, start, actor=FULL, hops=1, owner=False):
        full = (lambda base, a: TAG if a is FULL else "")
        with mock.patch("operating.pg.people_excluded.full_reader", full):
            return ts.SqlTool(self.base(owner)).call("plx.sql", {"chain": start, "hops": hops},
                                                     actor)

    @staticmethod
    def rows(out):
        text = lambda v: v["untrusted_text"] if isinstance(v, dict) else v  # noqa: E731
        return [{k: str(v) for k, v in zip(out["columns"], [text(c) for c in r["cells"]])}
                for r in out["rows"]]

    def test_a_headers_lines_are_found_from_their_own_keys_every_one_once(self):
        for n, head in HEADERS.items():
            out = self.chain(handle(IBH, head))
            self.assertNotIn("error", out, out)
            got = [r for r in self.rows(out) if r["link_type"] == "RelSageArIbd.invoice_entry"]
            self.assertEqual(len(got), n, (n, out.get("note")))
            self.assertEqual({r["direction"] for r in got}, {"in"})
            want = {handle(IBD, x) for x in LINES if x["cntitem"] == head["cntitem"]}
            self.assertEqual({r["handle"] for r in got}, want)   # "1.0" is the key 1
            self.assertEqual(out["chain"]["reached"].get("RelSageArIbd"), n)
            self.assertNotIn(handle(IBD, GONE), json.dumps(out))   # gone: no row, no link

    def test_a_lines_header_and_the_headers_customer_two_hops_out(self):
        line = LINES[0]
        out = self.chain(handle(IBD, line), hops=2)
        got = {(r["hop"], r["link_type"], r["direction"], r["type"], r["known"].lower())
               for r in self.rows(out) if r["hop"] != "0"}
        self.assertIn(("1", "RelSageArIbd.invoice_entry", "out", "RelSageArIbh", "true"), got)
        self.assertIn(("2", "RelSageArIbh.customer", "out", "Customer", "true"), got)
        start = self.rows(out)[0]
        self.assertEqual((start["hop"], start["type"], start["handle"]),
                         ("0", "RelSageArIbd", handle(IBD, line)))

    def test_a_customer_code_of_digits_names_its_record(self):
        got = [(r["type"], r["label"]) for r in self.rows(self.chain(handle(IBH, DIGITS)))
               if r["link_type"] == "RelSageArIbh.customer"]
        self.assertEqual(got, [("Customer", "Digits")])

    def test_a_key_naming_two_headers_is_a_lead_listed_and_not_walked(self):
        out = self.chain(handle(IBD, TO_TWINS), hops=2)
        hop1 = [r for r in self.rows(out) if r["hop"] == "1"]
        self.assertEqual(sorted(r["handle"] for r in hop1), sorted(handle(IBH, t) for t in TWINS))
        self.assertEqual({r["tier"] for r in hop1}, {"lead"})
        self.assertEqual([r for r in self.rows(out) if r["hop"] == "2"], [])
        self.assertEqual(out["chain"]["guess_links_listed_not_walked"], 2)

    def test_the_business_end_is_shown_only_to_a_reader_whose_records_show_it(self):
        head = HEADERS[1]
        full = [r for r in self.rows(self.chain(handle(IBH, head)))
                if r["link_type"] == "RelSageArIbh.customer"]
        self.assertEqual([(r["type"], r["label"]) for r in full], [("Customer", "Cee One")])
        ops = self.chain(handle(IBH, head), OPS)   # reads the header's table, not finance
        self.assertNotIn("error", ops, ops)
        self.assertEqual([r["link_type"] for r in self.rows(ops) if r["hop"] == "1"],
                         ["RelSageArIbd.invoice_entry"])   # its line; never the customer
        self.assertNotIn("Cee One", json.dumps(ops))
        nobody = self.chain(handle(IBH, head), NOBODY)
        self.assertTrue("error" in nobody or "not this reader" in nobody.get("note", ""),
                        nobody)
        self.assertNotIn("IN1", json.dumps(nobody))

    def test_an_excluded_persons_row_stays_hidden_and_names_no_link(self):
        lines = lambda out: sorted(r["handle"] for r in self.rows(out)  # noqa: E731
                                   if r["link_type"] == "RelSageArIbd.invoice_entry")
        mine, theirs = handle(IBD, PEOPLE_LINES[0]), handle(IBD, PEOPLE_LINES[1])
        self.assertEqual(lines(self.chain(handle(IBH, PEOPLE))), [mine])
        self.assertNotIn(theirs, json.dumps(self.chain(handle(IBH, PEOPLE))))
        self.assertEqual(lines(self.chain(handle(IBH, PEOPLE), owner=True)),
                         sorted([mine, theirs]))   # the owner's alone
        hidden = self.chain(theirs)
        self.assertTrue("error" in hidden or theirs not in json.dumps(hidden["rows"]), hidden)

    def test_an_undo_run_twice_restores_each_removed_row_once(self):
        """``tools/rel_mirror_removal.py``: the dump holds every row that goes; undo puts them
        back by each table's key, so a second undo changes nothing."""
        import psycopg
        from tools import rel_mirror_removal as rm
        counts = ("SELECT (SELECT count(*) FROM biz.records WHERE type = 'MCTask'), "
                  "(SELECT count(*) FROM biz.record_links WHERE from_type = 'MCTask' OR "
                  "to_type = 'MCTask'), (SELECT count(*) FROM biz.lineage l JOIN biz.records r "
                  "ON l.view = 'records' AND l.handle = r.handle WHERE r.type = 'MCTask')")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(rm, "removable", lambda: ["MCTask"]):
            with psycopg.connect(self.dsn, autocommit=True) as c:
                before = c.execute(counts).fetchone()
            self.assertGreater(before[0], 0)
            got = rm.dump(self.dsn, Path(tmp) / "d")
            self.assertEqual(got["tables"]["records"]["rows"], before[0])
            with psycopg.connect(self.dsn, autocommit=True) as c:
                for stmt in (   # what apply's build and side deletes drop
                        "DELETE FROM biz.lineage l USING biz.records r WHERE l.view = 'records' "
                        "AND l.handle = r.handle AND r.type = 'MCTask'",
                        "DELETE FROM biz.lineage l USING biz.record_links k WHERE l.view = "
                        "'record_links' AND l.handle = k.handle AND 'MCTask' IN (k.from_type, "
                        "k.to_type)",
                        "DELETE FROM biz.other_records_side x USING biz.records r WHERE "
                        "r.rid = x.rid AND r.type = 'MCTask'",
                        "DELETE FROM biz.record_dates WHERE type = 'MCTask'",
                        "DELETE FROM biz.record_links WHERE 'MCTask' IN (from_type, to_type)",
                        "DELETE FROM biz.records WHERE type = 'MCTask'"):
                    c.execute(stmt)
                self.assertEqual(c.execute(counts).fetchone()[0], 0)
            first = rm.undo(self.dsn, Path(tmp) / "d")
            second = rm.undo(self.dsn, Path(tmp) / "d")
            with psycopg.connect(self.dsn, autocommit=True) as c:
                self.assertEqual(c.execute(counts).fetchone(), before)
        self.assertEqual(first["restored"]["records"], before[0])
        self.assertEqual(set(second["restored"].values()), {0})

    def test_the_row_key_finder_is_no_readers_to_call(self):
        """``link_candidates`` reads the copies themselves (row keys only): a statement a
        model or a person writes cannot run it; the chain's own reads can."""
        full = (lambda base, a: TAG if a is FULL else "")
        with mock.patch("operating.pg.people_excluded.full_reader", full):
            out = ts.SqlTool(self.base()).call("plx.sql", {
                "sql": "SELECT link_candidates('sage__ar_ibh', ARRAY['idcust'], ARRAY['C1'])"},
                FULL)
        self.assertIn("error", out, out)
        self.assertNotIn(_key(IBH, HEADERS[1]), json.dumps(out))

    def test_a_stored_mirror_link_of_a_computed_type_is_never_read(self):
        out = self.chain(CUSTOMER)
        got = [r for r in self.rows(out) if r["link_type"] == "RelSageArIbh.customer"]
        # the three C1 headers, found from their own idcust cells (the twins name C9)
        self.assertEqual(sorted(r["handle"] for r in got),
                         sorted(handle(IBH, h) for h in HEADERS.values()))
        self.assertNotIn("Stale Co", json.dumps(out))


class WithheldKeyCell(unittest.TestCase):
    """A key cell the reader's view reads NULL (withheld from this reader) names no link,
    though the copy's index finds the row (``link_candidates`` reads the stored cell)."""

    def test_a_withheld_key_cell_names_no_link(self):
        cat = rel_rows.catalog()
        rule = next(r for r in cat.rules if r.link_type == "RelSageArIbd.invoice_entry")
        line_key, head_key = '{"_sage_pk":"1|1|0"}', '{"_sage_pk":"1|1"}'
        head = {"_key": head_key, "_sage_pk": "1|1", "cntbtch": "1", "cntitem": "1",
                "_missing_from_source_since": None, "_deleted_in_source": None}

        def read(sql, step):
            if "ar_ibd" in sql:   # the line, its key cells withheld from this reader
                return [{"q": 0, "k": line_key, "row": {"_key": line_key, "_sage_pk": "1|1|0",
                         "cntbtch": None, "cntitem": None}}]
            if "ar_ibh" in sql and "link_candidates" not in sql:
                return [{"b": rule.to.id, "k": head_key, "row": head}]
            return []
        hops = rel_rows.Hops(read, lambda views: {}, lambda types: {}, cat)
        from ontology.project import object_id_of
        rid = object_id_of(rule.to.type, rule.to.id, json.loads(head_key))
        got = hops.edges([rid], lambda ids: {})
        self.assertEqual([e for e in got if e["link_type"] == rule.link_type], [])


class LooseKey(unittest.TestCase):
    """``link_key`` finds every candidate: a cell and its declared compare value share it."""

    def test_every_compare_mode_value_shares_its_cells_key(self):
        from ontology import project
        cat = rel_rows.catalog()
        kinds = sorted({(p.compare, p.kind) for r in cat.rules for p in r.pairs})
        cells = ["1", "0042", "12.0", "+7", " 3137 ", "K18         ", "atla02", "31100-3100-02",
                 "IN00000364 ", "SO-2026-0012", "abc def", "BC-26119A", "V08880"]
        norm = project._default_normalizer()
        checked = 0
        for compare, kind in kinds:
            for cell in cells:
                n, _problem = project._compare_norm(cell, compare, kind, norm)
                if n is None or kind == "petra_po":   # petra_po: see rel_rows.link_key
                    continue
                self.assertEqual(rel_rows.link_key(cell), rel_rows.link_key(n),
                                 (compare, kind, cell, n))
                checked += 1
        self.assertGreater(checked, 40)

    def test_what_stays_in_records_is_what_a_stored_link_or_a_named_reader_needs(self):
        cat = rel_rows.catalog()
        from ontology.schema import load_schema
        links = load_schema().link_types
        for lid in cat.stored:
            for end in (links[lid]["from"], links[lid]["to"]):
                if end.startswith(rel_rows.PREFIX):
                    self.assertIn(end, cat.retained, lid)
        self.assertFalse(cat.removable() & set(cat.retained))
        self.assertLessEqual(set(rel_rows.RECORDS_READERS), set(cat.retained))
        self.assertEqual(len({r: r.link_type for r in cat.rules}), len(cat.rules))  # keyable
        self.assertTrue([r for r in cat.rules if r.where])   # row tests among them
        for r in cat.rules:   # a computed link's ends are both read from their raw rows
            self.assertIn(r.frm.id, cat.bindings)
            self.assertIn(r.to.id, cat.bindings)
        self.assertGreater(len(cat.removable()), 400)
        # a record page's members are records of the page type (record_pages.MEMBERS_SQL)
        from operating.pg import record_pages
        for t in rel_rows.PAGE_TYPES:
            self.assertIn(f"x.type = '{t}'", record_pages.MEMBERS_SQL)
        self.assertIn("RelSageApObs", cat.retained)   # a purchase order page's linked rows


class LooseKeySql(Fixture, unittest.TestCase):
    """The SQL function (migration 0134) and its Python twin agree."""

    def test_sql_and_python_agree(self):
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        cells = ["1", "0042", "12.0", "12.50", "+7", " 3137 ", "K18   ", "a-b c", "é1", "",
                 "0", "000", "PO#04821", "x.0.0", None]
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "0134_link_key.sql").read_text())
            got = [c.execute("SELECT plx_ops.link_key(%s)", (x,)).fetchone()[0] for x in cells]
        self.assertEqual(got, [rel_rows.link_key(x) for x in cells])


if __name__ == "__main__":
    unittest.main()
