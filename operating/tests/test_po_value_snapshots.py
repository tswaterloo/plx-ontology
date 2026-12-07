"""Tests for PO value history:

1. Structural paired-currency rule (``business_views_contract.clear_money``,
   ``paired_currency_rows``, ``contract_rows``): NULLing any money column clears its
   ``<col>_currency``, cite, column marks, reads, link marks and names by construction;
   ``settle_total`` never leaves an orphan ``total_currency`` beside a NULL ``total``.
2. ``biz.po_value_snapshots`` (migration 0117, ``operating.pg.po_value_snapshots``):
   idempotent migration and daily change-tracked snapshot writer, Day 2 change appends a
   second row while keeping Day 1, retention of historical value after Sage clears ``total``
   on close, zero totals never snapshotted, strict DOOR v2 permission folding (including
   ``door.UNREADABLE`` and malformed/missing ``needs`` / ``col_class`` failing closed),
   retroactive permission tightening on historical + closed rows, ``biz.lineage`` sync for
   ``door.exclude()``, ``door._bump`` + ``revoked_epoch`` bumps, self-healing
   ``refresh_snapshots``, ``sql_views.follow``, and plain catalog documentation.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import unittest

from operating import ontology_tools_sql_catalog as catalog
from operating.pg import business_views as bv
from operating.pg import business_views_contract as contract
from operating.pg import business_views_supply_pricing as bvp
from operating.pg import door, po_value_snapshots as pvs, sql_views
from operating.tests import test_sql_views_install as tsv


class PairedCurrencyContract(unittest.TestCase):
    def test_clear_money_clears_amount_currency_cites_and_provenance(self) -> None:
        thing = bv.Thing([bv.Rec("PurchaseOrder:x:1", "PurchaseOrder", "portal.sage_po",
                                 "all", handles={"api://x/1@v1": "[]"})])
        row = bv.Row(thing)
        row.values.update({"total": Decimal("0"), "total_currency": "CAD"})
        row.cites["total"] = ["h1", "row.total"]
        row.cites["total_currency"] = ["h1", "row.cur"]
        row.col_marks["total"] = '["finance"]'
        row.col_marks["total_currency"] = '["finance"]'
        row.col_reads["total_currency"]["PurchaseOrder:x:1"].add("h1")
        row.col_link_marks["total_currency"].add('["finance"]')
        row.col_names["total_currency"] = {"Person:1"}

        contract.clear_money(row, "total")
        self.assertIsNone(row.values["total"])
        self.assertIsNone(row.values["total_currency"])
        self.assertNotIn("total", row.cites)
        self.assertNotIn("total_currency", row.cites)
        self.assertNotIn("total", row.col_marks)
        self.assertNotIn("total_currency", row.col_marks)
        self.assertNotIn("total_currency", row.col_reads)
        self.assertNotIn("total_currency", row.col_link_marks)
        self.assertNotIn("total_currency", row.col_names)

    def test_settle_total_clears_total_currency_and_basis_provenance(self) -> None:
        thing = bv.Thing([bv.Rec("PurchaseOrder:x:1", "PurchaseOrder", "portal.sage_po",
                                 "all", handles={"api://x/1@v1": "[]"})])
        row = bv.Row(thing)
        row.values.update({
            "total": Decimal("0"), "total_currency": "CAD", "total_basis": "header",
            "lines_total": Decimal("0"), "lines_total_currency": "CAD", "lines_basis": "verified",
        })
        row.col_reads["lines_basis"]["PurchaseOrderLine:1"].add("h1")
        row.col_link_marks["lines_basis"].add('["finance"]')
        bvp.settle_total(row)
        self.assertIsNone(row.values["total"])
        self.assertIsNone(row.values["total_currency"])
        self.assertIsNone(row.values["total_basis"])
        self.assertIsNone(row.values["lines_total"])
        self.assertIsNone(row.values["lines_total_currency"])
        self.assertIsNone(row.values["lines_basis"])
        self.assertNotIn("lines_basis", row.col_reads)
        self.assertNotIn("lines_basis", row.col_link_marks)

    def test_paired_currency_runs_before_stated_rows_and_clears_orphans(self) -> None:
        def build(rd, as_of):
            r1 = bv.Row()
            r1.values.update({"total": None, "total_currency": "USD", "total_basis": "stated",
                              "lines_total": Decimal("12.50"), "lines_total_currency": "USD"})
            r1.cites["total_currency"] = ["h", "p"]
            r1.col_marks["total_currency"] = '["pii"]'
            yield r1

        wrapped = contract.contract_rows(
            "probe_po", build, (("total_basis", ("total_currency",)),), ("total", "lines_total"))
        (got,) = list(wrapped(None, dt.date(2026, 12, 7)))
        self.assertIsNone(got.values["total"])
        self.assertIsNone(got.values["total_currency"])
        self.assertIsNone(got.values["total_basis"])  # stated_rows saw cleared NULL currency
        self.assertNotIn("total_currency", got.cites)
        self.assertNotIn("total_currency", got.col_marks)
        self.assertEqual(got.values["lines_total"], Decimal("12.50"))
        self.assertEqual(got.values["lines_total_currency"], "USD")

    def test_docs_state_plainly_history_before_snapshot_and_dedup_rule(self) -> None:
        from operating.pg import business_views_supply  # noqa: F401
        po_view = bv.VIEWS["purchase_orders"]
        self.assertGreaterEqual(po_view.version, 19)
        self.assertIn("po_value_snapshots", po_view.col("total").doc)
        self.assertIn("not stated", po_view.col("total").doc.lower())
        snap_doc, snap_cols = catalog.SNAPSHOT_ABOUT["po_value_snapshots"]
        self.assertIn("not stated", snap_doc.lower())
        self.assertIn("DISTINCT ON (po_handle)", snap_doc)
        self.assertIn("po_handle", snap_cols)
        self.assertIn("po_value_snapshots", catalog._dictionary())


class PoValueSnapshots(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        cls._install = classmethod(tsv.InstallOnLiveStore._install.__func__)
        tsv.InstallOnLiveStore.setUpClass.__func__(cls)
        sql = (MIGRATIONS_DIR / "0117_po_value_snapshots.sql").read_text(encoding="utf-8")
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute(sql)
            c.execute(sql)  # migration must be idempotent

    def conn(self):
        import psycopg
        c = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(c.close)
        return c

    def _insert_po(self, c, handle, po_num, total, *, status="open", day=dt.date(2026, 12, 7),
                   ac_id=None, ai_ok=True, oid="PurchaseOrder:snap:1"):
        if ac_id is None:
            ac_id = c.execute(
                "SELECT id FROM biz.access_classes WHERE NOT blocked ORDER BY id LIMIT 1"
            ).fetchone()[0]
        c.execute("DELETE FROM biz.purchase_orders WHERE handle = %s", (handle,))
        c.execute("DELETE FROM biz.lineage WHERE view = 'purchase_orders' AND handle = %s",
                  (handle,))
        c.execute(
            "INSERT INTO biz.purchase_orders "
            "(handle, po_number, supplier, vendor_number, status, total, total_currency, "
            "total_basis, source_systems, record_class, access_class, col_class, ai_ok, as_of) "
            "VALUES (%s, %s, 'Test Supplier', 'V1', %s, %s, 'CAD', 'header', 'sage', 'real', "
            "%s, 0, %s, %s)",
            (handle, po_num, status, total, ac_id, ai_ok, day),
        )
        c.execute(
            "INSERT INTO biz.lineage (view, handle, object_ids, read_ids, col_objects, cites, "
            "systems, copies) VALUES ('purchase_orders', %s, %s, '{}', '{}', '{}', '{sage}', 1)",
            (handle, [oid]),
        )
        self.addCleanup(lambda: c.execute(
            "DELETE FROM biz.purchase_orders WHERE handle = %s", (handle,)))
        self.addCleanup(lambda: c.execute(
            "DELETE FROM biz.lineage WHERE view IN ('purchase_orders', 'po_value_snapshots') "
            "AND (handle = %s OR handle LIKE %s)", (handle, f"po_value_snapshots:%:{handle}")))
        return ac_id

    def test_snapshot_tracks_changes_preserves_closed_sage_value_and_bumps_door(self) -> None:
        c = self.conn()
        c.execute("DELETE FROM biz.po_value_snapshots")
        day1 = dt.date(2026, 12, 7)
        day2 = dt.date(2026, 12, 8)
        day3 = dt.date(2026, 12, 9)
        day4 = dt.date(2026, 12, 10)

        self._insert_po(c, "po-snap-test-1", "PO-SNAP-1", Decimal("1250.50"), day=day1)
        # Zero total must never be snapshotted
        self._insert_po(c, "po-snap-zero", "PO-SNAP-0", Decimal("0"), day=day1,
                        oid="PurchaseOrder:snap:0")

        # Day 1: captures currently valued non-zero POs
        got1 = pvs.run(c, snapshot_date=day1)
        self.assertEqual(got1["snapshot_date"], day1.isoformat())
        self.assertTrue(got1["views"]["sql"])
        self.assertTrue(got1["views"]["page"])
        self.assertEqual(
            c.execute("SELECT count(*) FROM biz.po_value_snapshots WHERE po_handle = 'po-snap-zero'"
                      ).fetchone()[0], 0)
        self.assertEqual(
            c.execute(
                "SELECT status, total, total_currency FROM biz.po_value_snapshots "
                "WHERE po_handle = 'po-snap-test-1' AND snapshot_date = %s", (day1,)
            ).fetchone(), ("open", Decimal("1250.50"), "CAD"))

        # Idempotent re-run on Day 1 replaces only Day 1's rows
        got1_again = pvs.run(c, snapshot_date=day1)
        self.assertEqual(got1_again["removed_rows"], got1["added_rows"])
        self.assertEqual(got1_again["added_rows"], got1["added_rows"])

        # Day 2 with NO change -> 0 redundant rows added
        got2 = pvs.run(c, snapshot_date=day2)
        self.assertEqual(got2["added_rows"], 0)

        # Day 3: value changes -> appends Day 3 row while keeping Day 1 AND bumps door stamp!
        stamp_before = door.stamp(c, "biz")
        c.execute(
            "UPDATE biz.purchase_orders SET total = 1500.00 WHERE handle = 'po-snap-test-1'"
        )
        got3 = pvs.run(c, snapshot_date=day3)
        self.assertEqual(got3["added_rows"], 1)
        self.assertGreater(door.stamp(c, "biz"), stamp_before)

        # Day 4: Sage closes PO and clears total to NULL -> BOTH Day 1 and Day 3 remain!
        c.execute(
            "UPDATE biz.purchase_orders SET status = 'closed', total = NULL, "
            "total_currency = NULL, total_basis = NULL WHERE handle = 'po-snap-test-1'"
        )
        pvs.run(c, snapshot_date=day4)
        history = c.execute(
            "SELECT snapshot_date, status, total, total_currency FROM biz.po_value_snapshots "
            "WHERE po_handle = 'po-snap-test-1' ORDER BY snapshot_date"
        ).fetchall()
        self.assertEqual(history, [
            (day1, "open", Decimal("1250.50"), "CAD"),
            (day3, "open", Decimal("1500.00"), "CAD"),
        ])

    def test_retroactive_permission_tightening_and_lineage_sync(self) -> None:
        c = self.conn()
        c.execute("DELETE FROM biz.po_value_snapshots")
        day1 = dt.date(2026, 12, 7)
        day2 = dt.date(2026, 12, 8)

        self._insert_po(c, "po-perm-1", "PO-PERM-1", Decimal("900.00"), day=day1,
                        oid="PurchaseOrder:perm:1")
        pvs.run(c, snapshot_date=day1)

        # Lineage row must exist for the historical snapshot row
        snap_handle = f"po_value_snapshots:{day1.isoformat()}:po-perm-1"
        lin = c.execute(
            "SELECT object_ids FROM biz.lineage WHERE view = 'po_value_snapshots' AND handle = %s",
            (snap_handle,),
        ).fetchone()
        self.assertEqual(lin, (["PurchaseOrder:perm:1"],))

        # Now close the PO (total = NULL) AND tighten its permissions (OWNER_KEY + ai_ok=false)
        from operating.pg.access_classes import OWNER_KEY
        owner_ac = pvs._access_ids(c, "biz", [((OWNER_KEY,), ("[]",), (), False)])[
            ((OWNER_KEY,), ("[]",), (), False)
        ]
        revoked_before = door._revoked(c, "biz")
        c.execute(
            "UPDATE biz.purchase_orders SET status = 'closed', total = NULL, "
            "total_currency = NULL, access_class = %s, ai_ok = false WHERE handle = 'po-perm-1'",
            (owner_ac,),
        )
        got2 = pvs.run(c, snapshot_date=day2)
        self.assertGreaterEqual(got2["propagated_rows"], 1)
        row = c.execute(
            "SELECT access_class, ai_ok FROM biz.po_value_snapshots WHERE handle = %s",
            (snap_handle,),
        ).fetchone()
        self.assertEqual(row, (owner_ac, False))
        self.assertGreater(door._revoked(c, "biz"), revoked_before)

    def test_fold_pattern_fails_closed_on_unreadable_and_malformed_inputs(self) -> None:
        # Normal col_class marking folds into rec_marks
        folded = pvs._fold_pattern(
            (["api:portal.po"], ["[]"], [], False),
            ({"total": '["finance","pii"]'}, {}),
        )
        self.assertEqual(folded[0], ("api:portal.po",))
        self.assertIn('["finance","pii"]', folded[1])
        self.assertFalse(folded[3])

        # door.UNREADABLE in row doc_marks -> blocked=True and UNREADABLE stripped
        unr_row = pvs._fold_pattern((["api:portal.po"], ["[]"], [door.UNREADABLE], False), None)
        self.assertTrue(unr_row[3])
        self.assertNotIn(door.UNREADABLE, unr_row[2])

        # door.UNREADABLE in SNAP_COLS needs -> blocked=True and UNREADABLE stripped
        unr_col = pvs._fold_pattern(
            (["api:portal.po"], ["[]"], [], False),
            ({}, {"total": {"audience_keys": ["k1"], "rec_marks": ["[]"],
                            "doc_marks": [door.UNREADABLE], "blocked": False}}),
        )
        self.assertTrue(unr_col[3])
        self.assertNotIn(door.UNREADABLE, unr_col[2])

        # Missing 'blocked' in needs or non-mapping needs or missing col_class -> blocked=True
        self.assertTrue(pvs._fold_pattern(
            (["api:portal.po"], ["[]"], [], False),
            ({}, {"total": {"audience_keys": ["k1"]}}),
        )[3])
        self.assertTrue(pvs._fold_pattern(
            (["api:portal.po"], ["[]"], [], False),
            ({}, {"total": "bad"}),
        )[3])
        self.assertTrue(pvs._fold_pattern(
            (["api:portal.po"], ["[]"], [], False), None, col_class_missing=True
        )[3])
        self.assertTrue(pvs._fold_pattern(([], ["[]"], [], False), None)[3])

    def test_guarded_views_fail_closed_follow_and_refresh_self_heal(self) -> None:
        c = self.conn()
        c.execute("DELETE FROM biz.po_value_snapshots")
        self._insert_po(c, "po-follow-1", "PO-FLW-1", Decimal("500.00"),
                        oid="PurchaseOrder:flw:1")
        pvs.run(c, snapshot_date=dt.date(2026, 12, 7))

        dst = sql_views.guarded_schema()
        page = sql_views.page_schema()
        with c.transaction():
            c.execute(f"SET LOCAL ROLE {sql_views.ROLE}")
            self.assertEqual(
                c.execute(f"SELECT count(*) FROM {dst}.po_value_snapshots").fetchone()[0], 0)
        with c.transaction():
            c.execute(f"SET LOCAL ROLE {sql_views.PAGE_ROLE}")
            self.assertEqual(
                c.execute(f"SELECT count(*) FROM {page}.po_value_snapshots").fetchone()[0], 0)

        # Dropping guarded views -> sql_views.follow() recreates them cleanly
        c.execute(f"DROP VIEW IF EXISTS {dst}.po_value_snapshots")
        c.execute(f"DROP VIEW IF EXISTS {page}.po_value_snapshots")
        made = sql_views.follow(self.dsn, "biz")
        self.assertIn(f"{dst}.po_value_snapshots", made)
        self.assertIsNotNone(c.execute("SELECT to_regclass(%s)",
                                       (f"{page}.po_value_snapshots",)).fetchone()[0])

        # refresh_snapshots self-heals when purchase_orders' state stamp moves ahead even if
        # purchase_orders wasn't in `remade`
        c.execute("DELETE FROM biz.state WHERE view = 'po_value_snapshots'")
        out = {}
        pvs.refresh_snapshots(c, "biz", [], dt.date(2026, 12, 7), out)
        self.assertIn("po_value_snapshots", out)

        with self.assertRaises(ValueError):
            pvs.snapshot(c, schema="biz; DROP TABLE x")


if __name__ == "__main__":
    unittest.main()
