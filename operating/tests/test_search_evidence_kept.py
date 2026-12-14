"""plx.search keeps the evidence it already has (12-04 diagnosis):

- the meaning ranking is waited for up to the search leg's own deadline (not 0.5 s / 2.5 s),
  one ranking per search call is shared by its mail and file legs, and a ranking still
  queued for a search thread is never cancelled;
- a files-only search's text pass that runs past its time, and a ranking that does not
  arrive, are gaps of the result ("not read"), never an empty success;
- with no file holding every word, files holding some of them are read by their text and
  ranked by how many of the words each holds;
- a merged list cut to fit keeps every source's first hits.

Synthetic fixtures only (no database, no network, no real names)."""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import re
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from operating import ontology_tools_search as search
from operating import ontology_tools_sql as ts
from operating.ontology_tools_identity import ToolError
from operating.search import plug

T0 = dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc)


def _tool() -> ts.SqlTool:
    base = SimpleNamespace(
        store=SimpleNamespace(conn=SimpleNamespace(postgres=True, dsn="")),
        policy=SimpleNamespace(may_read=lambda a, k: True,
                               held_markings=lambda a: frozenset()),
        item_gate=SimpleNamespace(),
        clock=lambda: dt.datetime(2026, 12, 3, tzinfo=dt.timezone.utc),
        _scope=lambda a, t: SimpleNamespace(audience_keys=("mail:reader@example.test",),
                                            marking_sets=("[]",), held=frozenset()),
        _item_allowed=lambda a, h: True,
    )
    tool = ts.SqlTool(base)
    tool._full = lambda a: True
    tool._comms_reader = lambda a: (base.store.conn, {})
    return tool


def _near(n: int) -> list[tuple]:
    """Mail rows a meaning ranking names (the meaning read's shape: ..., every, oid)."""
    return [("emails", f"graph-mail://r/m{i}@v1", f"note {i}", None,
             T0 - dt.timedelta(minutes=i), None, None, None, 0, None, 0, False, f"o{i}")
            for i in range(n)]


def _ranked(rows: list[tuple], kind: str = "mail") -> plug.Ranked:
    return plug.Ranked([{"object_id": r[-1], "handle": r[1], "kind": kind} for r in rows],
                       "hybrid")


class _Mail(unittest.TestCase):
    def widened(self, tool, ranking, *, unread, few=False, room=5):
        return tool._comms_widened(
            None, {}, "g", "reader", ["emails"], "alpha beta", ["alpha", "beta"], None,
            None, None, room, set(), ranking, few, unread=unread)


class MeaningRankingWait(_Mail):
    def test_a_ranking_later_than_the_old_wait_but_inside_the_leg_is_used(self):
        """Arriving after 1 s (the old first-page wait was 0.5 s), inside a leg with 10 s
        left: its rows are shown, and nothing is said unread."""
        tool = _tool()
        near = _near(4)
        tool._comms_scoped = lambda conn, settings, work, actor: ([], near, set(), set())
        late: cf.Future = cf.Future()
        timer = threading.Timer(1.0, lambda: late.set_result(_ranked(near)))
        timer.start()
        self.addCleanup(timer.cancel)
        unread: list = []
        began = time.monotonic()
        with plug.leg_deadline(time.monotonic() + 10.0), \
                mock.patch.object(plug, "_gated", side_effect=lambda r, *a: r):
            kept, how = self.widened(tool, late, unread=unread)
        self.assertGreaterEqual(time.monotonic() - began, 0.9)
        self.assertEqual([r[1] for r in kept], [r[1] for r in near])
        self.assertEqual({h for h, _ in how}, {"close in meaning"})
        self.assertEqual(unread, [])

    def test_a_ranking_past_the_leg_is_said_unread_and_the_words_answer(self):
        tool = _tool()
        never: cf.Future = cf.Future()
        unread: list = []
        with plug.leg_deadline(time.monotonic() + ts.LEG_RESERVE_SECONDS + 0.2):
            kept, how = self.widened(tool, never, unread=unread)
        self.assertEqual((kept, how), ([], None))
        self.assertFalse(never.cancelled())
        self.assertEqual(unread, [("graph_mail", "meaning ranking", True)])
        # optional rows: said, but the read stays complete and no source timed out
        out = tool._unread_gaps({"documents": [], "gaps": [], "completeness": {
            "complete": True, "truncated": False, "returned": 0}}, unread)
        self.assertNotIn("timed_out_sources", out)
        self.assertTrue(out["completeness"]["complete"])
        [gap] = out["gaps"]
        self.assertEqual((gap["reason"], gap["subject"]), ("search_partial", "graph_mail"))
        self.assertIn("meaning ranking not read", gap["detail"])

    def test_a_continuation_whose_ranking_is_late_is_an_error_not_an_ended_stream(self):
        tool = _tool()
        with plug.leg_deadline(time.monotonic() + ts.LEG_RESERVE_SECONDS + 0.1), \
                self.assertRaises(ToolError) as caught:
            tool._comms_widened(None, {}, "g", "reader", ["emails"], "alpha beta",
                                ["alpha", "beta"], None, None, None, 5, set(), cf.Future(),
                                False, skip=5, unread=[])
        self.assertEqual(caught.exception.code, "timeout")

    def test_a_leg_carries_its_deadline_to_the_waits_inside_it(self):
        at = time.monotonic() + 7.0
        leg = search._Leg(plug.leg_remaining, deadline=at)
        left = leg.result(timeout=5)
        self.assertGreater(left, 6.0)
        self.assertLessEqual(left, 7.0)
        self.assertIsNone(plug.leg_remaining())   # outside a leg: none


class BulkMailKept(_Mail):
    def test_bulk_and_automated_mail_is_kept_and_said_bulk(self):
        """Owner 12-08 (audit D #11): a widened search never leaves bulk or automated mail
        out (17% of all mail: supplier notices, carrier updates, system alerts); each such
        row is kept and its match says "bulk mail", from the stored is_bulk fact."""
        tool = _tool()
        near = _near(3)
        bot = ("emails", "graph-mail://r/bot@v1", "Shipment delayed", "no-reply@carrier.example",
               T0, "carrier.example", None, None, 0, None, 0, False, "obot")
        near = [*near, bot]
        tool._comms_scoped = lambda conn, settings, work, actor: (
            [], near, set(), {"graph-mail://r/bot@v1", "graph-mail://r/m1@v1"})
        with plug.leg_deadline(time.monotonic() + 10.0), \
                mock.patch.object(plug, "_gated", side_effect=lambda r, *a: r):
            ready: cf.Future = cf.Future()
            ready.set_result(_ranked(near))
            kept, how = self.widened(tool, ready, unread=[])
        self.assertEqual({r[1] for r in kept}, {r[1] for r in near})
        said = {r[1]: h for r, (h, _) in zip(kept, how)}
        self.assertEqual(said["graph-mail://r/bot@v1"], "close in meaning, bulk mail")
        self.assertEqual(said["graph-mail://r/m1@v1"], "close in meaning, bulk mail")
        self.assertEqual(said["graph-mail://r/m0@v1"], "close in meaning")


class OneSharedRanking(_Mail):
    def test_the_legs_share_one_ranking_and_a_queued_one_is_never_cancelled(self):
        """Every search thread busy: the mail leg's wait ends (said unread) while the shared
        ranking is still queued; it is not cancelled, runs once a thread frees, and the file
        leg gets its own kinds' part of that one ranking."""
        tool = _tool()
        release = threading.Event()
        self.addCleanup(release.set)
        for _ in range(plug.RANK_THREADS):
            plug._POOL.submit(release.wait, 60)
        mail_rows, file_rows = _near(3), _near(2)
        ran: list = []

        def rank(policy, actor, query, *, kinds=None, k=plug.POOL_K):
            ran.append((tuple(kinds or ()), k))
            return plug.Ranked(_ranked(mail_rows).hits + [
                {"object_id": "f" + r[-1], "handle": None, "kind": "sharepoint"}
                for r in file_rows], "hybrid")
        unread: list = []
        with mock.patch.object(plug, "_rank", rank), \
                mock.patch.object(plug, "enabled", return_value=True):
            with plug.shared_rankings(["graph_mail", "sharepoint"]):
                mail = tool._meaning_started("alpha beta", "reader", {"graph_mail"})
                files = tool._meaning_started("alpha beta", "reader", {"sharepoint"})
            self.assertIs(mail.future, files.future)
            with plug.leg_deadline(time.monotonic() + ts.LEG_RESERVE_SECONDS + 0.2):
                kept, _ = self.widened(tool, mail, unread=unread)
            self.assertEqual(kept, [])
            self.assertEqual(unread, [("graph_mail", "meaning ranking", True)])
            self.assertFalse(mail.future.cancelled())
            release.set()
            got = files.result(timeout=30)
        self.assertEqual(ran, [(tuple(plug.comms_kinds(["graph_mail", "sharepoint"])),
                                plug.SHARED_K)])
        self.assertEqual({h["kind"] for h in got.hits}, {"sharepoint"})
        self.assertEqual({h["kind"] for h in mail.result(timeout=1).hits}, {"mail"})

    def test_a_search_call_runs_its_legs_in_one_shared_scope_each_with_its_deadline(self):
        seen: list = []

        def comms(arguments):
            seen.append((tuple(arguments["sources"]), id(plug._SHARED.get()),
                         plug.leg_remaining()))
            return {"documents": [], "searched": {"sources": list(arguments["sources"])},
                    "gaps": [], "completeness": {"complete": True, "truncated": False,
                                                 "returned": 0}}
        got = search.run(lambda w: comms({"sources": []}),
                         {"query": "alpha beta", "sources": ["graph_mail", "sharepoint"]},
                         call_comms=comms)
        self.assertNotIn("error", got)
        by = {s: (scope, left) for s, scope, left in seen}
        self.assertEqual(set(by), {("graph_mail",), ("sharepoint",)})
        self.assertEqual(by[("graph_mail",)][0], by[("sharepoint",)][0])
        self.assertLessEqual(by[("sharepoint",)][1], search.SOURCE_TIMEOUT_SECONDS)
        self.assertLessEqual(by[("graph_mail",)][1], search.MAIL_SOURCE_TIMEOUT_SECONDS)
        # each leg has its own deadline (the safety ceiling, owner 12-08), never the outer's
        self.assertGreater(by[("graph_mail",)][1], search.MAIL_SOURCE_TIMEOUT_SECONDS - 60)


class _Pg:
    """A connection whose statements are the mocked ``search_sql`` names."""

    def __init__(self, answers):
        self.answers, self.sent = answers, []

    def execute(self, sql, params=None):
        self.sent.append(sql)
        got = self.answers.get(sql)
        if isinstance(got, BaseException):
            raise got
        if callable(got):
            got = got(params)
        rows = got if got is not None else []
        return SimpleNamespace(fetchall=lambda: rows,
                               fetchone=lambda: rows[0] if rows else ("'alpha'",))


def _sql(views, **kw):
    return ("BODY" if kw.get("body_only") else "NAMES" if kw.get("header_only")
            else "TEXT")


def _patched(sql=_sql, views=("sharepoint_files",), enabled=False):
    return [mock.patch.object(plug, "enabled", return_value=enabled),
            mock.patch.object(ts, "data_as_of", return_value={"read_from": "standby"}),
            mock.patch("operating.pg.comms_search.served",
                       return_value=(list(views), {}, False)),
            mock.patch("operating.pg.comms_search.reads_plan",
                       return_value=(frozenset(), 1)),
            mock.patch("operating.pg.comms_search.search_sql", side_effect=sql),
            mock.patch("operating.pg.rls.dates_views", return_value={}),
            mock.patch("operating.pg.rls.words_rows", return_value=None)]


def _file(name: str, minutes: int) -> tuple:
    return ("sharepoint_files", f"sharepoint://site/drive/{name}", f"/folder/{name}", None,
            T0 - dt.timedelta(minutes=minutes), None, None, None, 0, None, 1, 1)


class FilesText(unittest.TestCase):
    def run_search(self, answers, query="alpha"):
        tool = _tool()
        pg = _Pg(answers)
        tool._comms_scoped = lambda conn, settings, work, actor: work(pg)
        patches = _patched()
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return tool._comms_search({"query": query, "sources": ["sharepoint"]}, "reader",
                                  "biz_sql"), pg

    def test_a_text_pass_past_its_time_is_a_gap_not_an_empty_success(self):
        class QueryCanceled(Exception):
            pass
        named = _file("named-alpha.pdf", 1)
        got, pg = self.run_search({"NAMES": [named], "BODY": QueryCanceled("canceled")})
        # the names' hit stands
        self.assertEqual([d["citation"] for d in got["documents"]], [named[1]])
        # the text pass ran with its measured budget (no leg here: the cap itself)
        self.assertIn(f"SET LOCAL statement_timeout = '{ts.SP_TEXT_MAX_MS}ms'", pg.sent)
        self.assertEqual(got["timed_out_sources"], ["sharepoint"])
        self.assertFalse(got["completeness"]["complete"])
        [gap] = [g for g in got["gaps"] if g["subject"] == "sharepoint"]
        self.assertEqual(gap["reason"], "query_timeout")
        self.assertIn("file text", gap["detail"])
        self.assertNotIn("coverage", search.with_coverage(got, {}))

    def test_participant_sources_are_only_the_views_that_can_match(self):
        from operating.pg import comms_search as cs
        pg = _Pg({})
        tool = _tool()
        tool._comms_scoped = lambda conn, settings, work, actor: work(pg)
        views = ["emails", "teams_messages", "sharepoint_files"]
        for patch in _patched(views=views):
            patch.start()
            self.addCleanup(patch.stop)
        args = {"participant": "@example.test", "sources": ["graph_mail", "teams", "sharepoint"]}
        for ready, sources in ((True, ["graph_mail", "teams"]), (False, ["graph_mail"])):
            with self.subTest(ready=ready), mock.patch.object(
                    cs, "served", return_value=(views, {}, ready)):
                got = tool._comms_search(args, "reader", "biz_sql")
                self.assertEqual(got["searched"]["sources"], sources)
                self.assertEqual(search.with_coverage(got, args)["coverage"]["sources"], sources)
        with self.assertRaises(ToolError) as caught:
            tool._comms_search({**args, "sources": ["sharepoint"]}, "reader", "biz_sql")
        self.assertEqual(caught.exception.code, "invalid_input")

    def test_a_text_pass_that_answers_says_nothing_unread(self):
        named, texted = _file("named-alpha.pdf", 1), _file("report.pdf", 9)
        got, _ = self.run_search({"NAMES": [named], "BODY": [texted]})
        self.assertEqual([d["citation"] for d in got["documents"]], [named[1], texted[1]])
        self.assertNotIn("timed_out_sources", got)
        self.assertEqual(got["gaps"], [])

    def test_a_text_pass_inside_a_leg_never_runs_past_it(self):
        with plug.leg_deadline(time.monotonic() + 4.0):
            self.assertLessEqual(ts._step_ms(ts.SP_TEXT_MAX_MS),
                                 int((4.0 - ts.LEG_RESERVE_SECONDS) * 1000))
            # a step's own end bounds it too
            self.assertLessEqual(ts._step_ms(ts.SP_TEXT_MAX_MS, time.monotonic() + 1.0), 1000)
        with plug.leg_deadline(time.monotonic() + ts.SP_TEXT_MAX_MS / 1000
                               + ts.LEG_RESERVE_SECONDS + 5.0):
            self.assertEqual(ts._step_ms(ts.SP_TEXT_MAX_MS), ts.SP_TEXT_MAX_MS)
        # less than SP_MIN_MS left: the statement is not started
        with plug.leg_deadline(time.monotonic() + ts.LEG_RESERVE_SECONDS + 0.1):
            self.assertIsNone(ts._step_ms(ts.SP_TEXT_MAX_MS))


class FilesAnyWord(unittest.TestCase):
    WORDS = ["alpha", "beta", "gamma", "delta"]

    def recorded(self) -> list:
        """``_patched`` for this test, ``search_sql``'s keyword arguments recorded."""
        calls: list = []

        def sql(views, **kw):
            calls.append(kw)
            return _sql(views, **kw)
        for p in _patched(sql):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def widen(self, tool, unread):
        return tool._comms_widened(
            None, {}, "g", "reader", ["sharepoint_files"], " ".join(self.WORDS), self.WORDS,
            None, None, None, 5, set(), None, True, unread=unread)

    def test_a_file_holding_two_of_four_words_in_its_text_is_found_and_ranked_first(self):
        newer, older = _file("minutes.docx", 1), _file("plan.xlsx", 30)
        held = {newer[1]: 1, older[1]: 2}
        pg = _Pg({"TEXT": [newer, older]})
        asked: list = []

        def execute(sql, params=None):
            pg.sent.append(sql)
            if "count(DISTINCT t.i)" in sql:
                asked.append(params)
                rows = [(h, held[h]) for h in params["hs"]]
                return SimpleNamespace(fetchall=lambda: rows)
            return _Pg.execute(pg, sql, params)
        pg.execute = execute
        tool = _tool()
        tool._comms_scoped = lambda conn, settings, work, actor: work(pg)
        unread: list = []
        calls = self.recorded()
        kept, how = self.widen(tool, unread)
        self.assertEqual([r[1] for r in kept], [older[1], newer[1]])
        self.assertEqual([h for h, _ in how], ["2 of 4 words", "1 of 4 words"])
        # read by the files' text (no names-only read), one fixed read, every word asked
        self.assertEqual([kw.get("header_only") for kw in calls], [False])
        self.assertEqual(len(asked[0]["qs"]), 4)
        self.assertEqual(unread, [])

    def test_the_files_text_past_its_time_reads_their_names_and_says_so(self):
        named = _file("alpha-beta.pdf", 2)
        pg = _Pg({"NAMES": [named]})
        tries: list = []

        def scoped(conn, settings, work, actor):
            tries.append(1)
            if len(tries) == 1:
                raise ToolError("timeout", "the query ran past 3 s")
            return work(pg)
        tool = _tool()
        tool._comms_scoped = scoped
        unread: list = []
        calls = self.recorded()
        kept, how = self.widen(tool, unread)
        self.assertEqual([r[1] for r in kept], [named[1]])
        self.assertEqual([kw.get("header_only") for kw in calls], [True])
        self.assertEqual(unread, [("sharepoint", "file text (any word)", True)])


class _SlowPg(_Pg):
    """``_Pg`` whose named statements take ``costs`` seconds, ended as Postgres ends them at
    the last ``SET LOCAL statement_timeout`` (a ToolError timeout, as ``scoped_read``
    raises it)."""

    def __init__(self, answers, costs):
        super().__init__(answers)
        self.costs, self.limit_ms = costs, 0

    def execute(self, sql, params=None):
        got = re.fullmatch(r"SET LOCAL statement_timeout = '(\d+)ms'", sql)
        if got:
            self.limit_ms = int(got.group(1))
        cost = next((c for name, c in self.costs.items() if name in sql), 0.0)
        limit = self.limit_ms / 1000 if self.limit_ms else None
        if cost and limit is not None and cost > limit:
            time.sleep(limit)
            self.sent.append(sql)
            raise ToolError("timeout", "the query ran past its limit")
        time.sleep(cost)
        return super().execute(sql, params)


class LegDeadlines(unittest.TestCase):
    def search(self, pg, args, *, views, enabled=False):
        tool = _tool()
        tool._comms_scoped = lambda conn, settings, work, actor: work(pg)
        for p in _patched(views=views, enabled=enabled):
            p.start()
            self.addCleanup(p.stop)
        return tool

    def test_a_files_leg_with_four_and_a_half_seconds_left_ends_in_time_with_its_names(self):
        """The any-word read over file text is ONE budget for its statements (its search,
        then its words-held count), and the names-only retry gets only what is left of the
        leg: nothing here, so it is skipped and said. The names' hit stands."""
        named, texted = _file("alpha-beta.pdf", 1), _file("minutes.docx", 4)
        pg = _SlowPg({"NAMES": [named], "BODY": [], "TEXT": [texted]},
                     {"TEXT": 2.0, "count(DISTINCT t.i)": 10.0})
        tool = self.search(pg, None, views=("sharepoint_files",))
        deadline = time.monotonic() + 4.5
        with plug.leg_deadline(deadline):
            got = tool._comms_search({"query": "alpha beta", "sources": ["sharepoint"]},
                                     "reader", "biz_sql")
        self.assertLess(time.monotonic(), deadline)
        self.assertIn(named[1], [d["citation"] for d in got["documents"]])
        said = " ".join(g["detail"] for g in got["gaps"] if g["subject"] == "sharepoint")
        self.assertIn("file text (any word)", said)
        self.assertIn("items holding some words or close in meaning", said)
        self.assertEqual(got["timed_out_sources"], ["sharepoint"])

    def run_mail(self, limit):
        rows = [("emails", f"graph-mail://r/m{i}@v1", f"alpha beta {i}", "a@example.test",
                 T0 - dt.timedelta(minutes=i), "example.test", [], None, 0, "internal", 1)
                for i in range(3)]
        pg = _SlowPg({"TEXT": rows}, {})
        tool = self.search(pg, None, views=("emails",), enabled=True)
        late: cf.Future = cf.Future()   # arrives after the cap: never waited for
        timer = threading.Timer(3.0, lambda: late.set_result(_ranked(_near(2))))
        timer.start()
        self.addCleanup(timer.cancel)
        tool._meaning_started = lambda *a: late
        tool._meaning_rows = lambda *a: (late.result(timeout=5), [], {})
        tool._comms_attached = lambda *a, **k: []
        tool._comms_count = lambda *a, **k: 3
        began = time.monotonic()
        with mock.patch.object(ts.sql_limits, "MEANING_WAIT_SECONDS", 0.5), \
                plug.leg_deadline(time.monotonic() + 20.0):
            got = tool._comms_search({"query": "alpha beta", "sources": ["graph_mail"],
                                      "limit": limit}, "reader", "biz_sql")
        return got, time.monotonic() - began, rows

    def test_a_ranking_after_the_cap_is_not_waited_for_and_the_exact_hits_stand(self):
        for limit in (2, 10):
            with self.subTest(limit=limit):
                got, took, rows = self.run_mail(limit)
                self.assertLess(took, 2.0)
                self.assertEqual([d["citation"] for d in got["documents"]],
                                 [r[1] for r in rows][:limit])
                # the missed ranking is said, as optional: the read is not incomplete for it
                [gap] = got["gaps"]
                self.assertEqual(gap["reason"], "search_partial")
                self.assertIn("meaning ranking not read", gap["detail"])
                self.assertNotIn("timed_out_sources", got)
                self.assertEqual(got["completeness"]["complete"], limit == 10)

    def test_a_ranking_wait_leaves_the_count_its_time(self):
        """With the count of a full page still to run, the wait is the leg's time less the
        count's own limit and the reserve; less than the floor: not waited for at all."""
        with plug.leg_deadline(time.monotonic() + ts.MEANING_WAIT_SECONDS
                               + ts.COUNT_SECONDS + ts.LEG_RESERVE_SECONDS + 5.0):
            self.assertEqual(ts._leg_wait(ts.LEG_RESERVE_SECONDS + ts.COUNT_SECONDS),
                             ts.MEANING_WAIT_SECONDS)
        with plug.leg_deadline(time.monotonic() + ts.COUNT_SECONDS + 3.0):
            self.assertLessEqual(ts._leg_wait(ts.LEG_RESERVE_SECONDS + ts.COUNT_SECONDS),
                                 1.5)


def _hit(kind: str, minute: int) -> dict:
    return {"citation": f"x://{kind}/{minute}", "kind": kind, "title": None,
            "date": (T0 - dt.timedelta(minutes=minute)).isoformat(), "snippet": None}


class FairCut(unittest.TestCase):
    def test_forty_newer_mails_keep_three_older_files_after_the_cut(self):
        mails = [_hit("email", m) for m in range(40)]
        files = [_hit("sharepoint_file", 1000 + m) for m in range(3)]
        merged = search._merged([
            {"documents": mails, "searched": {"sources": ["graph_mail"]}, "gaps": [],
             "completeness": {"complete": True, "truncated": False, "returned": 40}},
            {"documents": files, "searched": {"sources": ["sharepoint"]}, "gaps": [],
             "completeness": {"complete": True, "truncated": False, "returned": 3}}])
        self.assertEqual(merged["documents"][-3:], files)   # newest first: files last
        cut = search._trim_documents_in_memory(merged, lambda r: len(r["documents"]) <= 20)
        kept = cut["documents"]
        self.assertEqual(len(kept), 20)
        self.assertEqual([d for d in kept if d["kind"] == "sharepoint_file"], files)
        self.assertEqual([d for d in kept if d["kind"] == "email"], mails[:17])
        self.assertEqual(kept, [d for d in merged["documents"] if d in kept])   # order kept
        self.assertEqual(cut["completeness"]["reason"], "result_trimmed")

    def test_a_cut_smaller_than_the_sources_keeps_each_ones_first_hit(self):
        docs = ([_hit("email", m) for m in range(10)] + [_hit("teams_message", 50)]
                + [_hit("sharepoint_file", 60)])
        kept = search.fair_cut(docs, 3)
        self.assertEqual([d["kind"] for d in kept], ["email", "teams_message",
                                                     "sharepoint_file"])
        self.assertEqual(search.fair_cut(docs, 12), docs)


class PagedRetry(unittest.TestCase):
    """A page too large for one response is searched again as a smaller page (its cursors
    continue the rest: nothing lost) while the outer deadline has room for another search;
    it is cut in memory (``result_trimmed``) only with a timed-out leg or no room."""

    @staticmethod
    def searcher(timed_out: bool = False):
        limits: list = []

        def run(arguments):
            limits.append(arguments.get("limit"))
            n = arguments.get("limit") or search.DEFAULT_LIMIT
            out = {"documents": [_hit("email", m) for m in range(n)],
                   "searched": {"sources": ["graph_mail"]}, "gaps": [],
                   "completeness": {"complete": True, "truncated": True, "returned": n,
                                    "next_cursor": "c1:next"}}
            if timed_out:
                out["timed_out_sources"] = ["sharepoint"]
            return out
        return run, limits

    def test_a_page_too_large_is_searched_again_smaller_not_trimmed(self):
        run, limits = self.searcher()
        got = search.paged(run, {"query": "q", "limit": 20}, lambda r: len(r["documents"]) <= 6)
        self.assertGreater(len(limits), 1)
        self.assertLessEqual(len(got["documents"]), 6)
        self.assertNotEqual(got["completeness"].get("reason"), "result_trimmed")
        self.assertEqual(got["completeness"]["next_cursor"], "c1:next")

    def test_with_a_timed_out_leg_the_page_is_trimmed_in_memory_and_said(self):
        run, limits = self.searcher(timed_out=True)
        got = search.paged(run, {"query": "q", "limit": 20}, lambda r: len(r["documents"]) <= 6)
        self.assertEqual(limits, [20])
        self.assertEqual(len(got["documents"]), 6)
        self.assertEqual(got["completeness"]["reason"], "result_trimmed")

    def test_with_no_room_left_for_another_search_the_page_is_trimmed(self):
        run, limits = self.searcher()
        got = search.paged(run, {"query": "q", "limit": 20}, lambda r: len(r["documents"]) <= 6,
                           outer_deadline=time.monotonic()
                           + search.RETRY_HEADROOM_MIN_SECONDS / 2)
        self.assertEqual(limits, [20])
        self.assertEqual(got["completeness"]["reason"], "result_trimmed")


if __name__ == "__main__":
    unittest.main()
