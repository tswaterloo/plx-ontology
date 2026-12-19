"""Home's metric cards and Insights served from the person's own tiles (owner 12-09: every
number is the model's, nothing preloaded, no catalogue). Through the routes' own entry points
(``InsightsMixin.insights_list`` and ``insight_result``): the cards are the reader's own tiles
whose model chose a figure, the headline is the model's figure, a trend is drawn only when the
model's own chart ends at that figure, a reader sees only tiles they asked, and the catalogue
(declared built-ins, measures) is neither listed nor served as a measure tile.
Evidence: isolated-fixture."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from operating.saved_tiles import TileStore
from operator_api import ask_answer_cache as cache_mod
from operator_api import insights as ins
from operator_api import tile_presentation as tp
from operator_api.errors import UserFacing

A, B, C = ("employee:" + c * 8 for c in "abc")
RID = "sql://" + "a" * 20


def session(key, **kw):
    return SimpleNamespace(key=key, subject_oid=key.split(":", 1)[1],
                           view_as=kw.get("view_as", False), canary=kw.get("canary", False))


def reader(key, **kw):
    return SimpleNamespace(key=key, session=session(key, **kw), display_name="", email=None)


class Backend(ins.InsightsMixin):
    """The Insights host over a real tile store; no business table is ever read."""

    def __init__(self, data_dir: Path):
        doors = {A: "door-a", B: "door-b", C: "door-c"}

        class Asker:
            def _watermarks(self, wanted):
                return {w: "v1" for w in wanted}

            def _door_mark(self, sess):
                return doors.get(sess.key)

            def _comms_scope(self, sess):
                return {"k": sess.key}

        self.data_dir = data_dir
        self.agent_ask = Asker()
        self.work_log = SimpleNamespace(guard=lambda: SimpleNamespace(unavailable=None))
        self.reads = SimpleNamespace(run=self._no_read)
        self.saved = SimpleNamespace(list_and_layout=lambda owner: ([], ([], [])),
                                     list=lambda owner: [], set_layout=lambda *a: None)

    @staticmethod
    def _no_read(*_a, **_kw):
        raise AssertionError("a tile is never read from the business tables")

    def _team_scope(self, _reader):
        return True, frozenset(), (lambda p: False), True

    def insight_store(self):
        return self.saved

    def _insight_keeper(self):
        return SimpleNamespace(ahead=lambda *a, **kw: None)


def figure_card(number="784783.24", printed="784,783.24", chart=None, **kw):
    card = {"show": "figure", "title": kw.get("title", "Revenue invoiced, CAD"),
            "figure": printed, "period": "November 2026",
            "compare": "vs 599,553.83 in October (30.9%)", "direction": "up",
            "area": kw.get("area", "finance"), "left_off": [],
            "figure_value": {"number": number, "currency": kw.get("currency", "CAD"),
                             "money": True, "unit": None}}
    if chart is not None:
        card["chart"] = chart
    return card


def panels(cad_last=784783.24):
    months = ["2026-09-01", "2026-10-01", "2026-11-01"]
    return {"kind": "line", "title": "Revenue by month", "x": "month", "labels": [],
            "series": [], "panels": [
                {"title": "CAD", "labels": months,
                 "series": [{"name": "net_revenue", "values": [458367.42, 599553.83, cad_last]}]},
                {"title": "USD", "labels": months,
                 "series": [{"name": "net_revenue", "values": [305850.28, 562165.34, 490031.33]}]}]}


class TileInsights(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache_mod.CACHE.clear()
        self.addCleanup(cache_mod.CACHE.clear)
        self.b = Backend(Path(tmp.name))
        self.store = TileStore(self.b.data_dir)
        for target, value in (
                ("operator_api.ask_share_routes.recipient_identities",
                 lambda backend, who: ({who.key}, set())),
                ("operator_api.feedback.person_excluded", lambda guard, values: False),
                ("operator_api.insights_runs.owner_oid", lambda owner: owner.split(":")[1])):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def tile(self, owner, question, card=None, *, place="home", text="The answer.",
             assumptions=(), pin=True, now=None):
        tid = self.store.add(owner, question, place, now=now)["id"]
        self.store.ask(owner, owner.split(":")[1], tid, question, "first")
        if pin:
            answer = {"answer_id": tid + "-1", "question": question, "direct_answer": text,
                      "extras": {"assumptions": list(assumptions)}}
            if card is not None:
                answer["presentation"] = card
            door = cache_mod._canonical_mark(self.b.agent_ask._door_mark(session(owner)))
            self.assertTrue(self.store.pin(owner, tid, answer=answer, marks={"s": "v1"},
                                           door_mark=door, as_of="2026-12-09T17:09:13Z",
                                           question=question))
        return tid

    # ------------------------------------------------------------------ Home's cards

    def test_cards_are_the_readers_own_figure_tiles_with_the_models_numbers(self):
        rev = self.tile(A, "Revenue last month?", figure_card(chart=panels()),
                        assumptions=["Before tax, credit notes taken off."])
        late = self.tile(A, "Late POs?", {"show": "list", "title": "Late POs", "left_off": [],
                                          "table": {"columns": ["PO", "Late"],
                                                    "rows": [["PO1", "3 days late"]],
                                                    "total": 1, "complete": True}})
        status = self.tile(A, "Anything stuck?", {"show": "status", "title": "Stuck",
                                                  "status": "Nothing stuck", "left_off": []})
        theirs = self.tile(B, "Orders booked?", figure_card("320", "320", currency=None))
        self.store.share(B, theirs, recipient_key=A, recipient_email="", recipient_name="A",
                         recipient_oid="a" * 8, owner_name="B")
        listed = self.b.insights_list(reader(A))
        self.assertEqual([i.id for i in listed.items], [rev, late, status, theirs])
        # the cards: A's own figure tile only (a list, a status and a shared tile are not)
        self.assertEqual(listed.home.basis, "work")
        self.assertEqual(listed.home.measures, [rev])
        self.assertEqual(listed.measures, [])   # no catalogue of measures
        self.assertEqual({i.group for i in listed.items}, {"Finance", "Mine", "Shared with you"})

        got = self.b.insight_result(reader(A), rev, stored_only=True)
        self.assertEqual(got.rows, [["784,783.24"]])
        self.assertEqual(got.drawn.kind, "kpi")
        self.assertEqual(got.drawn.currency, "CAD")
        # the trend is the model's own CAD series, ending at its figure (never the USD one)
        self.assertEqual(got.drawn.labels, ["2026-09-01", "2026-10-01", "2026-11-01"])
        self.assertEqual(got.drawn.series[0].values, [458367.42, 599553.83, 784783.24])
        # on click: the model's own words and the assumptions its answer rests on
        self.assertIn("vs 599,553.83 in October (30.9%)", got.about)
        self.assertIn("Before tax, credit notes taken off.", got.about)
        self.assertEqual(got.sql, "")
        listed_late = self.b.insight_result(reader(A), late, stored_only=True)
        self.assertEqual((listed_late.columns, listed_late.rows),
                         (["PO", "Late"], [["PO1", "3 days late"]]))
        self.assertIsNone(listed_late.drawn)

    def test_a_trend_that_does_not_end_at_the_figure_is_not_drawn(self):
        # the model's chart ends elsewhere (a month still running): only its figure is shown
        tid = self.tile(A, "Revenue?", figure_card(chart=panels(cad_last=12.5)))
        got = self.b.insight_result(reader(A), tid, stored_only=True)
        self.assertEqual(got.drawn.series[0].values, [784783.24])
        self.assertEqual(got.drawn.labels, ["November 2026"])
        # the period the model gave with its card is said with the figure, as it said it
        # (12-18 walk: such a card read "ask again to update"); a card that named none: none
        self.assertEqual(got.period, "November 2026")
        bare = figure_card(chart=panels(cad_last=12.5))
        bare["period"] = ""
        self.assertIsNone(self.b.insight_result(
            reader(A), self.tile(A, "Revenue, no period?", bare), stored_only=True).period)
        # two series ending at the figure: which one is not the host's to pick
        both = panels()
        both["panels"][1]["series"][0]["values"][-1] = 784783.24
        tid2 = self.tile(A, "Revenue again?", figure_card(chart=both))
        self.assertEqual(self.b.insight_result(reader(A), tid2).drawn.series[0].values,
                         [784783.24])

    def test_a_person_with_no_tiles_has_no_cards_and_an_empty_insights_list(self):
        self.tile(A, "Revenue?", figure_card())
        listed = self.b.insights_list(reader(C))
        self.assertEqual(listed.items, [])
        self.assertEqual((listed.home.basis, listed.home.measures), ("work", []))

    def test_cardinality_every_own_tile_once_in_the_order_added(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                owner = f"employee:{n:08d}"
                start = time.time()
                ids = [self.tile(owner, f"Question {i}?", figure_card(str(i), str(i)),
                                 now=start + i) for i in range(n)]
                t0 = time.monotonic()
                listed = self.b.insights_list(reader(owner))
                self.assertLess(time.monotonic() - t0, 5.0)
                self.assertEqual([i.id for i in listed.items], ids)
                self.assertEqual(listed.home.measures, ids)
                # the whole dashboard in one stream: each tile once, its own figure
                lines = list(self.b.insights_stream(reader(owner)))[1:]
                self.assertEqual(sorted(t["id"] for t in lines), sorted(ids))
                self.assertEqual({t["id"]: t["result"]["rows"][0][0] for t in lines},
                                 {tid: str(i) for i, tid in enumerate(ids)})

    # ------------------------------------------------------------------ what a reader may see

    def test_a_reader_never_sees_a_tile_they_did_not_ask(self):
        theirs = self.tile(B, "B's revenue?", figure_card())
        for who in (reader(A), reader(A, view_as=True), reader(B, view_as=True),
                    reader(B, canary=True)):
            with self.subTest(who=who.session):
                self.assertNotIn(theirs, [i.id for i in self.b.insights_list(who).items])
                with self.assertRaises(UserFacing) as caught:
                    self.b.insight_result(who, theirs, stored_only=True)
                self.assertEqual(caught.exception.code, "not_found")
        # viewing as someone shows no cards of anyone's: each answer is its own reader's
        self.assertEqual(self.b.insights_list(reader(B, view_as=True)).home.measures, [])

    def test_the_catalogue_is_not_listed_nor_served_as_a_measure_tile(self):
        self.tile(A, "Revenue?", figure_card())
        listed = {i.id for i in self.b.insights_list(reader(A)).items}
        self.assertFalse([i for i in listed if i.startswith("measure_")])
        for iid in ("measure_revenue", "measure_gross_margin", "measure_orders_booked"):
            with self.assertRaises(UserFacing) as caught:
                self.b.insight_result(reader(A), iid, stored_only=True)
            self.assertEqual(caught.exception.code, "not_found")
        self.assertFalse(hasattr(self.b, "insight_why_stream"))   # no fixed "why" engine

    # ------------------------------------------------------------------ no answer to show

    def test_a_tile_without_an_answer_says_so_never_a_blank_figure(self):
        asking = self.tile(A, "Being asked?", pin=False)
        with self.assertRaises(UserFacing) as caught:
            self.b.insight_result(reader(A), asking, stored_only=True)
        self.assertEqual(caught.exception.status, 425)   # being worked out
        failed = self.tile(A, "Failed?", pin=False)
        self.store.failed(A, failed, "Not answered: the run failed.", question="Failed?")
        with self.assertRaises(UserFacing) as caught:
            self.b.insight_result(reader(A), failed, stored_only=True)
        self.assertEqual((caught.exception.code, caught.exception.message),
                         ("tile_not_answered", "Not answered: the run failed."))
        self.assertEqual(self.b.insights_list(reader(A)).home.measures, [])

    def test_no_card_chosen_shows_the_models_own_words(self):
        tid = self.tile(A, "Why?", None, text="Because the supplier was late.")
        got = self.b.insight_result(reader(A), tid)
        self.assertEqual((got.columns, got.rows), (["answer"], [["Because the supplier was late."]]))
        self.assertEqual(self.b.insights_list(reader(A)).home.measures, [])


class CardBlock(unittest.TestCase):
    """The card block in the form the prompt shows it (one line) is taken, and a pinned answer
    whose block was written but never taken is bound from what it kept of its run."""

    RESULT = {"result": RID, "columns": ["month", "currency", "net"], "row_count": 2,
              "truncated": False,
              "rows": [{"cite": f"{RID}#row=0", "cells": ["2026-10-01", "CAD", "100.00"]},
                       {"cite": f"{RID}#row=1", "cells": ["2026-11-01", "CAD", "150.50"]}]}
    BLOCK = ('{"show":"figure","title":"Revenue","figure":"{{%s#row=1.net}}",'
             '"period":"November","chart":{"type":"line","result":"%s","x":"month",'
             '"y":["net"]}}' % (RID, RID))

    def test_every_written_form_of_the_block_is_taken(self):
        for text in (f"Up.\n\n```tile {self.BLOCK}\n```", f"Up.\n```tile {self.BLOCK} ```",
                     f"Up.\n```tile\n{self.BLOCK}\n```\n"):
            with self.subTest(text=text[-20:]):
                words, body = tp.take(text)
                self.assertEqual(body.strip(), self.BLOCK)
                self.assertNotIn("```", words)
        self.assertEqual(tp.take("```tiles\n{}\n```"), ("```tiles\n{}\n```", None))

    def test_a_kept_run_binds_its_card_without_a_query_or_a_model(self):
        answer = {"answer_id": "ans-rebound-1", "question": "Revenue?",
                  "_replay": {"v": 1, "today": "2026-12-09", "cannot": [], "beside": [],
                              "text": f"Up.\n\n```tile {self.BLOCK}\n```",
                              "calls": [{"statement": "SELECT 1", "arguments": {"sql": "SELECT 1"},
                                         "result": self.RESULT}]}}
        card = tp.rebound(answer)
        self.assertEqual((card["show"], card["figure"]), ("figure", "150.50"))
        self.assertEqual(card["figure_value"]["number"], "150.50")
        self.assertEqual(card["chart"]["series"][0]["values"], [100.0, 150.5])
        # an answer that holds its card (or has no kept run) is never bound again
        self.assertIsNone(tp.rebound({**answer, "answer_id": "ans-2", "presentation": None}))
        self.assertIsNone(tp.rebound({"answer_id": "ans-3", "question": "q"}))
        # a figure the kept results do not hold refuses the card, said
        bad = {**answer, "answer_id": "ans-4", "_replay": {
            **answer["_replay"], "text": answer["_replay"]["text"].replace("row=1", "row=9")}}
        self.assertIn("refused", tp.rebound(bad))


if __name__ == "__main__":
    unittest.main()
