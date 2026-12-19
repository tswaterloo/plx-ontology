"""Saved-question tiles (``operator_api.tiles``): a tile's answer is the Ask model's, asked as
its reader off the request path, ONLY when the person asks (adds it or presses Ask again:
owner 12-09); their own pinned answer is shown whatever their door mark unless a re-read
positively shows a loss; a shared tile's recipient keeps the strict check; never another
reader's answer. Evidence: isolated-fixture."""
from __future__ import annotations

import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating.saved_tiles import TileStore
from operator_api import ask_answer_cache as cache_mod
from operator_api import tiles
from operator_api.simple_ask import SimpleRun

A, B = "employee:" + "a" * 8, "employee:" + "b" * 8


def mark(value: str) -> str:
    return cache_mod._canonical_mark(value)


class _Answer:
    def __init__(self, text: str, **kw):
        self.direct_answer = text
        self.instruction = None
        self.prepared = kw.get("prepared", [])
        self.drafts = []
        self.documents = []
        self.assistant_unavailable = None
        self._dump = {"direct_answer": text, "freshness": {"as_of": "2026-12-08T15:00:00Z"},
                      "cited": [{"about": "invoices", "query": "SELECT ...", "records": 3}],
                      "working": ["total = 10 + 20 = 30, from invoices"], "charts": []}

    def model_dump(self, **_kw):
        return dict(self._dump)


class Harness:
    def __init__(self, test: unittest.TestCase):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        cache_mod.CACHE.clear()
        test.addCleanup(cache_mod.CACHE.clear)
        self.marks = {"view:invoices": "v1", "view:purchase_orders": "p1",
                      cache_mod.STORE_SOURCE: "s1"}
        self.doors = {A: "door-a", B: "door-b"}
        self.asked: list[tuple[str, str, bool]] = []
        self.reads = {"default": ["invoices"]}
        self.prepare = False
        self.move_during: dict[str, str] = {}
        self.settings: list = []
        self.tile_runs: list = []   # each run's ``tile`` (the card's choice asked for)
        self.during = None   # called while a run is out (a person acting meanwhile)
        harness = self

        class Asker:
            def _watermarks(self, wanted):
                return {w: harness.marks.get(w) for w in wanted}

            def _door_mark(self, session):
                return harness.doors.get(session.key)

            def _comms_scope(self, session):
                return {"k": session.key}

        far = int(time.time()) + 3600
        self.backend = SimpleNamespace(
            data_dir=Path(tmp.name), agent_ask=Asker(), reader_mode="entra",
            known_readers=lambda: {"a" * 8: {"ref": "1" * 64, "exp": far},
                                   "b" * 8: {"ref": "2" * 64, "exp": far}},
            revoked=lambda ref: False,
            identity_for=lambda oid, exp: self.session("employee:" + oid),
            work_log=SimpleNamespace(guard=lambda: SimpleNamespace(unavailable=None)),
            ask=self.ask)
        self.store = TileStore(self.backend.data_dir)
        for target, value in (
                ("operator_api.tiles.Reader", self.reader),
                ("operator_api.ask_share_routes.recipient_identities",
                 lambda backend, who: ({who.key}, set())),
                ("operator_api.feedback.person_excluded", lambda guard, values: False)):
            patch = mock.patch(target, value)
            patch.start()
            test.addCleanup(patch.stop)
        # a tile is only what a person added (owner 12-09): the catalogue's revenue question
        # these tests ask is A's own tile under a fixed id (REV), shared with B so B asks it
        # as B
        rev = next(q["question"] for q in tiles.catalogue()["questions"]
                   if tiles.default_id(q["id"]) == "d-revenue")
        with self.store._db() as conn:
            conn.execute("INSERT INTO tiles VALUES (?, ?, ?, ?, ?)",
                         (REV, A, rev, "home", time.time()))
        self.store.share(A, REV, recipient_key=B, recipient_email="", recipient_name="B",
                         recipient_oid="b" * 8, owner_name="A")

    @staticmethod
    def session(key: str, **kw):
        return SimpleNamespace(key=key, subject_oid=key.split(":", 1)[1],
                               view_as=kw.get("view_as", False), canary=False)

    @staticmethod
    def reader(session, mode="entra", name="", email=None):
        return SimpleNamespace(key=session.key, session=session, display_name=name, email=email)

    def who(self, key: str, **kw):
        return self.reader(self.session(key, **kw))

    def ask(self, reader, request, *, cache=None, quiet=False, run_settings=None, tile=False):
        self.asked.append((reader.key, request.question, quiet))
        self.tile_runs.append(tile)
        if self.during is not None:
            during, self.during = self.during, None
            during()
        self.settings.append(run_settings)
        views = self.reads.get(request.question, self.reads["default"])
        kw = dict(reader_key=reader.key, door_mark=self.doors[reader.key],
                  asker=self.backend.agent_ask, backend=self.backend, reader=reader)
        hit, _ = cache.get("k:" + reader.key + request.question, **kw)
        before = {f"view:{v}": cache_mod._canonical_mark(self.marks[f"view:{v}"])
                  for v in views}   # as the run's pre-run snapshot holds them
        ran = SimpleRun(text=f"answer {len(self.asked)} for {reader.key}", agent_text="",
                        unverified=[], events=[{"type": "tool_call", "name": "plx.sql",
                                                "arguments": {"sql": "SELECT 1"},
                                                "result": {"views": views, "rows": []}}],
                        seconds=0.0, stopped=False, failure=None)
        self.marks.update(self.move_during)
        cache.put("k:" + reader.key + request.question, ran=ran, before_marks=before,
                  comms_ok=True, **kw)
        yield "status", None
        yield "answer", _Answer(ran.text, prepared=["x"] if self.prepare else [])

    def board(self, who):
        return {t["id"]: t for t in tiles.board(self.backend, who)["tiles"]}


REV = "t00000000000000ae"   # an own tile id (TileStore.add: "t" + 16 hex)


class Tiles(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {tiles.MODEL_ENV: "", tiles.EFFORT_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        self.h = Harness(self)
        self.a = self.h.who(A)
        for kept in (tiles._UNSETTLED, tiles._DECIDED):
            kept.clear()
            self.addCleanup(kept.clear)

    def ask(self, who, *ids):
        """The person asks (adds the tile or presses Ask again): ``TileStore.ask``."""
        q = {t["id"]: t["question"] for t in self.h.board(who).values()}
        return [self.h.store.ask(who.key, who.session.subject_oid, i, q[i], "first")
                for i in ids]

    def look(self, who, *ids):
        """The app says the tiles are on screen (the frozen app's ``tilesSeen``)."""
        return self.client(who).post("/api/tiles/seen", json={"ids": list(ids)})

    def client(self, who):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from fastapi.responses import JSONResponse
        from operator_api.errors import UserFacing
        app = FastAPI()
        app.add_exception_handler(UserFacing, lambda _r, e: JSONResponse(
            {"code": e.code}, status_code=e.status))
        tiles.install(app, self.h.backend, lambda: who)
        return TestClient(app)

    def test_the_person_asking_asks_once_as_them_off_the_request_path_and_pins_working(self):
        face = self.h.board(self.a)[REV]
        # never asked: said plainly, never "being worked out" (the app shows that for new,
        # wanted, asking and withheld with no text)
        self.assertEqual((face["status"], face["text"], face["note"]),
                         ("failed", None, tiles._NOT_ASKED))
        self.assertEqual(self.look(self.a, REV).json(), {"wanted": 0})   # a look asks nothing
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked, [])
        self.ask(self.a, REV)
        self.assertEqual(self.h.board(self.a)[REV]["status"], "wanted")   # in flight: said
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        key, question, quiet = self.h.asked[0]
        self.assertEqual((key, quiet), (A, True))
        self.assertEqual(self.h.tile_runs, [True])   # the model chooses how the card shows it
        self.assertNotRegex(question, re.compile(r"select|sum\(|measure_", re.I))
        face = self.h.board(self.a)[REV]
        self.assertEqual((face["status"], face["text"]), ("ready", f"answer 1 for {A}"))
        self.assertEqual(face["as_of"], "2026-12-08T15:00:00Z")
        held = self.h.store.answer(A, REV)
        self.assertEqual(held["marks"], {"view:invoices": mark("v1")})   # only what it read
        opened = tiles._face(self.h.board(self.a)[REV], held, tiles._door(self.h.backend, self.a),
                             full=True)
        # people never see a statement or the figure checker's lines (owner 12-09,
        # ``ask_plain``); the pinned answer keeps both for its reads again
        self.assertIsNone(opened["working"]["queries"][0]["query"])
        self.assertEqual(opened["working"]["figures"], [])
        self.assertEqual(held["answer"]["cited"][0]["query"], "SELECT ...")
        self.assertEqual(held["answer"]["working"], ["total = 10 + 20 = 30, from invoices"])
        self.assertEqual([s["label"] for s in opened["working"]["sources"]], ["invoices"])

    def test_no_run_without_the_persons_ask_whatever_moves(self):
        # owner 12-09: "only recompute when the person asks"
        from operator_api import ask_reopen
        c = self.client(self.a)
        self.assertEqual(c.post("/api/tiles", json={"question": "Which POs are late?"}
                                ).status_code, 200)   # added: asked once
        mine = next(t["id"] for t in self.h.board(self.a).values() if t["kind"] == "mine"
                    and t["id"] != REV)
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        c.put("/api/tiles/freshness", json={"freshness": "live"})   # kept, asks nothing
        self.assertEqual(c.get("/api/tiles").json()["freshness"], "live")
        self.h.marks["view:invoices"] = "v2"                         # its data moved
        held = self.h.store.answer(A, mine)
        old_look = {k: v for k, v in held["answer"].items() if k != "tile_look"}
        with self.h.store._db() as conn:                             # made for an old card
            conn.execute("UPDATE answers SET answer = ? WHERE reader = ? AND tile_id = ?",
                         (json.dumps(old_look), A, mine))
        self.h.backend.ask_withheld = lambda *a, **k: ask_reopen.UNREAD
        self.h.doors[A] = "door-a-moved"                             # its door moved
        for _ in range(3):
            self.look(self.a, mine, REV)
            got = c.get("/api/tiles").json()
            c.get(f"/api/tiles/{mine}")
            tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        face = next(t for t in got["tiles"] if t["id"] == mine)
        self.assertEqual((face["status"], face["text"]), ("ready", f"answer 1 for {A}"))
        # rows wanted for reasons the person did not give (left from before the rule) go
        # back to what they hold, unasked, and are never shown as being worked out
        for why in ({"why": "data", "moved": ["view:invoices"]}, {"why": "access", "door": "x"},
                    {"why": "look"}, {"why": "first"}, {"why": "data", "retried": True}, {}):
            with self.subTest(why=why):
                self.h.store.want(A, mine, why)
                self.assertEqual(self.h.board(self.a)[mine]["status"], "ready")
                self.assertEqual(tiles.run_due(self.h.backend).get("not_asked"), 1)
                self.assertEqual(self.h.store.answer(A, mine)["status"], "ready")
        self.h.store.ask(A, "a" * 8, REV, self.h.board(self.a)[REV]["question"], "first")
        self.h.store.want(A, REV, {"why": "data"})   # a never-answered row wanted by a look
        tiles.run_due(self.h.backend)
        face = self.h.board(self.a)[REV]
        self.assertEqual((face["status"], face["note"]), ("failed", tiles._NOT_ASKED))
        self.assertEqual(len(self.h.asked), 1)
        # the person presses Ask again: asked, in full, once
        self.assertEqual(c.post(f"/api/tiles/{mine}/again").status_code, 200)
        self.assertEqual(self.h.board(self.a)[mine]["status"], "wanted")
        tiles.run_due(self.h.backend)
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 2)
        self.assertEqual(self.h.board(self.a)[mine]["text"], f"answer 2 for {A}")

    def test_a_moved_door_and_a_slow_reread_show_the_owners_answer_and_ask_nothing(self):
        # 12-09 live loop: the owner's late-PO tile under a moved door mark, its re-read too
        # slow (insight_too_slow): withheld, re-asked for "access" ($1.06, 128 s), pinned,
        # withheld again on the next move, re-asked... the owner never saw an answer
        from operator_api import ask_reopen
        self.ask(self.a, REV)
        tiles.run_due(self.h.backend)
        pinned_as_of = self.h.store.answer(A, REV)["as_of"]
        unsettled = (ask_reopen.UNREAD, ask_reopen.UNDECIDED, ask_reopen.NOT_KEPT,
                     ask_reopen.UPDATING)
        for n, why in enumerate(unsettled):
            with self.subTest(why=why):
                self.h.backend.ask_withheld = lambda *a, _w=why, **k: _w
                self.h.doors[A] = f"door-a-moved-{n}"
                for _ in range(3):
                    face = self.h.board(self.a)[REV]
                    self.assertEqual((face["status"], face["text"], face["as_of"]),
                                     ("ready", f"answer 1 for {A}", pinned_as_of))
                    tiles.run_due(self.h.backend)
                self.assertEqual(len(self.h.asked), 1)
        # the recheck raises (cannot be decided at all) or the door cannot be read: shown
        self.h.backend.ask_withheld = mock.Mock(side_effect=TimeoutError("slow"))
        self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer 1 for {A}")
        self.h.doors[A] = None
        out = tiles.board(self.h.backend, self.a)
        self.assertEqual({t["id"]: t["text"] for t in out["tiles"]}[REV], f"answer 1 for {A}")
        self.assertEqual(out["note"], tiles._DOOR_UNREAD)
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        # decided open: shown and held under the live mark
        self.h.doors[A] = "door-a-open"
        self.h.backend.ask_withheld = lambda *a, **k: None
        self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer 1 for {A}")
        self.assertEqual(self.h.store.answer(A, REV)["door_mark"],
                         tiles._door(self.h.backend, self.a))

    def test_only_a_positive_loss_withholds_and_only_ask_again_asks(self):
        from operator_api import ask_reopen
        self.ask(self.a, REV)
        tiles.run_due(self.h.backend)
        c = self.client(self.a)
        # (last: a decision that is none of ours, e.g. instruction_withheld's "withheld",
        # is a closed source, never shown as unsettled)
        for n, why in enumerate((ask_reopen.SOURCE_CLOSED, ask_reopen.REFUSED,
                                 ask_reopen.MOVED, "withheld")):
            with self.subTest(why=why):
                self.h.backend.ask_withheld = lambda *a, _w=why, **k: _w
                self.h.doors[A] = f"door-a-narrower-{n}"
                face = self.h.board(self.a)[REV]
                self.assertIsNone(face["text"])
                self.assertEqual(face["status"], "failed")   # not "being worked out"
                self.assertIn(ask_reopen.reason(why), face["note"])
                opened = c.get(f"/api/tiles/{REV}").json()
                self.assertIsNone(opened["text"])
                self.assertNotIn("answer", opened)
                tiles.run_due(self.h.backend)
                self.assertEqual(len(self.h.asked), 1 + n)   # nothing asked by the loss
                c.post(f"/api/tiles/{REV}/again")             # the person asks
                self.assertEqual(self.h.board(self.a)[REV]["status"], "wanted")
                tiles.run_due(self.h.backend)
                self.assertEqual(len(self.h.asked), 2 + n)
                self.h.backend.ask_withheld = lambda *a, **k: self.fail("same mark: no re-read")
                self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer {2 + n} for {A}")

    def test_a_slow_recheck_never_holds_the_page_and_its_decision_is_taken_next_look(self):
        # 12-18 walk: Insights a skeleton for 23.5 s while four own tiles were re-read under
        # a moved door on a busy Postgres (all four "not settled": shown anyway)
        import threading
        import time as _time
        from operator_api import ask_reopen
        self.ask(self.a, REV)
        b = self.h.who(B)
        self.ask(b, REV)
        tiles.run_due(self.h.backend)
        release = threading.Event()
        reads = []

        def slow(*_a, **_k):
            reads.append(1)
            release.wait(10)
            return ask_reopen.SOURCE_CLOSED
        self.h.backend.ask_withheld = slow
        self.h.doors[A] = "door-a-slow"
        with mock.patch.object(tiles, "RECHECK_WAIT_SECONDS", 0.2):
            began = _time.monotonic()
            face = self.h.board(self.a)[REV]
            again = self.h.board(self.a)[REV]       # a second look while it is read: one read
            took = _time.monotonic() - began
        self.assertLess(took, 2.0)
        # not decided yet: the reader's own answer shown, as an unsettled one is
        self.assertEqual((face["status"], face["text"]), ("ready", f"answer 1 for {A}"))
        self.assertEqual(again["text"], f"answer 1 for {A}")
        self.assertEqual(len(reads), 1)
        release.set()
        for _ in range(100):
            if not tiles._RUNNING:
                break
            _time.sleep(0.02)
        # decided in the background: a positive loss, taken by the next look, never read again
        face = self.h.board(self.a)[REV]
        self.assertIsNone(face["text"])
        self.assertEqual(face["status"], "failed")
        self.assertIn(ask_reopen.reason(ask_reopen.SOURCE_CLOSED), face["note"])
        self.assertEqual(len(reads), 1)
        # a shared tile's recipient: nothing shown while its re-check runs (fail closed)
        release.clear()
        reads.clear()
        self.h.backend.ask_withheld = lambda *a, **k: (release.wait(10), None)[1]
        self.h.doors[B] = "door-b-slow"
        with mock.patch.object(tiles, "RECHECK_WAIT_SECONDS", 0.2):
            shared = [t for t in tiles.board(self.h.backend, b)["tiles"] if t["kind"] == "shared"]
        self.assertTrue(shared)
        for t in shared:
            self.assertIsNone(t["text"])
        release.set()

    def test_a_shared_tile_seen_by_its_recipient_keeps_the_strict_recheck(self):
        from operator_api import ask_reopen
        b = self.h.who(B)
        self.ask(b, REV)
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.board(b)[REV]["text"], f"answer 1 for {B}")
        for n, why in enumerate((ask_reopen.UNREAD, ask_reopen.UNDECIDED,
                                 ask_reopen.SOURCE_CLOSED)):
            with self.subTest(why=why):
                self.h.backend.ask_withheld = lambda *a, _w=why, **k: _w
                self.h.doors[B] = f"door-b-moved-{n}"
                face = self.h.board(b)[REV]
                self.assertEqual((face["kind"], face["text"], face["status"]),
                                 ("shared", None, "failed"))
                self.assertTrue(face["note"])
                self.assertIsNone(self.client(b).get(f"/api/tiles/{REV}").json()["text"])
        self.h.doors[B] = None
        self.h.backend.ask_withheld = lambda *a, **k: None
        self.assertIsNone(self.h.board(b)[REV]["text"])   # access unread: not shown
        self.h.doors[B] = "door-b-open"
        self.assertEqual(self.h.board(b)[REV]["text"], f"answer 1 for {B}")   # decided open
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)

    def test_a_run_decides_a_door_not_held_and_a_failed_run_waits_for_ask_again(self):
        # 12-09 live: the runner's door was not decided ahead; it is decided once on the
        # runner's thread. A run that fails is said on the tile and asked again only when
        # the person presses Ask again (never on a look)
        decided: list = []
        door_now = {"ok": True}

        def decide_now(reader):
            decided.append(reader.key)
            if door_now["ok"]:
                self.h.doors[reader.key] = "door-a"
        self.h.backend.doors = SimpleNamespace(decide_now=decide_now)
        self.h.doors[A] = None
        self.ask(self.a, REV)
        tiles.run_due(self.h.backend)
        self.assertEqual((len(self.h.asked), decided), (1, [A]))
        self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer 1 for {A}")
        c = self.client(self.a)
        self.h.doors[A], door_now["ok"] = None, False   # cannot be decided: fails closed
        c.post(f"/api/tiles/{REV}/again")
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        held = self.h.store.answer(A, REV)
        self.assertIn("could not be checked", held["note"])
        self.assertEqual(held["status"], "ready")       # the earlier answer stays
        self.h.doors[A], door_now["ok"] = "door-a", True
        boom = mock.Mock(side_effect=RuntimeError("boom"))
        self.h.backend.ask = boom
        c.post(f"/api/tiles/{REV}/again")
        tiles.run_due(self.h.backend)
        for _ in range(4):
            self.look(self.a, REV)
            tiles.run_due(self.h.backend)
        self.assertEqual(boom.call_count, 1)            # never retried by a look
        self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer 1 for {A}")
        self.h.backend.ask = self.h.ask
        c.post(f"/api/tiles/{REV}/again")
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer 2 for {A}")

    def test_another_session_of_the_person_never_asks(self):
        # 12-09 live: a walk session's look re-asked the owner's tile every two minutes
        asker = self.h.backend.agent_ask
        asker._door_mark = lambda session: ("door-walk" if getattr(session, "service", None)
                                            else self.h.doors.get(session.key))
        walk = self.h.reader(SimpleNamespace(key=A, subject_oid=A.split(":", 1)[1],
                                             view_as=False, canary=False, service="ops_walk"))
        self.ask(self.a, REV)
        tiles.run_due(self.h.backend)
        for _ in range(5):
            self.look(walk, REV)
            self.h.board(walk)
            tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        own = self.h.board(self.a)[REV]
        self.assertEqual((own["text"], own["note"]), (f"answer 1 for {A}", None))

    def test_an_answer_with_no_card_shows_its_words_and_no_table_picked_from_it(self):
        self.ask(self.a, REV)
        tiles.run_due(self.h.backend)
        held = self.h.store.answer(A, REV)
        held["answer"] = {**held["answer"], "direct_answer": "7 open POs are late.",
                          "blocks": [{"kind": "table", "columns": ["PO"], "rows": [["PO1"]],
                                      "total": 37}]}
        for presentation in (None, {"refused": "unbound", "left_off": []}):
            held["answer"]["presentation"] = presentation
            face = tiles._face(self.h.board(self.a)[REV], held,
                               tiles._door(self.h.backend, self.a))
            self.assertEqual(face["text"], "7 open POs are late.")
            self.assertEqual(face["presentation"], presentation)
            self.assertNotIn("printed_table", face)

    def test_tile_runs_use_their_own_model_and_effort_when_set_and_never_feed_the_ask_cache(self):
        self.assertIsNone(tiles.run_settings({}))
        self.assertEqual(tiles.run_settings({tiles.MODEL_ENV: "claude-sonnet-5-5",
                                             tiles.EFFORT_ENV: "high"}),
                         ("claude-sonnet-5-5", "high"))
        self.assertEqual(tiles.run_settings({tiles.MODEL_ENV: "not a model!",
                                             tiles.EFFORT_ENV: "nonsense"})[1:],
                         tiles.run_settings({tiles.MODEL_ENV: "x-y"})[1:])
        with mock.patch.dict("os.environ", {tiles.MODEL_ENV: "claude-sonnet-5-5",
                                            tiles.EFFORT_ENV: "high"}):
            self.ask(self.a, REV)
            tiles.run_due(self.h.backend)
        self.assertEqual(self.h.settings, [("claude-sonnet-5-5", "high")])
        self.assertEqual(len(cache_mod.CACHE), 0)
        self.assertEqual(self.h.board(self.a)[REV]["status"], "ready")

    def test_data_that_moves_during_the_run_keeps_the_old_mark(self):
        self.ask(self.a, REV)
        self.h.move_during = {"view:invoices": "v9"}
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.store.answer(A, REV)["marks"], {"view:invoices": mark("v1")})

    def test_view_as_shows_no_answer_and_asks_nothing(self):
        self.ask(self.a, REV)
        tiles.run_due(self.h.backend)
        viewing = self.h.who(A, view_as=True)
        out = tiles.board(self.h.backend, viewing)
        self.assertTrue(all(t["text"] is None for t in out["tiles"]))
        self.assertEqual(out["note"], tiles._VIEWING_AS)
        self.assertEqual(self.client(viewing).post(f"/api/tiles/{REV}/again").status_code, 422)
        self.assertEqual(self.h.store.wanted(), [])

    def test_a_shared_tile_shares_the_question_and_each_reader_gets_their_own_answer(self):
        mine = self.h.store.add(A, "Which of my suppliers are slowest?", "home")
        self.h.store.share(A, mine["id"], recipient_key=B, recipient_email="", recipient_name="B",
                           recipient_oid="b" * 8, owner_name="A")
        b = self.h.who(B)
        self.ask(self.a, mine["id"])
        tiles.run_due(self.h.backend)
        self.assertIsNone(self.h.board(b)[mine["id"]]["text"])   # never A's answer
        self.assertEqual(self.h.board(b)[mine["id"]]["kind"], "shared")
        self.look(b, mine["id"])
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)                    # B's look asks nothing
        self.client(b).post(f"/api/tiles/{mine['id']}/again")   # B asks
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked[-1][0], B)
        self.assertEqual(self.h.board(b)[mine["id"]]["text"], f"answer 2 for {B}")
        self.assertEqual(self.h.board(self.a)[mine["id"]]["text"], f"answer 1 for {A}")
        self.h.store.unshare(A, mine["id"], B)
        self.assertNotIn(mine["id"], self.h.board(b))

    def test_a_run_that_died_with_its_process_is_asked_again_when_the_runner_starts(self):
        # the person's ask is not lost to a restart mid-run
        self.ask(self.a, REV)
        row = self.h.store.wanted()[0]
        self.assertTrue(self.h.store.claim(row))
        self.assertEqual(self.h.store.wanted(), [])
        self.assertFalse(self.h.store.ask(A, "a" * 8, REV, row["question"], "asked"))
        self.h.backend._tiles_thread = None
        with mock.patch.object(tiles.threading, "Thread") as thread:
            tiles.start(self.h.backend)
        thread.return_value.start.assert_called_once()
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        self.assertEqual(self.h.board(self.a)[REV]["status"], "ready")

    def test_a_changed_question_is_asked_for_the_editor_and_a_default_becomes_theirs(self):
        client = self.client(self.a)
        b = self.h.who(B)
        mine = self.h.store.add(A, "Which orders are late?", "home")
        self.h.store.share(A, mine["id"], recipient_key=B, recipient_email="", recipient_name="B",
                           recipient_oid="b" * 8, owner_name="A")
        self.ask(self.a, mine["id"])
        self.ask(b, mine["id"])
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 2)
        got = client.patch(f"/api/tiles/{mine['id']}", json={"question": "Which POs are late?"})
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["id"], mine["id"])
        # every answer to the old words goes; the editor's new words are asked (they asked),
        # the colleague's is theirs to ask
        self.assertIsNone(self.h.store.answer(B, mine["id"]))
        tiles.run_due(self.h.backend)
        self.assertEqual([k for k, _q, _ in self.h.asked[2:]], [A])
        self.assertEqual(self.h.asked[-1][1], "Which POs are late?")
        self.assertEqual(self.h.board(b)[mine["id"]]["note"], tiles._NOT_ASKED)
        # an offered (default) question becomes the reader's own question
        offered = next(t for t in self.h.board(self.a).values() if t["kind"] == "default")
        got = client.patch(f"/api/tiles/{offered['id']}",
                           json={"question": "Revenue this quarter?"})
        self.assertEqual(got.status_code, 200, got.text)
        board = self.h.board(self.a)
        self.assertNotIn(offered["id"], board)
        self.assertEqual(board[got.json()["id"]]["question"], "Revenue this quarter?")
        self.assertEqual(board[got.json()["id"]]["kind"], "mine")
        # the question changed while a run on the old words was out (review 12-08): that
        # answer is never pinned to the new words; the new words are asked next
        tiles.run_due(self.h.backend)
        mine2 = self.h.store.add(A, "Which suppliers are late?", "home")
        self.ask(self.a, mine2["id"])
        before = len(self.h.asked)
        self.h.during = lambda: client.patch(f"/api/tiles/{mine2['id']}",
                                             json={"question": "Which carriers are late?"})
        with self.assertLogs("operator_api.tiles", "INFO") as said:
            tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked[before][1], "Which suppliers are late?")
        self.assertTrue(any("question changed" in line for line in said.output))
        face = self.h.board(self.a)[mine2["id"]]
        self.assertIsNone(face["text"])
        self.assertEqual(face["question"], "Which carriers are late?")
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked[-1][1], "Which carriers are late?")
        self.assertEqual(self.h.board(self.a)[mine2["id"]]["status"], "ready")
        # empty words and someone else's tile are refused
        self.assertEqual(client.patch(f"/api/tiles/{mine['id']}", json={"question": " "}
                                      ).status_code, 422)
        theirs = self.h.store.add(B, "Theirs?", "home")
        self.assertEqual(client.patch(f"/api/tiles/{theirs['id']}", json={"question": "x"}
                                      ).status_code, 404)

    def test_a_question_that_prepares_work_is_not_pinned(self):
        self.h.prepare = True
        self.ask(self.a, REV)
        tiles.run_due(self.h.backend)
        face = self.h.board(self.a)[REV]
        self.assertEqual(face["status"], "failed")
        self.assertIsNone(face["text"])
        self.assertIn("Ask it in Ask", face["note"])

    def test_unknown_and_removed_tiles_are_never_asked(self):
        q = {t["id"]: t["question"] for t in self.h.board(self.a).values()}
        visible, _ = tiles.visible(self.h.backend, self.a, self.h.store)
        self.assertNotIn("d-no_such_question", visible)
        self.assertEqual(self.client(self.a).post("/api/tiles/d-no_such_question/again"
                                                  ).status_code, 404)
        mine = self.h.store.add(A, "What changed today?", "insights")
        self.ask(self.a, mine["id"])
        self.h.store.remove(A, mine["id"])
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked, [])
        self.assertIn(REV, q)

    def test_every_asked_tile_is_asked_exactly_once_and_unasked_never_at_1_10_and_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                h = Harness(self)
                h.backend.ask = h.ask
                who = h.who(A)
                made = [h.store.add(A, f"Question {n}-{i}?", "insights")["id"] for i in range(n)]
                for i, t in enumerate(made):
                    h.store.ask(A, "a" * 8, t, f"Question {n}-{i}?", "first")
                started = time.monotonic()
                tiles.run_due(h.backend)
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(sorted(q for _k, q, _ in h.asked),
                                 sorted(f"Question {n}-{i}?" for i in range(n)))
                board = h.board(who)
                self.assertTrue(all(board[t]["status"] == "ready" for t in made))
                for t in made:   # wanted by anything but the person: none asked, none lost
                    h.store.want(A, t, {"why": "data"})
                h.doors[A] = "door-a-moved"
                started = time.monotonic()
                self.assertEqual(tiles.run_due(h.backend).get("not_asked"), n)
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(len(h.asked), n)
                board = h.board(who)
                self.assertEqual(sum(1 for t in made if board[t]["text"]), n)


class Suggested(unittest.TestCase):
    """A reader's starting tiles are the questions their own notes suggest (the people map),
    never a department's; a question resting on a note they may not read is not theirs."""

    def setUp(self):
        from operator_api import notebook as nb
        env = mock.patch.dict("os.environ", {tiles.MODEL_ENV: "", tiles.EFFORT_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        self.h = Harness(self)
        store = nb.NotebookStore(None)
        self.addCleanup(store.close)
        self.h.backend.notebook_store = store
        self.h.backend.feedback_grant = lambda r, h: (frozenset(), {x: None for x in h})
        plain = store.add(text="Raises purchase orders.", source="activity", author="pm",
                          markings=[], about="a" * 8)
        fin = store.add(text="Chased for payments.", source="activity", author="pm",
                        markings=["finance"], about="a" * 8)
        store.set_questions("a" * 8, [
            {"question": "Which of my purchase orders are late?", "notes": [plain["id"]],
             "markings": []},
            {"question": "Which payments am I chased for?", "notes": [fin["id"]],
             "markings": ["finance"]}])

    def test_a_suggestion_is_only_an_offer_never_placed_or_asked_until_added(self):
        # owner 12-09: nobody starts with defaults; a tile is only what the person added
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        a, b = self.h.who(A), self.h.who(B)
        board = tiles.board(self.h.backend, a)
        self.assertNotIn("home", board)
        self.assertEqual([t for t in board["tiles"] if t["id"] != REV and (
            t["kind"] in tiles.ASKED or t["kind"] == "suggested")], [],
            "nothing but the harness's own tile is placed")
        catalogue = {tiles.default_id(q["id"]) for q in tiles.catalogue()["questions"]}
        offers = [t for t in board["tiles"] if t["kind"] == "default"
                  and t["id"] not in catalogue]
        self.assertEqual([t["question"] for t in offers], ["Which of my purchase orders are late?"])
        self.assertRegex(offers[0]["id"], tiles.TILE_ID)
        self.assertIsNone(board["suggested_note"])
        other = tiles.board(self.h.backend, b)
        self.assertEqual([t for t in other["tiles"] if t["kind"] == "default"
                          and t["id"] not in catalogue], [])
        self.assertIsNone(other["suggested_note"])
        tid = offers[0]["id"]
        # the app saying it is on screen asks nothing (the route), and one wanted before this
        # rule (kept in the store) is never asked by the runner either
        app = FastAPI()
        tiles.install(app, self.h.backend, lambda: a)
        client = TestClient(app)
        default_shown = sorted(catalogue)[0]
        got = client.post("/api/tiles/seen", json={"ids": [tid, default_shown, "d-unknown"]})
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["wanted"], 0)
        self.h.store.ask(A, "a" * 8, tid, offers[0]["question"], "first")   # left from before
        out = tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked, [])
        self.assertEqual(out.get("offered"), 1)
        self.assertEqual(self.h.board(a)[tid]["text"], None)
        # added by the person: their own tile, asked as them
        added = client.post("/api/tiles", json={"question": offers[0]["question"],
                                                "place": "home"}).json()
        self.assertEqual(added["kind"], "mine")
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked, [(A, "Which of my purchase orders are late?", True)])
        # a viewing-as session gets none of the person's suggestions
        self.assertEqual([t for t in tiles.board(self.h.backend, self.h.who(A, view_as=True))
                          ["tiles"] if t["kind"] == "default" and t["id"] not in catalogue], [])


class Catalogue(unittest.TestCase):
    def test_defaults_are_plain_questions_with_no_formula(self):
        cat = json.loads(tiles.CATALOGUE.read_text())
        ids = [q["id"] for q in cat["questions"]]
        self.assertEqual(len(ids), len(set(ids)))
        for q in cat["questions"]:
            self.assertTrue(q["question"].endswith("?"), q["id"])
            self.assertNotRegex(q["question"], re.compile(r"\bselect\b|\{where|measure_|sql", re.I))
        # no department sets: which questions a person starts with is suggested from their work
        self.assertEqual(set(cat), {"about", "questions"})


if __name__ == "__main__":
    unittest.main()
