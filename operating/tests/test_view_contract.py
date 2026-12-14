"""The view contract the framework makes (``business_views_contract``, ``record_class``): every
view whose rows are business records carries the one record class unless it says why not
(C3), a source's declared blank is no value and a basis never says stated beside a NULL
(C5), a column computed from cells carries every input cell's markings (C7) and every record
view declares its grain, measured beside its columns' health (C1). Rules on
the registry and on ``Row``; then one build of the business views fixture
(``test_business_views.build``) with a purchase order whose two priced lines carry different
markings and BC cards stating their defaults: every money column of every view is marked
wherever the cell it cites is, a default reads as no value, and each view's grain reading
is the exact count over its table. Evidence: isolated-fixture."""
from __future__ import annotations

import importlib
import json
import os
import pkgutil
import tempfile
import unittest
from unittest import mock

import operating.pg as pg_pkg
from ontology import store_ddl
from operating.pg import business_views as bv
from operating.pg import business_views_contract as contract
from operating.pg import record_class as rc

# the views whose rows are no business record, each saying why (``View.unclassed``)
NOT_RECORDS = {"staff", "mission_control_items", "emails",
               "teams_messages", "meetings", "meeting_transcripts", "sharepoint_files",
               "attachments"}


def _all_views() -> dict:
    for m in pkgutil.iter_modules(pg_pkg.__path__):
        if m.name.startswith("business_views"):
            importlib.import_module(f"operating.pg.{m.name}")
    return bv.VIEWS


def rec(binding: str, oid: str, otype: str = "T") -> bv.Rec:
    return bv.Rec(object_id=oid, object_type=otype, binding=binding, audience_key="a",
                  handles={f"api://{binding or 'x'}/{oid}@1": "[]"})


def cell(marks: str, handle: str = "api://x/1@1", value: str = "1.00") -> bv.Cell:
    return bv.Cell(value, None, "CAD", "row.amount", 0, marks, handle)


def classed(view: str, *made: tuple) -> list:
    """Rows of view ``view`` its builder did not classify, through the class wrapper."""
    def build(rd, as_of):
        for thing, values, joined in made:
            row = bv.Row(thing)
            for other in joined:
                row.add_thing(other)
            row.values.update(values)
            yield row
    return list(rc.classed_rows(view, build)(None, None))


class EveryRecordViewIsClassed(unittest.TestCase):
    def test_every_view_is_classed_or_says_why_its_rows_are_no_record(self):
        views = _all_views()
        self.assertEqual({n for n, v in views.items() if not v.classed}, NOT_RECORDS)
        for name, v in views.items():
            cols = [c.name for c in v.cols]
            for col in rc.CLASS_COLUMNS:
                self.assertEqual(cols.count(col), 1 if v.classed else 0, (name, col))
            if not v.classed:
                self.assertGreater(len(v.unclassed.strip()), 20, name)

    def test_an_unclassed_view_without_a_reason_is_refused(self):
        with self.assertRaises(ValueError):
            bv.view("contract_probe", "a probe", [("name", "text", "a name")], ("Customer",),
                    classed=False)
        self.assertNotIn("contract_probe", bv.VIEWS)
        register = bv.view("contract_probe", "a probe", [("name", "text", "a name")],
                           ("Person",), unclassed="a directory, no record", grain=("name",))
        try:
            register(lambda rd, as_of: iter(()))
            v = bv.VIEWS["contract_probe"]
            self.assertFalse(v.classed)
            self.assertNotIn("record_class", [c.name for c in v.cols])
        finally:
            bv.VIEWS.pop("contract_probe", None)

    def test_the_default_labels_are_the_views_own_numbers_names_and_parties(self):
        views = _all_views()
        self.assertEqual((views["products"].labels, views["products"].parties),
                         (("name", "item_code"), ()))
        # a party view judges its own name as a party's (a retired card is no test)
        self.assertEqual((views["customers"].labels, views["customers"].parties),
                         (("customer_code",), ("name",)))
        # a line view judges its head's number it carries, never the lot's supplier
        self.assertEqual((views["batch_materials"].labels, views["batch_materials"].parties,
                          views["batch_materials"].head), (("batch_code",), (), "batches"))

    def test_a_row_its_builder_did_not_class_is_classed_from_its_copies_and_labels(self):
        got = classed("products",
                      (bv.Thing([rec("bc.items", "p1")]), {"name": "Lotion", "item_code": "L1"}, ()),
                      (bv.Thing([rec("portal.app_product", "p2")]),
                       {"name": "V1 Demo 60 mL", "item_code": "D1"}, ()),
                      (bv.Thing([rec("portal.app_product", "p3"), rec("bc.items", "p4")]),
                       {"name": "Lotion", "item_code": "L2"}, ()))
        self.assertEqual([r.values["record_class"] for r in got], ["pilot", "test", "real"])
        self.assertEqual([r.values["pilot"] for r in got], [True, False, False])
        cust = classed("customers",
                       (bv.Thing([rec("portal.sage_ar_customer", "c1")]),
                        {"name": "Laura TEST", "customer_code": "LT1"}, ()),
                       (bv.Thing([rec("portal.sage_ar_customer", "c2")]),
                        {"name": "Lorpon Labels (DO NOT USE)", "customer_code": "LL1"}, ()))
        self.assertEqual([r.values["record_class"] for r in cust], ["test", "real"])

    def test_a_line_takes_its_heads_copies_system(self):
        head = bv.Thing([rec("bc.batches", "b1", "Batch")])
        line = bv.Thing([rec("portal.app_batch_material", "m1",
                             "RelPublicAppBatchRecordMaterial")])
        got = classed("batch_materials", (line, {"batch_code": "B-1"}, (head,)),
                      (line, {"batch_code": "UAT-B2"}, ()))
        self.assertEqual([r.values["record_class"] for r in got], ["pilot", "test"])

    def test_a_row_naming_no_system_is_unknown_and_said(self):
        with self.assertLogs("operating.pg.record_class", level="WARNING"):
            got = classed("products", (bv.Thing([rec("", "p9")]), {"name": "Lotion"}, ()))
        self.assertEqual(got[0].values["record_class"], "unknown")


class MarksAreTheUnionOfTheInputs(unittest.TestCase):
    def test_the_union_is_a_marking_set_a_reader_holds(self):
        self.assertIsNone(bv.union_marks(None, "", "[]"))
        both = bv.union_marks('["purchasing_prices"]', '["finance"]', "[]")
        self.assertEqual(both, '["finance","purchasing_prices"]')
        self.assertIn(both, store_ddl.MARKING_SETS)
        self.assertEqual(bv.union_marks('["pii","finance"]'), '["finance","pii"]')

    def test_a_computed_column_carries_every_inputs_marks(self):
        row = bv.Row()
        row.read_cell("lines_total", cell('["purchasing_prices"]', "api://l/1@1"), "L:1",
                      link_marks='["l5"]')
        row.read_cell("lines_total", cell('["finance"]', "api://l/2@1"), "L:2")
        self.assertEqual(row.col_marks["lines_total"], '["finance","purchasing_prices"]')
        self.assertEqual(set(row.col_reads["lines_total"]), {"L:1", "L:2"})
        self.assertEqual(row.col_link_marks["lines_total"], {'["l5"]'})
        # a column derived from it carries them, joined to its own
        row.col_marks["total"] = '["pii"]'
        row.derive("total", row, "lines_total")
        self.assertEqual(row.col_marks["total"], '["finance","pii","purchasing_prices"]')
        # an unmarked input marks nothing
        row.read_cell("plain", cell("[]"), "L:3")
        self.assertNotIn("plain", row.col_marks)

    def test_a_derived_amount_is_marked_with_every_cells_markings(self):
        row = bv.Row()
        bv._money_cell(row, "margin", bv.Decimal("2"), "CAD",
                       [(cell('["finance","pii"]'), rec("x", "a")),
                        (cell('["l5"]'), rec("x", "b"))])
        self.assertEqual(row.col_marks["margin"], '["finance","l5","pii"]')
        self.assertEqual(row.col_marks["margin_currency"], '["finance","l5","pii"]')


def native(s, otype: str, binding: str, key: str, values: dict) -> str:
    """A record the Portal itself issued (lineage ``original``: no migration's copy)."""
    from operating.tests import test_business_views as tbv
    oid = f"{otype}:{binding}:{key}"
    s.obj(oid, f"api:{binding}", tbv._api(binding, key), "original")
    for prop, value in values.items():
        s.val(oid, prop, "text", value)
    return oid


class EveryCopyIsShown(unittest.TestCase):
    """Owner 12-08: no copy outranks another. A column holds a value only when every copy
    stating it states the same; where they differ it is empty (none picked) and the row lists
    every copy's statement with its origin and capture time, a marked copy apart."""

    @staticmethod
    def copy(binding: str, key: str, values: dict, marks: str = "[]",
             lineage: str = "fm_bronze") -> bv.Rec:
        oid = f"AssemblyOrder:{binding}:{key}"
        r = rec(binding, oid, "AssemblyOrder")
        handle = next(iter(r.handles))
        r.lineages.add(lineage)
        for prop, value in values.items():
            r.cells[prop] = [bv.Cell(value, None, None, f"row.{prop}", "2026-12-08T10:00:00Z",
                                     marks if prop == "line" else "[]", handle, lineage=lineage)]
        return r

    def test_every_record_view_carries_every_copys_statements(self):
        for name, v in _all_views().items():
            if v.classed:
                self.assertIsNotNone(v.col(bv.COPIES_COL), name)
                self.assertIsNotNone(v.col(bv.MARKED_COPIES_COL), name)

    def test_copies_that_differ_leave_the_column_empty_and_are_all_listed(self):
        portal = self.copy("portal.app_manufacturing_order", "x",
                           {"line": "1", "code": "AO-1", "status": "Realized"})
        fm = self.copy("portal.fm_assembly_order", "1",
                       {"line": "10", "code": "AO-1", "status": " realized ", "mo": "MO-9"},
                       marks='["finance"]')
        staged = self.copy("portal.app_manufacturing_order", "a", {"code": "AO-1-9", "lot": "L1"},
                           lineage="gold_native_staging")
        thing = bv.Thing(sorted([fm, staged, portal], key=bv.listing_key))
        self.assertEqual(thing.members, [portal, fm, staged])   # a staging copy last
        row = bv.Row(thing)
        # 1 and 10: none picked, and no other property fills the column instead
        self.assertIsNone(bv.fill(row, thing, "production_line", "line"))
        self.assertIsNone(bv.fill(row, thing, "production_line", "mo"))
        self.assertIsNone(row.values["production_line"])
        # the same value (case and spacing aside): shown; a staging copy's other code is
        # plumbing, never a disagreement; it speaks only where no other copy states a value
        self.assertEqual(bv.fill(row, thing, "order_number", "code"), "AO-1")
        self.assertEqual(bv.fill(row, thing, "status", "status"), "Realized")
        self.assertEqual(bv.fill(row, thing, "lot", "lot"), "L1")
        self.assertEqual(bv.pick(thing, "line"), (None, None))
        plain, marked = (json.loads(x) for x in bv.row_copies(row))
        self.assertEqual([(c["system"], c["value"], c["captured_at"], c["lineage"])
                          for c in plain["code"]],
                         [("portal", "AO-1", "2026-12-08T10:00:00Z", "fm_bronze"),
                          ("filemaker", "AO-1", "2026-12-08T10:00:00Z", "fm_bronze"),
                          ("portal", "AO-1-9", "2026-12-08T10:00:00Z", "gold_native_staging")])
        # the finance-marked copy is listed apart: a reader without finance keeps the rest
        self.assertEqual([c["value"] for c in plain["line"]], ["1"])
        self.assertEqual([c["value"] for c in marked["line"]], ["10"])
        self.assertNotIn(bv.COPIES_COL, row.col_marks)
        self.assertEqual(json.loads(row.col_marks[bv.MARKED_COPIES_COL]), ["finance"])
        self.assertEqual(set(row.col_reads[bv.MARKED_COPIES_COL]), {fm.object_id})
        # a plain count per property: listed, and those whose copies state more than one value
        self.assertEqual(row.copies_listed, ("code", "line", "status"))
        self.assertEqual(row.copies_differ, ("code", "line"))

    def test_one_statement_or_a_joined_records_copies_list_nothing(self):
        portal = self.copy("portal.app_manufacturing_order", "x", {"line": "1"})
        fm = self.copy("portal.fm_assembly_order", "1", {"code": "AO-1"})
        thing = bv.Thing([portal, fm])
        row = bv.Row(thing)
        other = bv.Thing([self.copy("portal.fm_assembly_order", "2", {"code": "AO-2"}),
                          self.copy("portal.app_manufacturing_order", "y", {"code": "AO-3"})])
        row.add_thing(other)   # a joined record's copies are on its own row
        self.assertEqual(bv.row_copies(row), (None, None))
        self.assertEqual(bv.row_copies(bv.Row(bv.Thing([portal]))), (None, None))


class UnknownIsNull(unittest.TestCase):
    @staticmethod
    def num(value: str, path: str) -> bv.Cell:
        return bv.Cell(value, bv.Decimal(value), "CAD", path, 0, "[]", "api://x/1@1")

    def test_every_unset_reading_is_declared_per_source_and_field_kind_with_its_signal(self):
        seen = set()
        for b in (*contract.UNSET_READINGS, *bv.BLANKS):
            self.assertIn(b.kind, contract.FIELD_KINDS, b)
            self.assertGreater(len(b.signal), 60, b)
            self.assertNotIn((b.binding, b.kind), seen, b)
            seen.add((b.binding, b.kind))
            self.assertTrue(b.fields or b.kind == contract.DATE, b)
            self.assertTrue(b.values, b)

    def test_a_stated_zero_is_kept_by_pick_and_money_whoever_its_source(self):
        def card(oid: str, price: str) -> bv.Rec:
            r = rec("bc.items", oid)
            r.cells["bc_unit_price"] = [self.num(price, "row.unitPrice")]
            return r
        # a source's likely unset default (its evidence is in UNSET_READINGS) is read as stated
        got, _by = bv.pick(bv.Thing([card("i3", "0")]), "bc_unit_price")
        self.assertEqual(got.value, "0")
        row = bv.Row()
        bv.money(row, "credit_limit", self.num("0", "row.creditLimit"),
                 rec("bc.customers", "c1"))
        self.assertEqual((row.values["credit_limit"], row.values["credit_limit_currency"]),
                         (bv.Decimal("0"), "CAD"))
        self.assertIn("credit_limit", row.cites)

    def test_a_date_a_source_writes_as_0_is_no_date(self):
        self.assertIsNone(bv.to_date("0"))
        self.assertIsNone(bv.to_date("00000000"))
        self.assertEqual(bv.to_date("20261201"), bv.dt.date(2026, 12, 1))

    def test_a_basis_never_says_stated_beside_a_null_value(self):
        def build(rd, as_of):
            for basis, value in (("stated", None), ("stated", 1), ("origin_item_cost", None)):
                row = bv.Row()
                row.values.update(amount_basis=basis, unit_price=value, line_total=value)
                row.cites["amount_basis"] = ["api://x/1@1", "row.unit_price"]
                yield row
        with self.assertLogs("operating.pg.business_views_contract", level="WARNING"):
            got = list(contract.stated_rows("v", build, (("amount_basis",
                                                         ("unit_price", "line_total")),))(None, None))
        self.assertEqual([r.values["amount_basis"] for r in got],
                         [None, "stated", "origin_item_cost"])
        self.assertNotIn("amount_basis", got[0].cites)
        with self.assertRaisesRegex(ValueError, "stated"):   # vouching for no column of it
            bv.view("contract_probe", "a probe", [("amount_basis", "text", "a basis")],
                    ("Customer",), stated={"amount_basis": ("unit_price",)},
                    grain=bv.RECORD_GRAIN)(
                        lambda rd, as_of: iter(()))
        self.assertNotIn("contract_probe", bv.VIEWS)


class ItemsAndStock(unittest.TestCase):
    """Census group C: the item grain, the stock location's costs and committed figure, and
    the one system rule of a generic relation's binding."""

    def test_a_generic_relations_binding_names_the_system_of_its_schema(self):
        for binding, system in (("gen.public.bulk_inventory_item", "portal"),
                                ("gen.public.app_inventory_lot", "portal"),
                                ("gen.silver.finished_product", "filemaker"),
                                ("gen.public.fm_batch", "filemaker"),
                                ("gen.sage.ic_hist", "sage"), ("gen.bc.items", "bc"),
                                ("gen.sharepoint.lists", "sharepoint"),
                                ("bc.items", "bc"), ("portal.sage_ic_item", "sage"),
                                ("portal.fm_batch", "filemaker"), ("portal.app_product", "portal"),
                                ("portal.rel_sage_ar_open_document", "sage"),
                                ("gen.teams.chat_messages", "teams"),
                                ("teams.channel_messages", "teams")):
            self.assertEqual(bv.system_of(binding), system, binding)
        self.assertNotIn("gen", {bv.system_of(b) for b in (
            "gen.public.x", "gen.silver.x", "gen.sharepoint.x")})

    @staticmethod
    def stock_cell(value: str, path: str) -> bv.Cell:
        return bv.Cell(value, bv.Decimal(value), None, path, 0, "[]", "api://x/1@1")

    def test_a_sage_item_locations_costs_are_in_its_stated_currency_and_a_zero_standard_stays(self):
        location = rec("gen.sage.ic_item_location", "l1")
        row = bv.Row()
        for column, path, value in (("standard_unit_cost", "row.stdcost", "0"),
                                    ("recent_unit_cost", "row.recentcost", "3.50"),
                                    ("last_unit_cost", "row.lastcost", "0"),
                                    ("total_cost", "row.totalcost", "0")):
            cost = self.stock_cell(value, path)
            got, _by = bv.pick(bv.Thing([_with(location, "x", cost)]), "x")
            bv.money(row, column, got, location)
        # every stated 0 stays, the standard cost's included
        self.assertEqual((row.values["standard_unit_cost"], row.values["standard_unit_cost_currency"]),
                         (bv.Decimal("0"), "CAD"))
        self.assertEqual((row.values["recent_unit_cost"], row.values["recent_unit_cost_currency"]),
                         (bv.Decimal("3.50"), "CAD"))
        self.assertEqual((row.values["last_unit_cost"], row.values["last_unit_cost_currency"]),
                         (bv.Decimal("0"), "CAD"))
        self.assertEqual((row.values["total_cost"], row.values["total_cost_currency"]),
                         (bv.Decimal("0"), "CAD"))
        real = bv.Row()
        bv.money(real, "standard_unit_cost", self.stock_cell("4.25", "row.stdcost"), location)
        self.assertEqual((real.values["standard_unit_cost"], real.values["standard_unit_cost_currency"]),
                         (bv.Decimal("4.25"), "CAD"))

    def test_the_currency_is_stated_per_source_field_and_no_other_amount_gets_one(self):
        self.assertEqual(contract.stated_currency("gen.sage.ic_item_location",
                                                  self.stock_cell("1", "row.stdcost")), "CAD")
        rule = contract.inferred_currency("gen.sage.ic_item_location",
                                          self.stock_cell("1", "row.totalcost"))
        self.assertEqual(rule.basis, "inferred_home_currency")   # said, never passed as stated
        self.assertIn("INFERRED", rule.signal)
        for binding, path in (("gen.sage.ic_item_location", "row.qtyonhand"),
                              ("portal.app_product", "row.stdcost"),
                              ("bc.items", "row.stdcost")):
            self.assertIsNone(contract.stated_currency(binding, self.stock_cell("1", path)), path)
        row = bv.Row()
        bv.money(row, "unit_cost", self.stock_cell("2", "row.unit_cost"),
                 rec("portal.app_product", "p1"))
        self.assertEqual((row.values["unit_cost"], row.values["unit_cost_currency"]), (None, None))


def _with(base: bv.Rec, prop: str, cell_: bv.Cell) -> bv.Rec:
    held = bv.Rec(object_id=base.object_id, object_type=base.object_type, binding=base.binding,
                  audience_key=base.audience_key, handles=base.handles)
    held.cells[prop] = [cell_]
    return held


def marked_po(s) -> None:
    """A purchase order whose two priced lines carry different markings (purchasing prices,
    finance): its lines_total carries both."""
    sup = native(s, "Supplier", "portal.app_supplier", "mk-sup",
                 {"name": "Marked Supply", "code": "MKS"})
    po = native(s, "PurchaseOrder", "portal.app_purchase_order", "mk", {
        "po_number": "PO-MK", "status": "Pending", "expected_date": "2026-12-20",
        "order_date": "2026-11-01", "currency": "CAD"})
    s.link("of-mk", "PurchaseOrder.ordered_from", po, sup, "verified")
    for i, marks in enumerate(('["purchasing_prices"]', '["finance"]')):
        ln = native(s, "PurchaseOrderLine", "portal.app_purchase_order_line", f"mk-{i}", {
            "ordered_quantity": "2", "received_quantity": "0", "item_code": f"RM-MK{i}"})
        s.val(ln, "unit_price", "money", "5.00", currency="CAD", markings=marks)
        s.val(ln, "line_total", "money", "10.00", currency="CAD", markings=marks)
        s.link(f"pl-mk-{i}", "PurchaseOrderLine.line_of", ln, po, "verified")
    # a line stating no price at all (contract C5: its basis never says stated)
    bare = native(s, "PurchaseOrder", "portal.app_purchase_order", "np", {
        "po_number": "PO-BARE", "status": "Pending", "order_date": "2026-11-02", "currency": "CAD"})
    s.link("of-np", "PurchaseOrder.ordered_from", bare, sup, "verified")
    ln = native(s, "PurchaseOrderLine", "portal.app_purchase_order_line", "np-0", {
        "ordered_quantity": "3", "received_quantity": "0", "item_code": "RM-NP"})
    s.link("pl-np-0", "PurchaseOrderLine.line_of", ln, bare, "verified")


def bc_defaults(s) -> None:
    """BC cards stating their defaults (contract C5): a customer whose credit limit is BC's 0
    and an item priced 0 beside one priced 12.50."""
    cust = native(s, "Customer", "bc.customers", "zero-limit",
                  {"name": "Zero Limit Co", "erp_code": "ZLC"})
    source_val(s, cust, "bc_credit_limit", "0", "row.creditLimit")
    for key, price in (("zero-price", "0"), ("priced", "12.50")):
        item = native(s, "Product", "bc.items", key, {"name": f"Card {key}", "code": key.upper()})
        source_val(s, item, "bc_unit_price", price, "row.unitPrice")


def bc_masters(s) -> None:
    """BC-only master records: one a Sage order is placed by, one sharing its code with a
    Sage account of another name (no merge), one with neither (a pilot record)."""
    used = native(s, "Customer", "bc.customers", "used", {"name": "Usedby Order Co",
                                                           "erp_code": "UOC1"})
    so = native(s, "SalesOrder", "portal.sage_oe_order_header", "uoc",
                {"order_number": "SO-UOC1", "order_date": "2026-10-02"})
    s.link("ob-uoc", "SalesOrder.ordered_by", so, used, "verified")
    native(s, "Customer", "bc.customers", "twin", {"name": "Twinned Card Co", "erp_code": "TWC9"})
    native(s, "Customer", "portal.sage_ar_customer", "twin", {"name": "Quite Other Name Ltd",
                                                               "erp_code": "TWC9"})
    native(s, "Customer", "bc.customers", "lone", {"name": "Lone Pilot Co", "erp_code": "LPC1"})
    # a BC item a BC line orders: of an order the Portal holds too (real use), and of an
    # order only BC holds (none)
    for key, portal in (("hop", True), ("bco", False)):
        item = native(s, "Product", "bc.items", key, {"name": f"Hop item {key}",
                                                       "code": f"ITEM-{key.upper()}"})
        order = native(s, "SalesOrder", "bc.sales_orders", key, {"order_number": f"SO-{key}"})
        if portal:
            twin = native(s, "SalesOrder", "portal.app_sales_order", key,
                          {"order_number": f"SO-{key}"})
            s.link(f"tw-so-{key}", "SalesOrder.same_record_as", order, twin, "verified")
        ln = native(s, "SalesOrderLine", "bc.sales_order_lines", key, {"quantity": "1"})
        s.link(f"lo-{key}", "SalesOrderLine.line_of", ln, order, "verified")
        s.link(f"fi-{key}", "SalesOrderLine.for_item", ln, item, "verified")


def source_val(s, oid: str, prop: str, value: str, path: str) -> None:
    """A CAD money cell at its source's own field path (the BC API field, as the live store
    holds it): the blank rules are declared per source field."""
    from tests import test_ontology_tools_evidence as ev
    handle, lineage, marks = s.handles[oid]
    s.conn.execute("INSERT INTO object_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (oid, prop, "money", value, None, None, "CAD", None, None, handle, path,
                    ev._h(f"{handle}|{prop}|{value}"), lineage, oid.split(":")[1], "as_is", 0,
                    marks, ev.T0, None))


class EveryRecordViewHasAGrain(unittest.TestCase):
    def test_every_record_view_declares_a_grain_of_its_own_columns(self):
        record_views = [v for v in bv.VIEWS.values() if v.fill is None]
        self.assertGreater(len(record_views), 40)
        for v in record_views:
            self.assertTrue(v.grain, v.name)
            names = {c.name for c in v.cols} | {"handle"}
            self.assertLessEqual(set(v.grain), names, v.name)
            self.assertEqual(bv.dictionary()[v.name]["grain"], list(v.grain))

    def test_a_view_without_a_grain_or_naming_no_column_of_its_own_is_refused(self):
        cols = [("name", "text", "a name")]
        for grain in (None, (), ("nothing",), ("name", "name")):
            with self.assertRaisesRegex(ValueError, "grain"):
                bv.view("contract_probe", "a probe", cols, ("Customer",), grain=grain)(
                    lambda rd, as_of: iter(()))
            self.assertNotIn("contract_probe", bv.VIEWS)

    def test_a_grain_reading_is_its_counts_and_shares(self):
        got = contract.grain_reading(10, 2, 5, 1, 3)
        self.assertEqual(got["top_values"], {"rows": 10, "null_key_rows": 2, "keys": 5,
                                             "duplicate_keys": 1, "duplicate_rows": 3})
        self.assertEqual((got["fill"], got["cut_share"], got["top_share"], got["distinct_n"]),
                         (0.8, 0.2, 3 / 8, 5))
        self.assertEqual(contract.grain_reading(0, 0, 0, 0, 0)["fill"], None)
        self.assertEqual(contract.grain_column(("a", "b")), "(grain) a, b")


class MasterRecordsInUse(unittest.TestCase):
    @staticmethod
    def row(handle, binding, code, oid):
        r = bv.Row()
        r.handle = handle
        r.members = [rec(binding, oid, "Supplier")]
        r.values["supplier_code"] = code
        return r

    def test_unreadable_evidence_hides_nothing(self):
        class Unreadable:
            memo = None

            class conn:
                @staticmethod
                def execute(*_a, **_k):
                    raise RuntimeError("no links")
        rows = [self.row("h1", "bc.vendors", "V1", "Supplier:bc.vendors:1")]
        for r in rows:
            rc.classify(r, None, pilot=True, labels=(), parties=())
        self.assertEqual(rows[0].values["record_class"], "pilot")
        with self.assertLogs("operating.pg.record_class", level="WARNING"):
            self.assertEqual(rc.real_use("suppliers", rows, Unreadable(), "Supplier",
                                         ("supplier_code",), (), ()), 1)
        self.assertEqual((rows[0].values["pilot"], rows[0].values["record_class"]),
                         (False, "real"))

    def test_a_key_or_party_group_a_real_row_holds_is_a_twin(self):
        class NoLinks:
            memo = None

            class conn:
                @staticmethod
                def execute(*_a, **_k):
                    return []
        sage = self.row("hs", "portal.sage_ap_vendor", "V2", "Supplier:portal.sage_ap_vendor:2")
        by_code = self.row("hb", "bc.vendors", " v2 ", "Supplier:bc.vendors:2")
        by_group = self.row("hg", "bc.vendors", "V3", "Supplier:bc.vendors:3")
        by_group.values["party_handles"] = ["hg", "hs"]
        lone = self.row("hl", "bc.vendors", "V4", "Supplier:bc.vendors:4")
        lone.values["party_handles"] = ["hl"]
        rows = [sage, by_code, by_group, lone]
        for r in rows:
            rc.classify(r, None, pilot=rc.bc_only(r.members), labels=(), parties=())
        rc.real_use("suppliers", rows, NoLinks(), "Supplier", ("supplier_code", "party_handles"),
                    (), ())
        self.assertEqual([r.values["record_class"] for r in rows],
                         ["real", "real", "real", "pilot"])

    def test_the_master_views_declare_their_keys(self):
        self.assertEqual({n: v.master for n, v in bv.VIEWS.items() if v.master},
                         {"customers": ("customer_code", "party_handles"),
                          "products": ("item_code",),
                          "suppliers": ("supplier_code", "party_handles")})


class ContractOnTheFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_store_mode
        from operating.tests import test_business_views as tbv
        floor = mock.patch.dict(os.environ, {"PLX_BIZ_MIN_FREE_GB": "0"})
        floor.start()
        cls.addClassCleanup(floor.stop)
        org = tempfile.TemporaryDirectory()
        cls.addClassCleanup(org.cleanup)
        tbv.org_capture(org.name)
        env = mock.patch.dict(os.environ, {"PLX_STATE_DIR": org.name})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.store = tbv.build()
        marked_po(cls.store)
        bc_defaults(cls.store)
        bc_masters(cls.store)
        cls.store.conn.commit()
        cls.dsn = pg_store_mode._load("", cls.store.conn)
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            for mig in ("0038_own_issued_documents.sql", "0040_people_excluded_objects.sql",
                        "0041_business_views.sql"):
                c.execute((MIGRATIONS_DIR / mig).read_text())
            c.execute("INSERT INTO ontology.people_excluded_state (exclusion, built_at, objects, "
                      "handles, covered_ver) VALUES ('fixture', 'now', 0, 0, "
                      "(SELECT COALESCE(MAX(ver), 0) FROM ontology.object_versions))")
        cls.built = bv.build(cls.dsn, None, schema=tbv.SCHEMA, as_of=tbv.AS_OF)
        with psycopg.connect(cls.dsn, autocommit=True) as c:   # the health table (C6, C1)
            for mig in ("0060_view_state.sql", "0069_column_health_counts.sql",
                        "0079_column_health_facts.sql"):
                c.execute((MIGRATIONS_DIR / mig).read_text())

    def connect(self):
        import psycopg
        c = psycopg.connect(self.dsn)
        self.addCleanup(c.close)
        return c

    def test_a_bc_only_record_nothing_uses_is_pilot_and_a_used_one_is_not(self):
        """Pilot master rows are BC-only and unused (``record_class.real_use``): the
        fixture's BC payment vendor CRODA CANADA (EFT) is one business with the Portal's
        Croda Canada (``party_keys``), so it is real, never hidden."""
        c = self.connect()
        pilots = c.execute("SELECT name, source_systems FROM biz.customers WHERE "
                           "record_class = 'pilot'").fetchall()
        self.assertIn(("Lone Pilot Co", "bc"), pilots)
        self.assertEqual({s for _n, s in pilots}, {"bc"})
        self.assertEqual(c.execute("SELECT record_class, pilot FROM biz.suppliers WHERE name = "
                                   "'CRODA CANADA (EFT)'").fetchall(), [("real", False)])

    def test_every_classed_view_classes_every_row(self):
        c = self.connect()
        for name, v in bv.VIEWS.items():
            if not v.classed:
                continue
            got = c.execute(f"SELECT count(*), count(*) FILTER (WHERE record_class IS NULL OR "
                            f"record_class NOT IN ('real', 'pilot', 'test', 'unknown')) "
                            f"FROM biz.{name}").fetchone()
            self.assertEqual(got[1], 0, name)

    def test_lines_total_and_the_total_from_lines_carry_every_lines_marking(self):
        c = self.connect()
        total, lines_total, marks = c.execute(
            "SELECT t.total, t.lines_total, k.marks FROM biz.purchase_orders t "
            "JOIN biz.col_classes k ON k.id = t.col_class WHERE t.po_number = 'PO-MK'"
        ).fetchone()
        # the header states no total: none is made from the lines (owner 12-10), whose sum
        # is its own column carrying every line's marking
        self.assertEqual((lines_total, total), (bv.Decimal("20.00"), None))
        for col in ("lines_total", "lines_total_currency"):
            self.assertEqual(marks.get(col), '["finance","purchasing_prices"]', col)

    def test_a_bc_only_master_record_is_pilot_only_when_nothing_uses_it(self):
        c = self.connect()
        got = dict(c.execute("SELECT customer_code, record_class FROM biz.customers WHERE "
                             "customer_code IN ('UOC1', 'LPC1') OR name = 'Twinned Card Co'"))
        self.assertEqual(got, {"UOC1": "real", "TWC9": "real", "LPC1": "pilot"})
        self.assertEqual(c.execute("SELECT count(*) FROM biz.customers WHERE customer_code = "
                                   "'TWC9'").fetchone()[0], 2)   # two accounts, no merge
        self.assertEqual(c.execute("SELECT source_systems FROM biz.customers WHERE customer_code "
                                   "IN ('UOC1', 'LPC1')").fetchall(), [("bc",), ("bc",)])
        # the BC line of an order the Portal holds too uses its item; a BC-only order's does not
        self.assertEqual(dict(c.execute("SELECT item_code, record_class FROM biz.products WHERE "
                                        "item_code IN ('ITEM-HOP', 'ITEM-BCO')")),
                         {"ITEM-HOP": "real", "ITEM-BCO": "pilot"})

    def test_no_row_says_stated_beside_a_null_value(self):
        c = self.connect()
        self.assertEqual(bv.VIEWS["purchase_order_lines"].stated,
                         (("amount_basis", ("unit_price",)),))
        self.assertEqual(c.execute("SELECT amount_basis, unit_price FROM biz.purchase_order_lines "
                                   "WHERE po_number = 'PO-BARE'").fetchall(), [('not_stated', None)])   # the line says so at its source
        self.assertEqual({r[0] for r in c.execute(
            "SELECT amount_basis FROM biz.purchase_order_lines WHERE po_number = 'PO-MK'")},
            {contract.STATED})
        for name, v in bv.VIEWS.items():
            for basis, cols in v.stated:
                nulls = " OR ".join(f'"{col}" IS NULL' for col in cols)
                got = c.execute(f'SELECT count(*) FROM biz.{name} WHERE "{basis}" = %s AND '
                                f"({nulls})", (contract.STATED,)).fetchone()[0]
                self.assertEqual(got, 0, (name, basis))

    def test_a_bc_zero_default_is_served_as_stated(self):
        c = self.connect()
        self.assertEqual(c.execute("SELECT credit_limit FROM "
                                   "biz.customers WHERE name = 'Zero Limit Co'").fetchall(),
                         [(bv.Decimal("0"),)])
        self.assertEqual(sorted(c.execute("SELECT item_code, unit_price FROM biz.products "
                                          "WHERE item_code IN ('ZERO-PRICE', 'PRICED')")),
                         [("PRICED", bv.Decimal("12.50")), ("ZERO-PRICE", bv.Decimal("0"))])

    def test_every_money_column_is_marked_wherever_its_input_is(self):
        """Every view, every money column holding a value: the markings of the cell it cites
        are among the column's own (the door withholds it from a reader lacking them)."""
        c = self.connect()
        held: dict[tuple[str, str], set[str]] = {}
        for handle, path, marks in c.execute(
                "SELECT v.l1_handle, f.field_path, k.markings FROM ontology.value_cells x "
                "JOIN ontology.value_sources s ON s.src = x.src JOIN ontology.object_versions v "
                "ON v.ver = s.ver JOIN ontology.value_fields f ON f.field = x.field "
                "JOIN ontology.value_kinds k ON k.kind = x.kind"):
            held.setdefault((handle, path), set()).update(json.loads(marks or "[]"))
        checked = 0
        for name, v in bv.VIEWS.items():
            money = [col.name for col in v.cols if col.kind == "money"]
            if v.fill is not None or not money:
                continue
            sel = ", ".join(f't."{m}"' for m in money)
            for row in c.execute(
                    f"SELECT t.handle, k.marks, l.cites, {sel} FROM biz.{name} t JOIN "
                    "biz.col_classes k ON k.id = t.col_class JOIN biz.lineage l ON "
                    "l.view = %s AND l.handle = t.handle", (name,)):
                handle, marks, cites = row[:3]
                for col, value in zip(money, row[3:]):
                    if value is None or col not in cites:
                        continue
                    need = held.get(tuple(cites[col]), set())
                    if not need:
                        continue
                    checked += 1
                    have = set(json.loads(marks.get(col, "[]")))
                    self.assertLessEqual(need, have, (name, handle, col))
        self.assertGreater(checked, 3)

    def test_each_views_grain_is_measured_exactly_and_described(self):
        """After a build every record view's grain is measured beside its columns: the
        reading is the exact count over the table (a key part missing, a key two rows hold),
        a grain that does not hold is said, never a failed measure; describe shows it."""
        import psycopg
        from collections import Counter
        from operating import ontology_tools_sql as sql
        from operating.pg import column_health as ch
        names = [n for n, v in bv.VIEWS.items() if v.fill is None]
        with psycopg.connect(self.dsn, autocommit=True) as c:
            with self.assertLogs("operating.pg.column_health", level="WARNING") as said:
                ch.measure(c, "biz", names, [], grains={n: bv.VIEWS[n].grain for n in names})
            self.assertTrue(any("customers: grain" in m for m in said.output), said.output)
            readings = {r["view"]: r for r in ch.read(c, "biz") if r["kind"] == "grain"}
            self.assertEqual(set(readings), set(names))
            broken = []
            for n in names:
                grain = bv.VIEWS[n].grain
                keys = [k for k in c.execute(
                    "SELECT " + ", ".join(f'"{g}"' for g in grain) + f" FROM biz.{n}")]
                # a declared nullable part's NULL is a value of the key, never a missing part
                nullable = contract.grain_nullable(n, grain)
                whole = Counter(k for k in keys if all(
                    v is not None for g, v in zip(grain, k) if g not in nullable))
                dup = {k: m for k, m in whole.items() if m > 1}
                want = {"rows": len(keys), "null_key_rows": len(keys) - sum(whole.values()),
                        "keys": len(whole), "duplicate_keys": len(dup),
                        "duplicate_rows": sum(dup.values())}
                if n in contract.SOURCE_DUPLICATES:
                    want["source_duplicates"] = contract.SOURCE_DUPLICATES[n]
                r = readings[n]
                self.assertEqual(r["column"], contract.grain_column(grain), n)
                self.assertEqual(r["top_values"], want, n)
                if want["null_key_rows"] or want["duplicate_rows"]:
                    broken.append(n)
            # the fixture's two Lead Co accounts (a lead-tier link: no merge) share a code
            self.assertIn("customers", broken)
            self.assertIn("lineage", bv.dictionary()["customers"])
            got = sql.SqlTool._health(c, "customers")["columns"]
        grain_rows = [x for x in got if "grain" in x]
        self.assertEqual(len(grain_rows), 1)
        self.assertEqual(grain_rows[0]["grain"], ["customer_code"])
        self.assertFalse(grain_rows[0]["holds"])
        self.assertGreater(grain_rows[0]["rows_sharing_a_key"], 0)

    def test_an_unreadable_grain_leaves_the_columns_measured(self):
        import psycopg
        from operating.pg import column_health as ch
        with psycopg.connect(self.dsn, autocommit=True) as c:
            with self.assertLogs("operating.pg.column_health", level="WARNING"):
                got = ch.measure(c, "biz", ["suppliers"], [], grains={"suppliers": ("gone",)})
            rows = ch.read(c, "biz", "suppliers")
        self.assertGreater(got["suppliers"], 0)
        # one row per column; the readings beside them (e.g. "(copies) name") are named apart
        self.assertEqual(len([r for r in rows if not r["column"].startswith("(")]),
                         got["suppliers"])
        self.assertFalse([r for r in rows if r["kind"] == "grain"])


if __name__ == "__main__":
    unittest.main()
