"""The Ask's reads of where POs and production stand (``operator_api.record_state_tools``):
the lifecycle and production overview exactly as the PO and Schedule routes compute them for
the reader, in plx.sql's row shape with every step's source, paged to the end with nothing
lost, the reader's "mine" kept to their own mailboxes, a failed read said (never an empty
list), and the answer's cards made only from what its session read.

Evidence: isolated-fixture (the routes' stand-in report and the Schedule's mock overview)."""
from __future__ import annotations

from types import SimpleNamespace
import json
import unittest
from unittest import mock

from operator_api import record_state_tools as rst
from operator_api import schedule_routes as sr
from operator_api.errors import UserFacing
from operator_api.tests.test_po_lifecycle_routes import BC, PORTAL, Backend

SAGE = "api://sage.po_header/x@v1"   # the fixture's third PO: awaiting acknowledgement


def _reader(*boxes):
    return SimpleNamespace(key="r", session=SimpleNamespace(principals=list(boxes), identities=[],
                                                            subject_oid=None, view_as=True))


class PoLifecycle(unittest.TestCase):
    def test_one_po_by_any_systems_number_with_every_step_sourced(self):
        got = rst.po_lifecycle(Backend(), _reader("box-ross"), {"po": "5950"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["found"], 1)
        po = got["pos"][0]
        self.assertEqual((po["po_number"], po["handle"], po["mine"]), ("PO100873", PORTAL, True))
        shipped = next(s for s in po["steps"] if s["step"] == "shipped")
        self.assertEqual(shipped["state"], "found")
        self.assertTrue(shipped["sources"][0]["handle"].startswith("graph-mail://"))
        self.assertIn("1Z99", shipped["sources"][0]["quote"])
        self.assertTrue(po["updates"] and all(u["key"] for u in po["updates"]))
        self.assertEqual(po["updates"][0]["prepare_on"], po["open_url"])
        # plx.sql's shape: one row per PO, cited by its handle
        self.assertEqual(got["columns"][0], "po_number")
        self.assertEqual(got["rows"][0]["cite"], PORTAL)

    def test_a_number_no_visible_po_carries_says_so(self):
        got = rst.po_lifecycle(Backend(), _reader("box-ross"), {"po": "777777"})
        self.assertEqual((got["ok"], got["found"], got["pos"]), (True, 0, []))
        self.assertIn("No purchase order", got["note"])

    def test_mine_is_the_readers_own_mailboxes_only(self):
        mine = rst.po_lifecycle(Backend(), _reader("box-other"), {"scope": "mine"})
        self.assertEqual([p["handle"] for p in mine["pos"]], [BC])
        nobody = rst.po_lifecycle(Backend(), _reader("box-nobody"), {"scope": "mine"})
        self.assertEqual(nobody["pos"], [])
        every = rst.po_lifecycle(Backend(), _reader("box-nobody"), {"scope": "all"})
        self.assertEqual({p["handle"] for p in every["pos"]}, {PORTAL, BC, SAGE})
        self.assertFalse(any(p["mine"] for p in every["pos"]))

    def test_pages_reach_every_po_once(self):
        with mock.patch.object(rst, "PAGE_CHARS", 10):
            seen, offset = [], 0
            while offset is not None:
                got = rst.po_lifecycle(Backend(), _reader("box-ross"), {"scope": "all",
                                                                         "offset": offset})
                seen += [p["handle"] for p in got["pos"]]
                offset = got["next_offset"]
        self.assertEqual(sorted(seen), sorted({PORTAL, BC, SAGE}))
        self.assertEqual(len(seen), got["row_count"])

    def test_a_failed_read_is_said(self):
        b = Backend()
        b.purchasing_lifecycle_report = mock.Mock(side_effect=UserFacing(
            "lifecycle_unavailable", "could not be read", 503))
        got = rst.po_lifecycle(b, _reader("box-ross"), {"po": "5950"})
        self.assertEqual((got["ok"], got["error"]), (False, "lifecycle_unavailable"))
        b.purchasing_lifecycle_report = mock.Mock(side_effect=ValueError("x"))
        self.assertEqual(rst.po_lifecycle(b, _reader(), {})["error"], "po_lifecycle_unreadable")
        self.assertEqual(rst.po_lifecycle(b, _reader(), {"scope": "every"})["error"], "bad_scope")


class Production(unittest.TestCase):
    def _backend(self):
        b = Backend()
        b.schedule_overview = lambda who: sr._mock_schedule_overview()
        return b

    def test_each_section_whole_with_its_rows_cited(self):
        ov = sr._mock_schedule_overview()
        for section, n in (("runs", len(ov.runs)), ("qc_holds", len(ov.qc_holds)),
                           ("orders_at_risk", len(sr._orders_for_page(ov))),
                           ("blockers", len(ov.blockers) + len(ov.stale_blockers))):
            got = rst.production(self._backend(), _reader(), {"section": section})
            self.assertTrue(got["ok"], section)
            self.assertEqual(got["row_count"], n, section)
            self.assertEqual(len(got["rows"]), len(got["items"]), section)
        runs = rst.production(self._backend(), _reader(), {"section": "runs"})
        if runs["items"]:
            self.assertIn("qc", runs["columns"])
        summary = rst.production(self._backend(), _reader(), {"section": "summary"})
        self.assertIn("qc_holds", summary)

    def test_an_unknown_section_or_a_failed_read_is_said(self):
        self.assertEqual(rst.production(self._backend(), _reader(), {"section": "all"})["error"],
                         "bad_section")
        b = Backend()
        b.schedule_overview = mock.Mock(side_effect=RuntimeError("pg down"))
        got = rst.production(b, _reader(), {"section": "runs"})
        self.assertEqual((got["ok"], got["error"]), (False, "production_unreadable"))


class Evidence(unittest.TestCase):
    def test_a_twice_wrapped_sender_shows_as_its_text(self):
        """12-02 live: an evidence row's sender showed as "{'untrusted_text': 'ross@...'}"."""
        from operator_api.ask_evidence import _unwrap
        inner = {"untrusted_text": "ross@petra.example", "origin": {"citation": "graph-mail://b/m"}}
        self.assertEqual(_unwrap({"untrusted_text": inner, "origin": {}}), "ross@petra.example")


class Cards(unittest.TestCase):
    def test_cards_only_from_what_the_session_read(self):
        ev = [{"type": "tool_call", "name": "plx.po_lifecycle", "arguments": {"po": "5950"},
               "result": json.dumps({"ok": True, "found": 1})},
              {"type": "tool_call", "name": "mcp__plx__plx_po_lifecycle", "arguments": {"po": "5950"},
               "result": json.dumps({"ok": True, "found": 1})},
              {"type": "tool_call", "name": "plx.po_lifecycle", "arguments": {"po": "1"},
               "result": json.dumps({"ok": True, "found": 0})},
              {"type": "tool_call", "name": "plx.production", "arguments": {"section": "qc_holds"},
               "result": json.dumps({"ok": True, "section": "qc_holds"})},
              {"type": "tool_call", "name": "plx.production", "arguments": {"section": "runs"},
               "result": json.dumps({"ok": False, "error": "production_unreadable"})}]
        self.assertEqual(rst.state_cards(ev), [{"kind": "po_lifecycle", "ref": "5950"},
                                               {"kind": "production", "section": "qc_holds"}])

    def test_bound_for_a_view_as_reader_too(self):
        names = [t.spec["name"] for t in rst.tools(Backend(), _reader("box-ross"))]
        self.assertEqual(names, ["plx.po_lifecycle", "plx.production", "plx.projects"])


class Projects(unittest.TestCase):
    """Ask answers "status of project X / what is blocked / who has the ball" from the same
    project reads the Projects roadmap makes (isolated-fixture rows shaped as the door returns)."""

    def _backend(self, by_reader=None):
        from operator_api.tests.test_projects_roadmap import _store
        return SimpleNamespace(projects_store=_store(by_reader=by_reader))

    def _vince(self):
        from operator_api.tests.test_projects_roadmap import VINCE
        return VINCE

    def test_lists_every_project_with_stage_ball_and_blockers_in_table_rows(self):
        got = rst.projects(self._backend(), self._vince(), {})
        self.assertTrue(got["ok"], got)
        self.assertGreater(got["row_count"], 0)
        self.assertEqual(len(got["rows"]), len(got["items"]))
        self.assertEqual(got["columns"][:3], ["title", "source", "stage"])
        for it in got["items"]:
            self.assertIn("ball_in_court", it)
            self.assertEqual(it["blocked"], len(it["blockers"]))

    def test_q_finds_by_word_and_stage_filters_and_nothing_found_is_empty_not_failed(self):
        b, r = self._backend(), self._vince()
        every = rst.projects(b, r, {})
        title = every["items"][0]["title"]
        by_word = rst.projects(b, r, {"q": title.split()[0]})
        self.assertIn(title, [i["title"] for i in by_word["items"]])
        stage = every["items"][0]["stage"]
        staged = rst.projects(b, r, {"stage": stage})
        self.assertTrue(all(i["stage"] == stage for i in staged["items"]))
        none = rst.projects(b, r, {"q": "zzqxnomatch"})
        self.assertTrue(none["ok"])
        self.assertEqual(none["row_count"], 0)

    def test_project_id_gives_its_open_tasks_and_an_unknown_id_is_said(self):
        b, r = self._backend(), self._vince()
        pid = rst.projects(b, r, {})["items"][0]["id"]
        one = rst.projects(b, r, {"project_id": pid})
        self.assertTrue(one["ok"])
        self.assertEqual(one["project"]["id"], pid)
        self.assertIn("open_tasks", one)
        self.assertEqual(rst.projects(b, r, {"project_id": "mc:nope"})["error"], "project_not_found")

    def test_a_reader_sees_only_what_their_own_door_returns(self):
        from operator_api.tests.test_projects_roadmap import ROSS
        b = self._backend(by_reader={"staff:ross": None})
        got = rst.projects(b, ROSS, {})
        self.assertEqual(got["row_count"], 0)
        self.assertEqual(len(got["unread"]), 2)   # said, so an empty list is not read as no projects

    def test_a_failed_read_is_said_never_an_empty_list(self):
        class Boom:
            def list_projects(self, *a, **k):
                raise RuntimeError("down")
        with mock.patch("operator_api.projects_routes._store_for", return_value=Boom()):
            got = rst.projects(SimpleNamespace(), self._vince(), {})
        self.assertEqual(got["error"], "projects_unreadable")


if __name__ == "__main__":
    unittest.main()
