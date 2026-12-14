"""The people map (``operator_api.people_map``, ``operating.people_evidence``): notes about a
person written by the model from what they do, each claim citing evidence; anything the reply
cannot back is refused and said, never kept; a person's correction outranks the job; nobody
without new activity reaches the model; stale notes fade, never vanish; the excluded people
are never studied and no message naming one is learned from. Evidence: isolated-fixture."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating import people_evidence as pe
from operator_api import feedback as fb
from operator_api import notebook as nb
from operator_api import people_map as pm
from operator_api.tests.test_feedback import OID as EXCLUDED, Guard

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
ANA = "aaaaaaaa-0000-4000-8000-000000000001"
BOSS = "bbbbbbbb-0000-4000-8000-000000000002"


def person(oid=ANA, name="Ana Lima", email="ana@plx.example", manager=BOSS):
    return pe.Person(oid=oid, name=name, email=email, manager_oid=manager)


def group(kind="records", what="PurchaseOrder records whose requisitioner is 'ana'",
          newest="2026-12-01", handles=None, marks=frozenset(), n=3, basis="first name"):
    g = pe.Group(kind, what, basis)
    for i, (sig, handle) in enumerate((handles or {"class:1": "bc://po/1"}).items()):
        g.add({"access_class": int(sig.split(":")[1])}, newest, "90", handle,
              None if marks is None else set(marks), line=f"PO {i}")
    g.counts["90"] = n
    return g


def evidence(p=None, groups=None):
    p = p or person()
    return pe.Evidence(p, groups if groups is not None else {"g1": group()},
                       NOW.isoformat(), "2025-12-08", {})


class Apply(unittest.TestCase):
    def setUp(self):
        self.store = nb.NotebookStore(None)
        self.addCleanup(self.store.close)
        self.guard = Guard()

    def run_reply(self, reply, ev=None):
        ev = ev or evidence()
        _prompt, ids = pm.prompt_for(ev, self.store.about(ev.person.oid), since=None,
                                     chars=10000)
        return pm.apply(self.store, ev, reply, ids, guard=self.guard), ids

    def test_a_note_keeps_only_what_its_cited_evidence_shows_and_unbacked_claims_are_refused(self):
        ev = evidence(groups={
            "plain": group(handles={"class:1": "bc://po/1", "class:2": "bc://po/2"}, n=5),
            "fin": group(kind="asked_of", what="messages that ask them to act",
                         newest="2026-12-05", handles={"class:3": "graph-mail://x/1"},
                         marks={"finance"}, n=4),
            "unknown": group(kind="mail_sent", what="mail they sent", newest="2026-11-01",
                             handles={"class:4": "graph-mail://x/2"}, marks=None)})
        got, ids = self.run_reply({"notes": [
            {"note": None, "action": "add", "text": "Ana raises the purchase orders.",
             "evidence": ["e1"]},
            {"note": None, "action": "add", "text": "Suppliers chase Ana for payments.",
             "evidence": ["e1", "e2"]},
            {"note": None, "action": "add", "text": "Ana handles the audits.",
             "evidence": ["e9"]},                      # no such evidence
            {"note": None, "action": "add", "text": "Ana sends mail.", "evidence": []},
            {"note": None, "action": "add", "text": "Ana writes excluded.person@plx.example",
             "evidence": ["e1"]},                      # names an excluded person: kept
            {"note": None, "action": "add", "text": "Mail.", "evidence": ["e3"]},
            {"note": "nb-000000000000", "action": "update", "text": "x", "evidence": ["e1"]},
            "not an object"],
            "questions": [{"question": "Which of my purchase orders are late?", "why": "x",
                           "notes": ["new:0"]},
                          {"question": "What is unrelated?", "notes": []}]}, ev)
        self.assertEqual(got["added"], 4)
        self.assertEqual(len(got["refused"]), 5, got["refused"])
        self.assertTrue(any("unknown evidence e9" in r for r in got["refused"]))
        self.assertTrue(any("no evidence cited" in r for r in got["refused"]))
        notes = {n["text"]: n for n in self.store.about(ANA)}
        self.assertEqual(set(notes), {"Ana raises the purchase orders.",
                                      "Suppliers chase Ana for payments.", "Mail.",
                                      "Ana writes excluded.person@plx.example"})
        first = notes["Ana raises the purchase orders."]
        self.assertEqual((first["source"], first["status"], first["about"]),
                         ("activity", "candidate", ANA))
        g1 = ids["e1"]
        self.assertEqual(first["handles"], sorted(g1.by_access.values()))   # one per access
        self.assertEqual(first["markings"], [])
        # markings are the union of what it cites; an unknown marking is every marking
        self.assertEqual(notes["Suppliers chase Ana for payments."]["markings"], ["finance"])
        self.assertIsNone(notes["Mail."]["markings"])
        self.assertEqual(notes["Suppliers chase Ana for payments."]["supported_at"],
                         max(ids["e1"].newest, ids["e2"].newest))
        self.assertEqual([q["question"] for q in self.store.questions(ANA)],
                         ["Which of my purchase orders are late?"])
        self.assertEqual(got["questions"], 1)

    def test_the_persons_correction_outranks_and_the_job_never_rewrites_it(self):
        self.store.keep_person(ANA, name="Ana Lima", manager=BOSS)
        self.run_reply({"notes": [{"note": None, "action": "add", "evidence": ["e1"],
                                   "text": "Ana runs customer service."}]})
        inferred = self.store.about(ANA)[0]
        # a colleague's word changes nothing; the manager's confirms; the person's own
        # "doesn't hold" outranks it, with their words kept as their note
        other = self.store.check(inferred["id"], kind="person", holds=False, by="staff:x",
                                 by_oid="cccccccc-0000-4000-8000-000000000003")
        self.assertFalse(other["counted"])
        self.assertEqual(other["status"], "candidate")
        boss = self.store.check(inferred["id"], kind="person", holds=True, by="staff:boss",
                                by_name="Bo", by_oid=BOSS)
        self.assertEqual((boss["status"], boss["confirmed_by"]), ("confirmed", "Bo, their manager"))
        fix = self.store.correct(ANA, text="I run purchasing, not customer service.",
                                 by="staff:ana", by_name="Ana", replaces=[inferred["id"]])
        held = self.store.get(inferred["id"])
        self.assertEqual((held["status"], held["outranked_by"]), ("disputed", fix["id"]))
        self.assertEqual((fix["source"], fix["status"]), ("person", "confirmed"))
        got, _ = self.run_reply({"notes": [
            {"note": inferred["id"], "action": "update", "text": "Ana runs customer service.",
             "evidence": ["e1"]},
            {"note": fix["id"], "action": "fade"}]})
        self.assertEqual(len(got["refused"]), 2, got["refused"])
        self.assertEqual(self.store.get(inferred["id"])["text"], "Ana runs customer service.")
        self.assertIsNone(self.store.get(fix["id"])["faded_at"])
        # the model is told which notes are the person's and which they disputed
        prompt, _ = pm.prompt_for(evidence(), self.store.about(ANA), since=None, chars=1000)
        told = json.loads(prompt[len(pm.PROMPT) + 1:])["existing_notes"]
        self.assertEqual({n["id"]: (n["by_the_person"], n["disputed_by_the_person"])
                          for n in told},
                         {inferred["id"]: (False, True), fix["id"]: (True, False)})

    def test_an_update_of_a_confirmed_note_with_new_words_is_a_candidate_again(self):
        self.store.keep_person(ANA, name="Ana Lima", manager=BOSS)
        self.run_reply({"notes": [{"note": None, "action": "add", "evidence": ["e1"],
                                   "text": "Ana raises POs."}]})
        nid = self.store.about(ANA)[0]["id"]
        self.store.check(nid, kind="person", holds=True, by="staff:boss", by_oid=BOSS)
        self.run_reply({"notes": [{"note": nid, "action": "keep", "evidence": ["e1"]}]})
        self.assertEqual(self.store.get(nid)["status"], "confirmed")
        self.run_reply({"notes": [{"note": nid, "action": "update", "evidence": ["e1"],
                                   "text": "Ana raises POs and receives them."}]})
        self.assertEqual(self.store.get(nid)["status"], "candidate")


class Study(unittest.TestCase):
    """The nightly pass, with the evidence read replaced (no database)."""

    def setUp(self):
        self.store = nb.NotebookStore(None)
        self.addCleanup(self.store.close)
        self.calls: list[str] = []
        self.new: dict[str, int] = {}

    def model(self, prompt):
        self.calls.append(prompt)
        ids = [k for k in json.loads(prompt[len(pm.PROMPT) + 1:])["evidence"]]
        return ({"notes": [{"note": None, "action": "add", "text": "Handles purchase orders.",
                            "evidence": [ids[0]["id"]]}],
                 "questions": [{"question": "Which POs are late?", "notes": ["new:0"]}]},
                {"model": "fake", "cost_usd": 0.01})

    def gather(self, conn, people, *, now=None, guard=None, clean_handle=None, since=None):
        out = {}
        for p in people:
            n = self.new.get(p.oid, 1)
            groups = {"g": group(newest=(now or NOW).date().isoformat(), n=n)} if n else {}
            out[p.oid] = pe.Evidence(p, groups, (now or NOW).isoformat(), "2025-12-08", {})
        return out

    def study(self, people, now=NOW, model=None):
        with mock.patch.object(pe, "gather", self.gather):
            return pm.study(self.store, None, people, model=model or self.model, guard=Guard(),
                            now=now)

    def test_only_people_with_new_activity_reach_the_model_at_1_10_and_60_people(self):
        for n in (1, 10, 60):
            with self.subTest(people=n):
                self.store = nb.NotebookStore(None)
                self.calls = []
                people = [person(oid=f"{i:08x}-0000-4000-8000-{n:012d}", name=f"P{i}",
                                 email=f"p{i}@plx.example") for i in range(n)]
                started = time.monotonic()
                first = self.study(people)
                self.assertEqual((first["asked"], first["failed"]), (n, 0))
                self.assertEqual(len(first["by_person"]), n)   # every person reported once
                self.assertEqual(sum(len(self.store.about(p.oid)) for p in people), n)
                # the next night: half have something new, the rest are never sent to the model
                self.new = {p.oid: (1 if i % 2 == 0 else 0) for i, p in enumerate(people)}
                second = self.study(people, now=NOW + timedelta(days=1))
                changed = (n + 1) // 2
                self.assertEqual((second["asked"], second["unchanged"]), (changed, n - changed))
                self.assertEqual(len(self.calls), n + changed)
                self.assertLess(time.monotonic() - started, 10.0)
                self.new = {}

    def test_stale_notes_fade_without_the_model_and_are_kept(self):
        p = person()
        self.study([p])
        nid = self.store.about(ANA)[0]["id"]
        self.new = {ANA: 0}
        self.study([p], now=NOW + timedelta(days=30))
        self.assertIsNone(self.store.get(nid)["faded_at"])
        later = self.study([p], now=NOW + timedelta(days=pm.FADE_DAYS + 1))
        self.assertEqual(later["asked"], 0)
        held = self.store.get(nid)
        self.assertIsNotNone(held["faded_at"])            # marked, not deleted
        self.assertEqual(later["by_person"][ANA]["faded"], 1)
        # new activity that still shows it brings it back
        self.new = {ANA: 1}
        self.study([p], now=NOW + timedelta(days=pm.FADE_DAYS + 2),
                   model=lambda prompt: ({"notes": [{"note": nid, "action": "keep",
                                                     "evidence": ["e1"]}]}, {}))
        self.assertIsNone(self.store.get(nid)["faded_at"])

    def test_a_failed_model_call_leaves_that_persons_notes_and_the_others_go_on(self):
        a, b = person(), person(oid=BOSS, name="Bo", email="bo@plx.example", manager=None)
        self.study([a])
        before = self.store.about(ANA)

        def flaky(prompt):
            if "Ana Lima" in prompt:
                raise pm.ModelFailed("the model replied with an error or no JSON")
            return self.model(prompt)
        self.new = {ANA: 1, BOSS: 1}
        got = self.study([a, b], now=NOW + timedelta(days=1), model=flaky)
        self.assertEqual((got["failed"], got["asked"]), (1, 1))
        self.assertIn("no JSON", got["by_person"][ANA]["failed"])
        self.assertEqual(self.store.about(ANA), before)
        # its read-through mark did not move: the next night reads the same activity again
        self.assertEqual(self.store.person(ANA)["read_through"], NOW.isoformat())
        self.assertEqual(len(self.store.about(BOSS)), 1)

    def test_the_claude_call_is_the_cli_with_no_tools_and_a_reply_without_json_fails(self):
        seen = {}

        def spawn(argv, env, timeout, prompt):
            seen.update(argv=argv, env=env)
            return json.dumps({"result": 'Here: {"notes": []}', "total_cost_usd": 0.12})
        with mock.patch.dict(os.environ, {"PLX_MODEL_LEDGER": os.devnull}):
            reply, info = pm.ClaudeCall("sonnet", spawn=spawn)("hi")
            self.assertEqual((reply, info["cost_usd"]), ({"notes": []}, 0.12))
            self.assertIn("--tools", seen["argv"])
            self.assertEqual(seen["argv"][seen["argv"].index("--tools") + 1], "")
            with self.assertRaises(pm.ModelFailed):
                pm.ClaudeCall("sonnet", spawn=lambda *a: json.dumps({"result": "no"}))("hi")
            with self.assertRaises(pm.ModelFailed):
                pm.ClaudeCall("sonnet", spawn=lambda *a: json.dumps(
                    {"is_error": True, "result": "{}"}))("hi")


class Seed(unittest.TestCase):
    def test_a_seed_file_loads_once_and_a_reload_keeps_what_people_said_since(self):
        made = nb.NotebookStore(None)
        self.addCleanup(made.close)
        made.keep_person(ANA, name="Ana Lima", manager=BOSS, read_through=NOW.isoformat())
        ev = evidence()
        _p, ids = pm.prompt_for(ev, [], since=None, chars=1000)
        pm.apply(made, ev, {"notes": [{"note": None, "action": "add", "text": "Raises POs.",
                                        "evidence": ["e1"]}],
                            "questions": [{"question": "Late POs?", "notes": ["new:0"]}]},
                 ids, guard=Guard())
        data = json.loads(json.dumps({"people": pm.export(made, [ANA])}, default=str))
        with tempfile.TemporaryDirectory() as tmp:
            live = nb.NotebookStore(Path(tmp) / "notebook")
            try:
                self.assertEqual(pm.load(live, data["people"]), {"made": 1, "kept": 0})
                nid = live.about(ANA)[0]["id"]
                live.check(nid, kind="person", holds=True, by="staff:ana", by_oid=ANA)
                self.assertEqual(pm.load(live, data["people"]), {"made": 0, "kept": 1})
                self.assertEqual(live.get(nid)["status"], "confirmed")
                self.assertEqual(live.questions(ANA)[0]["notes"], [nid])
                self.assertEqual(live.manager_of(ANA), BOSS)
            finally:
                live.close()


class Directory(unittest.TestCase):
    ROWS = [
        {"name": "Ana Lima", "email": "ana@plx.example", "person_id": ANA, "active": True,
         "manager_email": "bo@plx.example", "title": "Customer Service"},
        {"name": "Bo Ross", "email": "bo@plx.example", "person_id": BOSS, "active": True},
        {"name": "Ana Silva", "email": "asilva@plx.example",
         "person_id": "dddddddd-0000-4000-8000-000000000004", "active": True},
        {"name": "Ex Person", "email": "excluded.person@plx.example", "person_id": EXCLUDED,
         "active": True},
        {"name": "Gone", "email": "gone@plx.example", "person_id": "e" * 8, "active": False},
        {"name": "Shared box", "email": "ap@plx.example", "person_id": None, "active": True}]

    def test_the_excluded_are_never_studied_and_every_identity_form_says_its_basis(self):
        people, skipped = pe.directory(self.ROWS, Guard())
        self.assertEqual({p.name for p in people}, {"Ana Lima", "Bo Ross", "Ana Silva"})
        self.assertEqual(skipped, {"excluded": 1, "inactive": 1, "no_object_id": 1})
        ana = next(p for p in people if p.name == "Ana Lima")
        self.assertEqual(ana.manager_oid, BOSS)
        forms = dict(ana.forms)
        self.assertEqual(forms["ana@plx.example"], "address")
        # her first name and her mailbox name are the same word, and another Ana shares it
        self.assertEqual(forms["ana"], "mailbox name and first name, also Ana Silva's")
        self.assertEqual(forms["ana lima"], "full name")
        for unavailable in (None, SimpleNamespace(unavailable="excluded_people_oids_absent")):
            with self.assertRaises(pe.EvidenceUnavailable):
                pe.directory(self.ROWS, unavailable)


class _Cursor:
    def __init__(self, conn):
        self.conn, self.description, self.rows = conn, None, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.queries.append(sql)
        for marker, rows in self.conn.answers.items():
            if marker in sql:
                cols = list(rows[0]) if rows else ["x"]
                self.description = [(c,) for c in cols]
                self.rows = [tuple(r[c] for c in cols) for r in rows]
                return
        self.description, self.rows = [("x",)], []

    def fetchall(self):
        return self.rows


class Gather(unittest.TestCase):
    def test_mail_naming_an_excluded_or_undecided_person_is_never_read_and_is_counted(self):
        at = datetime(2026, 12, 1, tzinfo=timezone.utc)

        def mail(handle, excluded, sent=True, aud="mail:" + ANA):
            return {"handle": handle, "thread": "t1", "subject": f"subject {handle}", "at": at,
                    "sent": sent, "sender": "ana@plx.example" if sent else "x@sup.example",
                    "sender_domain": "plx.example", "to_addresses": ["x@sup.example"],
                    "cc_addresses": [], "customers": [], "suppliers": [], "is_bulk": False,
                    "audience_keys": [aud], "rec_marks": ["[]"], "col_marks": [],
                    "excluded": excluded}
        conn = SimpleNamespace(queries=[], answers={
            "FROM biz.records r": [],
            "FROM biz.emails e\nWHERE e.mailbox": [
                mail("graph-mail://a/1", False), mail("graph-mail://a/2", True),
                mail("graph-mail://a/3", None), mail("graph-mail://a/4", False, sent=False),
                mail(f"graph-mail://{EXCLUDED}/5", False)],
            "assist.card_readings": [], "biz.teams_messages": [], "biz.meetings": []})
        conn.cursor = lambda: _Cursor(conn)
        got = pe.gather(conn, [person()], now=NOW, guard=Guard(), clean_handle=pm._clean_handle)
        ev = got[ANA]
        self.assertEqual(ev.withheld, {"message_excluded_or_undecided": 2,
                                       "message_names_excluded_person": 1})
        self.assertEqual(ev.groups["mail_sent"].counts["90"], 1)
        self.assertEqual(ev.groups["mail_received"].counts["90"], 1)
        # one handle per access (both messages are her mailbox's)
        self.assertEqual(list(ev.groups["mail_sent"].by_access.values()), ["graph-mail://a/1"])
        shown = ev.groups["mail_sent"].as_dict("e1", 1000)
        self.assertIn("subject graph-mail://a/1", " ".join(shown["items"]))
        # the group's own date range is stated, so a cut list of items is never read as it
        self.assertEqual((shown["oldest"], shown["newest"]), ("2026-12-01", "2026-12-01"))
        text = json.dumps(ev.for_model(10000))
        self.assertNotIn("graph-mail://a/2", text)
        self.assertNotIn("subject graph-mail://a/3", text)

    def test_marks_unreadable_are_unknown_and_bands_say_their_window(self):
        self.assertEqual(pe._marks(["[]"], {"price": '["purchasing_prices"]'}, ['["pii"]']),
                         {"purchasing_prices", "pii"})
        self.assertIsNone(pe._marks(["[not json"]))
        today = date(2026, 12, 8)
        self.assertEqual([pe._band(d, today) for d in
                          ("2026-12-20", "2026-12-01", "2026-08-01", "2026-03-01", "2025-01-01",
                           None, "garbage")], ["90", "90", "180", "365", None, None, None])


if __name__ == "__main__":
    unittest.main()
