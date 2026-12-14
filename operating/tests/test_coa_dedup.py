"""Contract C2 Certificates of Analysis deduplication across mail and SharePoint
(``operating.pg.coa_identity`` + ``operating.pg.door`` + ``operating.name_finder``):

* ``assign_certificate_keys`` computes deterministic per-row identity keys strictly from
  each row's own cells (``(product_code, lot)`` else ``(product, lot)``), deriving column
  markings from those cells and leaving unkeyed/noisy rows as ``None`` (zero cross-row
  inspection at build time).
* On Postgres, ``door.view_ddl`` wraps ``biz_sql.certificates_of_analysis`` and
  ``biz_page.certificates_of_analysis`` in one ``security_barrier`` view deduplicating
  strictly over the rows DOOR v2 admitted to the reader:
  - A reader holding both mail and SharePoint sees ONE row per certificate with
    ``source_systems = 'graph_mail,sharepoint'``, ``copies = 2``, ``copy_handles = [mail, sp]``,
    and coalesced linked handles across both sources.
  - A SharePoint-only reader sees ONLY the SharePoint copy (zero mail leak, zero lockout).
  - An excluded person's ``OWNER_KEY`` mail copy NEVER leaks to a non-owner, NEVER locks out
    SharePoint, and NEVER splits visible copies via date conflicts (zero 1-bit side-channel).
  - Conflicting non-null dates among a reader's admitted copies split cleanly into separate
    certificate rows while undated copies in that conflicting group stay separate.
  - Mixed ``real`` / ``test`` / ``pilot`` copies preserve C3 consistency across
    ``(record_class, pilot, is_test)``.
  - Marked ``product_code`` / ``lot`` propagates to ``certificate_key``; a reader lacking the
    mark sees ``certificate_key IS NULL``, ``'certificate_key'`` in ``withheld``, and no merge.
  - ``name_finder.statement`` skips base-table handle prefiltering for deduplicated COAs.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import unittest

from operating import name_finder, ontology_tools_sql_catalog as catalog
from operating.pg import business_views as bv
from operating.pg import coa_identity, door, sql_views
from operating.pg.access_classes import OWNER_KEY
from operating.tests import test_sql_views_install as tsv


def _coa_row(**values) -> bv.Row:
    row = bv.Row()
    row.values.update(values)
    return row


class CoaCertificateKeys(unittest.TestCase):
    def test_per_row_keys_and_column_mark_derivation(self) -> None:
        r_mail = _coa_row(product_code="002027", lot="FPAC-1930178")
        r_sp = _coa_row(product_code="002027", lot="FPAC1930178")
        r_marked = _coa_row(product_code="002027", lot="FPAC1930178")
        r_marked.col_marks["product_code"] = '["finance"]'
        p1 = _coa_row(product_code=None, product="Glycerin USP", lot="LOT-42")
        p2 = _coa_row(product_code="", product="Glycerin, USP!", lot="LOT42")
        short = _coa_row(product_code="&", lot="1", product="X")
        no_lot = _coa_row(product_code="RM01", lot=None, product="Valid Name")

        coa_identity.assign_certificate_keys([r_mail, r_sp, r_marked, p1, p2, short, no_lot])
        self.assertEqual(r_mail.values["certificate_key"], "code:002027|lot:fpac1930178")
        self.assertEqual(r_sp.values["certificate_key"], "code:002027|lot:fpac1930178")
        self.assertEqual(r_marked.col_marks.get("certificate_key"), '["finance"]')
        self.assertEqual(p1.values["certificate_key"], "prod:glycerinusp|lot:lot42")
        self.assertEqual(p2.values["certificate_key"], "prod:glycerinusp|lot:lot42")
        self.assertIsNone(short.values["certificate_key"])
        self.assertIsNone(no_lot.values["certificate_key"])

    def test_view_version_catalog_docs_and_name_finder(self) -> None:
        from operating.pg import business_views_chain_extra  # noqa: F401
        self.assertGreaterEqual(bv.VIEWS[coa_identity.VIEW].version, 5)
        entry = catalog._dictionary()[coa_identity.VIEW]
        self.assertIn("copies", entry["columns"])
        self.assertIn("copy_handles", entry["columns"])
        self.assertIn("certificate_key", entry["about"])
        # name_finder skips handle prefilter for deduplicated COAs while keeping it for customers
        stmt = name_finder.statement(
            "glyc",
            among={"customers": ["h-cust"], "certificates_of_analysis": ["h-mail"]},
        )
        self.assertIn("handle = ANY(ARRAY['h-cust']::text[])", stmt)
        self.assertNotIn("h-mail", stmt)


class CoaDedupPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._install = classmethod(tsv.InstallOnLiveStore._install.__func__)
        tsv.InstallOnLiveStore.setUpClass.__func__(cls)

    def conn(self):
        import psycopg
        c = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(c.close)
        return c

    def _alloc_class(self, c, aud: list[str], rec_marks: list[str] | None = None) -> int:
        from operating.pg import po_value_snapshots as pvs
        pat = (tuple(sorted(aud)), tuple(sorted(rec_marks or ["[]"])), (), False)
        return pvs._access_ids(c, "biz", [pat])[pat]

    def _alloc_col_class(self, c, marks_json: str) -> int:
        return c.execute(
            "INSERT INTO biz.col_classes (id, marks, needs) "
            "SELECT coalesce(max(id), 0) + 1, %s::jsonb, '{}'::jsonb "
            "FROM biz.col_classes ON CONFLICT (marks, needs) DO UPDATE SET marks = EXCLUDED.marks "
            "RETURNING id",
            (marks_json,),
        ).fetchone()[0]

    def _seed_copies(self, c):
        ac_sp = self._alloc_class(c, ["sharepoint:site-coa"])
        ac_mail = self._alloc_class(c, ["mail:user-a"])
        ac_owner = self._alloc_class(c, ["mail:excluded", OWNER_KEY])

        cc_sup = self._alloc_col_class(c, '{"supplier": "[\\"finance\\"]"}')
        cc_key = self._alloc_col_class(
            c, '{"product_code": "[\\"finance\\"]", "certificate_key": "[\\"finance\\"]"}')

        handles = [
            "sharepoint://coa/s1@1", "graph-mail://coa/m1@1", "graph-mail://coa/owner1@1",
            "sharepoint://coa/unkeyed1@1", "sharepoint://coa/unkeyed2@1",
            "sharepoint://coa/mix-test@1", "graph-mail://coa/mix-real@1",
            "sharepoint://coa/date1@1", "graph-mail://coa/date2@1", "graph-mail://coa/date-none@1",
            "sharepoint://coa/marked-key@1",
        ]
        c.execute("DELETE FROM biz.certificates_of_analysis WHERE handle = ANY(%s)", (handles,))
        self.addCleanup(lambda: c.execute(
            "DELETE FROM biz.certificates_of_analysis WHERE handle = ANY(%s)", (handles,)))

        # 1) Same COA in SharePoint (lot_handle), mail (po_handle + marked supplier), AND an
        #    excluded person's mailbox with a DIFFERENT document_date (must neither leak nor
        #    trigger a date-conflict split for non-owner readers!).
        # 2) Two unkeyed rows (stay separate).
        # 3) Mixed class group: SharePoint is 'test' (is_test=true), Mail is 'real' (is_test=false)
        #    -> winning C3 triple must be ('real', false, false).
        # 4) Conflicting non-null dates among visible copies -> split into 3 rows (date1, date2,
        #    undated).
        # 5) Copy with marked certificate_key -> masked to NULL, unmerged, 'certificate_key' in
        #    withheld.
        c.execute(
            "INSERT INTO biz.certificates_of_analysis "
            "(product, product_code, lot, document_date, supplier, certificate_key, "
            "lot_handle, po_handle, record_class, pilot, is_test, source_systems, handle, "
            "access_class, col_class, ai_ok) VALUES "
            "('Glycerin', 'RM100', 'LOT-7', '2026-01-10', 'ChemCo', 'code:rm100|lot:lot7', "
            " 'lot://1', NULL, 'real', false, false, 'sharepoint', %s, %s, 0, true), "
            "('Glycerin', 'RM100', 'LOT-7', NULL, 'ChemCo', 'code:rm100|lot:lot7', "
            " NULL, 'po://1', 'real', false, false, 'graph_mail', %s, %s, %s, true), "
            "('Glycerin', 'RM100', 'LOT-7', '2026-09-09', 'ChemCo', 'code:rm100|lot:lot7', "
            " NULL, 'po://secret', 'real', false, false, 'graph_mail', %s, %s, 0, true), "
            "('Mystery', NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'real', false, false, "
            " 'sharepoint', %s, %s, 0, true), "
            "('Mystery', NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'real', false, false, "
            " 'sharepoint', %s, %s, 0, true), "
            "('Mixed', 'MX1', 'L1', NULL, NULL, 'code:mx1|lot:l1', NULL, NULL, "
            " 'test', false, true, 'sharepoint', %s, %s, 0, true), "
            "('Mixed', 'MX1', 'L1', NULL, NULL, 'code:mx1|lot:l1', NULL, NULL, "
            " 'real', false, false, 'graph_mail', %s, %s, 0, true), "
            "('Retest', 'RT1', 'L2', '2026-01-01', NULL, 'code:rt1|lot:l2', NULL, NULL, "
            " 'real', false, false, 'sharepoint', %s, %s, 0, true), "
            "('Retest', 'RT1', 'L2', '2026-06-01', NULL, 'code:rt1|lot:l2', NULL, NULL, "
            " 'real', false, false, 'graph_mail', %s, %s, 0, true), "
            "('Retest', 'RT1', 'L2', NULL, NULL, 'code:rt1|lot:l2', NULL, NULL, "
            " 'real', false, false, 'graph_mail', %s, %s, 0, true), "
            "('Glycerin', 'RM100', 'LOT-7', NULL, NULL, 'code:rm100|lot:lot7', NULL, NULL, "
            " 'real', false, false, 'sharepoint', %s, %s, %s, true)",
            (handles[0], ac_sp, handles[1], ac_mail, cc_sup, handles[2], ac_owner,
             handles[3], ac_sp, handles[4], ac_sp,
             handles[5], ac_sp, handles[6], ac_mail,
             handles[7], ac_sp, handles[8], ac_mail, handles[9], ac_mail,
             handles[10], ac_sp, cc_key),
        )
        door.recount(c, "biz", coa_identity.VIEW)
        sql_views.make(c, bv.VIEWS[coa_identity.VIEW], "biz")
        return handles, ac_sp, ac_mail, cc_sup, cc_key

    def test_dedup_combines_sources_enforces_door_v2_dates_classes_and_marks(self) -> None:
        c = self.conn()
        dst = sql_views.guarded_schema()
        page = sql_views.page_schema()
        handles, ac_sp, ac_mail, cc_sup, cc_key = self._seed_copies(c)
        masked = door.masked_columns(c, "biz", coa_identity.VIEW)
        self.assertIn("certificate_key", masked)
        self.assertIn("supplier", masked)

        def set_col_gucs(conn) -> None:
            for col in masked:
                if col == "supplier":
                    held_cc = [0, cc_key]
                elif col in ("product_code", "certificate_key"):
                    held_cc = [0, cc_sup]
                else:
                    held_cc = [0, cc_sup, cc_key]
                conn.execute("SELECT set_config(%s, %s, true)",
                             (door.range_setting_for(col), door.ranges(held_cc)))

        # Reader with SharePoint + Mail (NOT owner, NOT finance)
        with c.transaction():
            c.execute("SELECT set_config(%s, %s, true)",
                      (door.HELD, door.ranges([ac_sp, ac_mail])))
            c.execute("SELECT set_config('plx.d_hidden', '{}', true)")
            set_col_gucs(c)
            c.execute(f"SET LOCAL ROLE {sql_views.ROLE}")
            rows = c.execute(
                f"SELECT certificate_key, source_systems, copies, copy_handles, "
                f"lot_handle, po_handle, handle, withheld, record_class, pilot, is_test "
                f"FROM {dst}.certificates_of_analysis "
                f"WHERE handle = ANY(%s) ORDER BY handle",
                (handles,),
            ).fetchall()

        by_handle = {r[6]: r for r in rows}
        # 1) RM100 merged into 1 row (owner's conflicting date did NOT split it; marked-key stayed apart!)
        rm = by_handle[handles[0]]
        self.assertEqual(rm[0], "code:rm100|lot:lot7")
        self.assertEqual(rm[1], "graph_mail,sharepoint")
        self.assertEqual(rm[2], 2)
        self.assertEqual(rm[3], sorted([handles[0], handles[1]]))
        self.assertEqual((rm[4], rm[5]), ("lot://1", "po://1"))
        self.assertEqual(rm[7], ["supplier"])

        # 2) Marked certificate_key copy stayed unmerged with certificate_key IS NULL and withheld
        mk = by_handle[handles[10]]
        self.assertIsNone(mk[0])
        self.assertEqual(mk[2], 1)
        self.assertIn("certificate_key", mk[7])

        # 3) Mixed real/test group has consistent C3 triple ('real', False, False)
        mx = by_handle[handles[5]]
        self.assertEqual((mx[2], mx[8], mx[9], mx[10]), (2, "real", False, False))

        # 4) Conflicting non-null dates among visible copies split cleanly into 3 separate rows
        self.assertEqual({by_handle[h][2] for h in (handles[7], handles[8], handles[9])}, {1})

        # 5) SharePoint-only reader: NOT locked out, sees ONLY SharePoint
        with c.transaction():
            c.execute("SELECT set_config(%s, %s, true)", (door.HELD, door.ranges([ac_sp])))
            c.execute("SELECT set_config('plx.d_hidden', '{}', true)")
            set_col_gucs(c)
            c.execute(f"SET LOCAL ROLE {sql_views.ROLE}")
            sp_only = c.execute(
                f"SELECT source_systems, copies, copy_handles, po_handle "
                f"FROM {dst}.certificates_of_analysis "
                f"WHERE certificate_key = 'code:rm100|lot:lot7'"
            ).fetchall()
        self.assertEqual(sp_only, [("sharepoint", 1, [handles[0]], None)])

        # 6) Drop + make recreates deduplicated view cleanly on both biz_sql and biz_page
        sql_views.drop(c, coa_identity.VIEW, "biz")
        self.assertIsNone(c.execute("SELECT to_regclass(%s)",
                                    (f"{dst}.{coa_identity.VIEW}",)).fetchone()[0])
        sql_views.make(c, bv.VIEWS[coa_identity.VIEW], "biz")
        self.assertIsNotNone(c.execute("SELECT to_regclass(%s)",
                                       (f"{dst}.{coa_identity.VIEW}",)).fetchone()[0])
        self.assertIsNotNone(c.execute("SELECT to_regclass(%s)",
                                       (f"{page}.{coa_identity.VIEW}",)).fetchone()[0])

    def test_grouped_source_coverage_checks_admitted_copy_identity(self) -> None:
        from unittest.mock import patch
        from operating.pg import source_coverage as sc

        c = self.conn()
        self._seed_copies(c)
        settings, held = sc.full_scope(c, "biz")
        eligible = c.execute(
            "SELECT count(*) FROM biz.certificates_of_analysis "
            "WHERE ai_ok AND access_class = ANY(%s)", (held,)).fetchone()[0]
        self.assertGreaterEqual(eligible, 10)

        def counts():
            return sc._grouped_counts(c, "biz", settings, held, coa_identity.VIEW)

        self.assertEqual(counts(), (eligible, eligible))
        mail = "'graph-mail://coa/m1@1'::text"
        sp = "'sharepoint://coa/s1@1'::text"
        owner = "'graph-mail://coa/owner1@1'::text"
        removed = f"array_remove(copy_handles, {mail})"
        for label, rep, declared, members, expected in (
                ("control", "handle", "copies", "copy_handles", eligible),
                ("missing", "handle", f"cardinality({removed})", removed, None),
                ("excluded substitute", "handle", "copies",
                 f"array_replace(copy_handles, {mail}, {owner})", None),
                ("duplicate", "handle", "copies",
                 f"array_replace(copy_handles, {mail}, {sp})", None),
                ("null copy", "handle", "copies",
                 f"array_replace(copy_handles, {mail}, NULL::text)", None),
                ("nonmember", owner, "copies", "copy_handles", None),
                ("wrong size", "handle", "copies + 1", "copy_handles", None),
                ("null size", "handle", "NULL::int", "copy_handles", None),
                ("empty", "handle", "0", "ARRAY[]::text[]", None),
                ("another member", f"CASE WHEN handle={sp} THEN {mail} ELSE handle END",
                 "copies", "copy_handles", eligible)):
            query = (f"SELECT {rep} AS handle, {declared} AS copies, {members} AS copy_handles "
                     "FROM {dst}.{view} WHERE current_user = 'plx_sql_internal' "
                     "AND current_setting('transaction_read_only') = 'on' "
                     "AND current_setting('transaction_isolation') = 'repeatable read'")
            with self.subTest(label=label), patch.object(sc, "_COPY_ROWS", query):
                self.assertEqual(counts(), (eligible, expected))
        with patch.object(sc, "_COPY_ROWS", "SELECT 1"):
            self.assertIsNone(counts())
        self.assertTrue(c.execute("SELECT current_user=session_user").fetchone()[0])
        self.assertEqual(counts(), (eligible, eligible))


if __name__ == "__main__":
    unittest.main()
