"""Staff readers see supply-side costs, never restricted finance.

Stefan (QA/QC, a staff reader) was told "cost and price figures are hidden from your access":
a staff reader held no money marking. Now every staff reader holds the supply-cost marking
``purchasing_prices`` (``operating.ontology_host.STAFF_MARKINGS``): purchase prices and unit
costs, PO line prices and totals, supplier quotes and price lists, landed and freight costs,
BOM costing and standard costs (``ontology/schema/overrides/markings.json``
``scoped_markings``). Payroll and pay rates, bank accounts, GL/P&L/cash, AR balances and
credit and sales margins keep ``finance`` (with pii or l5 where they carry it) and stay
hidden.

Checked at the boundary every surface reads through: the staff reader's policy as the host
makes it (``ontology_host._staff_policy``), its marking sets (``reader_grants``) and the DOOR
v2 guarded view in a throwaway Postgres (``door.view_ddl`` + ``door.reader_scope``): the
cells a staff reader reads, a finance reader reads and a reader with no grant reads. Rows
1, 10 and 60 per kind: none lost, none duplicated, none leaking.

Evidence label: isolated-fixture (made-up ids, throwaway database, no live data).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
import unittest

from ontology import store_ddl
from ontology.types import Actor
from operating import ontology_host as oh
from operating import ontology_tools_policy as otp
from operating.employee_permissions import EmployeeEntitlement, EmployeePrincipal
from operating.ontology_tools_policy import ReadPolicy
from operating.pg import business_views as bv
from operating.pg import door, meta_cache

SCHEMA, GUARDED = "bizsc", "bizsc_g"
VIEW = "cost_cells"
KEY = "api:public.app_purchase_order_line"
OWN = "7" * 8 + "-7777-4777-8777-" + "7" * 12
TENANT = "9" * 8 + "-9999-4999-8999-" + "9" * 12
# The host's live grants (live check ``permissions.purchasing_prices_grant``):
# purchasing_prices to Portal procurement, finance to the finance group.
HOST_GRANTS = {"purchasing_prices": frozenset({"staff:purchasing"}),
               "finance": frozenset({"staff:finance"})}
# kind -> (the row's record marking set, the amount cell's marking set): as served
# (biz.col_classes / access_classes, measured 2026-12-04: PO lines ["purchasing_prices"],
# AR and supplier balances ["finance","pii"], bank account numbers ["finance","l5"]).
KINDS = {
    "po_line_price": ("[]", '["purchasing_prices"]'),
    "supplier_price_list": ("[]", '["purchasing_prices"]'),
    "standard_cost": ("[]", '["purchasing_prices"]'),
    "pay_rate": ("[]", '["finance","pii"]'),
    "bank_account": ("[]", '["finance","l5"]'),
    "gl_balance": ("[]", '["finance"]'),
    "ar_balance": ("[]", '["finance","pii"]'),
    "sales_margin": ("[]", '["finance"]'),
    "both_marked": ("[]", '["finance","purchasing_prices"]'),
    "gl_record": ('["finance"]', "[]"),          # a whole GL record (row marked)
}
SUPPLY = {"po_line_price", "supplier_price_list", "standard_cost"}


def _staff_policy(grants=HOST_GRANTS):
    actor = Actor("plx", frozenset({"employee:" + OWN}), "confidential")
    entitlement = EmployeeEntitlement(
        principal=EmployeePrincipal(TENANT, OWN), actor=actor, denied_reason=None,
        source_identities=frozenset({OWN}))
    runtime = SimpleNamespace(
        employee_gate=SimpleNamespace(entitlement=lambda a: entitlement if a == actor
                                      else None),
        people_exclusion=SimpleNamespace(unavailable=False),
        staff_shared_mailboxes=lambda: frozenset())
    return actor, oh._staff_policy(runtime, actor, actor.principals, [KEY], None, None,
                                   grants, {})


class StaffMarkingSets(unittest.TestCase):
    """The marking sets a staff reader's door is decided from."""

    def test_staff_hold_the_supply_cost_set_and_no_restricted_finance_set(self):
        actor, policy = _staff_policy()
        keys, held, sets, _g = otp.reader_grants(object(), policy, actor, (KEY,))
        self.assertIn(KEY, keys)
        self.assertIn("purchasing_prices", held)
        self.assertFalse(held & {"finance", "pii", "l5"}, held)
        self.assertIn('["purchasing_prices"]', sets)
        self.assertIn('["purchasing_prices","quality_controlled"]', sets)
        leaked = [s for s in sets if {"finance", "pii", "l5"} & set(json.loads(s))]
        self.assertEqual(leaked, [])

    def test_staff_hold_it_without_any_host_grant(self):
        """No per-person grant and no host policy change: the staff policy itself holds it
        (an empty host grant table included)."""
        actor, policy = _staff_policy({})
        self.assertEqual(policy.held_markings(actor),
                         {"purchasing_prices", "quality_controlled"})

    def test_finance_still_implies_supply_costs_never_the_reverse(self):
        self.assertEqual(store_ddl.with_implied({"finance"}),
                         {"finance", "purchasing_prices"})
        self.assertEqual(store_ddl.with_implied({"purchasing_prices"}),
                         {"purchasing_prices"})


class StaffDoor(unittest.TestCase):
    """The guarded view a staff reader's every route reads (plx.sql, record pages, exports)."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.tests import pg_testdb
        cls.pg_testdb = pg_testdb
        cls.db, cls.dsn = pg_testdb.create_db()
        cls.conn = psycopg.connect(cls.dsn, autocommit=True)
        c = cls.conn
        c.execute(f"CREATE SCHEMA {SCHEMA}")
        c.execute(f"CREATE SCHEMA {GUARDED}")
        door.ensure(c, SCHEMA)
        c.execute(f"CREATE TABLE {SCHEMA}.{VIEW} (kind text, n integer, amount numeric, "
                  "handle text, access_class integer NOT NULL, col_class integer NOT NULL, "
                  "ai_ok boolean NOT NULL)")
        cls.view = bv.View(VIEW, "test", [bv.Col("kind", "text", "kind"),
                                          bv.Col("n", "integer", "n"),
                                          bv.Col("amount", "money", "amount")],
                           build=lambda rd, as_of: iter(()), reads=())

    @classmethod
    def tearDownClass(cls):
        try:
            cls.conn.close()
        finally:
            cls.pg_testdb.drop_db(cls.db)

    def setUp(self):
        meta_cache.clear_all()
        self.addCleanup(meta_cache.clear_all)

    def _load(self, per_kind: int) -> None:
        c = self.conn
        c.execute(f"DROP VIEW IF EXISTS {GUARDED}.{VIEW}")
        c.execute(f"TRUNCATE {SCHEMA}.{VIEW}, {SCHEMA}.access_classes, {SCHEMA}.col_classes,"
                  f" {SCHEMA}.class_counts")
        c.execute(f"INSERT INTO {SCHEMA}.col_classes (id, marks, needs) VALUES "
                  "(0, '{}', '{}')")
        rec_ids: dict[str, int] = {}
        col_ids: dict[str, int] = {"[]": 0}
        for kind, (rec, col) in KINDS.items():
            if rec not in rec_ids:
                rec_ids[rec] = len(rec_ids) + 1
                c.execute(f"INSERT INTO {SCHEMA}.access_classes (id, audience_keys, rec_marks,"
                          " doc_marks, blocked) VALUES (%s, %s, %s, '{}', false)",
                          (rec_ids[rec], [KEY], sorted({"[]", rec})))
            if col not in col_ids:
                col_ids[col] = len(col_ids)
                c.execute(f"INSERT INTO {SCHEMA}.col_classes (id, marks, needs) VALUES "
                          "(%s, %s, '{}')", (col_ids[col], json.dumps({"amount": col})))
            for n in range(per_kind):
                c.execute(f"INSERT INTO {SCHEMA}.{VIEW} VALUES (%s, %s, %s, %s, %s, %s, true)",
                          (kind, n, 100 + n, f"{kind}:{n}", rec_ids[rec], col_ids[col]))
        door.recount(c, SCHEMA, VIEW)
        door.bump_revoked(c, SCHEMA)
        c.execute(door.view_ddl(c, self.view, SCHEMA, GUARDED))

    def _read(self, actor, policy) -> dict[str, list]:
        keys, _held, sets, _g = otp.reader_grants(object(), policy, actor, (KEY,))
        scope = door.reader_scope(self.conn, SCHEMA, audience_keys=keys, marking_sets=sets,
                                  held=(), holds_every_doc=False)
        out: dict[str, list] = {}
        with self.conn.transaction():
            for k, v in scope["settings"].items():
                self.conn.execute("SELECT set_config(%s, %s, true)", (k, v))
            for kind, n, amount, withheld in self.conn.execute(
                    f"SELECT kind, n, amount, withheld FROM {GUARDED}.{VIEW} "
                    "ORDER BY kind, n").fetchall():
                out.setdefault(kind, []).append((n, amount, list(withheld)))
        return out

    def test_staff_see_po_line_prices_and_never_pay_bank_or_gl(self):
        """A staff reader sees a PO line price and
        does not see a pay rate, a bank account or a GL balance; at 1, 10 and 60 rows per
        kind every row arrives once."""
        actor, policy = _staff_policy()
        for per_kind in (1, 10, 60):
            with self.subTest(rows=per_kind):
                self._load(per_kind)
                got = self._read(actor, policy)
                self.assertNotIn("gl_record", got)       # a finance-marked record: no row
                for kind in KINDS.keys() - {"gl_record"}:
                    rows = got[kind]
                    self.assertEqual([r[0] for r in rows], list(range(per_kind)), kind)
                    if kind in SUPPLY:
                        self.assertEqual([r[1] for r in rows],
                                         [100 + n for n in range(per_kind)], kind)
                        self.assertTrue(all(r[2] == [] for r in rows), kind)
                    else:
                        self.assertTrue(all(r[1] is None for r in rows), kind)
                        self.assertTrue(all(r[2] == ["amount"] for r in rows), kind)

    def test_a_finance_reader_sees_finance_and_a_reader_without_grants_no_price(self):
        self._load(10)
        finance = Actor("plx", frozenset({"staff:finance"}))
        nobody = Actor("plx", frozenset({"guest:x"}))
        policy = ReadPolicy("plx", {KEY: frozenset({"staff:finance", "guest:x"})},
                            {"finance": frozenset({"staff:finance"})})
        got = self._read(finance, policy)
        shown = {k for k, rows in got.items() if all(r[1] is not None for r in rows)}
        # finance holds supply costs too; pii and l5 stay with their own holders
        self.assertEqual(shown, SUPPLY | {"gl_balance", "sales_margin", "both_marked",
                                          "gl_record"})
        got = self._read(nobody, policy)
        self.assertNotIn("gl_record", got)
        self.assertTrue(all(r[1] is None for rows in got.values() for r in rows), got)


if __name__ == "__main__":
    unittest.main()
