"""operating.pg.read_lineage: what a plx.sql read really read, and the one list of the
company's own relations it is judged against (alarms-1215c option 1).

- The list is derived from what declares lineage, never kept by hand: a communications view
  (a fill), a view reading any type a non-source system holds, the comms-derived and generic
  views and the comms text sidecar are never on it, whatever their names, and a view added
  tomorrow is judged the same way (``OwnListTests``).
- The measurement is Postgres's own: on a scratch cluster, the relations a read's transaction
  holds locks on are found through a view, a function's own read, an index, a TOAST value
  and a partition, each named as the base relation, and an earlier transaction's are not
  (``LocksTests``).

Evidence label: isolated-fixture (the real view registry with stated type systems; a scratch
Postgres database). The live check is ``python3 -m operating.pg.read_lineage check``.
"""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest import mock

from operating.pg import read_lineage as rl


def _view(reads, fill=None):
    return SimpleNamespace(reads=tuple(reads), fill=fill)


class OwnListTests(unittest.TestCase):
    def setUp(self):
        from operating.pg import business_views as bv
        self.bv = bv
        self.systems = rl.source_systems()
        # the most generous world: every type the registry reads held by a source system only
        self.all_own = {t: {"sage"} for v in bv.VIEWS.values() for t in v.reads}

    def test_no_communications_or_derived_view_is_ever_own(self):
        from operating.ontology_tools_sql_catalog import COMMS_DERIVED, GENERIC
        from operating.pg import business_comms, rls
        own = rl.derive({"raw_store.sage__x"}, self.all_own, schema="biz")
        filled = {n for n, v in self.bv.VIEWS.items() if v.fill is not None}
        self.assertTrue(filled)
        never = filled | set(business_comms.SPECS) | {rls.COMM_TEXT} | set(COMMS_DERIVED) \
            | set(GENERIC)
        for name in sorted(never):
            self.assertNotIn(f"biz.{name}", own, name)
        for name in ("comms_findings", "po_events", "teams_message_files", "records"):
            self.assertIn(name, never)

    def test_a_new_comms_filled_view_or_one_reading_a_message_type_is_not_own(self):
        views = dict(self.bv.VIEWS)
        views["tomorrows_mail_view"] = _view(("SalesOrder",), fill=lambda *a: {})
        views["orders_from_mail"] = _view(("SalesOrder", "SupplierConfirmation"))
        views["orders"] = _view(("SalesOrder",))
        types = {**self.all_own, "SalesOrder": {"sage", "portal"},
                 "SupplierConfirmation": {"mail", "sharepoint"}}
        own = rl.own_views(types, views)
        self.assertNotIn("tomorrows_mail_view", own)
        self.assertNotIn("orders_from_mail", own)
        self.assertIn("orders", own)

    def test_a_type_no_system_is_known_for_or_a_view_reading_nothing_is_not_own(self):
        views = {"a": _view(("Unseen",)), "b": _view(()), "c": _view(("Planner",))}
        own = rl.own_views({"Planner": {"planner"}, "Unseen": set()}, views)
        self.assertEqual(own, frozenset())

    def test_the_real_registry_with_its_message_types(self):
        # the types the live store's record_types names as held by mail, SharePoint, Teams,
        # meetings or Planner: every view reading one of them is out
        outside = {"mail", "sharepoint", "teams", "meetings", "planner"}
        types = dict(self.all_own)
        for t in ("SupplierConfirmation", "SupplierInvoice", "ForwarderQuote", "FreightBill",
                  "CertificateOfAnalysis", "Person", "SharePointListItem", "PlannerTask",
                  "Email", "Attachment", "TeamsChatMessage", "CalendarEvent"):
            types[t] = {"mail"}
        own = rl.own_views(types)
        for name, view in self.bv.VIEWS.items():
            reads_outside = any(set(types.get(t) or ()) & outside for t in view.reads)
            if reads_outside or view.fill is not None:
                self.assertNotIn(name, own, name)
        self.assertIn("sales_orders", own)
        self.assertNotIn("purchase_orders", own)   # reads supplier confirmations from mail
        self.assertNotIn("staff", own)             # its people come from mail

    def test_mission_control_quotes_outside_text_so_its_records_are_never_own(self):
        # the one declared set: a source system plx.sql reads, never a system of record here
        from operating.pg import raw_sources
        self.assertIn("mission_control", rl.QUOTING_SYSTEMS)
        self.assertLessEqual(rl.QUOTING_SYSTEMS, set(raw_sources.VIEW_SCHEMAS))
        self.assertFalse(rl.QUOTING_SYSTEMS & rl.source_systems())
        types = {**self.all_own, "MCTask": {"mission_control"},
                 "MCApproval": {"mission_control"}, "MCTaskEvent": {"mission_control"}}
        views = {"mc_view": _view(("MCTask",)), "mixed": _view(("SalesOrder", "MCApproval"))}
        self.assertEqual(rl.own_views(types, views), frozenset())
        reads_mc = [n for n, v in self.bv.VIEWS.items() if {"MCTask", "MCApproval"} & set(v.reads)]
        self.assertTrue(reads_mc)
        own = rl.own_views(types)
        for name in reads_mc:
            self.assertNotIn(name, own, name)

    def test_snapshots_follow_their_source_and_the_door_tables_are_own(self):
        snaps = rl.snapshots()
        self.assertTrue(snaps)
        own = rl.derive(set(), self.all_own, schema="biz")
        for table, source in snaps.items():
            self.assertEqual(f"biz.{table}" in own, f"biz.{source}" in own, table)
        no_po = {**self.all_own, "SupplierConfirmation": {"mail"}}
        own = rl.derive(set(), no_po, schema="biz")
        self.assertNotIn("biz.po_value_snapshots", own)
        self.assertLessEqual(rl.door_tables(), own)

    def test_a_verdict_is_own_only_when_everything_read_is_and_it_was_measured(self):
        own = {"biz.sales_orders", "raw_store.sage__oeordh"}
        self.assertTrue(rl.verdict(["biz.sales_orders"], own)["company_own"])
        self.assertTrue(rl.verdict([], own)["company_own"])
        got = rl.verdict(["biz.sales_orders", "biz.emails"], own)
        self.assertEqual((got["company_own"], got["outside"]), (False, ["biz.emails"]))
        got = rl.verdict(["biz.sales_orders"], own, "the plan reads in parallel workers")
        self.assertFalse(got["company_own"])
        self.assertFalse(rl.unknown("x")["company_own"])

    def test_plans_the_counts_cannot_measure(self):
        seq = {"Node Type": "Seq Scan", "Relation Name": "sales_orders"}
        idx = {"Node Type": "Bitmap Heap Scan", "Relation Name": "emails", "Plans": [
            {"Node Type": "Bitmap Index Scan", "Index Name": "emails_x"}]}
        self.assertIsNone(rl.unmeasured([{"Plan": {"Node Type": "Hash Join",
                                                   "Plans": [seq, idx]}}]))
        par = [{"Plan": {"Node Type": "Gather", "Plans": [seq]}}]
        self.assertIn("parallel", rl.unmeasured(par))


class PageTests(unittest.TestCase):
    """A page of a held result is rows of the read it pages: it states that read's lineage,
    and a result held without one (an over, names or record read) still states none."""

    def test_a_page_and_a_long_cells_piece_carry_the_reads_lineage(self):
        from operating import ontology_tools_sql as ts
        from operating.ontology_tools_sql_rows import _actor_key
        from operating.taint import LINEAGE_KEY
        own = {"relations": ["biz.sales_orders"], "outside": [], "company_own": True}
        tool = ts.SqlTool(SimpleNamespace())
        held = {"actor": _actor_key("a"), "sql": "SELECT handle FROM sales_orders",
                "columns": ["handle"], "rows": [[f"SO-{i}"] for i in range(5)],
                "withheld": {}, "complete": True, "views": ["sales_orders"],
                "built": None, "sources": [], "profile": {"rows": 5, "exact": True}}
        ts.RESULTS.put("b" * 20, {**held, LINEAGE_KEY: own})
        ts.RESULTS.put("c" * 20, held)
        page = tool._page("sql://" + "b" * 20, 2, "a")
        self.assertEqual(page[LINEAGE_KEY], own)
        self.assertEqual(tool._page("sql://" + "b" * 20, 1, "a", "handle", 0)[LINEAGE_KEY], own)
        self.assertNotIn(LINEAGE_KEY, tool._page("sql://" + "c" * 20, 2, "a"))

def _pg_available() -> bool:
    try:
        from operating.pg import scratch_db
        scratch_db.use_test_cluster()
        with scratch_db.admin() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001 - no cluster here: the Postgres tests are skipped, said
        return False


@unittest.skipUnless(_pg_available(), "Postgres test cluster not reachable")
class LocksTests(unittest.TestCase):
    """What a read's transaction opened, by the locks it holds (one transaction, as plx.sql's
    main read takes them)."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg import scratch_db
        cls.name, cls.dsn = scratch_db.create_db()
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute("""
                CREATE SCHEMA biz; CREATE SCHEMA biz_sql;
                CREATE TABLE biz.sales_orders (handle text PRIMARY KEY, status text);
                INSERT INTO biz.sales_orders
                  SELECT 'SO-' || g, 'open' FROM generate_series(1, 50) g;
                CREATE TABLE biz.emails (handle text PRIMARY KEY, body text);
                ALTER TABLE biz.emails ALTER COLUMN body SET STORAGE EXTERNAL;
                INSERT INTO biz.emails VALUES ('m1', repeat('long text ', 4000));
                CREATE TABLE biz.door (k text);
                CREATE FUNCTION biz_sql.subject_of(h text) RETURNS text LANGUAGE plpgsql
                  STABLE AS $$ BEGIN RETURN (SELECT left(body, 9) FROM biz.emails
                                             WHERE handle = h); END $$;
                CREATE VIEW biz_sql.orders AS SELECT handle, status FROM biz.sales_orders;
                CREATE VIEW biz_sql.orders_said AS
                  SELECT handle, biz_sql.subject_of('m1') AS said FROM biz.sales_orders;
                CREATE TABLE biz.parts (k int, v text) PARTITION BY RANGE (k);
                CREATE TABLE biz.parts_1 PARTITION OF biz.parts FOR VALUES FROM (0) TO (10);
                INSERT INTO biz.parts VALUES (1, 'x');
                ANALYZE;
            """)

    @classmethod
    def tearDownClass(cls):
        from operating.pg import scratch_db
        scratch_db.drop_db(cls.name)

    def _read(self, *sql):
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            for one in sql:
                pg.execute(one).fetchall()
            got = rl.read_so_far(pg)
            pg.rollback()
        return got

    def test_a_view_is_read_as_its_base_table_and_every_read_of_the_transaction_counts(self):
        self.assertEqual(self._read("SELECT count(*) FROM biz_sql.orders"),
                         ["biz.sales_orders"])
        # the door's read before the statement is the read's too (its tables are on the list)
        self.assertEqual(self._read("SELECT * FROM biz.door",
                                    "SELECT count(*) FROM biz_sql.orders"),
                         ["biz.door", "biz.sales_orders"])

    def test_an_earlier_transactions_reads_are_not_this_ones(self):
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            pg.execute("SELECT md5(body) FROM biz.emails").fetchall()
            pg.commit()
            pg.execute("SELECT count(*) FROM biz.sales_orders").fetchall()
            self.assertEqual(rl.read_so_far(pg), ["biz.sales_orders"])
            pg.rollback()

    def test_a_partition_reads_as_its_root(self):
        self.assertEqual(self._read("SELECT v FROM biz.parts WHERE k = 1"), ["biz.parts"])

    def test_an_index_and_a_toast_read_count_as_their_table(self):
        self.assertEqual(self._read("SELECT status FROM biz.sales_orders WHERE handle = 'SO-7'"),
                         ["biz.sales_orders"])
        self.assertEqual(self._read("SELECT md5(body) FROM biz.emails WHERE handle = 'm1'"),
                         ["biz.emails"])

    def test_a_functions_own_read_is_the_statements(self):
        # the plan names only sales_orders; the function (not inlined) read the mail table
        self.assertEqual(self._read("SELECT said FROM biz_sql.orders_said LIMIT 1"),
                         ["biz.emails", "biz.sales_orders"])

    def test_only_the_systems_of_record_copies_are_own(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("""
                CREATE SCHEMA raw_store; CREATE SCHEMA portal; CREATE SCHEMA mission_control;
                CREATE TABLE raw_store.portal__app_order (id text);
                CREATE TABLE raw_store.mission_control__tasks (id text, description text);
                CREATE VIEW portal.app_order AS SELECT id FROM raw_store.portal__app_order;
                CREATE VIEW mission_control.tasks AS
                  SELECT id, description FROM raw_store.mission_control__tasks;
            """)
            try:
                with mock.patch("operating.pg.sql_views.guarded_schema",
                                return_value="biz_sql"):
                    tables, catalog = rl.source_tables(pg)
            finally:
                pg.execute("DROP SCHEMA raw_store, portal, mission_control CASCADE")
        self.assertIn("raw_store.portal__app_order", tables)
        self.assertNotIn("raw_store.mission_control__tasks", tables)
        self.assertEqual(catalog, [])

    def test_a_view_over_a_catalog_relation_is_found(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("CREATE VIEW biz_sql.stats AS SELECT attname FROM pg_catalog.pg_stats")
            try:
                deps = rl.dependencies(pg, ["biz_sql"])
                with mock.patch.object(rl, "source_systems", return_value=frozenset({"x"})), \
                        mock.patch("operating.pg.sql_views.guarded_schema",
                                   return_value="biz_sql"):
                    with self.assertRaises(RuntimeError):
                        rl.own_relations(pg, fresh=True)
            finally:
                pg.execute("DROP VIEW biz_sql.stats")
        # a system view (pg_stats over pg_statistic) has no recorded dependencies: the view
        # itself is found, and any catalog relation makes catalog reads data (fail closed)
        catalog = {rel for _s, v, rel, oid in deps if oid < rl.FIRST_USER_OID}
        self.assertIn("pg_catalog.pg_stats", catalog)
        self.assertIn(("biz_sql", "orders", "biz.sales_orders"),
                      {(s, v, rel) for s, v, rel, _o in deps})


if __name__ == "__main__":
    unittest.main()
