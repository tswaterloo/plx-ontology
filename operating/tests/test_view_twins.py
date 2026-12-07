"""Contract C2 cross-view twin declarations (``operating.pg.business_views_twins``) and the
shared trusted-view reader (``operating.pg.view_reads``):

* Every declared ``StandsFor`` relation names real registered views, a real text handle column
  (or ``handle``), a known authoritative side, no duplicates, and a plain explanation.
* ``business_views.dictionary`` and ``ontology_tools_sql_catalog._dictionary`` expose
  ``stands_for`` and ``stood_for_by`` symmetrically.
* ``overlap_between`` flags direct and transitive cross-view reads so Ask / ``plx.sql`` never
  double-counts twin views, and stays silent on unrelated views.
* ``SqlTool._present`` emits ``twin_views`` cleanly through the MCP output firewall with zero
  untyped strings under ``CONTRACT_TYPING``.
* ``stands_for_sql`` and ``unlinked_primary_clause`` work on Postgres (including ``schema=""``
  and hiding a primary twin even when the secondary row is withheld), and reject invalid
  identifiers.
* ``view_reads`` primitives (``from_view``, ``open_col``, ``disagree``, ``stands_for_keys``)
  enforce the one contract across all stated-figure readers.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import importlib
import pkgutil
import unittest
from unittest import mock

import operating.pg as pg_pkg
from operating.pg import business_views as bv
from operating.pg import business_views_twins as twins
from operating.pg import view_reads as vr
from operating.tests import pg_testdb


def _all_views() -> dict:
    for m in pkgutil.iter_modules(pg_pkg.__path__):
        if m.name.startswith("business_views"):
            importlib.import_module(f"operating.pg.{m.name}")
    return bv.VIEWS


class ViewTwinsContract(unittest.TestCase):
    def test_every_declared_twin_relation_is_valid_against_the_registry(self) -> None:
        views = _all_views()
        self.assertEqual(twins.gaps(views), [])
        self.assertIsNotNone(twins.between("receivable_documents", "sales_invoices"))
        self.assertIsNotNone(twins.between("customer_balances", "receivable_documents"))
        self.assertIsNotNone(twins.between("supplier_balances", "supplier_invoices"))
        self.assertIsNotNone(twins.between("stock", "products"))
        self.assertIsNotNone(twins.between("finished_products", "products"))

    def test_dictionary_and_sql_catalog_expose_symmetric_stands_for_and_stood_for_by(self) -> None:
        from operating import ontology_tools_sql_catalog as catalog
        _all_views()
        for source in (bv.dictionary(), catalog._dictionary()):
            self.assertEqual([e["view"] for e in source["receivable_documents"]["stands_for"]],
                             ["sales_invoices"])
            self.assertEqual([e["view"] for e in source["receivable_documents"]["stood_for_by"]],
                             ["customer_balances"])
            self.assertEqual([e["view"] for e in source["sales_invoices"]["stood_for_by"]],
                             ["receivable_documents"])
            self.assertEqual([e["view"] for e in source["finished_products"]["stands_for"]],
                             ["products"])
            self.assertNotIn("stands_for", source["sales_invoices"])
            self.assertNotIn("stands_for", source["purchase_orders"])
            self.assertNotIn("stood_for_by", source["purchase_orders"])

    def test_overlap_between_flags_direct_and_transitive_twins_only(self) -> None:
        direct = twins.overlap_between(["sales_invoices", "receivable_documents"])
        self.assertEqual([(o["secondary"], o["primary"], o["on"], o["authoritative"]) for o in direct],
                         [("receivable_documents", "sales_invoices", "invoice_handle", "secondary")])
        trans = twins.overlap_between(["customer_balances", "sales_invoices"])
        self.assertEqual(len(trans), 1)
        self.assertEqual((trans[0]["secondary"], trans[0]["primary"], trans[0]["authoritative"]),
                         ("customer_balances", "sales_invoices", "secondary"))
        self.assertIn("receivable_documents.invoice_handle=sales_invoices.handle", trans[0]["on"])
        self.assertEqual(twins.overlap_between(["sales_invoices", "purchase_orders"]), [])
        self.assertEqual(twins.overlap_between(["sales_invoices"]), [])

    def test_sql_helpers_validate_pairs_and_identifiers(self) -> None:
        with self.assertRaises(ValueError):
            twins.stands_for_sql("purchase_orders", "sales_invoices")
        with self.assertRaises(ValueError):
            twins.unlinked_primary_clause("purchase_orders", "sales_invoices")
        with self.assertRaises(ValueError):
            twins.stands_for_sql("receivable_documents", "sales_invoices", schema="biz; DROP TABLE x")
        with self.assertRaises(ValueError):
            twins.unlinked_primary_clause("receivable_documents", "sales_invoices",
                                          primary_alias="p; --")
        # empty schema produces valid unqualified table names
        unqual = twins.stands_for_sql("receivable_documents", "sales_invoices", schema="")
        self.assertIn('FROM "lineage" l', unqual)
        self.assertIn('FROM "receivable_documents"', unqual)
        self.assertNotIn("FROM .", unqual)
        unqual_clause = twins.unlinked_primary_clause("receivable_documents", "sales_invoices",
                                                      primary_alias="si", schema="")
        self.assertIn('FROM "receivable_documents" _sf', unqual_clause)
        self.assertNotIn("FROM .", unqual_clause)

    def test_view_reads_helpers_and_guards(self) -> None:
        self.assertEqual(vr.money_text(None), None)
        self.assertEqual(vr.money_text("40.00"), "40")
        self.assertEqual(vr.money_text("0.000"), "0")
        self.assertEqual(vr.cites_map('{"a": ["c1"]}'), {"a": ["c1"]})
        self.assertEqual(vr.cites_map("not-json"), {})
        self.assertTrue(vr.disagree([{"x": "1"}, {"x": "2"}], ("x",)))
        self.assertFalse(vr.disagree([{"x": "1"}, {"x": None}], ("x",), ignore_none=True))
        self.assertTrue(vr.disagree([{"x": "1"}, {"x": None}], ("x",), ignore_none=False))
        # whitespace normalization and invalid-argument rejection
        sql = vr.from_view("stock", "on_hand", join="JOIN biz.products p ON p.handle = b.handle",
                           extra="AND b.on_hand > 0")
        self.assertIn("ON p.handle = b.handle JOIN biz.access_classes", sql)
        self.assertTrue(sql.endswith(" AND b.on_hand > 0"))
        with self.assertRaises(ValueError):
            vr.from_view("stock", "on_hand", by_oids=True, unnest_oids=False)
        with self.assertRaises(ValueError):
            vr.from_view("stock; --", "on_hand")

    def test_sql_present_emits_twin_views_and_passes_mcp_output_firewall(self) -> None:
        from operating import injection_guard as guard
        from operating.mcp_server_catalog import CONTRACT_TYPING
        from operating.mcp_server_results import _firewall
        from operating.ontology_tools_sql import SqlTool
        host = object.__new__(SqlTool)
        host._meanings = lambda views, cols, actor: {}
        base_got = {
            "cols": ["a"], "rows": [(1,)], "stopped": False, "built": None,
            "profile": {"rows": 1, "exact": True, "columns": {}},
            "sources": [], "read_at": None, "withheld": {},
        }
        with mock.patch("operating.ontology_tools_sql.sql_governed.part", return_value={}):
            direct = host._present(
                "SELECT 1", {**base_got, "views": ["sales_invoices", "receivable_documents"]},
                None, 0.0)
            self.assertIn("twin_views", direct)
            self.assertEqual(direct["twin_views"][0]["secondary"], "receivable_documents")
            self.assertEqual(guard.untyped_strings(direct, contract=CONTRACT_TYPING), [])
            wrapped = _firewall(direct, "plx.sql")
            self.assertEqual(wrapped["twin_views"][0]["secondary"], "receivable_documents")
            self.assertEqual(wrapped["twin_views"][0]["primary"], "sales_invoices")

            trans = host._present(
                "SELECT 1", {**base_got, "views": ["sales_invoices", "customer_balances"]},
                None, 0.0)
            self.assertIn("twin_views", trans)
            self.assertEqual(guard.untyped_strings(trans, contract=CONTRACT_TYPING), [])

            alone = host._present(
                "SELECT 1", {**base_got, "views": ["sales_invoices", "purchase_orders"]},
                None, 0.0)
            self.assertNotIn("twin_views", alone)


class ViewTwinsPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        from operating.pg.sqlite_compat import PgCompatConnection
        cls.name, cls.dsn = pg_testdb.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg_testdb.apply_migrations(pg, pg_testdb.ontology_migrations())
            pg.execute("""
                CREATE SCHEMA IF NOT EXISTS biz;
                CREATE TABLE biz.lineage (view text, handle text, object_ids text[], cites jsonb);
                CREATE TABLE biz.sales_invoices (handle text, invoice_number text);
                CREATE TABLE biz.receivable_documents (handle text, invoice_handle text,
                  ai_ok boolean);
            """)
        cls.conn = PgCompatConnection(cls.dsn)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        pg_testdb.drop_db(cls.name)

    def setUp(self) -> None:
        import psycopg
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        for tbl in ("lineage", "sales_invoices", "receivable_documents"):
            self.pg.execute(f"DELETE FROM biz.{tbl}")

    def test_stands_for_keys_and_unlinked_clause_exclude_linked_twins(self) -> None:
        self.pg.execute("INSERT INTO biz.sales_invoices VALUES ('si-1', 'INV-1'), ('si-2', 'INV-2')")
        # even when the secondary row has ai_ok=false (withheld), it still stands for si-1
        self.pg.execute("INSERT INTO biz.receivable_documents VALUES ('rd-1', 'si-1', false)")
        self.pg.execute("INSERT INTO biz.lineage VALUES "
                        "('receivable_documents', 'rd-1', '{RelSageArOpenDocument:1}', '{}')")

        keys = vr.stands_for_keys(self.conn, "receivable_documents", "sales_invoices")
        self.assertEqual(keys["handle"], {"si-1"})
        self.assertEqual(keys["oid"], {"RelSageArOpenDocument:1"})

        clause = twins.unlinked_primary_clause("receivable_documents", "sales_invoices", "si")
        rows = self.pg.execute(
            f"SELECT si.handle FROM biz.sales_invoices si WHERE {clause} ORDER BY si.handle"
        ).fetchall()
        self.assertEqual(rows, [("si-2",)])


if __name__ == "__main__":
    unittest.main()
