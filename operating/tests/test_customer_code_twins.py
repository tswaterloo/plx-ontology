"""Contract C1/C2 customer code twins (``operating.pg.business_views.party_merge``):

* Cross-system copies (e.g. BC + Portal) sharing identical non-empty normalized code AND
  identical non-generic normalized name collapse cleanly into one party row when each
  ``(system, bc_company)`` slot holds at most one copy and at most one Sage cluster is
  involved.
* Code equality alone with DIFFERENT names (a shared ERP code held by distinct active
  customers) NEVER merges.
* Two Sage accounts, same-system / same-BC-company duplicates, generic names, and
  ``gold_native_staging`` records NEVER merge.

SYNTHETIC rows only; evidence label: isolated-fixture."""
from __future__ import annotations

import unittest

from operating.pg import business_views as bv
from operating.pg import business_views_contract as contract
from operating.tests.test_wave21d_data_backbone import _MiniReader, _cell, _rec


class CustomerCodeTwins(unittest.TestCase):
    def test_cross_system_identical_code_and_name_collapses(self) -> None:
        bc1 = _rec("Customer:bc.customers:m1", "Customer", "bc.customers",
                   {"name": _cell("National account SYNTH01"), "code": _cell("SYNTH01")},
                   lineages={"bc_manufacturing"}, handle="bc://prod/mfg/customers/1")
        bc2 = _rec("Customer:bc.customers:d1", "Customer", "bc.customers",
                   {"name": _cell("National account SYNTH01"), "code": _cell("SYNTH01")},
                   lineages={"bc_distribution"}, handle="bc://prod/dist/customers/1")
        portal = _rec("Customer:portal.app_customer:p1", "Customer", "portal.app_customer",
                      {"name": _cell("National account SYNTH01"), "erp_code": _cell("SYNTH01")},
                      handle="api://portal.app_customer/p1@1")
        rd = _MiniReader(
            {"Customer": {r.object_id: r for r in (bc1, bc2, portal)}},
            id_types={"Customer": ["Customer.same_record_as"]},
        )
        things = rd.clusters("Customer", rd.records("Customer"))
        self.assertEqual(len(things), 1)
        self.assertEqual(len(things[0].members), 3)
        self.assertIn("same_code_and_name", things[0].merged_by)

    def test_same_code_different_names_never_merges(self) -> None:
        a = _rec("Customer:portal.sage_ar_customer:s1", "Customer", "portal.sage_ar_customer",
                 {"name": _cell("Alpha Retail Corp"), "erp_code": _cell("SHARED01")},
                 handle="api://sage/s1@1")
        b = _rec("Customer:portal.app_customer:p1", "Customer", "portal.app_customer",
                 {"name": _cell("Beta Labs Inc"), "erp_code": _cell("SHARED01")},
                 handle="api://portal/p1@1")
        c = _rec("Customer:bc.customers:b1", "Customer", "bc.customers",
                 {"name": _cell("Gamma Goods LLC"), "code": _cell("SHARED01")},
                 lineages={"bc_manufacturing"}, handle="bc://prod/mfg/customers/9")
        rd = _MiniReader(
            {"Customer": {r.object_id: r for r in (a, b, c)}},
            id_types={"Customer": ["Customer.same_record_as"]},
        )
        things = rd.clusters("Customer", rd.records("Customer"))
        self.assertEqual(len(things), 3)

    def test_two_sage_accounts_or_same_system_duplicates_or_staging_never_merge(self) -> None:
        # Two Sage accounts with identical code and name
        s1 = _rec("Customer:portal.sage_ar_customer:1", "Customer", "portal.sage_ar_customer",
                  {"name": _cell("Twin Acct"), "erp_code": _cell("TW01")})
        s2 = _rec("Customer:portal.sage_ar_customer:2", "Customer", "portal.sage_ar_customer",
                  {"name": _cell("Twin Acct"), "erp_code": _cell("TW01")})
        # Two Portal accounts with identical code and name (same system slot)
        p1 = _rec("Customer:portal.app_customer:1", "Customer", "portal.app_customer",
                  {"name": _cell("Portal Twin"), "erp_code": _cell("PT01")})
        p2 = _rec("Customer:portal.app_customer:2", "Customer", "portal.app_customer",
                  {"name": _cell("Portal Twin"), "erp_code": _cell("PT01")})
        # Generic name across systems
        g1 = _rec("Customer:portal.app_customer:g1", "Customer", "portal.app_customer",
                  {"name": _cell("Misc"), "erp_code": _cell("MISC1")})
        g2 = _rec("Customer:bc.customers:g2", "Customer", "bc.customers",
                  {"name": _cell("Misc"), "code": _cell("MISC1")},
                  lineages={"bc_manufacturing"}, handle="bc://prod/mfg/customers/g2")
        # gold_native_staging copy must not trigger merge
        st1 = _rec("Customer:portal.app_customer:st1", "Customer", "portal.app_customer",
                   {"name": _cell("Staged Co"), "erp_code": _cell("ST01")},
                   lineages={"gold_native_staging"})
        st2 = _rec("Customer:bc.customers:st2", "Customer", "bc.customers",
                   {"name": _cell("Staged Co"), "code": _cell("ST01")},
                   lineages={"bc_manufacturing"}, handle="bc://prod/mfg/customers/st2")
        recs = {r.object_id: r for r in (s1, s2, p1, p2, g1, g2, st1, st2)}
        rd = _MiniReader({"Customer": recs}, id_types={"Customer": ["Customer.same_record_as"]})
        things = rd.clusters("Customer", rd.records("Customer"))
        self.assertEqual(len(things), 8)

    def test_premerged_same_slot_collision_and_unknown_bc_company_refused(self) -> None:
        # Cluster 1 = {bc_mfg, portal_1(empty code)}; Cluster 2 = {bc_dist, portal_2}:
        # both clusters already occupy the portal slot -> MUST NOT merge.
        bc1 = _rec("Customer:bc.customers:c1", "Customer", "bc.customers",
                   {"name": _cell("Acme West"), "code": _cell("AC01")},
                   lineages={"bc_manufacturing"}, handle="bc://prod/mfg/customers/10")
        p1 = _rec("Customer:portal.app_customer:p1", "Customer", "portal.app_customer",
                  {"name": _cell("Acme West")}, handle="api://portal/p1@1")
        bc2 = _rec("Customer:bc.customers:c2", "Customer", "bc.customers",
                   {"name": _cell("Acme West"), "code": _cell("AC01")},
                   lineages={"bc_distribution"}, handle="bc://prod/dist/customers/10")
        p2 = _rec("Customer:portal.app_customer:p2", "Customer", "portal.app_customer",
                  {"name": _cell("Acme East"), "erp_code": _cell("P2")},
                  handle="api://portal/p2@1")
        rd = _MiniReader(
            {"Customer": {r.object_id: r for r in (bc1, p1, bc2, p2)}},
            link_rows_list=[
                (bc1.object_id, p1.object_id, "[]", "Customer.same_record_as", "verified"),
                (bc2.object_id, p2.object_id, "[]", "Customer.same_record_as", "verified"),
            ],
            id_types={"Customer": ["Customer.same_record_as"]},
        )
        self.assertEqual(len(rd.clusters("Customer", rd.records("Customer"))), 2)

        # Undetermined BC company alongside a known BC company + portal: BC copies stay apart
        bc_k = _rec("Customer:bc.customers:bk", "Customer", "bc.customers",
                    {"name": _cell("Unknown Co"), "code": _cell("UK01")},
                    lineages={"bc_manufacturing"}, handle="bc://prod/mfg/customers/11")
        bc_u = _rec("Customer:bc.customers:bu", "Customer", "bc.customers",
                    {"name": _cell("Unknown Co"), "code": _cell("UK01")},
                    handle="api://bc_unknown/11@1")
        pu = _rec("Customer:portal.app_customer:pu", "Customer", "portal.app_customer",
                  {"name": _cell("Unknown Co"), "erp_code": _cell("UK01")})
        rd2 = _MiniReader(
            {"Customer": {r.object_id: r for r in (bc_k, bc_u, pu)}},
            id_types={"Customer": ["Customer.same_record_as"]},
        )
        self.assertEqual(len(rd2.clusters("Customer", rd2.records("Customer"))), 3)

    def test_supplier_cross_system_collapse_and_versions(self) -> None:
        from operating.pg import business_views_supply  # noqa: F401
        s_bc = _rec("Supplier:bc.vendors:v1", "Supplier", "bc.vendors",
                    {"name": _cell("Synth Supply Co"), "code": _cell("SUP01")},
                    lineages={"bc_manufacturing"}, handle="bc://prod/mfg/vendors/1")
        s_p = _rec("Supplier:portal.app_supplier:v1", "Supplier", "portal.app_supplier",
                   {"name": _cell("Synth Supply Co"), "code": _cell("SUP01")},
                   handle="api://portal/sup1@1")
        rd = _MiniReader(
            {"Supplier": {s_bc.object_id: s_bc, s_p.object_id: s_p}},
            id_types={"Supplier": ["Supplier.same_record_as"]},
        )
        things = rd.clusters("Supplier", rd.records("Supplier"))
        self.assertEqual(len(things), 1)
        self.assertIn("same_code_and_name", things[0].merged_by)
        self.assertGreaterEqual(bv.VIEWS["customers"].version, 6)
        self.assertGreaterEqual(bv.VIEWS["suppliers"].version, 5)
        self.assertIn("customers", contract.SOURCE_DUPLICATES)
        self.assertIn("code equality alone", contract.SOURCE_DUPLICATES["customers"])


if __name__ == "__main__":
    unittest.main()
