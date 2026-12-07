"""Step D boundary rules: commission columns are finance in every served raw relation, and
no served Portal Sage type holds a property the sender steps read by name. The five Sage
tables with a column named ``email`` (po_porl, po_rcpl, ic_warehouse, oe_via, po_via) are served
with that column under ``contact_email`` (business.json ``property_names``): the binding still
reads the raw ``email`` column, the property is not a party domain."""
from __future__ import annotations

import glob
import json
import re
import unittest

COMMISSION = re.compile(r"commsn|^comminst$|^ordqtycomm$|^salesper\d$|^salesplt\d$")
IDCARD = {("sage.oe_ordh1", "idcard")}


def _served():
    for path in sorted(glob.glob("ontology/schema/generated/portal_full_read_sage_*.json")
                       + glob.glob("ontology/schema/generated/portal_orders.json")):
        with open(path, encoding="utf-8") as f:
            for t in json.load(f)["object_types"]:
                yield t


class StepDMarkings(unittest.TestCase):
    def test_commission_columns_are_finance_everywhere(self):
        seen, bad = 0, []
        for t in _served():
            rel = t["bindings"][0]["relation"]
            whole = "finance" in (t.get("markings") or ())
            for p in t["properties"]:
                if COMMISSION.search(p["name"]) or (rel, p["name"]) in IDCARD:
                    seen += 1
                    if not whole and "finance" not in (p.get("markings") or ()):
                        bad.append(f"{rel}.{p['name']}")
        self.assertGreater(seen, 40)
        self.assertEqual(bad, [])

    def test_no_served_sage_type_is_a_sender_step_input(self):
        from ontology.mentions import properties_read_by_name as m
        from ontology.sender_corroboration import properties_read_by_name as s
        names = m() | s()
        self.assertIn("email", names)
        held = [f"{t['bindings'][0]['relation']}.{p['name']}" for t in _served()
                for p in t["properties"] if p["name"] in names]
        self.assertEqual(held, [])

    def test_the_five_email_tables_serve_the_column_as_contact_email(self):
        five = {"sage.po_porl", "sage.po_rcpl", "sage.ic_warehouse", "sage.oe_via",
                "sage.po_via"}
        found = {}
        for t in _served():
            rel = t["bindings"][0]["relation"]
            if rel in five:
                prop = next(p for p in t["properties"] if p["name"] == "contact_email")
                self.assertEqual([s["path"] for s in prop["sources"]], ["email"])
                self.assertNotIn("email", [p["name"] for p in t["properties"]])
                found[rel] = t
        self.assertEqual(set(found), five)

    def test_a_property_name_for_a_missing_column_fails_generation(self):
        from ontology.generator import overrides as ov
        bad = {"sources": {"portal_api": {"sage.x": {
            "decision": "type", "label": "x", "about": "x", "property_names": {"email": "Bad Name"}}}}}
        with self.assertRaises(Exception):
            ov._business(bad["sources"])


if __name__ == "__main__":
    unittest.main()
