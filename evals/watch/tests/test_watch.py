"""The quality watch at its boundaries: tonight's sample rotates through the whole bank per role,
an answer passes only when its facts match the SQL truth AND its sources open, a fall past the
limit is a regression, the census finds every page and says what the walk saw, an unjudged
Needs-you item is never a pass, and the alarm reads the status."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from evals.qbank.core import num, spec
from evals.watch import census, core, needs
from evals.watch import judge as jd
from operating import ops_alarms_watch as alarm

ROOT = Path(__file__).resolve().parents[3]


def item(i: int, system: str = "purchasing", kind: str = "lookup", **grading) -> dict:
    return {"id": f"f:{i}", "family": "f", "system": system, "kind": kind, "question": f"q{i}",
            "grading": spec("r", **grading) if grading else spec("r", numbers=[num(1250, "total")])}


def asked(answer: str, sources: list[dict] | None = None, error: str | None = None) -> dict:
    return {"answer": {"direct_answer": answer, "outcome": "answered", "facts": []} if not error else None,
            "error": error, "seconds": 12.0, "sources": sources or []}


class HoldoutCoverageTest(unittest.TestCase):
    def run_watch(self, selected, answered, *, enabled=True, requested=5, wrong=False, mode=None):
        from evals.qbank import runner
        self.jobs = []
        from evals.watch import nightly

        def eligible(split):
            if split == "tune":
                return [item(0, kind="multi")]
            self.assertTrue(enabled and requested > 0)
            if mode == "duplicate_item":
                return [item(1, kind="multi") for _ in range(selected)]
            if mode == "new_key":
                return [item(i + 1, kind="multi", numbers=[num(999, "total")]) for i in range(selected)]
            return [item(i + 1, kind="multi") for i in range(selected)]

        def walk(job, out, conc):
            self.jobs.append(dict(job))
            out.mkdir()
            rows = []
            for j, q in enumerate(job["asks"]):
                if out.name == "holdout-walk" and j >= answered:
                    if j == answered:
                        rows.append({"id": q["id"], "aborted": True})
                    continue
                value = "999" if wrong and out.name == "holdout-walk" else "1250"
                rows.append(dict(asked(value, [{"handle": "fixture", "open_url": "/fixture", "status": 200}]),
                                 id=q["id"]))
            if out.name == "holdout-walk":
                if mode in ("all_error", "one_error", "no_event"):
                    for row in (rows if mode == "all_error" else rows[:1]):
                        row["error"] = None if mode == "no_event" else "http_503"
                        row["error_kind"] = None if mode == "no_event" else "http_503"
                        row["answer"] = None
                if mode == "wait_ended":
                    rows[0].update(answer=None, error="apiRequestContext.post: Timeout private-fixture exceeded.",
                                   error_kind="walk_wait_ended")
                if mode == "duplicate_result":
                    rows.append(rows[0])
                if mode == "unexpected":
                    rows[0]["id"] = "unknown"
                if mode == "walk_error":
                    raise OSError("private-fixture")
                if mode == "invalid_json":
                    (out / "result.json").write_text("private-fixture")
                    return
            (out / "result.json").write_text(json.dumps({"asks": rows}))

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(nightly.os.environ, {"QBANK_HOLDOUT": "1" if enabled else "0"}), \
                mock.patch.object(runner, "eligible", side_effect=eligible), \
                mock.patch.object(nightly.cz, "static", return_value={}), \
                mock.patch.object(nightly, "ledger_cost", return_value={}), \
                mock.patch.object(nightly, "user_ask_seconds", return_value={}), \
                mock.patch.object(nightly, "walk", side_effect=walk) as walked:
            state = Path(tmp)
            status = nightly.run(state, people_file=None, n=1, pool=1, holdout_k=requested,
                                 needs_n=0, recall_m=0, days=1, only={"ask"}, conc=1)
            expected_walk = enabled and requested and selected and mode != "duplicate_item"
            self.assertEqual(walked.call_count, 2 if expected_walk else 1)
            self.assertFalse(list(state.rglob("holdout-walk")))
            history = json.loads((state / nightly.HOME / "history.jsonl").read_text())
            check = alarm.quality_check(state, dt.datetime.now(dt.timezone.utc), True)
            return status, history.get("holdout"), check["state"]

    def test_incomplete_holdout_cannot_report_ok(self):
        for selected, answered in ((5, 2), (5, 0), (3, 3), (0, 0)):
            with self.subTest(selected=selected, answered=answered):
                status, h, state = self.run_watch(selected, answered)
                self.assertEqual(status["parts"]["holdout"]["status"], "failed")
                self.assertEqual(state, "breach")
                if selected:
                    self.assertEqual((h["n"], h["ok"], h["unanswered"]), (answered, answered, selected - answered))
                    self.assertIsNone(h["pct"])
                    self.assertIn(f"{answered} of 5 answered", status["line"])
                else:
                    self.assertIsNone(h)

    def test_disabled_holdout_does_not_read_the_split(self):
        for opts in ({"enabled": False}, {"requested": 0}):
            status, h, state = self.run_watch(5, 5, **opts)
            self.assertNotIn("holdout", status["parts"])
            self.assertEqual((h, state), (None, "ok"))

    def test_complete_holdout_preserves_accuracy_and_summary(self):
        for wrong, count in ((False, 5), (True, 0)):
            status, h, _ = self.run_watch(5, 5, wrong=wrong)
            self.assertEqual(status["parts"]["holdout"], {"status": "ok"})
            self.assertEqual(h["pct"], count * 20)
            self.assertIn(f"held-out {count}/5", status["line"])

    def test_error_missing_and_aborted_have_separate_counts(self):
        for mode, answered, errors in (("all_error", 0, 5), ("one_error", 4, 1),
                                       ("no_event", 4, 1)):
            status, h, state = self.run_watch(5, 5, mode=mode)
            self.assertEqual((h["attempted"], h["answered"], h["errors"]), (5, answered, errors))
            self.assertEqual((h["n"], h["ok"], h["attempted_pct"]), (5, answered, answered * 20))
            self.assertEqual((h["pct"], h["correct_pct"], h["sources_open_pct"]), (None, None, None))
            self.assertEqual(state, "breach")
            self.assertEqual(status["parts"]["holdout"]["status"], "failed")
        _, h, _ = self.run_watch(5, 2)
        self.assertEqual((h["attempted"], h["aborted"], h["missing"], h["errors"]), (3, 1, 2, 0))
        self.assertEqual((h["ok"], h["attempted_pct"]), (2, 66.7))

    def test_walk_waits_for_an_ask_as_long_as_the_api_does(self):
        # 12-13: the walk gave up at 420 s on a held-out Ask the API was still answering, so the
        # night was unmeasured and the job broken. Every walk now waits the API's own wait.
        from operator_api.serving import ASK_TIMEOUT_SECONDS
        self.run_watch(5, 5)
        self.assertEqual(len(self.jobs), 2)
        for job in self.jobs:
            self.assertEqual(job["ask_timeout_s"], ASK_TIMEOUT_SECONDS + 60)

    def test_held_out_errors_say_what_ended_them_and_keep_no_item(self):
        status, h, state = self.run_watch(5, 5, mode="wait_ended")
        self.assertEqual((h["errors"], h["error_kinds"]), (1, {"walk_wait_ended": 1}))
        self.assertIn("1 errors: walk_wait_ended 1", status["line"])
        self.assertEqual(state, "breach")
        self.assertNotIn("private-fixture", json.dumps(status))
        self.assertNotIn("f:1", json.dumps(h))
        _, h, _ = self.run_watch(5, 5, mode="no_event")
        self.assertEqual(h["error_kinds"], {})   # an answerless row with no error is counted, never named
        _, h, _ = self.run_watch(5, 5, mode="all_error")
        self.assertEqual(h["error_kinds"], {"http_503": 5})

    def test_walker_refuses_asks_without_a_wait(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        with tempfile.TemporaryDirectory() as tmp:
            for job, refused in (({"asks": [{"id": "a", "turns": ["q"]}]}, True),
                                 ({"asks": [{"id": "a", "turns": ["q"]}], "ask_timeout_s": 0}, True),
                                 ({"asks": [{"id": "a", "turns": ["q"]}], "ask_timeout_s": "x"}, True),
                                 ({"asks": [{"id": "a", "turns": ["q"]}], "ask_timeout_s": 60}, False),
                                 ({"pages": []}, False)):
                jf = Path(tmp) / "job.json"
                jf.write_text(json.dumps(job))
                done = subprocess.run([node, str(ROOT / "tools" / "quality_walk.mjs"), "--job", str(jf),
                                       "--out", str(Path(tmp) / "out"), "--link", str(Path(tmp) / "none")],
                                      capture_output=True, text=True, timeout=60,
                                      env={"PATH": "/usr/bin:/bin", "PLX_APP_DIR": str(Path(tmp) / "no-app")})
                self.assertEqual(done.returncode, 2, done.stderr)   # refused, or stopped later: no app or link here
                (self.assertIn if refused else self.assertNotIn)("ask_timeout_s", done.stderr)

    def test_invalid_walk_or_identity_is_a_breach_without_retained_answers(self):
        for mode in ("duplicate_item", "duplicate_result", "unexpected", "invalid_json", "walk_error"):
            status, h, state = self.run_watch(5, 5, mode=mode)
            self.assertIsNone(h)
            self.assertEqual(state, "breach")
            self.assertEqual(status["parts"]["holdout"]["status"], "failed")
            self.assertNotIn("private-fixture", json.dumps(status))

    def test_prior_history_requires_same_complete_cohort_without_widening_window(self):
        status, good, _ = self.run_watch(5, 5)
        self.assertIn("no comparable holdout baseline", status["line"])
        _, bad, _ = self.run_watch(5, 5, wrong=True)
        _, refreshed, _ = self.run_watch(5, 5, mode="new_key")
        self.assertNotEqual(good["cohort"], refreshed["cohort"])
        self.assertEqual(good["question_set"], refreshed["question_set"])
        old = [{"holdout": h, "ask": {"n": 30, "pct": 100}} for h in (
            {"n": 5, "pct": 100}, refreshed, dict(good, answered=4, errors=1),
            dict(good, n=4), dict(good, pct=None))]
        today = {"holdout": bad, "ask": {"n": 30, "pct": 0}}
        metrics = [("holdout.pct", 5), ("ask.pct", 12)]
        prior = [{"holdout": good}, *old]
        reg, ask = core.regressions(prior, today, metrics=metrics)
        self.assertEqual((reg["baseline"], reg["nights"], ask["nights"]), (100, 1, 5))
        missing, ask = core.regressions(prior, today, metrics=metrics, nights=5)
        self.assertTrue(missing["unmeasured"])
        self.assertEqual(ask["nights"], 5)
        self.assertEqual(missing["same_questions_changed_grading"], 1)
        changed = dict(refreshed, question_set="different")
        gap, = core.regressions([{"holdout": changed}], today, metrics=metrics[:1])
        self.assertEqual((gap["changed_questions"], gap["same_questions_changed_grading"]), (1, 0))

    def test_report_first_run_does_not_label_missing_baseline_as_regression(self):
        import io
        from contextlib import redirect_stdout
        from evals.watch import nightly

        status, h, _ = self.run_watch(5, 5)
        row = {"day": "fixture", "holdout": h, "regressions": status["regressions"]}
        drop = {"metric": "ask.pct", "tonight": 0, "baseline": 100}
        with tempfile.TemporaryDirectory() as tmp:
            for entries in (row["regressions"], [*row["regressions"], drop], [drop], []):
                stream = io.StringIO()
                with mock.patch.object(nightly, "_history", return_value=[dict(row, regressions=entries)]), \
                        redirect_stdout(stream):
                    self.assertEqual(nightly.main(["report", "--state-dir", tmp]), 0)
                line = stream.getvalue()
                self.assertEqual("REGRESSED:" in line, drop in entries)
                self.assertEqual("UNMEASURED:" in line, any(e.get("unmeasured") for e in entries))
                if drop in entries:
                    measured = line.split("REGRESSED:")[1].split("UNMEASURED:")[0]
                    self.assertEqual(json.loads(measured), [drop])


class SampleTest(unittest.TestCase):
    def test_rotation_covers_every_item_of_every_role_without_repeats(self):
        bank = [item(i, s) for i, s in enumerate(["purchasing"] * 30 + ["quality"] * 12 + ["sales"] * 6 + ["nowhere"] * 2)]
        n = 10
        seen: dict[str, list[str]] = {}
        for night in range(6):
            got = core.rotating_sample(bank, n, night)
            self.assertEqual(len(got), n)
            self.assertEqual(len({g["id"] for g in got}), n, "no item twice in one night")
            for g in got:
                seen.setdefault(core.role_of(g), []).append(g["id"])
        self.assertEqual(set(seen), {"purchasing", "qc", "customer_service", "unknown"},
                         "every role is asked every night; a system nobody owns is said as unknown")
        purch = [i["id"] for i in bank if i["system"] == "purchasing"]
        # purchasing gets 3 a night (10 shared over 4 roles, sales and unknown full): 6 nights = 18 distinct
        self.assertEqual(len(seen["purchasing"]), len(set(seen["purchasing"])))
        self.assertTrue(set(seen["purchasing"]) <= set(purch))
        for size in (1, 10, 60):   # cardinality: never more than the bank, never a duplicate
            got = core.rotating_sample(bank, size, 3)
            self.assertEqual(len(got), min(size, len(bank)))
            self.assertEqual(len({g["id"] for g in got}), len(got))
        self.assertEqual(core.role_of({"system": "sales", "kind": "rank"}), "ceo")
        self.assertEqual(core.role_of({"system": "sales", "kind": "lookup", "role": "finance"}), "finance")
        self.assertEqual(core.fixed_slice(bank, 5), core.fixed_slice(list(reversed(bank)), 5), "the held-out slice never moves")


class PoolTest(unittest.TestCase):
    def test_benchmark_is_hard_spread_and_stable(self):
        bank = [{**item(i, kind="lookup"), "family": "easy"} for i in range(40)]
        bank += [{**item(100 + i, kind="multi"), "family": f"fam{i % 3}"} for i in range(30)]
        bank += [{**item(200 + i, "sales", kind="lookup"), "family": "x_trail"} for i in range(10)]
        bank += [{**item(300 + i, "quality", kind="mined"), "family": "mined", "source": "mined"} for i in range(10)]
        pool = core.hard_pool(bank, 12)
        self.assertEqual(len(pool), 12)
        self.assertNotIn("easy", {p["family"] for p in pool}, "single lookups are not the benchmark")
        self.assertEqual({p["family"] for p in pool}, {"fam0", "fam1", "fam2", "x_trail", "mined"})
        self.assertEqual([p["id"] for p in pool], [p["id"] for p in core.hard_pool(list(reversed(bank)), 12)])


class GradeTest(unittest.TestCase):
    def test_right_number_needs_its_sources_to_open(self):
        it = item(1)
        ok = core.grade_ask(it, asked("The total is $1,250.", [{"handle": "bc://po/1", "open_url": "/source?h=1", "status": 200}]))
        self.assertTrue(ok["ok"])
        broken = core.grade_ask(it, asked("The total is $1,250.", [{"handle": "bc://po/1", "open_url": "/source?h=1", "status": 404}]))
        self.assertTrue(broken["correct"])
        self.assertFalse(broken["ok"], "a right figure whose source does not open is not a pass")
        nolink = core.grade_ask(it, asked("The total is $1,250.", [{"handle": "bc://po/1", "open_url": None, "status": 200}]))
        self.assertFalse(nolink["ok"])
        uncited = core.grade_ask(it, asked("The total is $1,250."))
        self.assertFalse(uncited["ok"])
        self.assertIn("none cited", uncited["why"][-1])
        wrong = core.grade_ask(it, asked("The total is $1,520.", [{"handle": "bc://po/1", "open_url": "/s", "status": 200}]))
        self.assertFalse(wrong["ok"])

    def test_unasked_errors_and_cannot_items(self):
        self.assertFalse(core.grade_ask(item(1), None)["answered"])
        self.assertFalse(core.grade_ask(item(1), {**asked("", error="browser closed"), "aborted": True})["answered"],
                         "a question cut off by stopping the walk is unasked, never a wrong answer")
        self.assertFalse(core.grade_ask(item(1), asked("", error="http_503"))["ok"])
        cannot = {**item(2), "grading": spec("r", cannot=True)}
        self.assertTrue(core.grade_ask(cannot, asked("I couldn't find any such order."))["ok"],
                        "nothing to cite when the truth is that nothing exists")
        rows = [core.grade_ask(item(1), None), core.grade_ask(item(1), asked("1,250", [{"handle": "h", "open_url": "/s", "status": 200}]))]
        s = core.summarize(rows)
        self.assertEqual((s["sampled"], s["answered"], s["unanswered"], s["n"], s["pct"]), (2, 1, 1, 1, 100.0))


class RegressionTest(unittest.TestCase):
    def test_fall_past_the_limit_and_unmeasured(self):
        hist = [{"ask": {"n": 60, "pct": 80.0}} for _ in range(7)]
        metrics = [("ask.pct", 30), ("needs.all.precision.pct", 20)]
        fell = core.regressions(hist, {"ask": {"n": 60, "pct": 60.0}}, metrics=metrics)
        self.assertEqual(fell[0]["metric"], "ask.pct")
        self.assertEqual(fell[1], {"metric": "needs.all.precision.pct", "unmeasured": True})
        self.assertEqual([r for r in core.regressions(hist, {"ask": {"n": 60, "pct": 76.0}}, metrics=metrics)
                          if not r.get("unmeasured")], [], "noise within the limit is not a regression")
        self.assertEqual([r for r in core.regressions(hist, {"ask": {"n": 10, "pct": 0.0}}, metrics=metrics)
                          if not r.get("unmeasured")], [], "too few items to judge a night")


class CensusTest(unittest.TestCase):
    def test_every_page_is_found_and_the_walk_is_merged(self):
        c = census.static(ROOT)
        routes = {f["id"] for f in c["features"] if f["kind"] == "page"}
        files = list((ROOT / "app" / "src" / "app").rglob("page.tsx"))
        self.assertEqual(len(routes), len(files))
        self.assertIn("/po/[ref]", routes)
        eps = {f["id"]: f for f in c["features"] if f["kind"] == "endpoint"}
        self.assertIn("GET /api/source", eps)
        self.assertIn("numbers", eps["GET /api/late"]["coverage"])
        job = census.walk_job(c)
        self.assertIn({"id": "/po/[ref]", "pattern": "^/po/[^/]+$"}, job["dynamic"])
        walked = {"pages": [
            {"id": "/order", "path": "/order", "text": "PO 5563 for vendor bc://production/x/purchaseOrders/9@1 undefined",
             "failed": ["GET /api/po/pipeline 503"], "errors": [], "calls": ["GET /api/po/pipeline"], "seconds": 30.1},
            {"id": "/help", "path": "/help", "text": "Help", "failed": [], "errors": [], "calls": ["GET /api/late"], "seconds": 1.0},
            {"id": "/po/[ref]", "path": None, "unreached": True, "problem": "no page linked to this route"}],
            "gets": [{"id": "insight:team_output", "status": 500}]}
        m = census.merge(c, walked)
        by = {(f["kind"], f["id"]): f for f in m["features"]}
        self.assertEqual(by[("page", "/order")]["walk"]["status"], "failed")
        self.assertEqual(set(by[("page", "/order")]["walk"]["leaks"]), {"handle", "placeholder"})
        self.assertIn("walk", by[("page", "/help")]["coverage"])
        self.assertEqual(by[("page", "/ask")]["walk"]["status"], "not_walked")
        self.assertIn("walk", by[("endpoint", "GET /api/late")]["coverage"])
        self.assertEqual(by[("insight", "team_output")]["walk"]["status"], "failed")
        spots = census.blind_spots(m)
        self.assertIn("/po/[ref]", spots["unreached"])
        self.assertEqual({b["id"] for b in spots["broken"]} >= {"/order", "team_output"}, True)


class FakePg:
    """Answers the Needs-you reads by statement: two open matters, no later messages."""
    def __init__(self):
        self.now = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)

    def execute(self, sql, params=None):
        rows = []
        if "FROM biz.staff" in sql:
            rows = [("ross@x.com", "p1", "Ross", "Buyer", "Purchasing")]
        elif sql.lstrip().startswith("SELECT count(*) FROM assist.matters"):
            rows = [(2,)]
        elif "FROM assist.matters m" in sql and "md5" in sql:
            rows = [(f"m{i}", "conversation", f"t{i}", "d", "reply", "Acme", self.now, None, {}, "th", self.now) for i in (1, 2)]
        elif "FROM assist.readings" in sql:
            rows = []
        return mock.Mock(fetchall=lambda: rows, fetchone=lambda: rows[0] if rows else None)


class NeedsTest(unittest.TestCase):
    def test_unjudged_items_are_never_a_pass(self):
        answers = iter([{"real_ask": True, "right_owner": True, "still_open": True, "action_sensible": True}, None])
        with mock.patch("operating.assist_plan.matter_inputs", return_value={}):
            p = needs.precision(FakePg(), {"person_id": "p1", "name": "Ross", "email": "ross@x.com"}, 2, "s",
                                jd.Spend(), ask=lambda *a, **k: next(answers))
        self.assertEqual((p["sampled"], p["judged"], p["unjudged"], p["precision"]), (2, 1, 1, 100.0))

    def test_judge_without_json_or_cost_is_said(self):
        spend = jd.Spend()
        self.assertIsNone(jd.verdict("s", "t", spend, "c", run=lambda *a: {"result": "no json here"}))
        self.assertEqual(jd.verdict("s", "t", spend, "c", run=lambda *a: {"result": 'ok {"a": 1}', "total_cost_usd": 0.01}), {"a": 1})
        self.assertIsNone(jd.verdict("s", "t", spend, "c", run=lambda *a: None))
        d = spend.as_dict()
        self.assertEqual((d["turns"], d["failed"], d["unpriced"], d["usd"]), (3, 1, 1, 0.01))


class AlarmTest(unittest.TestCase):
    def test_status_to_alarm(self):
        now = dt.datetime(2026, 12, 2, 8, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            self.assertIsNone(alarm.quality_check(state, now, installed=False))
            self.assertEqual(alarm.quality_check(state, now, installed=True)["state"], "breach")
            (state / "quality-watch").mkdir()
            put = lambda v: (state / "quality-watch" / "status.json").write_text(json.dumps(v))
            put({"checked_at": "2026-12-02T07:00:00Z", "parts": {"ask": {"status": "ok"}}, "regressions": [], "line": "Ask 50/60"})
            self.assertEqual(alarm.quality_check(state, now, True)["state"], "ok")
            put({"checked_at": "2026-12-02T07:00:00Z", "parts": {"ask": {"status": "ok"}, "needs": {"status": "failed", "reason": "x"}},
                 "regressions": [{"metric": "ask.pct", "tonight": 50.0, "baseline": 80.0}], "line": "Ask 30/60"})
            c = alarm.quality_check(state, now, True)
            self.assertEqual(c["state"], "breach")
            self.assertIn("ask.pct 50.0 (was 80.0)", c["detail"])
            self.assertIn("needs: failed", c["detail"])
            put({"checked_at": "2026-11-30T07:00:00Z", "parts": {"ask": {"status": "ok"}}, "regressions": []})
            self.assertIn("h ago", alarm.quality_check(state, now, True)["detail"])


class SpeedAlarm(unittest.TestCase):
    """Owner 12-02: speed must not drift unnoticed. A median over 30 s (tonight's watched
    questions, or people's own asks of the last day from the work log) breaches quality_watch;
    a service session's (walk) asks are left out; an unreadable log is said, never fast."""

    def _log(self, d: Path, rows):
        import sqlite3
        (d / "work-log").mkdir()
        con = sqlite3.connect(d / "work-log" / "work-log.sqlite")
        con.execute("CREATE TABLE event (seq INTEGER PRIMARY KEY, at TEXT, kind TEXT, detail TEXT)")
        con.executemany("INSERT INTO event (at, kind, detail) VALUES (?, ?, ?)", rows)
        con.commit()
        con.close()

    def test_people_asks_of_the_last_day_without_service_sessions(self):
        from evals.watch import nightly
        now = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            self._log(Path(d), [
                ("2026-12-02T08:00:00Z", "ask", json.dumps({"latency_ms": 20000})),
                ("2026-12-02T07:00:00Z", "ask", json.dumps({"latency_ms": 40000})),
                ("2026-12-02T06:00:00Z", "ask", json.dumps({"latency_ms": 50000})),
                ("2026-12-02T05:00:00Z", "ask", json.dumps({"latency_ms": 900000, "service": "ops_walk"})),
                ("2026-11-30T05:00:00Z", "ask", json.dumps({"latency_ms": 999000})),   # older than a day
                ("2026-12-02T05:00:00Z", "note", json.dumps({"latency_ms": 999000})),  # not an ask
                ("2026-12-02T05:30:00Z", "ask", json.dumps({"outcome": "error"}))])    # no time: not counted
            got = nightly.user_ask_seconds(Path(d), now)
        self.assertEqual((got["median_s"], got["n"], got["service"]), (40.0, 3, 1))
        with tempfile.TemporaryDirectory() as d:
            gone = nightly.user_ask_seconds(Path(d), now)
        self.assertIsNone(gone["median_s"])
        self.assertIn("unreadable", gone["why"])

    def test_a_median_over_the_limit_breaches_and_the_alarm_says_it(self):
        rec = {"speed": {"users_24h": {"median_s": 94.1, "n": 127},
                         "watch": {"median_s": 22.0, "n": 15},
                         "other": {"median_s": None, "why": "work log unreadable"}}}
        got = core.speed_breaches(rec)
        self.assertEqual([(g["metric"], g.get("tonight"), g.get("unmeasured")) for g in got],
                         [("speed.users_24h", 94.1, None), ("speed.other", None, True)])
        self.assertEqual(core.median([1, 2, 3, 10]), 2.5)
        now = dt.datetime(2026, 12, 2, 9, 0, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            (state / "quality-watch").mkdir()
            (state / "quality-watch" / "status.json").write_text(json.dumps({
                "checked_at": "2026-12-02T07:00:00Z", "parts": {"ask": {"status": "ok"}},
                "regressions": got, "line": "Ask 13/15"}))
            c = alarm.quality_check(state, now, True)
        self.assertEqual(c["state"], "breach")
        self.assertIn("speed.users_24h 94.1 s (over 30 s)", c["detail"])


if __name__ == "__main__":
    unittest.main()


class _Conflict(Exception):
    """A psycopg error as the standby raises it when it cancels a read to replay WAL."""
    sqlstate = "40001"


class RecordsPartOnTheStandbyTests(unittest.TestCase):
    """The records part reads the standby: a read the standby cancelled to replay WAL is read
    again once (said in the status); any other error fails the part at once."""

    RESULT = {"all": {"n": 2, "pass": 2, "pct": 100.0}, "kinds": {"po": {"n": 2, "pct": 100.0}}}

    def _run(self, side_effect):
        from evals.watch import nightly
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(nightly.rq, "run", side_effect=side_effect) as run, \
                mock.patch.object(nightly.rq, "write_status"):
            rec = nightly.run(Path(tmp), people_file=None, n=0, holdout_k=0, pool=0, needs_n=0,
                              recall_m=0, days=1, only={"records"}, conc=1,
                              now=dt.datetime(2026, 12, 10, 10, tzinfo=dt.timezone.utc))
        return rec, run

    def test_a_recovery_conflict_is_read_again_once_and_said(self):
        conflict = _Conflict("terminating connection due to conflict with recovery")
        rec, run = self._run([conflict, self.RESULT])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])   # the same day's sample
        part = rec["parts"]["records"]
        self.assertEqual(part["status"], "ok")
        self.assertIn("conflict with recovery", part["retried_after"])

    def test_a_second_conflict_fails_the_part(self):
        conflict = _Conflict("terminating connection due to conflict with recovery")
        rec, run = self._run([conflict, conflict])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(rec["parts"]["records"]["status"], "failed")

    def test_any_other_error_is_not_retried(self):
        rec, run = self._run([RuntimeError("relation biz.purchase_orders does not exist")])
        self.assertEqual(run.call_count, 1)
        part = rec["parts"]["records"]
        self.assertEqual(part["status"], "failed")
        self.assertNotIn("retried_after", part)
