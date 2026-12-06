"""One definition of "open" and "late": every surface that counts open or late sales orders
or purchase orders selects its rows with the measure's own text (``measures.where_sql``),
never a copy of it, and says the definition and what it left out beside the number.

Live 12-04: open sales orders were 402 (``open_orders``), 363 (``plx.production`` and the
party brief) and 577 (the schedule); late sales orders 49 (``late_orders``) and 144 (the
per-person alerts measure); late purchase orders 6 (``late_purchase_orders``) and 10
(``plx.production``, ``plx.po_lifecycle``). Each surface carried its own predicate.

(a) each rewired statement contains the exact ``where_sql`` text of its term;
(b) the rewired modules hold no hand-written copy of a governed predicate, outside a short
    allow-list, each entry with its reason.

Evidence: isolated-fixture.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
import re
import unittest

from operating import governed_truth as gt
from operating import measures as ms
from operating import ontology_tools_packages as pkg
from operating import schedule_productivity as sp

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 4)

OPEN_SO, LATE_SO = "open_orders", "late_orders"
OPEN_PO, LATE_PO = "open_purchase_orders", "late_purchase_orders"


class EveryStatementSelectsWithTheMeasure(unittest.TestCase):
    def assert_uses(self, sql: str, *names: str) -> None:
        for name in names:
            self.assertIn(ms.where_sql(name), sql, name)

    def test_party_brief_and_purchase_order_package(self) -> None:
        self.assert_uses(pkg.party_open_orders_sql(), OPEN_SO)
        self.assert_uses(pkg.party_open_order_rows_sql(), OPEN_SO)
        self.assertEqual(pkg.po_open_sql(False), ms.where_sql(OPEN_PO))
        self.assertEqual(pkg.po_open_sql(True), ms.counted_where(OPEN_PO, {"bc_pilot": True}))

    def test_schedule_loader(self) -> None:
        self.assert_uses(sp.open_orders_sql("biz_sql"), OPEN_SO, LATE_SO)
        self.assert_uses(sp.po_blockers_sql("biz_sql"), LATE_PO, OPEN_PO)
        self.assert_uses(sp.inbound_pos_sql("biz_sql"), OPEN_PO, LATE_PO)

    def test_per_person_alerts_count_late_with_the_late_measures(self) -> None:
        sql = ms.measures()["open_alerts_by_person"]["sql"]
        self.assert_uses(sql.split("late_so AS", 1)[1].split("late_po AS", 1)[0], LATE_SO)
        self.assert_uses(sql.split("late_po AS", 1)[1].split("people AS", 1)[0], LATE_PO)

    def test_governed_truth_hands_out_the_measures_text(self) -> None:
        self.assertEqual(gt.late_po_where(), ms.where_sql(LATE_PO))
        self.assertEqual(gt.open_order_where(), ms.where_sql(OPEN_SO))
        self.assertEqual(gt.late_order_where(), ms.where_sql(LATE_SO))

    def test_counted_as_says_the_definition_and_each_left_out_bucket(self) -> None:
        cols = ms.count_columns(OPEN_SO, "open")
        self.assertIn(f"FILTER (WHERE {ms.where_sql(OPEN_SO)}) AS open", cols)
        for p, cond in ms.left_out_sql(OPEN_SO):
            self.assertIn(f"FILTER (WHERE {cond}) AS open__{p['id']}", cols)
        said = ms.counted_as(OPEN_SO, {"open__not_live": 214, "open__copy_of_record": 3,
                                       "open__order_entry_forms": 0, "open__test_records": 1,
                                       "open__undated": 40, "open__bc_pilot": 2}, "open")
        self.assertEqual(said["measure"], OPEN_SO)
        self.assertEqual(said["definition"], ms.measures()[OPEN_SO]["definition"])
        self.assertEqual({x["parameter"]: x["count"] for x in said["left_out"]},
                         {"copy_of_record": 3, "order_entry_forms": 0, "not_live": 214,
                          "test_records": 1, "bc_pilot": 2})
        self.assertTrue(all(x["what"] for x in said["left_out"]))
        # an undated live order is counted and said beside; a BC pilot order is left out and
        # said (one default for every measure, 12-05)
        self.assertEqual([(x["parameter"], x["count"]) for x in said["flagged"]],
                         [("undated", 40)])
        # a BC pilot purchase order is left out like any other measure's, said with its count;
        # switched on, it is counted in and flagged as pilot
        for name in (OPEN_PO, LATE_PO):
            cols = ms.count_columns(name, "n")
            self.assertIn(f"FILTER (WHERE {ms.where_sql(name)}) AS n", cols)
            for pp, cond in ms.left_out_sql(name):
                self.assertIn(f"FILTER (WHERE {cond}) AS n__{pp['id']}", cols)
            got = ms.counted_as(name, {"n__bc_pilot": 2, "n__test_records": 1}, "n")
            self.assertEqual(([(x["parameter"], x["count"]) for x in got["left_out"]], got["flagged"]),
                             ([("bc_pilot", 2), ("test_records", 1)], []))
            on = ms.counted_as(name, {"n__bc_pilot": 2, "n__test_records": 1}, "n",
                               on={"bc_pilot": True})
            self.assertEqual(([(x["parameter"], x["count"]) for x in on["left_out"]],
                              [(x["parameter"], x["count"]) for x in on["flagged"]]),
                             ([("test_records", 1)], [("bc_pilot", 2)]))
        # unread counts are None, never 0
        self.assertEqual([x["count"] for x in ms.counted_as(LATE_PO)["left_out"]], [None, None])

    def test_open_and_late_orders_leave_out_the_same_buckets_in_the_same_order(self) -> None:
        """late_orders leaves copies of an order of record out as open_orders does (it had
        only not_live catching them, said as "inactive"), first, so the buckets partition alike."""
        def params(name):   # the buckets each leaves out (an undated order is never late)
            return [(p["id"], p["excludes_where"], p["says"], p["default"])
                    for p in ms.parameters_of(ms.measures()[name]) if not p["default"]]
        self.assertEqual(params(LATE_SO), params(OPEN_SO))
        self.assertEqual(params(LATE_SO)[0][0], "copy_of_record")
        late = ms.measures()[LATE_SO]
        self.assertEqual(ms.version(late), late["version"])
        self.assertTrue(ms.defined_on(late))

    def test_the_open_po_measure_is_governed_like_the_late_one(self) -> None:
        m = ms.measures()[OPEN_PO]
        self.assertEqual((m["view"], m["where"], m["owner"]),
                         ("purchase_orders", "status = 'open'", "Purchasing"))
        self.assertEqual([(p["id"], p["excludes_where"], p["default"])
                          for p in ms.parameters_of(m)],
                         [(p["id"], p["excludes_where"], p["default"])
                          for p in ms.parameters_of(ms.measures()[LATE_PO])])
        # a BC pilot order and a test order are both left out by default (the one record
        # class, one default for every measure)
        test = {q["id"]: q for q in ms.parameters_of(m)}["test_records"]["excludes_where"]
        pilot = {q["id"]: q for q in ms.parameters_of(m)}["bc_pilot"]["excludes_where"]
        self.assertEqual(pilot, f"{ms.record_class_sql('purchase_orders')} = 'pilot'")
        self.assertEqual(ms.where_sql(OPEN_PO),
                         f"((status = 'open') AND ({pilot}) IS NOT TRUE AND ({test}) IS NOT TRUE)")
        self.assertEqual(test, f"{ms.record_class_sql('purchase_orders', 'test')} = 'test'")
        self.assertFalse(any(p["default"] for p in ms.parameters_of(m) if p["id"] == "bc_pilot"))
        self.assertEqual(ms.version(m), m["version"])
        self.assertTrue(ms.defined_on(m))


# --------------------------------------------------------------------------- source scan

SCANNED = (
    "operating/ontology_tools_packages.py",
    "operating/schedule_productivity.py",
    "operating/governed_truth.py",
    # 12-04: every purchase-order count, list, total and alert counts a BC pilot order in,
    # flagged; these read purchase orders too, so a pilot guard of their own is a copy
    "operating/page_reads.py",
    "operating/pg/alerts.py",
    "operating/numbers_checks.py",
    "evals/watch/surface_truth.py",
    # 12-06: a BC pilot record of any kind (invoice, line, receipt, shipment) is its record class,
    # never the row's raw flag
    "operating/briefs.py",
    "operating/quote_evidence.py",
    "operating/purchasing_loop.py",
    "operating/ops_alarms_invoices.py",
)
WINDOW = 4   # lines either side a combined predicate is looked for in

# (id, the copy, the company it must keep within WINDOW lines to be one; None: alone)
COPIES = (
    ("late_po_verdict", re.compile(r"verdict\s*=\s*'late'", re.I), None),
    ("late_po_verdict_py", re.compile(r"verdict.*==\s*[\"']late[\"']", re.I), None),
    ("late_so_days_late", re.compile(r"days_late\s*>\s*0", re.I),
     re.compile(r"status\s*(=|==)\s*[\"']open[\"']", re.I)),
    ("of_record_filter", re.compile(
        r"coalesce\(\s*of_record\s*,\s*true\s*\)|of_record\s+IS\s+(NOT\s+NULL|TRUE)"
        r"|of_record\s*=\s*true", re.I), None),
    ("open_state_live", re.compile(r"coalesce\(\s*open_state\s*,\s*'live'\s*\)", re.I), None),
    ("open_po_pilot_default", re.compile(
        r"pilot\s+IS\s+NOT\s+TRUE|NOT\s+coalesce\(\s*pilot\s*,\s*false\s*\)", re.I),
     re.compile(r"status\s*=\s*'open'|status = %\(status\)s", re.I)),
    # a purchase order read that leaves BC pilot orders out by a filter of its own
    ("po_pilot_guard", re.compile(
        r"NOT\s*\"?\s*\+?\s*bc_pilot_po_sql|NOT\s+(coalesce\(\s*)?(\w+\.)?pilot\b"
        r"|\bpilot\s+IS\s+NOT\s+TRUE", re.I),
     re.compile(r"purchase_orders", re.I)),
    # any read that leaves a record out by the row's raw pilot flag instead of its record class
    ("record_pilot_flag", re.compile(
        r"coalesce\(\s*(\w+\.)?pilot\s*,\s*false\s*\)|\b(\w+\.)?pilot\s+IS\s+(NOT\s+)?TRUE"
        r"|\b(?-i:NOT)\s+(\w+\.)?pilot\b(?!_)|\b(?-i:AND)\s+(\w+\.)?pilot\s*(,|\))", re.I), None),
)

# (file, copy id, text on the line, why it stays)
ALLOWED = (
    ("operating/schedule_productivity.py", "of_record_filter", "WHERE coalesce(of_record, true)",
     "sales order throughput (opened and closed in a 7-day window), not a count of open orders"),
    ("operating/schedule_productivity.py", "late_po_verdict_py", 'else _word(r.get("verdict")) == "late"',
     "build_inbound's reading of a caller's rows the loader did not mark (counted_late)"),
    ("operating/schedule_productivity.py", "late_po_verdict_py", 'else verdict == "late"',
     "the PO blockers' reading of a caller's rows the loader did not mark (counted_late)"),
    ("operating/governed_truth.py", "late_po_verdict_py", 'return str(row.get("verdict")',
     "is_po_governed_late: the row mirror of late_purchase_orders over rows already read; "
     "pinned to the catalogue by test_the_row_mirrors_assume_the_catalogue_text"),
    ("operating/page_reads.py", "of_record_filter", "AND NOT (NOT COALESCE(of_record, true)",
     "the late sales-order list's de-duplication of a BC copy of an order of record it already "
     "lists, not a count of open orders"),
    ("operating/pg/alerts.py", "late_po_verdict", "(purchase_orders.verdict = 'late'; a draft",
     "po_late's description in words; its select reads late_purchase_orders' where"),
    ("operating/numbers_checks.py", "of_record_filter", "of_record IS TRUE AND {p}order_type",
     "the numbers check's own words for a sales order: the independent side it compares the "
     "app's figures against, never the app's definition"),
    ("operating/numbers_checks.py", "open_state_live", "ORDER_LIVE = \"coalesce(open_state, 'live')",
     "the numbers check's own words for a live order (the independent side of its comparison)"),
    ("evals/watch/surface_truth.py", "record_pilot_flag", "AND coalesce(p.pilot, false)",
     "eval ground truth: the audit's own reading of the stored flag, compared against the app"),
)


def _copies(rel: str) -> list[tuple[str, int, str]]:
    lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
    found = []
    for i, line in enumerate(lines):
        if "``" in line or line.lstrip().startswith("#"):
            continue          # prose naming a definition, not a predicate
        near = "\n".join(lines[max(0, i - WINDOW):i + WINDOW + 1])
        for cid, copy, company in COPIES:
            if copy.search(line) and (company is None or company.search(near)):
                found.append((cid, i + 1, line.strip()))
    return found


class NoSecondDefinition(unittest.TestCase):
    def test_no_hand_written_copy_of_a_governed_predicate(self) -> None:
        bad = []
        used = set()
        for rel in SCANNED:
            for cid, lineno, text in _copies(rel):
                allowed = [a for a in ALLOWED if a[0] == rel and a[1] == cid and a[2] in text]
                if allowed:
                    used.add(allowed[0][:3])
                    continue
                bad.append(f"{rel}:{lineno}: {cid}: {text}")
        self.assertEqual(bad, [], "a second definition of open or late: select with "
                         "measures.where_sql / effective_where instead")
        # an allow-list entry nothing needs any more goes
        self.assertEqual({a[:3] for a in ALLOWED} - used, set())

    def test_the_scan_finds_a_copy(self) -> None:
        """The scan is not blind: each kind of copy, written as the surfaces wrote them."""
        planted = {
            "late_po_verdict": "        \"FROM purchase_orders WHERE verdict = 'late'\"",
            "late_po_verdict_py": '        if verdict_low == "late":',
            "late_so_days_late": "    \"WHERE status = 'open' AND days_late > 0\"",
            "of_record_filter": "        \"WHERE coalesce(of_record, true) \"",
            "open_state_live": "        \"AND lower(coalesce(open_state, 'live')) = 'live'\"",
            "open_po_pilot_default": "    clauses = [\"pilot IS NOT TRUE\", \"status = 'open'\"]",
            "record_pilot_flag": "        \"FROM biz.sales_invoices WHERE NOT pilot AND document_kind = 'invoice'\"",
            "po_pilot_guard": "        \"FROM purchase_orders WHERE status = 'open' AND NOT \" + bc_pilot_po_sql() + \" \"",
        }
        for cid, line in planted.items():
            lines = [line]
            hits = {c for c, copy, company in COPIES
                    if copy.search(line) and (company is None or company.search("\n".join(lines)))}
            self.assertIn(cid, hits, line)

    def test_the_row_mirrors_assume_the_catalogue_text(self) -> None:
        """``governed_truth``'s row predicates mirror these definitions: if the catalogue
        moves, this fails and the mirror is moved with it."""
        late = ms.measures()[LATE_PO]
        self.assertEqual(late["where"], "verdict = 'late'")
        self.assertEqual([(p["id"], p["excludes_where"]) for p in ms.parameters_of(late)],
                         [("bc_pilot", f"{ms.record_class_sql('purchase_orders')} = 'pilot'"),
                          ("test_records",
                           f"{ms.record_class_sql('purchase_orders', 'test')} = 'test'")])
        self.assertEqual([p["default"] for p in ms.parameters_of(late)], [False, False])
        self.assertTrue(gt.is_po_governed_late({"status": "open", "verdict": "late"}))
        # the mirror has no pilot guard of its own: the measure's default leaves a pilot
        # order out, as it does every other measure's
        self.assertFalse(gt.is_po_governed_late({"status": "open", "verdict": "late",
                                                 "pilot": True}))
        self.assertFalse(gt.is_po_governed_late({"status": "open", "verdict": "late",
                                                 "record_class": "pilot"}))
        # a test order is left out, as the measure's test_records parameter says
        self.assertFalse(gt.is_po_governed_late({"status": "open", "verdict": "late",
                                                 "pilot": True, "record_class": "test"}))
        # a row from a table built before the class: is_test still leaves it out
        self.assertFalse(gt.is_po_governed_late({"status": "open", "verdict": "late",
                                                 "is_test": True}))


if __name__ == "__main__":
    unittest.main()
