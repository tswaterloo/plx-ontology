"""Wave 20D tests:
1. (The house workbook and its preview are gone, owner 12-14: a workbook is the model's own,
   ``plx.build_file``; the file viewer reads workbooks in the build sandbox,
   ``operator_api.tests.test_file_viewer``.)
2. General attachment-PDF research guidance in ``ontology_tools_sql_catalog`` and
   ``simple_ask.system_prompt()`` <= 36,000 chars.
3. ACL-safe Ask thread sharing (owner shares -> recipient sees authorized turns +
   unauthorized turns withheld fail-closed by ``kept_turns`` -> revoke returns 404 ->
   non-owner cannot share -> excluded person blocked).
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion
from operating import ontology_tools_sql_catalog as catalog
from operator_api import simple_ask, view_as, work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader, fixture_identity
from operator_api.mock import MockBackend

NS_X = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
EXCLUDED_OID = "11111111-2222-4333-8444-555555555555"
ANA_OID = "20000000-2222-4333-8444-555555555555"
BEN_OID = "21000000-2222-4333-8444-555555555555"
CAROL_OID = "22000000-2222-4333-8444-555555555555"


def _make_guard(also_excluded: tuple[str, ...] = ()) -> PeopleExclusion:
    guard = PeopleExclusion([EXCLUDED_OID, *also_excluded])
    guard.attach_directory([
        (EXCLUDED_OID, "excluded@plx.example", []),
        (ANA_OID, "ana@plx.example", []),
        (BEN_OID, "ben@plx.example", []),
        (CAROL_OID, "carol@plx.example", []),
    ])
    return guard


class AttachmentCatalogGuidanceTests(unittest.TestCase):
    def test_catalog_guides_attachment_pdf_research(self) -> None:
        d = catalog._dictionary()
        sup_about = d["supplier_invoices"]["about"].lower()
        att_about = d["attachments"]["about"].lower()
        self.assertIn("attachments", sup_about)
        self.assertIn("plx.read_document", sup_about)
        self.assertIn("plx.read_document", att_about)
        self.assertIn("bol", sup_about)


class AskThreadSharingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test-ask-share-"))
        self.guard = _make_guard()
        self.backend = MockBackend()
        self.backend.people_guard = lambda: self.guard
        self.backend.work_log = wl.WorkLog(self.tmp / "wl", guard=lambda: self.guard)

        # Configure ViewAs directory with Ana, Ben, Carol, and Excluded Person
        va_dir = view_as.ViewAs(
            candidates=lambda: [
                (ANA_OID, "ana@plx.example", "Ana Ops"),
                (BEN_OID, "ben@plx.example", "Ben Buyer"),
                (CAROL_OID, "carol@plx.example", "Carol Finance"),
                (EXCLUDED_OID, "excluded@plx.example", "Excluded Person"),
            ],
            identity=lambda oid, exp: fixture_identity("plx", [f"entra:{oid}"])(),
            excluded=lambda: lambda ident: (
                str(ident).lower() in (EXCLUDED_OID, "excluded@plx.example")
            ),
            audit=view_as.Audit(self.tmp / "audit.jsonl"),
        )
        self.backend.view_as = va_dir

        self.ana_id = fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])
        self.ben_id = fixture_identity("plx", [f"entra:{BEN_OID}", "ben@plx.example"])
        self.carol_id = fixture_identity("plx", [f"entra:{CAROL_OID}", "carol@plx.example"])
        self.ana_reader = Reader(session=self.ana_id(), mode="mock", display_name="Ana Ops", email="ana@plx.example")
        self.ben_reader = Reader(session=self.ben_id(), mode="mock", display_name="Ben Buyer", email="ben@plx.example")

        # Per-reader source ACL check enforced by kept_turns:
        # "graph-mail://ana-private/1" is ONLY readable by Ana; "erp://po/100" is readable by Ana and Ben.
        def fake_ask_withheld(who: Reader, handles, *, answer=None, rechecked=None, budget=None,
                              shared_owner_key=None):
            for h in handles or ():
                if "ana-private" in str(h) and ANA_OID not in who.key:
                    return "withheld"
            return None

        self.backend.ask_withheld = fake_ask_withheld

        self.ana = TestClient(create_app(self.backend, DevAuth(self.ana_id, mode="mock"), secure_cookie=False),
                              base_url="http://testserver")
        self.ben = TestClient(create_app(self.backend, DevAuth(self.ben_id, mode="mock"), secure_cookie=False),
                              base_url="http://testserver")
        self.carol = TestClient(create_app(self.backend, DevAuth(self.carol_id, mode="mock"), secure_cookie=False),
                                base_url="http://testserver")
        assert self.ana.post("/api/auth/dev-login", json={}).status_code == 200
        assert self.ben.post("/api/auth/dev-login", json={}).status_code == 200
        assert self.carol.post("/api/auth/dev-login", json={}).status_code == 200

        # Seed a 2-turn Ask thread owned by Ana:
        # Turn 1 cites shared ERP source (Ben CAN read); Turn 2 cites Ana's private email (Ben CANNOT read!)
        self.conv_id = "conv_share_test_1"
        self.thread = f"ask:{self.conv_id}"
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="asked",
            title="Show open PO summary",
            thread=self.thread,
            source="ask",
            source_id="ans_1",
            records=[{"object_id": "po:100", "type": "PurchaseOrder", "label": "PO 100"}],
            detail={
                "question": "Show open PO summary",
                "conversation_id": self.conv_id,
                "answer_id": "ans_1",
                "outcome": "answered",
                "latency_ms": 120,
                "direct_answer": "PO 100 is open for $4,500.",
                "facts": [{"text": "PO 100 is open", "sources": [{"handle": "erp://po/100", "system": "BC", "label": "PO 100"}]}],
            },
        )
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="asked",
            title="What did my private inbox say?",
            thread=self.thread,
            source="ask",
            source_id="ans_2",
            records=[{"object_id": "mail:secret", "type": "Email", "label": "Private Mail"}],
            people=["ana@plx.example"],
            detail={
                "question": "What did my private inbox say?",
                "conversation_id": self.conv_id,
                "answer_id": "ans_2",
                "outcome": "answered",
                "latency_ms": 140,
                "direct_answer": "Confidential salary adjustment details.",
                "facts": [{"text": "Private mail", "sources": [{"handle": "graph-mail://ana-private/1", "system": "Email", "label": "Inbox"}]}],
            },
        )

    def test_shared_saved_row_keeps_its_place_and_only_the_owner_can_open_it(self):
        from operator_api.serving import open_url
        row = "sql://" + "1a" * 10 + "#saved=0.0." + "b" * 64
        record = "erp://po/100"
        self.backend.work_log.record(
            self.ana_reader, kind="ask", verb="asked", title="Two sources",
            thread=self.thread, source="ask", source_id="ans_3",
            detail={"question": "Two sources", "conversation_id": self.conv_id,
                    "answer_id": "ans_3", "outcome": "answered", "latency_ms": 110,
                    "direct_answer": "PO 100 is open.", "evidence": [
                        {"handle": row, "system": "Query", "kind": "Saved query row",
                         "title": "Saved query row · PO 100", "open_url": open_url(row),
                         "opens_copy": True, "copy_label": "Saved query row"},
                        {"handle": record, "system": "BC", "kind": "Purchase order",
                         "title": "PO 100", "open_url": open_url(record)}]})
        self.assertEqual(self.ana.post(f"/api/ask/chats/{self.conv_id}/share",
                                      json={"to": view_as.key_of(BEN_OID)}).status_code, 200)

        def cards(client):
            reply = client.get(f"/api/work-log/threads/{self.thread}")
            self.assertEqual(reply.status_code, 200)
            return reply.json()["resume"]["turns"][-1]["answer"]["evidence"]

        shared = cards(self.ben)
        self.assertEqual([c["handle"] for c in shared], [row, record])
        self.assertEqual(shared[0]["title"], "Saved query row · PO 100")
        self.assertFalse(shared[0]["can_open"])
        self.assertIsNone(shared[0]["open_url"])
        self.assertFalse(shared[0]["opens_copy"])
        self.assertIsNone(shared[0]["copy_label"])
        self.assertEqual(shared[1]["open_url"], open_url(record))
        owner = cards(self.ana)
        self.assertEqual(owner[0]["open_url"], open_url(row))
        self.assertIsNot(owner[0].get("can_open"), False)

    def test_full_acl_safe_share_lifecycle(self) -> None:
        ben_key = view_as.key_of(BEN_OID)
        excluded_key = view_as.key_of(EXCLUDED_OID)

        # 1. Before sharing, Ben cannot read Ana's thread
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])

        # 2. Non-owner (Ben) CANNOT share Ana's thread
        carol_key = view_as.key_of(CAROL_OID)
        self.assertEqual(
            self.ben.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": carol_key}).status_code,
            404,
        )

        # 3. Excluded person CANNOT be shared with
        self.assertEqual(
            self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": excluded_key}).status_code,
            404,
        )

        # 4. Owner (Ana) shares thread with Ben with a note
        sh_res = self.ana.post(
            f"/api/ask/chats/{self.conv_id}/share",
            json={"to": ben_key, "note": "Check PO 100 details"},
        )
        self.assertEqual(sh_res.status_code, 200)
        shares = sh_res.json()["shares"]
        self.assertEqual(len(shares), 1)
        self.assertEqual(shares[0]["recipient_key"], ben_key)
        self.assertEqual(shares[0]["note"], "Check PO 100 details")

        # 5. Ben sees thread in /api/ask/shared; Carol still does NOT
        ben_shared = self.ben.get("/api/ask/shared").json()
        self.assertTrue(ben_shared["available"])
        self.assertEqual(len(ben_shared["chats"]), 1)
        self.assertEqual(ben_shared["chats"][0]["conversation_id"], self.conv_id)
        self.assertEqual(ben_shared["chats"][0]["owner_name"], "Ana Ops")
        self.assertEqual(self.carol.get("/api/ask/shared").json()["chats"], [])
        self.assertEqual(self.carol.get(f"/api/work-log/threads/{self.thread}").status_code, 404)

        # 6. Ben reads the shared thread: Turn 1 visible, Turn 2 WITHHELD fail-closed by kept_turns!
        thread_res = self.ben.get(f"/api/work-log/threads/{self.thread}")
        self.assertEqual(thread_res.status_code, 200)
        payload = thread_res.json()
        self.assertEqual(payload["shared_by"]["name"], "Ana Ops")
        self.assertEqual(payload["shared_by"]["note"], "Check PO 100 details")
        turns = payload["resume"]["turns"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0]["answer"]["direct_answer"], "PO 100 is open for $4,500.")
        self.assertIsNone(turns[0]["withheld"])
        # Turn 2 MUST be withheld with answer=None and no secret leaked in payload!
        self.assertIsNone(turns[1]["answer"])
        self.assertTrue(turns[1]["withheld"])
        self.assertNotIn("Confidential salary adjustment", thread_res.text)
        # Private record metadata on withheld event sanitized
        withheld_ev = next(e for e in payload["events"] if e["title"] == "What did my private inbox say?")
        self.assertEqual(withheld_ev["records"], [])
        self.assertEqual(withheld_ev["people"], [])

        # 7. Owner revokes share -> Ben IMMEDIATELY gets 404 (no cache leak) and shared list is empty
        rev = self.ana.delete(f"/api/ask/chats/{self.conv_id}/share/{ben_key}")
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(rev.json()["shares"], [])
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])

    def test_share_works_under_an_exclusion_of_object_ids_alone_and_says_what_went_wrong(self) -> None:
        """Pilot 12-04: the live exclusion is the env list of object ids with no directory
        (``backend_run.view_as_for``: an address put to it raises), so every share 404'd.
        Here both the view-as list and the work log hold that shape: the colleague's object
        id decides, each refusal has its own code, and exclusion still fails closed."""
        import threading

        def ids_only(*oids: str) -> PeopleExclusion:
            return PeopleExclusion([EXCLUDED_OID, *oids])

        self.guard = ids_only()
        self.backend.view_as.excluded = lambda: (lambda v: bool(ids_only().is_excluded(v)))
        with self.assertRaises(Exception):
            ids_only().is_excluded("ben@plx.example")   # the shape: an address is not decided
        ben_key = view_as.key_of(BEN_OID)

        shared = self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key})
        self.assertEqual(shared.status_code, 200, shared.text)
        self.assertEqual([s["recipient_key"] for s in shared.json()["shares"]], [ben_key])
        self.assertEqual(
            [s["recipient_key"] for s in self.ana.get(f"/api/ask/chats/{self.conv_id}/shares").json()["shares"]],
            [ben_key])
        self.assertEqual([c["conversation_id"] for c in self.ben.get("/api/ask/shared").json()["chats"]],
                         [self.conv_id])
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 200)

        # an excluded person and an unknown key: not among the people you can share with
        for to in (view_as.key_of(EXCLUDED_OID), "0" * 20):
            refused = self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": to})
            self.assertEqual(refused.status_code, 404)
            self.assertEqual(refused.json()["error"]["code"], "share_colleague_unavailable")
        # not your conversation: the uniform not found (no colleague is told apart)
        refused = self.ben.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key})
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(refused.json()["error"]["code"], "not_found")

        # a conversation whose first answer is still being written: said so, not "not found"
        gate = threading.Event()
        runs = self.ana.app.state.ask_runs
        runs.start(self.ana_reader.key, "conv_running_1", "Still working?", lambda run: gate.wait(10))
        try:
            refused = self.ana.post("/api/ask/chats/conv_running_1/share", json={"to": ben_key})
            self.assertEqual(refused.status_code, 409)
            self.assertEqual(refused.json()["error"]["code"], "share_still_answering")
            self.assertEqual(self.ana.get("/api/ask/chats/conv_running_1/shares").status_code, 409)
        finally:
            gate.set()

        # Ben excluded later: the share is gone for him and from Ana's list (object id decides)
        self.guard = ids_only(BEN_OID)
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])
        self.assertEqual(self.ana.get(f"/api/ask/chats/{self.conv_id}/shares").json()["shares"], [])

    def test_p0_long_withheld_turn_non_asked_events_excluded_recipient_and_p1_hardening(self) -> None:
        ben_key = view_as.key_of(BEN_OID)
        # P0 #4: >300-char withheld question + failed + rated events on the same thread
        long_q = ("What did my private inbox say about executive bonus allocations? " * 8).strip()
        self.assertGreater(len(long_q), 300)
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="asked",
            title=long_q[:300],
            thread=self.thread,
            source="ask",
            source_id="ans_long_secret",
            records=[{"object_id": "mail:exec", "type": "Email", "label": "Executive Bonus Mail"}],
            people=["ana@plx.example"],
            detail={
                "question": long_q,
                "conversation_id": self.conv_id,
                "answer_id": "ans_long_secret",
                "outcome": "answered",
                "latency_ms": 110,
                "direct_answer": "Top secret executive bonus table.",
                "facts": [{"text": "Exec mail", "sources": [{"handle": "graph-mail://ana-private/2", "system": "Email", "label": "Exec"}]}],
            },
        )
        # Owner's failed prompt and rated feedback event MUST NOT leak to recipient!
        self.backend.work_log.record(
            self.ana_reader,
            kind="ask",
            verb="failed",
            title="Failed private prompt draft",
            thread=self.thread,
            source="ask",
            detail={"question": "Failed private prompt draft"},
        )
        self.backend.work_log.record(
            self.ana_reader,
            kind="note",
            verb="rated",
            title="Private feedback note",
            thread=self.thread,
            source="ask",
            detail={"rating": "down", "note": "Private feedback note"},
        )

        # Share with Ben
        self.assertEqual(
            self.ana.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key}).status_code,
            200,
        )
        res = self.ben.get(f"/api/work-log/threads/{self.thread}")
        self.assertEqual(res.status_code, 200)
        payload = res.json()
        # Non-asked events (failed, rated) completely absent
        verbs = {e["verb"] for e in payload["events"]}
        self.assertEqual(verbs, {"asked"})
        self.assertNotIn("Failed private prompt draft", res.text)
        self.assertNotIn("Private feedback note", res.text)
        self.assertNotIn("Top secret executive bonus table", res.text)
        self.assertNotIn("Executive Bonus Mail", res.text)
        # >300-char withheld event stripped by seq (NOT truncated title match!)
        long_ev = next(e for e in payload["events"] if e["title"].startswith("What did my private inbox say about executive"))
        self.assertEqual(long_ev["records"], [])
        self.assertEqual(long_ev["people"], [])
        self.assertIsNone(long_ev["source_id"])

        # P1 #2: Non-owner gets uniform 404 for existing vs nonexistent colleague (no enumeration oracle)
        r_valid = self.carol.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": ben_key})
        r_missing = self.carol.post(f"/api/ask/chats/{self.conv_id}/share", json={"to": "nobody@plx.example"})
        self.assertEqual(r_valid.status_code, 404)
        self.assertEqual(r_missing.status_code, 404)
        self.assertEqual(r_valid.json(), r_missing.json())
        # Invalid thread ID on GET /shares returns 404
        self.assertEqual(self.ana.get("/api/ask/chats/bad%20id!/shares").status_code, 404)

        # P1 #2: Group/role principal in session.principals does NOT match personal shares
        group_id = fixture_identity("plx", [f"entra:{CAROL_OID}", f"group:{BEN_OID}", f"role:{ben_key}"])
        group_client = TestClient(create_app(self.backend, DevAuth(group_id, mode="mock"), secure_cookie=False),
                                  base_url="http://testserver")
        assert group_client.post("/api/auth/dev-login", json={}).status_code == 200
        self.assertEqual(group_client.get("/api/ask/shared").json()["chats"], [])
        self.assertEqual(group_client.get(f"/api/work-log/threads/{self.thread}").status_code, 404)

        # P1 #3: Recipient posting /api/ask with shared conversation_id forks to a fresh conversation_id
        ask_res = self.ben.post("/api/ask", json={"question": "Follow up question", "conversation_id": self.conv_id})
        self.assertEqual(ask_res.status_code, 200)
        import json as _json
        forked_cid = None
        for line in ask_res.text.splitlines():
            if line.startswith("data: "):
                try:
                    ev = _json.loads(line[6:])
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("conversation_id"):
                    forked_cid = ev["conversation_id"]
        self.assertTrue(forked_cid)
        self.assertNotEqual(forked_cid, self.conv_id)
        # Original shared thread remains readable as Ana's shared thread
        still_shared = self.ben.get(f"/api/work-log/threads/{self.thread}")
        self.assertEqual(still_shared.status_code, 200)
        self.assertEqual(still_shared.json()["shared_by"]["name"], "Ana Ops")

        # P0 #5: Excluded recipient fail-closed even when share row already exists in SQLite
        self.guard = _make_guard(also_excluded=(BEN_OID,))
        self.backend.people_guard = lambda: self.guard
        self.assertEqual(self.ben.get(f"/api/work-log/threads/{self.thread}").status_code, 404)
        self.assertEqual(self.ben.get("/api/ask/shared").json()["chats"], [])

    def test_p1_sql_backed_shared_turn_rechecked_under_recipient_door_without_stubbing_ask_withheld(self) -> None:
        import contextlib
        from types import MethodType, SimpleNamespace as NS
        from unittest import mock as umock
        from operator_api import ask_queries as aq, ask_reopen as ar, backend as be

        sql_handle = "sql://" + "ab" * 10
        stmt = "SELECT customer, sum(amount_due) AS owed FROM customer_balances GROUP BY customer"
        cols = ["customer", "owed"]
        rows = [["Acme Co", "1200.50"], ["North Supply", "800.00"]]

        state_dir = self.tmp / "sql_reopen"
        state_dir.mkdir(parents=True, exist_ok=True)
        sql_reads: list[tuple[str, str]] = []

        def run_reads(reader, fn, **kw):
            def call(tool, args):
                sql_reads.append((reader.key, args.get("sql", "")))
                if BEN_OID in reader.key:
                    return {"columns": cols, "rows": [{"cells": r} for r in rows]}
                # Carol is restricted from customer_balances
                return {"error": {"code": "forbidden", "message": "denied"}}

            return fn(NS(_call=call))

        fake = NS(
            state_dir=state_dir,
            reads=NS(run=run_reads),
            _ask_door_mark=lambda reader: "same-mark",
            feedback_grant=lambda reader: None,
            agent_ask=NS(serves=lambda s: False),
            _original_reads=lambda reader: contextlib.nullcontext(),
        )
        for name in ("ask_withheld", "_host_opens"):
            setattr(fake, name, MethodType(getattr(be.WorkspaceBackend, name), fake))

        # Owner Ana saves a SQL result with door_mark="same-mark"
        store = aq.store_for(fake)
        assert store is not None
        store.put({
            "rid": aq.rid_of(sql_handle),
            "at": "2026-12-03T12:00:00Z",
            "reader": self.ana_reader.key,
            "door_mark": "same-mark",
            "answer_id": "ans_sql_1",
            "about": "Customer balances",
            "statement": stmt,
            "columns": cols,
            "rows": rows,
            "records": len(rows),
        })

        carol_reader = Reader(session=self.carol_id(), mode="mock", display_name="Carol Finance", email="carol@plx.example")

        with (
            umock.patch.object(ar, "keeps_out", lambda b, r, s: True),
            umock.patch.object(ar, "full_reader", lambda b, r: False),
        ):
            # 1. Without shared_owner_key, Ben cannot open Ana's saved SQL handle
            self.assertIsNotNone(fake.ask_withheld(self.ben_reader, [sql_handle]))
            # 2. With shared_owner_key=Ana's key, Ben's OWN door is re-checked (NOT short-circuited by owner's door_mark!)
            sql_reads.clear()
            self.assertIsNone(fake.ask_withheld(self.ben_reader, [sql_handle], shared_owner_key=self.ana_reader.key))
            self.assertEqual(len(sql_reads), 1)
            self.assertEqual(sql_reads[0][0], self.ben_reader.key)
            # 3. Carol (unauthorized for customer_balances) has the SQL-backed turn WITHHELD fail-closed!
            sql_reads.clear()
            reason = fake.ask_withheld(carol_reader, [sql_handle], shared_owner_key=self.ana_reader.key)
            self.assertIsNotNone(reason)
            self.assertEqual(len(sql_reads), 1)
            self.assertEqual(sql_reads[0][0], carol_reader.key)


if __name__ == "__main__":
    unittest.main()
