"""A cell left empty because its copies disagree is never a silent blank: the row lists the
column's copies (``value_disputes``), a reader says each with its system ("Portal: On-Hold;
FileMaker: Released"), a marked copy reaches only a reader holding its marking, and a typed
column stays typed (NULL, never one copy's value). Pure Python: the build's row steps, the
reader's formatter and the page cells; the Postgres end to end is in test_business_views
(batches) and operator_api.tests.test_page_account (the batch page)."""
from __future__ import annotations

import json
import unittest

from operating.pg import business_views as bv
from operating.pg import copies_sql, row_reads

MARK = '["finance"]'


def cell(value, handle, marks="[]", currency=None):
    return bv.Cell(value=value, num=None, currency=currency, field_path="quality_status",
                   recorded_at="2026-12-01T10:00:00", marks=marks, handle=handle)


def rec(oid, binding, prop, *cells_, version_marks="[]"):
    r = bv.Rec(object_id=oid, object_type="Batch", binding=binding, audience_key="a")
    for c in cells_:
        r.handles[c.handle] = version_marks
        r.cells.setdefault(prop, []).append(c)
    return r


def batch(portal="On-Hold", fm="Released", *, fm_marks="[]"):
    return bv.Thing([rec("Batch:portal.app_batch_record:b1", "portal.app_batch_record",
                         "quality_status", cell(portal, "h-portal")),
                     rec("Batch:portal.fm_batch:b1", "portal.fm_batch", "quality_status",
                         cell(fm, "h-fm", marks=fm_marks))])


def built(thing, columns=("quality_status", "on_hold", "lot_number")):
    """The row as the build leaves it: fill, a column computed from it, the disputes."""
    from operating.pg.business_views_supply import hold_of
    row = bv.Row(thing)
    quality = bv.fill(row, thing, "quality_status", "quality_status")
    row.values["on_hold"] = hold_of(quality)
    row.derive("on_hold", row, "quality_status")
    plain, marked = bv.row_disputes(row, columns)
    return row, (json.loads(plain) if plain else {}), (json.loads(marked) if marked else {})


class Disputes(unittest.TestCase):
    def test_disagreeing_copies_leave_the_typed_column_null_and_list_every_copy(self):
        row, plain, marked = built(batch())
        # no copy is chosen: the flag stays NULL, typed; no hold read from either copy
        self.assertIsNone(row.values["on_hold"])
        self.assertEqual(marked, {})
        for column in ("quality_status", "on_hold"):   # on_hold: computed from it
            self.assertEqual([(c["system"], c["value"], c["handle"], c["property"])
                              for c in plain[column]],
                             [("portal", "On-Hold", "h-portal", "quality_status"),
                              ("filemaker", "Released", "h-fm", "quality_status")])
        said = {"value_disputes": plain, "value_disputes_marked": None}
        self.assertEqual(copies_sql.said(said, "on_hold"), "Portal: On-Hold; FileMaker: Released")
        self.assertIsNone(copies_sql.said(said, "lot_number"))   # not disputed: nothing said

    def test_copies_that_agree_list_nothing(self):
        row, plain, marked = built(batch("Released", "Released"))
        self.assertIs(row.values["on_hold"], False)
        self.assertEqual((plain, marked), ({}, {}))

    def test_a_column_a_later_read_gave_a_value_is_not_listed(self):
        thing = batch()
        row = bv.Row(thing)
        bv.fill(row, thing, "status", "quality_status", settle=False)
        row.values["status"] = "Realized"   # the builder read it from elsewhere
        plain, _marked = bv.row_disputes(row, ("status",))
        self.assertIsNone(plain)

    def test_a_marked_copy_reaches_only_a_reader_holding_its_marking(self):
        row, plain, marked = built(batch(fm_marks=MARK))
        self.assertEqual([c["system"] for c in plain["on_hold"]], ["portal"])
        self.assertEqual([c["value"] for c in marked["on_hold"]], ["Released"])
        # the marking joins the marked column's class only, never the plain one's
        self.assertIn("finance", row.col_marks.get(bv.MARKED_DISPUTES_COL, ""))
        self.assertNotIn(bv.DISPUTES_COL, row.col_marks)
        # a reader without it: the door returns the marked column NULL
        self.assertEqual(copies_sql.said({"value_disputes": plain,
                                          "value_disputes_marked": None}, "on_hold"),
                         "Portal: On-Hold")
        self.assertEqual(copies_sql.said({"value_disputes": json.dumps(plain),
                                          "value_disputes_marked": json.dumps(marked)},
                                         "on_hold"), "Portal: On-Hold; FileMaker: Released")

    def test_every_copy_is_listed_at_1_10_60(self):
        for n in (1, 10, 60):
            members = [rec(f"Batch:portal.fm_batch:{k:03d}", "portal.fm_batch", "quality_status",
                           cell(f"S{k}", f"h{k}")) for k in range(n)]
            members.insert(0, rec("Batch:portal.app_batch_record:x", "portal.app_batch_record",
                                  "quality_status", cell("On-Hold", "hp")))
            _row, plain, _m = built(bv.Thing(members))
            self.assertEqual(len(plain["on_hold"]), n + 1)
            self.assertEqual(len({c["handle"] for c in plain["on_hold"]}), n + 1)

    def test_every_record_view_carries_the_disputes_columns(self):
        classed = [v for v in bv.VIEWS.values() if v.classed]
        self.assertTrue(classed)
        for v in classed:
            self.assertEqual([c.kind for c in v.cols if c.name in copies_sql.DISPUTES],
                             ["jsonb", "jsonb"], v.name)
        for v in bv.VIEWS.values():   # the comms tables keep their shape
            if v.fill:
                self.assertIsNone(v.col(bv.DISPUTES_COL), v.name)

    def test_said_states_an_unknown_system_as_named_and_refuses_a_non_object(self):
        row = {"value_disputes": {"x": [{"system": "newsys", "value": "A"},
                                        {"system": "sage", "value": "12.5", "currency": "USD"}]}}
        self.assertEqual(copies_sql.said(row, "x"), "newsys: A; Sage: 12.5 USD")
        with self.assertRaises(ValueError):
            copies_sql.said({"value_disputes": "[1, 2]"}, "x")
        with self.assertRaises(ValueError):
            copies_sql.said({"value_disputes": "not json"}, "x")


class Reads(unittest.TestCase):
    def test_the_read_runs_on_a_view_built_before_the_column_and_after(self):
        sql = f"SELECT b.on_hold, {copies_sql.disputes_select('b')} FROM batches b"
        after = row_reads.resolve(sql, {"batches": {"on_hold": "boolean",
                                                    "value_disputes": "jsonb",
                                                    "value_disputes_marked": "jsonb"}})
        self.assertIn("b.value_disputes AS value_disputes", after)
        self.assertNotIn("to_jsonb", after)
        before = row_reads.resolve(sql, {"batches": {"on_hold": "boolean"}})
        self.assertIn("NULL::jsonb AS value_disputes,", before)
        self.assertNotIn("to_jsonb", before)
        # a column of another type is never read as jsonb: left as written
        other = row_reads.resolve("SELECT to_jsonb(b) -> 'x' FROM batches b",
                                  {"batches": {"x": "text"}})
        self.assertIn("to_jsonb(b) -> 'x'", other)
        with self.assertRaises(ValueError):
            copies_sql.disputes_select("b; DROP")


class PageCells(unittest.TestCase):
    ROW = {"on_hold": None, "planned_quantity": None, "scheduled_date": None, "total": None,
           "total_currency": None, "withheld": [],
           "value_disputes": {c: [{"system": "portal", "value": "1"},
                                  {"system": "filemaker", "value": "2"}]
                              for c in ("on_hold", "planned_quantity", "scheduled_date",
                                        "total")}}

    def test_every_cell_kind_says_the_copies_and_a_withheld_cell_stays_hidden(self):
        from operator_api import page_sql as ps
        from operating.record_lists import Column
        want = "Portal: 1; FileMaker: 2"
        row = dict(self.ROW)
        cells = [ps._t(row, "on_hold"), ps._d(row, "scheduled_date"),
                 ps._n(row, "planned_quantity"), ps._m(row, "total"),
                 ps._unstated(row, "planned_quantity"),
                 ps._cell(Column("on_hold", "On hold", "boolean"), row, None)]
        self.assertEqual([(c.text, c.hidden) for c in cells], [(want, False)] * len(cells))
        self.assertTrue(all(c.why == ps.DISPUTED_WHY for c in cells))
        self.assertTrue(ps._shows(row, "on_hold"))
        # the reader may not read the column: hidden, its copies never said
        row["withheld"] = ["on_hold"]
        got = ps._cell(Column("on_hold", "On hold", "boolean"), row, None)
        self.assertEqual((got.text, got.hidden), (None, True))
        # an amount whose currency's copies differ: the amount with each copy's currency
        row = {"total": "10.5", "total_currency": None, "withheld": [],
               "value_disputes": {"total_currency": [{"system": "portal", "value": "CAD"},
                                                     {"system": "sage", "value": "USD"}]}}
        self.assertEqual(ps._m(row, "total").text, "10.5 (Portal: CAD; Sage: USD)")
        # nothing disputed: as before
        self.assertEqual(ps._n({"x": None, "withheld": []}, "x").text, None)
        self.assertFalse(ps._shows({"x": None, "withheld": []}, "x"))


if __name__ == "__main__":
    unittest.main()
