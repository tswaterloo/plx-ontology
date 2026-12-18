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
        # leadership and the matrix's editors read the whole matrix
        with mock.patch.object(who_tool, "matrix", lambda b: (matrix(), "")), \
                mock.patch.object(who_tool, "whole", lambda b, r: True), \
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

    def test_a_staff_reader_reads_the_staff_summary_as_on_the_team_page(self):
        """Owner 12-17: plx.who follows the Team page's rule (``who_tool.whole``): a staff reader
        reads the summary (``who_tool.summary``, the one definition): who does it, who decides,
        its status; never C or I, sources, notes, the matcher's reasons or anyone's status, and
        a word only a left-out cell holds finds nothing."""
        backend = SimpleNamespace()
        with mock.patch.object(who_tool, "matrix", lambda b: (matrix(), "")), \
                mock.patch("operator_api.team_access.is_leader", lambda b, r: False), \
                mock.patch("operator_api.team_access.may_edit_raci", lambda b, r: False), \
                mock.patch("operator_api.notebook.readable", lambda *a, **k: []):
            got = who_tool.read(backend, tn.reader("staff:ana"), {"query": "discrepancy"})
            batching = who_tool.read(backend, tn.reader("staff:ana"), {"area": "batching"})
            told = who_tool.read(backend, tn.reader("staff:ana"), {"query": "Moreau"})
            source = who_tool.read(backend, tn.reader("staff:ana"), {"query": "6:10"})
        self.assertEqual(got["level"], "summary")
        (item,) = got["items"]
        self.assertEqual((item["key"], item["status"]), (KEY, "Stated"))
        self.assertEqual([h["name"] for h in item["R"]["people"]], ["Ada Fenwick"])
        self.assertEqual([h["name"] for h in item["A"]["people"]], ["Bo Lindqvist"])
        said = json.dumps(got)
        for hidden in ("Cy Moreau", "Purchasing", "V1 6:10", "chart title", '"line"', '"C"',
                       '"I"', '"source"'):
            self.assertNotIn(hidden, said, hidden)
        self.assertEqual(set(got["matrix"]["meaning"]), {"R", "A"})
        # the matrix's own open or ? is said; the matcher's reasons never are
        row = batching["items"][0]
        self.assertEqual(row["R"]["unknown"], "the row is Open in the matrix")
        self.assertTrue(row["R"]["unsettled"])
        # a word only a left-out cell or the source holds finds nothing
        self.assertEqual((told["items"], source["items"]), ([], []))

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
        # every staff member reads the summary (owner 12-17): who does and decides each
        # activity, by name, and its status; nothing more, and no edit
        with mock.patch("operator_api.team_access.is_leader", lambda b, r: False), \
                mock.patch("operator_api.team_access.may_edit_raci", lambda b, r: False), \
                mock.patch.object(who_tool, "matrix", lambda b: (matrix(), "")):
            staff = client.get("/api/team/who-does-what")
            self.assertEqual(client.post("/api/team/who-does-what/edits",
                                         json={"source": "x", "row_key": KEY, "field": "r",
                                               "value": "y"}).status_code, 403)
        self.assertEqual(staff.status_code, 200)
        brief = staff.json()
        self.assertEqual((brief["level"], brief["can_edit"]), ("summary", False))
        self.assertEqual([a["area"] for a in brief["areas"]], ["Receiving", "Batching"])
        self.assertEqual((brief["questions"], brief["edits"], brief["loaded_by"]), ([], 0, None))
        self.assertEqual(set(brief["meaning"]), {"R", "A"})
        for area in brief["areas"]:
            for row in area["rows"]:
                self.assertEqual((row["source"], row["notes"], row["edits"]), ("", "", []))
                self.assertEqual((row["C"]["text"], row["I"]["text"], row["C"]["people"]),
                                 ("", "", []))
                self.assertTrue(all(h["why"] == "" for c in ("R", "A")
                                    for h in row[c]["people"]))
                for c in ("R", "A"):   # the matching's reasoning is never said; the matrix's own open is
                    self.assertEqual(row[c]["unknown"] is not None, row[c]["unsettled"])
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
        self.assertEqual(view["level"], "full")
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


class WhoIsASource(unittest.TestCase):
    """12-16 Spark run: "who works in maintenance with Max?" was answered from plx.who and
    listed no source. Each activity a plx.who read returned is a source (at its place on the
    Team page), and a kept answer citing one is decided open, never left undecided."""

    def test_an_activity_read_is_listed_and_a_kept_answer_citing_it_stays_open(self):
        from operator_api import ask_evidence, who_tool
        from operator_api.backend_ask import AskMixin
        result = {"matrix": {"document": "RACI.xlsx", "as_of": "2026-12-15", "version": 4},
                  "items": [{"kind": "activity", "key": "maint-7", "area": "Maintenance",
                             "action": "Preventive maintenance", "version": 4,
                             "document": "RACI.xlsx", "as_of": "2026-12-15",
                             "line": "R: Julius Garello; A: Max Azeez; per RACI.xlsx, Stated"}]}
        events = [{"type": "tool_call", "name": "plx.who", "is_error": False,
                   "arguments": {"query": "maintenance"}, "result": result}]
        items = ask_evidence.evidence_items(events, answer_text="Julius works with Max.")
        got = [i for i in items if i["handle"].startswith(who_tool.HANDLE_SCHEME)]
        self.assertEqual(len(got), 1, items)
        self.assertEqual((got[0]["system"], got[0]["kind"], got[0]["open_url"]),
                         ("Workbench", ask_evidence.WHO_KIND, ask_evidence.WHO_PAGE))
        self.assertIn("Julius Garello", got[0]["excerpt"])
        reader = SimpleNamespace(key="staff:ana", session=SimpleNamespace())
        self.assertIsNone(AskMixin.ask_withheld(object(), reader, [got[0]["handle"]]))
