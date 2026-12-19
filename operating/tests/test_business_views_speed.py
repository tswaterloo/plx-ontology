"""Wave 6A tests: sound change_feed link-end filtering (no false-dirty ERP view rebuilds
from comms mentions or cross-type reference links) and co-located paired views sharing
one ``Reader._memo`` across ``business_views_parallel``."""

from __future__ import annotations

import datetime as dt
import unittest
from pathlib import Path
from unittest import mock

from operating.tests import pg_testdb
from operating.tests.test_pg_change_feed import LINK_COLS, _db, _link


LINKS_MIGRATION = (Path(__file__).resolve().parents[1] / "pg" / "migrations" /
                   "0137_change_feed_links.sql")
PROBES_MIGRATION = (Path(__file__).resolve().parents[1] / "pg" / "migrations" /
                    "0159_view_probes.sql")


class TargetEndFilterUnitTests(unittest.TestCase):
    """Pure invariants on ``change_feed.target_end_emitted`` and ``FROM_ONLY_LINK_TYPES``."""

    def test_mentions_and_comms_party_links_emit_from_end_only(self):
        from operating.pg import change_feed
        for lt in (
            "SharePointFile.mentions_sales_order",
            "SharePointFile.mentions_purchase_order",
            "SharePointFile.mentions_batch",
            "SharePointFile.mentions_assembly_order",
            "Attachment.mentions_sales_order",
            "Email.mentions_purchase_order",
            "MCTask.mentions_customer",
            "TeamsChatMessage.mentions_product",
            "CalendarEvent.mentions_supplier",
            "MeetingTranscript.mentions_sales_order",
            "ContainerMember.mentions_sales_order",
            "Email.sent_by_supplier",
            "Email.sent_by_customer",
            "Email.addressed_to_person",
            "CalendarEvent.with_customer",
            "MCTask.reported_by",
            "FreightBill.for_sales_order",
            "Product.owned_by_customer",
            "SalesOrder.ordered_by",
            "SalesOrderLine.for_item",
            "PurchaseOrder.ordered_from",
            "RelSageArOpenDocument.customer",
        ):
            self.assertFalse(change_feed.target_end_emitted(lt), lt)

    def test_genuine_both_ends_links_still_emit_target_end(self):
        from operating.pg import change_feed
        for lt in (
            "Attachment.attached_to",
            "MCTaskEvent.event_of",
            "MCApproval.gate_of",
            "Shipment.ships",
            "SalesInvoice.bills",
            "SalesInvoice.posted_for_order",
            "ReceiptLine.receives_line",
            "ReceiptLine.received_lot",
            "PurchaseOrderLine.line_of",
            "SalesOrderLine.line_of",
            "Receipt.receives",
            "SupplierConfirmation.confirms",
            "SupplierInvoice.for_purchase_order",
            "Customer.same_record_as",
            "Customer.billed_to",
            "Customer.national_account",
            "SalesOrder.same_record_as",
            "SalesOrder.bc_posted_as",
            "SalesOrder.erp_order",
            "PurchaseOrder.same_record_as",
            "Product.same_record_as",
            "Supplier.same_record_as",
        ):
            self.assertTrue(change_feed.target_end_emitted(lt), lt)

    def test_from_only_never_excludes_same_type_or_cross_read_exceptions(self):
        from ontology.schema import load_schema
        from operating.pg import change_feed
        schema = load_schema()
        must_keep_both = {
            "Attachment.attached_to",
            "MCTaskEvent.event_of",
            "MCApproval.gate_of",
            "Shipment.ships",
            "SalesInvoice.bills",
            "SalesInvoice.posted_for_order",
            "ReceiptLine.receives_line",
            "ReceiptLine.received_lot",
        }
        self.assertTrue(must_keep_both.isdisjoint(change_feed.FROM_ONLY_LINK_TYPES))
        for lt in change_feed.FROM_ONLY_LINK_TYPES:
            spec = schema.link_types.get(lt)
            if spec is not None:
                self.assertNotEqual(spec.get("from"), spec.get("to"),
                                    f"same-type link must emit both ends: {lt}")


class ParallelPlanUnitTests(unittest.TestCase):
    """Co-location planning in ``business_views_parallel.plan``."""

    def test_pairs_co_located_only_when_both_due_and_kept_adjacent(self):
        from operating.pg import business_views_parallel as par
        due = [
            "customers",
            "customer_balances",
            "sales_invoices",
            "sales_invoice_lines",
            "sales_orders",
            "sales_order_lines",
            "supplier_invoices",
            "supplier_balances",
            "receivable_documents",
        ]
        secs = {
            "customers": 25,
            "customer_balances": 164,
            "receivable_documents": 198,
            "sales_invoices": 90,
            "sales_invoice_lines": 248,
            "sales_orders": 164,
            "sales_order_lines": 271,
            "supplier_invoices": 119,
            "supplier_balances": 123,
        }
        groups = par.plan(due, secs, 4)
        self.assertEqual(len(groups), 4)
        self.assertEqual(sorted(sum(groups, [])), sorted(due))
        for a, b in (
            ("sales_orders", "sales_order_lines"),
            ("sales_invoices", "sales_invoice_lines"),
            ("customer_balances", "receivable_documents"),
            ("supplier_invoices", "supplier_balances"),
        ):
            found = [g for g in groups if a in g]
            self.assertEqual(len(found), 1)
            g = found[0]
            self.assertIn(b, g, f"{a} and {b} not co-located: {groups}")
            self.assertEqual(abs(g.index(a) - g.index(b)), 1,
                             f"{a} and {b} not adjacent: {g}")

    def test_unpaired_member_does_not_pull_in_partner(self):
        from operating.pg import business_views_parallel as par
        groups = par.plan(["receivable_documents", "supplier_balances"],
                          {"receivable_documents": 198, "supplier_balances": 123}, 4)
        self.assertEqual(groups, [["receivable_documents"], ["supplier_balances"]])


class ChangeFeedLinkSoundnessPgTests(unittest.TestCase):
    """Postgres end-to-end verification of ``record_link_ends`` -> ``stale_views``."""

    @classmethod
    def setUpClass(cls):
        cls.dsn = _db(cls, feed=True)

    def setUp(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("TRUNCATE ontology.change_feed, ontology.change_cycles, "
                       "ontology.change_cursors, ontology.link_rows, ontology.objects")
            pg.execute("DROP SCHEMA IF EXISTS feed_w6_stage CASCADE")

    def _seed_objects(self, objs):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            for oid, otype in objs:
                pg.execute(
                    "INSERT INTO ontology.objects (object_id, object_type, binding_id, "
                    "native_key, audience_key, first_recorded_at) VALUES "
                    "(%s, %s, 'b', %s, 'a', '2026-12-01T00:00:00Z')",
                    (oid, otype, oid),
                )

    def _apply_links(self, step, inserted=(), deleted=()):
        import psycopg
        from operating.pg import change_feed
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS feed_w6_stage")
            cur.execute("CREATE TABLE IF NOT EXISTS feed_w6_stage.undo_deleted "
                        "(LIKE ontology.link_rows, step text)")
            cur.execute("CREATE TABLE IF NOT EXISTS feed_w6_stage.undo_inserted "
                        "(link_id text, step text)")
            for row in deleted:
                cur.execute(
                    f"INSERT INTO ontology.link_rows ({', '.join(LINK_COLS)}) "
                    f"VALUES ({', '.join(['%s'] * len(LINK_COLS))})",
                    row,
                )
                cur.execute(
                    "INSERT INTO feed_w6_stage.undo_deleted "
                    "SELECT l.*, %s FROM ontology.link_rows l WHERE l.link_id = %s",
                    (step, row[0]),
                )
                cur.execute("DELETE FROM ontology.link_rows WHERE link_id = %s", (row[0],))
            for row in inserted:
                cur.execute(
                    f"INSERT INTO ontology.link_rows ({', '.join(LINK_COLS)}) "
                    f"VALUES ({', '.join(['%s'] * len(LINK_COLS))})",
                    row,
                )
                cur.execute(
                    "INSERT INTO feed_w6_stage.undo_inserted VALUES (%s, %s)",
                    (row[0], step),
                )
            change_feed.record_link_ends(cur, f"step:{step}", "feed_w6_stage", (step,))

    def _feed_rows(self):
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            return pg.execute(
                "SELECT object_id, object_type, kind FROM ontology.change_feed ORDER BY seq"
            ).fetchall()

    def test_comms_mentions_and_hub_fk_links_emit_from_end_only(self):
        self._seed_objects([
            ("SharePointFile:f1", "SharePointFile"),
            ("Email:e1", "Email"),
            ("Attachment:a1", "Attachment"),
            ("MCTask:t1", "MCTask"),
            ("SalesOrder:so1", "SalesOrder"),
            ("Supplier:sup1", "Supplier"),
            ("Customer:c1", "Customer"),
            ("RelSageArOpenDocument:ar1", "RelSageArOpenDocument"),
            ("Product:p1", "Product"),
        ])
        self._apply_links(
            "comms",
            inserted=[
                _link("l1", "SharePointFile.mentions_sales_order", "SharePointFile:f1", "SalesOrder:so1"),
                _link("l2", "Email.sent_by_supplier", "Email:e1", "Supplier:sup1"),
                _link("l3", "MCTask.mentions_customer", "MCTask:t1", "Customer:c1"),
                _link("l4", "Product.owned_by_customer", "Product:p1", "Customer:c1"),
                _link("l5", "RelSageArOpenDocument.customer", "RelSageArOpenDocument:ar1", "Customer:c1"),
            ],
            deleted=[
                _link("l6", "Attachment.mentions_sales_order", "Attachment:a1", "SalesOrder:so1"),
            ],
        )
        got = {(oid, otype, kind) for oid, otype, kind in self._feed_rows()}
        self.assertEqual(got, {
            ("SharePointFile:f1", "SharePointFile", "l"),
            ("Email:e1", "Email", "l"),
            ("Attachment:a1", "Attachment", "l"),
            ("MCTask:t1", "MCTask", "l"),
            ("Product:p1", "Product", "l"),
            ("RelSageArOpenDocument:ar1", "RelSageArOpenDocument", "l"),
        })

    def test_both_ends_preserved_for_real_cross_and_identity_links(self):
        self._seed_objects([
            ("Attachment:a2", "Attachment"),
            ("Email:e2", "Email"),
            ("Shipment:sh1", "Shipment"),
            ("SalesOrder:so2", "SalesOrder"),
            ("Customer:c1", "Customer"),
            ("Customer:c2", "Customer"),
            ("ReceiptLine:rl1", "ReceiptLine"),
            ("PurchaseOrderLine:pol1", "PurchaseOrderLine"),
        ])
        self._apply_links(
            "real",
            inserted=[
                _link("r1", "Attachment.attached_to", "Attachment:a2", "Email:e2"),
                _link("r2", "Shipment.ships", "Shipment:sh1", "SalesOrder:so2"),
                _link("r3", "Customer.same_record_as", "Customer:c1", "Customer:c2"),
                _link("r4", "ReceiptLine.receives_line", "ReceiptLine:rl1", "PurchaseOrderLine:pol1"),
            ],
        )
        got = {oid for oid, _t, _k in self._feed_rows()}
        self.assertEqual(got, {
            "Attachment:a2", "Email:e2",
            "Shipment:sh1", "SalesOrder:so2",
            "Customer:c1", "Customer:c2",
            "ReceiptLine:rl1", "PurchaseOrderLine:pol1",
        })


class LinkTypesBehindLinkRowsPgTests(ChangeFeedLinkSoundnessPgTests):
    """The feed names the link types behind each ``l`` row (migration 0137), and a view is
    moved by an ``l`` row only through a link type its build read; never when unsure."""

    def setUp(self):
        super().setUp()
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute(LINKS_MIGRATION.read_text(encoding="utf-8"))
            pg.execute("TRUNCATE ontology.change_feed_links")

    # every link type the schema held when the read sets were measured (these tests')
    KNOWN = ["ReceiptLine.receives_line", "PurchaseOrderLine.line_of", "SalesOrderLine.pegged_to",
             "SalesOrderLine.pegged_to_stock", "SalesOrderLine.line_of"]

    def _moved(self, read_links, types=("PurchaseOrderLine",), known=None):
        import psycopg
        from operating.pg import business_views_access as access
        with psycopg.connect(self.dsn, autocommit=True) as c:
            return access.moved_since(c, 0, list(types), read_links=read_links,
                                      known=self.KNOWN if known is None else known)

    def test_a_link_apply_names_the_link_types_behind_its_l_rows(self):
        import psycopg
        self._seed_objects([("PurchaseOrderLine:pol1", "PurchaseOrderLine"),
                            ("ReceiptLine:rl1", "ReceiptLine")])
        self._apply_links("s1", inserted=[
            _link("k1", "ReceiptLine.receives_line", "ReceiptLine:rl1",
                  "PurchaseOrderLine:pol1")])
        with psycopg.connect(self.dsn) as pg:
            got = set(pg.execute("SELECT object_id, link_type FROM ontology.change_feed_links"))
            ends = {r[0] for r in pg.execute(
                "SELECT object_id FROM ontology.change_feed WHERE kind = 'l'")}
        # every l row named with the link behind it, and nothing beside them
        self.assertEqual(ends, {"PurchaseOrderLine:pol1", "ReceiptLine:rl1"})
        self.assertEqual(got, {(e, "ReceiptLine.receives_line") for e in ends})
        # a view that read that link type moves; one that read others does not
        self.assertTrue(self._moved(["ReceiptLine.receives_line"]))
        self.assertFalse(self._moved(["PurchaseOrderLine.line_of"]))
        self.assertFalse(self._moved([]))
        # unmeasured or every link type: moved, as before
        self.assertTrue(self._moved(None))
        self.assertTrue(self._moved("*"))
        # a type the view does not read: not moved by its l row
        self.assertFalse(self._moved(["ReceiptLine.receives_line"], types=("Customer",)))
        # a link type the schema did not hold when the read set was measured (a new identity
        # link type): read as one it reads; and a read set without its universe is not used
        self.assertTrue(self._moved(["PurchaseOrderLine.line_of"],
                                    known=["PurchaseOrderLine.line_of"]))
        self.assertTrue(self._moved(["PurchaseOrderLine.line_of"], known=[]))

    def test_a_whole_steps_run_names_the_link_types_it_changed(self):
        import time
        import psycopg
        from ontology import store_ddl
        from operating.pg import whole_steps
        self._seed_objects([("Product:p1", "Product"), ("SalesOrderLine:s1", "SalesOrderLine"),
                            ("PurchaseOrderLine:pol1", "PurchaseOrderLine")])
        old = _link("peg:1", "SalesOrderLine.pegged_to", "SalesOrderLine:s1",
                    "PurchaseOrderLine:pol1")
        new = _link("peg:2", "SalesOrderLine.pegged_to_stock", "SalesOrderLine:s1",
                    "Product:p1")
        cols = list(store_ddl.LINK_COLUMNS)
        with psycopg.connect(self.dsn) as pg, pg.cursor() as cur:
            cur.execute(f"INSERT INTO ontology.link_rows ({', '.join(cols)}) VALUES "
                        f"({', '.join(['%s'] * len(cols))})", old)
            served = {"peg:1": dict(zip(cols, old))}
            _counts, ends = whole_steps._write(cur, {"peg:2": new}, served, lambda r: True)
            whole_steps._record(cur, ends, 1, time.time())
            # an undo known only by its ends: no link type named
            whole_steps._record(cur, {"Product:p1"}, 2, time.time() + 1)
        with psycopg.connect(self.dsn) as pg:
            got = set(pg.execute(
                "SELECT k.object_id, k.link_type FROM ontology.change_feed_links k JOIN "
                "ontology.change_cycles c USING (cycle_id) WHERE c.source = 'whole_steps'"))
            cycles = pg.execute("SELECT count(*) FROM ontology.change_cycles WHERE source = "
                                "'whole_steps'").fetchone()[0]
        self.assertEqual(cycles, 2)
        self.assertEqual(got, {("SalesOrderLine:s1", "SalesOrderLine.pegged_to"),
                               ("PurchaseOrderLine:pol1", "SalesOrderLine.pegged_to"),
                               ("SalesOrderLine:s1", "SalesOrderLine.pegged_to_stock"),
                               ("Product:p1", "SalesOrderLine.pegged_to_stock")})
        # the typed cycle moves a reader of pegged_to only; the untyped one every reader
        self.assertTrue(self._moved(["SalesOrderLine.pegged_to"], types=("SalesOrderLine",)))
        self.assertFalse(self._moved(["SalesOrderLine.line_of"], types=("SalesOrderLine",)))
        self.assertTrue(self._moved([], types=("Product",)))

    def test_an_l_row_with_no_link_types_named_moves_every_reader(self):
        import psycopg
        self._seed_objects([("Product:p1", "Product")])
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("INSERT INTO ontology.change_cycles (name, source) VALUES ('w', "
                      "'whole_steps')")
            c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, "
                      "kind) SELECT max(cycle_id), 'Product:p1', 'Product', 'l' FROM "
                      "ontology.change_cycles")
        self.assertTrue(self._moved([], types=("Product",)))

    def test_rows_other_than_link_only_move_a_view_whatever_it_read(self):
        import psycopg
        self._seed_objects([("Product:p1", "Product")])
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("INSERT INTO ontology.change_cycles (name, source) VALUES ('d', 'delta')")
            for kind, oid, otype in (("c", "Product:p1", "Product"),
                                     ("l", "Person:x", None)):   # untyped, no link named
                c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, "
                          "object_type, kind) SELECT max(cycle_id), %s, %s, %s FROM "
                          "ontology.change_cycles", (oid, otype, kind))
        self.assertTrue(self._moved([], types=("Product",)))
        self.assertTrue(self._moved([], types=("Customer",)))   # the untyped row

    def test_pruned_cycles_take_their_link_types_with_them(self):
        import psycopg
        from operating.pg import change_feed
        self._seed_objects([("PurchaseOrderLine:pol1", "PurchaseOrderLine"),
                            ("Product:p1", "Product")])
        self._apply_links("s1", inserted=[
            _link("k1", "PurchaseOrderLine.for_item", "PurchaseOrderLine:pol1", "Product:p1")])
        with psycopg.connect(self.dsn, autocommit=True) as pg, pg.cursor() as cur:
            cur.execute("UPDATE ontology.change_cycles SET applied_at = now() - interval "
                        "'30 days'")
            change_feed.prune(cur, keep_days=1)
            cur.execute("SELECT count(*) FROM ontology.change_feed_links")
            self.assertEqual(cur.fetchone()[0], 0)


class ReadsMeasuredWhileABuildRuns(unittest.TestCase):
    """``business_views_reads``: a link table read is the typed read's types, or every link
    type; what a cache read is counted in every view that takes it."""

    @classmethod
    def setUpClass(cls):
        cls.dsn = _db(cls, feed=False)

    def test_untyped_link_reads_are_every_link_type_and_caches_carry_their_reads(self):
        import threading
        import psycopg
        from operating.pg import business_views_reads as reads
        reads.hook()
        with psycopg.connect(self.dsn, autocommit=True) as c:
            with reads.measure() as typed:
                with reads.attributed(["A.x"]):
                    c.execute("SELECT count(*) FROM ontology.link_rows").fetchone()
                c.execute("SELECT 1").fetchone()   # no link table: nothing
            self.assertEqual((typed.note(), typed.every_link), (["A.x"], False))
            with reads.measure() as untyped:
                c.execute("SELECT count(*) FROM ontology.links").fetchone()
            self.assertEqual(untyped.note(), "*")
            # a statement another thread runs while a view builds is seen
            with reads.measure() as threaded:
                def other():
                    with psycopg.connect(self.dsn, autocommit=True) as d:
                        d.execute("SELECT count(*) FROM ontology.link_rows").fetchone()
                t = threading.Thread(target=other)
                t.start()
                t.join()
            self.assertEqual(threaded.note(), "*")
            store: dict = {}

            def make():
                with reads.attributed(["B.y"]):
                    return c.execute("SELECT count(*) FROM ontology.link_rows").fetchone()[0]
            with reads.measure() as first:
                reads.cached(store, "k", make)
            with reads.measure() as later:      # taken from the cache: no statement runs
                reads.cached(store, "k", make)
            self.assertEqual((first.note(), later.note()), (["B.y"], ["B.y"]))


class ProbesOfOtherViews(unittest.TestCase):
    """``business_views_reads`` probes (12-18 live: 42% of rebuild seconds changed no row;
    the purchase-order, receipt and certificate views rebuilt every run because ``emails``
    moves in place, the customer views whenever ``customers`` did): a statement naming
    another view keeps its rows' digest, the caller still reads every row, and only a probe
    that now gives other rows moves the view; anything not provably a probe never passes."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        cls.dsn = _db(cls, feed=False)
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute("CREATE SCHEMA IF NOT EXISTS biz")
            for t in ("customers", "suppliers"):
                c.execute(f"CREATE TABLE biz.{t} (handle text PRIMARY KEY, name text, "
                          "note text)")
                c.execute(f"INSERT INTO biz.{t} SELECT 'h' || i, 'name ' || i, 'n' "
                          "FROM generate_series(1, 61) i")
            c.execute(PROBES_MIGRATION.read_text(encoding="utf-8"))

    def _keep(self, c, view, read):
        from operating.pg import business_views as bv, business_views_reads as reads
        with c.transaction():
            return reads.keep(c, "biz", view, read, bv.VIEWS)

    def test_reads_of_another_view_are_probes_replayed_by_their_rows(self):
        import psycopg
        from operating.pg import business_views_reads as reads
        reads.hook()
        sql = "SELECT handle, name FROM biz.customers WHERE handle = ANY(%s)"
        sets = {n: [f"h{i}" for i in range(1, n + 1)] for n in (1, 10, 60)}
        with psycopg.connect(self.dsn, autocommit=True) as c:
            with reads.measure() as read:
                for n, hs in sets.items():   # N = 1 / 10 / 60: every row reaches the caller
                    got = c.execute(sql, (hs,)).fetchall()
                    self.assertEqual(sorted(r[0] for r in got), sorted(hs))
                c.execute("SELECT 1").fetchone()
            from operating.pg import business_views as bv
            self.assertEqual(read.probed(bv.VIEWS, "sales_orders"), ["customers"])
            probed, kept = self._keep(c, "sales_orders", read)
            self.assertEqual(probed, ["customers"])
            held = c.execute("SELECT count(*), sum(rows) FROM biz.view_probes WHERE "
                             "view = 'sales_orders'").fetchone()
            self.assertEqual(held, (3, 71))

            def same():
                return reads.probes_same(c, "biz", "sales_orders", ["customers"], kept, 60000)
            self.assertEqual(same()[0], True, same())
            # the same build again writes nothing (no WAL for a build that read the same)
            before = c.execute("SELECT key, xmin::text FROM biz.view_probes ORDER BY 1").fetchall()
            self.assertEqual(self._keep(c, "sales_orders", read), (probed, kept))
            self.assertEqual(c.execute("SELECT key, xmin::text FROM biz.view_probes "
                                       "ORDER BY 1").fetchall(), before)
            # a column no probe read, a row no probe read: the same rows
            c.execute("UPDATE biz.customers SET note = 'moved'")
            c.execute("UPDATE biz.customers SET name = 'other' WHERE handle = 'h61'")
            self.assertEqual(same()[0], True, same())
            # a row a probe read: moved (the one-handle read too)
            c.execute("UPDATE biz.customers SET name = 'renamed' WHERE handle = 'h1'")
            ok, why = same()
            self.assertFalse(ok)
            self.assertIn("other rows", why)
            c.execute("UPDATE biz.customers SET name = 'name 1' WHERE handle = 'h1'")
            c.execute("INSERT INTO biz.customers VALUES ('h5x', 'new', 'n')")
            self.assertTrue(same()[0])   # a row no read asked for
            # fail closed: a probe row lost, a notes key that is not the rows', a replay that
            # cannot run
            key = before[0][0]
            row = c.execute("SELECT views, client, sql, params, digest, rows FROM "
                            "biz.view_probes WHERE key = %s", (key,)).fetchone()
            c.execute("DELETE FROM biz.view_probes WHERE key = %s", (key,))
            self.assertEqual(same(), (False, "the probes held are not the ones its build kept"))
            c.execute("INSERT INTO biz.view_probes VALUES ('sales_orders', %s, %s, %s, %s, "
                      "%s::jsonb, %s, %s)", (key, row[0], row[1], row[2],
                                             __import__("json").dumps(row[3]), row[4], row[5]))
            self.assertTrue(same()[0])
            self.assertFalse(reads.probes_same(c, "biz", "sales_orders", ["customers"], None,
                                               60000)[0])
            self.assertEqual(reads.probes_same(c, "biz", "sales_orders", ["suppliers"], kept,
                                               60000), (False, "no probe of suppliers"))
            c.execute("ALTER TABLE biz.customers RENAME COLUMN name TO name_was")
            try:
                ok, why = same()
                self.assertFalse(ok)
                self.assertIn("probe failed", why)
            finally:
                c.execute("ALTER TABLE biz.customers RENAME COLUMN name_was TO name")
            # a replay never writes: a probe whose statement would is refused, a move
            c.execute("UPDATE biz.view_probes SET sql = 'WITH d AS (DELETE FROM biz.customers "
                      "RETURNING handle) SELECT * FROM d' WHERE key = %s", (key,))
            self.assertFalse(same()[0])
            self.assertEqual(c.execute("SELECT count(*) FROM biz.customers").fetchone()[0], 62)
            c.execute("DELETE FROM biz.customers WHERE handle = 'h5x'")
            c.execute("DELETE FROM biz.view_probes")

    def test_a_read_that_is_no_probe_leaves_the_view_to_its_change_time(self):
        import datetime as dtm
        import psycopg
        from operating.pg import business_views as bv, business_views_reads as reads
        reads.hook()
        with psycopg.connect(self.dsn, autocommit=True) as c:
            def server():
                with c.cursor(name="srv", withhold=True) as sc:
                    sc.execute("SELECT * FROM biz.customers")
                    return sc.fetchall()
            cases = {
                "server cursor": server,
                "write": lambda: c.execute("UPDATE biz.customers SET note = note "
                                           "WHERE handle = 'h1'"),
                "stream": lambda: list(c.cursor().stream("SELECT * FROM biz.customers")),
                "parameters JSON cannot bind again": lambda: c.execute(
                    "SELECT * FROM biz.customers WHERE %s::date IS NOT NULL",
                    (dtm.date(2026, 1, 1),)).fetchall(),
            }
            for what, run in cases.items():
                with self.subTest(what), reads.measure() as read:
                    c.execute("SELECT handle FROM biz.customers WHERE handle = 'h2'").fetchall()
                    run()
                    self.assertEqual(read.probed(bv.VIEWS, "sales_orders"), [])
            # the same statement read twice with two answers
            with reads.measure() as read:
                c.execute("SELECT name FROM biz.customers WHERE handle = 'h3'").fetchall()
                c.execute("UPDATE biz.customers SET name = 'x' WHERE handle = 'h3'")
                c.execute("SELECT name FROM biz.customers WHERE handle = 'h3'").fetchall()
            c.execute("UPDATE biz.customers SET name = 'name 3' WHERE handle = 'h3'")
            self.assertEqual(read.probed(bv.VIEWS, "sales_orders"), [])
            # a statement naming the view itself too moves with the view's own rebuild
            with reads.measure() as read:
                c.execute("SELECT * FROM biz.customers c JOIN biz.suppliers s USING (handle) "
                          "WHERE c.handle = 'h4'").fetchall()
            self.assertEqual(read.probed(bv.VIEWS, "suppliers"), [])
            self.assertEqual(read.probed(bv.VIEWS, "sales_orders"), ["customers", "suppliers"])
            # work handed to another process: nothing is probed
            with reads.measure() as read:
                c.execute("SELECT * FROM biz.customers WHERE handle = 'h4'").fetchall()
                reads.elsewhere()
            self.assertEqual(read.probed(bv.VIEWS, "sales_orders"), [])
        # the rule: a changed read view not probed (or no judge) is a move, as before
        from operating.pg import business_views_access as access
        began = dtm.datetime(2026, 1, 1, tzinfo=dtm.timezone.utc)
        notes = {access.READ_AT_NOTE: began.isoformat(),
                 access.READ_VIEWS_NOTE: ["customers", "suppliers"],
                 access.READ_PROBED_NOTE: ["customers"]}
        later = {"customers": began + dtm.timedelta(1), "suppliers": began}
        asked = []
        self.assertFalse(access.inputs_moved(notes, later, lambda v: asked.append(v) or True))
        self.assertEqual(asked, [["customers"]])
        self.assertTrue(access.inputs_moved(notes, later, lambda v: False))
        self.assertTrue(access.inputs_moved(notes, later))
        both = dict(later, suppliers=began + dtm.timedelta(1))
        self.assertTrue(access.inputs_moved(notes, both, lambda v: True))
        self.assertTrue(access.inputs_moved({**notes, access.READ_PROBED_NOTE: "junk"}, later,
                                            lambda v: True))


class LinkShareFolders(unittest.TestCase):
    def test_a_run_folder_is_private_and_old_leftovers_are_swept(self):
        """A refresh's link folder is made 0700 under the process's own temp folder and goes
        with the run; at a run's start the folders killed refreshes left are swept, only
        this user's, only those older than a day, never a symlink's target."""
        import os
        import tempfile
        import time
        from operating.pg import link_share
        with tempfile.TemporaryDirectory() as place:
            old = os.path.join(place, link_share.PREFIX + "old")
            fresh = os.path.join(place, link_share.PREFIX + "new")
            target = os.path.join(place, "kept")
            for d in (old, fresh, target):
                os.mkdir(d)
            os.utime(old, (time.time() - 2 * 86400,) * 2)
            os.utime(target, (time.time() - 2 * 86400,) * 2)
            os.symlink(target, os.path.join(place, link_share.PREFIX + "link"))
            with mock.patch.object(link_share.tempfile, "gettempdir", return_value=place):
                self.assertEqual(link_share.sweep_stale(), 1)
                from operating.tmp import process_dir
                with link_share.run() as folder:
                    self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
                    self.assertEqual(os.path.dirname(folder), str(process_dir()))
            self.assertFalse(os.path.exists(folder))
            self.assertEqual(sorted(p for p in os.listdir(place) if p != "plx-tmp"),
                             sorted([link_share.PREFIX + "new", link_share.PREFIX + "link",
                                     "kept"]))


class SharedMemoAndStaleViewPgTests(unittest.TestCase):
    """End-to-end Postgres tests using the full ``business_views`` test fixture."""

    @classmethod
    def setUpClass(cls):
        from operating.tests import test_business_views as tbv
        tbv.BusinessViews.setUpClass.__func__(cls)
        cls.schema = tbv.SCHEMA
        cls.as_of = tbv.AS_OF

    def test_stale_views_and_view_state_respect_links_and_staff_no_links(self):
        import psycopg
        from operating.pg import business_views as bv, change_feed, view_state as vs
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(change_feed.DDL)
            try:
                c.execute("INSERT INTO ontology.change_cycles (name, source) VALUES "
                          "('t', 'delta')")
                c.execute("UPDATE biz.state SET notes = notes || '{\"feed\": 0}'::jsonb")
                # Person link-only row must NOT dirty staff (reads_links=False)
                c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, "
                          "kind) VALUES (1, 'Person:p1', 'Person', 'l')")
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", self.as_of), [])
                self.assertIsNone(vs.live_newest(c)["staff"])
                # Real Person change ('c') MUST dirty staff
                c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, "
                          "kind) VALUES (1, 'Person:p1', 'Person', 'c')")
                self.assertEqual(bv.stale_views(c, bv.VIEWS, "moved", self.as_of), ["staff"])
                self.assertIsNotNone(vs.live_newest(c)["staff"])
            finally:
                c.execute("DROP TABLE IF EXISTS ontology.change_feed, ontology.change_cycles, "
                          "ontology.change_cursors")

    def test_po_events_freshness_rebuilds_only_purchase_order_views(self):
        import psycopg
        from operating.pg import business_views as bv, business_views_parallel as par
        from operating.pg import change_feed, view_state as vs
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(change_feed.DDL)
            c.execute("CREATE SCHEMA IF NOT EXISTS assist")
            c.execute(
                "CREATE TABLE IF NOT EXISTS assist.po_events ("
                "source text NOT NULL, message_key text NOT NULL, handles text[] NOT NULL, "
                "said_at timestamptz NOT NULL, events jsonb NOT NULL DEFAULT '[]'::jsonb, "
                "status text NOT NULL, read_at timestamptz NOT NULL DEFAULT now(), "
                "PRIMARY KEY (source, message_key))"
            )
            try:
                c.execute("TRUNCATE assist.po_events")
                c.execute("UPDATE biz.state SET notes = (notes - 'po_events') || '{\"feed\": 0}'::jsonb")
                digest = c.execute("SELECT digest FROM biz.state LIMIT 1").fetchone()[0]
                # Screened or empty-events rows do not dirty any view
                c.execute(
                    "INSERT INTO assist.po_events (source, message_key, handles, said_at, "
                    "events, status, read_at) VALUES "
                    "('emails', 'm-screened', ARRAY['h1'], now(), '[]'::jsonb, 'screened', "
                    "now() + interval '1 hour'), "
                    "('emails', 'm-empty', ARRAY['h2'], now(), '[]'::jsonb, 'ok', "
                    "now() + interval '1 hour')"
                )
                self.assertEqual(bv.stale_views(c, bv.VIEWS, digest, self.as_of), [])
                # A real ok delivery/ETA event dirties ONLY purchase_orders + purchase_order_lines
                # even when digest == now (no ontology delta ran)
                c.execute(
                    "INSERT INTO assist.po_events (source, message_key, handles, said_at, "
                    "events, status, read_at) VALUES "
                    "('emails', 'm-deliv', ARRAY['h3'], now(), "
                    "'[{\"po\": \"po-1\", \"kind\": \"delivered\"}]'::jsonb, 'ok', "
                    "now() + interval '1 hour')"
                )
                self.assertEqual(
                    bv.stale_views(c, bv.VIEWS, digest, self.as_of),
                    ["purchase_orders", "purchase_order_lines"],
                )
                live = vs.live_newest(c)
                self.assertIsNotNone(live["purchase_orders"])
                self.assertIsNotNone(live["purchase_order_lines"])
                self.assertIsNone(live["sales_orders"])
                # Rebuilding both records the po_events watermark and clears staleness
                built, failed = par._each(
                    self.dsn, ["purchase_orders", "purchase_order_lines"],
                    self.schema, self.as_of, digest,
                )
                self.assertEqual(failed, {})
                self.assertEqual([g["view"] for g in built],
                                 ["purchase_orders", "purchase_order_lines"])
                self.assertEqual(bv.stale_views(c, bv.VIEWS, digest, self.as_of), [])
            finally:
                c.execute("DROP TABLE IF EXISTS assist.po_events")
                c.execute("DROP TABLE IF EXISTS ontology.change_feed, ontology.change_cycles, "
                          "ontology.change_cursors")

    def test_a_read_view_that_moved_where_no_probe_read_leaves_the_view_as_a_rebuild_makes_it(
            self):
        """12-18 live: purchase_orders read ``emails`` (the supplier's mailed dates joined to
        their message) and was rebuilt every run because ``emails`` moves in place, changing
        no row. On a real build: the probe is kept; ``emails`` moving in a column the build
        never read keeps the view, and a rebuild then makes exactly its rows; moving what it
        read rebuilds it."""
        import datetime as dtm
        import json
        import psycopg
        from operating.pg import business_views as bv, business_views_access as access
        from operating.pg import business_views_parallel as par
        view = "purchase_orders"

        def dump():
            with psycopg.connect(self.dsn) as c:
                return sorted(map(repr, c.execute(f"SELECT * FROM {bv.SCHEMA}.{view}")))
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(PROBES_MIGRATION.read_text(encoding="utf-8"))
            c.execute("CREATE SCHEMA IF NOT EXISTS assist")
            c.execute("CREATE TABLE IF NOT EXISTS assist.po_events (source text NOT NULL, "
                      "message_key text NOT NULL, handles text[] NOT NULL, said_at timestamptz "
                      "NOT NULL, events jsonb NOT NULL DEFAULT '[]'::jsonb, status text NOT "
                      "NULL, read_at timestamptz NOT NULL DEFAULT now(), "
                      "PRIMARY KEY (source, message_key))")
            kept_notes = c.execute(f"SELECT notes FROM {bv.SCHEMA}.state WHERE view = 'emails'"
                                   ).fetchone()
            mail, other = "graph-mail://probe/1", "graph-mail://probe/2"
            for h, oid in ((mail, "Email:probe-1"), (other, "Email:probe-2")):
                c.execute(f"INSERT INTO {bv.SCHEMA}.emails (handle, object_ids, message_id, "
                          "subject) VALUES (%s, ARRAY[%s], %s, 's')", (h, oid, h))
            c.execute("INSERT INTO assist.po_events (source, message_key, handles, said_at, "
                      "events, status) VALUES ('emails', 'm-probe', ARRAY[%s], now(), %s::jsonb, "
                      "'ok')", (mail, json.dumps([{"po": "po-x", "kind": "eta",
                                                   "date": "2026-02-01",
                                                   "eta_means": "arrive"}])))
        try:
            _got, failed = par._each(self.dsn, [view], self.schema, self.as_of, None)
            self.assertEqual(failed, {})
            with psycopg.connect(self.dsn, autocommit=True) as c:
                notes, digest = c.execute(f"SELECT notes, digest FROM {bv.SCHEMA}.state "
                                          "WHERE view = %s", (view,)).fetchone()
                notes = notes if isinstance(notes, dict) else json.loads(notes or "{}")
                self.assertIn("emails", notes[access.READ_VIEWS_NOTE])
                self.assertEqual(notes[access.READ_PROBED_NOTE], ["emails"])
                self.assertTrue(c.execute(f"SELECT count(*) FROM {bv.SCHEMA}.view_probes WHERE "
                                          "view = %s AND rows > 0", (view,)).fetchone()[0])
                after = (dtm.datetime.now(dtm.timezone.utc) + dtm.timedelta(minutes=1))
                c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = notes || %s::jsonb WHERE "
                          "view = 'emails'", (json.dumps({access.CHANGED_AT_NOTE:
                                                          after.isoformat()}),))

                def judge():
                    said: dict = {}
                    got = access.stale_views(c, {view: bv.VIEWS[view]}, digest, self.as_of,
                                             said=said)
                    return got, said
                before = dump()
                c.execute(f"UPDATE {bv.SCHEMA}.emails SET subject = 'moved' WHERE handle = %s",
                          (mail,))   # a column no probe read
                c.execute(f"UPDATE {bv.SCHEMA}.emails SET object_ids = ARRAY['Email:x'] WHERE "
                          "handle = %s", (other,))   # a row no probe read
                got, said = judge()
                self.assertEqual(got, [], said)
                self.assertEqual(list(said), ["inputs_same"])
                self.assertEqual(said["inputs_same"][view]["views"], ["emails"])
            _got, failed = par._each(self.dsn, [view], self.schema, self.as_of, None)
            self.assertEqual(failed, {})
            self.assertEqual(dump(), before)   # kept as a rebuild makes it
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = notes || %s::jsonb WHERE "
                          "view = 'emails'", (json.dumps({access.CHANGED_AT_NOTE: (
                              dtm.datetime.now(dtm.timezone.utc) + dtm.timedelta(minutes=1)
                          ).isoformat()}),))
                c.execute(f"UPDATE {bv.SCHEMA}.emails SET object_ids = ARRAY['Email:moved'] "
                          "WHERE handle = %s", (mail,))   # what the build read of it
                got, said = judge()
                self.assertEqual(got, [view], said)
                self.assertIn("other rows", said["inputs_moved"][view]["why"])
        finally:
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute("DROP TABLE IF EXISTS assist.po_events")
                c.execute(f"DELETE FROM {bv.SCHEMA}.emails WHERE handle LIKE 'graph-mail://probe/%'")
                if kept_notes is not None:   # the other tests' emails as it was
                    c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = %s::jsonb WHERE "
                              "view = 'emails'", (json.dumps(kept_notes[0]),))
            par._each(self.dsn, [view], self.schema, self.as_of, None)   # read nothing of it

    def test_a_link_of_a_type_no_build_read_leaves_the_view_as_a_rebuild_makes_it(self):
        """The precise rule's claim on real builds: every view whose build read named link
        types is rebuilt after a link of a type it did not read is added at records it
        reads; its rows are the same. Its notes say what it read."""
        import json
        import psycopg
        from operating.pg import business_views as bv, business_views_parallel as par
        names = [n for n, v in bv.VIEWS.items() if v.fill is None]
        built, failed = par._each(self.dsn, names, self.schema, self.as_of, None)
        self.assertEqual(failed, {})

        def dump(n):
            with psycopg.connect(self.dsn) as c:
                return sorted(map(repr, c.execute(f"SELECT * FROM {bv.SCHEMA}.{n}")))
        with psycopg.connect(self.dsn, autocommit=True) as c:
            notes = {v: (n if isinstance(n, dict) else json.loads(n or "{}")).get("read_links")
                     for v, n in c.execute(f"SELECT view, notes FROM {bv.SCHEMA}.state")}
        self.assertTrue(all(notes.get(n) is not None for n in names), notes)
        typed = [n for n in names if isinstance(notes[n], list)]
        self.assertTrue(typed, notes)
        checked = []
        for n in typed:
            with self.subTest(view=n):
                v = bv.VIEWS[n]
                with psycopg.connect(self.dsn, autocommit=True) as c:
                    ends = [r[0] for r in c.execute(
                        "SELECT object_id FROM ontology.objects WHERE object_type = ANY(%s) "
                        "ORDER BY object_id LIMIT 2", (list(v.reads),))]
                if len(ends) < 2:
                    continue
                before = dump(n)
                unread = "Zz.never_read_by_any_view"
                self.assertNotIn(unread, notes[n])
                with psycopg.connect(self.dsn, autocommit=True) as c:
                    c.execute(f"INSERT INTO ontology.link_rows ({', '.join(LINK_COLS)}) VALUES "
                              f"({', '.join(['%s'] * len(LINK_COLS))})",
                              _link(f"unread-{n}", unread, ends[0], ends[1]))
                try:
                    _b, again = par._each(self.dsn, [n], self.schema, self.as_of, None)
                    self.assertEqual(again, {})
                    self.assertEqual(dump(n), before)
                    checked.append(n)
                finally:
                    with psycopg.connect(self.dsn, autocommit=True) as c:
                        c.execute("DELETE FROM ontology.link_rows WHERE link_id = %s",
                                  (f"unread-{n}",))
        self.assertTrue(checked, f"no view rebuilt and compared ({typed})")
        # the heaviest view on the box (1.27M rows, 11-13 min a rebuild) is among them
        self.assertIn("stock_history", checked, (typed, checked))

    def test_a_view_that_read_another_view_follows_its_changes(self):
        """A build's statements naming another business view make it an input (measured,
        never declared: 12-15 the certificates read emails' parties outside the feed and
        sat 107 rows behind, called current). Once that view changes after the reader's
        build began the reader is stale; before, nothing moves it."""
        import datetime as dtm
        import json
        import psycopg
        from operating.pg import business_views as bv, business_views_access as access
        from operating.pg import business_views_reads as reads
        reads.hook()
        reader, read_view = "sales_orders", "customers"
        with psycopg.connect(self.dsn, autocommit=True) as c:
            with reads.measure() as read:   # a statement of the reader's build
                c.execute(f"SELECT count(*) FROM {bv.SCHEMA}.{read_view}").fetchone()
                c.execute(f"SELECT count(*) FROM {bv.SCHEMA}.{reader}").fetchone()  # its own
            self.assertEqual(read.views(bv.VIEWS, reader), [read_view])
            notes, digest = c.execute(f"SELECT notes, digest FROM {bv.SCHEMA}.state WHERE "
                                      "view = %s", (reader,)).fetchone()
            notes = notes if isinstance(notes, dict) else json.loads(notes or "{}")
            began = dtm.datetime.now(dtm.timezone.utc)
            try:
                c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = notes || %s::jsonb WHERE "
                          "view = %s", (json.dumps({access.READ_VIEWS_NOTE: [read_view],
                                                    access.READ_AT_NOTE: began.isoformat()}),
                                        reader))
                for at, want in ((began - dtm.timedelta(minutes=1), []),
                                 (began + dtm.timedelta(seconds=5), [reader])):
                    c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = notes || %s::jsonb WHERE "
                              "view = %s", (json.dumps({access.CHANGED_AT_NOTE: at.isoformat()}),
                                            read_view))
                    self.assertEqual(access.stale_views(c, {reader: bv.VIEWS[reader]}, digest,
                                                        self.as_of), want, at)
            finally:
                c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = %s::jsonb WHERE view = %s",
                          (json.dumps(notes), reader))

    def test_a_rebuild_that_changed_no_row_keeps_when_its_rows_last_changed(self):
        """12-16 live: one view or another was rebuilt every 1-4 minutes and each build
        moved its build time, which the API's pages and the views built on it read as a
        change (every kept page of every reader went stale). A rebuild whose report says
        no row changed (``access.changed``) keeps the view's last change time, so the
        API's per-view marks (``page_views.view_marks``) stay; one that changed rows moves
        it. Measured on real builds, never declared per view."""
        import json
        import psycopg
        from operating.pg import business_views as bv, business_views_access as access
        from operating.pg import business_views_parallel as par
        from operator_api.page_views import view_marks
        mark = "2026-01-02T03:04:05+00:00"
        checked = []
        for n in [n for n, v in bv.VIEWS.items() if v.fill is None][:12]:
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = notes || %s::jsonb "
                          "WHERE view = %s", (json.dumps({access.CHANGED_AT_NOTE: mark}), n))
                before = view_marks(c, bv.SCHEMA)
                built_before = c.execute(f"SELECT built_at FROM {bv.SCHEMA}.state WHERE "
                                         "view = %s", (n,)).fetchone()
            got, failed = par._each(self.dsn, [n], self.schema, self.as_of, None)
            self.assertEqual(failed, {})
            with psycopg.connect(self.dsn, autocommit=True) as c:
                notes = c.execute(f"SELECT notes FROM {bv.SCHEMA}.state WHERE view = %s",
                                  (n,)).fetchone()[0]
                after = view_marks(c, bv.SCHEMA)
            notes = notes if isinstance(notes, dict) else json.loads(notes or "{}")
            with self.subTest(view=n):
                self.assertIsNotNone(built_before)
                if access.changed(got[-1]):
                    self.assertNotEqual(notes.get(access.CHANGED_AT_NOTE), mark)
                else:
                    self.assertEqual(notes.get(access.CHANGED_AT_NOTE), mark)
                    self.assertEqual(dict(after)[n], mark)
                    self.assertEqual(after, before)
                    checked.append(n)
        self.assertTrue(checked, "no rebuild without a change among the views built")

    def test_a_view_built_before_its_reads_were_measured_is_rebuilt_once(self):
        """After the deploy: a view whose notes say nothing of what it read is never judged
        current by the rules that need them; rebuilt once, then measured."""
        import json
        import psycopg
        from operating.pg import business_views as bv, business_views_access as access
        from operating.pg import business_views_parallel as par
        view = "sales_orders"
        par._each(self.dsn, [view], self.schema, self.as_of, None)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            notes, digest = c.execute(f"SELECT notes, digest FROM {bv.SCHEMA}.state WHERE "
                                      "view = %s", (view,)).fetchone()
            notes = notes if isinstance(notes, dict) else json.loads(notes or "{}")
            for key in (access.READ_AT_NOTE, access.READ_LINKS_UNIVERSE_NOTE):
                self.assertIn(key, notes)
            self.assertEqual(access.stale_views(c, {view: bv.VIEWS[view]}, digest, self.as_of), [])
            old = {k: v for k, v in notes.items() if k not in (
                access.READ_AT_NOTE, access.READ_VIEWS_NOTE, access.READ_LINKS_NOTE,
                access.READ_LINKS_UNIVERSE_NOTE)}
            c.execute(f"UPDATE {bv.SCHEMA}.state SET notes = %s::jsonb WHERE view = %s",
                      (json.dumps(old), view))
            self.assertEqual(access.stale_views(c, {view: bv.VIEWS[view]}, digest, self.as_of),
                             [view])
        par._each(self.dsn, [view], self.schema, self.as_of, None)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            digest = c.execute(f"SELECT digest FROM {bv.SCHEMA}.state WHERE view = %s",
                               (view,)).fetchone()[0]
            self.assertEqual(access.stale_views(c, {view: bv.VIEWS[view]}, digest, self.as_of), [])

    def test_each_link_type_is_read_once_and_every_view_counts_it(self):
        """``Reader.link_rows`` reads a link type once, at every tier, and serves every later
        ask from it: the rows a read of the store for the same types and tiers gives, each
        type's in the store's order; every ask, read or taken, counts its link types in the
        views building (their read sets decide staleness). Through a refresh's folder
        (``link_share``) another process's Reader takes them with no statement; the folder
        goes with the run; a folder without the refresh's feed mark is refused."""
        import os
        from operating.pg import business_views as bv, business_views_reads as reads
        from operating.pg import link_share
        from operating.pg.sqlite_compat import PgCompatConnection
        real = bv.Reader._link_rows
        stmts: list = []

        def counting(rd, types, tiers):
            stmts.append(tuple(types))
            return real(rd, types, tiers)

        def reader():
            conn = PgCompatConnection(self.dsn)
            self.addCleanup(conn.close)
            return bv.Reader(conn, self.schema)
        a, b = "Customer.same_record_as", "SalesInvoice.bills"
        plain = reader()
        cases = [([a, b], ["verified", "reviewed"]), ([a], ["lead"]), ([b], None),
                 ([b, a], None), ([a], ["verified", "reviewed", "lead", "corroborated"])]
        rd = reader()
        with mock.patch.object(bv.Reader, "_link_rows", counting):
            for types, tiers in cases:
                with reads.measure() as took:
                    got = rd.link_rows(types, tiers)
                fresh = real(plain, types, tiers)
                self.assertEqual(sorted(got), sorted(fresh), (types, tiers))
                for t in types:
                    self.assertEqual([r for r in got if r[3] == t],
                                     [r for r in fresh if r[3] == t], (types, tiers))
                self.assertEqual(took.note(), sorted(types))
        self.assertEqual(stmts, [(a, b)])   # one read of both types, every later ask served
        self.assertGreater(len(rd.link_rows([a, b], None)), 0)
        rd.keep_links({b})
        self.assertEqual(sorted(rd._link_cache), [b])
        stmts.clear()
        with link_share.run() as folder, mock.patch.object(bv.Reader, "_link_rows", counting):
            one, two = reader(), reader()
            one.share = link_share.open_share(folder)
            two.share = link_share.open_share(folder)
            first = one.link_rows([a, b], None)
            with reads.measure() as took:
                second = two.link_rows([b, a], ["verified"])
            self.assertEqual(stmts, [(a,), (b,)])   # the second Reader ran no statement
            self.assertEqual(sorted(second), sorted(r for r in first if r[4] == "verified"))
            self.assertEqual(took.note(), sorted([a, b]))
            self.assertEqual((one.share.read, two.share.loaded), (2, 2))
        self.assertFalse(os.path.exists(folder))
        with self.assertRaisesRegex(ValueError, "feed mark"):
            bv.build_many(self.dsn, ["customers"], schema=self.schema, as_of=self.as_of,
                          link_folder="/nonexistent")

    def test_a_refresh_shares_one_link_folder_under_one_feed_mark(self):
        """The refresh hands every build process the run's link folder and the feed head it
        took before the folder held anything: each built view's feed mark is that one (a
        link read early in the run is never newer than a view's mark); the folder goes."""
        import json
        import os
        import psycopg
        from operating.pg import business_views as bv, business_views_parallel as par
        from operating.pg import change_feed
        seen: list = []
        real = par.build

        def watched(*a, **kw):
            seen.append((kw.get("link_folder"), kw.get("seen"),
                         os.path.isdir(kw.get("link_folder") or "")))
            return real(*a, **kw)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(change_feed.DDL)
            try:
                c.execute("INSERT INTO ontology.change_cycles (name, source) VALUES ('t', "
                          "'delta')")
                c.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, object_type, "
                          "kind) VALUES (1, 'Customer:x', 'Customer', 'c')")
                head = bv.feed_head(c)
                with mock.patch.object(par, "build", watched):
                    got = bv.refresh(self.dsn, schema=self.schema, as_of=self.as_of)
                marks = {v: (n if isinstance(n, dict) else json.loads(n or "{}")).get("feed")
                         for v, n in c.execute(f"SELECT view, notes FROM {bv.SCHEMA}.state")}
            finally:
                c.execute("DROP TABLE IF EXISTS ontology.change_feed, ontology.change_cycles, "
                          "ontology.change_cursors")
        self.assertTrue(seen)
        self.assertEqual({(f is not None, s, d) for f, s, d in seen}, {(True, head, True)})
        self.assertFalse(any(os.path.exists(f) for f, _s, _d in seen))
        built = [g["view"] for g in got.get("built", ())
                 if isinstance(g, dict) and bv.VIEWS[g["view"]].fill is None]
        self.assertTrue(built)
        self.assertEqual({marks[n] for n in built}, {head})

    def test_co_located_pairs_share_reader_memo_and_isolate_errors(self):
        import psycopg
        from operating.pg import business_views as bv, business_views_parallel as par

        pairs = [
            ["customer_balances", "receivable_documents"],
            ["supplier_invoices", "supplier_balances"],
            ["sales_orders", "sales_order_lines"],
            ["sales_invoices", "sales_invoice_lines"],
            ["purchase_orders", "purchase_order_lines"],
        ]

        def dump(names):
            with psycopg.connect(self.dsn) as c:
                return {n: sorted(map(repr, c.execute(
                    f"SELECT * FROM {bv.SCHEMA}.{n}").fetchall())) for n in names}

        for pair, shared_type in zip(
            pairs,
            ("RelSageArOpenDocument", "RelSageApOpenDocument", "SalesOrderLine",
             "SalesInvoice", "PurchaseOrderLine"),
        ):
            before = dump(pair)
            scans: list[str] = []
            real_records = bv.Reader.records

            def counting_records(self_rd, object_type, props):
                scans.append(object_type)
                return real_records(self_rd, object_type, props)

            with mock.patch.object(bv.Reader, "records", counting_records):
                built, failed = par._each(self.dsn, pair, self.schema, self.as_of, None)
            self.assertEqual(failed, {}, f"pair {pair} failed: {failed}")
            self.assertEqual([g["view"] for g in built], pair)
            self.assertEqual(
                scans.count(shared_type), 1,
                f"expected 1 scan of {shared_type} for {pair}, got {scans.count(shared_type)}: {scans}",
            )
            self.assertEqual(dump(pair), before, f"rows changed for {pair}")

        # Error isolation: first view fails, second view in the same shared-Reader batch succeeds
        real_stock = bv.VIEWS["stock"]
        bad_stock = type(real_stock)(**{**real_stock.__dict__,
                                        "build": lambda rd, as_of: (_ for _ in ()).throw(ValueError("boom"))})
        with mock.patch.dict(bv.VIEWS, {"stock": bad_stock}):
            built, failed = par._each(self.dsn, ["stock", "products"], self.schema, self.as_of, None)
        self.assertEqual([g["view"] for g in built], ["products"])
        self.assertIn("stock", failed)
        self.assertIn("ValueError: boom", failed["stock"])


if __name__ == "__main__":
    unittest.main()
