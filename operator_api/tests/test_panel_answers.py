"""The 12-08 screens' panels answered by the model when the person asks (owner 12-09).

Through the screens' own entry points: Home's late purchase orders (``GET /api/late`` via
``panel_answers.late_list``), Home's lists (``insight_result`` by the id their saved layouts
carry), Team's standings (``panel_answers.standings``), the Insights list (``panels``) and the
one Ask (``POST /api/panels/{panel}/ask``). Nothing is asked on a read; an answer that was not
asked says so; the rows are the model's card, every row, in its order, with its words (no days
figure read out of them); a Team row is placed only on the one person carrying its name; a
view-as session sees and asks nothing; a declaration this module does not serve fails the load.
Evidence: isolated-fixture.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from operating.saved_tiles import TileStore
from operator_api import ask_answer_cache as cache_mod
from operator_api import insights as ins
from operator_api import panel_answers as pa
from operator_api import tiles
from operator_api.errors import UserFacing
from operator_api.tests.test_tile_insights import A, B, Backend, reader, session

LATE = "late_purchase_orders"


def list_card(rows, columns=("PO", "Supplier", "Late", "Why")):
    return {"show": "list", "title": "Late POs", "left_off": [],
            "table": {"columns": list(columns), "rows": [list(r) for r in rows],
                      "total": len(rows), "complete": True}}


class Panels(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache_mod.CACHE.clear()
        self.addCleanup(cache_mod.CACHE.clear)
        self.b = Backend(Path(tmp.name))
        self.asked = []
        self.b.ask = lambda *a, **kw: self.asked.append(a) or iter(())
        self.store = TileStore(self.b.data_dir)
        pa._LINKED.clear()
        tiles._UNSETTLED.clear()
        tiles._DECIDED.clear()

    def pin(self, who, pid, card, *, question=None, text="The answer."):
        question = question or pa.panels()[pid]["question"]
        tid = pa.tile_id(pid)
        self.store.ask(who, who.split(":")[1], tid, question, "asked")
        answer = {"answer_id": tid + "-1", "question": question, "direct_answer": text,
                  "extras": {"assumptions": ["Judged from receipts, invoices and mail."]}}
        if card is not None:
            answer["presentation"] = card
        door = cache_mod._canonical_mark(self.b.agent_ask._door_mark(session(who)))
        self.assertTrue(self.store.pin(who, tid, answer=answer, marks={"s": "v1"},
                                       door_mark=door, as_of="2026-12-09T17:00:00Z",
                                       question=question, reason={"why": "asked", "by": "person"}))

    # ------------------------------------------------------------------ Home late POs

    def test_not_asked_lists_nothing_says_so_and_asks_no_model(self):
        got = pa.late_list(self.b, reader(A))
        self.assertEqual((got.total, got.items, got.reading), (0, [], False))
        self.assertEqual(got.answer.status, "not_asked")
        self.assertIn("Press Ask", got.answer.note)
        self.assertEqual(self.asked, [])
        self.assertIsNone(self.store.answer(A, pa.tile_id(LATE)))   # a read wants nothing

    def test_the_rows_are_the_models_judgement_in_its_order_with_its_reason(self):
        self.pin(A, LATE, list_card([
            ["PO5680", "Multi-Mold Plastics", "6 days late", "10,752 jugs, none received"],
            ["PO4837", "Ningbo Passen", "262 days late", "25 of 5,000 bottles in; chase"]]))
        # the reader's own late-order records: facts only (one has a fixed "check data" reason
        # and a supplier-date verdict, neither of which is the model's and neither shown)
        from operator_api import models as m
        record = m.LatePo(object_id="PurchaseOrder:po5680", label="PO5680", supplier="Multi-Mold",
                          due_date="2026-12-03", days_late=6, open_lines=1,
                          amount=m.Money(amount="8332.80", currency="CAD"),
                          reason="Needed by 3 Dec; data check: header differs from lines",
                          confirmation="none_found", stale=True,
                          open_url="/object/PurchaseOrder/PurchaseOrder%3Apo5680")
        self.b.late_list = lambda who, offset=0, limit=25: m.LateList(
            total=1, offset=offset, items=[record] if offset == 0 else [], more=False,
            next_offset=1)
        got = pa.late_list(self.b, reader(A), limit=8)
        self.assertEqual(got.answer.status, "ready")
        self.assertEqual([p.label for p in got.items], ["PO5680", "PO4837"])
        first, second = got.items
        self.assertEqual(first.supplier, "Multi-Mold Plastics")      # the model's line
        self.assertEqual(first.reason, "6 days late · 10,752 jugs, none received")
        # the record's facts: its page, dates, value; never its reason, verdict or quiet flag
        self.assertEqual((first.object_id, first.days_late, first.amount.amount),
                         ("PurchaseOrder:po5680", 6, "8332.80"))
        self.assertEqual(first.open_url, "/object/PurchaseOrder/PurchaseOrder%3Apo5680")
        self.assertEqual((first.confirmation, first.stale), (None, False))
        # an order no record names: the answer's words only (no number read out of them), said
        self.assertIsNone(second.days_late)
        self.assertEqual(second.open_url, "/po/PO4837")
        self.assertEqual(got.answer.left_out, ["PO4837"])        # not matched to a record
        self.assertEqual(pa.late_list(self.b, reader(A), stale=True).items, [])
        self.assertNotIn("check data", json.dumps(got.model_dump(mode="json")))
        self.assertEqual(got.total, 2)
        # another reader's answer is theirs: B never sees A's rows
        self.assertEqual(pa.late_list(self.b, reader(B)).items, [])

    def screens(self):
        """Home and the sidebar as the API serves them (``ScreensMixin``) over this fixture's
        tile store, the model alerts switch off: no business table is ever read."""
        import threading
        from operator_api import models as m
        from operator_api.backend_screens import ScreensMixin
        b = self.b

        class S(ScreensMixin):
            def __init__(self):
                self._lock, self._recent = threading.Lock(), {}

            def __getattr__(self, name):
                return getattr(b, name)

            def _dispatch_sidebar_warm(self, reader):
                pass

            def _cached_home_decisions(self, reader):
                return None

            def freshness(self, *a, **k):
                return m.Freshness()

            def late_list(self, who, offset=0, limit=25, stale=False):
                return m.LateList(total=0, offset=offset, next_offset=offset)
        return S()

    def test_home_and_the_sidebar_count_the_models_rows_and_never_a_rule(self):
        """Home's card, the sidebar and the late view state one number: the rows of the
        model's pinned answer; the sidebar's suppliers are its rows' supplier cells, exactly.
        Not asked: no count (null), never 0; nothing is asked by a look."""
        sc = self.screens()
        with mock.patch.dict("os.environ", {"PLX_ALERTS_SQL": "", "PLX_PAGES_DOOR": "1"}):
            home, side = sc._home_served(reader(A)), sc._sidebar_served(reader(A))
            self.assertEqual((home.needs_attention.status, home.needs_attention.late_total),
                             ("not_configured", None))
            self.assertIsNone(side.late_total)
            self.assertEqual(side.late_suppliers, [])
            self.assertEqual(self.asked, [])
            self.pin(A, LATE, list_card([
                ["PO1", "Acme", "6 days late", "none received"],
                ["PO2", "Beta", "9 days late", "no reply"],
                ["PO3", "Acme", "2 days late", "partial"]]))
            home, side = sc._home_served(reader(A)), sc._sidebar_served(reader(A))
            na = home.needs_attention
            self.assertEqual((na.status, na.late_total), ("read", 3))
            self.assertEqual([p.label for p in na.late_pos], ["PO1", "PO2", "PO3"])
            self.assertEqual(side.late_total, pa.late_list(sc, reader(A)).total)
            self.assertEqual([(s.supplier, s.late) for s in side.late_suppliers],
                             [("Acme", 2), ("Beta", 1)])
            self.assertEqual((side.supplier_total, side.partial), (2, False))
            # another reader sees no count of A's answer
            self.assertIsNone(sc._sidebar_served(reader(B)).late_total)
            # an answer that is not a list states no count
            self.pin(A, LATE, {"show": "text"})
            self.assertIsNone(sc._sidebar_served(reader(A)).late_total)
            self.assertEqual(sc._home_served(reader(A)).needs_attention.status, "unavailable")

    def test_a_failed_read_says_no_count_never_none_late(self):
        sc = self.screens()
        with mock.patch.dict("os.environ", {"PLX_ALERTS_SQL": ""}), \
                mock.patch.object(pa, "face", side_effect=RuntimeError("store down")), \
                self.assertLogs("operator_api", level="ERROR"):
            self.assertIsNone(sc._sidebar_served(reader(A)).late_total)
            self.assertEqual(sc._home_served(reader(A)).needs_attention.status, "unavailable")

    def test_sixty_rows_count_once_each(self):
        """Cardinality probe (N=1/10/60): every row counted once, none lost."""
        sc = self.screens()
        for n in (1, 10, 60):
            with self.subTest(n=n), mock.patch.dict("os.environ", {"PLX_ALERTS_SQL": ""}):
                pa._LINKED.clear()
                self.pin(A, LATE, list_card([[f"PO{i}", f"S{i % 7}", "late", "why"]
                                             for i in range(n)]))
                side = sc._sidebar_served(reader(A))
                self.assertEqual(side.late_total, n)
                self.assertEqual(sum(s.late for s in side.late_suppliers)
                                 if side.supplier_total <= 8 else side.late_total, n)
                self.assertEqual(sc._home_served(reader(A)).needs_attention.late_total, n)

    def test_an_order_is_matched_on_its_numbers_digits_unique_only(self):
        """"5680" and "PO-5680" are the order "PO 5680"; a number two
        orders carry links to neither and says so; an order not past a stated date still links
        when the reader has it; one nobody has is "not matched", never a guess."""
        from operator_api import models as m

        def late(oid, label):
            return m.LatePo(object_id=oid, label=label, days_late=6, reason="fixed words",
                            open_url=f"/object/PurchaseOrder/{oid}")

        records = [late("po:5680", "PO 5680"), late("bc:100090", "PO100090"),
                   late("portal:100090", "PO 100090")]
        self.b.late_list = lambda who, offset=0, limit=25: m.LateList(
            total=len(records), offset=offset, items=records if offset == 0 else [],
            more=False, next_offset=len(records))

        def hit(oid, label, same_as=()):
            return m.Suggestion(object_id=oid, type="PurchaseOrder", label=label, match="exact",
                                score=1.0, open_url=f"/object/PurchaseOrder/{oid}",
                                same_as=list(same_as))
        found = {"5482": [hit("po:5482", "PO5482"), hit("po:5482b", "5482", ["po:5482"]),
                          hit("sup:5482", "Supplier 5482").model_copy(update={"type": "Supplier"})],
                 "7777": [hit("a:7777", "PO 7777"), hit("b:7777", "PO-7777")],
                 "4837": []}
        asked = []

        def suggest(who, q, limit, person=False):
            asked.append(q)
            return m.SuggestResponse(query=q, suggestions=found.get(q, []), took_ms=1,
                                     source="business")
        self.b.suggest = suggest
        self.pin(A, LATE, list_card([
            ["5680", "Multi-Mold", "6 days", "none received"],
            ["PO-5680", "Multi-Mold", "6 days", "again"],
            ["PO100090", "Croda", "147 days", "two copies"],
            ["PO 5482", "Atlas", "61 days", "not past a stated date"],
            ["PO7777", "Two", "9 days", "two orders"],
            ["PO4837", "Ningbo", "262 days", "nobody has it"]]))
        got = pa.late_list(self.b, reader(A))
        by = {p.label: p for p in got.items}
        self.assertEqual(by["5680"].object_id, "po:5680")
        self.assertEqual(by["PO-5680"].object_id, "po:5680")
        self.assertEqual(by["5680"].reason, "6 days · none received")     # the model's words
        self.assertEqual(by["PO100090"].open_url, "/po/PO100090")          # not linked
        self.assertEqual((by["PO 5482"].object_id, by["PO 5482"].open_url),
                         ("po:5482", "/object/PurchaseOrder/po:5482"))   # one order, linked
        self.assertIsNone(by["PO 5482"].days_late)                         # no late facts
        self.assertEqual(by["PO7777"].open_url, "/po/PO7777")
        self.assertEqual(got.answer.matched_many, ["PO100090", "PO7777"])
        self.assertEqual(got.answer.left_out, ["PO4837"])
        self.assertNotIn("100090", asked)          # its late records already said: two

    def test_reads_of_a_pinned_answer_never_search_or_recheck_again_on_each_look(self):
        """12-09 live: /api/insights 4.5 s and /api/late 2-2.4 s on Home: every read searched each
        row's order again and re-read pinned answers whose door moved. Same answer, same door:
        linked once; an unsettled re-check is not repeated on the next look."""
        from operator_api import models as m
        asked = []
        self.b.suggest = lambda who, q, limit, person=False: asked.append(q) or m.SuggestResponse(
            query=q, suggestions=[], took_ms=1, source="business")
        self.pin(A, LATE, list_card([["PO1", "S", "3 days", "x"], ["PO2", "S", "4 days", "y"]]))
        for _ in range(3):
            pa.late_list(self.b, reader(A), limit=1)
            pa.late_list(self.b, reader(A), offset=1, limit=1)
        self.assertEqual(sorted(asked), ["1", "2"])
        # a pinned answer under a moved door whose re-read settles nothing: read once
        read = []
        # (a real unsettled reason: a string outside ask_reopen.REASONS is a closed source)
        from operator_api import ask_reopen
        with mock.patch("operator_api.ask_reopen.withheld_now",
                        lambda *a, **k: read.append(1) or ask_reopen.UNREAD):
            row = {"answer": {"answer_id": "x1"}, "door_mark": "old-door"}
            for _ in range(3):
                tiles.recheck(self.b, reader(A), self.store, {"t": dict(row)}, "new-door")
        self.assertEqual(len(read), 1)

    def test_every_row_reached_by_paging_none_lost_or_doubled(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                rows = [[f"PO{i}", f"Supplier {i}", f"{i} days late", "chase"] for i in range(n)]
                self.pin(A, LATE, list_card(rows))
                seen, offset = [], 0
                while True:
                    page = pa.late_list(self.b, reader(A), offset=offset, limit=8)
                    seen += [p.label for p in page.items]
                    self.assertEqual(page.total, n)
                    if not page.more:
                        break
                    offset = page.next_offset
                self.assertEqual(seen, [r[0] for r in rows])

    def test_an_answer_that_is_not_a_list_says_so_never_an_empty_list(self):
        self.pin(A, LATE, {"show": "status", "title": "Late", "status": "Seven", "left_off": []})
        got = pa.late_list(self.b, reader(A))
        self.assertEqual((got.answer.status, got.items), ("unlisted", []))
        self.pin(A, LATE, None)    # no card at all
        self.assertEqual(pa.late_list(self.b, reader(A)).answer.status, "unlisted")

    def test_an_answer_to_other_words_is_not_this_questions_answer(self):
        self.pin(A, LATE, list_card([["PO1", "S", "3 days", "x"]]),
                 question="Which purchase orders are late?")
        self.assertEqual(pa.late_list(self.b, reader(A)).answer.status, "not_asked")

    def test_a_view_as_session_sees_and_asks_nothing(self):
        self.pin(A, LATE, list_card([["PO1", "S", "3 days", "x"]]))
        viewing = reader(A, view_as=True)
        got = pa.late_list(self.b, viewing)
        self.assertEqual((got.items, got.answer.status), ([], "failed"))
        with self.assertRaises(UserFacing):
            pa.ask(self.b, viewing, LATE)

    # ------------------------------------------------------------------ asking

    def test_ask_is_the_persons_and_the_runner_asks_the_panel_as_theirs(self):
        app = FastAPI()

        @app.exception_handler(UserFacing)
        def _said(_request, exc):
            from fastapi.responses import JSONResponse
            return JSONResponse({"code": exc.code}, status_code=exc.status)
        pa.install(app, self.b, lambda: reader(A))
        client = TestClient(app)
        self.assertEqual(client.post("/api/panels/nope/ask").status_code, 404)
        sent = client.post(f"/api/panels/{LATE}/ask")
        self.assertEqual(sent.status_code, 200)
        self.assertEqual(sent.json()["status"], "asking")
        held = self.store.answer(A, pa.tile_id(LATE))
        self.assertTrue(tiles.person_asked(held["reason"]))
        self.assertEqual(pa.late_list(self.b, reader(A)).answer.status, "asking")
        # the runner asks the panel row (reader-owned, as a review or brief), not unwanted
        ran = []
        with mock.patch.object(tiles, "_readers", lambda b: {A.split(":")[1]: reader(A)}), \
                mock.patch.object(tiles, "ask_one", lambda b, s, r, row: ran.append(row["tile_id"])), \
                mock.patch.object(tiles, "_settled", lambda *a: ""):
            tiles.run_due(self.b)
        self.assertEqual(ran, [pa.tile_id(LATE)])

    def test_a_run_that_beats_is_never_asked_twice_a_dead_one_is(self):
        """12-09 live: a 24-minute Ask was taken again at 15 minutes (and again), each paid in
        full. A run renews its claim while its session moves; only a claim with no beat for
        ``STALE_CLAIM_SECONDS`` is asked again."""
        import time as _time
        from operating import saved_tiles as st
        tid, q = pa.tile_id(LATE), pa.panels()[LATE]["question"]
        self.store.ask(A, A.split(":")[1], tid, q, "asked", now=1000.0)
        (row,) = self.store.wanted(now=1000.0)
        self.assertTrue(self.store.claim(row, now=1000.0))
        late = 1000.0 + st.STALE_CLAIM_SECONDS + 1
        self.assertTrue(self.store.beat(A, tid, now=late - 60))     # alive, moving
        self.assertEqual(self.store.wanted(now=late), [])            # never taken from it
        dead = late - 60 + st.STALE_CLAIM_SECONDS + 1                 # no beat since
        (again,) = self.store.wanted(now=dead)
        self.assertTrue(self.store.claim(again, now=dead))
        # the heartbeat: beats while events arrive, stops once the session stalls
        self.store.ask(B, B.split(":")[1], tid, q, "asked")
        (row_b,) = [r for r in self.store.wanted() if r["reader"] == B]
        self.assertTrue(self.store.claim(row_b))
        with tiles._Heartbeat(self.store, B, tid, every=0.02, stall=5.0) as heart:
            for _ in range(10):
                heart.moved()
                _time.sleep(0.02)
        self.assertGreater(heart.beats, 0)
        with tiles._Heartbeat(self.store, B, tid, every=0.02, stall=0.05) as quiet:
            _time.sleep(0.3)
        self.assertLessEqual(quiet.beats, 2)          # stalled: no more beats
        self.assertFalse(quiet._thread.is_alive())

    # ------------------------------------------------------------------ Home lists, Insights

    def test_a_home_list_id_is_its_panel_never_the_fixed_statement(self):
        rid = "receivables_to_chase"
        with self.assertRaises(UserFacing) as caught:
            self.b.insight_result(reader(A), rid, stored_only=True)
        self.assertEqual((caught.exception.code, caught.exception.status), ("panel_not_asked", 409))
        self.store.ask(A, A.split(":")[1], pa.tile_id(rid), pa.panels()[rid]["question"], "asked")
        with self.assertRaises(UserFacing) as caught:
            self.b.insight_result(reader(A), rid, stored_only=True)
        self.assertEqual(caught.exception.status, 425)
        self.pin(A, rid, list_card([["Sidia", "12,400 CAD", "75 days", "Promised payment twice"]],
                                   ("Customer", "Owed", "Age", "Why")))
        got = self.b.insight_result(reader(A), rid, stored_only=True)
        self.assertEqual(got.rows, [["Sidia", "12,400 CAD", "75 days", "Promised payment twice"]])
        self.assertEqual(got.sql, "")
        self.assertEqual(got.title, "Receivables to chase")
        listed = self.b.insights_list(reader(A))
        self.assertIn(rid, [i.id for i in listed.items])          # asked: it opens on Insights
        self.assertNotIn(LATE, [i.id for i in listed.items])      # not asked: not listed
        self.assertEqual({p.panel for p in listed.panels}, set(pa.panels()))

    def test_fixed_built_ins_are_gone_and_no_panel_takes_their_ids(self):
        # the declared built-in catalogue is deleted with every reader (91c2e7ce0b): nothing
        # in Insights answers a built-in id any more, and no panel reuses one
        self.assertFalse(hasattr(ins, "retired"))
        self.assertFalse(Path(ins.__file__).with_name("insights_builtin.json").exists())
        self.assertFalse(set(pa.panels()) & {"team_output", "planner_open", "org_span"})

    # ------------------------------------------------------------------ Team

    def test_team_standings_are_placed_only_on_the_one_person_carrying_the_name(self):
        people = [SimpleNamespace(key="k1", name="Avery Lindqvist"),
                  SimpleNamespace(key="k2", name="Bea  Okafor"),
                  SimpleNamespace(key="k3", name="Sam Lee"), SimpleNamespace(key="k4", name="Sam Lee")]
        self.pin(A, "team_most_output", list_card([
            ["Bea Okafor", "Purchasing", "Closed 23 asks"],
            ["avery lindqvist", "Purchasing", "Closed 3 asks"],
            ["Sam Lee", "Quality", "Handled 40 batches"],
            ["Nobody Known", "Quality", "?"]], ("Person", "Role", "Why")))
        placed, states = pa.standings(self.b, reader(A), people)
        self.assertEqual((placed["k2"].output_rank, placed["k2"].of), (1, 2))
        self.assertEqual((placed["k1"].output_rank, placed["k1"].why), (2, "Closed 3 asks"))
        self.assertNotIn("k3", placed)
        self.assertNotIn("k4", placed)
        self.assertIsNone(placed["k1"].need_rank)
        out, need = states
        self.assertEqual(out.left_out, ["Sam Lee", "Nobody Known"])
        self.assertEqual(need.status, "not_asked")

    # ------------------------------------------------------------------ declarations

    def test_a_declaration_this_module_does_not_serve_fails_the_load(self):
        for bad in ({"id": "x", "serves": "home.pulse", "title": "t", "question": "q"},
                    {"id": "X!", "serves": "home.list", "title": "t", "question": "q"},
                    {"id": "x", "serves": "home.list", "opens": "invoice", "title": "t",
                     "question": "q"},
                    {"id": "x", "serves": "home.list", "title": "t", "question": " "}):
            with self.subTest(bad=bad), self.assertRaises(pa.PanelRefused):
                pa._check(bad)
        self.assertEqual(len(pa.serving("home.late")), 1)


if __name__ == "__main__":
    unittest.main()
