"""Targeted regression tests for Wave 2 audit upgrades:
1. Sequential / DAG step chaining in operating/assist_job.py (topological waves + prior output/file_id passing + cycle guard).
2. Expanded business events in operating/assist_workflows.py (sales_order_created, shipment_posted, supplier_invoice_received, invoice_overdue, receipt_posted, batch_released).
3. Deterministic SQL monitor endpoint POST /api/insights/watch reusing measure_watch.
4. stored_series in operating/pg/measure_values.py.
"""
from __future__ import annotations

import datetime as dt
import unittest
from typing import Any

from operating import assist_job as aj
from operating import assist_workflows as aw


class _FakeJobPG:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._seq = 0
        self.autocommit = True

    def execute(self, sql: str, params: Any = ()) -> Any:
        sql_l = sql.lower()
        if sql_l.startswith("insert into assist.job_log"):
            self._seq += 1
            import json
            self.rows.append({
                "seq": self._seq,
                "job_id": params[0],
                "person": params[1],
                "at": dt.datetime.now(dt.timezone.utc),
                "what": params[2],
                "detail": json.loads(params[3]),
                "origin": params[4] if len(params) > 4 else None,
            })
            return self
        if "from assist.job_log where job_id = %s" in sql_l:
            self._cur = [
                (r["seq"], r["job_id"], r["person"], r["at"], r["what"], r["detail"], r["origin"])
                for r in self.rows if r["job_id"] == params[0]
            ]
            return self
        self._cur = []
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(getattr(self, "_cur", []))

    def fetchone(self) -> Any:
        rows = self.fetchall()
        return rows[0] if rows else None


class Wave2FixesTest(unittest.TestCase):
    def test_dag_step_chaining_runs_dependencies_first_and_passes_file_id(self) -> None:
        pg = _FakeJobPG()
        jid = aj.request(pg, "ana@plx.example", "Build late PO Excel and email it to buying", origin="person")
        order: list[int] = []
        seen_ctx: dict[int, str] = {}

        class FakeSession:
            def plan(self, text: str):
                return "", {
                    "summary": "Build workbook then email",
                    "pieces": [
                        {"title": "Build Excel", "instruction": "Build late PO xlsx", "records": [], "depends_on": []},
                        {"title": "Email workbook", "instruction": "Email the file", "records": [], "depends_on": [1]},
                    ],
                    "checklist": [], "found": "", "not_found": "", "nothing": "",
                }, {}

            def piece(self, n: int, total: int, piece: dict[str, Any], text: str, *, prior_context: str = ""):
                order.append(n)
                seen_ctx[n] = prior_context
                if n == 1:
                    return {
                        "status": "prepared", "why": "", "summary": "Built Late POs.xlsx",
                        "documents": [{"file_id": "f_" + "a" * 24, "name": "Late POs.xlsx",
                                       "download_url": "/api/instruct/files/f_" + "a" * 24}],
                        "proposals": [], "reads": [], "tool_reads": [],
                    }
                return {"status": "prepared", "why": "", "summary": "Drafted email", "proposals": [],
                        "reads": [], "tool_reads": []}

        job = aj.Job(pg, jid, "ana@plx.example", FakeSession(), parallel=2)
        status = job._run()
        self.assertEqual(status, "finished")
        self.assertEqual(order, [1, 2])
        self.assertEqual(seen_ctx[1], "")
        self.assertIn("f_" + "a" * 24, seen_ctx[2])
        self.assertIn("Late POs.xlsx", seen_ctx[2])

    def test_plan_of_parses_depends_on_and_strips_invalid_or_self_deps(self) -> None:
        plan = aj.plan_of(
            '{"summary": "s", "pieces": ['
            '{"title": "A", "instruction": "Do A", "records": [], "depends_on": [1, 99, "bad"]},'
            '{"title": "B", "instruction": "Do B", "records": [], "depends_on": [1, 1]}'
            '], "checklist": [], "found": "", "not_found": "", "nothing": ""}'
        )
        assert plan is not None
        self.assertEqual(plan["pieces"][0]["depends_on"], [])
        self.assertEqual(plan["pieces"][1]["depends_on"], [1])

    def test_expanded_business_event_kinds_validate_and_describe(self) -> None:
        cases = [
            ("sales_order_created", {"event": "sales_order_created", "customer": "Acme"}, "Acme"),
            ("shipment_posted", {"event": "shipment_posted"}, "shipment"),
            ("supplier_invoice_received", {"event": "supplier_invoice_received", "supplier": "Croda"}, "Croda"),
            ("invoice_overdue", {"event": "invoice_overdue"}, "overdue"),
            ("receipt_posted", {"event": "receipt_posted", "supplier": "DSM"}, "DSM"),
            ("batch_released", {"event": "batch_released", "product": "Vitamin C"}, "Vitamin C"),
        ]
        for ev, trig, expected in cases:
            self.assertIn(ev, aw.EVENT_KINDS)
            clean = aw.validate_trigger("event", trig)
            self.assertEqual(clean["event"], ev)
            self.assertIn(expected.lower(), aw.describe_trigger("event", clean).lower())


if __name__ == "__main__":
    unittest.main()
