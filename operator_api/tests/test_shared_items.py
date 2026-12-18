"""Shared items (``operator_api.shared_routes``): a shared item never shows a person data
their own access does not allow (the item through its source answer, each figure through its
own), co-editing relays every update to every editor and refuses a reader's, comments notify
only people who can open the item, versions hold every update, the people exclusion refuses.

Ana owns answers ans_1 (a source Ben may read) and ans_2 (Ana's private mail: Ben may not);
the source decision is the backend's ``ask_withheld`` (a fixture here, as in
``test_xlsx_preview_and_ask_share``); everything above it is the real code."""
from __future__ import annotations

import base64
import json
import struct
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from operating.tests.made_testdb import MadeDb
from operator_api import shared_items as si
from operator_api import shared_routes as sr
from operator_api import view_as, work_log as wl
from operator_api.app import create_app
from operator_api.auth import DevAuth, Reader, fixture_identity
from operator_api.mock import MockBackend
from operator_api.tests.test_xlsx_preview_and_ask_share import (
    ANA_OID, BEN_OID, CAROL_OID, EXCLUDED_OID, _make_guard)

ORIGIN = {"origin": "http://testserver"}


def _frame(kind: int, data: bytes) -> bytes:
    return bytes([kind]) + data


class SharedItemsTests(unittest.TestCase):
    # the one store of made things in Postgres (schema made), as the API keeps it
    @classmethod
    def setUpClass(cls) -> None:
        cls.db = MadeDb()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.db.drop()

    def setUp(self) -> None:
        self.db.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="test-shared-items-"))
        self.guard = _make_guard()
        guard = lambda: self.guard  # noqa: E731
        self.backend = MockBackend()
        self.backend.people_guard = guard
        self.backend.work_log = wl.WorkLog(self.tmp / "wl", guard=guard)
        self.backend.shared_items = si.SharedItems(self.db.store(), self.tmp / "shared-items")
        # the upload desk keeps its files in the same one store, as the API's does
        self.backend._made_store = self.backend.shared_items.made
        # the merge stands in for Yjs's (framed concatenation): the bookkeeping is tested
        self.backend.shared_items.merge = lambda us: b"M[" + b"|".join(us) + b"]"
        self.backend.view_as = view_as.ViewAs(
            candidates=lambda: [(ANA_OID, "ana@plx.example", "Ana Ops"),
                                (BEN_OID, "ben@plx.example", "Ben Buyer"),
                                (CAROL_OID, "carol@plx.example", "Carol Finance"),
                                (EXCLUDED_OID, "excluded@plx.example", "Excluded Person")],
            identity=lambda oid, exp: fixture_identity("plx", [f"entra:{oid}"])(),
            excluded=lambda: lambda ident: str(ident).lower() in (EXCLUDED_OID,
                                                                  "excluded@plx.example"),
            audit=view_as.Audit(self.tmp / "audit.jsonl"))

        def ask_withheld(who, handles, *, answer=None, rechecked=None, budget=None,
                         shared_owner_key=None):
            if any("ana-private" in str(h) for h in handles or ()) and ANA_OID not in who.key:
                return "A source of this answer is no longer open to you."
            return None
        self.backend.ask_withheld = ask_withheld
        self.clients = {}
        for name, oid in (("ana", ANA_OID), ("ben", BEN_OID), ("carol", CAROL_OID)):
            ident = fixture_identity("plx", [f"entra:{oid}", f"{name}@plx.example"])
            c = TestClient(create_app(self.backend, DevAuth(ident, mode="mock"),
                                      secure_cookie=False), base_url="http://testserver")
            self.assertEqual(c.post("/api/auth/dev-login", json={}).status_code, 200)
            self.clients[name] = c
        self.ana, self.ben, self.carol = (self.clients[n] for n in ("ana", "ben", "carol"))
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        for aid, handle, text in (("ans_1", "erp://po/100", "PO 100 is open for $4,500."),
                                  ("ans_2", "graph-mail://ana-private/1", "Salary 98,000.")):
            self.backend.work_log.record(
                ana, kind="ask", verb="asked", title=text, thread="ask:conv_1", source="ask",
                source_id=aid, detail={
                    "question": text, "conversation_id": "conv_1", "answer_id": aid,
                    "outcome": "answered", "direct_answer": text,
                    "facts": [{"text": text, "sources": [{"handle": handle, "system": "BC",
                                                          "label": "src"}]}],
                    "cited": [{"about": "rows", "columns": ["n"], "rows": [[text]],
                               "query": "select 1"}]})
        self.ben_key = view_as.key_of(BEN_OID)
        self.carol_key = view_as.key_of(CAROL_OID)

    def tearDown(self) -> None:
        for c in self.clients.values():
            c.close()

    def _doc(self, answer_id="ans_1", seed=b"\x01seed") -> str:
        r = self.ana.post("/api/shared/items", json={
            "kind": "doc", "title": "PO summary", "answer_id": answer_id,
            "seed": base64.b64encode(seed).decode()}, headers=ORIGIN)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["thread"], "ask:conv_1")
        return r.json()["id"]

    def _share(self, item: str, person: str, role: str) -> None:
        r = self.ana.post(f"/api/shared/items/{item}/access",
                          json={"person": person, "role": role}, headers=ORIGIN)
        self.assertEqual(r.status_code, 200, r.text)

    def test_a_made_file_is_served_as_its_own_kind_and_name_assist_documents_too(self) -> None:
        # what a made file is served as comes from its version row, never the upload journal
        # (12-15 review: Assist documents have no journal row and were served as Word files)
        from operating import assist_doc_prep
        ana = self.backend._uploads()
        key = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example").key
        made = {}
        for name, kind, data in (("Margins.xlsx", "xlsx", b"PK xlsx"),
                                 ("Quote.pdf", "pdf", b"%PDF-1.4 q"),
                                 ("Review.pptx", "pptx", b"PK pptx")):
            made[name] = ana.prepare(key, name=name, kind=kind, data=data, target=None)["file_id"]
        assist = assist_doc_prep._keep_made(b"PK assist sheet", "Stock plan.xlsx", "xlsx",
                                            "Stock plan", key, self.backend._made_store)
        made["Stock plan.xlsx"] = assist["file_id"]
        from operating.instruct_files import content_type
        for name, fid in made.items():
            r = self.ana.get(f"/api/instruct/files/{fid}")
            self.assertEqual(r.status_code, 200, (name, r.text))
            self.assertEqual(r.headers["content-type"].split(";")[0],
                             content_type(name.rsplit(".", 1)[1]).split(";")[0], name)
            self.assertIn(f'filename="{name}"', r.headers["content-disposition"])
            self.assertEqual(self.ben.get(f"/api/instruct/files/{fid}").status_code, 404)

    def test_a_microsoft_readers_socket_is_known_by_the_bearer_it_offers(self) -> None:
        # a browser socket carries no Authorization header; a person signed in with Microsoft
        # is known by it alone (12-15 two-person walk: every real person's socket got 4401)
        from starlette.websockets import WebSocketDisconnect
        from operator_api.auth import AuthRequired
        item = self._doc()
        self._share(item, self.ben_key, "edit")

        class Bearer:
            mode = "entra"

            def authenticate(self, headers, cookies):
                scheme, _, tok = (headers.get("authorization") or "").partition(" ")
                if scheme.lower() != "bearer" or tok != "tok-ben":
                    raise AuthRequired("sign_in_required")
                return Reader(fixture_identity("plx", [f"entra:{BEN_OID}", "ben@plx.example"])(),
                              "entra", "Ben Buyer", "ben@plx.example")

            def config(self):
                return {"mode": "entra", "dev_login": False}
        c = TestClient(create_app(self.backend, Bearer(), secure_cookie=False),
                       base_url="http://testserver")
        url = f"/api/shared/items/{item}/sync"
        # a fresh headers dict each time: the test client writes the subprotocols into it
        with c.websocket_connect(url, headers=dict(ORIGIN),
                                 subprotocols=[sr.SUBPROTOCOL, "plx.bearer.tok-ben"]) as ws:
            self.assertEqual(ws.accepted_subprotocol, sr.SUBPROTOCOL)    # never the token
            self.assertEqual(ws.receive_json()["role"], "edit")
        for offered in ([], [sr.SUBPROTOCOL, "plx.bearer.tok-other"]):
            with self.assertRaises(WebSocketDisconnect) as refused:
                with c.websocket_connect(url, headers=dict(ORIGIN), subprotocols=offered) as ws:
                    ws.receive_json()
            self.assertEqual(refused.exception.code, 4401)

    def test_each_figure_is_decided_for_its_viewer_and_strangers_learn_nothing(self) -> None:
        item = self._doc()
        figs = {}
        for aid in ("ans_1", "ans_2"):
            r = self.ana.post(f"/api/shared/items/{item}/figures",
                              json={"answer_id": aid, "part": "table:0"}, headers=ORIGIN)
            self.assertEqual(r.status_code, 201, r.text)
            figs[aid] = r.json()["figure_id"]
        # a part the answer has not, or someone else's answer: refused, never guessed
        self.assertEqual(self.ana.post(f"/api/shared/items/{item}/figures", json={
            "answer_id": "ans_1", "part": "chart:7"}, headers=ORIGIN).status_code, 422)
        self._share(item, self.ben_key, "edit")
        self.assertEqual(self.ben.post(f"/api/shared/items/{item}/figures", json={
            "answer_id": "ans_1", "part": "table:0"}, headers=ORIGIN).status_code, 404)

        got = self.ben.get(f"/api/shared/items/{item}").json()
        self.assertEqual((got["role"], got["withheld"], got["title"]), ("edit", None, "PO summary"))
        self.assertIsNone(got["thread"])          # the owner's chat is the owner's
        shown = self.ben.get(f"/api/shared/items/{item}/figures/{figs['ans_1']}").json()
        self.assertEqual(shown["status"], "shown")
        self.assertEqual(shown["figure"]["rows"], [["PO 100 is open for $4,500."]])
        self.assertNotIn("query", shown["figure"])
        held = self.ben.get(f"/api/shared/items/{item}/figures/{figs['ans_2']}").json()
        self.assertEqual(held, {"status": "withheld", "figure": None,
                                "reason": "A source of this answer is no longer open to you."})
        self.assertNotIn("98,000", str(self.ben.get(
            f"/api/shared/items/{item}/figures/{figs['ans_2']}").content))
        mine = self.ana.get(f"/api/shared/items/{item}/figures/{figs['ans_2']}").json()
        self.assertEqual(mine["status"], "shown")
        # not shared with Carol: every route is the same 404 as no item at all
        for path in ("", "/comments", "/versions", f"/figures/{figs['ans_1']}", "/versions/9"):
            self.assertEqual(self.carol.get(f"/api/shared/items/{item}{path}").status_code, 404)
        self.assertEqual(self.carol.get("/api/shared/items/s_nope").status_code, 404)
        self.assertEqual(self.carol.get("/api/shared/items?scope=shared").json()["items"], [])

    def test_an_item_made_from_a_closed_source_shows_its_viewer_nothing(self) -> None:
        item = self._doc("ans_2", seed=b"\x01Salary 98,000")
        self._share(item, self.ben_key, "edit")
        got = self.ben.get(f"/api/shared/items/{item}").json()
        self.assertEqual(got["withheld"], "A source of this answer is no longer open to you.")
        self.assertEqual({k: v for k, v in got.items() if v not in (None, [], 0)},
                         {"id": item, "title": "Withheld item", "role": "edit",
                          "url": f"/shared/{item}", "withheld": got["withheld"]})
        listed = self.ben.get("/api/shared/items?scope=shared").json()["items"]
        self.assertEqual([(i["id"], i["title"]) for i in listed], [(item, "Withheld item")])
        for path in ("/comments", "/versions", "/versions/1", "/file"):
            r = self.ben.get(f"/api/shared/items/{item}{path}")
            self.assertEqual(r.status_code, 403, path)
            self.assertNotIn(b"98,000", r.content)
        with self.ben.websocket_connect(f"/api/shared/items/{item}/sync", headers=ORIGIN) as ws:
            self.assertEqual(ws.receive_json()["t"], "withheld")
        self.assertEqual(self.ana.get(f"/api/shared/items/{item}").json()["title"], "PO summary")

    def test_live_co_editing_relays_stores_and_refuses_a_reader(self) -> None:
        item = self._doc()
        self._share(item, self.ben_key, "edit")
        self._share(item, self.carol_key, "view")
        url = f"/api/shared/items/{item}/sync"
        with self.ana.websocket_connect(url, headers=ORIGIN) as a, \
                self.ben.websocket_connect(url, headers=ORIGIN) as b, \
                self.carol.websocket_connect(url, headers=ORIGIN) as c:
            for ws, role in ((a, "owner"), (b, "edit"), (c, "view")):
                hello = ws.receive_json()
                self.assertEqual((hello["t"], hello["role"], hello["seq"]), ("hello", role, 1))
                self.assertEqual(ws.receive_bytes(), _frame(1, struct.pack(">Q", 1) + b"\x01seed"))
                self.assertEqual(ws.receive_json()["t"], "synced")
            a.send_bytes(_frame(1, b"ana-typed"))
            # Ben and Carol run on other app processes: caught up from the store
            for ws in (a, b, c):
                self.assertEqual(ws.receive_bytes(), _frame(1, struct.pack(">Q", 2) + b"ana-typed"))
            a.send_bytes(_frame(2, b"ana-cursor"))     # relayed to the others on her process only
            c.send_bytes(_frame(1, b"carol-typed"))
            self.assertEqual(c.receive_json(), {"t": "refused", "reason": "read_only"})
            # an update sent without the socket is stored and relayed like any other; a
            # viewer's is refused
            self.assertEqual(self.carol.post(f"/api/shared/items/{item}/updates", json={
                "update": base64.b64encode(b"x").decode()}, headers=ORIGIN).status_code, 404)
            self.assertEqual(self.ben.post(f"/api/shared/items/{item}/updates", json={
                "update": base64.b64encode(b"ben-http").decode()}, headers=ORIGIN).json(),
                {"seq": 3})
            self.assertEqual(a.receive_bytes(), _frame(1, struct.pack(">Q", 3) + b"ben-http"))
        self.assertEqual([d for _s, d in self.backend.shared_items.updates(item)],
                         [b"\x01seed", b"ana-typed", b"ben-http"])
        # reconnecting with ``since`` gets exactly what was missed
        with self.ben.websocket_connect(url + "?since=1", headers=ORIGIN) as b:
            self.assertEqual(b.receive_json()["seq"], 3)
            self.assertEqual(b.receive_bytes(), _frame(1, struct.pack(">Q", 2) + b"ana-typed"))
            self.assertEqual(b.receive_bytes(), _frame(1, struct.pack(">Q", 3) + b"ben-http"))
        # a foreign origin, a revoked person: refused
        with self.assertRaises(Exception):
            with self.ben.websocket_connect(url, headers={"origin": "http://evil.example"}) as b:
                b.receive_json()
        self.assertEqual(self.ana.delete(f"/api/shared/items/{item}/access/{self.ben_key}",
                                         headers=ORIGIN).status_code, 200)
        with self.assertRaises(Exception):
            with self.ben.websocket_connect(url, headers=ORIGIN) as b:
                b.receive_json()
        versions = self.ana.get(f"/api/shared/items/{item}/versions").json()["versions"]
        self.assertEqual([(v["seq"], v["updates"], v["authors"]) for v in versions],
                         [(3, 3, ["Demo reader"])])
        body = self.ana.get(f"/api/shared/items/{item}/versions/1").content
        self.assertEqual(body, struct.pack(">I", 5) + b"\x01seed")

    def test_comments_notify_only_people_who_can_open_the_item(self) -> None:
        item = self._doc()
        self._share(item, self.ben_key, "comment")
        r = self.ben.post(f"/api/shared/items/{item}/comments", json={
            "body": "@Ana is this the latest? @Carol FYI", "anchor": "{\"rel\":1}",
            "mentions": [view_as.key_of(ANA_OID), self.carol_key]}, headers=ORIGIN)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["not_shared"], ["Carol Finance"])
        ana = self.ana.get("/api/shared/notifications").json()
        kinds = [(n["kind"], n["item_title"], n["snippet"][:4]) for n in ana["notices"]]
        self.assertEqual(kinds, [("mention", "PO summary", "@Ana")])
        self.assertEqual(self.carol.get("/api/shared/notifications").json()["notices"], [])
        self.assertEqual(self.ana.post("/api/shared/notifications/read", json={},
                                       headers=ORIGIN).json()["unread"], 0)
        # a viewer reads comments but cannot add one; nobody edits another's comment
        self._share(item, self.carol_key, "view")
        self.assertEqual(len(self.carol.get(f"/api/shared/items/{item}/comments")
                             .json()["comments"]), 1)
        self.assertEqual(self.carol.post(f"/api/shared/items/{item}/comments", json={
            "body": "hi"}, headers=ORIGIN).status_code, 404)
        cid = r.json()["comments"][0]["id"]
        self.assertEqual(self.ana.patch(f"/api/shared/items/{item}/comments/{cid}", json={
            "body": "changed"}, headers=ORIGIN).status_code, 404)
        self.assertEqual(self.ana.patch(f"/api/shared/items/{item}/comments/{cid}", json={
            "resolved": True}, headers=ORIGIN).json()["comments"][0]["resolved_at"] is None,
            False)
        # too long is refused, never cut
        self.assertEqual(self.ben.post(f"/api/shared/items/{item}/comments", json={
            "body": "x" * (si.COMMENT_MAX + 1)}, headers=ORIGIN).status_code, 422)

    def test_people_exclusion_refuses_and_an_unread_list_pauses_sharing(self) -> None:
        item = self._doc()
        self.assertEqual(self.ana.post(f"/api/shared/items/{item}/access", json={
            "person": view_as.key_of(EXCLUDED_OID), "role": "view"},
            headers=ORIGIN).status_code, 404)
        self._share(item, self.ben_key, "view")
        self.guard = _make_guard(also_excluded=(ANA_OID,))    # the owner is excluded now
        self.assertEqual(self.ben.get(f"/api/shared/items/{item}").status_code, 404)
        self.assertEqual(self.ben.get("/api/shared/items?scope=shared").json()["items"], [])
        self.guard = None                                     # the list cannot be read
        self.assertEqual(self.ben.get(f"/api/shared/items/{item}").status_code, 503)

    def test_link_access_opens_to_colleagues_and_cardinality_holds(self) -> None:
        first = self._doc()
        self.assertEqual(self.carol.get(f"/api/shared/items/{first}").status_code, 404)
        self.assertEqual(self.ana.patch(f"/api/shared/items/{first}", json={
            "link_access": "comment"}, headers=ORIGIN).status_code, 200)
        self.assertEqual(self.carol.get(f"/api/shared/items/{first}").json()["role"], "comment")
        ids = [first]
        self._share(first, self.ben_key, "view")
        for n in (1, 10, 60):
            while len(ids) < n:
                ids.append(self._doc())
                self._share(ids[-1], self.ben_key, "view")
            started = time.monotonic()
            mine = self.ana.get("/api/shared/items?scope=mine").json()
            shared = self.ben.get("/api/shared/items?scope=shared").json()
            self.assertEqual((mine["total"], shared["total"]), (n, n))
            self.assertEqual(sorted(i["id"] for i in shared["items"]), sorted(ids))
            self.assertLess(time.monotonic() - started, 5.0)

    def test_bounds_are_said_and_empty_updates_are_not_stored(self) -> None:
        item = self._doc()
        self._share(item, self.ben_key, "edit")
        url = f"/api/shared/items/{item}/sync"
        old_max, old_item = si.UPDATE_MAX_BYTES, si.ITEM_MAX_BYTES
        si.UPDATE_MAX_BYTES, si.ITEM_MAX_BYTES = 64, 200
        try:
            with self.ben.websocket_connect(url, headers=ORIGIN) as b:
                hello = b.receive_json()
                self.assertEqual(hello["max_update"], 64)
                b.receive_bytes()
                b.receive_json()
                b.send_bytes(_frame(1, b"\x00\x00"))           # changes nothing
                b.send_bytes(_frame(1, b"x" * 65))
                big = b.receive_json()
                self.assertEqual(big["t"], "too_big")
                self.assertIn("at most 0.0 MB", big["message"])
            r = self.ben.post(f"/api/shared/items/{item}/updates", json={
                "update": base64.b64encode(b"y" * 65).decode()}, headers=ORIGIN)
            self.assertEqual(r.status_code, 413)
            for _ in range(3):
                self.ben.post(f"/api/shared/items/{item}/updates", json={
                    "update": base64.b64encode(b"z" * 60).decode()}, headers=ORIGIN)
            r = self.ben.post(f"/api/shared/items/{item}/updates", json={
                "update": base64.b64encode(b"z" * 60).decode()}, headers=ORIGIN)
            self.assertEqual(r.status_code, 413)
            self.assertIn("Ask its owner to start a copy", r.json()["error"]["message"])
        finally:
            si.UPDATE_MAX_BYTES, si.ITEM_MAX_BYTES = old_max, old_item
        self.assertEqual([d for _s, d in self.backend.shared_items.updates(item)],
                         [b"\x01seed", b"z" * 60, b"z" * 60, b"z" * 60])

    def test_compaction_keeps_every_version_point_and_joins_get_head_then_tail(self) -> None:
        store = self.backend.shared_items
        item = self._doc()
        from operating import made_store
        clock = [1000.0]
        real = made_store.now              # the one store's clock
        made_store.now = lambda: clock[0]
        try:
            for i, gap in enumerate([1, 1, 400, 1, 1]):      # two sessions
                clock[0] += gap
                store.append(item, "k", "Ana Ops", f"u{i}".encode())
        finally:
            made_store.now = real
        store.name_version(item, "Draft", "k", "Ana Ops")    # at seq 6
        store.append(item, "k", "Ana Ops", b"u5")            # seq 7, after the name
        before = [v["seq"] for v in store.versions(item)[0]]
        self.assertEqual(store.compact(item, store.merge), 7)
        self.assertEqual(store.updates(item), [])
        self.assertEqual([v["seq"] for v in store.versions(item)[0]], before)
        self.assertEqual(b"".join(store.version_state(item, 6)),
                         b"M[\x01seed|u0|u1]" + b"M[u2|u3|u4]")
        self.assertIsNone(store.version_state(item, 2))      # inside a merged session
        store.append(item, "k", "Ana Ops", b"u6")
        url = f"/api/shared/items/{item}/sync"
        with self.ana.websocket_connect(url, headers=ORIGIN) as a:
            self.assertEqual(a.receive_json()["seq"], 8)
            self.assertEqual(a.receive_bytes(), _frame(1, struct.pack(">Q", 7) + store.history(
                item, 0).__next__()[1]))
            self.assertEqual(a.receive_bytes(), _frame(1, struct.pack(">Q", 8) + b"u6"))
            self.assertEqual(a.receive_json()["t"], "synced")
        # versions come a page at a time and every one is on some page
        seen, before_ = [], None
        while True:
            page = self.ana.get(f"/api/shared/items/{item}/versions", params={
                "limit": 1, **({"before": before_} if before_ else {})}).json()
            seen += [v["seq"] for v in page["versions"]]
            before_ = page["next"]
            if before_ is None:
                break
        self.assertEqual(seen, [v["seq"] for v in store.versions(item)[0]])

    def test_a_revoke_on_another_process_closes_the_socket_and_any_failure_closes_it(self
                                                                                    ) -> None:
        item = self._doc()
        self._share(item, self.ben_key, "edit")
        self._share(item, self.carol_key, "edit")
        url = f"/api/shared/items/{item}/sync"
        from starlette.websockets import WebSocketDisconnect
        with self.ben.websocket_connect(url, headers=ORIGIN) as b:
            for _ in range(3):
                b.receive()
            # Ana's process revokes; Ben's (another app) sees the access epoch move
            self.ana.delete(f"/api/shared/items/{item}/access/{self.ben_key}", headers=ORIGIN)
            with self.assertRaises(WebSocketDisconnect):
                b.receive_bytes()
        shared = self.carol.app.state.shared_items
        with self.carol.websocket_connect(url, headers=ORIGIN) as c:
            for _ in range(3):
                c.receive()
            real = shared.withheld
            shared.withheld = lambda *_a: (_ for _ in ()).throw(RuntimeError("boom"))
            try:
                self.ana.patch(f"/api/shared/items/{item}", json={"title": "Moved"},
                               headers=ORIGIN)
                with self.assertRaises(WebSocketDisconnect):
                    c.receive_bytes()
            finally:
                shared.withheld = real

    def test_awareness_carries_the_session_name_and_only_the_sockets_own_client(self) -> None:
        def update(entries):
            out = sr._put_uvarint(len(entries))
            for client, clock, state in entries:
                text = json.dumps(state).encode()
                out += sr._put_uvarint(client) + sr._put_uvarint(clock) + \
                    sr._put_uvarint(len(text)) + text
            return out
        peer = sr.Peer(None, None, "view", "Ben Buyer")
        got = sr.stamp_awareness(update([(7, 1, {"user": {"name": "Ana Ops", "color": "red;x"},
                                                  "cursor": {"a": 1}}),
                                         (9, 1, {"user": {"name": "Spoof"}})]), peer)
        count, at = sr._uvarint(got, 0)
        client, at = sr._uvarint(got, at)
        _clock, at = sr._uvarint(got, at)
        size, at = sr._uvarint(got, at)
        self.assertEqual((count, client), (1, 7))
        self.assertEqual(json.loads(got[at:at + size]),
                         {"user": {"name": "Ben Buyer", "color": "#6b7280"}, "cursor": {"a": 1}})
        self.assertIsNone(sr.stamp_awareness(update([(9, 2, None)]), peer))
        self.assertIsNone(sr.stamp_awareness(b"\xff\xff", peer))


    def test_two_processes_merging_one_item_never_lose_an_update(self) -> None:
        # a warm switch runs two API processes on one store: B merges while A is merging
        a = self.backend.shared_items
        b = si.SharedItems(self.db.store(), self.tmp / "shared-items")
        item = self._doc()
        for i in range(3):
            a.append(item, "k", "Ana", f"a{i}".encode())
        def a_merge(parts):
            if a_merge.first:          # while A merges, B takes in more and merges it all
                a_merge.first = False
                b.append(item, "k", "Ana", b"b0")
                b.compact(item, lambda ps: b"B[" + b"|".join(ps) + b"]")
            return b"A[" + b"|".join(parts) + b"]"
        a_merge.first = True
        self.assertEqual(a.compact(item, a_merge), 0)      # refused: B merged meanwhile
        got = b"".join(d for _s, d in a.history(item, 0))
        for part in (b"seed", b"a0", b"a1", b"a2", b"b0"):
            self.assertIn(part, got)
        self.assertTrue(got.startswith(b"B["), got)

    def test_a_failing_merge_waits_and_is_alarmed(self) -> None:
        from operating import ops_alarms
        shared = self.ana.app.state.shared_items
        calls = []
        def broken(parts):
            calls.append(1)
            raise RuntimeError("node died")
        shared.merge = broken
        item = self._doc()
        old = si.COMPACT_UPDATES
        si.COMPACT_UPDATES = 2
        try:
            for i in range(6):
                self.ana.post(f"/api/shared/items/{item}/updates", json={
                    "update": base64.b64encode(f"u{i}".encode()).decode()}, headers=ORIGIN)
                shared.compactor.submit(lambda: None).result()   # the queue drains
        finally:
            si.COMPACT_UPDATES = old
        self.assertEqual(len(calls), 1)                         # then it waits
        self.assertEqual(shared.failed[item]["count"], 1)
        (check,) = ops_alarms.shared_merge_checks(self.tmp)
        self.assertEqual((check["name"], check["state"], check["level"]),
                         ("shared_merge", "breach", "high"))
        self.assertEqual(len(self.backend.shared_items.updates(item)), 7)   # nothing lost

    def test_the_merge_runs_with_a_bare_environment(self) -> None:
        import subprocess
        seen = {}
        real = subprocess.run
        def fake(cmd, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(cmd, 0, b"merged", b"")
        subprocess.run = fake
        os_env = {"PLX_WORKBENCH_API_KEY": "secret-value", "PLX_NODE": "/bin/true"}
        import os
        old = {k: os.environ.get(k) for k in os_env}
        os.environ.update(os_env)
        try:
            self.assertEqual(si.yjs_merge([b"x"]), b"merged")
        finally:
            subprocess.run = real
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(set(seen["env"]), {"PATH", "LANG", "NODE_ENV"})
        self.assertTrue(seen["env"]["PATH"].startswith("/bin:"))


    def test_made_by_me_lists_every_file_of_my_own_chats_and_nobody_elses(self) -> None:
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        ben = Reader(session=fixture_identity("plx", [f"entra:{BEN_OID}", "ben@plx.example"])(),
                     mode="mock", display_name="Ben Buyer", email="ben@plx.example")
        desk = self.backend._uploads()
        ids = {}
        for who, n in ((ana, "f_1"), (ana, "f_2"), (ana, "f_3"), (ben, "f_9")):
            ids[n] = desk.prepare(who.key, name=n, kind="docx", data=n.encode(),
                                  target=None)["file_id"]
        # an answer of Ana's names a file kept elsewhere
        # and one kept for Ben only: neither opens for her
        ids["f_gone"] = "f_" + "0" * 24
        ids["f_bens"] = desk.prepare(ben.key, name="b", kind="docx", data=b"bens",
                                     target=None)["file_id"]
        def made(who, aid, conv, handle, files):
            files = [(ids[f], n, k) for f, n, k in files]
            self.backend.work_log.record(
                who, kind="ask", verb="asked", title=f"chat {conv}", thread=f"ask:{conv}",
                source="ask", source_id=aid, detail={
                    "question": "q", "conversation_id": conv, "answer_id": aid,
                    "outcome": "answered", "direct_answer": "a",
                    "facts": [{"text": "a", "sources": [{"handle": handle, "system": "BC",
                                                         "label": "s"}]}],
                    "documents": [{"name": n, "kind": k, "size": 10,
                                   "download_url": f"/api/instruct/files/{f}"}
                                  for f, n, k in files]})
        made(ana, "ans_f1", "conv_f", "erp://po/1", [("f_1", "PO tracker.xlsx", "xlsx"),
                                                    ("f_2", "Review.docx", "docx"),
                                                    ("f_gone", "Quote.pdf", "pdf"),
                                                    ("f_bens", "Bens copy.docx", "docx")])
        made(ana, "ans_f2", "conv_g", "lost://x", [("f_3", "Board.html", "html")])
        made(ben, "ans_b", "conv_b", "erp://po/2", [("f_9", "Bens.xlsx", "xlsx")])
        real = self.backend.ask_withheld
        self.backend.ask_withheld = lambda who, handles, **kw: (
            "A source of this answer is no longer open to you."
            if any("lost://" in h for h in handles or ()) else real(who, handles, **kw))
        shared_id = self.backend.shared_items.create(
            kind="file", title="PO tracker", owner_key=ana.key, owner_name="Ana", owner_ids=[],
            answer_id="ans_f1", thread="ask:conv_f", file_id=ids["f_1"], file_bytes=b"x")["id"]
        got = self.ana.get("/api/shared/made").json()
        self.assertEqual(got["total"], 3)
        rows = {i["file_id"]: i for i in got["items"]}
        self.assertEqual(set(rows), {ids["f_1"], ids["f_2"], ids["f_3"]})   # never Ben's
        # every card listed opens; the two that do not are counted with the reason, no card
        for fid in rows:
            self.assertEqual(self.ana.get(f"/api/instruct/files/{fid}").status_code, 200)
        for fid in (ids["f_gone"], ids["f_bens"]):
            self.assertEqual(self.ana.get(f"/api/instruct/files/{fid}").status_code, 404)
            self.assertEqual(self.ana.get(f"/api/shared/made/{fid}/thumb").status_code, 404)
        self.assertEqual(got["not_kept"], 2)
        # each said as it is (12-15: "31 files ... were not kept" said neither): one the store
        # never held is gone; one it holds for Ben is kept under another account
        self.assertEqual(got["not_kept_reason"],
                         "1 file made in your chats is gone: its contents were never saved, so "
                         "it cannot be opened. The chat that made it is still in Ask. "
                         "1 file made in your chats is kept under another account, so it cannot "
                         "be opened here. The chat that made it is still in Ask.")
        self.assertEqual(rows[ids["f_1"]]["shared_item"], f"/shared/{shared_id}")
        self.assertEqual((rows[ids["f_2"]]["conversation_id"], rows[ids["f_2"]]["kind"]),
                         ("conv_f", "docx"))
        self.assertIsNone(rows[ids["f_2"]]["shared_item"])
        # the listing answers at once: what it has not decided it says so, never "shown";
        # the file's own thumbnail read decides it, and the next listing carries that
        self.assertEqual((rows[ids["f_3"]]["decided"], rows[ids["f_3"]]["withheld"]),
                         (False, None))
        self.assertEqual(rows[ids["f_3"]]["artifact_url"],
                         f"/api/instruct/files/{ids['f_3']}/artifact.html")
        self.assertIsNone(rows[ids["f_2"]]["artifact_url"])
        thumb = self.ana.get(f"/api/shared/made/{ids['f_3']}/thumb?answer=ans_f2").json()
        self.assertEqual(thumb, {"status": "withheld",
                                 "reason": "A source of this answer is no longer open to you."})
        again = {i["file_id"]: i for i in self.ana.get("/api/shared/made").json()["items"]}
        self.assertEqual((again[ids["f_3"]]["decided"], again[ids["f_3"]]["withheld"]),
                         (True, "A source of this answer is no longer open to you."))
        # 12-16: which ones, each with its chat (still opens); undecided: no name or chat
        # title, as an undecided card; never Ben's file's name for a file kept for him
        first = got["gone"]
        self.assertEqual([(g["conversation_id"], g["elsewhere"]) for g in first],
                         [("conv_f", False), ("conv_f", True)])
        for g in first:
            self.assertEqual(g["name"] is None, g["chat_title"] is None)
        self.ana.get(f"/api/shared/made/{ids['f_1']}/thumb?answer=ans_f1")   # decides ans_f1
        later = self.ana.get("/api/shared/made").json()["gone"]
        self.assertEqual(sorted((g["name"], g["chat_title"], g["elsewhere"]) for g in later),
                         [("Bens copy.docx", "chat conv_f", True), ("Quote.pdf", "chat conv_f", False)])
        mine = self.ben.get("/api/shared/made").json()
        self.assertEqual(([i["file_id"] for i in mine["items"]], mine["not_kept"],
                          mine["not_kept_reason"], mine["gone"]), ([ids["f_9"]], 0, None, []))
        # the sidebar's one request for many files decides each as its own thumbnail read
        # does (withheld, or the name), leaves out a file that is not theirs (Ben's, one
        # never saved, an invented id) and reads the door state once, not once per file
        self.ana.app.state.shared_items.decisions._kept.clear()
        self.ana.app.state.shared_items.decisions._marks.clear()
        reads = []
        self.backend._ask_door_mark = lambda who: (reads.append(1), "door-1")[1]
        try:
            ask = [ids["f_1"], ids["f_2"], ids["f_3"], ids["f_bens"], ids["f_gone"],
                   ids["f_9"], "f_" + "1" * 24]
            q = "&".join(f"file={f}" for f in ask + [ids["f_1"]])      # a repeat: said once
            got = self.ana.get(f"/api/shared/made/decided?{q}").json()["items"]
        finally:
            del self.backend._ask_door_mark
        self.assertEqual([i["file_id"] for i in got], [ids["f_1"], ids["f_2"], ids["f_3"]])
        by = {i["file_id"]: i for i in got}
        self.assertEqual((by[ids["f_1"]]["name"], by[ids["f_1"]]["withheld"]),
                         ("PO tracker", None))   # its shared item's title: the library's name for it
        self.assertEqual((by[ids["f_3"]]["name"], by[ids["f_3"]]["withheld"]),
                         (None, "A source of this answer is no longer open to you."))
        self.assertEqual(len(reads), 1)
        self.assertEqual(self.ana.get("/api/shared/made/decided").json(), {"items": []})
        # at most 40 files a request: 40 answer, 41 are refused whole, never cut unsaid
        many = "&".join(f"file=f_{i:024d}" for i in range(40))
        self.assertEqual(self.ana.get(f"/api/shared/made/decided?{many}").status_code, 200)
        self.assertEqual(self.ana.get(f"/api/shared/made/decided?{many}&file=f_{40:024d}").status_code, 422)
        self.assertEqual(self.ben.get(f"/api/shared/made/decided?file={ids['f_1']}").json(),
                         {"items": []})                           # never another person's

    def test_made_by_me_answers_at_once_and_each_card_is_decided_by_its_own_read(self) -> None:
        """The listing decides nothing (it took 1-2.3 s live deciding every answer): at
        N=1/10/60 files it reads the door once, lists every kept file once and marks each
        undecided; each file's thumbnail read then decides its answer (named by the listing,
        no scan of the log), and the next listing gives those decisions."""
        import os
        import types
        from operator_api import ask_answer_cache, thumbs
        from operator_api.backend_ask import AskMixin
        os.environ["PLX_RENDER_CACHE"] = str(self.tmp / "render-n")
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        reads: list[int] = []
        real_resolve = ask_answer_cache.resolve_door_mark
        ask_answer_cache.resolve_door_mark = lambda *a, **k: reads.append(1) or "mark-1"
        self.backend._ask_door_mark = types.MethodType(AskMixin._ask_door_mark, self.backend)
        decided: list[str] = []
        real = self.backend.ask_withheld
        def ask_withheld(who, handles, **kw):
            decided.append(kw.get("answer", {}).get("answer_id"))
            return "A source of this answer is no longer open to you." \
                if any("lost://" in h for h in handles or ()) else None
        self.backend.ask_withheld = ask_withheld
        real_draw, real_scan = thumbs._draw, self.backend.work_log.asks_matching_unchecked
        thumbs._draw = lambda name, kind, data: b"PNG"
        real_mark_s, si.MARK_SECONDS = si.MARK_SECONDS, 600.0   # a slow runner's burst is one
        scans: list[object] = []
        self.backend.work_log.asks_matching_unchecked = \
            lambda *a, **k: scans.append(a) or real_scan(*a, **k)
        desk = self.backend._uploads()
        total = 0
        try:
            for n in (1, 10, 60):
                for i in range(total, total + n):
                    fid = desk.prepare(ana.key, name=f"r{i}.docx", kind="docx",
                                       data=f"r{i}".encode(), target=None)["file_id"]
                    self.backend.work_log.record(
                        ana, kind="ask", verb="asked", title=f"c{i}", thread=f"ask:c{i}",
                        source="ask", source_id=f"a{i}", detail={
                            "question": "q", "conversation_id": f"c{i}", "answer_id": f"a{i}",
                            "outcome": "answered", "direct_answer": "a",
                            "facts": [{"text": "a", "sources": [{
                                "handle": "lost://x" if i % 7 == 0 else f"erp://po/{i}",
                                "system": "BC", "label": "s"}]}],
                            "documents": [{"name": f"r{i}.docx", "kind": "docx", "size": 2,
                                           "download_url": f"/api/instruct/files/{fid}"}]})
                total += n
                reads.clear()
                decided.clear()
                decisions = self.ana.app.state.shared_items.decisions
                decisions._kept.clear()
                decisions._marks.clear()
                said = self.ana.get("/api/shared/made")
                got = said.json()
                # nothing decided for her lately: her door is not even read for the listing
                self.assertEqual(len(reads), 0, n)
                self.assertIn("answers;dur=", said.headers["server-timing"])
                self.assertEqual(decided, [], n)                       # nothing decided here
                self.assertEqual(got["total"], total)
                self.assertEqual(len({i["file_id"] for i in got["items"]}), total)
                self.assertTrue(all(i["decided"] is False and i["withheld"] is None
                                    and i["name"] is None and i["chat_title"] is None
                                    for i in got["items"]), n)
                scans.clear()
                states = {}
                for i in got["items"]:
                    r = self.ana.get(f"/api/shared/made/{i['file_id']}/thumb"
                                     f"?answer={i['answer_id']}")
                    states[i["answer_id"]] = r.json()["status"] if \
                        r.headers["content-type"].startswith("application/json") else "image"
                # each read finds every answer that made its file in the listing's own reduced
                # scan, kept per person (no scan of its own), and the burst reads her door once
                self.assertEqual(scans, [], n)
                self.assertEqual(len(reads), 1, n)
                self.assertEqual(sorted(decided), sorted(f"a{i}" for i in range(total)))
                self.assertEqual({a for a, st in states.items() if st == "withheld"},
                                 {f"a{i}" for i in range(total) if i % 7 == 0})
                again = self.ana.get("/api/shared/made").json()["items"]
                self.assertTrue(all(i["decided"] for i in again))
                self.assertEqual({i["answer_id"] for i in again if i["withheld"]},
                                 {f"a{i}" for i in range(total) if i % 7 == 0})
        finally:
            ask_answer_cache.resolve_door_mark = real_resolve
            del self.backend._ask_door_mark
            self.backend.ask_withheld = real
            thumbs._draw = real_draw
            self.backend.work_log.asks_matching_unchecked = real_scan
            si.MARK_SECONDS = real_mark_s
            os.environ.pop("PLX_RENDER_CACHE", None)

    def test_the_kept_scan_of_her_answers_sees_a_new_file_and_a_hidden_chat_at_once(self
                                                                                  ) -> None:
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        def make(n):
            fid = self.backend._uploads().prepare(ana.key, name=f"k{n}.docx", kind="docx",
                                                  data=f"k{n}".encode(), target=None)["file_id"]
            self.backend.work_log.record(
                ana, kind="ask", verb="asked", title=f"c{n}", thread=f"ask:k{n}", source="ask",
                source_id=f"ak{n}", detail={"question": "q", "conversation_id": f"k{n}",
                                            "answer_id": f"ak{n}", "outcome": "answered",
                                            "direct_answer": "a", "documents": [{
                                                "name": f"k{n}.docx", "kind": "docx", "size": 2,
                                                "download_url": f"/api/instruct/files/{fid}"}]})
            return fid
        first = make(1)
        ids = lambda: {i["file_id"] for i in self.ana.get("/api/shared/made").json()["items"]}
        self.assertEqual(ids(), {first})
        self.assertEqual(ids(), {first})                       # read again: the kept scan
        second = make(2)
        self.assertEqual(ids(), {first, second})               # a new answer: read anew
        self.backend.work_log.hide(ana.key, "ask:k1")
        self.assertEqual(ids(), {second})                      # a hidden chat: gone at once

    def test_a_thumbnail_read_naming_another_answer_still_decides_the_files_own(self) -> None:
        """``answer`` is a hint, never trusted: one of Ben's, an unknown one, or an open answer
        of Ana's that did not make the file falls back to every answer that made it."""
        import os
        from operator_api import thumbs
        os.environ["PLX_RENDER_CACHE"] = str(self.tmp / "render-h")
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        real_draw, real = thumbs._draw, self.backend.ask_withheld
        thumbs._draw = lambda name, kind, data: b"PNG"
        self.backend.ask_withheld = lambda who, handles, **kw: (
            "A source of this answer is no longer open to you."
            if any("lost://" in h for h in handles or ()) else None)
        try:
            fid = self.backend._uploads().prepare(ana.key, name="w.html", kind="html",
                                                  data=b"<p>w</p>", target=None)["file_id"]
            for aid, handle, docs in (
                    ("ans_lost", "lost://x", [{"name": "w.html", "kind": "html", "size": 1,
                                               "download_url": f"/api/instruct/files/{fid}"}]),
                    ("ans_open", "erp://po/1", [])):
                self.backend.work_log.record(
                    ana, kind="ask", verb="asked", title=aid, thread=f"ask:{aid}", source="ask",
                    source_id=aid, detail={"question": "q", "conversation_id": aid,
                                           "answer_id": aid, "outcome": "answered",
                                           "direct_answer": "a", "facts": [{"text": "a",
                                           "sources": [{"handle": handle, "system": "BC",
                                                        "label": "s"}]}], "documents": docs})
            for hint in ("ans_open", "ans_b_unknown", "", "ans_1"):
                self.ana.app.state.shared_items.decisions._kept.clear()
                got = self.ana.get(f"/api/shared/made/{fid}/thumb?answer={hint}").json()
                self.assertEqual(got["status"], "withheld", hint)
        finally:
            thumbs._draw = real_draw
            self.backend.ask_withheld = real
            os.environ.pop("PLX_RENDER_CACHE", None)

    def test_a_thumbnail_is_withheld_when_any_answer_that_made_the_same_bytes_is(self) -> None:
        """Two answers made the same bytes (one file, its id the content's digest); naming the
        open one never bypasses the withheld one."""
        import os
        from operator_api import thumbs
        os.environ["PLX_RENDER_CACHE"] = str(self.tmp / "render-same")
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        real_draw, real = thumbs._draw, self.backend.ask_withheld
        thumbs._draw = lambda name, kind, data: b"PNG"
        self.backend.ask_withheld = lambda who, handles, **kw: (
            "A source of this answer is no longer open to you."
            if any("lost://" in h for h in handles or ()) else None)
        try:
            fid = self.backend._uploads().prepare(ana.key, name="same.html", kind="html",
                                                  data=b"<p>same</p>", target=None)["file_id"]
            for aid, handle in (("ans_open", "erp://po/1"), ("ans_lost", "lost://x")):
                self.backend.work_log.record(
                    ana, kind="ask", verb="asked", title=aid, thread=f"ask:{aid}", source="ask",
                    source_id=aid, detail={"question": "q", "conversation_id": aid,
                                           "answer_id": aid, "outcome": "answered",
                                           "direct_answer": "a", "facts": [{"text": "a",
                                           "sources": [{"handle": handle, "system": "BC",
                                                        "label": "s"}]}], "documents": [{
                                               "name": "same.html", "kind": "html", "size": 11,
                                               "download_url": f"/api/instruct/files/{fid}"}]})
            for hint in ("ans_open", "ans_lost", ""):
                self.ana.app.state.shared_items.decisions._kept.clear()
                got = self.ana.get(f"/api/shared/made/{fid}/thumb?answer={hint}").json()
                self.assertEqual(got["status"], "withheld", hint)
        finally:
            thumbs._draw = real_draw
            self.backend.ask_withheld = real
            os.environ.pop("PLX_RENDER_CACHE", None)

    def test_a_library_mark_never_loses_a_writer_kept_meanwhile(self) -> None:
        """Marks are merged into the item's meta under its row lock: an editor recorded
        after the mark's caller read the item is kept (12-15 review)."""
        from operating import made_store as made
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        fid = self.backend._uploads().prepare(ana.key, name="m.docx", kind="docx",
                                              data=b"mark", target=None)["file_id"]
        store = self.backend.shared_items
        stale = store.made.file_item([ana.key], fid)
        store.made.append(stale["id"], "entra:ben", "Ben", b"\x01ben")
        real = store.made.file_item
        store.made.file_item = lambda keys, f: stale          # the caller's earlier read
        try:
            store.mark_made([ana.key], fid, made_name="m.docx", removed=True)
            store.delete(stale["id"])          # ending its sharing (its owner's file stays)
        finally:
            store.made.file_item = real
        meta = store.made.get(stale["id"])["meta"]
        self.assertIn("entra:ben", meta[made.EDITORS])
        self.assertIsNotNone(meta.get(made.REMOVED))
        self.assertIs(meta.get("shared_item"), False)

    def test_a_made_file_is_renamed_removed_and_put_back_in_its_owners_library_only(self
                                                                                   ) -> None:
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        fid = self.backend._uploads().prepare(ana.key, name="Review.docx", kind="docx",
                                              data=b"review", target=None)["file_id"]
        self.backend.work_log.record(
            ana, kind="ask", verb="asked", title="chat", thread="ask:cr", source="ask",
            source_id="ans_r", detail={"question": "q", "conversation_id": "cr",
                                       "answer_id": "ans_r", "outcome": "answered",
                                       "direct_answer": "a", "documents": [{
                                           "name": "Review.docx", "kind": "docx", "size": 6,
                                           "download_url": f"/api/instruct/files/{fid}"}]})
        url = f"/api/shared/made/{fid}"
        # not hers to mark: Ben's door, an unknown file, an empty change
        self.assertEqual(self.ben.patch(url, json={"name": "Mine now"}, headers=ORIGIN).status_code, 404)
        self.assertEqual(self.ana.patch("/api/shared/made/f_" + "e" * 24,
                                        json={"removed": True}, headers=ORIGIN).status_code, 404)
        self.assertEqual(self.ana.patch(url, json={}, headers=ORIGIN).status_code, 422)
        self.assertEqual(self.ana.patch(url, json={"name": "x" * (si.TITLE_MAX + 1)},
                                        headers=ORIGIN).status_code, 422)
        got = self.ana.patch(url, json={"name": "Q4 review"}, headers=ORIGIN).json()
        self.assertEqual((got["name"], got["made_name"], got["removed"]),
                         ("Q4 review", "Review.docx", False))
        # nothing of it is listed before its answer is decided for her; its thumbnail read
        # decides it and says its name (the renamed one: it is her item's title)
        row = self.ana.get("/api/shared/made").json()["items"][0]
        self.assertEqual((row["decided"], row["name"], row["chat_title"], row["made_name"]),
                         (False, None, None, None))
        from unittest import mock
        from operator_api import thumbs
        with mock.patch.object(thumbs, "thumb", lambda *a: ("pending", None, None)):
            said = self.ana.get(f"{url}/thumb?answer=ans_r")
        self.assertEqual((said.status_code, said.json()["name"]), (202, "Q4 review"))
        row = self.ana.get("/api/shared/made").json()["items"][0]
        self.assertEqual((row["name"], row["made_name"]), ("Q4 review", "Review.docx"))
        self.assertEqual(self.ana.get(f"/api/instruct/files/{fid}").content, b"review")
        self.assertTrue(self.ana.patch(url, json={"removed": True}, headers=ORIGIN).json()["removed"])
        got = self.ana.get("/api/shared/made").json()
        self.assertEqual((got["total"], got["removed"]), (0, 1))
        listed = self.ana.get("/api/shared/made?removed=true").json()["items"]
        self.assertEqual([(i["file_id"], i["removed"]) for i in listed], [(fid, True)])
        self.assertEqual(self.ana.get(f"/api/instruct/files/{fid}").status_code, 200)
        self.ana.patch(url, json={"removed": False, "name": ""}, headers=ORIGIN)
        row = self.ana.get("/api/shared/made").json()["items"][0]
        self.assertEqual((row["name"], row["made_name"], row["removed"]),
                         ("Review.docx", None, False))
        self.assertEqual(self.ben.get("/api/shared/made").json()["total"], 0)

    def test_an_item_shared_with_you_is_yours_as_edited_once_you_write_to_it(self) -> None:
        """"Created or edited" vs "Referenced": known by the writer's key, kept through the
        merge that drops the updates' keys and through a restart."""
        item = self._doc()
        self._share(item, self.ben_key, "edit")
        self._share(item, view_as.key_of(CAROL_OID), "view")
        def edited(client):
            rows = client.get("/api/shared/items?scope=shared").json()["items"]
            return {i["id"]: i["edited_at"] for i in rows}
        self.assertEqual(edited(self.ben), {item: None})
        r = self.ben.post(f"/api/shared/items/{item}/updates",
                          json={"update": base64.b64encode(b"\x01ben").decode()}, headers=ORIGIN)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertIsNotNone(edited(self.ben)[item])
        self.assertEqual(edited(self.carol), {item: None})
        # the listing gives its latest version, so the library can draw its top from it
        rows = self.carol.get("/api/shared/items?scope=shared").json()["items"]
        self.assertEqual([r["seq"] for r in rows], [2])
        store = self.backend.shared_items
        self.assertGreater(store.compact(item, store.merge), 0)   # updates merged away
        self.assertIsNotNone(edited(self.ben)[item])
        # kept on the item in the one store (no table of its own): a store opened again (a
        # restart) knows the same two writers, Ana (her first state) and Ben; nobody else
        owner = store.get(item)["owner_key"]
        from operating import made_store as made
        again = si.SharedItems(self.db.store())
        writers = set(again.made.get(item)["meta"][made.EDITORS])
        self.assertEqual(len(writers), 2)
        self.assertIn(owner, writers)
        (ben_writer,) = writers - {owner}
        self.assertEqual(set(again.edited_by(ben_writer, [item])), {item})
        self.assertEqual(again.edited_by(view_as.key_of(CAROL_OID), [item]), {})

    def test_thumbnails_are_drawn_in_the_background_kept_per_version_and_failures_said(self
                                                                                      ) -> None:
        import os
        from operator_api import thumbs
        os.environ["PLX_RENDER_CACHE"] = str(self.tmp / "render")
        drawn = []
        real = thumbs._draw
        def draw(name, kind, data):
            drawn.append(data)
            if data == b"broken":
                raise RuntimeError("no browser")
            return b"PNG:" + data
        thumbs._draw = draw
        def settle(name, kind, data):
            for _ in range(200):
                got = thumbs.thumb(name, kind, data)
                if got[0] != "pending":
                    return got
                time.sleep(0.02)
            return got
        try:
            self.assertEqual(thumbs.thumb("a.docx", "docx", b"v1")[0], "pending")
            self.assertEqual(settle("a.docx", "docx", b"v1"), ("ready", b"PNG:v1", None))
            self.assertEqual(thumbs.thumb("a.docx", "docx", b"v2")[0], "pending")  # new version
            self.assertEqual(settle("a.docx", "docx", b"v2")[1], b"PNG:v2")
            state, png, why = settle("p.html", "html", b"broken")
            self.assertEqual((state, png), ("none", None))
            self.assertIn("could not be drawn", why)
            self.assertEqual(thumbs.thumb("x.zip", "zip", b"z")[0], "none")
            self.assertEqual(drawn, [b"v1", b"v2", b"broken"])     # each drawn once
        finally:
            thumbs._draw = real
            os.environ.pop("PLX_RENDER_CACHE", None)

    def test_thumbnail_queue_draws_each_file_once_under_concurrent_asks_and_holds_bounded_bytes(
            self) -> None:
        import os
        import threading as th
        from operator_api import thumbs
        os.environ["PLX_RENDER_CACHE"] = str(self.tmp / "render-q")
        drawn: list[bytes] = []
        gate = th.Event()
        real, cap = thumbs._draw, thumbs.QUEUE_BYTES
        def draw(name, kind, data):
            drawn.append(data)
            gate.wait(5)
            return b"PNG:" + data
        thumbs._draw = draw
        try:
            # many readers asking at once while it is drawn and as it finishes: drawn once
            stop = th.Event()
            def ask():
                while not stop.is_set():
                    thumbs.thumb("a.docx", "docx", b"same")
            threads = [th.Thread(target=ask) for _ in range(8)]
            for t in threads:
                t.start()
            time.sleep(0.2)
            gate.set()
            for _ in range(200):
                if thumbs.thumb("a.docx", "docx", b"same")[0] == "ready":
                    break
                time.sleep(0.01)
            time.sleep(0.2)
            stop.set()
            for t in threads:
                t.join()
            self.assertEqual(drawn.count(b"same"), 1)
            # a file that does not fit beside what waits is pending, then drawn when there is room
            gate.clear()
            thumbs.QUEUE_BYTES = 10
            self.assertEqual(thumbs.thumb("b.docx", "docx", b"12345678")[0], "pending")
            self.assertEqual(thumbs.thumb("c.docx", "docx", b"abcdefgh")[0], "pending")
            self.assertNotIn(b"abcdefgh", drawn)                  # not queued beside it
            self.assertEqual(sum(thumbs._RUNNING.values()), 8)
            gate.set()
            for _ in range(300):
                if thumbs.thumb("c.docx", "docx", b"abcdefgh")[0] == "ready":
                    break
                time.sleep(0.01)
            self.assertEqual(thumbs.thumb("c.docx", "docx", b"abcdefgh")[:2], ("ready", b"PNG:abcdefgh"))
            self.assertEqual(drawn.count(b"abcdefgh"), 1)
        finally:
            gate.set()
            thumbs._draw, thumbs.QUEUE_BYTES = real, cap
            os.environ.pop("PLX_RENDER_CACHE", None)

    def test_a_made_files_thumbnail_is_refused_when_its_answer_is_withheld(self) -> None:
        import os
        from operator_api import thumbs
        os.environ["PLX_RENDER_CACHE"] = str(self.tmp / "render-w")
        ana = Reader(session=fixture_identity("plx", [f"entra:{ANA_OID}", "ana@plx.example"])(),
                     mode="mock", display_name="Ana Ops", email="ana@plx.example")
        drawn: list[bytes] = []
        real_draw = thumbs._draw
        thumbs._draw = lambda name, kind, data: drawn.append(data) or b"PNG"
        real = self.backend.ask_withheld
        self.backend.ask_withheld = lambda who, handles, **kw: (
            "A source of this answer is no longer open to you."
            if any("lost://" in h for h in handles or ()) else real(who, handles, **kw))
        try:
            fids = {}
            for aid, handle, body in (("ans_w", "lost://x", b"<p>secret</p>"), ("ans_o", "erp://po/1", b"<p>open</p>")):
                fid = self.backend._uploads().prepare(ana.key, name=f"{aid}.html", kind="html", data=body,
                                                      target=None)["file_id"]
                fids[aid] = fid
                self.backend.work_log.record(ana, kind="ask", verb="asked", title=aid, thread=f"ask:c_{aid}",
                                             source="ask", source_id=aid, detail={
                                                 "question": "q", "conversation_id": f"c_{aid}", "answer_id": aid,
                                                 "outcome": "answered", "direct_answer": "a",
                                                 "facts": [{"text": "a", "sources": [{"handle": handle, "system": "BC", "label": "s"}]}],
                                                 "documents": [{"name": f"{aid}.html", "kind": "html", "size": 5,
                                                                "download_url": f"/api/instruct/files/{fid}"}]})
            # every kept file is drawn as it is kept (server-side, as the file itself is); a
            # withheld answer's picture, title and name are still never served, drawn or not
            import time
            for _ in range(100):
                if thumbs.drawn(b"<p>secret</p>"):
                    break
                time.sleep(0.05)
            self.assertTrue(thumbs.drawn(b"<p>secret</p>"))
            r = self.ana.get(f"/api/shared/made/{fids['ans_w']}/thumb")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"status": "withheld",
                                        "reason": "A source of this answer is no longer open to you."})
            self.assertNotIn(b"secret", r.content)
            self.assertFalse({"x-thumb-name", "x-thumb-title", "x-thumb-tone"} & set(r.headers))
            r = self.ana.get(f"/api/shared/made/{fids['ans_o']}/thumb")
            self.assertTrue(r.status_code == 202 or r.headers["content-type"].startswith("image/png"),
                            (r.status_code, r.text[:80]))                 # an open one is drawn
        finally:
            thumbs._draw = real_draw
            self.backend.ask_withheld = real
            os.environ.pop("PLX_RENDER_CACHE", None)


if __name__ == "__main__":
    unittest.main()
