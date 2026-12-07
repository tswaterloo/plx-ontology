"""plx.sql {"describe": "<record type>"} is refused unread (contract census C9; isolated
fixture: an ephemeral Postgres store through the generic views' door, as
``test_generic_views``): a record type, even one whose records carry many long free-text
fields (a certificate's extracted text), is no view the model describes, so no sample row,
commonest value or count of its records reaches the model; the internal readers still read
its records through the door.
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from operating import ontology_tools as ot
from operating.tests import test_generic_views as gvt
from operating.tests import test_ontology_tools_table as tab
from tests import test_ontology_tools_evidence as ev

FREE = [f"text_{i:02d}" for i in range(30)]
DOMAIN = json.loads(json.dumps(gvt.DOMAIN))
DOMAIN["object_types"].append(ev._type(
    "CertificateOfAnalysis", [("lot", "text"), ("supplier", "text")]
    + [(name, "text") for name in FREE],
    [("gen.coa", "graph_mail")], display=["lot"]))
for _binding in DOMAIN["object_types"][-1]["bindings"]:
    _binding["relation"] = _binding["id"]
SCHEMA = ot.SchemaView.from_documents([DOMAIN])
SUPPLIERS = ("Croda", "DSM", "Azelis")
_BASE_BUILD = gvt.build


def build():
    s, ids = _BASE_BUILD()
    for n in range(60):
        gvt.obj(s, "CertificateOfAnalysis", "gen.coa", f"c{n}",
                {"lot": f"L{n:03d}", "supplier": SUPPLIERS[n % 3],
                 **{name: f"{name} of lot {n}: " + "assay within limits " * 30
                    for name in FREE}},
                audience="api:public.x", handle=f"api://gen.coa/c{n}@0000000000000001-1")
    s.conn.commit()
    return s, ids


class DescribeFits(gvt.Fixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.patches = [mock.patch.object(gvt, "build", build),
                       mock.patch.object(gvt, "SCHEMA", SCHEMA)]
        for patch in cls.patches:
            patch.start()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        for patch in cls.patches:
            patch.stop()

    def test_a_wide_type_is_refused_unread_for_every_reader(self):
        for actor in (tab.FULL, tab.NOBODY):
            for what in ("CertificateOfAnalysis", "MCTask"):
                out = self.call({"describe": what}, actor)
                self.assertEqual(out["error"]["code"], "unknown_view", (what, out))
                self.assertNotIn("assay within limits", json.dumps(out))
                self.assertNotIn("sample", out)
        # the door still holds the records for the internal readers, reader by reader
        sql = "SELECT count(*) FROM records WHERE type = 'CertificateOfAnalysis'"
        self.assertEqual(self.rows(sql, tab.FULL), [["60"]])
        self.assertEqual(self.rows(sql, tab.NOBODY), [["0"]])


if __name__ == "__main__":
    unittest.main()
