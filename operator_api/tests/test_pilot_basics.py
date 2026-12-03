"""Regression tests for pilot basics TA10, TA9, and NY2.

- TA10: Customers gone quiet ranks by revenue descending (and invoice frequency when
  revenue is finance-masked, never alphabetically); Purchasing buyers resolve to the
  purchasing role and do not get customer churn on Home/Insights while Executive, Sales,
  and Finance keep it.
- TA9: planner_open and team_view separate >90-day stale overdue Planner tasks from
  active open workload while keeping overdue_90_days and total_open transparent.
- NY2: Home Needs-you action labels use concrete verb+object copy instead of vague 'Do it'.
"""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psycopg

from operating import needs_rank as nr
from operating.tests import pg_testdb
from operator_api import home_needs as hn
from operator_api import insights as ins
from operator_api import models as m
from operator_api import team_view as tv


class TA10QuietCustomersAndBuyerRoleTests(unittest.TestCase):
    def test_customers_lost_ranks_by_revenue_then_invoice_frequency_never_alphabetical(self) -> None:
        db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db)
        sql = {s.id: s for s in ins.builtin()}["customers_lost"].sql
        with psycopg.connect(dsn, autocommit=True) as pg:
            today = pg.execute("SELECT (now() AT TIME ZONE 'America/New_York')::date").fetchone()[0]
            pg.execute(
                "CREATE TABLE sales_invoice_lines (customer text, customer_chain text, "
                "revenue_currency text, invoice_date date, revenue numeric, pilot boolean)"
            )
            # 26DA9 Delta Hotels sorts first alphabetically, but has low revenue and 2 invoice days
            rows = [
                ("26DA9 Delta Hotels Toronto", None, "CAD", 300, Decimal("396.58")),
                ("26DA9 Delta Hotels Toronto", None, "CAD", 320, Decimal("396.58")),
                ("Amazon Warehouse", "AMAZON.COM MARKETPLACE", "USD", 200, Decimal("227061.16")),
                ("Sweat Houz", None, "USD", 110, Decimal("29095.49")),
                ("Sweat Houz", None, "USD", 130, Decimal("29095.49")),
                ("Sweat Houz", None, "USD", 150, Decimal("1000.00")),
            ]
            for cust, chain, cur, ago, rev in rows:
                pg.execute(
                    "INSERT INTO sales_invoice_lines VALUES (%s, %s, %s, %s, %s, false)",
                    (cust, chain, cur, today - dt.timedelta(days=ago), rev),
                )
            cur = pg.execute(sql)
            cols = [c.name for c in cur.description]
            got = [dict(zip(cols, r)) for r in cur.fetchall()]
            self.assertEqual(
                [r["customer"] for r in got],
                ["Amazon Warehouse", "Sweat Houz", "26DA9 Delta Hotels Toronto"],
            )

            # When a non-finance reader has revenue masked to NULL, rank by invoice_days DESC
            pg.execute("UPDATE sales_invoice_lines SET revenue = NULL, revenue_currency = NULL")
            cur2 = pg.execute(sql)
            cols2 = [c.name for c in cur2.description]
            got2 = [dict(zip(cols2, r)) for r in cur2.fetchall()]
            self.assertEqual(
                [r["customer"] for r in got2],
                ["Sweat Houz", "26DA9 Delta Hotels Toronto", "Amazon Warehouse"],
            )

    def test_purchasing_buyer_under_legacy_cs_dept_gets_purchasing_role_and_no_customers_lost(self) -> None:
        from operating import team_activity as ta
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "team-activity.json"
            snap_path.write_text(
                json.dumps({
                    "schema": ta.SCHEMA,
                    "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "people": {
                        "ross-oid": {"name": "Ross Pennino", "roles": ["purchasing"]},
                        "cs-oid": {"name": "Sam Sales", "roles": ["customer_service"]},
                    },
                }),
                encoding="utf-8",
            )
            reader = SimpleNamespace(
                session=SimpleNamespace(owner=False, roles=[]),
                email="ross@petrasoap.com",
                person_id="ross-oid",
                key="ross-oid",
            )
            backend = SimpleNamespace(
                _team_file=lambda: snap_path,
                _my_oids=lambda _r: frozenset({"ross-oid"}),
            )
            staff_rows = [{"person_id": "ross-oid", "email": "ross@petrasoap.com",
                           "department": "Customer Service", "title": "", "reports_count": 0, "manager": "Boss"}]
            with mock.patch.object(hn, "_matched_staff_rows", return_value=staff_rows), \
                    mock.patch("operator_api.feedback.owner_open", return_value=False), \
                    mock.patch("operator_api.feedback.has_full_read_access", return_value=False):
                self.assertEqual(hn.reader_primary_role(backend, reader), "purchasing")
                specs = list(ins.builtin())
                buyer_specs = ins._dept_filtered_specs(backend, reader, specs, everyone=False)
                buyer_ids = [s.id for s in buyer_specs]
                self.assertNotIn("customers_lost", buyer_ids)
                self.assertEqual(buyer_ids[0], "supplier_lead_time")

            # Executive / Sales / Finance keep customers_lost
            exec_specs = ins._dept_filtered_specs(backend, reader, list(ins.builtin()), everyone=True)
            self.assertIn("customers_lost", [s.id for s in exec_specs])
            cs_reader = SimpleNamespace(
                session=SimpleNamespace(owner=False, roles=[]),
                email="sam@petrasoap.com",
                person_id="cs-oid",
                key="cs-oid",
            )
            cs_backend = SimpleNamespace(
                _team_file=lambda: snap_path,
                _my_oids=lambda _r: frozenset({"cs-oid"}),
            )
            cs_rows = [{"person_id": "cs-oid", "email": "sam@petrasoap.com",
                        "department": "Customer Service", "title": "Account Rep", "reports_count": 0, "manager": "Boss"}]
            with mock.patch.object(hn, "_matched_staff_rows", return_value=cs_rows), \
                    mock.patch("operator_api.feedback.owner_open", return_value=False), \
                    mock.patch("operator_api.feedback.has_full_read_access", return_value=False):
                cs_ids = [s.id for s in ins._dept_filtered_specs(cs_backend, cs_reader, list(ins.builtin()), everyone=False)]
                self.assertIn("customers_lost", cs_ids)


class TA9PlannerOpenStaleSeparationTests(unittest.TestCase):
    def test_planner_open_separates_over_90d_stale_tasks_from_active_open_workload(self) -> None:
        db, dsn = pg_testdb.create_db()
        self.addCleanup(pg_testdb.drop_db, db)
        sql = {s.id: s for s in ins.builtin()}["planner_open"].sql
        with psycopg.connect(dsn, autocommit=True) as pg:
            pg.execute("CREATE TABLE staff (person_id text, name text, department text)")
            pg.execute("CREATE TABLE records (type text, fields jsonb)")
            pg.execute("INSERT INTO staff VALUES ('p-luis', 'Luis M. Garcia', 'IT'), ('p-ana', 'Ana Ops', 'Ops')")
            now = dt.datetime.now(dt.timezone.utc)
            recent_due = (now - dt.timedelta(days=10)).isoformat()
            future_due = (now + dt.timedelta(days=5)).isoformat()
            stale_due = (now - dt.timedelta(days=180)).isoformat()
            # Luis: 2 active (1 recent overdue + 1 undated) and 5 stale >90d = 7 total
            # Ana: 3 active (future due) and 0 stale = 3 total -> Ana ranks above Luis on active workload
            tasks = [
                (["p-luis"], recent_due, ""),
                (["p-luis"], "", ""),
                *[(["p-luis"], stale_due, "") for _ in range(5)],
                *[(["p-ana"], future_due, "") for _ in range(3)],
                (["p-luis"], stale_due, now.isoformat()),  # completed: excluded
            ]
            for assignees, due_at, completed_at in tasks:
                pg.execute(
                    "INSERT INTO records VALUES ('PlannerTask', %s::jsonb)",
                    (json.dumps({"assignees": assignees, "due_at": due_at, "completed_at": completed_at}),),
                )
            cur = pg.execute(sql)
            cols = [c.name for c in cur.description]
            got = [dict(zip(cols, r)) for r in cur.fetchall()]
        self.assertEqual([r["person"] for r in got], ["Ana Ops", "Luis M. Garcia"])
        by_person = {r["person"]: r for r in got}
        self.assertEqual(
            (by_person["Luis M. Garcia"]["open_tasks"], by_person["Luis M. Garcia"]["overdue"],
             by_person["Luis M. Garcia"]["overdue_90_days"], by_person["Luis M. Garcia"]["total_open"]),
            (2, 1, 5, 7),
        )
        self.assertEqual(
            (by_person["Ana Ops"]["open_tasks"], by_person["Ana Ops"]["overdue"],
             by_person["Ana Ops"]["overdue_90_days"], by_person["Ana Ops"]["total_open"]),
            (3, 0, 0, 3),
        )

    def test_team_view_enrich_filters_over_90d_task_matters(self) -> None:
        seen_sql: list[str] = []

        class FakeCur:
            def __init__(self, rows):
                self._rows = rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        class FakePg:
            def execute(self, sql, params=None):
                seen_sql.append(sql)
                if "to_regclass('assist.matters')" in sql:
                    return FakeCur([(True,)])
                if "to_regclass(" in sql:
                    return FakeCur([(False,)])
                if "FROM assist.matters" in sql:
                    return FakeCur([("u1", 4, 2, 1)])
                return FakeCur([])

        people = {"u1": {"name": "Luis M. Garcia", "addresses": ["luis@petrasoap.com"], "days": {}}}
        tv.enrich_from_pg(FakePg(), people, {}, {"u1": frozenset({"u1"})}, until=dt.date(2026, 12, 2))
        matters_q = next(s for s in seen_sql if "FROM assist.matters" in s)
        self.assertIn("interval '90 days'", matters_q)


class NY2ConcreteActionLabelsTests(unittest.TestCase):
    def test_matter_action_never_emits_vague_do_it(self) -> None:
        cases = [
            ({"next_act": "attach", "subject": "COA for Batch 42", "counterpart": "Bushbalm"}, "task", "Send COA"),
            ({"next_act": "system_write", "subject": "Update PO 5508", "object_type": "PurchaseOrder"}, "task", "Update PO"),
            ({"next_act": "do", "subject": "Approve quote for Crown", "summary": "Please approve"}, "task", "Approve quote"),
            ({"next_act": "do", "subject": "Confirm ship date", "counterpart": "Cora"}, "task", "Confirm with Cora"),
            ({"next_act": "do", "subject": "General cleanup"}, "task", "Complete task"),
        ]
        for item, kind, want in cases:
            act, label = hn._matter_action(item, kind)
            self.assertEqual(act, "do")
            self.assertNotEqual(label, "Do it")
            self.assertEqual(label, want)

    def test_place_matters_replaces_do_step_with_concrete_verb_object_label(self) -> None:
        now = dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.timezone.utc)
        raw = [
            {"item_id": "m1", "owner": "v1", "next_act": "reply"},
            {"item_id": "m2", "owner": "v1", "next_act": "attach"},
            {"item_id": "m3", "owner": "v1", "next_act": "do"},
        ]
        rows = [
            m.HomeNeedItem(
                id="matter:m1", matter_id="m1", kind="task", source="mail", source_label="Mail",
                title="Confirm cover dates", line="Bushbalm asks to confirm dates", person="Julie",
                basis_at=now.isoformat(), action="do", action_label="Complete task", href="/", rank=1,
            ),
            m.HomeNeedItem(
                id="matter:m2", matter_id="m2", kind="task", source="mail", source_label="Mail",
                title="Send COA for L-100", line="Customer requested COA", person="Acme",
                basis_at=now.isoformat(), action="do", action_label="Complete task", href="/", rank=2,
            ),
            m.HomeNeedItem(
                id="matter:m3", matter_id="m3", kind="task", source="planner", source_label="Planner",
                title="Approve freight quote", line="Approve quote before Friday",
                basis_at=now.isoformat(), action="do", action_label="Complete task", href="/", rank=3,
            ),
        ]
        places = {
            "m1": nr.StoredPlace("now", 0.9, "do", ["recent"], "", now),
            "m2": nr.StoredPlace("now", 0.8, "send", ["recent"], "", now),
            "m3": nr.StoredPlace("now", 0.7, "do", ["recent"], "", now),
        }

        class FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class FakePool:
            def connection(self):
                return FakeConn()

        with mock.patch("operator_api.assist_routes._pool", return_value=FakePool()), \
                mock.patch.object(nr, "read_places", return_value=(places, {})):
            out, _note, _hor = hn._place_matters(SimpleNamespace(), raw, rows)
        labels = {r.matter_id: r.action_label for r in out}
        self.assertEqual(labels["m1"], "Reply to Julie")
        self.assertEqual(labels["m2"], "Send COA")
        self.assertEqual(labels["m3"], "Approve quote")
        for lbl in labels.values():
            self.assertNotEqual(lbl, "Do it")


if __name__ == "__main__":
    unittest.main()
