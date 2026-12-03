"""Wave 6A tests: sound change_feed link-end filtering (no false-dirty ERP view rebuilds
from comms mentions or cross-type reference links) and co-located paired views sharing
one ``Reader._memo`` across ``business_views_parallel``."""

from __future__ import annotations

import datetime as dt
import unittest
from unittest import mock

from operating.tests import pg_testdb
from operating.tests.test_pg_change_feed import LINK_COLS, _db, _link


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
