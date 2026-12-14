"""The business views' ``Rel*`` cells made from the source systems' own rows
(``operating.pg.raw_cells``, ``business_views.Reader.records``) instead of ``value_cells``: the
same records and cells (values, numbers, field paths, capture times, markings with the row's
marks, lineage) as the stored read where both hold the same row; the raw row's value where
the stored copy is behind it; no cell where the projection writes none; a type the raw rows
cannot be read for is read stored and said. End to end: ``gl_postings`` built both ways holds
the same rows, access classes and column classes. Evidence: isolated-fixture (a throwaway
Postgres, a store and a source mirror made here)."""
from __future__ import annotations

import copy
import hashlib
import re
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from ontology.project import object_id_of
from operating import ontology_tools as ot
from operating.pg import business_views as bv
from operating.pg import raw_cells
from operating.pg import raw_sources as rs
from tests import test_ontology_tools_evidence as ev

GL, ACCT = "sage.gl_pjd", "sage.gl_account"
GL_COLS = ["_sage_pk", "jrnldate", "docdate", "transamt", "hcurncode", "scurnamt", "scurncode",
           "fiscalyr", "fiscalperd", "acctid", "srceledger", "srcetype", "batchnbr",
           "entrynbr", "postingseq", "jnldtldesc", "jnldtlref", "transnbr", "extra"]
ACCT_COLS = ["acctid", "acctdesc"]
KEYS = {GL: ["_sage_pk"], ACCT: ["acctid"], "sage.gl_batch": ["id"], "sage.gl_post": ["id"],
        "sage.gl_acgrp": ["id"]}
COLUMNS = {GL: GL_COLS, ACCT: ACCT_COLS, "sage.gl_batch": ["id", "amt"],
           "sage.gl_acgrp": ["id", "name"]}
FINANCE = {"transamt", "scurnamt", "jnldtldesc", "jnldtlref"}   # property markings
PAY = '["finance","pii"]'   # a payroll line's row marks (its version's markings)
REFRESHED = "2026-12-10T10:00:00Z"   # the source rows the raw copy holds were read then
CAPTURED = "2026-12-01T00:00:00Z"    # the store's statements, before that
LATER = "2026-12-11T09:00:00Z"       # a statement the store recorded after the copy's read


def _prop(name, value_type="text", parser="as_is", binding="gen." + GL, marks=()):
    out = {"name": name, "value_type": value_type,
           "sources": [{"binding": binding, "path": name, "parser": parser}]}
    if marks:
        out["markings"] = list(marks)
    return out


def _rel_type(tid, relation, props, key=None, bid=None):
    return {"id": tid, "description": f"Fixture {tid}.", "availability": {"state": "served"},
            "bindings": [{"id": bid or f"gen.{relation}", "source": "portal_api",
                          "relation": relation, "key": key or KEYS[relation]}],
            "properties": props, "display": [], "evidence": ev.EVIDENCE}


GL_PROPS = [_prop(c if c != "_sage_pk" else "_sage_pk",
                  marks=("finance",) if c in FINANCE else ()) for c in GL_COLS]
GL_PROPS.append(_prop("transnbr_n", "integer", "integer_text"))   # a typed column read twice
GL_PROPS[-1]["sources"][0]["path"] = "transnbr"
DOMAIN = {
    "format": "plx-ontology-domain/v1", "domain": "rawcells", "origin": "curated",
    "description": "raw cells fixture.",
    "object_types": [
        _rel_type("RelSageGlPjd", GL, GL_PROPS),
        _rel_type("RelSageGlAccount", ACCT, [_prop(c, binding="gen." + ACCT)
                                             for c in ACCT_COLS]),
        # a money value needs a currency and a tax basis no text read gives: read stored
        _rel_type("RelSageGlBatch", "sage.gl_batch",
                  [_prop("amt", "money", binding="gen.sage.gl_batch")]),
        # a record whose cells two statement sources hold: read stored
        _rel_type("RelSageGlAcgrp", "sage.gl_acgrp",
                  [_prop(c, binding="gen.sage.gl_acgrp") for c in ("id", "name")]),
        # a generated type keyed otherwise than the raw copy: its ids name no row
        _rel_type("RelSageGlPjdByAcct", GL, [_prop("acctid", binding="acct.gl_pjd")],
                  key=["acctid"], bid="acct.gl_pjd"),
        # a curated type over the same relation: never a raw read
        _rel_type("PostedLine", GL, [_prop("transamt", binding="cur.gl_pjd")],
                  bid="cur.gl_pjd"),
        # a relation without a raw copy: read stored
        _rel_type("RelSageGlPost", "sage.gl_post", [_prop("x", binding="gen.sage.gl_post")]),
    ],
    "link_types": [{"id": "RelSageGlPjd.gl_account", "from": "RelSageGlPjd",
                    "to": "RelSageGlAccount", "description": "Fixture link.",
                    "name": "gl_account", "cardinality": "N:1",
                    "bindings": [{"kind": "fk", "tier_ceiling": "verified"}]}],
}
CURATED = {"PostedLine"}


class Schema(ot.SchemaView):
    """The fixture schema with the compiled schema's origins: every type generated (one
    record per source row) but the curated ones."""

    @property
    def origin_of_type(self):
        return {t: "curated" if t in CURATED else "generated" for t in self.object_types}


SCHEMA = Schema.from_documents([DOMAIN])


def _key(relation, row):
    return json.dumps({k: row[k] for k in KEYS[relation]}, sort_keys=True,
                      separators=(",", ":"))


def gl_row(n, **over):
    row = {"_sage_pk": f"4213{n}|0477|0000{n}|20", "jrnldate": "20261202",
           "docdate": "20261130", "transamt": f"{n}972.690", "hcurncode": "CAD",
           "scurnamt": f"{n}972.690", "scurncode": "CAD", "fiscalyr": "2026",
           "fiscalperd": "12", "acctid": "2112001      " if n % 2 else "6100", "srceledger": "AP",
           "srcetype": "IN", "batchnbr": "047790", "entrynbr": f"0000{n}",
           "postingseq": "150298", "jnldtldesc": f"Line {n}  ", "jnldtlref": "", "transnbr":
           f"{n}0",
           # an object the source serves (stored as its canonical JSON), and a string that
           # holds JSON text in json.dumps' own layout (stored as the string)
           "extra": {"fmId": str(n), "idbulk": "5"} if n % 3 else '{"fmId": "x", "n": [1, 2]}'}
    row.update(over)
    return row


GL_ROWS = [gl_row(n) for n in range(1, 8)]
GL_ROWS[2]["transnbr"] = "not a number"    # integer_text: a parse problem, no typed cell
GL_ROWS[3]["jnldtlref"] = None             # a source null: a cell holding NULL
ACCT_ROWS = [{"acctid": "2112001      ", "acctdesc": "Accounts payable"},
             {"acctid": "6100", "acctdesc": "Salaries and wages"}]


def mirror(path: Path, tables: dict[str, list[dict]], change: int = 1) -> None:
    """A source mirror holding ``tables`` (what ``raw_sources`` reads of one)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE relation_state (relation TEXT PRIMARY KEY, columns_json TEXT, "
        "key_columns_json TEXT, catalog_entry_json TEXT, last_refresh_at TEXT, row_count INT);"
        "CREATE TABLE relation_change (relation TEXT PRIMARY KEY, n INT);"
        "CREATE TABLE row_current (relation TEXT, key_json TEXT, run_index INT, row_json TEXT, "
        "row_digest TEXT, first_seen_at TEXT, missing_from_source_since TEXT, "
        "deleted_in_source TEXT, PRIMARY KEY (relation, key_json, run_index));")
    for relation, rows in tables.items():
        c.execute("INSERT INTO relation_state VALUES (?, ?, ?, ?, ?, ?)",
                  (relation, json.dumps(COLUMNS[relation]), json.dumps(KEYS[relation]),
                   json.dumps({"since": None}), REFRESHED, len(rows)))
        c.execute("INSERT INTO relation_change VALUES (?, ?)", (relation, change))
        for row in rows:
            text = json.dumps(row)
            c.execute("INSERT INTO row_current VALUES (?, ?, 0, ?, ?, ?, NULL, NULL)",
                      (relation, _key(relation, row), text,
                       hashlib.sha256(text.encode()).hexdigest(), "2026-12-01T00:00:00Z"))
    c.commit()
    c.close()


class Store(ev.Store):
    """The store as the projection writes a ``Rel*`` record: a cell per property whose
    column the row holds (the parsed value; none on a parse problem), markings the type's,
    the property's and the row's (its version's)."""

    def record(self, tid, relation, row, row_marks="[]", at=CAPTURED):
        key = json.loads(_key(relation, row))
        oid = object_id_of(tid, f"gen.{relation}", key)
        handle = (f"api://{relation}/{quote(_key(relation, row), safe='')}"
                  f"@5a1c29f59e06162d-7")
        self.obj(oid, f"api:{relation}", handle, "sage_bronze", markings=row_marks)
        for p in SCHEMA.object_types[tid]["properties"]:
            col = p["sources"][0]["path"]
            if col not in row:
                continue
            value = row[col]
            if isinstance(value, (dict, list)):   # the projection's text of an object
                value = json.dumps(value, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=False)
            if p["value_type"] == "integer":
                if value is not None and not str(value).strip().isdigit():
                    continue   # the projection's parse problem: no cell
            marks = sorted(set(p.get("markings") or ()) | set(json.loads(row_marks)))
            self.conn.execute(
                "INSERT INTO object_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, p["name"], p["value_type"], value, None, None, None, None, None,
                 handle, f"row.{col}", ev._h(handle), "sage_bronze",
                 f"gen.{relation}", p["sources"][0]["parser"], None,
                 "[" + ",".join(f'"{m}"' for m in marks) + "]", at, None))
        return oid


def build_store():
    s = Store()
    ids = {}
    for n, row in enumerate(GL_ROWS, 1):
        if n == 7:   # Sage re-posted it after the copy's read: the store is newer
            ids[n] = s.record("RelSageGlPjd", GL, {**row, "transamt": "7777.000"}, at=LATER)
            continue
        ids[n] = s.record("RelSageGlPjd", GL, row, PAY if row["acctid"] == "6100" else "[]")
    accts = {r["acctid"]: s.record("RelSageGlAccount", ACCT, r) for r in ACCT_ROWS}
    for n, row in enumerate(GL_ROWS, 1):
        s.link(f"ga{n}", "RelSageGlPjd.gl_account", ids[n], accts[row["acctid"]])
    batch = object_id_of("RelSageGlBatch", "gen.sage.gl_batch", {"id": "b1"})
    s.obj(batch, "api:sage.gl_batch", "api://sage.gl_batch/b1@5a1c29f59e06162d-7",
          "sage_bronze")
    s.conn.execute("INSERT INTO object_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (batch, "amt", "money", "5.00", None, None, "CAD", "excl_tax", None,
                    "api://sage.gl_batch/b1@5a1c29f59e06162d-7", "row.amt", ev._h("b1"),
                    "sage_bronze", "gen.sage.gl_batch", "as_is", None, "[]", CAPTURED, None))
    grp = object_id_of("RelSageGlAcgrp", "gen.sage.gl_acgrp", {"id": "g1"})
    gh = "api://sage.gl_acgrp/g1@5a1c29f59e06162d-7"
    s.obj(grp, "api:sage.gl_acgrp", gh, "sage_bronze")
    for prop, value in (("id", "g1"), ("name", "Payroll group")):
        s.conn.execute(
            "INSERT INTO object_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (grp, prop, "text", value, None, None, None, None, None, gh, f"row.{prop}",
             ev._h(f"{gh}|{prop}"), "sage_bronze", "gen.sage.gl_acgrp", "as_is", None, "[]",
             CAPTURED, None))
    ids["grp"] = grp
    s.conn.commit()
    return s, ids


def _cells(rec):
    return {p: [(c.value, None if c.num is None else str(c.num), c.currency, c.field_path,
                 c.recorded_at, c.marks, c.handle, c.unit, c.tax_basis, c.lineage)
                for c in cells] for p, cells in rec.cells.items()}


def _no_extra(rec):
    import dataclasses
    return dataclasses.replace(rec, cells={p: c for p, c in rec.cells.items() if p != "extra"})


def _same(test, raw, stored):
    test.assertEqual(sorted(raw), sorted(stored))
    for oid in stored:
        a, b = stored[oid], raw[oid]
        test.assertEqual((b.binding, b.audience_key, b.handles, b.lineages),
                         (a.binding, a.audience_key, a.handles, a.lineages), oid)
        test.assertEqual(_cells(b), _cells(a), oid)


class RawCells(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg import sql_views
        from operating.pg.migrate import MIGRATIONS_DIR
        from operating.tests import pg_store_mode
        cls.store, cls.ids = build_store()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for name in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                         "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / name).read_text())
            c.execute("INSERT INTO ontology.people_excluded_state (exclusion, built_at, "
                      "objects, handles, covered_ver) VALUES ('fixture', 'now', 0, 0, "
                      "(SELECT COALESCE(MAX(ver), 0) FROM ontology.object_versions))")
        import time
        for attempt in range(5):   # the reader role is the cluster's: modules may race
            try:
                sql_views.install(cls.dsn)
                break
            except psycopg.errors.InternalError:
                time.sleep(0.5 * (attempt + 1))
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "0128_raw_sources.sql").read_text())
            c.execute(f"GRANT {raw_cells.READER_ROLE} TO CURRENT_USER")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state = Path(cls.tmp.name)
        cls.raw_rows = {GL: copy.deepcopy(GL_ROWS), ACCT: copy.deepcopy(ACCT_ROWS)}
        # a row the store's copy is behind (Sage re-posted the amount), a row the source
        # no longer serves (the store still holds its record)
        cls.raw_rows[GL][4]["transamt"] = "5000.000"
        del cls.raw_rows[GL][5]
        cls.raw_rows["sage.gl_batch"] = [{"id": "b1", "amt": "5.00"}]
        cls.raw_rows["sage.gl_acgrp"] = [{"id": "g1", "name": "Payroll group"}]
        mirror(cls.state / rs.MIRROR, cls.raw_rows)
        rs.sync(cls.dsn, cls.state, workers=1, pressure=0)
        # the copy of sage.gl_pjd says which captured version each row is (``_capture``, the
        # mirror's capture id): every row the version the store holds (7), but the line
        # Sage re-posted, a later capture (9)
        moved = _key(GL, GL_ROWS[4])
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            table = c.execute("SELECT store_table FROM raw_store.relations WHERE relation = "
                              "%s", (GL,)).fetchone()[0]
            c.execute(f'ALTER TABLE raw_store."{table}" ADD COLUMN _capture bigint')
            c.execute(f'UPDATE raw_store."{table}" SET _capture = CASE WHEN _key = %s '
                      "THEN 9 ELSE 7 END", (moved,))
            body = c.execute("SELECT pg_get_viewdef('sage.gl_pjd'::regclass)").fetchone()[0]
            body = re.sub(r"\s+FROM\s", ", t._capture\n   FROM ", body, count=1)
            c.execute(f"CREATE OR REPLACE VIEW sage.gl_pjd WITH (security_barrier) AS {body}")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def reader(self):
        from operating.pg.sqlite_compat import PgCompatConnection
        conn = PgCompatConnection(self.dsn)
        self.addCleanup(conn.close)
        return bv.Reader(conn, SCHEMA)

    def test_cells_are_the_stored_cells_where_the_rows_agree(self):
        rd = self.reader()
        props = [p["name"] for p in GL_PROPS]
        for include_empty in (False, True):
            raw = rd.records("RelSageGlPjd", props, include_empty=include_empty)
            stored = rd.stored_records("RelSageGlPjd", props, include_empty=include_empty)
            moved, gone = self.ids[5], self.ids[6]
            # a served object reads as its served JSON text (below), not the canonical form
            # the store wrote
            _same(self, {k: _no_extra(v) for k, v in raw.items() if k not in (moved, gone)},
                  {k: _no_extra(v) for k, v in stored.items() if k not in (moved, gone)})
        self.assertEqual(rd.raw.why["RelSageGlPjd"], "")
        # the record the store holds newer than the copy keeps its stored cells
        self.assertEqual(raw[self.ids[7]].cell("transamt").value, "7777.000")
        self.assertEqual(rd.raw.newer["RelSageGlPjd"], 1)
        self.assertIn("1 records newer in the store", rd.raw.said("RelSageGlPjd"))
        # the row marks ride the version: a payroll line's every cell is finance and pii
        pay = raw[self.ids[2]]
        self.assertEqual({c.marks for cells in pay.cells.values() for c in cells}, {PAY})
        plain = raw[self.ids[1]]
        self.assertEqual(plain.cell("transamt").marks, '["finance"]')
        self.assertEqual(plain.cell("fiscalyr").marks, "[]")
        # typed: its number as the loader stores it; a parse problem is no cell
        self.assertEqual(str(plain.cell("transnbr_n").num), "10")
        self.assertIsNone(raw[self.ids[3]].cell("transnbr_n"))
        self.assertIsNotNone(raw[self.ids[3]].cell("transnbr"))
        # a source null is a cell holding NULL, as stored
        self.assertIsNone(raw[self.ids[4]].cell("jnldtlref").value)
        # padded as served, never trimmed
        self.assertEqual(plain.cell("acctid").value, "2112001      ")
        # text is text: a string holding JSON comes back byte for byte, never parsed; a
        # served object is its served JSON text
        self.assertEqual(raw[self.ids[3]].cell("extra").value, '{"fmId": "x", "n": [1, 2]}')
        self.assertEqual(raw[self.ids[3]].cell("extra").value,
                         stored[self.ids[3]].cell("extra").value)
        self.assertEqual(plain.cell("extra").value, '{"fmId": "1", "idbulk": "5"}')
        # every cell of a row the copy holds at the store's version cites that version
        self.assertEqual({c.handle for cells in plain.cells.values() for c in cells},
                         set(plain.handles))

    def test_raw_row_newer_than_the_stored_copy_wins_and_a_gone_row_has_no_cells(self):
        rd = self.reader()
        raw = rd.records("RelSageGlPjd", ("transamt",), include_empty=True)
        stored = rd.stored_records("RelSageGlPjd", ("transamt",), include_empty=True)
        self.assertEqual(raw[self.ids[5]].cell("transamt").value, "5000.000")
        self.assertEqual(stored[self.ids[5]].cell("transamt").value, "5972.690")
        # it cites the raw row's own version (capture 9), never the store's older one (7)
        old = stored[self.ids[5]].cell("transamt").handle
        new = raw[self.ids[5]].cell("transamt").handle
        self.assertEqual(old.rsplit("-", 1)[1], "7")
        self.assertEqual(new, old.rsplit("-", 1)[0] + "-9")
        self.assertEqual(set(raw[self.ids[5]].handles), {old, new})
        # its record stays (removal is the store's to decide), with no cell
        self.assertEqual(raw[self.ids[6]].cells, {})
        self.assertEqual(raw[self.ids[6]].handles, stored[self.ids[6]].handles)
        self.assertNotIn(self.ids[6], rd.records("RelSageGlPjd", ("transamt",)))

    def test_a_type_the_raw_rows_cannot_be_read_for_is_read_stored_and_said(self):
        rd = self.reader()
        got = rd.records("RelSageGlBatch", ("amt",))
        self.assertEqual(got, rd.stored_records("RelSageGlBatch", ("amt",)))
        self.assertEqual(next(iter(got.values())).cell("amt").currency, "CAD")
        self.assertIn("value type money", rd.raw.why["RelSageGlBatch"])
        two = rd.records("RelSageGlAcgrp", ("id", "name"))
        self.assertEqual(two, rd.stored_records("RelSageGlAcgrp", ("id", "name")))
        self.assertIn("several statement sources", rd.raw.why["RelSageGlAcgrp"])
        # the raw relational types come from the schema and the catalog, never a name: a
        # curated type over a raw relation is no raw read; a generated one whose ids name no
        # row of the copy is read stored, said
        self.assertEqual(rd.records("PostedLine", ("transamt",)),
                         rd.stored_records("PostedLine", ("transamt",)))
        self.assertNotIn("PostedLine", rd.raw.why)
        rd.records("RelSageGlPjdByAcct", ("acctid",))
        self.assertIn("is keyed by ['_sage_pk'], its records by ['acctid']",
                      rd.raw.why["RelSageGlPjdByAcct"])
        rd.records("RelSageGlPost", ("x",))
        self.assertEqual(rd.raw.why["RelSageGlPost"], "no raw copy of sage.gl_post")
        # unknown property shapes fail closed to the stored read
        odd = copy.deepcopy(DOMAIN)
        odd["object_types"][0]["properties"][1]["sources"][0]["parser"] = "made_up"
        m, why = raw_cells.mapping(Schema.from_documents([odd]), "RelSageGlPjd")
        self.assertIsNone(m)
        self.assertIn("parser made_up", why)
        odd = copy.deepcopy(DOMAIN)
        odd["object_types"][0]["properties"][1]["sources"][0]["when"] = [{"path": "x"}]
        self.assertIsNone(raw_cells.mapping(Schema.from_documents([odd]), "RelSageGlPjd")[0])
        # a schema that does not say which types it generated maps none
        self.assertIsNone(raw_cells.mapping(ot.SchemaView.from_documents([DOMAIN]),
                                            "RelSageGlPjd")[0])

    def test_gl_postings_built_from_raw_rows_equals_the_stored_build(self):
        import psycopg

        def rows():
            with psycopg.connect(self.dsn) as c:
                cols = [r[0] for r in c.execute(
                    "SELECT column_name FROM information_schema.columns WHERE "
                    "table_schema = 'biz' AND table_name = 'gl_postings' ORDER BY 1")]
                got = c.execute(f"SELECT {', '.join(cols)} FROM biz.gl_postings "
                                "ORDER BY handle").fetchall()
                return [dict(zip(cols, r)) for r in got]

        def said():
            with psycopg.connect(self.dsn) as c:
                return c.execute("SELECT notes->'rel_reads' FROM biz.state WHERE view = "
                                 "'gl_postings'").fetchone()[0]

        with mock.patch.object(raw_cells.RawCells, "_catalog", return_value={}):
            bv.build(self.dsn, ["gl_postings"], schema=SCHEMA, as_of=bv.today())
        stored = rows()
        self.assertEqual(said(), {"RelSageGlPjd": "no raw copy of sage.gl_pjd",
                                  "RelSageGlAccount": "no raw copy of sage.gl_account"})
        bv.build(self.dsn, ["gl_postings"], schema=SCHEMA, as_of=bv.today())
        raw = rows()
        self.assertEqual(said(), {
            "RelSageGlPjd": "raw (copy as of 2026-12-10T10:00:00Z; 1 records newer in the "
                            "store read from value_cells)",
            "RelSageGlAccount": "raw (copy as of 2026-12-10T10:00:00Z; cites versions: the "
                                "copy has no capture ids)"})
        self.assertEqual(len(stored), len(GL_ROWS))
        moved = next(r["handle"] for r in stored if r["entry_number"] == "00005")
        gone = next(r["handle"] for r in stored if r["entry_number"] == "00006")
        self.assertEqual([r for r in raw if r["handle"] not in (moved, gone)],
                         [r for r in stored if r["handle"] not in (moved, gone)])
        # the access and column classes of the payroll lines are the stored build's
        pay = [r for r in raw if r["account_description"] == "Salaries and wages"
               and r["handle"] != gone]
        self.assertTrue(pay)
        by = {r["handle"]: r for r in stored}
        for r in pay:
            self.assertEqual((r["access_class"], r["col_class"]),
                             (by[r["handle"]]["access_class"], by[r["handle"]]["col_class"]))
        new = next(r for r in raw if r["handle"] == moved)
        self.assertEqual(str(new["amount"]), "5000.000")


if __name__ == "__main__":
    unittest.main()
