"""The one version-free rule for record handles (``operating.record_handles``) and the places
that ask "the same record?" with it: a record's linked files, a saved page link, a row's
record, in Python and in Postgres alike (migration 0111's ``plx_ops.record_keys``), and a
source row's key in that form (``raw_sources.source_key``, migration 0131's
``plx_ops.source_key``), by which the Ask finds a source row's mail and files."""
from __future__ import annotations

import unittest
from pathlib import Path

from operating import record_handles as rh
from operating.tests import pg_testdb

PO = "api://public.app_purchase_order/%7B%22id%22%3A%22cm1%22%7D"
OLD, NEW = PO + "@5a1c29f59e06162d-21992", PO + "@5a1c29f59e06162d-157421"
OTHER = "api://public.app_purchase_order/%7B%22id%22%3A%22cm12%22%7D@5a1c29f59e06162d-21992"
SHAPES = [
    OLD, NEW, OTHER, OLD + "#PurchaseOrder:x#total",
    "bc://production/c/purchaseOrders/43a1@ae9590e2cdcedba5-150765",
    "graph-mail://people/person/bob@plx.com", "graph-mail://people/person/bob@other.com",
    "graph-mail://mb/AAk@CQAAABYAAAA%2Fzh#attachment=a1&sha256=ff",
    "m1@0000000000000001-1#a1", "m1@0000000000000002-7#b", "x@y", "@y", "po:1", "",
    PO + "@5A1C29F59E06162D-1", PO + "@5a1c29f59e06162d-0",
]
MIGRATIONS = Path(__file__).resolve().parents[1] / "pg" / "migrations"
# source rows as the Ask reads them (``<schema>.<table>``, ``_key``): ids, numbers, Sage's
# space-padded pipe keys, reserved characters, non-ASCII and every always-safe character
KEYS = ['{"id":"cmv8g1mgn1273702dd4"}', '{"id":100000}', '{"orduniq":"1000449"}',
        '{"_sage_pk":"1556620     |2017120-001  |1"}', '{"id":"a\'b/c%d?e#f@g"}',
        '{"name":"Crème brûlée 日本"}', '{"k":"AZaz09_.-~"}']
MIRROR = [(view, table) for table in ("app_purchase_order", "po_header", "purchase_orders")
          for view in ("portal", "filemaker", "sage")]
CAPTURED = [("bc.purchaseOrders", "production/fbd2ba74-f148-f111-b476-7ced8db443c4/"
             "purchaseOrders/0036c475-f57e-f111-8070-70a8a50a3146", "bc://"),
            ("mission_control.task_events", "live/task_events/TASK-1000~78718", "mc://")]
# no record: another schema, no table, no dot, a key withheld from the reader (NULL)
NO_RECORD = [("public.app_purchase_order", KEYS[0]), ("biz.purchase_orders", KEYS[0]),
             ("portal", KEYS[0]), ("portal.", KEYS[0]), ("", KEYS[0]),
             ("portal.app_purchase_order", None)]


class Rule(unittest.TestCase):
    def test_only_the_version_tail_is_the_version(self):
        self.assertEqual(rh.record_key(OLD), PO)
        self.assertEqual(rh.record_key(NEW), rh.record_key(OLD))
        self.assertNotEqual(rh.record_key(OTHER), rh.record_key(OLD))
        # an '@' that is part of a name is never a version: two people stay two
        self.assertEqual(rh.record_key("graph-mail://people/person/bob@plx.com"),
                         "graph-mail://people/person/bob@plx.com")
        self.assertNotEqual(rh.record_key("graph-mail://people/person/bob@plx.com"),
                            rh.record_key("graph-mail://people/person/bob@other.com"))
        # a fragment names a part of the record: kept, so two parts never collide
        self.assertEqual(rh.record_key(OLD + "#PurchaseOrder:x#total"),
                         PO + "#PurchaseOrder:x#total")
        self.assertNotEqual(rh.record_key("m1@0000000000000001-1#a1"),
                            rh.record_key("m1@0000000000000002-7#b"))
        # not the capture store's grammar (upper-case hex, capture 0, a mail changeKey): kept
        for h in (PO + "@5A1C29F59E06162D-1", PO + "@5a1c29f59e06162d-0",
                  "graph-mail://mb/AAk@CQAAABYAAAA%2Fzh", None, "", "x@y"):
            self.assertEqual(rh.record_key(h), str(h or ""))
        # SQL holding the rule may be ``str.format``-ed by its callers: no braces in it
        self.assertEqual(rh.record_key_sql("x").format(), rh.record_key_sql("x"))
        self.assertEqual(rh.record_keys([OLD, NEW, None, OTHER]),
                         [PO, rh.record_key(OTHER)])


class SourceKey(unittest.TestCase):
    """A source row's key is the key of the handle its capture minted, so a capture linked to
    that row at any version is found by it (``record_keys(records) && ARRAY[source_key(..)]``)."""

    def test_a_source_rows_key_is_its_minted_handles_key(self):
        import json
        from integrations import source_mirror
        from operating.pg import raw_sources
        mirror_of = {view: source for source, view in raw_sources.SYSTEMS.items()}
        for view, table in MIRROR:
            for key in KEYS:
                with self.subTest(view=view, table=table, key=key):
                    minted = source_mirror.make_citation(
                        f"{mirror_of[view]}.{table}", json.loads(key), 21992,
                        "5a1c29f59e06162d")
                    self.assertEqual(raw_sources.source_key(f"{view}.{table}", key),
                                     rh.record_key(minted))
        for relation, key, scheme in CAPTURED:
            with self.subTest(relation=relation):
                got = raw_sources.source_key(relation, key)
                self.assertEqual(got, scheme + key)
                self.assertEqual(got, rh.record_key(scheme + key + "@ae9590e2cdcedba5-2129"))
        for relation, key in NO_RECORD:
            with self.subTest(relation=relation, key=key):
                self.assertIsNone(raw_sources.source_key(relation, key))

    def test_a_keys_relation_is_the_table_its_source_key_was_made_from(self):
        from operating.pg import raw_sources
        for relation, key in [(f"{v}.{t}", k) for v, t in MIRROR for k in KEYS] + \
                [(r, k) for r, k, _s in CAPTURED]:
            with self.subTest(relation=relation, key=key):
                made = raw_sources.source_key(relation, key)
                self.assertEqual(raw_sources.relation_of_key(made), relation)
                # a handle at a version names the same table
                self.assertEqual(raw_sources.relation_of_key(made + "@5a1c29f59e06162d-3"),
                                 relation)
        for other in ("graph-mail://mb/m1@ck#attachment=a1", "sharepoint://d/f1@1", "po:1",
                      "", None, "api://nosuch.t/x", "api://public/x", "bc://x", "mc://live"):
            with self.subTest(other=other):
                self.assertIsNone(raw_sources.relation_of_key(other))

    def test_the_map_says_which_tables_have_documents_never_how_many(self):
        """The Ask's map line of a table whose rows files name says so and how a row's are
        read, with no number (a count goes stale); a table no file names says nothing;
        Assist's map (no ``documents``) is as before."""
        from unittest import mock
        from operating.pg import raw_sources
        with mock.patch.object(raw_sources, "linked_tables",
                               return_value=frozenset({"portal.app_purchase_order"})):
            line = raw_sources.linked_documents_line("portal.app_purchase_order")
            self.assertIn("source_key('portal.app_purchase_order', _key)", line)
            self.assertFalse(any(ch.isdigit() for ch in line))
            self.assertIsNone(raw_sources.linked_documents_line("portal.app_supplier"))
            ask = [x for x in raw_sources.map_lines("portal", documents=True)
                   if x.startswith("portal.app_purchase_order:")]
            self.assertIn(line, ask[0])
            self.assertFalse(any("linked documents" in x
                                 for x in raw_sources.map_lines("portal")))
        # the map file holds table names only
        self.assertTrue(raw_sources.linked_tables())
        self.assertTrue(all(isinstance(t, str) and "." in t
                            for t in raw_sources.linked_tables()))

    def test_only_the_asks_own_host_counts_linked_documents(self):
        """The count runs where the Ask's host set the flag; Assist's hosts never set it."""
        import inspect
        from operating import ontology_tools_sql as ots
        from operator_api import autopilot_context, simple_ask
        self.assertTrue(ots.linked_documents_on({ots.LINKED_DOCUMENTS_ENV: "on"}))
        self.assertFalse(ots.linked_documents_on({}))
        self.assertFalse(ots.linked_documents_on({ots.LINKED_DOCUMENTS_ENV: "1"}))
        self.assertIn("LINKED_DOCUMENTS_ENV", inspect.getsource(simple_ask.host_for))
        self.assertNotIn("LINKED_DOCUMENTS", inspect.getsource(autopilot_context))
        from operating.pg import raw_sources
        said = raw_sources.linked_documents_line(next(iter(raw_sources.linked_tables())),
                                                 keyed=False)
        self.assertIn("_key", said)
        self.assertFalse(any(ch.isdigit() for ch in said))
        # a read that counted nothing carries nothing
        tool = ots.SqlTool(base=object())
        got = {"cols": ["n"], "rows": [[1]], "stopped": False, "built": None,
               "profile": {"rows": 1, "exact": True}, "sources": [],
               "read_at": {"read_from": "primary"}, "views": [], "withheld": {},
               "sp_sql_gated": False, "linked_documents": None}
        from unittest import mock
        with mock.patch.object(tool, "_meanings", return_value={}):
            self.assertNotIn("linked_documents",
                             tool._present("SELECT 1", got, actor="x", started=0.0))
            counted = {"rows_with_key": 3, "rows_with_files": 2}
            self.assertEqual(tool._present("SELECT 1", {**got, "linked_documents": counted},
                                           actor="x", started=0.0)["linked_documents"],
                             counted)

    def test_plx_sql_takes_a_source_table_by_literal_only(self):
        from operating.ontology_tools_identity import ToolError
        from operating.ontology_tools_sql_check import check
        for relation, _key, _scheme in CAPTURED:
            check(f"SELECT a.handle FROM attachments a JOIN {relation} t ON "
                  f"record_keys(a.records) && ARRAY[source_key('{relation}', t._key)]")
        check("SELECT source_key('sage.po_header', _key) FROM sage.po_header")
        # anything but a source system's table as a literal names no record: refused, said
        for bad in ("source_key(t.rel, t._key)", "source_key('public.app_purchase_order', _key)",
                    "source_key('portal', _key)", "source_key('portal.', _key)",
                    "source_key('biz.purchase_orders', _key)", "source_key(_key)",
                    "source_key('portal.app_purchase_order')", "SOURCE_KEY(_key, 'portal.x')"):
            with self.subTest(bad=bad), self.assertRaises(ToolError) as caught:
                check(f"SELECT {bad} FROM portal.app_purchase_order t")
            self.assertIn("source_key('<system>.<table>', _key)", caught.exception.message)


class InPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)
        cls.pg = psycopg.connect(cls.dsn, autocommit=True)
        cls.addClassCleanup(cls.pg.close)
        cls.leakproof = bool(cls.pg.execute(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0])
        # 0051: the LEAKPROOF text[] && the door's path reads (superuser only, as 0113)
        pg_testdb.apply_migrations(cls.pg, [MIGRATIONS / "0051_text_array_ops.sql",
                                            MIGRATIONS / "0111_record_keys.sql",
                                            MIGRATIONS / "0113_record_keys_leakproof.sql",
                                            MIGRATIONS / "0131_source_key.sql"])
        for sql in (
                "CREATE SCHEMA biz", "CREATE SCHEMA ontology",
                "CREATE TABLE ontology.object_versions (object_id text, l1_handle text, "
                "recorded_at timestamptz, superseded_at timestamptz)",
                "CREATE TABLE biz.lineage (view text, handle text, object_ids text[], "
                "PRIMARY KEY (view, handle))",
                "CREATE TABLE biz.emails (handle text, received_at timestamptz)",
                "CREATE TABLE biz.attachments (handle text, name text, content_type text, "
                "size bigint, seen_at timestamptz, mailbox text, records text[], ver bigint)",
                "CREATE TABLE biz.sharepoint_files (handle text, name text, mime_type text, "
                "size bigint, modified_at timestamptz, path text, records text[], ver bigint)",
                "CREATE INDEX ON biz.attachments USING gin (plx_ops.record_keys(records))",
                "CREATE INDEX ON biz.sharepoint_files USING gin (plx_ops.record_keys(records))"):
            cls.pg.execute(sql)
        # the PO's row is at the new version; the ontology never held the old one (live
        # 12-05: -21992 was the business views' version, never an object version)
        cls.pg.execute("INSERT INTO biz.lineage VALUES ('purchase_orders', %s, ARRAY['po1']), "
                       "('purchase_orders', %s, ARRAY['po12'])", (NEW, OTHER))
        cls.pg.execute("INSERT INTO ontology.object_versions VALUES ('po1', %s, now(), NULL)",
                       (NEW,))
        att = "INSERT INTO biz.attachments (handle, name, records) VALUES (%s, %s, %s)"
        cls.pg.execute(att, ("graph-mail://mb/m1@ck#attachment=a1&sha256=aa", "82836.pdf", [OLD]))
        cls.pg.execute(att, ("graph-mail://mb/m2@ck#attachment=a2&sha256=bb", "PO5482.pdf",
                             ["bc://x/y@ae9590e2cdcedba5-2", NEW]))
        cls.pg.execute(att, ("graph-mail://mb/m3@ck#attachment=a3&sha256=cc", "other.pdf",
                             [OTHER]))
        cls.pg.execute("INSERT INTO biz.sharepoint_files (handle, name, records) VALUES "
                       "('sharepoint://d/f1@1', 'PO#5482.pdf', %s), "
                       "('sharepoint://d/f2@1', 'line.pdf', %s)", ([OLD], [OLD + "#line1"]))
        cls.pg.execute("ANALYZE biz.attachments")

    def test_python_and_postgres_agree_on_every_shape(self):
        for h in SHAPES:
            with self.subTest(handle=h):
                (one, many) = self.pg.execute(
                    f"SELECT {rh.record_key_sql('%(h)s::text')}, "
                    f"{rh.record_keys_sql('ARRAY[%(h)s::text, %(h)s::text]')}",
                    {"h": h}).fetchone()
                self.assertEqual(one, rh.record_key(h))
                self.assertEqual(many, [rh.record_key(h)] * 2)
        self.assertIsNone(self.pg.execute("SELECT plx_ops.record_keys(NULL)").fetchone()[0])
        self.assertTrue(rh.keys_function_ready(self.pg))

    def test_a_records_files_are_found_at_any_version_and_only_its_own(self):
        from operating.page_reads import RESOLVABLE
        from operator_api import file_finder as ff
        for record in (NEW, OLD, "po1"):
            with self.subTest(record=record):
                got = {r[2] for r in self.pg.execute(
                    ff.record_sql(by_object_id="://" not in record, keys=True),
                    {"record": record, "views": sorted(RESOLVABLE)}).fetchall()}
                # the files linked at the old version and the one at the new; never the
                # other PO's (a key the PO's is a prefix of), nor a file naming a part of it
                # (``#line1``: a fragment names the part, not the record)
                self.assertEqual(got, {"82836.pdf", "PO5482.pdf", "PO#5482.pdf"})
        # the exact-version fallback (a store without 0111) misses what a reload moved
        exact = {r[2] for r in self.pg.execute(ff.record_sql(keys=False), {
            "record": NEW, "views": sorted(RESOLVABLE)}).fetchall()}
        self.assertEqual(exact, {"PO5482.pdf"})

    def test_the_key_filter_reads_the_index_through_a_guarded_view(self):
        self.pg.execute("CREATE OR REPLACE VIEW biz.guarded WITH (security_barrier) AS "
                        "SELECT * FROM biz.attachments WHERE length(handle) > length(name)")
        try:
            with self.pg.transaction():
                self.pg.execute("SET LOCAL enable_seqscan = off")
                self.pg.execute("SET LOCAL search_path = biz, plx_ops, pg_catalog")
                for rel in ("attachments", "guarded"):
                    plan = "\n".join(r[0] for r in self.pg.execute(
                        f"EXPLAIN SELECT handle FROM {rel} WHERE record_keys(records) && "
                        "ARRAY[%s]::text[]", (PO,)).fetchall())
                    if rel == "guarded" and not self.leakproof:
                        continue   # 0113 needs a superuser: the filter runs after the guard
                    with self.subTest(rel=rel):
                        self.assertIn("attachments_record_keys_idx", plan)
        finally:
            self.pg.execute("DROP VIEW biz.guarded")

    def test_linked_documents_are_counted_per_source_table_rows(self):
        """Distinct rows per table that any file names at any version, PDFs apart; a file
        naming no source row, or another system's record, counts for nothing."""
        from operating.pg import raw_sources
        got = raw_sources.measure_linked_documents(self.pg)
        # cm1: 82836.pdf (old version), PO5482.pdf (new), PO#5482.pdf (SharePoint);
        # cm12: other.pdf; the BC link of PO5482.pdf names entity set "y" of no row path
        self.assertEqual(got["portal.app_purchase_order"], {"linked": 2, "pdf": 2})
        self.assertEqual(set(got), {"portal.app_purchase_order"})

    def test_the_files_of_the_rows_a_read_returned_are_counted_through_the_door(self):
        """Counted for the rows returned (their _key), at any version, PDFs apart, and only
        the files the reader's view admits; no key, no count."""
        from operating import ontology_tools_sql as ots
        rows = [["one", '{"id":"cm1"}'], ["twelve", '{"id":"cm12"}'], ["none", '{"id":"cm9"}'],
                ["withheld", None]]
        self.pg.execute("CREATE SCHEMA IF NOT EXISTS door")
        self.pg.execute("CREATE OR REPLACE VIEW door.attachments WITH (security_barrier) AS "
                        "SELECT * FROM biz.attachments WHERE name <> 'other.pdf'")
        try:
            for path, want in (("biz", 2), ("door", 1)):
                with self.subTest(path=path), self.pg.transaction():
                    self.pg.execute(f"SET LOCAL search_path = {path}, plx_ops, pg_catalog")
                    got = ots._linked_rows(self.pg, "portal.app_purchase_order",
                                           ["po", "_key"], rows, sharepoint=False)
                    self.assertEqual(got["rows_with_key"], 3)
                    self.assertEqual(got["rows_with_files"], want)
                    self.assertEqual(got["rows_with_pdf"], want)
                    self.assertEqual(got["counted_in"], ["attachments"])
                    self.assertIn("sharepoint_files", got["not_counted"])
            with self.pg.transaction():
                self.pg.execute("SET LOCAL search_path = biz, plx_ops, pg_catalog")
                self.assertEqual(ots._linked_rows(
                    self.pg, "portal.app_purchase_order", ["po", "_key"], rows,
                    sharepoint=True)["rows_with_files"], 2)
                self.assertIsNone(ots._linked_rows(self.pg, "portal.app_purchase_order",
                                                   ["po"], [["one"]], sharepoint=False))
                self.assertIsNone(ots._linked_rows(self.pg, "portal.app_purchase_order",
                                                   ["_key"], [[None]], sharepoint=False))
        finally:
            self.pg.execute("DROP SCHEMA door CASCADE")

    def test_source_key_is_the_python_rule_in_postgres(self):
        from operating.pg import raw_sources
        cases = [(f"{v}.{t}", k) for v, t in MIRROR for k in KEYS]
        cases += [(r, k) for r, k, _s in CAPTURED] + NO_RECORD
        for relation, key in cases:
            with self.subTest(relation=relation, key=key):
                got = self.pg.execute("SELECT plx_ops.source_key(%s, %s)",
                                      (relation, key)).fetchone()[0]
                self.assertEqual(got, raw_sources.source_key(relation, key))

    def test_a_source_rows_files_are_found_by_its_key_through_a_guarded_view(self):
        """The Ask's read from source rows to their files: the rows' keys (source_key), then
        the files naming any of them written out as literals: every file linked to a row at
        any version, none of another row's (a key the row's is a prefix of), none for a
        withheld key, by the index through a guarded view."""
        self.pg.execute("CREATE TEMP TABLE po (po_number text, _key text)")
        self.pg.execute("INSERT INTO po VALUES ('one', %s), ('twelve', %s), ('none', %s), "
                        "('withheld', NULL)",
                        ('{"id":"cm1"}', '{"id":"cm12"}', '{"id":"cm9"}'))
        self.pg.execute("CREATE OR REPLACE VIEW biz.guarded WITH (security_barrier) AS "
                        "SELECT * FROM biz.attachments WHERE length(handle) > length(name)")
        try:
            with self.pg.transaction():
                self.pg.execute("SET LOCAL search_path = biz, plx_ops, pg_catalog")
                keys = dict(self.pg.execute(
                    "SELECT po_number, source_key('portal.app_purchase_order', _key) "
                    "FROM po").fetchall())
                self.assertIsNone(keys["withheld"])
                wanted = sorted(k for k in keys.values() if k)
                listed = ", ".join("'" + k.replace("'", "''") + "'" for k in wanted)
                sql = (f"SELECT name, record_keys(records) FROM {{rel}} WHERE "
                       f"record_keys(records) && ARRAY[{listed}]::text[] ORDER BY 1")
                for rel in ("attachments", "guarded"):
                    with self.subTest(rel=rel):
                        got = [(name, sorted(po for po, k in keys.items() if k in names))
                               for name, names in self.pg.execute(sql.format(rel=rel))]
                        self.assertEqual(got, [("82836.pdf", ["one"]),
                                               ("PO5482.pdf", ["one"]),
                                               ("other.pdf", ["twelve"])])
                if self.leakproof:   # 0113 needs a superuser: else after the guard, same rows
                    self.pg.execute("SET LOCAL enable_seqscan = off")
                    plan = "\n".join(r[0] for r in self.pg.execute(
                        "EXPLAIN " + sql.format(rel="guarded")).fetchall())
                    self.assertIn("attachments_record_keys_idx", plan)
        finally:
            self.pg.execute("DROP TABLE IF EXISTS po")
            self.pg.execute("DROP VIEW biz.guarded")

    def test_a_row_handle_names_its_row_at_any_version_and_no_other(self):
        from operating import record_evidence
        self.assertEqual(record_evidence.root_of_row(self.pg, OLD), "po1")
        self.assertEqual(record_evidence.root_of_row(self.pg, NEW), "po1")
        self.assertIsNone(record_evidence.root_of_row(self.pg, PO + "@5a1c29f59e06162d-9#x"))
        where = rh.same_record_sql("handle", rh.record_key_sql("%(h)s::text"))
        self.pg.execute("CREATE TEMP TABLE people (handle text PRIMARY KEY)")
        self.pg.execute("INSERT INTO people VALUES ('graph-mail://people/person/bob@plx.com'), "
                        "('graph-mail://people/person/bob'), ('graph-mail://people/person/bo')")
        for asked, want in (("graph-mail://people/person/bob", {"graph-mail://people/person/bob"}),
                            ("graph-mail://people/person/bob@plx.com",
                             {"graph-mail://people/person/bob@plx.com"}),
                            ("graph-mail://people/person/bob@0000000000000001-3",
                             {"graph-mail://people/person/bob"})):
            with self.subTest(asked=asked):
                got = {r[0] for r in self.pg.execute(
                    f"SELECT handle FROM people WHERE {where}", {"h": asked}).fetchall()}
                self.assertEqual(got, want)


    def test_resolve_by_handle(self):
        """``plx.page``'s ``resolve`` by handle: the row naming the record now, or none."""
        from operating.page_reads import PageReads, PageReadError
        reads = PageReads(None)
        for asked, want in ((OLD, NEW), (NEW, NEW), (PO + "@5a1c29f59e06162d-9", NEW),
                            (OTHER, OTHER), ("api://x/none@5a1c29f59e06162d-1", None)):
            with self.subTest(asked=asked):
                self.assertEqual(reads._resolve(
                    {"resolve": {"view": "purchase_orders", "handle": asked}}, self.dsn),
                    {"handle": want})
        self.assertEqual(reads._resolve(
            {"resolve": {"view": "purchase_orders", "object_id": "po1"}}, self.dsn),
            {"handle": NEW})
        for bad in ({"view": "purchase_orders"}, {"view": "emails", "handle": OLD},
                    {"view": "purchase_orders", "handle": OLD, "object_id": "po1"},
                    {"view": "purchase_orders", "handle": ""},
                    {"view": "purchase_orders", "handle": 7}):
            with self.subTest(bad=bad), self.assertRaises(PageReadError):
                reads._resolve({"resolve": bad}, self.dsn)

    def test_two_versions_of_one_record_are_no_answer(self):
        from operating.page_reads import PageReads
        self.pg.execute("INSERT INTO biz.lineage VALUES ('sales_orders', %s, ARRAY['s']), "
                        "('sales_orders', %s, ARRAY['s'])", (OLD, NEW))
        try:
            got = PageReads(None)._resolve(
                {"resolve": {"view": "sales_orders", "handle": PO + "@5a1c29f59e06162d-3"}},
                self.dsn)
            self.assertEqual(got, {"handle": None})
        finally:
            self.pg.execute("DELETE FROM biz.lineage WHERE view = 'sales_orders'")


class SavedPageLink(unittest.TestCase):
    """Defect 140: a saved ``/order?h=<handle>`` from before a reload opens the same PO now,
    never "No such record" and never another PO of the same number."""

    def _backend(self, rows, resolved):
        calls = []

        class Backend:
            pass

        from operator_api import page_sql
        backend = Backend()

        def call(_backend, _reader, args):
            calls.append(args)
            if "resolve" in args:
                return {"handle": resolved}
            want = args["reads"][0]["params"]["handle"]
            row = rows.get(want)
            return {"reads": {r["name"]: {"columns": list((row or {}).keys())
                                          if r["name"] == "purchase_order" else [],
                                          "rows": [list(row.values())]
                                          if row and r["name"] == "purchase_order" else []}
                              for r in args["reads"]}}
        return backend, calls, call, page_sql

    def test_an_old_handle_opens_the_records_row_now(self):
        from unittest import mock
        from operator_api import served
        row = {"po_number": "5482", "supplier": "S", "status": "open", "handle": NEW,
               "withheld": None, "supplier_handle": None, "total": None}
        backend, calls, call, page_sql = self._backend({NEW: row}, NEW)
        with mock.patch.object(page_sql, "_call", call), \
                mock.patch.object(page_sql, "on", lambda kind=None: True):
            page = served.biz_page(backend, object(), "purchase_order", handle=OLD)
        self.assertIn("5482", page.title)
        self.assertEqual(calls[1], {"resolve": {"view": "purchase_orders", "handle": OLD}})
        # nothing names it now: not found, said as such (never a guess)
        backend, calls, call, page_sql = self._backend({}, None)
        with mock.patch.object(page_sql, "_call", call), \
                mock.patch.object(page_sql, "on", lambda kind=None: True):
            with self.assertRaises(Exception) as caught:
                served.biz_page(backend, object(), "purchase_order", handle=OLD)
        self.assertIn("No such record", getattr(caught.exception, "message", ""))
        # a handle with no version is never resolved again (no second read)
        backend, calls, call, page_sql = self._backend({}, NEW)
        with mock.patch.object(page_sql, "_call", call), \
                mock.patch.object(page_sql, "on", lambda kind=None: True):
            with self.assertRaises(Exception):
                served.biz_page(backend, object(), "purchase_order", handle=PO)
        self.assertFalse(any("resolve" in c for c in calls))


if __name__ == "__main__":
    unittest.main()
