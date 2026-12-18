"""The data notebook (``operator_api.notebook``): the Ask reads it and adds candidates with
evidence from its own reads, a person's correction becomes a candidate, a person other than
the writer or a second, independent session confirms one, and a reader never sees a note
whose markings or cited records they may not read."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from operator_api import feedback as fb
from operator_api import notebook as nb
from operator_api.mock import MockBackend
from operator_api.tests.test_feedback import Grants, Guard, asked, client_for

SQL = "SELECT count(*) FROM purchase_orders WHERE status = 'closed' AND total IS NULL"


def sql_read(rid: str = "sql://r1a2b3", query: str = SQL) -> dict:
    """One plx.sql read as a session's events carry it."""
    return {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": query},
            "result": {"result": rid, "columns": ["count"], "profile": {"rows": 1},
                       "views": ["purchase_orders"],
                       "rows": [{"cite": rid + "#row=0", "cells": [5249]}]}}


def classes(marks: dict | None = None, rec: dict | None = None, private=()):
    """A stand-in for the store's class tables (``notebook_recheck.evidence_marks``): each
    view's record markings (``rec``: one marked class beside an unmarked one), column
    markings (``marks``) and views holding rows whose audience is a mailbox (``private``)."""
    known = {"purchase_orders", "sales_invoices", "receivable_documents", "gl_periods",
             "gl_postings", "records", *(marks or {}), *(rec or {}), *private}

    def execute(sql):
        if sql.startswith("SELECT DISTINCT view FROM class_counts"):
            return ["view"], [(v,) for v in sorted(known)]
        if sql.startswith("SELECT table_name FROM information_schema"):
            return ["table_name"], [(v,) for v in sorted(known | {"emails", "capture_coverage"})]
        if "FROM class_counts cc" in sql:
            out = []
            for v in re.findall(r"'([a-z_]+)'", sql):
                cols = {c: json.dumps(m) for c, m in (marks or {}).get(v, {}).items()}
                out.append((v, [json.dumps([])], [], ["api:x"], cols))
                out.append((v, [json.dumps((rec or {}).get(v, []))], [],
                            ["mail:someone"] if v in private else ["api:x"], cols))
            return ["view", "rec_marks", "doc_marks", "audience_keys", "marks"], out
        return ["holds", "found"], [(True, "x")]
    return lambda: (execute, lambda: None)


def notes_read(query: str = "") -> dict:
    """The session's read of the notebook (a write is judged against what is there)."""
    return {"type": "tool_call", "name": "plx.notes", "arguments": {"action": "read",
                                                                     "query": query},
            "result": {"notes": [], "count": 0}}


def record_read(handle: str = "sage:poporh/PO1234") -> dict:
    return {"type": "tool_call", "name": "plx.open", "arguments": {"ref": handle},
            "result": {"handle": handle, "text": "a PO header"}}


def key_of(principal: str) -> str:
    """The reader key the API gives a fixture principal's session."""
    from operator_api.auth import fixture_identity
    return ",".join(sorted(fixture_identity("plx", [principal])().principals))


def reader(key: str, name: str = "Ana") -> SimpleNamespace:
    return SimpleNamespace(key=key, display_name=name, email=None,
                           session=SimpleNamespace(view_as=False, canary=False,
                                                   identities=(), principals=(key,),
                                                   subject_oid=None))


class Notebook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "PLX_FEEDBACK_DIR": str(Path(self.tmp.name) / "feedback"),
            "PLX_FEEDBACK_ADMINS": "staff:owner"})
        env.start()
        self.addCleanup(env.stop)
        guard = mock.patch.object(fb, "exclusion", lambda: Guard())
        guard.start()
        self.addCleanup(guard.stop)
        self.backend = MockBackend()
        self.backend.held_markings = Grants({})
        self.backend.feedback_store = fb.FeedbackStore(Path(self.tmp.name) / "feedback")
        self.addCleanup(self.backend.feedback_store.close)
        self.backend.notebook_executor = classes()
        self.backend.notebook_store = nb.NotebookStore(Path(self.tmp.name) / "notebook")
        self.addCleanup(self.backend.notebook_store.close)
        self.store = self.backend.notebook_store

    def notes_tool(self, who):
        return nb.tool(self.backend, who)

    def test_a_note_written_by_a_tainted_session_taints_whoever_reads_it(self):
        # operating.taint: what a session that read outside text saves keeps the mark, and a
        # later session (another person's) that reads it is tainted by it; a clean one is not
        from operating import taint
        seen = [notes_read(), sql_read(), record_read()]
        writer = taint.Taint(None, hosts=())
        writer.mark("plx.open: graph-mail")
        with taint.acting(writer):
            made = self.notes_tool(reader("staff:ana")).call(
                {"action": "add", "text": "Sage POs keep only the outstanding amount.",
                 "evidence": ["sql://r1a2"]}, seen)
        with taint.acting(taint.Taint(None, hosts=())):
            clean = self.notes_tool(reader("staff:ana")).call(
                {"action": "add", "text": "Freight bills arrive monthly.",
                 "evidence": ["sql://r1a2"]}, seen)
        self.assertEqual(made["note"][taint.CARRIED], ["plx.open: graph-mail"])
        self.assertNotIn(taint.CARRIED, clean["note"])
        self.assertFalse(any(taint.CARRIED in e for e in made["note"]["evidence"]))
        # the API serves it with its mark (live 12-14: a marked note made GET /api/notebook 500)
        listed = client_for(self.backend, "staff:ben").get("/api/notebook")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual({n["id"]: n.get(taint.CARRIED) for n in listed.json()["notes"]},
                         {made["note"]["id"]: ["plx.open: graph-mail"], clean["note"]["id"]: None})
        for query, tainted in (("outstanding", True), ("freight", False)):
            got = self.notes_tool(reader("staff:ben", "Ben")).call(
                {"action": "read", "query": query})
            later = taint.Taint(None, hosts=())
            later.observe("plx.notes", {"content": [{"type": "text", "text": json.dumps(got)}]})
            self.assertEqual(later.tainted, tainted, query)

    def test_a_bad_page_offset_is_said_never_read_as_the_first_page(self):
        ana = reader("staff:ana")
        self.backend.notebook_store.add(text="Sage PO 001 keeps only the outstanding amount",
                                        source="ask", author="staff:ana")
        for bad in (-1, 99, "3", 1.5, True):
            with self.subTest(offset=bad):
                page = self.notes_tool(ana).call({"action": "read", "query": "outstanding",
                                                  "offset": bad})
                self.assertEqual((page["error"], page["notes"]), ("bad_offset", []), page)
                self.assertIn("whole number from 0 to 1", page["said"])
        first = self.notes_tool(ana).call({"action": "read", "query": "outstanding"})
        self.assertEqual((first["offset"], first["count"]), (0, 1))

    def test_a_large_read_is_paged_by_reference_and_every_note_is_reached(self):
        # owner 12-14: what a read returns stays out of the session by reference, never cut:
        # a page at a time with where the next starts; all N notes reached, none twice
        from operating import ontology_tools_sql_rows as rows
        ana = reader("staff:ana")
        for n in (1, 10, 60):
            with self.subTest(notes=n), mock.patch.object(rows, "MAX_BYTES", 2500):
                self.backend.notebook_store = nb.NotebookStore(Path(self.tmp.name) / f"nb{n}")
                self.addCleanup(self.backend.notebook_store.close)
                made = {self.backend.notebook_store.add(
                    text=f"Sage PO {i:03d} keeps only the outstanding amount " + "x" * 300,
                    source="ask", author="staff:ana")["id"] for i in range(n)}
                got, offset, pages = [], 0, 0
                while True:
                    page = self.notes_tool(ana).call({"action": "read", "query": "outstanding",
                                      "offset": offset})
                    got += [x["id"] for x in page["notes"] if x["id"] in made]
                    pages += 1
                    if "next" not in page:
                        break
                    offset = page["next"]["offset"]
                self.assertEqual(sorted(got), sorted(made))
                self.assertGreater(pages, 1 if n >= 10 else 0)

    def test_a_session_adds_a_candidate_only_with_evidence_from_its_own_reads(self):
        ana = reader("staff:ana")
        tool = self.notes_tool(ana)
        seen = [notes_read(), sql_read(), record_read()]
        # no evidence, or evidence the session never read: refused whole, nothing kept
        for evidence in (None, [], ["sql://nothere"], ["sage:poporh/PO1234", "made-up handle"]):
            with self.subTest(evidence=evidence):
                got = tool.call({"action": "add", "text": "Sage POs keep only the outstanding "
                                 "amount.", **({"evidence": evidence} if evidence is not None
                                               else {})}, seen)
                self.assertEqual(got["error"], "refused")
        self.assertEqual(self.store.all(), [])
        # a secret-looking string in the text: refused, never cleaned and kept
        got = tool.call({"action": "add", "text": "password=hunter2 keys the "
                         "credit notes", "evidence": ["sql://r1a2"]}, seen)
        self.assertEqual(got["error"], "refused")
        self.assertEqual(self.store.all(), [])
        made = tool.call({"action": "add", "text": "Sage POs keep only the outstanding amount: "
                          "a complete PO reads 0.",
                          "evidence": ["sql://r1a2", "sage:poporh/PO1234"]}, seen)
        self.assertTrue(made["ok"], made)
        kept = self.store.get(made["note"]["id"])
        self.assertEqual((kept["status"], kept["source"], kept["author"]),
                         ("candidate", "ask", "staff:ana"))
        self.assertEqual(kept["evidence"][0]["query"], SQL)          # the statement, kept
        self.assertEqual(kept["evidence"][0]["rows"], 1)
        self.assertEqual(kept["handles"], ["sage:poporh/PO1234"])
        self.assertEqual(kept["markings"], [])                       # ana holds none
        # read back by words, with its evidence
        found = tool.call({"action": "read", "query": "outstanding sage"})
        self.assertEqual([n["id"] for n in found["notes"]], [kept["id"]])
        # a fact is a dated finding of the reads in its evidence, said with every read:
        # what those reads covered (read_from), never a method or a settled whole truth
        self.assertEqual(found["what_these_are"], nb.WHAT_THESE_ARE)
        self.assertEqual(found["notes"][0]["read_from"], nb.read_from(kept["evidence"]))
        self.assertEqual(nb.read_from([
            {"kind": "sql", "query": 'SELECT * FROM portal.generated_purchase_order g JOIN '
                                     'sage.po_header h ON 1=1 JOIN bc."purchaseOrders" b '
                                     'ON 1=1 JOIN attachments a ON true, unknown_view u'},
            {"kind": "record", "handle": "sage:poporh/PO1234"}, "sql://x"]),
            ["portal.generated_purchase_order", "sage.po_header", "bc.purchaseOrders",
             "attachments"])
        self.assertEqual(tool.call({"action": "read", "query": "freight"})["notes"], [])
        # a note naming an excluded person is kept and read back as written (owner
        # decision 2026-11-21: a mention is not their data)
        named = tool.call({"action": "add", "text": "excluded.person@plx.example keys the "
                           "credit notes", "evidence": ["sql://r1a2"]}, seen)
        self.assertTrue(named["ok"], named)
        back = tool.call({"action": "read", "query": "credit notes"})["notes"]
        self.assertEqual([n["text"] for n in back],
                         ["excluded.person@plx.example keys the credit notes"])

    def test_sql_evidence_keeps_the_view_names_reported_by_the_reader(self):
        who = reader("staff:ana")
        sql = sql_read()
        self.assertEqual(nb._evidence(["sql://r1a2"], [sql], Guard())[0][0]["views"],
                         ["purchase_orders"])
        # A reader can report a source with no entry in the column dictionary.
        # An omitted page field cannot undo the original statement's references.
        sql["result"]["views"] = ["fixture_view", "purchase_orders"]
        page = sql_read()
        page["arguments"] = {"page": "sql://r1a2b3", "offset": 1}
        del page["result"]["views"]
        tool = self.notes_tool(who)
        added = tool.call({"action": "add", "text": "A source with mixed metadata.",
                           "evidence": ["sql://r1a2"]}, [notes_read(), sql, page])
        self.assertTrue(added["ok"])
        read = tool.call({"action": "read"})
        self.assertEqual(read["notes"][0]["evidence"][0]["views"],
                         ["fixture_view", "purchase_orders"])
        sql["result"]["views"] = []
        self.assertEqual(nb._evidence(["sql://r1a2"], [sql], Guard())[0][0]["views"], [])
        del sql["result"]["views"]
        self.assertIsNone(nb._evidence(["sql://r1a2"], [sql], Guard())[0][0]["views"])
        for malformed in (True, 1, "purchase_orders", ["purchase_orders", None]):
            with self.subTest(views=malformed):
                sql["result"]["views"] = malformed
                self.assertIsNone(nb._evidence(["sql://r1a2"], [sql], Guard())[0][0]["views"])

    def test_only_a_second_independent_session_or_another_person_confirms(self):
        ana, ben = reader("staff:ana"), reader("staff:ben", "Ben")
        first = self.notes_tool(ana)
        nid = first.call({"action": "add", "text": "BC-only invoices are pilot records.",
                          "evidence": ["sql://r1"]}, [notes_read(), sql_read("sql://r1")])["note"]["id"]
        # the session that wrote it re-checking it: recorded, not counted
        same = first.call({"action": "check", "id": nid, "holds": True,
                           "evidence": ["sql://r1"]}, [sql_read("sql://r1")])
        self.assertEqual((same["counted"], same["note"]["status"]), (False, "candidate"))
        # a check needs the checking session's own evidence
        self.assertEqual(self.notes_tool(ana).call(
            {"action": "check", "id": nid, "holds": True}, [])["error"], "refused")
        # another session (the same person's next question) with its own read: confirmed
        other = self.notes_tool(ana).call({"action": "check", "id": nid, "holds": True,
                                           "evidence": ["sql://r9"]}, [sql_read("sql://r9")])
        self.assertEqual((other["counted"], other["note"]["status"]), (True, "confirmed"))
        self.assertEqual(self.store.get(nid)["confirmed_by"],
                         "a second Ask session re-read the data")
        # a later session that finds it does not hold disputes it
        self.assertEqual(self.notes_tool(ben).call(
            {"action": "check", "id": nid, "holds": False, "evidence": ["sql://r7"],
             "said": "two BC invoices are real"}, [sql_read("sql://r7")])["note"]["status"],
            "disputed")
        # a person: an Ask note's writer is its session, so the person it ran for checking it
        # against the data counts (owner 12-17); another person's agreement confirms as before
        ana_c, ben_c = client_for(self.backend, "staff:ana"), client_for(self.backend, "staff:ben")
        mine = self.store.add(text="Sage keeps one rate per invoice.", source="ask",
                              author=key_of("staff:ana"), run="run-x",
                              evidence=[{"kind": "sql", "query": SQL}], markings=[])
        self.assertTrue(ana_c.get("/api/notebook").json()["notes"][0]["can_check"])
        own = ana_c.post(f"/api/notebook/{mine['id']}/check",
                         json={"holds": False, "said": "two rates on IN00000361"})
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual((own.json()["status"], own.json()["yours"], own.json()["counted"]),
                         ("disputed", True, True))
        agreed = ben_c.post(f"/api/notebook/{mine['id']}/check",
                            json={"holds": True, "said": "matches the Sage screen"})
        self.assertEqual(agreed.json()["status"], "confirmed")
        self.assertEqual(agreed.json()["checks"][-1]["said"], "matches the Sage screen")

    def test_the_owner_adds_a_note_in_plain_words_and_the_notebook_rules_still_judge_it(self):
        # Admin's Notes: only the owner adds; the note is theirs (source person), a candidate
        # their own check never moves, carrying the owner's markings unless they say it holds
        # none; a reader without those markings never sees it
        owner_key = key_of("staff:owner")
        self.backend.held_markings = Grants({"staff:owner": frozenset(fb.SENSITIVE)})
        is_owner = lambda session: owner_key in ",".join(   # noqa: E731
            sorted(getattr(session, "principals", ()) or ()))
        with mock.patch.object(fb, "owner_open", is_owner):
            owner = client_for(self.backend, "staff:owner")
            ana = client_for(self.backend, "staff:ana")
            # anyone else: refused, nothing kept
            self.assertEqual(ana.post("/api/notebook", json={"text": "x"}).status_code, 403)
            # an empty or secret-looking text: refused with why, nothing kept
            for text in ("   ", "the key is sk-ant-api03-" + "a" * 40):
                with self.subTest(text=text):
                    got = owner.post("/api/notebook", json={"text": text})
                    self.assertEqual(got.status_code, 422, got.text)
                    self.assertTrue(got.json()["error"]["message"])
            self.assertEqual(self.store.all(), [])
            made = owner.post("/api/notebook", json={"text": "Sage keeps one rate per invoice."})
            self.assertEqual(made.status_code, 200, made.text)
            note = made.json()
            self.assertEqual((note["source"], note["status"], note["yours"], note["can_check"]),
                             ("person", "candidate", True, False))
            kept = self.store.get(note["id"])
            self.assertEqual((kept["author"], kept["markings"]),
                             (owner_key, sorted(fb.SENSITIVE)))
            # the writer's own check is kept and counts for nothing, even a dispute
            for holds in (True, False):
                own = owner.post(f"/api/notebook/{note['id']}/check", json={"holds": holds})
                self.assertEqual((own.json()["counted"], own.json()["status"]),
                                 (False, "candidate"))
            plain = owner.post("/api/notebook", json={"text": "BC is the pilot system.",
                                                      "readable_by_all": True}).json()
            self.assertEqual(self.store.get(plain["id"])["markings"], [])
            # a reader without the owner's markings: the plain note only, and its check counts
            listed = ana.get("/api/notebook").json()
            self.assertEqual([n["id"] for n in listed["notes"]], [plain["id"]])
            self.assertNotIn("one rate per invoice", json.dumps(listed))
            self.assertEqual(ana.post(f"/api/notebook/{note['id']}/check",
                                      json={"holds": True}).status_code, 404)
            agreed = ana.post(f"/api/notebook/{plain['id']}/check", json={"holds": True}).json()
            self.assertEqual((agreed["counted"], agreed["status"]), (True, "confirmed"))
            # viewing as someone writes nothing in their name
            with mock.patch.object(nb, "read_only", lambda who: True):
                self.assertEqual(owner.post("/api/notebook", json={"text": "y"}).status_code,
                                 403)
        self.assertEqual(len(self.store.all()), 2)

    def test_ask_receives_counts_for_its_own_checks_without_their_contents(self):
        from operator_api import simple_ask

        ana, ben = reader("staff:ana"), reader("staff:ben")
        note = self.store.add(text="Examples have been reviewed.", source="ask",
                              author=ben.key, markings=[])
        nid = note["id"]
        private = "sample-private"
        seen = [sql_read("sql://abc", "SELECT '" + private + "'"), record_read(private)]
        made = self.notes_tool(ana).call({"action": "check", "id": nid, "holds": True,
                                          "evidence": ["sql://abc", private]}, seen)
        self.assertTrue(made["counted"])
        self.store.check(nid, kind="person", holds=True, by=ana.key)
        self.store.check(nid, kind="run", holds=True, by=ana.key,
                         evidence=[{"kind": "unknown", "value": private}])
        self.store.check(nid, kind="run", holds=True, by=ben.key,
                         evidence=[{"kind": "record", "handle": private}])

        def checks(who):
            tool = next(t for t in simple_ask.ask_tools(self.backend, who)
                        if t.spec["name"] == "plx.notes")
            reply = tool.call({"action": "read"})
            self.assertNotIn(private, json.dumps(reply))
            return reply["notes"][0]["checks"]

        with mock.patch.object(fb, "owner_open", return_value=True):
            mine = checks(ana)
            self.assertEqual(mine[0]["cited_references"], {"sql": 1, "record": 1, "check": 0})
            self.assertEqual(mine[1]["cited_references"], {"sql": 0, "record": 0, "check": 0})
            self.assertIsNone(mine[2]["cited_references"])
            self.assertNotIn("cited_references", mine[3])
            self.assertNotIn("cited_references", checks(ben)[0])
            self.assertNotIn("cited_references", nb.readable(self.backend, ana)[0]["checks"][0])
            ana.session.canary = True
            reply = self.notes_tool(ana).call({"action": "read"})
            self.assertNotIn("cited_references", json.dumps(reply))
        ana.session.canary = False
        self.assertNotIn("cited_references", checks(ana)[0])
        self.assertIsNone(nb._reference_counts(None))

    def test_a_correction_becomes_a_candidate_note_with_its_evidence(self):
        ana = client_for(self.backend, "staff:ana")
        answer_id = asked(ana)
        sent = ana.post("/api/feedback", json={
            "answer_id": answer_id, "rating": -1, "claims": [0],
            "expected": "November revenue is the GL's, credit notes CN266-275 never posted",
            "note": "AR-keyed credit notes are not in the GL"})
        self.assertEqual(sent.status_code, 200, sent.text)
        body = sent.json()
        self.assertIn("notebook", body["stored_in"])
        note = self.store.get(body["note_id"])
        self.assertEqual((note["status"], note["source"], note["feedback_id"]),
                         ("candidate", "correction", body["feedback_id"]))
        self.assertIn("credit notes CN266-275 never posted", note["text"])
        self.assertEqual(note["evidence"][0]["note"], "AR-keyed credit notes are not in the GL")
        self.assertEqual(note["markings"], [])   # the answer was served under none
        # a thumbs up, or a thumbs down with nothing said, writes no note
        for rating, extra in ((1, {}), (-1, {})):
            again = ana.post("/api/feedback", json={"answer_id": asked(ana), "rating": rating,
                                                    **extra}).json()
            self.assertNotIn("notebook", again["stored_in"])
        self.assertEqual(len(self.store.all()), 1)
        # the note is the company's: a colleague reads it
        ben = client_for(self.backend, "staff:ben")
        self.assertEqual([n["id"] for n in ben.get("/api/notebook").json()["notes"]],
                         [note["id"]])

    def test_a_note_citing_restricted_data_is_hidden_from_a_reader_without_it(self):
        self.backend.held_markings = Grants({"staff:fin": frozenset({"finance"})})
        fin, staff = reader("staff:fin", "Fin"), reader("staff:ana")
        # the evidence names purchase_orders.total, finance-marked in this store
        self.backend.notebook_executor = classes(marks={"purchase_orders": {"total": ["finance"]}})
        marked = self.notes_tool(fin).call(
            {"action": "add", "text": "AR-keyed credit notes of 2026-11-04 have no GL posting.",
             "evidence": ["sql://r1"]}, [notes_read(), sql_read("sql://r1")])["note"]
        # the note carries the markings of what its evidence read, not its writer's
        self.assertEqual(self.store.get(marked["id"])["markings"], ["finance"])
        unknown = self.store.add(text="unknown markings", source="seed", author="seed",
                                 markings=None, status="unconfirmed")
        plain = self.store.add(text="BC is the pilot system.", source="seed", author="seed",
                               markings=[], status="confirmed")
        cites = self.store.add(text="This PO's mail says it shipped.", source="ask",
                               author="staff:fin", handles=["mail://fin/1"], markings=[])
        self.backend.feedback_grant = lambda r, h: (
            frozenset(self.backend.held_markings.get(r.key, ())),
            {x: (None if r.key.endswith("fin") else {"reason": "item_refused"}) for x in h})

        def ids(who, query=None):
            return {n["id"] for n in self.notes_tool(who).call(
                {"action": "read", **({"query": query} if query else {})})["notes"]}
        self.assertEqual(ids(staff), {plain["id"]})
        self.assertEqual(ids(fin), {marked["id"], plain["id"], cites["id"]})
        self.assertNotIn(marked["id"], ids(staff, "credit notes GL"))
        # a check of a note the reader may not read: not found, nothing recorded
        got = self.notes_tool(staff).call({"action": "check", "id": marked["id"], "holds": False,
                                           "evidence": ["sql://r2"]}, [sql_read("sql://r2")])
        self.assertEqual(got["error"], "not_found")
        self.assertEqual(self.store.get(marked["id"])["checks"], [])
        # the API and the answer's working read the same way
        ana = client_for(self.backend, "staff:ana")
        listed = ana.get("/api/notebook").json()
        self.assertEqual({n["id"] for n in listed["notes"]} - {plain["id"]}, set())
        self.assertNotIn("no GL posting", json.dumps(listed))
        self.assertEqual(ana.post(f"/api/notebook/{marked['id']}/check",
                                  json={"holds": True}).status_code, 404)
        # a kept answer that used the marked note is withheld from staff when reopened or
        # shared (``kept_turns``); one that used only the plain note is not
        used = lambda *n: {"extras": {"notes": [{"id": x["id"]} for x in n]}}   # noqa: E731
        self.assertTrue(nb.closed(self.backend, staff, used(plain, marked)))
        self.assertFalse(nb.closed(self.backend, staff, used(plain)))
        self.assertFalse(nb.closed(self.backend, fin, used(marked)))
        self.assertTrue(nb.closed(self.backend, fin, {"extras": {"notes": [{"id": "nb-gone"}]}}))
        # undecidable grant: only unmarked notes citing nothing
        self.backend.feedback_grant = mock.Mock(side_effect=RuntimeError("policy down"))
        self.assertEqual(ids(staff), {plain["id"]})
        # the owner (full read) sees every note
        with mock.patch.object(fb, "owner_open", lambda session: True):
            self.assertEqual(ids(staff), {marked["id"], plain["id"], cites["id"], unknown["id"]})

    def test_seeded_notes_load_once_per_key_and_the_answer_shows_what_was_used(self):
        seed = [{"key": "sage-po-outstanding", "text": "Sage keeps only the outstanding amount.",
                 "status": "confirmed", "markings": [],
                 "evidence": [{"kind": "sql", "query": SQL, "found": "5,248 of 5,248"}],
                 "confirmed_by": "a second run re-read it"},
                {"key": "bc-on-hand", "text": "BC's on-hand is 0 for most Sage items.",
                 "status": "unconfirmed", "markings": []}]
        self.assertEqual(self.store.seed(seed, "seed"), {"made": 2, "updated": 0})
        seed[1]["text"] = "BC's item on-hand is 0 for 581 of 816 Sage-stocked items."
        self.assertEqual(self.store.seed(seed, "seed"), {"made": 0, "updated": 2})
        self.assertEqual(sorted(n["status"] for n in self.store.all()),
                         ["confirmed", "unconfirmed"])
        with self.assertRaises(ValueError):   # markings must be said
            self.store.seed([{"key": "k", "text": "t", "status": "confirmed"}], "seed")
        # what the answer's working shows: each note once, with how it was used
        tool = self.notes_tool(reader("staff:ana"))
        read = tool.call({"action": "read", "query": "sage"})
        added = tool.call({"action": "add", "text": "Sage closed POs carry no total.",
                           "evidence": ["sql://r1"]}, [notes_read(), sql_read("sql://r1")])
        events = [{"type": "tool_call", "name": "mcp__plx__plx_notes",
                   "arguments": {"action": "read"}, "result": json.dumps(read)},
                  {"type": "tool_call", "name": "plx.notes",
                   "arguments": {"action": "add"}, "result": added},
                  {"type": "tool_call", "name": "plx.notes", "is_error": True,
                   "arguments": {"action": "read"}, "result": "{}"}]
        shown = nb.shown(events)
        self.assertEqual(sorted((n["used"], n["status"]) for n in shown[:2]),
                         [("read", "confirmed"), ("read", "unconfirmed")])
        self.assertEqual((shown[2]["used"], shown[2]["status"], shown[2]["id"]),
                         ("added", "candidate", added["note"]["id"]))
        from operator_api import models as m
        m.AnswerExtras(why=[], notes=shown)   # the answer's contract holds them
        # every note is read, none cut or repeated, at 1, 10 and 60 more
        for more in (1, 10, 60):
            self.store.seed([{"key": f"n{more}-{i}", "text": f"fact {more} {i}",
                              "status": "unconfirmed", "markings": []} for i in range(more)], "s")
        everything = tool.call({"action": "read"})["notes"]
        self.assertEqual(len(everything), 3 + 71)
        self.assertEqual(len({n["id"] for n in everything}), len(everything))
        self.assertEqual(len(tool.call({"action": "read", "query": "fact"})["notes"]), 71)

    def test_evidence_from_the_live_gate_s_reads_is_accepted_and_foreign_refused(self):
        """Live 12-08: the Ask's plx.notes add refused its own sql:// evidence (nothing
        saved). Through the real gate (``serve_gate``) a plx.sql result does not repeat its
        statement, so the session's events must carry the call's arguments. Its own sql ids
        (bare, a prefix, {{...}}, a row or a column after it, an ``over`` result) and the
        record handles its reads returned are kept; another session's, refused."""
        import io, sys, textwrap, threading
        from operating import agent_session
        own, over = "sql://4a1f0c9e2b7d3a5c6e80", "sql://9d2e7b1a0c4f6e8d3b51"
        answers = {
            "plx.sql": {"result": own, "columns": ["fiscal_year_start"], "views": ["gl_periods"],
                        "profile": {"rows": 1, "exact": True},
                        "rows": [{"cite": own + "#row=0", "cells": ["2025-10-01"]}]},
            "plx.sql_over": {"result": over, "columns": ["n"], "profile": {"rows": 1},
                             "rows": [{"cite": over + "#row=0", "cells": [30]}]},
            "plx.open": {"handle": "bc:sales_invoice/SI-104477", "text": "an invoice"}}
        tmp = Path(self.tmp.name)
        host = tmp / "host.py"
        host.write_text(textwrap.dedent(f"""
            import json, sys
            answers = json.loads({json.dumps(json.dumps(answers))})
            for line in sys.stdin:
                m = json.loads(line)
                if "id" not in m:
                    continue
                if m["method"] == "tools/list":
                    r = {{"tools": [{{"name": "plx.sql"}}, {{"name": "plx.open"}}]}}
                else:
                    p = m["params"]
                    name = p["name"] + ("_over" if p["arguments"].get("over") else "")
                    r = {{"content": [{{"type": "text", "text": json.dumps(answers[name])}}],
                         "isError": False}}
                sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": m["id"], "result": r}}) + "\\n")
                sys.stdout.flush()
        """), encoding="utf-8")
        notes = self.notes_tool(reader("staff:ana"))
        out, replies = io.StringIO(), {}
        done = {n: threading.Event() for n in (2, 3, 4, 5)}

        class Out(io.StringIO):
            def write(self, text):
                for line in text.splitlines():
                    m = json.loads(line)
                    if m.get("id") in done:
                        replies[m["id"]] = m["result"]
                        done[m["id"]].set()
                return out.write(text)

        evidence = [[own], [own[:12]], ["{{%s#row=0.fiscal_year_start}}" % own],
                    [own + "[fiscal_year_start=2025-10-01]"], [over],
                    ["bc:sales_invoice/SI-104477"]]
        foreign = [["sql://ffffffffffffffffffff"], ["{{sql://ffffffffffff#row=0.n}}"],
                   ["bc:sales_invoice/SI-999999"], [own, "sql://ffffffffffffffffffff"]]

        def call(i, args):
            return json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                               "params": {"name": "plx.notes" if i > 4 else
                                          args.pop("_tool"), "arguments": args}}) + "\n"

        def lines():
            yield json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                              "params": {}}) + "\n"
            yield call(2, {"_tool": "plx.sql", "sql": "SELECT min(start) FROM gl_periods"})
            done[2].wait(10)
            yield call(3, {"_tool": "plx.sql", "sql": "SELECT count(*) AS n FROM r",
                           "over": own})
            done[3].wait(10)
            yield call(4, {"_tool": "plx.open", "ref": "bc:sales_invoice/SI-104477"})
            done[4].wait(10)
            yield call(5, {"action": "read", "query": "fiscal year"})
            done[5].wait(10)
            for i, ev in enumerate(evidence + foreign, start=10):
                yield call(i, {"action": "add", "evidence": ev,
                               "text": f"The fiscal year starts in October ({i})."})
        agent_session.serve_gate(["plx.sql", "plx.open", "plx.notes"],
                                 [sys.executable, str(host)], tmp / "refused.jsonl",
                                 stdin=lines(), stdout=Out(), local={"plx.notes": notes})
        got = {m["id"]: json.loads(m["result"]["content"][0]["text"])
               for m in map(json.loads, out.getvalue().splitlines()) if m.get("id", 0) >= 10}
        self.assertEqual(len(got), len(evidence) + len(foreign))
        for i, ev in enumerate(evidence, start=10):
            self.assertTrue(got[i].get("ok"), (ev, got[i]))
        for i, ev in enumerate(foreign, start=10 + len(evidence)):
            self.assertEqual(got[i].get("error"), "refused", (ev, got[i]))
        kept = sorted(self.store.all(), key=lambda n: n["text"])
        self.assertEqual(len(kept), len(evidence))
        self.assertEqual(kept[0]["evidence"][0]["query"], "SELECT min(start) FROM gl_periods")
        over_note = next(n for n in kept if n["evidence"][0].get("result") == over)
        self.assertEqual(over_note["evidence"][0]["query"], "SELECT count(*) AS n FROM r")

    def test_a_session_not_the_persons_own_writes_nothing(self):
        viewing = reader("staff:ana")
        viewing.session.view_as = True
        got = self.notes_tool(viewing).call({"action": "add", "text": "x",
                                             "evidence": ["sql://r1"]}, [sql_read("sql://r1")])
        self.assertEqual(got["error"], "read_only_session")
        self.assertEqual(self.store.all(), [])


if __name__ == "__main__":
    unittest.main()


class PeopleNotes(unittest.TestCase):
    """Notes about a person (the people map): readable by the notebook's rules (the owner all,
    the person and anyone else only what their access opens, the rest counted), judged by that
    person or their manager, and corrected in the person's own words, which outrank."""

    ANA, BOSS, OTHER = ("aaaaaaaa-0000-4000-8000-000000000001",
                        "bbbbbbbb-0000-4000-8000-000000000002",
                        "cccccccc-0000-4000-8000-000000000003")

    def setUp(self):
        Notebook.setUp(self)   # the same notebook, feedback store and guard, none of its tests
        self.oids = {}
        patch = mock.patch.object(nb, "reader_oid",
                                  lambda r: self.oids.get(getattr(r, "key", None)))
        patch.start()
        self.addCleanup(patch.stop)
        self.store.keep_person(self.ANA, name="Ana Lima", manager=self.BOSS)
        own_mail = f"graph-mail://{self.ANA}/m1"
        self.plain = self.store.add(text="Ana raises the purchase orders.", source="activity",
                                    author="people-map", handles=[own_mail], markings=[],
                                    about=self.ANA, supported_at="2026-12-01")
        self.fin = self.store.add(text="Suppliers chase Ana for payments.", source="activity",
                                  author="people-map", handles=[own_mail],
                                  markings=["finance"], about=self.ANA)
        self.store.set_questions(self.ANA, [
            {"question": "Which of my POs are late?", "notes": [self.plain["id"]],
             "handles": [own_mail], "markings": []},
            {"question": "Which payments am I chased for?", "notes": [self.fin["id"]],
             "handles": [own_mail], "markings": ["finance"]}])
        # Ana's mailbox opens to Ana and her manager; nobody else
        self.backend.feedback_grant = lambda r, h: (
            frozenset(self.backend.held_markings.get(r.key, ())),
            {x: (None if r.key.endswith(("ana", "boss")) else {"reason": "item_refused"})
             for x in h})

    def client(self, principal, oid):
        c = client_for(self.backend, principal)
        self.oids[key_of(principal)] = oid
        return c

    def about(self, principal, oid, about=None):
        """``notebook.about_person`` as the reader of ``principal`` (the read the alert
        suggestions and tile suggestions make; the HTTP route no screen called left 12-15)."""
        self.oids[key_of(principal)] = oid
        return nb.about_person(self.backend, reader(key_of(principal)), about or oid)

    def test_each_reader_sees_what_their_access_opens_and_the_rest_is_counted(self):
        mine = self.about("staff:ana", self.ANA)
        self.assertEqual([n["text"] for n in mine["notes"]], ["Ana raises the purchase orders."])
        self.assertEqual(mine["hidden"], 1)    # the finance one: counted, not shown
        self.assertEqual([q["question"] for q in mine["questions"]], ["Which of my POs are late?"])
        self.assertNotIn("chased", json.dumps(mine))
        self.assertTrue(mine["notes"][0]["can_check"])
        theirs = self.about("staff:zed", self.OTHER, self.ANA)
        self.assertEqual((theirs["notes"], theirs["questions"], theirs["hidden"]), ([], [], 2))
        other = self.client("staff:zed", self.OTHER)
        self.assertNotIn("purchase orders", json.dumps(other.get("/api/notebook").json()))
        with mock.patch.object(fb, "owner_open", lambda session: True):
            whole = self.about("staff:zed", self.OTHER, self.ANA)
        self.assertEqual(len(whole["notes"]), 2)
        self.assertFalse(whole["notes"][0]["can_check"])   # the owner reads; Ana judges
        # the routes no screen called are gone (12-15): nothing is served or written there
        self.assertEqual(other.get(f"/api/people/notes?about={self.ANA}").status_code, 404)
        self.assertEqual(other.post("/api/people/notes/correct",
                                    json={"text": "x"}).status_code, 404)

    def test_the_persons_word_outranks_and_their_manager_confirms(self):
        ana = self.client("staff:ana", self.ANA)
        boss = self.client("staff:boss", self.BOSS)
        zed = self.client("staff:zed", self.OTHER)
        nid = self.plain["id"]
        self.backend.feedback_grant = lambda r, h: (frozenset(), {x: None for x in h})
        # a colleague's word is kept but moves nothing; the manager's confirms
        self.assertEqual(zed.post(f"/api/notebook/{nid}/check", json={"holds": True})
                         .json()["status"], "candidate")
        got = boss.post(f"/api/notebook/{nid}/check", json={"holds": True}).json()
        self.assertEqual(got["status"], "confirmed")
        # the person: does not hold, with what is right: their word outranks it
        got = ana.post(f"/api/notebook/{nid}/check",
                       json={"holds": False, "said": "I approve POs; Bo raises them."}).json()
        self.assertEqual((got["status"], got["outranked"]), ("disputed", True))
        notes = self.about("staff:ana", self.ANA)["notes"]
        self.assertEqual(notes[0]["text"], "I approve POs; Bo raises them.")   # heaviest first
        self.assertEqual(notes[0]["source"], "person")
