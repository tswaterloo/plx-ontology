"""PO value history keyed by the PO's record, never by the day's versioned handle
(``operating/pg/po_value_snapshots.py``, migration 0144).

12-14/15 live: every new version of a purchase order's record gave it a new ``po_handle``,
so the history read each re-versioned order as a new PO (15,521 "tracked" handles for 5,969
orders), a point-in-time sum by ``po_handle`` counted one order several times, and the
permission propagation (joined by ``po_handle``) no longer reached the order's older rows.
SYNTHETIC rows over the ``test_po_value_snapshots`` fixture; evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import unittest

from operating.pg import po_value_snapshots as pvs
from operating.tests import test_po_value_snapshots as tpv

D = [dt.date(2026, 12, 7) + dt.timedelta(days=i) for i in range(6)]
# the Ask's point-in-time question as the catalog tells it to ask: each PO's value on a day
AT_DAY = ("SELECT count(*), sum(total) FROM (SELECT DISTINCT ON (po_object_id) total FROM "
          "biz.po_value_snapshots WHERE snapshot_date <= %s AND record_class = 'real' AND "
          "po_object_id LIKE %s "
          "ORDER BY po_object_id, snapshot_date DESC) x")


class KeyedByRecord(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tpv.PoValueSnapshots.setUpClass.__func__(cls)

    conn = tpv.PoValueSnapshots.conn
    _insert_po = tpv.PoValueSnapshots._insert_po

    def _fresh(self, c):
        c.execute("DELETE FROM biz.po_value_snapshots")
        c.execute("DELETE FROM biz.lineage WHERE view = 'po_value_snapshots'")

    def test_a_new_version_of_the_order_is_the_same_po_and_its_history_follows_it(self):
        """A run after the order's record got a new version (a new handle) adds no row for an
        unchanged value, moves every history row's po_handle to the current row (the join
        still finds it), and a tightened access class reaches the rows read under the old
        version; a change of value is one new row; the Ask's point-in-time sum counts the
        order once."""
        c = self.conn()
        self._fresh(c)
        oid = "PurchaseOrder:rev:1"
        self._insert_po(c, "api://po/rev-1@v1", "PO-REV-1", Decimal("700.00"), day=D[0], oid=oid)
        mine = ("SELECT count(*) FROM biz.po_value_snapshots WHERE po_object_id = %s")
        first = pvs.run(c, snapshot_date=D[0])
        self.assertEqual(c.execute(mine, (oid,)).fetchone()[0], 1, first)
        c.execute("DELETE FROM biz.purchase_orders WHERE handle = 'api://po/rev-1@v1'")
        c.execute("DELETE FROM biz.lineage WHERE view = 'purchase_orders' AND "
                  "handle = 'api://po/rev-1@v1'")
        self._insert_po(c, "api://po/rev-1@v2", "PO-REV-1", Decimal("700.00"), day=D[1], oid=oid)
        second = pvs.run(c, snapshot_date=D[1])
        self.assertEqual((second["added_rows"], second["tracked_pos"], second["rehandled_rows"]),
                         (0, first["tracked_pos"], 1), second)
        self.assertEqual(c.execute(
            "SELECT po_handle, po_version_handle FROM biz.po_value_snapshots WHERE "
            "po_object_id = %s", (oid,)).fetchall(),
            [("api://po/rev-1@v2", "api://po/rev-1@v1")])
        # tightened on the current version: the row read under v1 follows (the 12-15 gap)
        from operating.pg.access_classes import OWNER_KEY
        pat = ((OWNER_KEY,), ("[]",), (), False)
        owner_ac = pvs._access_ids(c, "biz", [pat])[pat]
        c.execute("UPDATE biz.purchase_orders SET access_class = %s, ai_ok = false, total = 900 "
                  "WHERE handle = 'api://po/rev-1@v2'", (owner_ac,))
        third = pvs.run(c, snapshot_date=D[2])
        self.assertEqual(third["added_rows"], 1, third)
        self.assertEqual(c.execute(
            "SELECT snapshot_date, total, access_class, ai_ok, handle FROM "
            "biz.po_value_snapshots WHERE po_object_id = %s ORDER BY snapshot_date",
            (oid,)).fetchall(),
            [(D[0], Decimal("700.00"), owner_ac, False, f"po_value_snapshots:{D[0]}:{oid}"),
             (D[2], Decimal("900"), owner_ac, False, f"po_value_snapshots:{D[2]}:{oid}")])
        self.assertEqual(c.execute(AT_DAY, (D[1], oid)).fetchone(), (1, Decimal("700.00")))
        self.assertEqual(c.execute(AT_DAY, (D[2], oid)).fetchone(), (1, Decimal("900")))

    def test_a_record_that_forms_another_order_starts_that_orders_history(self):
        """12-15 live: a BC record joined in PO5602 on 12-08 was its own PO100408 on 12-14
        (8 of 5,969 records). The other order's value is a row even when the figure is the
        same; the earlier order's row keeps the handle it read and its own access class (a
        looser class of the new order never reaches it)."""
        c = self.conn()
        self._fresh(c)
        oid = "PurchaseOrder:form:1"
        self._insert_po(c, "api://po/form-1@v1", "PO-FORM-A", Decimal("40.00"), day=D[0],
                        oid=oid)
        pvs.run(c, snapshot_date=D[0])
        tight = c.execute("SELECT access_class FROM biz.po_value_snapshots WHERE "
                          "po_object_id = %s", (oid,)).fetchone()[0]
        c.execute("DELETE FROM biz.purchase_orders WHERE handle = 'api://po/form-1@v1'")
        c.execute("DELETE FROM biz.lineage WHERE view = 'purchase_orders' AND "
                  "handle = 'api://po/form-1@v1'")
        other = c.execute("SELECT id FROM biz.access_classes WHERE NOT blocked AND id <> %s "
                          "ORDER BY id LIMIT 1", (tight,)).fetchone()
        self._insert_po(c, "api://po/form-1@v2", "PO-FORM-B", Decimal("40.00"), day=D[1],
                        oid=oid, ac_id=other[0] if other else None)
        pvs.run(c, snapshot_date=D[1])
        self.assertEqual(c.execute(
            "SELECT snapshot_date, po_number, po_handle, access_class FROM "
            "biz.po_value_snapshots WHERE po_object_id = %s ORDER BY 1", (oid,)).fetchall(),
            [(D[0], "PO-FORM-A", "api://po/form-1@v1", tight),
             (D[1], "PO-FORM-B", "api://po/form-1@v2",
              c.execute("SELECT access_class FROM biz.po_value_snapshots WHERE "
                        "snapshot_date = %s AND po_object_id = %s", (D[1], oid)).fetchone()[0])])

    def test_an_order_no_record_keys_is_left_out_and_said(self):
        """A purchase_orders row whose handle is no version and whose lineage names no one
        record is not snapshotted under a guessed key: the run counts it and names it."""
        c = self.conn()
        self._fresh(c)
        self._insert_po(c, "api://po/nokey@v1", "PO-NOKEY", Decimal("10.00"), day=D[0],
                        oid="PurchaseOrder:nokey:1")
        c.execute("UPDATE biz.lineage SET object_ids = %s WHERE view = 'purchase_orders' AND "
                  "handle = 'api://po/nokey@v1'", (["PurchaseOrder:a:1", "PurchaseOrder:b:1"],))
        got = pvs.run(c, snapshot_date=D[0])
        self.assertEqual(got["keyed"]["unkeyed"], 1)
        self.assertIn("api://po/nokey@v1", got["keyed"]["unkeyed_handles_first_5"])
        self.assertEqual(c.execute("SELECT count(*) FROM biz.po_value_snapshots WHERE "
                                   "po_number = 'PO-NOKEY'").fetchone()[0], 0)


class Rekey(unittest.TestCase):
    """The live table as the old key left it (rows keyed by versioned handle, a new version
    read as a new PO) re-keyed by ``rekey``: verified counts, a dry run that writes nothing,
    a refusal that writes nothing, and an undo that puts back every row."""

    @classmethod
    def setUpClass(cls):
        tpv.PoValueSnapshots.setUpClass.__func__(cls)

    conn = tpv.PoValueSnapshots.conn
    _insert_po = tpv.PoValueSnapshots._insert_po

    def _old_shape(self, c):
        """The table as migration 0144 leaves a table holding rows: the old key, NULLable
        po_object_id."""
        c.execute("DELETE FROM biz.po_value_snapshots")
        c.execute("DELETE FROM biz.lineage WHERE view = 'po_value_snapshots'")
        c.execute("DROP TABLE IF EXISTS biz.po_value_snapshots_pre_rekey, "
                  "biz.po_value_snapshots_lineage_pre_rekey")
        c.execute("ALTER TABLE biz.po_value_snapshots DROP CONSTRAINT po_value_snapshots_pkey")
        c.execute("ALTER TABLE biz.po_value_snapshots ALTER COLUMN po_object_id DROP NOT NULL")
        c.execute("ALTER TABLE biz.po_value_snapshots ADD CONSTRAINT po_value_snapshots_pkey "
                  "PRIMARY KEY (snapshot_date, po_handle)")
        self.addCleanup(self._new_shape)

    def _new_shape(self):
        c = self.conn()
        c.execute("DELETE FROM biz.po_value_snapshots")
        c.execute("DELETE FROM biz.lineage WHERE view = 'po_value_snapshots'")
        c.execute("DROP TABLE IF EXISTS biz.po_value_snapshots_pre_rekey, "
                  "biz.po_value_snapshots_lineage_pre_rekey")
        c.execute("ALTER TABLE biz.po_value_snapshots DROP CONSTRAINT po_value_snapshots_pkey")
        c.execute("ALTER TABLE biz.po_value_snapshots ALTER COLUMN po_object_id SET NOT NULL")
        c.execute("ALTER TABLE biz.po_value_snapshots ADD CONSTRAINT po_value_snapshots_pkey "
                  "PRIMARY KEY (snapshot_date, po_object_id)")

    def _old_row(self, c, day, po_handle, total, object_ids, ac):
        handle = f"po_value_snapshots:{day}:{po_handle}"
        c.execute(
            "INSERT INTO biz.po_value_snapshots (snapshot_date, po_handle, po_number, supplier, "
            "vendor_number, status, total, total_currency, source_systems, record_class, "
            "access_class, col_class, ai_ok, handle) VALUES (%s, %s, 'PO', 'S', 'V', 'open', "
            "%s, 'CAD', 'sage', 'real', %s, 0, true, %s)", (day, po_handle, total, ac, handle))
        c.execute("INSERT INTO biz.lineage (view, handle, object_ids, read_ids, col_objects, "
                  "cites, systems, copies) VALUES ('po_value_snapshots', %s, %s, '{}', '{}', "
                  "'{}', '{sage}', 1)", (handle, object_ids))

    def _dump(self, c):
        return (sorted(map(repr, c.execute("SELECT * FROM biz.po_value_snapshots").fetchall())),
                sorted(map(repr, c.execute("SELECT * FROM biz.lineage WHERE view = "
                                           "'po_value_snapshots'").fetchall())))

    def _real_record(self, c):
        """A record of the fixture's store with a current version: (object id, its handle)."""
        return c.execute("SELECT object_id, l1_handle FROM ontology.object_versions WHERE "
                         "superseded_at IS NULL AND l1_handle LIKE '%%@%%' ORDER BY ver "
                         "LIMIT 1").fetchone()

    def test_rekey_merges_each_pos_versions_at_1_10_60_and_undo_puts_back_every_row(self):
        c = self.conn()
        ac = c.execute("SELECT id FROM biz.access_classes WHERE NOT blocked ORDER BY id "
                       "LIMIT 1").fetchone()[0]
        real_oid, real_handle = self._real_record(c)
        base = real_handle.rsplit("@", 1)[0]
        for n in (1, 10, 60):
            self._old_shape(c)
            # n orders, each seen under 3 versions: a value, the same value re-versioned,
            # a new value (2 rows of history each, 1 merged)
            for i in range(n):
                oid = [f"PurchaseOrder:rk:{i}"]
                self._old_row(c, D[0], f"api://po/rk-{i}@v1", Decimal(100 + i), oid, ac)
                self._old_row(c, D[1], f"api://po/rk-{i}@v2", Decimal(100 + i), oid, ac)
                self._old_row(c, D[2], f"api://po/rk-{i}@v3", Decimal(200 + i), oid, ac)
            # a joined order (two records): keyed by the one whose current version is the
            # same record as the handle read (an old version, gone from the store)
            two = [real_oid, "PurchaseOrder:other:9"]
            self._old_row(c, D[0], f"{base}@old1", Decimal("50"), two, ac)
            self._old_row(c, D[3], f"{base}@old2", Decimal("50"), two, ac)
            # the order's current row: history names it after the re-key
            self._insert_po(c, "api://po/rk-0@v4", "PO", Decimal(200), day=D[3],
                            oid="PurchaseOrder:rk:0")
            before = self._dump(c)
            truth = {d: c.execute(
                "SELECT count(*), sum(total) FROM (SELECT DISTINCT ON (l.object_ids) s.total "
                "FROM biz.po_value_snapshots s JOIN biz.lineage l ON l.view = "
                "'po_value_snapshots' AND l.handle = s.handle WHERE s.snapshot_date <= %s "
                "ORDER BY l.object_ids, s.snapshot_date DESC) x", (d,)).fetchone()
                for d in D[:4]}
            self.assertEqual(pvs.run(c, snapshot_date=D[4])["unkeyed_rows"], 3 * n + 2)

            dry = pvs.rekey(c)
            self.assertEqual(dry["rolled_back"][:7], "dry run")
            self.assertEqual(self._dump(c), before, n)
            self.assertIsNone(c.execute("SELECT to_regclass('biz.po_value_snapshots_pre_rekey')"
                                        ).fetchone()[0])
            got = pvs.rekey(c, apply=True)
            want = {"rows_before": 3 * n + 2, "rows_keyed": 3 * n + 2, "rows_merged": n + 1,
                    "rows_after": 2 * n + 1, "pos_after": n + 1, "days_reading_otherwise": 0,
                    "rows_without_lineage": 0}
            self.assertEqual({k: got[k] for k in want}, want, (n, got))
            self.assertEqual(dry["rows_after"], got["rows_after"])
            self.assertEqual(c.execute(
                "SELECT snapshot_date, total, po_handle, po_version_handle FROM "
                "biz.po_value_snapshots WHERE po_object_id = 'PurchaseOrder:rk:0' ORDER BY 1"
            ).fetchall(), [(D[0], Decimal(100), "api://po/rk-0@v4", "api://po/rk-0@v1"),
                           (D[2], Decimal(200), "api://po/rk-0@v4", "api://po/rk-0@v3")])
            self.assertEqual(c.execute(
                "SELECT count(*) FROM biz.po_value_snapshots WHERE po_object_id = %s",
                (real_oid,)).fetchone()[0], 1)
            for d, (pos, total) in truth.items():   # the Ask's question reads the truth
                self.assertEqual(c.execute(AT_DAY, (d, "%")).fetchone(), (pos, total), (n, d))
            # the next run writes again, and an unchanged order adds nothing
            nxt = pvs.run(c, snapshot_date=D[4])
            self.assertNotIn("skipped", nxt)
            self.assertEqual(c.execute("SELECT count(*) FROM biz.po_value_snapshots WHERE "
                                       "po_object_id = 'PurchaseOrder:rk:0'").fetchone()[0], 2)
            self.assertEqual(pvs.rekey(c), {"already_keyed": True})

            undone = pvs.undo_rekey(c)
            self.assertEqual(undone["rows_restored"], 3 * n + 2)
            self.assertEqual(self._dump(c), before, n)
            self.assertIsNone(c.execute("SELECT to_regclass('biz.po_value_snapshots_pre_rekey')"
                                        ).fetchone()[0])

    def test_a_row_no_record_keys_refuses_the_whole_rekey(self):
        """A row whose lineage names two records, neither the record its handle is: no key is
        guessed; the re-key refuses and writes nothing (no backup either)."""
        c = self.conn()
        ac = c.execute("SELECT id FROM biz.access_classes WHERE NOT blocked ORDER BY id "
                       "LIMIT 1").fetchone()[0]
        self._old_shape(c)
        self._old_row(c, D[0], "api://po/ok@v1", Decimal(1), ["PurchaseOrder:ok:1"], ac)
        self._old_row(c, D[0], "api://po/two@v1", Decimal(2),
                      ["PurchaseOrder:a:2", "PurchaseOrder:b:2"], ac)
        before = self._dump(c)
        with self.assertRaisesRegex(pvs.RekeyRefused, "1 of 2 rows name no one PO record"):
            pvs.rekey(c, apply=True)
        self.assertEqual(self._dump(c), before)
        self.assertIsNone(c.execute("SELECT to_regclass('biz.po_value_snapshots_pre_rekey')"
                                    ).fetchone()[0])


if __name__ == "__main__":
    unittest.main()
