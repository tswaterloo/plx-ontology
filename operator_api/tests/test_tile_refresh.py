"""Tile refresh pieces (``tile_refresh``) at the runner's boundary since 12-09: a data move,
an access change or the freshness choice reads, checks and asks nothing (only the person
asks); the person's Ask again asks in full; readers alike share one first answer; the check's
cost is its own stated figure. Evidence: isolated-fixture."""
from __future__ import annotations

import json
import unittest
from datetime import datetime
from decimal import Decimal
from unittest import mock

from operator_api import tile_refresh, tiles
from operator_api.tests.test_tiles import A, B, REV, Harness

RID = "sql://abcdef0123456789aaaa"
SQL = "SELECT supplier, late FROM purchase_orders ORDER BY late DESC"
WORDS = ("**{{" + RID + "#row=0.late}} orders from {{" + RID + "#row=0.supplier}} are late.**"
         "\n\n```tile\n" + json.dumps({"show": "figure", "title": "Late orders",
                                         "figure": "{{" + RID + "#row=0.late}}"}) + "\n```")


def result(rid: str, rows: list) -> dict:
    return {"result": rid, "columns": ["supplier", "late"], "total_rows": len(rows),
            "rows": [{"cite": f"{rid}#row={n}", "cells": list(r)} for n, r in enumerate(rows)]}


class Refresh(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {tiles.MODEL_ENV: "", tiles.EFFORT_ENV: "",
                                             tile_refresh.MODEL_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        self.h = h = Harness(self)
        self.rows = [["Acme", "4"], ["Birch", "2"]]
        self.extra_reads: list = []   # reads a run made beside its statement
        self.reads: list = []         # statements read again, as whom
        self.checks: list = []        # (model, prompt) of each check
        self.reply: object = '{"holds": true, "why": "Still the most late."}'
        self.unreadable = False
        asked = h.ask
        n = {"runs": 0}

        def run(reader, request, *, cache=None, quiet=False, run_settings=None, tile=False):
            for event, payload in asked(reader, request, cache=cache, quiet=quiet,
                                        run_settings=run_settings, tile=tile):
                if event == "answer":
                    n["runs"] += 1
                    aid = f"answer-{n['runs']}"
                    events = [{"type": "tool_call", "name": "plx.sql",
                               "arguments": {"sql": SQL},
                               "result": json.dumps(result(RID, self.rows))}, *self.extra_reads]
                    tile_refresh.note(aid, tile_refresh.record(
                        WORDS, events, datetime.now(tile_refresh.TZ).date()))
                    payload._dump.update(answer_id=aid, presentation={"show": "figure"})
                yield event, payload
        h.backend.ask = run
        h.reads["default"] = ["purchase_orders"]
        self.a = h.who(A)

        def read_sql(backend, reader, sql, seconds=None, ahead=False):
            from operator_api.errors import UserFacing
            self.reads.append((reader.key, sql, ahead))
            if self.unreadable:
                raise UserFacing("insight_withheld", "not yours", 403)
            if sql.endswith("FROM result"):
                return {**result("sql://eeee0000eeee", [["2"]]), "columns": ["suppliers"]}
            return result("sql://ffff0000ffff0000ffff", self.rows)

        def claude_call(model, system, prompt, *, feature, seconds, call=None, on_reply=None):
            self.checks.append((model, prompt))
            if isinstance(self.reply, str) and on_reply is not None:
                on_reply({"total_cost_usd": 0.0123, "result": self.reply})
            return self.reply
        for target, value in (("operator_api.insights.read_sql", read_sql),
                              ("operating.assist_readings.claude_call", claude_call)):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def look(self, who, *ids):
        """The person asks for these tiles (adds them / Ask again): ``TileStore.ask``."""
        q = {t["id"]: t["question"] for t in self.h.board(who).values()}
        return [self.h.store.ask(who.key, who.session.subject_oid, i, q[i], "first")
                for i in ids]

    def test_moved_data_or_access_refreshes_nothing_no_reads_no_check_no_run(self):
        # owner 12-09: only recompute when the person asks; the $0 re-read and the small
        # model's check ran on a look after a data move: neither runs now
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.assertEqual(len(self.h.asked), 1)
        self.h.marks["view:purchase_orders"] = "p2"
        self.rows = [["Acme", "7"]]
        self.h.store.seen(A, "a" * 8, [(REV, self.h.store.answer(A, REV)["question"])])
        self.h.doors[A] = "door-a-moved"
        for _ in range(3):
            tiles.run_due(self.h.backend)
        self.assertEqual((len(self.h.asked), self.reads, self.checks), (1, [], []))
        self.assertEqual(self.h.store.answer(A, REV)["status"], "ready")

    def test_the_readers_own_ask_again_always_asks_in_full(self):
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.h.store.ask(A, "a" * 8, REV, self.h.store.answer(A, REV)["question"], "asked")
        tiles.run_due(self.h.backend)
        self.assertEqual((len(self.h.asked), self.reads, self.checks), (2, [], []))

    def test_readers_alike_share_one_answer_and_no_one_else_takes_it(self):
        b = self.h.who(B)
        keys = {A: "k1", B: "k1"}
        curated = {"yes": True}
        for target, value in (
                ("operator_api.tile_refresh.share_key",
                 lambda backend, reader, question: keys.get(reader.key)),
                ("operator_api.ask_reopen.curated_only",
                 lambda backend, reader, statements: curated["yes"])):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        self.look(b, REV)
        counts = tiles.run_due(self.h.backend)
        self.assertEqual((counts.get("shared"), len(self.h.asked)), (1, 1))
        self.assertEqual(self.h.board(b)[REV]["text"], f"answer 1 for {A}")
        self.assertEqual(self.h.store.answer(B, REV)["door_mark"],
                         tiles._door(self.h.backend, b))   # held under B's own door
        # B presses Ask again: asked in full as B, never taken from the shared answer
        self.h.store.ask(B, "b" * 8, REV, self.h.store.answer(B, REV)["question"], "asked")
        tiles.run_due(self.h.backend)
        self.assertEqual([k for k, _q, _ in self.h.asked], [A, B])
        # another access (key), or reads beyond curated views: never shared
        for key_b, is_curated in (("k2", True), ("k1", False)):
            with self.subTest(key_b=key_b, curated=is_curated):
                self.setUp()
                keys[B], curated["yes"] = key_b, is_curated
                self.look(self.a, REV)
                tiles.run_due(self.h.backend)
                self.look(self.h.who(B), REV)
                tiles.run_due(self.h.backend)
                self.assertEqual([k for k, _q, _ in self.h.asked], [A, B])
                keys[B], curated["yes"] = "k1", True

    def test_an_answer_resting_on_the_readers_own_history_notes_or_memory_is_never_shared(self):
        with mock.patch("operator_api.ask_reopen.curated_only", lambda *a: True):
            for beside, shared in (([], True), (["plx.checking"], True),
                                   (["plx.history"], False), (["plx.notes"], False),
                                   (["plx.memory"], False), (["plx.ask_person"], False)):
                kept = {"v": tile_refresh.VERSION, "calls": [{"statement": SQL}],
                        "cannot": [], "beside": beside}
                self.assertEqual(tile_refresh.shareable(None, self.a, {tile_refresh.KEY: kept}),
                                 shared, beside)

    def test_a_catalogue_measure_is_never_read_again_or_shared(self):
        """12-09 owner (the late-PO tile anchored on the catalogue's fixed definition): a
        run's measure call is a read no statement of the model's makes again, and a record
        kept before that names one is never replayed or shared by the catalogue's
        statement: the question is asked again in full when the person asks."""
        today = datetime.now(tile_refresh.TZ).date()
        for args in ({"measure": "late_purchase_orders"},
                     {"measure": "revenue", "period": "2026-11"}):
            got = tile_refresh.record(WORDS, [{
                "type": "tool_call", "name": "plx.sql", "arguments": args,
                "result": json.dumps({**result(RID, self.rows),
                                      "measure": {"id": args["measure"], "sql": SQL}})}], today)
            self.assertEqual(got["calls"], [], args)
            self.assertEqual(got["cannot"], ["plx.sql measure"], args)
            self.assertEqual(tile_refresh.replayable(got), "reads_not_statements")
        old = {"v": tile_refresh.VERSION, "cannot": [], "beside": [],
               "calls": [{"statement": SQL, "arguments": {"measure": "late_purchase_orders"},
                          "result": result(RID, self.rows)}]}
        self.assertEqual(tile_refresh.replayable(old), "catalogue_measure")
        with mock.patch("operator_api.ask_reopen.curated_only", lambda *a: True):
            self.assertFalse(tile_refresh.shareable(None, self.a, {tile_refresh.KEY: old}))
            plain = {**old, "calls": [{**old["calls"][0], "arguments": {"sql": SQL}}]}
            self.assertTrue(tile_refresh.shareable(None, self.a, {tile_refresh.KEY: plain}))

    def test_share_key_leaves_out_who_and_is_never_made_for_an_owner_open_reader(self):
        from types import SimpleNamespace
        backend = SimpleNamespace(doors=SimpleNamespace(access_mark=lambda r: r.access),
                                  agent_ask=None, _memory_turn=lambda *a: ("", None))
        same = []
        with mock.patch("operator_api.door_value._rule_stamp", lambda: "rule"), \
                mock.patch.object(tiles.cache_mod, "_db_door_state", lambda b: (3, "x")), \
                mock.patch.object(tiles.cache_mod, "code_prompt_digest", lambda a: "code"), \
                mock.patch("operator_api.feedback.owner_open",
                           lambda s: getattr(s, "owner", False)):
            for key, access, owner in ((A, "m1", False), (B, "m1", False), (B, "m2", False),
                                       (B, "m1", True)):
                who = SimpleNamespace(key=key, access=access, session=SimpleNamespace(
                    key=key, owner=owner, view_as=False, canary=False))
                same.append(tile_refresh.share_key(backend, who, "Which POs are late?"))
        self.assertEqual(same[0], same[1])
        self.assertNotEqual(same[0], same[2])
        self.assertIsNone(same[3])

    def test_freshness_is_the_persons_choice_asked_once_and_remembered(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from fastapi.responses import JSONResponse
        from operator_api.errors import UserFacing
        app = FastAPI()
        app.add_exception_handler(UserFacing, lambda _r, e: JSONResponse(
            {"code": e.code}, status_code=e.status))
        tiles.install(app, self.h.backend, lambda: self.a)
        client = TestClient(app)
        self.assertIsNone(client.get("/api/tiles").json()["freshness"])
        self.assertEqual(client.put("/api/tiles/freshness", json={"freshness": "weekly"}
                                    ).status_code, 422)
        self.assertEqual(client.put("/api/tiles/freshness", json={"freshness": "hourly"}
                                    ).status_code, 200)
        self.assertEqual(client.get("/api/tiles").json()["freshness"], "hourly")
        # kept as the person's preference: it triggers no run (owner 12-09)
        self.look(self.a, REV)
        tiles.run_due(self.h.backend)
        client.put("/api/tiles/freshness", json={"freshness": "live"})
        self.h.marks["view:purchase_orders"] = "p2"
        client.post("/api/tiles/seen", json={"ids": [REV]})
        tiles.run_due(self.h.backend)
        self.assertEqual((len(self.h.asked), self.reads), (1, []))
        # morning: once a day, the first look of the day (US Eastern)
        evening = datetime(2026, 12, 8, 22, 0, tzinfo=tile_refresh.TZ).timestamp()
        self.assertFalse(tile_refresh.due("morning", evening, evening + 3600, 0))
        self.assertTrue(tile_refresh.due("morning", evening, evening + 3 * 3600, 0))
        self.assertFalse(tile_refresh.due(None, evening, evening + 60, 7200))

    def test_the_check_cost_is_the_calls_own_stated_figure(self):
        holds, why, spent = tile_refresh.check(
            "q", "before", "after", {"calls": [{"statement": SQL,
                                               "result": result(RID, [["Acme", "4"]])}]},
            [{"result": result(RID, [["Acme", "5"]])}], [0])
        self.assertEqual((holds, why, spent), (True, "Still the most late.", Decimal("0.0123")))


if __name__ == "__main__":
    unittest.main()
