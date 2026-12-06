"""The one version-free rule for record handles (``operating.record_handles``) and the places
that ask "the same record?" with it: a record's linked files, a saved page link, a row's
record, in Python and in Postgres alike (migration 0111's ``plx_ops.record_keys``)."""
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
                                            MIGRATIONS / "0113_record_keys_leakproof.sql"])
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
