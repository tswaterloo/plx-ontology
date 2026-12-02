"""Draft quotes (``operating.quote_draft``, ``quote_evidence.gather``, ``quote_finish``): what a
person sees and can do with a draft, on SYNTHETIC records shaped as the views state them.

Evidence label: ``isolated-fixture``.
"""
from __future__ import annotations

import copy
import unittest
from decimal import Decimal

from operating import quote_draft as qd
from operating import quote_evidence as qe
from operating import quote_finish as qf

TODAY = "2026-06-15"


def _bom_line(code, qty, price, source="portal.fm_packaging", name=None):
    return {"line_handle": f"h:line:{code}", "qty_per_unit": str(qty),
            "order_price": None if price is None else str(price), "item_code": code,
            "name": name or code, "item_source": source, "item_handle": f"h:item:{code}",
            "role": qe.COMPONENT_ROLE.get(source, "other"), "line_withheld": []}


def _po(code, po, date, qty, unit, total, supplier="Acme Plastics", cur="CAD"):
    return {"item_code": code, "po_number": po, "order_date": date, "supplier": supplier,
            "ordered_quantity": qty, "unit_price": unit, "unit_price_currency": cur,
            "line_total": total, "line_total_currency": cur, "handle": f"h:po:{po}:{code}"}


def found(**over):
    fm = {"fm_code": "FM-ZZ-1G", "name": "Zed Wash Gallons", "erp_code": "ZZ-100",
          "standard_cost": "5.00", "units_per_box": "4", "bulk_id": "77", "handle": "h:fm:1G"}
    variant = {"fm_code": "FM-ZZ-500", "name": "Zed Wash 500 mL", "erp_code": "ZZ-100-500",
               "standard_cost": "1.40", "units_per_box": "12", "bulk_id": "77",
               "handle": "h:fm:500"}
    got = {
        "customer": {"name": "Harbor Naturals", "customer_code": "HARB01",
                     "codes": "sage:HARB01, bc:HARB01", "currency": "USD", "email": None,
                     "contact_person": "Dana Reyes", "handle": "h:cust"},
        "product": {"item_code": "FM-ZZ-1G", "sage_item": "ZZ-100", "name": "Zed Wash Gallons",
                    "handle": "h:prod", "uom": "cse"},
        "fm": fm, "fm_all": [{"fm_code": "FM-ZZ-1G"}],
        "boms": {"FM-ZZ-1G": {"order": {"order_number": "MO-1", "status": "Realized",
                                         "realized_date": "2026-05-01", "handle": "h:mo1"},
                              "lines": [_bom_line("BLK-1", "4.0", None,
                                                  "portal.fm_bulk_product"),
                                        _bom_line("PK-JUG", 1, "0.80"),
                                        _bom_line("PK-CAP", 1, "0.05"),
                                        _bom_line("PK-BOX", "0.25", "1.20")]},
                 "FM-ZZ-500": {"order": {"order_number": "MO-2", "status": "Realized",
                                          "realized_date": "2026-04-01", "handle": "h:mo2"},
                               "lines": [_bom_line("BLK-1", "0.5", None,
                                                   "portal.fm_bulk_product"),
                                         _bom_line("PK-BTL", 1, "0.30"),
                                         _bom_line("PK-PMP", 1, "0.25"),
                                         _bom_line("PK-BOX12", "0.0833333333", "1.00")]}},
        "variants": [fm, variant],
        "variant_units": {"ZZ-100-500": [{"unit": "EA", "conversion": "1"},
                                         {"unit": "CSE", "conversion": "12"}]},
        "variant_selling": {"ZZ-100-500": "CSE"},
        "po_lines": [_po("PK-BOX", "PO-9", "2026-06-01", 1000, "1.32", "1320"),
                     _po("PK-BOX", "PO-5", "2026-03-01", 1000, "1.10", "1100"),
                     _po("PK-BOX", "PO-4", "2026-02-01", 3000, "1.16", "3480"),
                     # a unit price that is the line's total (the per-unit comes from it)
                     _po("PK-JUG", "PO-7", "2026-04-20", 100, "80", "80", "Jugco")],
        "units": [{"unit": "EA", "conversion": "0.25"}, {"unit": "CSE", "conversion": "1"}],
        "invoice_lines": [{"invoice_number": "IN-2", "invoice_date": "2026-06-01",
                           "quantity": "10", "quantity_unit": "CSE", "cost": "0",
                           "cost_currency": "CAD", "handle": "h:inv2"},
                          {"invoice_number": "IN-1", "invoice_date": "2026-05-20",
                           "quantity": "10", "quantity_unit": "CSE", "cost": "210.00",
                           "cost_currency": "CAD", "handle": "h:inv1"}],
        "customer_lines": [{"invoice_number": "IN-1", "invoice_date": "2026-05-20",
                            "quantity": "10", "quantity_unit": "CSE", "unit_price": "19.00",
                            "unit_price_currency": "USD", "handle": "h:inv1"}],
        "rates": [{"basis": "bc_rate_table", "amount": "1", "relational": "1.4",
                   "as_of": "2026-06-10", "handle": "h:fx", "label": "BC rate table"},
                  {"basis": "sage_posted", "rate": "1.25", "as_of": "2026-06-14",
                   "handle": "h:fx2", "label": "Sage posted rate"}],
    }
    got.update(over)
    return got


def draft(**over):
    return qd.build({"customer": "HARB01", "product": "ZZ-100", "quantity": 100,
                     "options": ["ZZ-100-500"]}, found(**over), today=TODAY, owner="ana")


class BuildAndFigures(unittest.TestCase):
    def test_a_zero_margin_target_prices_at_cost_not_at_the_default(self):
        d = draft()
        d["target_margin_pct"] = "0"
        t = qd.figures(d)["options"][0]["tiers"][0]
        # 0% over 20.00 CAD is 20.00 CAD = 14.29 USD at 1.4, never the 30% default's 20.41
        self.assertEqual(t["price"], "14.29")
        self.assertEqual(t["price_basis"], "0% target margin")

    def test_option_cost_price_and_margin_in_cad_and_usd_at_a_stated_rate(self):
        d = draft()
        figs = qd.figures(d)
        a = figs["options"][0]
        # fill = standard 5.00 - packaging at the order's prices (0.80 + 0.05 + 0.30) = 3.85;
        # each = 3.85 + 1.15 = 5.00; a CSE is 4 EA by Sage's units -> 20.00 CAD
        self.assertEqual(a["unit_cost_cad"], "20.0000")
        t = a["tiers"][0]
        # 30% (the Portal default) over 20.00 CAD = 28.5714 CAD = 20.41 USD at 1.4
        self.assertEqual((t["price"], t["price_basis"]), ("20.41", "30% target margin"))
        self.assertEqual((t["revenue_cad"], t["cost_cad"], t["margin_cad"], t["margin_pct"]),
                         ("2857.40", "2000.00", "857.40", "30.0"))
        self.assertEqual((t["revenue_usd"], t["margin_usd"]), ("2041.00", "612.43"))
        sage = t["at_other_rates"][0]
        self.assertEqual((sage["rate"], sage["margin_cad"], sage["margin_pct"]),
                         ("1.2500", "551.25", "21.6"))
        self.assertEqual(d["fx"]["rate"], "1.4000")
        self.assertEqual(d["fx"]["age_days"], 5)
        # the customer's last price 19.00 USD: revenue 2660.00 CAD, margin 660.00
        self.assertEqual(a["at_last_price"]["margin_cad"], "660.00")
        self.assertTrue(any("Sage booked 21.0000" in x for x in d["assumptions"]))

    def test_a_variant_of_the_same_bulk_is_costed_by_its_kg_and_compared(self):
        d = draft()
        b = qd.figures(d)["options"][1]
        # fill per kg = 3.85 / 4.0 = 0.9625; 0.5 kg -> 0.48125; packaging 0.30 + 0.25 +
        # 1.00/12; x 12 per CSE
        expect = (Decimal("0.9625") * Decimal("0.5") + Decimal("0.30") + Decimal("0.25")
                  + Decimal("0.0833333333")) * 12
        self.assertEqual(b["unit_cost_cad"], str(expect.quantize(Decimal("0.0001"))))
        # compared per kg of product, never per case of different sizes: A packs 16 kg in a
        # case for 20.00 (1.25 per kg); B packs 6 kg for 13.375 (2.2292 per kg)
        self.assertEqual((qd.figures(d)["options"][0]["cost_cad_per_kg"], b["cost_cad_per_kg"]),
                         ("1.2500", "2.2292"))
        rec = qd.figures(d)["recommendation"]
        self.assertEqual(rec["option"], "A")
        self.assertIn("per kg of product", rec["why"][0])
        # the same amount of product as 100 cases of A: 100 x 16 / 6 = 266.7 -> 267 cases of B
        self.assertEqual((b["tiers"][0]["units"], b["tiers"][0]["equal_bulk_of"]),
                         ("267", "100 CSE"))
        self.assertIsNone(b.get("at_last_price"))   # the customer's last price is A's item

    def test_an_unknown_cost_leaves_no_cost_no_price_and_no_margin(self):
        # a packaging price withheld from the reader (NULL) and no PO: never read as 0
        boms = copy.deepcopy(found()["boms"])
        boms["FM-ZZ-500"]["lines"][2]["order_price"] = None      # the pump, in B only
        d = draft(boms=boms)
        b = qd.figures(d)["options"][1]
        self.assertIsNone(b["unit_cost_cad"])
        self.assertEqual((b["tiers"][0]["status"], b["tiers"][0].get("price")),
                         ("cost unknown", None))
        self.assertTrue(any("PK-PMP" in g for g in b["gaps"]))
        rec = qd.figures(d)["recommendation"]
        self.assertEqual(rec["option"], "A")
        self.assertTrue(any("not compared" in w for w in rec["why"]))
        d = qd.apply(d, [{"op": "select_option", "option": "B"}], today=TODAY, by="ana")[0]
        with self.assertRaises(qd.QuoteRefused) as no:
            qf.document_content(d, qd.figures(d), today=TODAY)
        self.assertEqual(no.exception.code, "not_priced")
        # a component of the product as last made with no price: its fill can't be stated
        # either, so no option has a cost and none is recommended
        boms = copy.deepcopy(found()["boms"])
        boms["FM-ZZ-1G"]["lines"][2]["order_price"] = None
        figs = qd.figures(draft(boms=boms))
        self.assertEqual([o["unit_cost_cad"] for o in figs["options"]], [None, None])
        self.assertIsNone(figs["recommendation"]["option"])

    def test_a_zero_booked_cost_is_not_a_cost_and_no_standard_means_no_fill(self):
        fm = dict(found()["fm"], standard_cost=None)
        lines = [dict(x, cost="0") for x in found()["invoice_lines"]]
        d = draft(fm=fm, variants=[fm], invoice_lines=lines)
        a = qd.figures(d)["options"][0]
        self.assertIsNone(a["unit_cost_cad"])
        self.assertTrue(any("fill cost unknown" in g for g in a["gaps"]))
        # with a booked cost and no standard, the booked cost per each is the fill basis
        d2 = draft(fm=fm, variants=[fm])
        self.assertEqual(qd.figures(d2)["options"][0]["unit_cost_cad"], "21.0000")

    def test_newer_po_prices_are_shown_not_swapped_in(self):
        d = draft()
        box = next(ln for ln in d["options"][0]["lines"] if ln["item_code"] == "PK-BOX")
        self.assertEqual((box["unit_price"], box["basis"]["basis"]), ("1.2000", "filemaker_order"))
        self.assertEqual((box["newest_po"]["ref"], box["newest_po"]["vs_order_pct"]),
                         ("PO-9", "10.0"))
        moves = qd.figures(d)["recommendation"]
        self.assertEqual(moves["option"], "A")
        self.assertEqual(len(moves["price_moves"]), 1)
        a_moves = qd.price_moves(d, "A")
        self.assertEqual(len(a_moves), 1)          # PO-7 for the jug predates the order
        self.assertIn("PO-9", a_moves[0])
        jug = next(ln for ln in d["options"][0]["lines"] if ln["item_code"] == "PK-JUG")
        self.assertEqual(jug["newest_po"]["price"], "0.8000")   # 80 total / 100, not 80

    def test_filemakers_newest_order_price_is_used_and_a_po_price_never_silently(self):
        boms = copy.deepcopy(found()["boms"])
        # the box priced on a newer order of another product; the jug on no order at all
        boms["FM-ZZ-1G"]["lines"][3]["current"] = {"price": "1.28", "order": "MO-9",
                                                   "date": "2026-06-10", "line_handle": "h:l9"}
        boms["FM-ZZ-1G"]["lines"][1]["order_price"] = None
        d = draft(boms=boms)
        lines = {ln["item_code"]: ln for ln in d["options"][0]["lines"]}
        self.assertEqual((lines["PK-BOX"]["unit_price"], lines["PK-BOX"]["sources"][0]["ref"]),
                         ("1.2800", "MO-9"))
        self.assertIn("order MO-9 (2026-06-10)", lines["PK-BOX"]["price_label"])
        # the jug's PO-7 states a price per ordered unit: shown, not used
        self.assertIsNone(lines["PK-JUG"]["cost_cad_per_each"])
        self.assertIn("PO-7", lines["PK-JUG"]["gap"])
        self.assertIsNone(qd.figures(d)["options"][0]["unit_cost_cad"])
        # the person chooses the PO: then it is used and said
        new, _ = qd.apply(d, [{"op": "reprice_component", "component": "PK-JUG",
                               "basis": "po", "po": "PO-7"}], today=TODAY, by="ana",
                          lookup=lambda w, a: found()["po_lines"])
        jug = next(ln for ln in new["options"][0]["lines"] if ln["item_code"] == "PK-JUG")
        self.assertEqual(jug["unit_price"], "0.8000")
        self.assertIn("taken as per each", jug["price_label"])

    def test_a_zero_on_the_products_own_order_is_used_as_0_and_said(self):
        boms = copy.deepcopy(found()["boms"])
        boms["FM-ZZ-1G"]["lines"][2]["order_price"] = "0"          # the cap
        boms["FM-ZZ-1G"]["lines"][2]["current"] = {"price": "0.07", "order": "MO-8",
                                                   "date": "2026-06-01", "line_handle": "h"}
        d = draft(boms=boms)
        cap = next(ln for ln in d["options"][0]["lines"] if ln["item_code"] == "PK-CAP")
        self.assertEqual(cap["cost_cad_per_each"], "0.000000")
        self.assertIn("customer supplies it", cap["zero_price"])
        self.assertIn("MO-8", cap["zero_price"])
        figs = qd.figures(d)
        self.assertTrue(any("PK-CAP" in w and "confirm" in w
                            for w in figs["recommendation"]["why"]))

    def test_eaches_per_case_from_sage_units_as_entered_and_filemaker_box(self):
        units = [{"unit": "EA", "conversion": "0.166660"}, {"unit": "CSE", "conversion": "1"}]
        self.assertEqual(qd.each_per_unit(units, "CSE", "6")[0], Decimal(6))
        # a box that does not give Sage's figure: Sage's own ratio, never the box
        self.assertEqual(qd.each_per_unit(units, "CSE", "4")[0].quantize(Decimal("0.0001")),
                         Decimal("6.0002"))
        self.assertEqual(qd.each_per_unit([{"unit": "CSE", "conversion": "1"}], "CSE", "12"),
                         (Decimal(12), "Sage states no CSE to EA conversion for this item; "
                                       "FileMaker's units per box: 12"))
        self.assertIsNone(qd.each_per_unit([], "CSE")[0])

    def test_ambiguous_customer_or_product_is_asked_never_picked(self):
        rows = {"customers": [{"name": "Harbor A", "customer_code": "H1"},
                              {"name": "Harbor B", "customer_code": "H2"}]}

        def q(sql, params):
            return rows["customers"] if "FROM customers" in sql else []
        got = qe.gather(q, {"customer": "Harbor", "product": "x"}, today=TODAY)
        self.assertEqual((got["ask"], len(got["candidates"])), ("customer", 2))


class Changes(unittest.TestCase):
    def lookup(self, what, args):
        if what == "po_lines":
            return [p for p in found()["po_lines"] if p["item_code"] in args["item_codes"]]
        if what == "cost_source":
            return {"view": "supplier_invoices", "amount": "280.00", "currency": "CAD",
                    "label": "FRT-1 Fast Freight 2026-05-02", "handle": args["handle"]} \
                if args["handle"] == "h:frt" else None
        if what == "rates":
            return found()["rates"]
        raise AssertionError(what)

    def test_reprice_from_a_period_says_what_moved_and_the_margin_before_and_after(self):
        d = draft()
        new, change = qd.apply(d, [{"op": "reprice_component", "component": "PK-BOX",
                                    "option": "A", "basis": "period", "from": "2026-01-01",
                                    "to": "2026-03-31"}], today=TODAY, by="ana",
                               lookup=self.lookup)
        box = next(ln for ln in new["options"][0]["lines"] if ln["item_code"] == "PK-BOX")
        # (1000 x 1.10 + 3000 x 1.16) / 4000 = 1.145
        self.assertEqual(box["unit_price"], "1.1450")
        self.assertEqual([s["ref"] for s in box["sources"]], ["PO-5", "PO-4"])
        moved = {m["what"]: (m["before"], m["after"]) for m in change["moved"]}
        self.assertEqual(moved["option A cost CAD per CSE"], ("20.0000", "19.9450"))
        self.assertEqual(change["before"]["option"], "A")
        self.assertNotEqual(change["before"]["margin_cad"], None)
        self.assertEqual(new["version"], 2)
        self.assertEqual(len(new["history"]), 1)
        self.assertEqual(d["version"], 1)            # the draft given is not changed

    def test_freight_from_a_record_is_spread_over_each_tier(self):
        d = draft()
        new, _ = qd.apply(d, [{"op": "set_tiers", "quantities": [100, 400]},
                              {"op": "add_cost", "label": "Freight", "source": "h:frt"}],
                          today=TODAY, by="ana", lookup=self.lookup)
        tiers = qd.figures(new)["options"][0]["tiers"]
        self.assertEqual([t["unit_cost_cad"] for t in tiers], ["22.8000", "20.7000"])
        self.assertTrue(any("FRT-1" in a for a in new["assumptions"]))
        with self.assertRaises(qd.QuoteRefused) as bad:
            qd.apply(d, [{"op": "add_cost", "label": "Freight", "source": "h:nope"}],
                     today=TODAY, by="ana", lookup=self.lookup)
        self.assertEqual(bad.exception.code, "no_source")

    def test_an_unknown_change_refuses_the_whole_set(self):
        d = draft()
        for ops in ([{"op": "select_option", "option": "B"}, {"op": "make_it_cheaper"}],
                    [{"op": "set_margin", "pct": 100}], [{"op": "drop_option", "option": "Q"}],
                    "select B", []):
            with self.assertRaises(qd.QuoteRefused):
                qd.apply(d, ops, today=TODAY, by="ana", lookup=self.lookup)
        self.assertEqual(d["selected"], "A")

    def test_select_drop_price_and_rate_changes(self):
        d = draft()
        new, change = qd.apply(d, [{"op": "drop_option", "option": "A"},
                                   {"op": "set_price", "price": "15.00"},
                                   {"op": "set_fx", "basis": "person", "rate": "1.35"}],
                               today=TODAY, by="ana", lookup=self.lookup)
        self.assertEqual((new["selected"], [o["id"] for o in new["options"]]), ("B", ["B"]))
        t = qd.figures(new)["options"][0]["tiers"][0]
        self.assertEqual((t["price"], t["price_basis"]), ("15.00", "your price"))
        self.assertEqual(new["fx"]["basis"], "person")
        self.assertIn("1.4000", [r["rate"] for r in new["fx_other"]])
        self.assertTrue(change["after"]["making_money"])


class Finish(unittest.TestCase):
    def test_customer_document_shows_prices_in_the_plx_layout_never_costs(self):
        d = draft()
        figs = qd.figures(d)
        tpl = qf.template()
        self.assertEqual(tpl["template_id"], "plx_customer_quote")
        doc = qf.document_content(d, figs, today=TODAY, tpl=tpl)
        text = doc["content"]
        self.assertTrue(text.startswith("# PLX QUOTE - Harbor Naturals"))
        self.assertIn("US$20.41", text)
        self.assertEqual(doc["valid_until"], "2026-07-15")
        for leak in ("20.0000", "margin", "cost", "1.4000", "PO-9"):
            self.assertNotIn(leak, text.lower() if leak.islower() else text)
        mail = qf.email(d, figs, doc, sender="Ana", to=["buyer@example.com"], tpl=tpl)
        self.assertIn(doc["quote_number"], mail["subject"])
        self.assertTrue(mail["body"].startswith("Hi Dana,"))
        sage = qf.sage_entry(d, figs, doc)
        self.assertEqual(sage["lines"], [{"item_number": "ZZ-100", "quantity": "100",
                                          "unit": "CSE", "unit_price": "20.41"}])

    def test_bc_quote_only_for_exactly_one_bc_customer_and_item(self):
        d = draft()
        figs = qd.figures(d)
        doc = qf.document_content(d, figs, today=TODAY)
        one = {"customers": [{"number": "HARB01", "company_id": "c1", "handle": "h:bcc"}],
               "items": [{"number": "FM-ZZ-1G", "company_id": "c1", "handle": "h:bci"}]}
        got = qf.bc_change(d, figs, doc, one, today=TODAY)
        req = got["request"]
        self.assertEqual((req["operation"], req["target"], req["change"]["customerNumber"]),
                         ("sales_quote_create", {"company_id": "c1"}, "HARB01"))
        self.assertEqual(req["change"]["lines"][0]["unitPrice"], "20.41")
        two = dict(one, customers=one["customers"] + [{"number": "C009", "company_id": "c1"}])
        self.assertIn("more than one", qf.bc_change(d, figs, doc, two, today=TODAY)["why"])
        # the same number in a second company that does not hold the item: the one that does
        elsewhere = dict(one, customers=one["customers"] + [{"number": "HARB01",
                                                             "company_id": "c2"}])
        got = qf.bc_change(d, figs, doc, elsewhere, today=TODAY)["request"]
        self.assertEqual(got["target"], {"company_id": "c1"})
        other_company = dict(one, items=[dict(one["items"][0], company_id="c2")])
        self.assertIn("no item record",
                      qf.bc_change(d, figs, doc, other_company, today=TODAY)["why"])
        self.assertIn("no customer record",
                      qf.bc_change(d, figs, doc, {"customers": [], "items": []},
                                   today=TODAY)["why"])


if __name__ == "__main__":
    unittest.main()
