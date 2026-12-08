"""People, not boxes (owner 12-08): which alert types reach a person is what they chose (asked
with options, remembered) and what the model suggested from the people map's notes about their
work, with its reason; who someone reports to and who decides what is read from approvals,
tasks, decision asks and meetings, never from the org chart alone. Evidence: isolated-fixture.
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating import briefing as bf
from operating import people_evidence as pe
from operating import watchlists as wl
from operator_api import notebook as nb
from operator_api import page_sql
from operator_api import people_map as pm
from operator_api import view_as
from operator_api import watch
from operator_api.tests.test_feedback import Guard
from operator_api.tests.test_people_map import ANA, BOSS, NOW, _Cursor, evidence, person


class Choices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = wl.WatchStore(Path(tmp.name) / "w.watchlists.sqlite")

    def test_a_choice_is_remembered_forgotten_and_an_unknown_type_or_word_is_refused(self):
        self.store.choose("r1", "po_late", "mine")
        self.store.choose("r1", "lot_on_hold", "not_mine")
        self.store.choose("r2", "po_late", "not_mine")
        self.assertEqual(self.store.audience("r1"), {"po_late": "mine", "lot_on_hold": "not_mine"})
        self.store.choose("r1", "po_late", None)
        self.assertEqual(self.store.audience("r1"), {"lot_on_hold": "not_mine"})
        self.assertEqual(self.store.audience("r2"), {"po_late": "not_mine"})   # per person
        with self.assertRaises(wl.RuleRefused):
            self.store.choose("r1", "no_such_type", "mine")
        with self.assertRaises(wl.RuleRefused):
            self.store.choose("r1", "po_late", "maybe")
        self.assertEqual(self.store.audience("r1"), {"lot_on_hold": "not_mine"})

    def test_the_view_lists_every_live_type_with_choice_suggestion_and_result_at_1_10_60(self):
        from operating import alert_kinds
        live = [t for t in bf.EVENT_TYPES if not alert_kinds.retired(t)]
        for n in (1, 10, 60):
            chosen = live[:min(n, len(live))]
            routing = bf.Routing().choosing(chosen=chosen, declined=("lot_on_hold",),
                                            suggested={"eta_slipped": "you chase dates"})
            got = watch.audience_view({t: "mine" for t in chosen} | {"lot_on_hold": "not_mine"},
                                      {"eta_slipped": "you chase dates"}, True, routing)
            self.assertEqual([t.event_type for t in got.types], live)   # none lost or doubled
            by = {t.event_type: t for t in got.types}
            self.assertFalse(by["lot_on_hold"].routed)
            self.assertEqual(by["eta_slipped"].suggested, "you chase dates")
            self.assertTrue(by["eta_slipped"].routed)
            # the late list is one choice: choosing late POs routes "due today" too
            want = set(chosen) - {"lot_on_hold"} | {"eta_slipped"}
            if want & set(bf.LATE_TYPES):
                want |= set(bf.LATE_TYPES) & set(live)
            self.assertEqual({t.event_type for t in got.types if t.routed}, want)

    def test_viewing_as_someone_may_read_their_choices_but_never_change_them(self):
        self.assertIn("/api/alerts/audience", view_as.ROUTES)


class Suggestions(unittest.TestCase):
    def setUp(self):
        self.store = nb.NotebookStore(None)
        self.addCleanup(self.store.close)
        self.guard = Guard()

    def reply(self, alerts, notes=None):
        ev = evidence()
        _p, ids = pm.prompt_for(ev, self.store.about(ANA), since=None, chars=10000)
        return pm.apply(self.store, ev, {
            "notes": notes or [{"note": None, "action": "add", "text": "Chases late POs.",
                                "evidence": ["e1"]}],
            "questions": [], "alerts": alerts}, ids, guard=self.guard)

    def test_the_model_sees_the_alert_types_and_the_directory_manager_as_weak_input(self):
        prompt, _ids = pm.prompt_for(evidence(), [], since=None, chars=1000)
        self.assertIn('"alert_types"', prompt)
        self.assertIn('"po_late"', prompt)
        self.assertIn('"directory_manager"', prompt)
        self.assertIn("often wrong", prompt)
        self.assertIn("their department or title alone is never a reason", prompt)

    def test_a_pick_needs_a_known_type_and_notes_about_this_person_or_it_is_refused(self):
        got = self.reply([{"type": "po_late", "why": "They chase late POs.", "notes": ["new:0"]},
                          {"type": "no_such_type", "why": "x", "notes": ["new:0"]},
                          {"type": "eta_slipped", "why": "x", "notes": []},
                          {"type": "lot_on_hold", "why": "x", "notes": ["n_someone_else"]}])
        self.assertEqual(got["alerts"], 1)
        self.assertEqual(len(got["refused"]), 3)
        self.assertEqual([a["event_type"] for a in self.store.alerts(ANA)], ["po_late"])

    def test_a_pick_reads_as_its_notes_do_and_a_faded_note_supports_none(self):
        self.reply([{"type": "po_late", "why": "They chase late POs.", "notes": ["new:0"]}])
        reader = SimpleNamespace(session=SimpleNamespace(access=None, view_as=False))

        def about(owner: bool, refused: bool = False):
            decided = {h: ({"reason": "no_access"} if refused else None)
                       for h in ("bc://po/1",)}
            with mock.patch.object(nb, "store_for", return_value=self.store), \
                    mock.patch.object(nb.fb, "exclusion", return_value=self.guard), \
                    mock.patch.object(nb.fb, "owner_open", return_value=owner), \
                    mock.patch.object(nb.fb, "_grant", return_value=(frozenset(), decided)):
                return nb.about_person(SimpleNamespace(), reader, ANA)["alerts"]
        self.assertEqual(about(True), [{"event_type": "po_late", "why": "They chase late POs."}])
        self.assertEqual(about(False), [{"event_type": "po_late", "why": "They chase late POs."}])
        # a reader who may not open what the note cites never reads the pick or its reason
        self.assertEqual(about(False, refused=True), [])
        self.store.fade(self.store.about(ANA)[0]["id"])
        self.assertEqual(about(True), [])

    def test_suggestions_that_cannot_be_read_are_said_never_an_empty_silence(self):
        reader = SimpleNamespace(session=SimpleNamespace(subject_oid=ANA))
        with mock.patch.object(nb, "about_person", side_effect=RuntimeError("store away")), \
                self.assertLogs("operator_api.page_sql", "WARNING"):
            picks, read = page_sql.suggested_alerts(SimpleNamespace(), reader)
        self.assertEqual((picks, read), ({}, False))
        routing = bf.Routing().choosing(chosen=("po_late",), suggestions_unread=not read)
        self.assertEqual(routing.basis, "suggestions_unread")
        with mock.patch.object(nb, "about_person", return_value={"alerts": [
                {"event_type": "po_late", "why": "w"}]}):
            self.assertEqual(page_sql.suggested_alerts(SimpleNamespace(), reader),
                             ({"po_late": "w"}, True))


class Authority(unittest.TestCase):
    """Who decides and who gives whom work, from the data (the coordinator's 12-08 ask)."""

    def gather(self, approvals=(), tasks=(), people=None):
        conn = SimpleNamespace(queries=[], answers={
            "item_kind = 'approval'": list(approvals),
            "item_kind IN ('planner_task'": list(tasks),
            "FROM biz.records r": [], "FROM biz.emails e\nWHERE e.mailbox": [],
            "assist.card_readings": [], "biz.teams_messages": [], "biz.meetings": []})
        conn.cursor = lambda: _Cursor(conn)
        return pe.gather(conn, people or [person(), person(BOSS, "Vic Boss", "vic@plx.example",
                                                           None)], now=NOW)

    def test_approvals_and_tasks_count_who_decides_for_whom_with_n_of_total(self):
        at = datetime(2026, 12, 1, tzinfo=timezone.utc)

        def ap(n, asked, decided):
            return {"handle": f"mc://ap/{n}", "access_class": 1, "rec_marks": None,
                    "col_marks": None, "at": at, "asked_by": asked, "decided_by": decided,
                    "status": "approved", "title": "PO"}
        approvals = [ap(i, "ana@plx.example", "vic@plx.example") for i in range(35)]
        approvals += [ap(100 + i, "ana@plx.example", "ana@plx.example") for i in range(3)]
        tasks = [{"handle": "pl://t/1", "access_class": 1, "rec_marks": None, "col_marks": None,
                  "at": at, "made_by": BOSS, "sent_to": [ANA, "x-unknown", "y-unknown"],
                  "item_kind": "planner_task", "title": "t"}]
        got = self.gather(approvals, tasks)
        asked = got[ANA].groups["approvals_asked"]
        self.assertEqual(asked.total, 38)
        self.assertIn("Vic Boss: 35 of 38", [line for _k, line in asked.lines])
        self.assertIn("themselves: 3 of 38", [line for _k, line in asked.lines])
        self.assertEqual(got[BOSS].groups["approvals_decided"].total, 35)
        # one task to three people, two of them not studied: counted once, never "2 of 1"
        given = got[BOSS].groups["tasks_given"]
        lines = [line for _k, line in given.lines]
        self.assertIn("someone not among the staff studied: 1 of 1", lines)
        self.assertIn("Ana Lima: 1 of 1", lines)
        self.assertIn("Vic Boss: 1 of 1", [line for _k, line in got[ANA].groups["tasks_received"].lines])

    def test_a_shared_mailbox_name_matches_nobody_and_an_excluded_decider_is_never_named(self):
        twins = [person(ANA, "Ana Lima", "sam@one.example"),
                 person(BOSS, "Sam Two", "sam@two.example", None)]
        at = datetime(2026, 12, 1, tzinfo=timezone.utc)
        tasks = [{"handle": "mc://t/1", "access_class": 1, "rec_marks": None, "col_marks": None,
                  "at": at, "made_by": "sam", "sent_to": [ANA], "item_kind": "task", "title": "t"}]
        approvals = [{"handle": "mc://ap/1", "access_class": 1, "rec_marks": None,
                      "col_marks": None, "at": at, "asked_by": "sam@one.example",
                      "decided_by": "hidden@plx.example", "status": "approved", "title": "x"}]
        got = self.gather(approvals, tasks, people=twins)
        # "sam" is two people's mailbox name: the task's maker is nobody studied
        self.assertIn("someone not among the staff studied: 1 of 1",
                      [line for _k, line in got[ANA].groups["tasks_received"].lines])
        lines = " ".join(line for _k, line in got[ANA].groups["approvals_asked"].lines)
        self.assertNotIn("hidden", lines)


if __name__ == "__main__":
    unittest.main()
