"""Insights (operator_api/insights.py): the built-in definitions, who sees which rows of a
people view, the saved store (owner only, refused before anything is read or kept), and an
Ask chart that keeps the statement it was drawn from. isolated-fixture."""
from __future__ import annotations

import json
import re
import unittest

from operator_api import insights as ins
from operator_api import models as m
from operator_api.errors import UserFacing
from operating.tests import pg_testdb
from operator_api import memory as mem
from operator_api.tests.test_memory import Guard, reader

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

ME, OTHER, HIDDEN = "aaaaaaaa-0000-4000-8000-000000000001", \
    "aaaaaaaa-0000-4000-8000-000000000002", "aaaaaaaa-0000-4000-8000-000000000003"


def person_spec(scope: str) -> ins.Spec:
    return ins.Spec(id="x", title="t", about="a", sql="SELECT 1", person="person_id",
                    scope=scope)


def people_rows(n: int) -> list[list[str]]:
    return [[f"P{i}", str(i), f"aaaaaaaa-0000-4000-8000-{i:012d}"] for i in range(1, n + 1)]


class Rows(unittest.TestCase):
    cols = ["person", "n", "person_id"]

    def test_self_reader_sees_only_their_own_row_at_any_size(self):
        for n in (1, 10, 60):
            rows = people_rows(n)
            me = frozenset({rows[-1][2]})
            cols, kept, people = ins.visible_rows(person_spec("self"), self.cols, rows,
                                                  False, me, lambda p: False)
            self.assertEqual(cols, ["person", "n"])   # the id never leaves
            self.assertEqual(kept, [[f"P{n}", str(n)]])
            self.assertEqual(people, [rows[-1][2]])

    def test_everyone_reader_sees_every_row_but_the_hidden_and_excluded(self):
        for n in (1, 10, 60):
            rows = people_rows(n)
            hidden = rows[0][2]
            cols, kept, people = ins.visible_rows(person_spec("self"), self.cols, rows,
                                                  True, frozenset(), lambda p: p == hidden)
            self.assertEqual(len(kept), n - 1)
            self.assertEqual(len(set(people)), n - 1)   # none lost, none twice
            self.assertNotIn(hidden, people)
            self.assertNotIn(hidden, json.dumps(kept))

    def test_org_rows_for_everyone_minus_the_hidden_and_a_row_without_a_person_dropped(self):
        rows = people_rows(10) + [["nobody", "0", None], ["blank", "0", ""]]
        _, kept, _ = ins.visible_rows(person_spec("org"), self.cols, rows, False,
                                      frozenset(), lambda p: p.endswith("05"))
        self.assertEqual(len(kept), 9)

    def test_a_person_view_whose_result_lacks_the_person_column_shows_nothing(self):
        _, kept, _ = ins.visible_rows(person_spec("self"), ["person", "n"], [["P", "1"]],
                                      True, frozenset(), lambda p: False)
        self.assertEqual(kept, [])


class FakeWorker:
    def __init__(self, out):
        self.out, self.sql, self.how = out, [], []

    def run(self, reader, job, timeout=0, priority=0, long=False):
        self.how.append((priority, long))
        view = type("V", (), {})()
        view._call = lambda tool, args: (self.sql.append(args["sql"]), self.out)[1]
        return job(view)


class Backend(ins.InsightsMixin):
    def __init__(self, out, everyone, me=frozenset(), memory=None):
        self.reads = FakeWorker(out)
        self.scope = (everyone, me, lambda p: p == HIDDEN, True)
        self.memory = memory
        self.access = ("policy-1", False, "excl-1", "marks-1")   # the reader's access state
        if memory is None:   # no store database: the charts they pinned, held in memory
            self._insight_store = SavedCopies(pinned_specs())

    def _access_now(self, reader, screen=None):
        if isinstance(self.access, Exception):
            raise self.access
        return self.access

    def _team_scope(self, reader):
        return self.scope


class EveryRowTest(unittest.TestCase):
    """plx.sql shows one page of a result and holds the rest under its id: a tile's read
    pages on to the last row (no cut), and a failing later page fails the read."""

    def worker(self, total, page, fail_at=None):
        rows = [{"cite": f"sql://x#row={n}", "cells": [str(n)]} for n in range(total)]
        calls = []

        def call(tool, args):
            calls.append(dict(args))
            start = args.get("offset", 0)
            if fail_at is not None and start == fail_at:
                return {"error": {"code": "not_found", "message": "gone"}}
            got = rows[start:start + page]
            more = start + len(got) < total
            out = {"result": "sql://x", "columns": ["n"], "rows": got, "row_count": len(got),
                   "truncated": more, "profile": {"rows": total}}
            if more:
                out["profile"]["page"] = "read on"
            return out
        w = FakeWorker(None)
        w.run = lambda reader, job, timeout=0, priority=0, long=False: job(
            type("V", (), {"_call": staticmethod(call)})())
        return w, calls

    def test_every_row_of_a_paged_result_is_read(self):
        for total in (1, 10, 60, 450):
            b = Backend(None, everyone=True)
            b.reads, calls = self.worker(total, 200)
            got = ins.read_sql(b, reader("owner"), "SELECT n FROM t")
            self.assertEqual([r["cells"][0] for r in got["rows"]],
                             [str(n) for n in range(total)])
            self.assertFalse(got["truncated"])
            self.assertEqual(len(calls), 1 + (total - 1) // 200)

    def test_a_failing_later_page_is_an_error_not_a_whole_result(self):
        b = Backend(None, everyone=True)
        b.reads, _ = self.worker(450, 200, fail_at=200)
        with self.assertRaises(UserFacing):
            ins.read_sql(b, reader("owner"), "SELECT n FROM t")


class ReadQueueTest(unittest.TestCase):
    """Insight reads run on the page read workers, never the access workers (those decide
    every request's door: a dashboard's tiles held both and every page waited); a read
    nobody waits on goes after the page reads and as a long read."""

    def test_tile_reads_skip_the_access_workers_and_reads_ahead_yield(self):
        b = Backend(sql_out([["P", "1", "p1"]]), everyone=True)
        b.access_worker = FakeWorker(None)   # would fail the read if it were used
        ins.read_sql(b, reader("owner"), "SELECT 1")
        ins.read_sql(b, reader("owner"), "SELECT 2", ahead=True)
        self.assertEqual(b.access_worker.sql, [])
        self.assertEqual(b.reads.sql, ["SELECT 1", "SELECT 2"])
        self.assertEqual(b.reads.how, [(0, False), (ins.AHEAD_PRIORITY, True)])
        self.assertGreater(ins.AHEAD_PRIORITY, 2)   # after warm-ups (serving.WARM_PRIORITY)


def sql_out(rows, cols=("person", "mail_sent", "person_id")):
    return {"result": "sql://r", "columns": list(cols), "row_count": len(rows),
            "rows": [{"cite": f"sql://r#row={i}", "cells": r} for i, r in enumerate(rows)],
            "truncated": False, "as_of": "2026-11-18T00:00:00+00:00"}


OUTPUT = ("person", "mail_sent", "teams_sent", "person_id")


class CutListTest(unittest.TestCase):
    """A list the 200-row / 20 KB cap cut says how many rows the statement has in all."""

    def _backend(self, n_total, cut=True):
        rows = [[f"P{i}", "1", f"p{i}"] for i in range(5)]
        shown = dict(sql_out(rows), truncated=cut)
        count = {"columns": ["n"], "rows": [{"cells": [str(n_total)]}], "truncated": False}
        b = Backend(shown, everyone=True)

        def run(reader_, job, timeout=0, priority=0, long=False):
            view = type("V", (), {})()
            def call(tool, args):
                b.reads.sql.append(args["sql"])
                return count if "plx_all" in args["sql"] else shown
            view._call = call
            return job(view)
        b.reads.run = run
        return b

    def test_a_cut_result_carries_the_statements_real_row_count(self):
        b = self._backend(233)
        spec = ins.Spec(id="x", title="t", about="a", sql="SELECT 1",
                        chart={"kind": "bar", "x": "person", "y": ["mail_sent"]})
        got = ins.result(b, reader("owner"), spec, b.scope)
        self.assertEqual((got.row_count, got.truncated, got.total_rows), (5, True, 233))
        if got.drawn:
            self.assertEqual(got.drawn.rows_total, 233)
        self.assertTrue(any("plx_all" in q for q in b.reads.sql))

    def test_a_statement_the_team_rule_can_drop_rows_of_has_no_total_not_a_wrong_one(self):
        b = self._backend(233)
        spec = ins.Spec(id="x", title="t", about="a", sql="SELECT 1", person="person_id")
        got = ins.result(b, reader("owner"), spec, b.scope)
        self.assertTrue(got.truncated)
        self.assertIsNone(got.total_rows)

    def test_a_whole_result_makes_no_second_read(self):
        b = self._backend(5, cut=False)
        got = b.insight_result(reader("owner"), TEAM)
        self.assertEqual((got.truncated, got.total_rows), (False, None))
        self.assertFalse(any("plx_all" in q for q in b.reads.sql))

    def test_a_count_that_fails_says_unknown_not_the_cut_count(self):
        b = self._backend(0)
        orig = b.reads.run
        def run(reader_, job, timeout=0, priority=0, long=False):
            view = type("V", (), {})()
            def call(tool, args):
                if "plx_all" in args["sql"]:
                    return {"error": {"code": "too_costly", "message": "x"}}
                return sql_out([["P", "1", "p"]], ("person", "mail_sent", "person_id")) | {"truncated": True}
            view._call = call
            return job(view)
        b.reads.run = run
        got = b.insight_result(reader("owner"), TEAM)
        self.assertTrue(got.truncated)
        self.assertIsNone(got.total_rows)


class Mixin(unittest.TestCase):
    rows = [["Me", 3, 1, ME], ["Other", 9, 2, OTHER], ["Hidden", 7, 3, HIDDEN]]

    def test_unknown_ids_and_a_door_refusal_fail_closed(self):
        b = Backend({"error": {"code": "not_ready", "message": "rebuilt"}}, everyone=True)
        # an id the reader has no chart of (a retired built-in's too: org_span) is not found
        for iid in ("no_such", "s99", "../x", "org_span"):
            with self.assertRaises(UserFacing) as e:
                b.insight_result(reader("owner"), iid)
            self.assertEqual(e.exception.status, 404)
        with self.assertRaises(UserFacing) as e:
            b.insight_result(reader("owner"), TEAM)
        self.assertEqual((e.exception.code, e.exception.status), ("insight_not_ready", 503))

    def test_a_tile_that_cannot_be_read_says_what_is_missing(self):
        """plx.sql's own error texts (operating/ontology_tools_sql.py) -> what the reader is
        told: a column the business views declare but the served tables lack names it and
        says it is not built yet; never a nudge to rephrase a tile nobody typed."""
        cases = [
            ({"code": "sql_error", "message": "column s.person_id does not exist"},
             "insight_not_built", 503, "staff.person_id"),
            ({"code": "sql_error", "message": 'column "person_id" does not exist'},
             "insight_not_built", 503, "staff.person_id"),
            ({"code": "sql_error", "message": 'column "no_such_col" does not exist'},
             "insight_gone", 422, "no_such_col"),
            ({"code": "unknown_view", "message": 'relation "biz.no_such_view" does not exist'},
             "insight_gone", 422, "no_such_view"),
            ({"code": "timeout", "message": "the query ran past 10 s"},
             "insight_too_slow", 504, "10-second"),
            ({"code": "not_readable", "message": "outside"}, "insight_withheld", 403, "outside"),
            ({"code": "busy", "message": "8 plx.sql calls"}, "busy", 503, "busy"),
            ({"code": "something_new", "message": "x"}, "insight_unreadable", 503, "Refresh"),
            ({}, "insight_unreadable", 503, "Refresh"),
        ]
        for err, code, status, said in cases:
            with self.subTest(err=err):
                b = Backend({"error": err} if err else {"rows": []}, everyone=True)
                with self.assertRaises(UserFacing) as e:
                    b.insight_result(reader("owner"), TEAM)
                self.assertEqual((e.exception.code, e.exception.status), (code, status))
                self.assertIn(said, e.exception.message)
                self.assertNotIn("rephras", e.exception.message.lower())
                self.assertNotIn("does not exist", e.exception.message)


def person(principal, *, access=None, expires=None):
    import time as _t
    session = type("S", (), {"principals": frozenset({principal}), "clearance": "internal",
                             "access": access, "view_as": False, "canary": False,
                             "expired": lambda self: expires is not None and _t.time() >= expires})()
    return type("R", (), {"key": principal, "session": session, "display_name": principal,
                          "email": None})()


class Later:
    """A keeper's pool whose submitted reads run only at ``run()`` (in order, on this thread)."""

    def __init__(self) -> None:
        self.queued: list = []

    def submit(self, fn, *args, **kwargs):
        from concurrent.futures import Future
        done: Future = Future()
        self.queued.append((done, fn, args, kwargs))
        return done

    def run(self) -> None:
        while self.queued:
            done, fn, args, kwargs = self.queued.pop(0)
            try:
                done.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - kept on the future, as a pool does
                done.set_exception(exc)


class KeptAnswers(unittest.TestCase):
    """insights_cache: a tile's answer is kept per reader under the door stamp it was read
    under, never served to another reader or another grant, read once when opened at once."""

    def setUp(self):
        from operator_api import insights_cache as ic
        self.ic = ic
        self.now, self.stamp, self.reads = [0.0], [7], []

    def kept(self, fresh=300.0):
        return self.ic.Kept(lambda: self.stamp[0], fresh=fresh, clock=lambda: self.now[0])

    def read(self, value):
        def go():
            self.reads.append(value)
            return value
        return go

    def test_another_reader_or_grant_never_gets_a_kept_answer(self):
        k = self.kept()
        a, b = self.ic.reader_key(person("employee:a")), self.ic.reader_key(person("employee:b"))
        a_full = self.ic.reader_key(person("employee:a", access="full_read:x"))
        self.assertEqual(k.get((a, "S"), self.read("A")), "A")
        self.assertEqual(k.get((a, "S"), self.read("A2")), "A")      # kept for a
        self.assertEqual(k.get((b, "S"), self.read("B")), "B")       # b reads their own
        self.assertEqual(k.get((a_full, "S"), self.read("AF")), "AF")  # a under a new grant
        self.assertEqual(self.reads, ["A", "B", "AF"])
        self.assertIsNone(self.ic.reader_key(type("R", (), {"session": None})()))

    def test_a_moved_or_unreadable_door_stamp_or_age_reads_again(self):
        k, key = self.kept(), ("p",)
        k.get((key, "S"), self.read(1))
        self.stamp[0] = 8                                   # the door changed: read now
        self.assertEqual(k.get((key, "S"), self.read(2)), 2)
        self.stamp[0] = None                                # unreadable: never kept
        self.assertEqual(k.get((key, "S"), self.read(3)), 3)
        self.assertEqual(k.get((key, "S"), self.read(4)), 4)
        self.stamp[0] = 8
        self.now[0] = 299.0
        self.assertEqual(k.get((key, "S"), self.read(5)), 2)   # still the one read under 8
        self.now[0] = 301.0
        self.assertEqual(k.get((key, "S"), self.read(6)), 6)   # stale
        self.assertEqual(k.get((key, "S"), self.read(7), again=True), 7)   # Refresh
        broken = self.ic.Kept(lambda: 1 / 0, fresh=300.0)
        self.assertEqual(broken.get((key, "S"), self.read(8)), 8)
        self.assertEqual(broken.get((key, "S"), self.read(9)), 9)

    def test_opened_at_once_one_read_and_a_failed_read_is_everyone_s_error(self):
        import threading
        k, gate, started = self.kept(), threading.Event(), threading.Event()

        def slow():
            started.set()
            gate.wait(5)
            self.reads.append("x")
            return "x"
        out = []
        first = threading.Thread(target=lambda: out.append(k.get(("p", "S"), slow)))
        first.start()
        started.wait(5)
        second = threading.Thread(target=lambda: out.append(k.get(("p", "S"), self.read("y"))))
        second.start()
        gate.set()
        first.join(5), second.join(5)
        self.assertEqual((out, self.reads), (["x", "x"], ["x"]))

        def boom():
            raise TimeoutError("slow")
        with self.assertRaises(TimeoutError):
            k.get(("p", "T"), boom)
        self.assertEqual(k.get(("p", "T"), self.read("ok")), "ok")   # not kept as failed

    def test_kept_on_disk_is_served_after_a_restart_only_as_it_was_read(self):
        import tempfile
        import time as _t
        from operator_api.page_store import PageStore
        with tempfile.TemporaryDirectory() as tmp:
            store = PageStore(__import__("pathlib").Path(tmp), code="c1")
            offset = [0.0]

            def kept():   # a process: its own memory, the same file
                return self.ic.Kept(lambda: self.stamp[0], fresh=300.0, disk=store,
                                    wall=lambda: _t.time() + offset[0])
            a = self.ic.reader_key(person("employee:a"))
            b = self.ic.reader_key(person("employee:b"))
            a_full = self.ic.reader_key(person("employee:a", access="full_read:x"))
            kept().get((a, "S"), self.read("A"))
            again = kept()                                          # restarted
            self.assertEqual(again.get((a, "S"), self.read("A2")), "A")   # from the file
            self.assertLess(again.age((a, "S")), 5)
            self.assertEqual(kept().get((b, "S"), self.read("B")), "B")     # never a's
            self.assertEqual(kept().get((a_full, "S"), self.read("AF")), "AF")
            self.assertEqual(kept().get((a, "T"), self.read("AT")), "AT")   # another statement
            self.stamp[0] = 8                                       # the door moved
            self.assertEqual(kept().get((a, "S"), self.read("A8")), "A8")
            self.stamp[0] = None                                    # unreadable: nothing kept
            self.assertEqual(kept().get((a, "S"), self.read("AN")), "AN")
            self.assertIsNone(kept().age((a, "S")))
            self.stamp[0] = 7                                       # back: the file's A again
            self.assertEqual(kept().get((a, "S"), self.read("A7")), "A")
            # stale on disk: served only with a read behind it (``later``), never past
            # ``stale_most``; a Refresh reads now
            offset[0] = 400.0
            self.assertEqual(kept().get((a, "S"), self.read("A9")), "A9")   # no later: now
            asked = []
            late = self.ic.Kept(lambda: self.stamp[0], fresh=300.0, disk=store,
                                later=asked.append, wall=lambda: _t.time() + offset[0])
            offset[0] = 700.0
            self.assertEqual(late.get((a, "S"), self.read("A10")), "A9")
            self.assertEqual(asked, [(a, "S")])
            self.assertEqual(late.get((a, "S"), self.read("A11"), again=True), "A11")
            offset[0] = 1000.0 + self.ic.STALE_MOST_SECONDS
            fresh_proc = self.ic.Kept(lambda: self.stamp[0], fresh=300.0, disk=store,
                                      later=asked.append, wall=lambda: _t.time() + offset[0])
            self.assertEqual(fresh_proc.get((a, "S"), self.read("A12")), "A12")
            self.assertEqual(len(asked), 1)
            self.assertEqual(self.reads, ["A", "B", "AF", "AT", "A8", "AN", "A9", "A11",
                                          "A12"])

    def test_a_tile_kept_on_disk_survives_a_deploy_only_for_the_same_statement_and_door(self):
        import tempfile
        from operator_api.page_store import PageStore
        with tempfile.TemporaryDirectory() as tmp:
            path = __import__("pathlib").Path(tmp)

            def deployed(code):   # a process of one code version: its own memory, the same file
                return self.ic.Kept(lambda: self.stamp[0], fresh=300.0,
                                    disk=PageStore(path, code=code),
                                    disk_code=self.ic.INSIGHT_FORMAT)
            a = self.ic.reader_key(person("employee:a"))
            deployed("code-1").get((a, "S"), self.read("A"))
            new = deployed("code-2")                                 # a deploy
            self.assertEqual(new.get((a, "S"), self.read("A2")), "A")  # not thrown away
            self.assertEqual(new.get((a, "T"), self.read("T")), "T")   # another statement: read
            self.stamp[0] = 8                                          # the door moved
            self.assertEqual(deployed("code-3").get((a, "S"), self.read("A8")), "A8")
            b = self.ic.reader_key(person("employee:b"))
            self.assertEqual(deployed("code-3").get((b, "S"), self.read("B")), "B")   # never a's
            self.stamp[0] = 7
            new.drop((a, "S"))   # a failed re-read drops it for every version
            self.assertEqual(deployed("code-4").get((a, "S"), self.read("A9")), "A9")
            self.assertEqual(self.reads, ["A", "T", "A8", "B", "A9"])

    def test_a_stale_answer_is_served_while_the_keeper_reads_it_again_as_that_reader(self):
        k = self.kept()
        keeper = self.ic.Keeper(k, lambda r, sql: self.reads.append((r.key, sql)) or "new",
                                clock=lambda: self.now[0])
        a = person("employee:a")
        key = (self.ic.reader_key(a), "S")
        keeper.opened(a, "S")
        self.assertEqual(k.get(key, self.read("old")), "old")
        self.now[0] = 400.0                                   # stale, same door
        self.assertEqual(k.get(key, self.read("now")), "old")   # served, read behind it
        keeper.pool().shutdown(wait=True)
        self.assertEqual(self.reads, ["old", ("employee:a", "S")])
        self.assertEqual(k.get(key, self.read("x")), "new")
        # a reader the keeper never saw (or whose session ended): read now, nothing stale
        b = person("employee:b")
        kb = (self.ic.reader_key(b), "S")
        k.get(kb, self.read("b-old"))
        self.now[0] = 800.0
        self.assertEqual(k.get(kb, self.read("b-now")), "b-now")

    def test_a_read_behind_a_stale_tile_that_fails_leaves_no_old_tile(self):
        """A reader whose access narrowed: the read behind the stale tile is refused, and
        the old tile is not served again from memory or the kept file."""
        import tempfile
        from operator_api.page_store import PageStore
        with tempfile.TemporaryDirectory() as tmp:
            store = PageStore(__import__("pathlib").Path(tmp), code="c1")
            k = self.ic.Kept(lambda: self.stamp[0], fresh=300.0, clock=lambda: self.now[0],
                             disk=store)

            def refused(r, sql):
                raise ins.Refused("insight_refused", "x")
            keeper = self.ic.Keeper(k, refused, clock=lambda: self.now[0])
            a = person("employee:a")
            key = (self.ic.reader_key(a), "S")
            keeper.opened(a, "S")
            self.assertEqual(k.get(key, self.read("old")), "old")
            self.now[0] = 400.0
            self.assertEqual(k.get(key, self.read("x")), "old")   # served, read behind it
            keeper.pool().shutdown(wait=True)                      # ... which was refused
            self.assertIsNone(k.age(key))                          # none in memory
            self.assertIsNone(k._from_disk(key, 7))                # nor on disk
            self.assertEqual(k.get(key, self.read("now")), "now")

    def test_listing_reads_ahead_and_the_tile_opens_from_it_as_that_reader(self):
        b = saved_backend(sql_out(PEOPLE_ROWS, OUTPUT), everyone=True)
        team = b._insight_store.by_builtin["team_output"]   # a chart the person pinned
        b._insight_keep = self.ic.Keeper(self.kept(), lambda r, sql: ins.read_now(b, r, sql))
        owner = person("employee:owner")
        listed = b.insights_list(owner)
        b._insight_keep.pool().shutdown(wait=True)        # the reads ahead are done
        n = len(b.reads.sql)
        self.assertEqual(n, len({s.sql for s in b._insight_store.specs}))   # each statement once
        got = b.insight_result(owner, team)
        self.assertEqual(len(b.reads.sql), n)                       # from the read ahead
        self.assertEqual([r[0] for r in got.rows], ["Me", "Other"])  # Team rule applied now
        self.assertIn(team, [i.id for i in listed.items])
        other = person("employee:other")
        b.insight_result(other, team)
        self.assertEqual(len(b.reads.sql), n + 1)                   # never the owner's

    def test_a_tile_whose_fresh_read_cannot_finish_serves_its_last_good_answer(self):
        """11-21 live: six tiles 504 together after 30 s while the business tables were being
        refreshed (the door stamp moved, so nothing kept was current). The reader's own last
        good answer is served with the time it was read; another reader, a refusal about
        access, and an answer older than ``LAST_GOOD_SECONDS`` still get the error."""
        b = Backend(sql_out(PEOPLE_ROWS, OUTPUT), everyone=True)
        # the keeper's background re-reads run when the test says (``Later``), not whenever
        # a thread gets to them: which answer a call sees must not depend on that timing
        later = Later()
        b._insight_keep = self.ic.Keeper(self.kept(), lambda r, sql: ins.read_now(b, r, sql),
                                         pool=later)
        owner, other = person("employee:owner"), person("employee:other")
        first = b.insight_result(owner, TEAM)
        self.assertEqual([r[0] for r in first.rows], ["Me", "Other"])
        self.stamp[0] = 8                       # the views refresh moved every reader's stamp

        def refuse(code):
            def run(reader, job, timeout=0, priority=0, long=False):
                if code == "timeout":
                    raise TimeoutError("30 s")
                view = type("V", (), {})()
                view._call = lambda tool, args: {"error": {"code": code, "message": "m"}}
                return job(view)
            return run
        real = b.reads.run
        b.reads.run = refuse("timeout")
        got = b.insight_result(owner, TEAM)
        self.assertEqual(got.rows, first.rows)
        self.assertEqual(got.read_at, first.read_at)           # says when it was read
        for again in (False, True):                             # a person's Refresh too
            self.assertEqual(b.insight_result(owner, TEAM, again=again).rows,
                             first.rows)
        b.reads.run = refuse("not_ready")
        self.assertEqual(b.insight_result(owner, TEAM).rows, first.rows)
        with self.assertRaises(UserFacing) as e:                # never another reader's
            b.insight_result(other, TEAM)
        self.assertEqual(e.exception.code, "insight_not_ready")
        # a grant revoked, a source re-marked or an exclusion added since the read (the
        # access state moved), or a state that cannot be read now: the error stands
        for moved in (("policy-2", False, "excl-1", "marks-1"),       # a grant revoked
                      ("policy-1", False, "excl-1", "marks-2"),       # a source re-marked
                      ("policy-1", False, "excl-2", "marks-1"),       # an exclusion added
                      None, RuntimeError("undecided")):
            with self.subTest(access=moved):
                b.access = moved
                b.reads.run = refuse("timeout")
                with self.assertRaises(UserFacing) as e:
                    b.insight_result(owner, TEAM)
                self.assertEqual(e.exception.code, "insight_too_slow")
        b.access = ("policy-1", False, "excl-1", "marks-1")
        b.reads.run = refuse("timeout")
        self.assertEqual(b.insight_result(owner, TEAM).rows, first.rows)   # same again
        b.reads.run = refuse("not_readable")                    # access refused: no old tile
        later.run()      # the re-read the last call started meets the refusal: the old one goes
        with self.assertRaises(UserFacing) as e:
            b.insight_result(owner, TEAM)
        self.assertEqual(e.exception.code, "insight_withheld")
        b.reads.run = refuse("timeout")
        self.now[0] += self.ic.LAST_GOOD_SECONDS + 1            # too old to stand for a read
        with self.assertRaises(UserFacing) as e:
            b.insight_result(owner, TEAM)
        self.assertEqual(e.exception.code, "insight_too_slow")
        b.reads.run = real

    def test_kept_warm_only_while_the_session_is_valid(self):
        import time as _t
        from concurrent.futures import wait
        k = self.kept()
        keeper = self.ic.Keeper(k, lambda r, sql: self.reads.append((r.key, sql)) or "v",
                                clock=lambda: self.now[0])
        live, gone = person("employee:a"), person("employee:b", expires=_t.time() - 1)
        keeper.opened(live, "S")
        keeper.opened(gone, "S")
        wait(keeper.tick())
        self.assertEqual(self.reads, [("employee:a", "S")])        # the expired one: not read
        wait(keeper.tick())
        self.assertEqual(len(self.reads), 1)                        # fresh: not read again
        self.now[0] = 200.0
        wait(keeper.tick())
        self.assertEqual(len(self.reads), 2)                        # going stale: read ahead
        self.now[0] = 200.0 + 3601
        wait(keeper.tick())
        self.assertEqual(len(self.reads), 2)                        # quiet an hour: forgotten


class SavedCopies:
    """A person's pinned charts (``Store``) holding copies of the declared statements: the
    dashboard lists what people saved, never a catalogue (owner 12-09)."""

    def __init__(self, specs):
        import dataclasses
        self.specs = [dataclasses.replace(sp, id=f"s{n}", saved=True)
                      for n, sp in enumerate(specs, start=1)]
        self.by_builtin = {sp.id: f"s{n}" for n, sp in enumerate(specs, start=1)}

    def list_and_layout(self, owner):
        return list(self.specs), ([], [])

    def list(self, owner):
        return list(self.specs)

    def get(self, owner, sid):
        return next((sp for sp in self.specs if sp.id == sid), None)


# what a people statement reads in these tests (person, mail sent, teams sent, person id)
# the pinned people chart's id in every test backend's store (``pinned_specs``' first)
TEAM = "s1"
PEOPLE_ROWS = [["Me", 3, 1, ME], ["Other", 9, 2, OTHER], ["Hidden", 7, 3, HIDDEN]]


def pinned_specs() -> list:
    """Two charts a person pinned (the dashboard lists only what people saved: the declared
    built-ins are retired, owner 12-09): one of person rows, one company-wide."""
    return [ins.Spec(id="team_output", title="Work sent per person", about="per person",
                     sql="SELECT s.name AS person, count(DISTINCT e.message_id) AS mail_sent, "
                         "0 AS teams_sent, s.person_id FROM staff s JOIN emails e ON "
                         "e.sender = s.email GROUP BY s.name, s.person_id",
                     person="person_id", scope="self", group="Team"),
            ins.Spec(id="mail_total", title="Mail sent", about="all mail sent",
                     sql="SELECT count(*) AS mail_sent FROM emails", group="Mail")]


def saved_backend(out, everyone, me=frozenset()):
    b = Backend(out, everyone=everyone, me=me)
    b._insight_store = SavedCopies(pinned_specs())
    return b


class StreamedDashboard(unittest.TestCase):
    """``insights_stream``: the whole dashboard in one response (the list, then a line per
    tile), each tile through the same door as its own request."""

    def lines(self, b, who):
        """The stream as a person sees it once the background reads have stored the tiles: the
        first stream computes nothing (every tile is waiting), the reads it started finish,
        the next stream draws the stored values."""
        from operator_api import insights_cache as ic
        if b._insight_keep is None:      # a door stamp that holds (without one nothing is stored)
            b._insight_keep = ic.Keeper(
                ic.Kept(lambda: 7, fresh=300.0),
                lambda r, sql: b._insight_read(r, sql, ic.AHEAD_SECONDS, ahead=True))
        first = list(b.insights_stream(who))
        self.assertTrue(all(t.keys() & {"result", "waiting", "error"} for t in first[1:]))
        keeper = b._insight_keeper()
        keeper.pool().shutdown(wait=True)
        keeper._pool = None
        return list(b.insights_stream(who))

    def test_a_view_as_and_a_canary_session_are_streamed_no_ones_tiles(self):
        """A session that views as someone lists nothing of the person's (their pinned charts
        and tiles are their own) and nothing is read for it; neither it nor the canary is given
        a tile card (each tile is asked as its own reader)."""
        b = saved_backend(sql_out(PEOPLE_ROWS, OUTPUT), everyone=True)
        viewing, canary = person("employee:owner"), person("employee:owner")
        viewing.session.view_as = True
        canary.session.canary = True
        lines = list(b.insights_stream(viewing))
        self.assertEqual((lines[0]["list"]["items"], lines[1:]), ([], []))
        self.assertEqual(lines[0]["list"]["home"]["measures"], [])
        self.assertEqual(b.reads.sql, [])
        lines = list(b.insights_stream(canary))
        self.assertEqual(lines[0]["list"]["home"]["measures"], [])
        self.assertTrue(all(i["id"].startswith("s") for i in lines[0]["list"]["items"]))

    def test_one_tile_that_cannot_be_read_is_its_own_error_line_never_the_streams(self):
        b = saved_backend(sql_out(PEOPLE_ROWS, OUTPUT), everyone=True)
        real = b.reads.run

        def run(reader, job, timeout=0, priority=0, long=False):
            view = type("V", (), {})()

            def call(tool, args):
                if "mail_sent" in args["sql"] and "teams_sent" in args["sql"]:
                    return {"error": {"code": "not_ready", "message": "rebuilt"}}
                return b.reads.out
            view._call = call
            return job(view)
        b.reads.run = run
        got = self.lines(b, person("employee:owner"))
        failed = [t for t in got[1:] if "error" in t]
        self.assertTrue(failed)
        self.assertTrue(all(t["error"]["code"] == "insight_not_ready" and t["error"]["status"] == 503
                            for t in failed))
        self.assertTrue(any("result" in t for t in got[1:]))
        b.reads.run = real

    def test_an_unexpected_failure_says_nothing_of_its_cause(self):
        b = saved_backend(sql_out(PEOPLE_ROWS, OUTPUT), everyone=True)

        def boom(*a, **k):
            raise RuntimeError("secret /path detail")
        b.reads.run = boom
        with self.assertLogs("operator_api.insights", level="ERROR"):
            got = self.lines(b, person("employee:owner"))
        errs = [t["error"] for t in got[1:] if "error" in t]
        # a background read that failed is said (typed), never "waiting" for ever
        self.assertEqual(len(errs), len(got[1:]))
        self.assertTrue(errs)
        self.assertTrue(all(e["status"] in (500, 503) for e in errs))
        self.assertNotIn("secret", json.dumps(got))


class Saved(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db, cls.dsn = pg_testdb.create_db()
        from operating.pg import migrate
        with psycopg.connect(cls.dsn) as conn:
            migrate.migrate(conn, values={"embed_model": "m", "embed_dim": 3})
        cls.memory = mem.Memory.for_dsn(cls.dsn, sync=True)

    @classmethod
    def tearDownClass(cls):
        cls.memory.pool.close()
        pg_testdb.drop_db(cls.db)

    def setUp(self):
        with psycopg.connect(self.dsn) as conn:
            conn.execute("DELETE FROM insights.run")
            conn.execute("DELETE FROM insights.insight")
        self.memory.guard = lambda: Guard()
        self.memory.names = lambda: frozenset({"quinn harrow", "quinn", "harrow"})
        self.b = Backend(sql_out([["A", 1, ME]], ("customer", "total", "person_id")),
                         everyone=True, memory=self.memory)

    def body(self, **kw):
        return m.InsightSave(**{"title": "Top customers", "question": "top customers",
                                "sql": "SELECT customer, total FROM sales_orders",
                                "chart": {"kind": "bar", "x": "customer", "y": ["total"]},
                                **kw})

    def test_pinned_reads_again_for_its_owner_only(self):
        ana, ben = reader("ana"), reader("ben")
        saved = self.b.insight_save(ana, self.body())
        self.assertTrue(saved.saved and saved.id.startswith("s"))
        self.assertIn(saved.id, [i.id for i in self.b.insights_list(ana).items])
        self.assertNotIn(saved.id, [i.id for i in self.b.insights_list(ben).items])
        got = self.b.insight_result(ana, saved.id)
        self.assertEqual((got.columns, got.rows), (["customer", "total", "person_id"],
                                                   [["A", "1", ME]]))
        for who in (ben,):
            with self.assertRaises(UserFacing) as e:
                self.b.insight_result(who, saved.id)
            self.assertEqual(e.exception.status, 404)
            self.assertFalse(self.b.insight_delete(who, saved.id))
        self.assertTrue(self.b.insight_delete(ana, saved.id))
        self.assertNotIn(saved.id, [i.id for i in self.b.insights_list(ana).items])

    def test_a_table_pinned_by_its_result_handle_never_sends_its_statement(self):
        """Pin a cited table by its stored handle (owner 12-09: no SQL for people): the tile
        has no statement anywhere in its payload, reads the stored one again as whoever opens
        it, and only its own reader can pin the handle."""
        import tempfile
        from operator_api import ask_queries
        ana, ben = reader("ana"), reader("ben")
        sql = "SELECT customer, total FROM sales_orders"
        rid = "a1b2c3d4e5f60718293a"
        with tempfile.TemporaryDirectory() as tmp:
            self.b.state_dir = tmp
            ask_queries.store_for(self.b).put({
                "rid": rid, "at": "2026-12-09T00:00:00+00:00", "reader": ana.key,
                "about": "views", "statement": sql, "columns": ["customer", "total"],
                "rows": [["A", 1]], "records": 1, "described": "Totals by customer"})
            body = self.body(sql=None, result="sql://" + rid, described="ignored words")
            with self.assertRaises(UserFacing) as e:
                self.b.insight_save(ben, body)         # not their result: not found
            self.assertEqual(e.exception.status, 404)
            saved = self.b.insight_save(ana, body)
            self.assertNotIn("sales_orders", saved.model_dump_json())
            self.assertEqual(saved.about, "Totals by customer")
            before = len(self.b.reads.sql)
            got = self.b.insight_result(ana, saved.id)      # opening/asking again re-reads
            self.assertEqual(len(self.b.reads.sql), before + 1)
            self.assertEqual(self.b.reads.sql[-1], sql)
            self.assertEqual(got.rows, [["A", "1", ME]])
            mine = [i for i in self.b.insights_list(ana).items if i.id == saved.id]
            self.assertEqual(len(mine), 1)
            for out in (got.model_dump_json(), mine[0].model_dump_json()):
                self.assertNotIn("sales_orders", out)
                self.assertNotIn("SELECT", out)
            self.assertEqual(got.sql, "")
            self.assertIsNone(got.work)
            self.assertIsNone(got.drawn.sql)
            self.assertEqual(got.about, "Totals by customer")
        for both in ({"sql": sql, "result": "sql://" + rid}, {"sql": None, "result": None},
                     {"sql": None, "result": "sql://nothex"}):
            with self.assertRaises(ValueError):
                self.body(**both)

    def test_refused_before_anything_is_read_or_kept(self):
        ana = reader("ana")
        cases = [(self.body(sql="DELETE FROM customers"), "insight_invalid_sql"),
                 (self.body(sql="SELECT 1; SELECT 2"), "insight_invalid_sql"),
                 (self.body(chart={"kind": "bar", "x": "customer", "y": ["margin"]}),
                  "insight_chart")]
        for body, code in cases:
            with self.assertRaises(UserFacing) as e:
                self.b.insight_save(ana, body)
            self.assertEqual(e.exception.code, code)
        viewing = reader("ana")
        viewing.session.view_as = True
        with self.assertRaises(UserFacing) as e:
            self.b.insight_save(viewing, self.body())
        self.assertEqual(e.exception.code, "view_as_refused")
        self.memory.guard = lambda: None   # the exclusion undecidable: nothing is kept
        with self.assertRaises(UserFacing) as e:
            self.b.insight_save(ana, self.body())
        self.assertEqual(e.exception.code, "insight_not_saved")
        self.assertEqual(self.b.reads.sql, ["SELECT customer, total FROM sales_orders"])
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM insights.insight").fetchone(),
                             (0,))


    def test_0046_applied_to_postgres_keeps_tiles_and_runs_without_business_rows(self):
        with psycopg.connect(self.dsn) as conn:
            cols = {t: [r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                "'insights' AND table_name = %s ORDER BY ordinal_position", (t,))]
                for t in ("insight", "run")}
        self.assertTrue({"owner", "sql", "chart", "schedule", "notify", "deleted_at"}
                        <= set(cols["insight"]), cols)
        self.assertTrue(cols["run"])

    def test_viewing_as_someone_lists_and_opens_none_of_their_saved(self):
        ana = reader("ana")
        saved = self.b.insight_save(ana, self.body())
        viewing = reader("ana")
        viewing.session.view_as = True
        listed = self.b.insights_list(viewing)
        self.assertFalse(listed.saving)
        self.assertFalse([i for i in listed.items if i.saved])
        with self.assertRaises(UserFacing) as e:
            self.b.insight_result(viewing, saved.id)
        self.assertEqual(e.exception.status, 404)

    def test_a_chart_its_rows_cannot_carry_is_refused_with_the_reason(self):
        self.b.reads.out = sql_out([["A", "CAD", "1"], ["B", "USD", "2"]],
                                   ("customer", "currency", "total"))
        with self.assertRaises(UserFacing) as e:
            self.b.insight_save(reader("ana"), self.body(
                sql="SELECT customer, currency, total FROM customers",
                chart={"kind": "pie", "x": "customer", "y": ["total"]}))
        self.assertEqual(e.exception.code, "insight_chart")
        self.assertIn("more than one currency", e.exception.message)


class AskChartKeepsItsStatement(unittest.TestCase):
    def test_a_chart_names_the_statement_of_the_result_it_draws(self):
        from operator_api.simple_ask import charts
        sql = "SELECT customer, total FROM sales_orders"
        events = [{"type": "tool_call", "name": "plx.sql", "arguments": {"sql": sql},
                   "is_error": False, "result": json.dumps(sql_out(
                       [["A", 3, ME]], ("customer", "total", "person_id")))}]
        text = ('Top.\n```chart\n{"type": "bar", "title": "T", "result": "sql://r", '
                '"x": "customer", "y": ["total"]}\n```\n')
        shown, drawn = charts(text, events)
        self.assertEqual(shown, "Top.")
        self.assertEqual(drawn[0]["sql"], sql)
        self.assertEqual(drawn[0]["series"], [{"name": "total", "values": [3.0]}])
        m.AskChart(**drawn[0])

    def test_a_sql_call_chart_keeps_its_own_statement_and_no_measure_block(self):
        """A chart keeps the statement of the plx.sql call it draws; a ``measure`` block in
        the result is no longer read (the catalogue draws no charts)."""
        from operator_api.simple_ask import charts
        out = sql_out([["A", "CAD", 3]], ("customer", "revenue_currency", "value"))
        text = ('Top.\n```chart\n{"type": "bar", "title": "T", "result": "sql://r", '
                '"x": "customer", "y": ["value"]}\n```\n')
        events = [{"type": "tool_call", "name": "plx.sql", "is_error": False,
                   "arguments": {"sql": "SELECT 1"},
                   "result": json.dumps({**out, "measure": {"id": "x", "definition": "y",
                                                            "sql": "SELECT 2"}})}]
        got = charts(text, events)[1][0]
        self.assertEqual(got["sql"], "SELECT 1")
        self.assertIsNone(got.get("measure"))
        m.AskChart(**got)


if __name__ == "__main__":
    unittest.main()


ANA, BEN = "aaaaaaaa-0000-4000-8000-00000000000a", "aaaaaaaa-0000-4000-8000-00000000000b"
FAST_SQL = ("SELECT s.name AS person, count(DISTINCT e.message_id) AS mail_sent, s.person_id "
            "FROM emails e JOIN staff s ON s.email = e.sender "
            "WHERE e.received_at >= now() - interval '28 days' "
            "GROUP BY s.name, s.person_id ORDER BY 1")


def fast_spec(sql=FAST_SQL, sid="fx", person="person_id", scope="self", **kw):
    return ins.Spec(id=sid, title="t", about="a", sql=sql, person=person, scope=scope,
                    fast=True, **kw)


@unittest.skipIf(psycopg is None, "psycopg not installed")
class MeasureWatch(unittest.TestCase):
    """A monitor over one catalogue measure, built without reading any business record."""

    def test_a_dated_measure_is_watched_for_unusual_by_default_with_its_why(self):
        from operating.ontology_tools_sql import check
        for name in ("mail_received", "Mail received from outside", "units_sold"):
            spec = ins.measure_watch(name, days=30 if name == "units_sold" else None)
            self.assertEqual((spec.notify, spec.watch),
                             ("crosses", {"column": "unusual", "op": "above", "value": 2.0}))
            self.assertTrue(spec.question.startswith("Why is"), spec.question)
            self.assertIn("periods_before >= 4", spec.sql)
            check(spec.sql)
        self.assertIn("last 30 days", ins.measure_watch("units_sold", days=30).question)

    def test_a_move_in_percent_watches_the_size_of_the_move_either_way(self):
        from operating.ontology_tools_sql import check
        spec = ins.measure_watch("units_sold", days=30, move_pct=25)
        self.assertEqual(spec.watch, {"column": "move_pct", "op": "above", "value": 25.0})
        self.assertIn("abs(100.0 * m.change / nullif(m.previous, 0))", spec.sql)
        check(spec.sql)
        self.assertEqual(ins.measure_watch("units_sold", move_pct=None, days=None).watch["column"],
                         "unusual")

    def test_a_snapshot_measure_is_watched_only_against_a_number(self):
        from operating.ontology_tools_sql import check
        spec = ins.measure_watch("late_orders", above=50)
        self.assertEqual(spec.watch, {"column": "value", "op": "above", "value": 50.0})
        self.assertIn("above 50", spec.question)
        check(spec.sql)
        self.assertEqual(ins.measure_watch("late_orders", below=3).watch["op"], "below")
        for kw in ({}, {"move_pct": 20}, {"days": 7}):
            with self.assertRaises(ins.Refused, msg=kw) as e:
                ins.measure_watch("late_orders", **kw)
            self.assertEqual(e.exception.code, "insight_watch")

    def test_a_name_period_or_line_the_measure_does_not_hold_is_refused(self):
        for args in [("no_such_measure",), (None,), ("units_sold", 0), ("units_sold", 4000),
                     ("units_sold", True)]:
            with self.assertRaises(ins.Refused, msg=args):
                ins.measure_watch(*args)
        for kw in ({"above": 1, "below": 2}, {"above": 1, "move_pct": 5}, {"above": 1, "days": 7},
                   {"above": float("nan")}, {"above": "50"}, {"move_pct": 0},
                   {"move_pct": True}, {"move_pct": 2000}):
            with self.assertRaises(ins.Refused, msg=kw):
                ins.measure_watch("units_sold", **kw)


@unittest.skipUnless(psycopg, "psycopg not installed")
class UnusualStatement(unittest.TestCase):
    """``unusual_sql`` over a small table: rolling 7-day periods, judged per part."""

    @classmethod
    def setUpClass(cls):
        cls.db, cls.dsn = pg_testdb.create_db()

    @classmethod
    def tearDownClass(cls):
        pg_testdb.drop_db(cls.db)

    def rows(self, counts):
        """``counts``: {part: [rows in the latest period, the one before, ...]} (None: no
        record in that period)."""
        with psycopg.connect(self.dsn) as conn:
            conn.execute("DROP TABLE IF EXISTS t")
            conn.execute("CREATE TABLE t (at timestamptz, part text)")
            for part, per in counts.items():
                for ago, n in enumerate(per):
                    for _ in range(n or 0):
                        conn.execute("INSERT INTO t VALUES (now() - make_interval(days => "
                                     "%s), %s)", (1 + 7 * ago, part))
            entry = {"per": "part", "date": "at", "where": "", "view": "t",
                     "value": "count(*)"}
            cur = conn.execute(ins.unusual_sql(entry, 7) + " ORDER BY part")
            cols = [d.name for d in cur.description]
            return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}

    def test_a_rate_measure_is_watched_on_its_rate_not_on_what_it_is_a_rate_of(self):
        """A rate (``rate_where``: the share of its rows meeting it): each period's value is
        the percentage, never the row count it divides by."""
        with psycopg.connect(self.dsn) as conn:
            conn.execute("DROP TABLE IF EXISTS r")
            conn.execute("CREATE TABLE r (at timestamptz, part text, bad boolean)")
            for ago, (n, bad) in enumerate([(10, 5), (10, 1), (20, 2), (10, 1), (30, 3)]):
                for i in range(n):
                    conn.execute("INSERT INTO r VALUES (now() - make_interval(days => %s), "
                                 "'x', %s)", (1 + 7 * ago, i < bad))
            entry = {"per": "", "date": "at", "where": "", "view": "r",
                     "value": "count(*)", "rate_where": "bad"}
            cur = conn.execute(ins.unusual_sql(entry, 7))
            row = dict(zip([d.name for d in cur.description], cur.fetchone()))
        self.assertEqual(float(row["current"]), 50.0)
        self.assertEqual(float(row["usual"]), 10.0)
        self.assertEqual(int(row["periods_before"]), 4)

    def test_the_latest_period_is_judged_against_the_spread_of_the_earlier_ones(self):
        got = self.rows({"a": [10, 5, 6, 5, 4, 6], "b": [5, 5, 6, 5, 4, 6]})
        a, b = got["a"], got["b"]
        self.assertEqual((a["current"], a["periods_before"], float(a["usual"])), (10, 5, 5.2))
        self.assertEqual(float(a["lowest"]), 4)
        self.assertEqual(float(a["highest"]), 6)
        self.assertGreater(float(a["unusual"]), 2.0)                # 4.8 / 0.84
        self.assertLess(float(b["unusual"]), 2.0)

    def test_a_part_with_short_coverage_or_no_spread_is_not_judged(self):
        got = self.rows({"new": [9, 1, 2, None, 3, None, None, None],   # 3 earlier periods
                         "flat": [9, 2, 2, 2, 2, 2],                     # no spread
                         "gap": [None, 2, 3, 2, 4, 3]})                  # nothing this period
        self.assertIsNone(got["new"]["unusual"])
        self.assertEqual(got["new"]["periods_before"], 3)
        self.assertIsNone(got["flat"]["unusual"])
        self.assertIsNotNone(got["gap"]["unusual"])                 # 0 this period: judged


@unittest.skipUnless(psycopg, "psycopg not installed")
class WatchTool(unittest.TestCase):
    """plx.watch_measure: the Ask's tool that saves a monitor as the person, for them."""

    @classmethod
    def setUpClass(cls):
        cls.db, cls.dsn = pg_testdb.create_db()
        from operating.pg import migrate
        with psycopg.connect(cls.dsn) as conn:
            migrate.migrate(conn, values={"embed_model": "m", "embed_dim": 3})
        cls.memory = mem.Memory.for_dsn(cls.dsn, sync=True)

    @classmethod
    def tearDownClass(cls):
        cls.memory.pool.close()
        pg_testdb.drop_db(cls.db)

    def setUp(self):
        from operator_api.assistant_tools import AssistantToolsMixin
        with psycopg.connect(self.dsn) as conn:
            conn.execute("DELETE FROM insights.run")
            conn.execute("DELETE FROM insights.insight")
        self.memory.guard = lambda: Guard()
        self.memory.names = lambda: frozenset({"quinn harrow", "quinn", "harrow"})
        self.b = type("TB", (AssistantToolsMixin, Backend), {})(
            sql_out([["A", 1, ME]]), everyone=True, memory=self.memory)

    def tools(self, who):
        return {t.spec["name"]: t for t in self.b.assistant_tools(who)}

    def saved(self):
        with psycopg.connect(self.dsn) as conn:
            return conn.execute("SELECT owner, title, question, sql, schedule, notify, watch "
                                "FROM insights.insight ORDER BY id").fetchall()

    def test_offered_only_in_the_person_s_own_session(self):
        self.assertIn("plx.watch_measure", self.tools(reader("ana")))
        viewing, canary = reader("ana"), reader("ana")
        viewing.session.view_as = True
        canary.session.canary = True
        self.assertEqual(self.b.assistant_tools(viewing), [])
        self.assertEqual(self.b.assistant_tools(canary), [])

    def test_a_catalogue_measure_is_no_way_in_and_nothing_is_kept_or_read(self):
        """12-09 (the model decides what a term means): the tool offers no measure, and a
        call naming one is refused by name, with the way that remains (a line on a pinned
        chart of the model's own statement); nothing is saved or read."""
        from operator_api import assistant_tools as at
        props = set(at.WATCH_SPEC["inputSchema"]["properties"])
        self.assertFalse(props & {"measure", "days", "move_pct", "above", "below"})
        self.assertNotIn("catalogue", at.WATCH_SPEC["description"])
        ana = reader("ana")
        for args in ({"measure": "mail_received", "days": 30}, {"measure": "late_purchase_orders"},
                     {"measure": "units_sold", "above": 1}):
            out = self.tools(ana)["plx.watch_measure"].call(args)
            self.assertIn("takes no", out["not_kept"], args)
            self.assertIn("pinned chart", out["not_kept"], args)
        self.assertEqual(self.saved(), [])
        self.assertEqual(self.b.reads.sql, [])

    MONTHS = [["2026-09", "USD", "350992.64"], ["2026-10", "USD", "688513.34"],
              ["2026-11", "USD", "164001.36"], ["2026-09", "CAD", "472011.04"],
              ["2026-10", "CAD", "637051.47"], ["2026-11", "CAD", "428191.22"]]

    def pinned(self, who, rows=None):
        self.b.reads = FakeWorker(sql_out(rows or self.MONTHS,
                                          ("month", "revenue_currency", "revenue")))
        return self.b.insight_store().save(who, ins.Spec(
            id="", title="Revenue by month", about="", question="Why did revenue move?",
            sql="SELECT month, revenue_currency, revenue FROM sales_invoice_lines",
            chart={"kind": "line", "x": "month", "y": ["revenue"],
                   "facet": "revenue_currency"})).id

    def test_a_pinned_chart_is_watched_from_words_read_back_first_and_kept_only_on_yes(self):
        ana = reader("ana")
        sid = self.pinned(ana)
        tool = self.tools(ana)["plx.watch_measure"]
        shape = tool.call({"insight": sid})
        self.assertEqual((shape["axis"], shape["columns"], shape["currency_columns"]),
                         ("month", ["month", "revenue_currency", "revenue"],
                          ["revenue_currency"]))
        line = {"insight": sid, "column": "revenue", "op": "below", "value": 400000}
        # per currency: a line in one currency is never set against the other
        self.assertIn("more than one currency", tool.call(line)["not_kept"])
        # a chart along time is never watched on any row: earlier months would fire
        self.assertIn("along time", tool.call({**line, "row": "any", "where": {
            "column": "revenue_currency", "value": "USD"}})["not_kept"])
        usd = {**line, "where": {"column": "revenue_currency", "value": "USD"}}
        back = tool.call(usd)
        self.assertFalse(back["kept"])
        self.assertEqual(back["read_back"], 'On "Revenue by month", tell you on Home when the '
                         'latest revenue in USD (along month) goes below 400,000; checked '
                         'every morning.')
        self.assertEqual(back["now"], [{"at": "2026-11", "currency": "USD", "value": "164001.36",
                                        "past_the_line_now": True}])
        self.assertEqual([r[4:6] for r in self.saved()], [("", "never")])   # nothing set yet
        # the save is the server's: confirmed alone, another line's, another person's, another
        # chart's or a stale token keeps nothing
        token = back["token"]
        other = self.pinned(ana)
        stale = self.b._watch_token(ana.key, sid, "daily", ins.watch_of(
            {"column": "revenue", "op": "below", "value": 400000, "row": "latest",
             "where": usd["where"], "order": "month"}), now=0)
        for bad in ({**usd, "confirmed": True}, {**usd, "confirmed": True, "token": "x"},
                    {**usd, "value": 1, "confirmed": True, "token": token},
                    {**usd, "schedule": "hourly", "confirmed": True, "token": token},
                    {**usd, "insight": other, "confirmed": True, "token": token},
                    {**usd, "confirmed": True, "token": stale}):
            self.assertIn("Nothing was set", tool.call(bad)["not_kept"], bad)
        self.assertIn("not_kept", self.tools(reader("ben"))["plx.watch_measure"].call(
            {**usd, "confirmed": True, "token": token}))
        self.assertEqual([r[4:6] for r in self.saved()], [("", "never")] * 2)
        kept = tool.call({**usd, "confirmed": True, "token": token})
        self.assertEqual(kept["watching"], back["read_back"])
        (_o, _t, _q, _s, schedule, notify, watch), _other = self.saved()
        self.assertEqual((schedule, notify, watch), ("daily", "crosses", {
            "column": "revenue", "op": "below", "value": 400000.0, "row": "latest",
            "where": {"column": "revenue_currency", "value": "USD"}, "order": "month"}))

    def test_a_chart_watch_refuses_what_it_cannot_read_and_keeps_nothing(self):
        ana, ben = reader("ana"), reader("ben")
        sid = self.pinned(ana)
        tool = self.tools(ben)["plx.watch_measure"]
        self.assertIn("not one of their pinned charts", tool.call({"insight": sid})["not_kept"])
        mine = self.tools(ana)["plx.watch_measure"]
        usd = {"column": "revenue_currency", "value": "USD"}
        for args in ({"insight": sid, "measure": "revenue"},
                     {"insight": sid, "column": "revenue", "op": "near", "value": 1},
                     {"insight": sid, "column": "margin", "op": "above", "value": 1,
                      "where": usd},
                     {"insight": sid, "column": "revenue", "op": "above", "value": 1,
                      "row": "total"},
                     {"insight": sid, "column": "revenue", "op": "above", "value": 1,
                      "where": {"column": "region", "value": "USD"}, "confirmed": True}):
            self.assertIn("not_kept", mine.call(args), args)
        self.assertEqual([r[4:6] for r in self.saved()], [("", "never")])
        # a total of one currency is a number to watch
        total = mine.call({"insight": sid, "column": "revenue", "op": "above", "value": 1e6,
                           "row": "total", "where": usd})
        self.assertEqual(total["now"][0]["value"], "1203507.34")

    def test_a_refusal_says_why_and_keeps_nothing(self):
        tool = self.tools(reader("ana"))["plx.watch_measure"]
        for args in ({"measure": "late_orders"}, {"measure": "nope"},
                     {"measure": "units_sold", "schedule": "minutely"},
                     {"measure": "units_sold", "above": 1, "below": 2}):
            self.assertIn("not_kept", tool.call(args), args)
        self.assertEqual(self.saved(), [])
        viewing = reader("ana")
        viewing.session.view_as = True
        late = self.b._watch_call(viewing, {"measure": "units_sold"})
        self.assertIn("not_kept", late)               # a view-as call that got through anyway
        self.assertEqual(self.saved(), [])

