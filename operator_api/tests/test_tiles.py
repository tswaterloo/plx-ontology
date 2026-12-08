"""Saved-question tiles (``operator_api.tiles``): a tile's answer is the Ask model's, asked as
its reader off the request path, pinned with the data version it read, asked again only
when that data moved (and the tile was looked at), withheld at once when the reader's
access changed, and never another reader's answer. Evidence: isolated-fixture."""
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

    @staticmethod
    def session(key: str, **kw):
        return SimpleNamespace(key=key, subject_oid=key.split(":", 1)[1],
                               view_as=kw.get("view_as", False), canary=False)

    @staticmethod
    def reader(session, mode="entra", name="", email=None):
        return SimpleNamespace(key=session.key, session=session, display_name=name, email=email)

    def who(self, key: str, **kw):
        return self.reader(self.session(key, **kw))

    def ask(self, reader, request, *, cache=None, quiet=False, run_settings=None):
        self.asked.append((reader.key, request.question, quiet))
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


REV = "d-revenue"


class Tiles(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {tiles.REASK_MIN_ENV: "0", tiles.MODEL_ENV: "",
                                             tiles.EFFORT_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        self.h = Harness(self)
        self.a = self.h.who(A)

    def look(self, who, *ids):
        q = {t["id"]: t["question"] for t in self.h.board(who).values()}
        return self.h.store.seen(who.key, who.session.subject_oid, [(i, q[i]) for i in ids])

    def test_first_look_asks_as_the_reader_off_the_request_path_and_pins_with_working(self):
        self.assertIsNone(self.h.board(self.a)[REV]["text"])   # nothing asked by the board
        self.assertEqual(self.look(self.a, REV), 1)
        self.assertEqual(self.h.asked, [])
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        key, question, quiet = self.h.asked[0]
        self.assertEqual((key, quiet), (A, True))
        self.assertNotRegex(question, re.compile(r"select|sum\(|measure_", re.I))
        face = self.h.board(self.a)[REV]
        self.assertEqual((face["status"], face["text"]), ("ready", f"answer 1 for {A}"))
        self.assertEqual(face["as_of"], "2026-12-08T15:00:00Z")
        held = self.h.store.answer(A, REV)
        self.assertEqual(held["marks"], {"view:invoices": mark("v1")})   # only what it read
        opened = tiles._face(self.h.board(self.a)[REV], held, tiles._door(self.h.backend, self.a),
                             full=True)
        self.assertEqual(opened["working"]["queries"][0]["query"], "SELECT ...")
        self.assertEqual(opened["working"]["figures"], ["total = 10 + 20 = 30, from invoices"])
        self.assertEqual([s["label"] for s in opened["working"]["sources"]], ["invoices"])

    def test_asked_again_only_when_data_it_read_moved_and_it_was_looked_at(self):
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.h.marks["view:purchase_orders"] = "p2"   # a view it did not read
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        self.h.marks["view:invoices"] = "v2"          # read, but nobody looked since
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 2)
        face = self.h.board(self.a)[REV]
        self.assertEqual(face["text"], f"answer 2 for {A}")
        self.assertEqual(face["changed"]["moved"], ["invoices"])
        self.assertEqual(face["changed"]["before_text"], f"answer 1 for {A}")
        self.assertEqual(self.h.store.answer(A, REV)["marks"], {"view:invoices": mark("v2")})

    def test_moved_data_waits_out_the_minimum_interval_but_access_changes_do_not(self):
        with mock.patch.dict("os.environ", {tiles.REASK_MIN_ENV: "7200"}):
            self.look(self.a, REV)
            tiles.run_due(self.h.backend)
            self.h.marks["view:invoices"] = "v2"
            self.look(self.a, REV)
            self.assertEqual(tiles.run_due(self.h.backend)["held"], 1)
            self.assertEqual(len(self.h.asked), 1)
            self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer 1 for {A}")
            tiles.run_due(self.h.backend, now=time.time() + 7300)   # the interval is over
            self.assertEqual(len(self.h.asked), 2)
            self.h.doors[A] = "door-a-other"                         # access: at once
            self.assertIsNone(self.h.board(self.a)[REV]["text"])
            tiles.run_due(self.h.backend)
            self.assertEqual(len(self.h.asked), 3)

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
            self.look(self.a, REV)
            tiles.run_due(self.h.backend)
        self.assertEqual(self.h.settings, [("claude-sonnet-5-5", "high")])
        self.assertEqual(len(cache_mod.CACHE), 0)
        self.assertEqual(self.h.board(self.a)[REV]["status"], "ready")

    def test_data_that_moves_during_the_run_keeps_the_old_mark_so_it_is_asked_again(self):
        self.look(self.a, REV)
        self.h.move_during = {"view:invoices": "v9"}
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.store.answer(A, REV)["marks"], {"view:invoices": mark("v1")})
        self.h.move_during = {}
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 2)
        self.assertEqual(self.h.store.answer(A, REV)["marks"], {"view:invoices": mark("v9")})

    def test_changed_access_withholds_the_pinned_answer_at_once_and_asks_again(self):
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.h.doors[A] = "door-a-narrower"
        face = self.h.board(self.a)[REV]
        self.assertIsNone(face["text"])
        self.assertEqual(face["status"], "asking")
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.board(self.a)[REV]["text"], f"answer 2 for {A}")
        self.assertEqual(self.h.store.answer(A, REV)["door_mark"],
                         tiles._door(self.h.backend, self.a))

    def test_unreadable_access_or_view_as_shows_no_answer_and_asks_nothing(self):
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.h.doors[A] = None
        out = tiles.board(self.h.backend, self.a)
        self.assertTrue(all(t["text"] is None for t in out["tiles"]))
        self.assertTrue(out["note"])
        self.h.doors[A] = "door-a"
        viewing = self.h.who(A, view_as=True)
        out = tiles.board(self.h.backend, viewing)
        self.assertTrue(all(t["text"] is None for t in out["tiles"]))
        self.assertEqual(out["note"], tiles._VIEWING_AS)

    def test_a_shared_tile_shares_the_question_and_each_reader_gets_their_own_answer(self):
        mine = self.h.store.add(A, "Which of my suppliers are slowest?", "home")
        self.h.store.share(A, mine["id"], recipient_key=B, recipient_email="", recipient_name="B",
                           recipient_oid="b" * 8, owner_name="A")
        b = self.h.who(B)
        self.look(self.a, mine["id"])
        tiles.run_due(self.h.backend)
        self.assertIsNone(self.h.board(b)[mine["id"]]["text"])   # never A's answer
        self.assertEqual(self.h.board(b)[mine["id"]]["kind"], "shared")
        self.look(b, mine["id"])
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked[-1][0], B)
        self.assertEqual(self.h.board(b)[mine["id"]]["text"], f"answer 2 for {B}")
        self.assertEqual(self.h.board(self.a)[mine["id"]]["text"], f"answer 1 for {A}")
        self.h.store.unshare(A, mine["id"], B)
        self.assertNotIn(mine["id"], self.h.board(b))

    def test_a_question_that_prepares_work_is_not_pinned(self):
        self.h.prepare = True
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        face = self.h.board(self.a)[REV]
        self.assertEqual(face["status"], "failed")
        self.assertIsNone(face["text"])
        self.assertIn("Ask it in Ask", face["note"])

    def test_unknown_and_removed_tiles_are_never_asked(self):
        q = {t["id"]: t["question"] for t in self.h.board(self.a).values()}
        visible, _ = tiles.visible(self.h.backend, self.a, self.h.store)
        self.assertNotIn("d-no_such_question", visible)
        mine = self.h.store.add(A, "What changed today?", "insights")
        self.look(self.a, mine["id"])
        self.h.store.remove(A, mine["id"])
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked, [])
        self.assertIn(REV, q)

    def test_every_tile_looked_at_is_asked_exactly_once_at_1_10_and_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                h = Harness(self)
                h.backend.ask = h.ask
                who = h.who(A)
                made = [h.store.add(A, f"Question {n}-{i}?", "insights")["id"] for i in range(n)]
                h.store.seen(A, "a" * 8, [(t, f"Question {n}-{i}?") for i, t in enumerate(made)])
                started = time.monotonic()
                tiles.run_due(h.backend)
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(sorted(q for _k, q, _ in h.asked),
                                 sorted(f"Question {n}-{i}?" for i in range(n)))
                board = h.board(who)
                self.assertTrue(all(board[t]["status"] == "ready" for t in made))
                tiles.run_due(h.backend)
                self.assertEqual(len(h.asked), n)


class Suggested(unittest.TestCase):
    """A reader's starting tiles are the questions their own notes suggest (the people map),
    never a department's; a question resting on a note they may not read is not theirs."""

    def setUp(self):
        from operator_api import notebook as nb
        env = mock.patch.dict("os.environ", {tiles.REASK_MIN_ENV: "0", tiles.MODEL_ENV: "",
                                             tiles.EFFORT_ENV: ""})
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

    def test_the_reader_starts_with_their_suggested_questions_and_no_department_set(self):
        a, b = self.h.who(A), self.h.who(B)
        board = tiles.board(self.h.backend, a)
        self.assertNotIn("home", board)
        mine = [t for t in board["tiles"] if t["kind"] == "suggested"]
        self.assertEqual([t["question"] for t in mine], ["Which of my purchase orders are late?"])
        self.assertRegex(mine[0]["id"], tiles.TILE_ID)
        self.assertIsNone(board["suggested_note"])
        other = tiles.board(self.h.backend, b)
        self.assertEqual([t for t in other["tiles"] if t["kind"] == "suggested"], [])
        self.assertIn("nothing is noted yet", other["suggested_note"])
        # asked as its reader like any tile, off the request path
        tid = mine[0]["id"]
        self.h.store.seen(A, "a" * 8, [(tid, mine[0]["question"])])
        tiles.run_due(self.h.backend)
        self.assertEqual(self.h.asked, [(A, "Which of my purchase orders are late?", True)])
        self.assertEqual(self.h.board(a)[tid]["status"], "ready")
        # a viewing-as session gets none of the person's suggestions
        self.assertEqual([t for t in tiles.board(self.h.backend, self.h.who(A, view_as=True))
                          ["tiles"] if t["kind"] == "suggested"], [])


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
        builtin = json.loads((Path(tiles.__file__).with_name("insights_builtin.json")).read_text())
        self.assertGreaterEqual(len(ids), len(builtin["insights"]))


if __name__ == "__main__":
    unittest.main()
