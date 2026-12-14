"""Feedback on anything: what is attached and stored, who sees it, triage, the eval candidate,
the nightly digest and the per-item signal the watcher and the engine read."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from operating import feedback_signals
from operator_api import feedback as fb
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend

OID = "11111111-2222-4333-8444-555555555555"


def client_for(backend: MockBackend, principal: str) -> TestClient:
    app = create_app(backend, DevAuth(fixture_identity("plx", [principal]), mode="mock"),
                     secure_cookie=False)
    client = TestClient(app, base_url="http://testserver")
    assert client.post("/api/auth/dev-login", json={}).status_code == 200
    return client


def asked(client: TestClient, question: str = "where is PO 90412, is it late") -> str:
    text = client.post("/api/ask", json={"question": question}).text
    last = [b for b in text.strip().split("\n\n") if b.startswith("event: answer")][-1]
    return json.loads(last.split("data: ", 1)[1])["answer_id"]


OTHER = "66666666-7777-4888-8999-aaaaaaaaaaaa"   # a colleague nobody excludes


def Guard(excluded=(OID,)):
    """The real people exclusion (``PeopleExclusion``) naming ``excluded``, with a captured
    directory attached as the mail capture records it: the excluded person's and a
    colleague's addresses, so the tenant's domain is known (never a stand-in guard: one
    whose answers differ from the real one's hid a shown address, CT-T-06)."""
    from integrations.people_exclusion import PeopleExclusion
    guard = PeopleExclusion(list(excluded))
    guard.attach_directory([(OID, "excluded.person@plx.example", []),
                            (OTHER, "ok.person@plx.example", [])])
    return guard


def ids_only(excluded=(OID,)):
    """The exclusion exactly as the API loads it (``operating.pg.permissions
    .load_exclusion``: the object ids of ``PLX_EXCLUDED_PEOPLE_OIDS``, no directory)."""
    from operating.pg.permissions import load_exclusion
    with mock.patch.dict(os.environ, {"PLX_EXCLUDED_PEOPLE_OIDS": ",".join(excluded)}):
        os.environ.pop("PLX_EXCLUDED_PEOPLE_FILE", None)
        return load_exclusion()


class Grants(dict):
    """The fixture's grants by principal: a reader key holds what its principal holds."""
    def get(self, key, default=None):
        return next((v for k, v in self.items() if k in key.split(",")
                     or key.endswith(k)), default)


class FeedbackLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "feedback"
        env = mock.patch.dict(os.environ, {"PLX_FEEDBACK_DIR": str(self.dir),
                                           "PLX_FEEDBACK_ADMINS": "staff:owner"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.backend = MockBackend()
        self.backend.feedback_store = fb.FeedbackStore(self.dir)
        self.addCleanup(self.backend.feedback_store.close)
        self.ana = client_for(self.backend, "staff:ana")
        self.ben = client_for(self.backend, "staff:ben")
        self.owner = client_for(self.backend, "staff:owner")

    def test_the_gap_list_is_shown_to_the_owner_and_admins_only_with_how_often_and_whether_it_is_defined_now(self):
        from operating import gap_list
        listing = Path(self.tmp.name) / "gaps.jsonl"
        with mock.patch.dict(os.environ, {gap_list.ENV: str(listing)}):
            for _ in range(3):
                gap_list.record("measure", "freight_cost_per_kg")
            gap_list.record("view", "no_such_view")
            gap_list.record("measure", "revenue")          # defined: a gap closed since it was asked
            self.assertEqual(self.ana.get("/api/answers/gaps").status_code, 403)
            got = self.owner.get("/api/answers/gaps").json()
        self.assertTrue(got["on"])
        by = {(g["kind"], g["name"]): g for g in got["gaps"]}
        self.assertEqual(by[("measure", "freight_cost_per_kg")]["asked"], 3)
        self.assertFalse(by[("measure", "freight_cost_per_kg")]["defined"])
        self.assertTrue(by[("measure", "revenue")]["defined"])
        self.assertEqual(got["gaps"][0]["name"], "freight_cost_per_kg")      # most asked first
        # off: said, never an empty list read as "no gaps"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(gap_list.ENV, None)
            off = self.owner.get("/api/answers/gaps").json()
        self.assertEqual((off["on"], off["gaps"]), (False, []))

    def test_answer_feedback_attaches_the_answer_and_stays_with_its_reader(self):
        answer_id = asked(self.ana)
        sent = self.ana.post("/api/feedback", json={
            "answer_id": answer_id, "rating": -1, "note": "wrong date; key sk-abcdefghijklmnopqrstuv",
            "expected": "2026-11-20", "claims": [0], "page": "/ask", "app_version": "0.1.0"})
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertIn("feedback_store", sent.json()["stored_in"])
        # another reader can neither rate this answer nor see the entry
        self.assertEqual(self.ben.post("/api/feedback", json={
            "answer_id": answer_id, "rating": 1}).status_code, 404)
        self.assertEqual(self.ben.get("/api/feedback").json()["total"], 0)
        mine = self.ana.get("/api/feedback").json()
        self.assertFalse(mine["all_readers"])
        entry = mine["entries"][0]
        self.assertEqual((entry["kind"], entry["rating"], entry["expected"]),
                         ("answer", -1, "2026-11-20"))
        self.assertTrue(entry["question"] and entry["answer"] and entry["claims"])
        self.assertEqual(entry["flagged"], [0])
        self.assertEqual((entry["served_version"], entry["app_version"]), ("fixture", "0.1.0"))
        self.assertNotIn("sk-abc", entry["note"])
        self.assertNotIn("candidate", entry)   # keys are made offline, never here
        # the admin sees every reader's; readers cannot triage
        every = self.owner.get("/api/feedback").json()
        self.assertTrue(every["all_readers"])
        self.assertTrue(self.owner.get("/api/me").json()["feedback_admin"])
        self.assertFalse(self.ana.get("/api/me").json()["feedback_admin"])
        fid = entry["id"]
        self.assertEqual(self.ana.post(f"/api/feedback/{fid}/status",
                                       json={"status": "fixed"}).status_code, 403)
        done = self.owner.post(f"/api/feedback/{fid}/status", json={"status": "accepted"})
        self.assertEqual(done.json()["status"], "accepted")
        self.assertFalse((self.dir / "eval-candidates.json").exists())
        filtered = self.owner.get("/api/feedback", params={"status": "new"}).json()
        self.assertEqual((filtered["total"], filtered["counts"]["accepted"]), (0, 1))

    def test_a_long_note_and_expected_answer_are_kept_whole_up_to_the_bound(self):
        """Audit #24: a person's note and right answer are kept to 20,000 characters (was
        2,000, cut in the app without saying); past the bound the API refuses, never cuts."""
        whole = ("x " * fb.FEEDBACK_MAX)[:fb.FEEDBACK_MAX - 1] + "z"
        answer_id = asked(self.ana)
        sent = self.ana.post("/api/feedback", json={
            "answer_id": answer_id, "rating": -1, "note": whole, "expected": whole})
        self.assertEqual(sent.status_code, 200, sent.text)
        entry = self.ana.get("/api/feedback").json()["entries"][0]
        self.assertEqual((len(entry["note"]), len(entry["expected"])),
                         (fb.FEEDBACK_MAX, fb.FEEDBACK_MAX))
        self.assertEqual(self.ana.post("/api/feedback", json={
            "answer_id": answer_id, "rating": -1, "note": whole + "y"}).status_code, 422)
        from operator_api import models as mm
        mm.TemplateProposeRequest(text="t" * 100000)   # a long draft is proposed from whole

    def test_a_review_is_asked_for_on_a_wrong_answer_with_the_fix_proposed(self):
        answer_id = asked(self.ana)
        self.assertEqual(self.ana.post("/api/feedback", json={
            "answer_id": answer_id, "rating": 1, "review": True}).status_code, 422)
        self.assertEqual(self.ana.post("/api/feedback", json={
            "answer_id": answer_id, "rating": -1, "expected": "12 Nov", "review": True}).status_code, 200)
        other = asked(self.ana)
        self.assertEqual(self.ana.post("/api/feedback", json={
            "answer_id": other, "rating": -1, "note": "wrong"}).status_code, 200)
        entries = self.ana.get("/api/feedback").json()["entries"]
        self.assertEqual({e["expected"]: e["review_requested"] for e in entries},
                         {"12 Nov": True, None: False})

    def test_item_feedback_suppresses_for_its_reader_and_owner_wrong_for_everyone(self):
        for client, item, verdict in ((self.ana, "gap-1", "not_useful"),
                                      (self.ben, "gap-2", "wrong"),
                                      (self.owner, "gap-3", "wrong"),
                                      (self.ana, "gap-4", "useful")):
            self.assertEqual(client.post("/api/feedback/item", json={
                "item_id": item, "verdict": verdict, "note": "duplicate of yesterday",
                "label": "Late purchase order"}).status_code, 200)
        hide = feedback_signals.suppressor(None)
        ana, ben = "plx:staff:ana", "plx:staff:ben"   # briefing reader keys
        self.assertIn("not useful", hide("gap-1", ana))
        self.assertIsNone(hide("gap-1", ben))
        self.assertIsNotNone(hide("gap-2", ben))
        self.assertIsNone(hide("gap-2", ana))
        self.assertEqual(hide("gap-3", ana), "Marked wrong: duplicate of yesterday")
        self.assertIsNone(hide("gap-4", ana))
        # accepted in triage: everyone's; won't fix: nobody's
        fid = next(e["id"] for e in self.owner.get("/api/feedback").json()["entries"]
                   if e["item_id"] == "gap-2")
        self.owner.post(f"/api/feedback/{fid}/status", json={"status": "accepted"})
        self.assertIsNotNone(feedback_signals.suppressor(None)("gap-2", ana))
        self.owner.post(f"/api/feedback/{fid}/status", json={"status": "wont_fix"})
        self.assertIsNone(feedback_signals.suppressor(None)("gap-2", ben))

    def test_nightly_digest_holds_thumbs_down_and_wrong_alerts(self):
        answer_id = asked(self.ana)
        self.ana.post("/api/feedback", json={"answer_id": answer_id, "rating": -1,
                                             "note": "missed the receipt"})
        self.ana.post("/api/feedback", json={"answer_id": asked(self.ana), "rating": 1})
        self.ben.post("/api/feedback/item", json={"item_id": "w-9", "verdict": "wrong"})
        self.ben.post("/api/feedback/note", json={"kind": "ui", "note": "the list jumps",
                                                  "page": "/late"})
        day = fb.eastern_day(datetime.now(timezone.utc))
        path = self.backend.feedback_store.write_digest(day)
        self.assertEqual(path, self.dir / f"digest-{day.isoformat()}.json")
        digest = json.loads(path.read_text("utf-8"))
        self.assertEqual(digest["counts"]["thumbs_down"], 1)
        self.assertEqual(digest["counts"]["thumbs_up"], 1)
        self.assertEqual([a["item_id"] for a in digest["alerts"]], ["w-9"])
        self.assertEqual(digest["notes"][0]["page"], "/late")
        self.assertTrue(digest["thumbs_down"][0]["reader"].startswith("r-"))
        self.assertNotIn("staff:", json.dumps(digest))
        self.assertNotIn('"expected"', json.dumps(digest))   # only the offline tool carries it
        # 0600 files in a 0700 folder, whatever the umask
        self.assertEqual(self.dir.stat().st_mode & 0o777, 0o700)
        for path in self.dir.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)

    def test_an_existing_open_folder_is_closed_and_files_are_0600(self):
        folder = Path(self.tmp.name) / "open"
        folder.mkdir(mode=0o755)
        old = os.umask(0o002)
        try:
            store = fb.FeedbackStore(folder)
            store.add({"kind": "alert", "reader": "r", "item_id": "i", "verdict": "wrong"})
            store.close()
        finally:
            os.umask(old)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name: p.stat().st_mode & 0o777 for p in folder.iterdir()
                          if p.stat().st_mode & 0o777 != 0o600}, {})

    def test_general_feedback_needs_no_page_or_record(self):
        sent = self.ana.post("/api/feedback/note", json={"note": "the app is slow"})
        self.assertEqual(sent.status_code, 200, sent.text)
        self.ana.post("/api/feedback/note", json={"kind": "general",
                                                  "note": "I wish it could do X"})
        got = self.owner.get("/api/feedback", params={"kind": "general"}).json()
        self.assertEqual(sorted(e["note"] for e in got["entries"]),
                         ["I wish it could do X", "the app is slow"])
        self.assertTrue(all(e["page"] is None and e["object_id"] is None
                            for e in got["entries"]))

    def test_a_note_given_on_an_ask_answer_keeps_its_reference_and_admins_open_it_with_their_own_access(self):
        """12-10 gap: a note sent from Ask was stored with page /ask and nothing else, so
        nobody could tell which answer it meant. The answer on screen is kept as a
        reference (its id, its question and conversation as the server kept them for the
        writer), never its text; the owner and the admins open the conversation through
        the Ask reopen path, decided by their own access."""
        from operator_api import ask_reopen as ar
        from operator_api import work_log as wl
        self.backend.work_log = wl.WorkLog(None, guard=lambda: Guard())
        self.ana = client_for(self.backend, "staff:ana")
        self.ben = client_for(self.backend, "staff:ben")
        self.owner = client_for(self.backend, "staff:owner")
        question = "which suppliers carry a currency surcharge"
        answer_id = asked(self.ana, question)
        cid = self.backend._kept[answer_id]["conversation_id"]
        thread = f"/api/work-log/threads/ask:{cid}"
        # no feedback is about it yet: another reader's chat is not found, even for the owner
        self.assertEqual(self.owner.get(thread).status_code, 404)
        sent = self.ana.post("/api/feedback/note", json={
            "kind": "page", "note": "every supplier is marked surcharge", "page": "/ask",
            "answer_id": answer_id})
        self.assertEqual(sent.status_code, 200, sent.text)
        entry = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertEqual((entry["answer_id"], entry["question"], entry["conversation_id"]),
                         (answer_id, question, cid))
        stored = self.backend.feedback_store.get(sent.json()["feedback_id"])
        self.assertIsNone(stored["answer"])                    # a reference, never a copy
        self.assertEqual(stored["context"]["answer_ref"], "attached")
        # the owner (an admin) opens it; what each turn shows is decided by the owner's
        # own access, as for a share
        opened = self.owner.get(thread)
        self.assertEqual(opened.status_code, 200, opened.text)
        turns = opened.json()["resume"]["turns"]
        self.assertEqual([t["answer"]["answer_id"] for t in turns], [answer_id])
        seen = []

        def closed(reader, _handles, **_kw):
            seen.append(reader.key)
            return ar.SOURCE_CLOSED
        with mock.patch.object(self.backend, "ask_withheld", closed):
            turn = self.owner.get(thread).json()["resume"]["turns"][0]
        self.assertEqual((turn["answer"], turn["withheld"]), (None, ar.SOURCE_CLOSED))
        self.assertTrue(seen and all("staff:owner" in k for k in seen))
        # a reader who is not an admin never opens it
        self.assertEqual(self.ben.get(thread).status_code, 404)

        # another reader's answer id is never attached: the note is kept, the miss is said
        with self.assertLogs("operator_api.feedback", "WARNING"):
            other = self.ben.post("/api/feedback/note", json={
                "kind": "page", "note": "this list is wrong", "answer_id": answer_id})
        kept = self.backend.feedback_store.get(other.json()["feedback_id"])
        self.assertEqual((kept["answer_id"], kept["question"], kept["note"]),
                         (None, None, "this list is wrong"))
        self.assertEqual(kept["context"]["answer_ref"], "not_found")
        self.assertNotIn("conversation_id", kept["context"])

        # after a restart (nothing held in memory) the writer's own kept turn still names it
        self.backend._answers.clear()
        self.backend._kept.clear()
        again = self.ana.post("/api/feedback/note", json={
            "kind": "page", "note": "still wrong", "answer_id": answer_id})
        row = self.backend.feedback_store.get(again.json()["feedback_id"])
        self.assertEqual((row["answer_id"], row["question"], row["context"]["conversation_id"]),
                         (answer_id, question, cid))

    def test_rating_and_its_record_are_one_write(self):
        answer_id = asked(self.ana)
        with mock.patch.object(self.backend, "feedback", side_effect=LookupError("down")), \
                self.assertLogs("operator_api", "ERROR"):
            failed = self.ana.post("/api/feedback", json={"answer_id": answer_id,
                                                          "rating": -1, "expected": "3"})
        # a backend that failed is the server's failure, never "no such answer"
        # (followups-1115: only RecordNotFound is a 404)
        self.assertEqual((failed.status_code, failed.json()["error"]["code"]),
                         (500, "internal"))
        self.assertEqual(self.ana.get("/api/feedback").json()["total"], 0)   # no orphan

    def test_an_admin_reads_another_readers_answer_as_their_markings_allow(self):
        self.backend.held_markings = Grants(
            {"staff:ana": frozenset({"finance", "purchasing_prices"})})
        self.ana.post("/api/feedback", json={"answer_id": asked(self.ana), "rating": -1,
                                             "expected": "$4,821.75", "claims": [0]})
        seen = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertEqual(seen["withheld"], ["finance", "purchasing_prices"])
        self.assertIsNone(seen["answer"])
        self.assertIsNone(seen["expected"])
        self.assertTrue(seen["claims"] and all(c["text"] is None and not c["citations"]
                                               for c in seen["claims"]))
        self.assertTrue(seen["question"])
        # the reader sees their own whole
        mine = self.ana.get("/api/feedback").json()["entries"][0]
        self.assertEqual((mine["expected"], mine["withheld"]), ("$4,821.75", []))
        # an admin holding finance reads it whole
        self.backend.held_markings["staff:owner"] = frozenset({"finance"})
        whole = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertEqual((whole["expected"], whole["withheld"]), ("$4,821.75", []))
        # a citation the admin may not open withholds its claim
        with mock.patch.object(self.backend, "feedback_grant", lambda r, h: (
                frozenset({"finance"}), {x: {"reason": "item_refused"} for x in h})):
            trimmed = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertIn("source", trimmed["withheld"])
        self.assertTrue(all(c["text"] is None for c in trimmed["claims"] if c["i"] == 0))
        # SEC-001: the answer and the expected text say what the withheld claim said
        self.assertEqual((trimmed["answer"], trimmed["expected"]), (None, None))
        claim = self.backend.feedback_store.list(reader=None)[0][0]["context"]["claims"][0]
        with mock.patch.object(self.backend, "feedback_grant", lambda r, h: (
                frozenset({"finance"}), {x: {"reason": "item_refused"} for x in h})):
            body = self.owner.get("/api/feedback").text
        self.assertTrue(claim["text"])
        self.assertNotIn(claim["text"], body)
        self.assertNotIn("4,821.75", body)
        # the owner (full-read grant) reads everything
        del self.backend.held_markings["staff:owner"]
        with mock.patch.object(fb, "owner_open", lambda session: True):
            owner = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertEqual((owner["expected"], owner["withheld"]), ("$4,821.75", []))

    def test_a_narrowed_grant_never_relabels_an_old_answer(self):
        # SEC-008: served under purchasing prices, rated after that marking was removed:
        # the entry keeps the marking it was served under.
        self.backend.held_markings = Grants({"staff:ana": frozenset({"purchasing_prices"})})
        answer_id = asked(self.ana)
        self.backend.held_markings["staff:ana"] = frozenset()
        self.ana.post("/api/feedback", json={"answer_id": answer_id, "rating": 1})
        seen = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertEqual(seen["withheld"], ["purchasing_prices"])
        self.assertIsNone(seen["answer"])
        # an answer kept without its served markings is unknown: read as all
        self.backend._kept[answer_id].pop("markings")
        self.ana.post("/api/feedback", json={"answer_id": answer_id, "rating": 1})
        legacy = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertIsNone(legacy["answer"])

    def test_an_excluded_persons_own_feedback_names_a_colleague(self):
        # no usable exclusion: nobody can be told apart, so nobody is named (fail closed)
        self.ana.post("/api/feedback/note", json={"note": "hidden author"})
        entry = self.owner.get("/api/feedback").json()["entries"][0]
        self.assertEqual(entry["reader_name"], "a colleague")
        stored = self.backend.feedback_store.get(entry["id"])
        self.assertIsNone(stored["reader_name"])
        self.assertNotIn("session_ref", stored["context"])
        # a usable exclusion that does not name the reader: named
        with mock.patch.object(fb, "exclusion", Guard):
            self.ben.post("/api/feedback/note", json={"note": "named author"})
        with mock.patch.object(fb, "exclusion", Guard):   # read with the list loaded too
            named = next(e for e in self.owner.get("/api/feedback").json()["entries"]
                         if e["note"] == "named author")
        self.assertNotEqual(named["reader_name"], "a colleague")
        self.assertTrue(named["reader_name"])
        self.assertTrue(fb.reader_excluded(mock.Mock(
            email="Excluded.Person@plx.example",
            session=mock.Mock(identities=(), principals=())), Guard()))

    def test_a_writer_excluded_since_is_a_colleague_and_a_mention_is_kept(self):
        """SEC-013: a writer excluded since writing is "a colleague" on every read (the
        owner's whole read included). A note that merely names an excluded person is the
        writer's own words: kept whole for every reader and in the nightly digest, whatever
        the list says now."""

        def Nobody():   # the list names someone else when the notes are written
            return Guard(excluded=(OTHER,))
        later = client_for(self.backend, f"staff:{OID}")   # a writer keyed by their object id
        said = f"ask excluded.person@plx.example ({OID}) about PO 90412"
        with mock.patch.object(fb, "exclusion", Nobody):
            self.ana.post("/api/feedback/note", json={"note": said, "page": "/late"})
            later.post("/api/feedback/note", json={"note": "the list jumps", "page": "/"})
            with mock.patch.object(fb, "owner_open", lambda session: True):
                before = self.owner.get("/api/feedback").text
        self.assertIn("excluded.person@plx.example", before)   # not excluded when written
        for guard in (Guard, lambda: None):
            with self.subTest(guard=guard), mock.patch.object(fb, "exclusion", guard), \
                    mock.patch.object(fb, "owner_open", lambda session: True):
                entries = self.owner.get("/api/feedback").json()["entries"]
                self.assertIn(said, [e["note"] for e in entries])
                self.assertEqual(next(e for e in entries if e["note"] == "the list jumps")
                                 ["reader_name"], "a colleague")
                day = fb.eastern_day(datetime.now(timezone.utc))
                digest = json.dumps(self.backend.feedback_store.digest(day))
                self.assertIn("excluded.person@plx.example", digest)
        with mock.patch.object(fb, "exclusion", Guard):
            mine = self.ana.get("/api/feedback").json()["entries"][0]
        self.assertEqual(mine["note"], said)   # their own entry too

    def test_notes_on_a_record_list_by_type_and_page(self):
        self.ana.post("/api/feedback/note", json={
            "kind": "record", "note": "supplier name is old", "page": "/po/90412",
            "object_type": "PurchaseOrder", "object_id": "90412"})
        self.ana.post("/api/feedback/note", json={"kind": "general", "note": "faster please",
                                                  "page": "/"})
        got = self.ana.get("/api/feedback", params={"kind": "record"}).json()
        self.assertEqual([e["object_id"] for e in got["entries"]], ["90412"])
        self.assertEqual(self.ana.get("/api/feedback", params={"page": "/po"}).json()["total"], 1)
        self.assertEqual(self.ana.post("/api/feedback/note", json={"note": ""}).status_code, 422)


class NeverStored(unittest.TestCase):
    def test_secrets_and_excluded_peoples_mailboxes_are_withheld_mentions_kept(self):
        text = (f"mail from excluded.person@plx.example ({OID}) and ok.person@plx.example; "
                "password=hunter2 and vendor@supplier.example")
        out = fb.clean(text, Guard())
        self.assertIn("excluded.person@plx.example", out)
        self.assertIn(OID, out)
        self.assertIn("ok.person@plx.example", out)
        self.assertIn("vendor@supplier.example", out)
        self.assertNotIn("hunter2", out)
        self.assertIsNone(fb.clean_handle(f"graph-mail://{OID}/messages/AAMk", Guard()))
        self.assertIsNone(fb.clean_handle(
            "graph-mail://excluded.person%40plx.example/messages/AAMk", Guard()))
        self.assertEqual(fb.clean_handle("graph-mail://ok.person@plx.example/m/1", Guard()),
                         "graph-mail://ok.person@plx.example/m/1")
        self.assertEqual(fb.clean_handle("bc://plx/purchaseOrders/90412", Guard()),
                         "bc://plx/purchaseOrders/90412")
        # no usable exclusion: a text is kept as written; a handle naming a mailbox is not
        self.assertEqual(fb.clean(f"ask new.hire@plx.example or {OID}", None),
                         f"ask new.hire@plx.example or {OID}")
        self.assertIsNone(fb.clean_handle(f"graph-mail://{OID}/messages/AAMk", None))

    def test_the_exclusion_as_the_api_loads_it_withholds_every_mailbox_it_cannot_decide(self):
        """The guard the API builds (object ids alone) decides no address: a handle naming
        an excluded person's mailbox by address is withheld (CT-T-06); a text naming them
        is kept as written."""
        guard = ids_only()
        said = f"mail excluded.person@plx.example ({OID}), or {OTHER}; vendor@supplier.example"
        self.assertEqual(fb.clean(said, guard), said)
        self.assertIsNone(fb.clean_handle(
            "graph-mail://excluded.person%40plx.example/messages/AAMk", guard))

    def test_a_signed_in_reader_is_decided_by_their_object_id(self):
        """Under the API's guard (object ids alone) a reader's address is undecidable: a
        reader is named when their object id is not excluded, never when it is, and one
        with an address alone is "a colleague" (fail closed)."""
        def reader(oid, email):
            session = mock.Mock(identities=(), principals=("staff:x",), subject_oid=oid)
            return mock.Mock(session=session, email=email, key="staff:x")
        guard = ids_only()
        self.assertFalse(fb.reader_excluded(reader(OTHER, "ok.person@plx.example"), guard))
        self.assertTrue(fb.reader_excluded(reader(OID, "excluded.person@plx.example"), guard))
        self.assertTrue(fb.reader_excluded(reader(None, "ok.person@plx.example"), guard))
        # with the directory: an address that maps to the excluded id excludes, whatever
        # object id the session carries
        self.assertTrue(fb.reader_excluded(reader(OTHER, "excluded.person@plx.example"),
                                           Guard()))
        self.assertFalse(fb.reader_excluded(reader(None, "ok.person@plx.example"), Guard()))
        for broken in (None, ids_only(excluded=("not-an-id",))):
            self.assertTrue(fb.reader_excluded(reader(OTHER, "ok.person@plx.example"),
                                               broken))

    def test_the_product_never_imports_eval_code(self):
        source = Path(fb.__file__).read_text("utf-8")
        for name in ("evals", "scripts.", "cards.json", "live_ops"):
            self.assertNotIn(name, source.replace("scripts.eval_feedback_candidates", ""))


if __name__ == "__main__":
    unittest.main()
