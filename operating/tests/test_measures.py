"""The metrics catalogue (``operating.measures``: the pages', alerts' and stored values'
plumbing; since 12-09 no longer a way in to plx.sql, ``NoMeasureAtTheDoor``).

Checked at the boundary: every catalogue entry names only columns its view holds and every
statement it can make passes plx.sql's own checker; a name, dimension, period or argument
the catalogue does not hold is refused before anything runs (fail closed); through plx.sql
any measure argument is refused and a hand-written statement carries none of its
definitions."""
from __future__ import annotations

import datetime as dt
import re
import unittest
from decimal import Decimal

from operating import measures
from operating import ontology_tools_sql as sqlt
from operating.ontology_tools_identity import ToolError
from operating.tests import test_ontology_tools_sql as tsql

FULL, OPS, NOBODY = tsql.FULL, tsql.OPS, tsql.NOBODY


def _variants():
    for m in measures.typed().values():
        yield m["id"], {}
        for d in m["dimensions"]:
            yield m["id"], {"by": d}
        if m["date"]:
            yield m["id"], {"compare": True}
            yield m["id"], {"compare": True, "by": m["dimensions"][0], "days": 7}
            yield m["id"], {"by": "month"}
            yield m["id"], {"by": "week", "days": 56}
            yield m["id"], {"period": "2026-09"}
            yield m["id"], {"by": "month", "period": "2026-Q3"}
            yield m["id"], {"compare": True, "by": m["dimensions"][0], "period": "2026-09"}
            yield m["id"], {"period": "2026-08-04..2026-08-17", "against": "2025"}
            yield m["id"], {"unusual": True}
            yield m["id"], {"by": "*", "compare": True}
            yield m["id"], {"by": "*", "compare": True, "period": "2026-09",
                            "filter": {m["dimensions"][0]: "x"}}
            yield m["id"], {"unusual": True, "by": m["dimensions"][0], "days": 30}
            yield m["id"], {"compare": True, "by": m["dimensions"][0], "period": "2026-09",
                            "filter": {m["dimensions"][-1]: ["O'Neil & Co", "x"]}}
        yield m["id"], {"by": m["dimensions"][0], "filter": {m["dimensions"][0]: "x"}}
    yield measures.SCAN, {"unusual": True}
    yield measures.SCAN, {"unusual": True, "days": 30}


class Catalogue(unittest.TestCase):
    def test_every_entry_names_only_its_views_columns_and_every_statement_is_checked(self):
        views = sqlt._dictionary()
        for m in measures.typed().values():
            cols = set(views[m["view"]]["columns"])
            named = set(m["dimensions"]) | {c for c in (m["per"], m["date"]) if c}
            for agg in (m["value"], m.get("rate_value") or ""):
                named |= set(re.findall(r"\((?:DISTINCT )?([a-z_]+)\)", agg)) - {"distinct"}
            self.assertLessEqual(named, cols, m["id"])
            for field in ("id", "name", "definition", "owner", "unit"):
                self.assertTrue(m[field], (m["id"], field))
        n = 0
        for name, opts in _variants():
            sql, entry = measures.statement(name, **opts)
            sqlt.check(sql, allowed_schema="")
            self.assertEqual((entry["id"], entry["sql"]), (name, sql))
            n += 1
        self.assertGreater(n, 100)

    def test_a_measure_leaves_out_pilot_rows_and_orders_of_no_record(self):
        """BC pilot rows are read like any other (owner 12-09: record_class is a column, never a
        default exclusion): every measure over a view with a ``pilot`` column carries the
        named parameter bc_pilot, whose default counts them in; the reader may leave them out
        (bc_pilot=false), and the statement then says so. Orders no Sage copy holds
        (sales_orders.of_record = false) still read as before."""
        views = sqlt._dictionary()
        piloted = [m for m in measures.typed().values()
                   if "pilot" in views[m["view"]]["columns"]]
        self.assertTrue(piloted)
        # the same for orders no Sage copy holds (sales_orders.of_record = false: FileMaker
        # order entry, Portal-only, BC pilot; live 11-21 late_orders 66 for the 55 of record)
        of_record = [m for m in measures.typed().values()
                     if "of_record" in views[m["view"]]["columns"]]
        self.assertTrue(of_record)
        for name, opts in _variants():
            m = measures.measures().get(name)
            if m in piloted:
                # a stated parameter (S2, R1): one default for every measure, a BC pilot
                # record counted in (flagged by its class), the exclusion only when asked
                pilot = {p["id"]: p for p in measures.parameters_of(m)}.get("bc_pilot")
                self.assertIsNotNone(pilot, name)
                stmt = measures.statement(name, **opts)[0]
                self.assertTrue(pilot["default"], name)
                self.assertNotIn(f"({pilot['excludes_where']}) IS NOT TRUE", stmt, (name, opts))
                off = measures.statement(name, **{**opts, "parameters": {"bc_pilot": False}})[0]
                self.assertIn(f"({pilot['excludes_where']}) IS NOT TRUE", off, (name, opts))
            if m in of_record:
                self.assertRegex(measures.statement(name, **opts)[0],
                                 r"(?<!NOT )\bof_record\b(?! *=)", (name, opts))
        # a FileMaker order-entry form is a customer PO as it was taken in (no number, date
        # or value; live 12-02: all 100 "open" FileMaker orders, 47 of them counted late):
        # every order count leaves it out as a stated parameter, never silently
        for name in ("open_orders", "late_orders", "late_order_share", "open_orders_not_live",
                     "orders_booked"):
            m = measures.measures()[name]
            self.assertIn("order_entry_forms", [p["id"] for p in measures.parameters_of(m)])
            self.assertIn("(coalesce(source_systems, '') = 'filemaker') IS NOT TRUE",
                          measures.statement(name)[0], name)

    def test_a_named_period_reads_its_edges_in_the_company_time_zone(self):
        """A month of mail is the month in Toronto (live 11-21: Oct 2026 mail sent was 3
        messages more read in UTC): each edge is an untyped literal at midnight
        America/New_York, which a date column reads as that same date."""
        sql, _ = measures.statement("mail_sent", None, None, True, "2026-10")
        for edge in ("2026-09-01", "2026-10-01", "2026-11-01"):
            self.assertIn(f"'{edge} 00:00 America/New_York'", sql)
        self.assertNotIn("DATE '", sql)

    def test_what_the_catalogue_does_not_hold_is_refused(self):
        snapshot = next(m["id"] for m in measures.typed().values() if not m["date"])
        dated = next(m["id"] for m in measures.typed().values() if m["date"])
        DIM = measures.measures()[dated]["dimensions"][0]
        bad = [("no_such_measure", {}), (True, {}), (None, {}), (dated, {"by": "handle"}),
               (dated, {"by": "customer; DROP TABLE x"}), (dated, {"by": 3}),
               (dated, {"days": 0}), (dated, {"days": 99999}), (dated, {"days": "30"}),
               (dated, {"days": True}), (dated, {"compare": "yes"}),
               (dated, {"by": "month", "compare": True}), (snapshot, {"compare": True}),
               (snapshot, {"days": 30}), (snapshot, {"by": "month"}),
               # a named period: only the calendar forms, never guessed or mixed with days
               (dated, {"period": "September"}), (dated, {"period": "2026-13"}),
               (dated, {"period": "2026-02-30"}), (dated, {"period": "2026-Q5"}),
               (dated, {"period": "2026-09-30..2026-09-01"}), (dated, {"period": 202609}),
               (dated, {"period": "2026-09'; DROP TABLE x; --"}),
               (dated, {"period": "2026-09", "days": 30}), (dated, {"against": "2026-08"}),
               (dated, {"period": "2026-09", "against": "2026-09-15..2026-10-15"}),
               (snapshot, {"period": "2026-09"}),
               # a filter: only the measure's own dimensions and plain text values
               (dated, {"filter": {"handle": "x"}}), (dated, {"filter": {"month": "x"}}),
               (dated, {"filter": "customer = 'x'"}), (dated, {"filter": {}}),
               (dated, {"filter": {DIM: 3}}), (dated, {"filter": {DIM: ""}}),
               (dated, {"filter": {DIM: "a\\' OR true --"}}), (dated, {"filter": {DIM: "a\nb"}}),
               (dated, {"filter": {DIM: ["x"] * 21}}), (dated, {"filter": {DIM: [None]}}),
               # unusual: a dated measure's own periods, never with compare or a period
               (dated, {"unusual": "yes"}), (dated, {"unusual": True, "compare": True}),
               (dated, {"unusual": True, "period": "2026-09"}),
               (dated, {"unusual": True, "by": "month"}), (snapshot, {"unusual": True}),
               (measures.SCAN, {}),
               (measures.SCAN, {"unusual": True, "by": DIM}),
               (measures.SCAN, {"unusual": True, "filter": {DIM: "x"}}),
               (dated, {"by": "*"}), (dated, {"by": "*", "unusual": True}),
               # month by month against an earlier period names its period; a pair of
               # breakdowns is two different ones, never with compare
               (dated, {"by": "month", "compare": True}),
               (dated, {"by": [DIM, DIM]}), (dated, {"by": [DIM]}),
               (dated, {"by": [DIM, "month"], "compare": True}),
               (dated, {"by": ["week", "month"]}),
               (dated, {"period": "since:nonsense"}), (dated, {"period": "FY2026-Q5"}),
               (dated, {"period": "last_0_months"}),
               (snapshot, {"by": "*", "compare": True})]
        for name, opts in bad:
            with self.assertRaises(ToolError, msg=(name, opts)) as caught:
                measures.statement(name, **opts)
            self.assertEqual(caught.exception.code, "invalid_request")
        tool = sqlt.SqlTool(base=None)
        for args in ({"sql": "SELECT 1", "filter": {DIM: "x"}}, {"unusual": True},
                     {"describe": True, "forecast": 3}):
            self.assertEqual(tool.call("plx.sql", args, FULL)["error"]["code"],
                             "invalid_request", args)

    def test_the_scan_of_every_measure_is_one_checked_statement(self):
        """Every dated measure in one statement under plx.sql's 8,000-character limit
        (21 one-measure statements were 21,140 characters): one row per measure and
        currency, the snapshots named as not judged."""
        sql, entry = measures.statement(measures.SCAN, unusual=True)
        sqlt.check(sql, allowed_schema="")
        # SETS is a keyword only right after GROUPING: never a way past the function list
        sqlt.check("SELECT a, count(*) FROM t GROUP BY GROUPING SETS ((a), ())",
                   allowed_schema="")
        for bad in ("SELECT sets(1)", "SELECT x FROM t GROUP BY sets (a)"):
            with self.assertRaises(ToolError, msg=bad):
                sqlt.check(bad, allowed_schema="")
        for m in measures.typed().values():
            self.assertEqual(f"'{m['id']}'," in sql, bool(m["date"]), m["id"])
            if not m["date"]:
                self.assertIn(m["id"], entry["definition"])

    def test_plx_sql_takes_one_mode_and_no_measure_argument(self):
        """12-09: the catalogue left plx.sql (the model decides what a term means): no
        measure argument or option is offered, and each is refused, never run."""
        props = set(sqlt.INPUT_SCHEMA["properties"])
        for gone in ("measure", "by", "days", "compare", "period", "against", "filter",
                     "unusual", "why", "forecast", "parameters"):
            self.assertNotIn(gone, props)
        self.assertNotIn("measure", sqlt.DESCRIPTION)
        tool = sqlt.SqlTool(base=None)
        for args in ({"measure": "revenue", "sql": "SELECT 1"},
                     {"measure": "revenue", "describe": True}, {"by": "customer"},
                     {"sql": "SELECT 1", "days": 7}, {"describe": True, "compare": True},
                     {"measure": True}, {"measure": False}, {"measure": "nope"},
                     {"measure": "late_purchase_orders"},
                     {"sql": "SELECT 1", "period": "2026-09"}, {"against": "2026-08"}):
            out = tool.call("plx.sql", args, FULL)
            self.assertEqual(out["error"]["code"], "invalid_request", args)


class MovingPeriods(unittest.TestCase):
    def test_an_unknown_or_untyped_moving_period_is_refused_never_guessed(self):
        from unittest import mock
        for bad in ("this_decade", "last_0_months", "last_13_weeks", "next_month", "thismonth"):
            with self.assertRaises(ToolError, msg=bad):
                measures._period(bad, "period")
        self.assertEqual(measures._period("This Month", "period")[:4],
                         measures._period("this_month", "period")[:4])
        measures._is_day_column.cache_clear()
        with mock.patch("operating.ontology_tools_sql._dictionary",
                        return_value={"sales_invoice_lines": {"columns": {}}}):
            with self.assertRaises(ToolError):
                measures.statement("revenue", period="this_month")
            # a fixed period needs no type: its literal reads as either
            measures.statement("revenue", period="2026-11")
        measures._is_day_column.cache_clear()

    def test_the_period_before_a_moving_one_is_the_same_kind_just_before(self):
        from unittest import mock
        with mock.patch.object(measures, "business_today", return_value=dt.date(2028, 2, 29)):
            got = {t: measures._period(t, "p")[:2] for t in measures.RELATIVE}
            before = {t: measures._before(measures._period(t, "p"))[:2]
                      for t in measures.RELATIVE}
        d = dt.date
        self.assertEqual(got["this_month"], (d(2028, 2, 1), d(2028, 3, 1)))
        self.assertEqual(got["last_quarter"], (d(2027, 10, 1), d(2028, 1, 1)))
        self.assertEqual(got["this_week"], (d(2028, 2, 28), d(2028, 3, 6)))
        self.assertEqual(got["last_12_months"], (d(2027, 2, 1), d(2028, 2, 1)))
        self.assertEqual(got["year_to_date"], (d(2028, 1, 1), d(2028, 3, 1)))
        self.assertEqual(before["year_to_date"], (d(2027, 1, 1), d(2027, 3, 1)))
        self.assertEqual(before["last_year"], (d(2026, 1, 1), d(2027, 1, 1)))
        self.assertEqual(before["last_week"], (d(2028, 2, 14), d(2028, 2, 21)))


class NoMeasureAtTheDoor(unittest.TestCase):
    """12-09 (owner: the model decides what a term means from the evidence): the catalogue
    is no way in to plx.sql, for the Ask and Genie alike. On the business-views fixture, as
    plx.sql's own tests read it: every measure argument is refused by name (fail closed),
    and a statement the model writes over a view the catalogue measures comes back with
    the rows only, nothing of the catalogue's definitions or default exclusions beside."""

    setUpClass = classmethod(tsql.SqlDoor.setUpClass.__func__)
    tearDownClass = classmethod(tsql.SqlDoor.tearDownClass.__func__)
    setUp = tsql.SqlDoor.setUp
    base = tsql.SqlDoor.base

    def call(self, args, actor):
        return sqlt.SqlTool(self.base()).call("plx.sql", args, actor)

    def test_a_measure_call_is_refused_and_a_statement_carries_no_definition(self):
        for args in ({"measure": True}, {"measure": "late_purchase_orders"},
                     {"measure": "revenue", "period": "2026-11"},
                     {"measure": "revenue", "parameters": {"bc_pilot": False}},
                     {"sql": "SELECT 1", "parameters": {"bc_pilot": True}},
                     {"measure": "invoices_issued", "forecast": 2}):
            for actor in (FULL, OPS, NOBODY):
                out = self.call(args, actor)
                self.assertEqual(out["error"]["code"], "invalid_request", (args, actor))
                self.assertNotIn("rows", out)
        for view in sorted({m["view"] for m in measures.typed().values()
                            if m.get("parameters")}):
            out = self.call({"sql": f"SELECT count(*) AS n FROM {view}"}, FULL)
            if out.get("error", {}).get("code") in ("unknown_view", "not_ready"):
                continue
            self.assertNotIn("error", out, (view, out))
            for key in ("governed", "excluded", "measure", "default_filters"):
                self.assertNotIn(key, out, view)
            text = str(out)
            for p in (p for m in measures.typed().values() if m["view"] == view
                      for p in measures.parameters_of(m)):
                self.assertNotIn(p["excludes_where"], text, view)



class StatedExclusions(unittest.TestCase):
    """S2 (Ask plan; the frozen registry shape, tested on a fixture until MODEL's R1 lands
    in measures.json): a parameter's rows are left out unless switched on, its excluded
    rows are read by the same statement, and every reader of the definition (where_sql)
    sees the same rows; a parameter the entry does not hold is refused."""

    def setUp(self):
        from unittest import mock
        from operating import measures
        real = dict(measures.measures())
        late = dict(real["late_purchase_orders"])
        late["where"] = "verdict = 'late'"
        late["parameters"] = [{"id": "bc_only", "default": False,
                               "excludes_where": "coalesce(source_systems, '') = 'bc'",
                               "says": "held only in Business Central"}]
        real["late_purchase_orders"] = late
        patcher = mock.patch.object(measures, "measures", return_value=real)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.late = late

    def test_off_on_and_excluded(self):
        from operating import measures
        off, entry = measures.statement("late_purchase_orders")
        self.assertIn("(coalesce(source_systems, '') = 'bc') IS NOT TRUE", off)
        on, _ = measures.statement("late_purchase_orders", parameters={"bc_only": True})
        self.assertNotIn("source_systems", on)
        only, _ = measures.statement("late_purchase_orders", excluded="bc_only")
        self.assertIn("(coalesce(source_systems, '') = 'bc')", only)
        self.assertNotIn("IS NOT TRUE", only)
        self.assertEqual(measures.where_sql("late_purchase_orders"),
                         "((verdict = 'late') AND (coalesce(source_systems, '') = 'bc') IS NOT TRUE)")
        # the version is the entry's, whatever a read switches on
        self.assertEqual(entry["version"], measures.version(self.late))
        for bad in ({"nope": True}, {"bc_only": "yes"}, ["bc_only"]):
            with self.assertRaises(Exception):
                measures.statement("late_purchase_orders", parameters=bad)

    def test_a_measure_without_parameters_reads_as_before(self):
        from operating import measures
        for mid, m in measures.typed().items():
            if m.get("parameters"):
                continue
            self.assertEqual(measures.effective_where(m), f"({m['where']})" if m["where"] else "")



class GapList(unittest.TestCase):
    """What nothing covers is answered (never refused), said, and kept on the gap list."""

    def test_an_uncovered_measure_or_view_is_said_and_counted_each_time_asked(self):
        import os
        import tempfile
        from operating import gap_list
        with tempfile.TemporaryDirectory() as d:
            os.environ[gap_list.ENV] = os.path.join(d, "deep", "gaps.jsonl")
            try:
                for n in (1, 2, 3):
                    try:
                        measures.statement("supplier_lead_time_days")
                    except ToolError as exc:
                        self.assertEqual(exc.gap, ("measure", "supplier_lead_time_days"))
                        error = {"gap": gap_list.said(*exc.gap, gap_list.record(*exc.gap))}
                    self.assertIn(f"asked {n} time", error["gap"])
                gap_list.record("view", "receipts")
                top = gap_list.counts()
                self.assertEqual([(g["kind"], g["name"], g["asked"]) for g in top],
                                 [("measure", "supplier_lead_time_days", 3), ("view", "receipts", 1)])
                # a list that cannot be written is said in the error, not dropped
                os.environ[gap_list.ENV] = "/proc/nope/gaps.jsonl"
                self.assertIn("could not be put on the gap list",
                              gap_list.said("view", "x", gap_list.record("view", "x")))
                # a measure the catalogue holds is no gap
                try:
                    measures.statement("revenue")
                except ToolError as exc:
                    self.fail(exc)
            finally:
                os.environ.pop(gap_list.ENV, None)


class GapListAtTheDoor(NoMeasureAtTheDoor):
    def test_through_plx_sql_the_error_carries_the_gap_line_and_the_read_is_answered(self):
        import os
        import tempfile
        from operating import gap_list
        with tempfile.TemporaryDirectory() as d:
            os.environ[gap_list.ENV] = os.path.join(d, "gaps.jsonl")
            try:
                for args in ({"sql": "SELECT 1 FROM missing_chain_view"},
                             {"describe": "nothing_here"}):
                    out = self.call(args, FULL)
                    self.assertIn("gap", out["error"], args)
                    self.assertIn("gap list", out["error"]["gap"])
                self.assertEqual(sum(g["asked"] for g in gap_list.counts()), 2)
            finally:
                os.environ.pop(gap_list.ENV, None)


GapListAtTheDoor.test_a_measure_call_is_refused_and_a_statement_carries_no_definition = None



class MeasureAccuracyA8(unittest.TestCase):
    """PLAN-P2-A8: handle counts (never raw order/PO numbers), gross vs net AR as two
    stated measures, explicit denominators on ratio measures, and operational measures
    (awaiting_reply_by_person, open_alerts_by_person, po_count_and_value_by_supplier)."""

    def test_no_measure_counts_raw_order_or_po_numbers(self):
        bad_agg = re.compile(r"count\(\s*DISTINCT\s+(order_number|po_number|invoice_number)\b", re.I)
        for mid, m in measures.base_measures().items():
            for field in ("value", "rate_value", "sql"):
                text = str(m.get(field) or "")
                self.assertIsNone(bad_agg.search(text), (mid, field, text))

    def test_gross_and_net_ar_measures_are_both_clearly_stated(self):
        all_m = measures.base_measures()
        self.assertIn("receivables_open", all_m)
        self.assertIn("receivables_open_gross", all_m)
        net_sql, net_cite = measures.statement("receivables_open", unchecked=True)
        gross_sql, gross_cite = measures.statement("receivables_open_gross", unchecked=True)
        sqlt.check(net_sql, allowed_schema="")
        sqlt.check(gross_sql, allowed_schema="")
        self.assertIn("document_type = 'invoice'", gross_sql)
        self.assertNotIn("document_type = 'invoice'", net_sql)
        self.assertIn("net", net_cite["definition"].lower())
        self.assertIn("gross", gross_cite["definition"].lower())
        self.assertEqual(measures.version(all_m["receivables_open"]), all_m["receivables_open"]["version"])
        self.assertEqual(measures.version(all_m["receivables_open_gross"]), all_m["receivables_open_gross"]["version"])

    def test_ratio_measures_state_denominator_in_catalogue_and_citation(self):
        ratios = [m for m in measures.base_measures().values() if m["unit"] == "percent"]
        self.assertGreaterEqual(len(ratios), 6)
        for m in ratios:
            mid = m["id"]
            self.assertTrue(m.get("denominator"), f"{mid} missing denominator")
            self.assertIn("denominator", m["definition"].lower(), mid)
            _sql, cite = measures.statement(mid, unchecked=True)
            self.assertEqual(cite.get("denominator"), m["denominator"], mid)
            self.assertEqual(measures.version(m), m["version"], mid)

    def test_operational_sql_measures_validate_and_pass_sql_check(self):
        all_m = measures.base_measures()
        for mid in ("awaiting_reply_by_person", "open_alerts_by_person", "po_count_and_value_by_supplier"):
            self.assertIn(mid, all_m)
            m = all_m[mid]
            sql, cite = measures.statement(mid)
            sqlt.check(sql, allowed_schema="")
            self.assertNotIn("biz.", sql.lower())
            self.assertEqual(cite["id"], mid)
            self.assertEqual(measures.version(m), m["version"], mid)
            self.assertTrue(measures.defined_on(m), mid)
            with self.assertRaises(ToolError):
                measures.statement(mid, by="supplier")
        po_sql, _ = measures.statement("po_count_and_value_by_supplier")
        self.assertIn("count(DISTINCT handle)", po_sql)
        self.assertNotIn("po_number", po_sql)


class Synonyms(unittest.TestCase):
    """The words people use for a figure ("sales", "invoiced" are revenue) belong to one
    measure each."""

    def test_sales_revenue_and_invoiced_are_the_one_revenue_measure(self):
        from operating import measures as ms
        owners = {}
        for mid, m in ms.measures().items():
            owners[m["name"].lower()] = mid
            for w in ms.synonyms_of(m):
                owners.setdefault(w.lower(), mid)
                self.assertEqual(owners[w.lower()], mid, w)
        self.assertEqual(owners["sales"], "revenue")
        self.assertEqual(owners["invoiced"], "revenue")

    def test_a_word_that_already_means_another_measure_is_refused(self):
        from operating import measures as ms
        base = {"a": {"name": "Revenue invoiced", "synonyms": ["sales"]},
                "b": {"name": "Units sold", "synonyms": ["Sales"]}}
        with self.assertRaises(ValueError):
            ms._check_synonyms(base)
        with self.assertRaises(ValueError):
            ms._check_synonyms({"a": {"name": "Revenue invoiced", "synonyms": ["x\\y"]}})
        with self.assertRaises(ValueError):
            ms._check_synonyms({"a": {"name": "Revenue invoiced"},
                                "b": {"name": "Units", "synonyms": ["revenue invoiced"]}})

class ExclusionWords(unittest.TestCase):
    def test_every_left_out_phrase_reads_as_a_noun_phrase_after_a_count(self):
        # 12-02 walk: "46 open on the books but not live: nothing left to deliver, or nobody has
        # ordered ... than closed orders take are not counted" (the app writes "<n> <says> are
        # not counted"); a phrase with a colon before its reasons cannot be followed by a verb
        said = [p["says"] for entry in measures.measures().values() for p in entry.get("parameters") or ()
                if p.get("says")]
        self.assertTrue(said)
        bad = [s for s in said if re.search(r"[:;]\s", re.sub(r"\([^)]*\)", "", s))]
        self.assertEqual(bad, [])
        # Every left-out phrase must start with a noun phrase (never a bare verb/participle like "made over...")
        bare_participle = [s for s in said if re.match(r"^(?:made|open on the books)\b", s, re.IGNORECASE)]
        self.assertEqual(bare_participle, [])
