"""Who does what where people meet it (``operator_api.who_tool``, ``needs_you``, the Needs-you
passes): ``plx.who`` reads the RACI rows with their people; a Needs-you item the model matched to
an activity shows R/A/C/I from the store, and an activity the matrix does not hold is refused,
never matched to another; the Team view and its edits are leadership-only and an edit is kept
under the signed-in person's own name, whatever the body says. Evidence: isolated-fixture."""
from __future__ import annotations

import dataclasses
import json
import unittest
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

from operating import alert_judge as aj
from operating import autopilot_decide as ad
from operating import autopilot_propose as pp
from operating import needs_judgement as nj
from operating import org_raci as o
from operator_api import needs_you, who_tool
from operator_api.tests.test_feedback import client_for
from operator_api.tests import test_notebook as tn

KEY = "raci-0000000001"


def matrix() -> o.Matrix:
    def cell(text, *people, unknown="", unsettled=False):
        return o.Cell(text, tuple(o.Holder(f"id-{n}", n, "model", "chart title") for n in people),
                      unknown, unsettled=unsettled)
    rows = [o.Row(KEY, 2, "Receiving", "New Receipt", "Record a receipt discrepancy", "Stated",
                  "V1 6:10", "", cells={"r": cell("IQC Technician", "Ada Fenwick"),
                                        "a": cell("QC Technician", "Bo Lindqvist"),
                                        "c": cell(""), "i": cell("Purchasing", "Cy Moreau")}),
            o.Row("raci-0000000002", 3, "Batching", "Batch", "Cancel a batch", "Open", "", "",
                  cells={"r": cell("Production Manager", unknown="the row is Open in the matrix",
                                   unsettled=True),
                         "a": cell("?", unknown="the matrix marks it with ?", unsettled=True),
                         "c": cell(""), "i": cell("")})]
    return o.Matrix(1, "matrix.csv", "2026-12-15", "2026-12-15T12:00:00", "Tester", rows,
                    ordinal=1)


class WhoReads(unittest.TestCase):
    def test_plx_who_reads_matching_activities_with_people_and_status(self):
        backend = SimpleNamespace()
        with mock.patch.object(who_tool, "matrix", lambda b: (matrix(), "")), \
                mock.patch("operator_api.notebook.readable", lambda *a, **k: []):
            got = who_tool.read(backend, tn.reader("staff:ana"), {"query": "discrepancy"})
            batching = who_tool.read(backend, tn.reader("staff:ana"), {"area": "batching"})
        self.assertEqual([i["key"] for i in got["items"]], [KEY])
        self.assertEqual(got["items"][0]["line"],
                         "R: IQC Technician (Ada Fenwick); A: QC Technician (Bo Lindqvist); "
                         "I: Purchasing (Cy Moreau); per the company's RACI matrix, Stated")
        self.assertEqual(got["matrix"]["meaning"]["A"], o.MEANING["a"])
        line = batching["items"][0]["line"]
        self.assertIn("R: Production Manager (unknown: the row is Open in the matrix)", line)
        self.assertIn("A: ? (unknown: the matrix marks it with ?)", line)

    def test_a_needs_item_shows_the_matched_activity_from_the_store(self):
        need = nj.Need(key="event:e1", source="message", title="Short shipment", why=("x",),
                       when="today", activity=KEY)
        item = needs_you._item(need, 1, raci=matrix())
        self.assertEqual(item.who.status, "Stated")
        self.assertEqual([(r.letter, r.people) for r in item.who.roles],
                         [("R", ["Ada Fenwick"]), ("A", ["Bo Lindqvist"]), ("I", ["Cy Moreau"])])
        self.assertIn("per the company's RACI matrix, Stated", item.who.line)
        self.assertIsNone(needs_you._item(dataclasses.replace(need, activity=""), 1, raci=matrix()).who)

    def test_the_passes_keep_a_known_activity_and_refuse_an_unknown_one(self):
        m = matrix()
        cand = pp.Candidate({"event_id": "e1"}, "owner-1", [])
        keyed = {"E1": (cand, "[E1] The pallet came in 3 cases short"),
                 "E2": (cand, "[E2] The pallet came in 3 cases short")}
        reply = {"decisions": [
            {"event": "E1", "work": True, "why": "short", "kind": "receipt", "title": "Short",
             "when": "today", "activity": f"[{KEY}]", "evidence": ["3 cases short"]},
            {"event": "E2", "work": True, "why": "short", "kind": "receipt", "title": "Short",
             "when": "today", "activity": "raci-made-up", "evidence": ["3 cases short"]}]}
        said: Counter = Counter()
        got = ad.parse(json.dumps(reply), keyed, Counter(), registry={}, known={},
                       reported=said, matrix=m)
        self.assertEqual(got["E1"].activity, KEY)
        self.assertEqual(got["E1"].as_json()["activity"], KEY)
        self.assertEqual(got["E2"].activity, "")
        self.assertTrue(got["E2"].work)                       # the work stands
        self.assertEqual(said["activity_unknown"], 1)
        # the alert judge: an alert names an activity the matrix holds; an unknown one is left
        # off (counted) and the alert stands for whom it concerns
        item = aj.Item("C1", "k", "[C1] Receipt R-1 qty 7 -> 4", [], None,
                       {"ana@example.test": ["named by it"]})
        ppl = {"ana@example.test": aj.Person("ana@example.test", "id-ana", "Ana", pid="P1")}
        got = aj.parse(json.dumps({"decisions": [
            {"id": "C1", "decision": "alert", "people": ["P1"], "why": "short",
             "title": "Short", "activity": KEY}]}), [item], ppl, {}, m)
        self.assertEqual([d.activity for d in got.decisions], [KEY])
        got = aj.parse(json.dumps({"decisions": [
            {"id": "C1", "decision": "alert", "people": ["P1"], "why": "short again",
             "activity": "raci-made-up"}]}), [item], ppl, {}, m)
        self.assertEqual([d.activity for d in got.decisions], [""])
        self.assertEqual(got.activity_unknown, 1)
        self.assertIn(o.ACTIVITY_REPLY, ad.SYSTEM)
        self.assertIn(o.ACTIVITY_REPLY, aj.SYSTEM)


class TeamRoutes(unittest.TestCase):
    def test_the_named_editors_and_full_readers_may_edit(self):
        from operator_api import team_access as ta
        session = SimpleNamespace(view_as=False, identities={"luis@example.test"},
                                  employee=None)
        luis = SimpleNamespace(session=session, email=None)
        backend = SimpleNamespace(_is_owner=lambda r: False)
        with mock.patch("operator_api.feedback.has_full_read_access", lambda s: False):
            self.assertTrue(ta.may_edit_raci(backend, luis,
                                             {ta.RACI_EDITORS_ENV: "LUIS@example.test"}))
            self.assertFalse(ta.may_edit_raci(backend, luis, {}))
            self.assertFalse(ta.may_edit_raci(            # viewing as someone: never edits
                backend, SimpleNamespace(session=SimpleNamespace(view_as=True), email=None),
                {ta.RACI_EDITORS_ENV: "luis@example.test"}))
        with mock.patch("operator_api.feedback.has_full_read_access", lambda s: True):
            self.assertTrue(ta.may_edit_raci(backend, luis, {}))


    def setUp(self):
        tn.Notebook.setUp(self)

    def test_only_editors_edit_and_an_edit_is_kept_under_the_signed_in_person(self):
        client = client_for(self.backend, "staff:zed")
        with mock.patch("operator_api.team_access.is_leader", lambda b, r: False), \
                mock.patch("operator_api.team_access.may_edit_raci", lambda b, r: False):
            self.assertEqual(client.get("/api/team/who-does-what").status_code, 403)
            self.assertEqual(client.post("/api/team/who-does-what/edits",
                                         json={"source": "x", "row_key": KEY, "field": "r",
                                               "value": "y"}).status_code, 403)
        kept = []

        @contextmanager
        def conn(backend):
            yield SimpleNamespace(commit=lambda: None)

        def edit(c, **kw):
            kept.append(kw)
            return {"ok": True, "edit": 7}
        # a Team reader who is not an editor reads the matrix and may not edit it
        with mock.patch("operator_api.team_access.is_leader", lambda b, r: True), \
                mock.patch("operator_api.team_access.may_edit_raci", lambda b, r: False), \
                mock.patch.object(who_tool, "matrix", lambda b: (matrix(), "")):
            self.assertFalse(client.get("/api/team/who-does-what").json()["can_edit"])
            self.assertEqual(client.post("/api/team/who-does-what/edits",
                                         json={"source": "x", "row_key": KEY, "field": "r",
                                               "value": "y"}).status_code, 403)
        # an editor (a full reader, or named in PLX_RACI_EDITORS) who leads no team
        with mock.patch("operator_api.team_access.is_leader", lambda b, r: False), \
                mock.patch("operator_api.team_access.may_edit_raci", lambda b, r: True), \
                mock.patch.object(who_tool, "connection", conn), \
                mock.patch.object(o, "edit", edit), \
                mock.patch.object(who_tool, "matrix", lambda b: (matrix(), "")):
            view = client.get("/api/team/who-does-what").json()
            forged = client.post("/api/team/who-does-what/edits",
                                 json={"source": "Luis", "row_key": KEY, "field": "r",
                                       "value": "Dock Clerk", "author": "someone-else"})
            done = client.post("/api/team/who-does-what/edits",
                               json={"source": "Luis, call", "row_key": KEY, "field": "r",
                                     "value": "Dock Clerk"})
        self.assertEqual(view["state"], "ready")
        self.assertTrue(view["can_edit"])
        self.assertEqual([a["area"] for a in view["areas"]], ["Receiving", "Batching"])
        self.assertEqual(view["questions"][0]["action"], "Cancel a batch")
        self.assertEqual(forged.status_code, 422)           # no author in a body
        self.assertEqual(done.json(), {"ok": True, "edit": 7})
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["author"], tn.key_of("staff:zed"))
        self.assertEqual(kept[0]["source"], "Luis, call")


if __name__ == "__main__":
    unittest.main()
