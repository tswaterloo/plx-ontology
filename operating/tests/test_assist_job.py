"""Hand Assist a whole job (``operating.assist_job``) on Postgres (the migration 0082 table) with a
stand-in for the sessions.

Checked at the boundary: a request, its plan and every piece are append-only rows folded into one state;
no piece is lost or run twice at 1, 10 and 60 pieces (and no piece count caps the job); a person's Stop
ends the job: no session starts after it, the model processes end, the pieces already prepared stay;
every failure is a typed row (a plan that is not JSON, an empty plan, a piece that raises: the others
stand); the table refuses UPDATE and DELETE; a message to someone outside is held when no outbound check
can run (fail closed); records a plan named that no read shows are listed.
Evidence label: isolated-fixture (a real Postgres, no model, no business system)."""
from __future__ import annotations

import json
import threading
import time
import unittest

import psycopg

from operating import assist_job as aj
from operating.pg.migrate import MIGRATIONS_DIR
from operating.tests import pg_testdb

ANN = "ann-oid"


class Fake:
    """A stand-in for ``Sessions``: ``plan`` answers the given plan, ``piece`` a prepared piece."""

    def __init__(self, pieces=3, plan=None, why="", delay=0.0, boom=()):
        self.n, self.why, self.delay, self.boom = pieces, why, delay, set(boom)
        self.plan_given = plan
        self.started: list[int] = []
        self.lock = threading.Lock()

    def plan(self, text):
        if self.why:
            return self.why, None, {}
        got = self.plan_given or {"summary": "do it", "checklist": [{"text": "call", "piece": 1}], "found": f"{self.n}",
                                  "not_found": "", "nothing": "",
                                  "pieces": [{"title": f"p{i}", "instruction": f"i{i}", "records": [f"R{i}"]}
                                             for i in range(1, self.n + 1)]}
        return "", got, {"calls": [{"tool": "plx.sql", "arguments": {"q": "x"}, "failed": False}],
                         "reads_list": ["h1"], "unread": ["emails: failing"], "fallbacks": [], "usd": "0.5"}

    def piece(self, n, total, piece, text):
        with self.lock:
            self.started.append(n)
        if n in self.boom:
            raise RuntimeError("boom")
        time.sleep(self.delay)
        return {"status": "prepared", "why": "", "summary": f"s{n}", "reply": "", "ask": None, "proposals": [],
                "todos": [], "reads": [f"R{n}"], "tool_reads": [], "reads_traced": True, "usd": "0.1",
                "records_unread": aj.unverified(piece["records"], [], [])}


class JobCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)

    def setUp(self):
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        self.pg.execute("DROP SCHEMA IF EXISTS assist CASCADE; CREATE SCHEMA assist")
        self.pg.execute((MIGRATIONS_DIR / "0082_assist_job_log.sql").read_text(encoding="utf-8"))
        self.pg.execute((MIGRATIONS_DIR / "0114_assist_job_origin.sql").read_text(encoding="utf-8"))
        self.pg.execute((MIGRATIONS_DIR / "0115_assist_job_origin_guard.sql").read_text(encoding="utf-8"))

    def run_job(self, fake, **kw):
        jid = aj.request(self.pg, ANN, "chase every late PO from DSM", origin="test")
        job = aj.Job(self.pg, jid, ANN, fake, **kw)
        return jid, job, job.run()


class Folding(JobCase):
    def test_a_job_is_the_fold_of_its_rows(self):
        jid, _job, status = self.run_job(Fake(3))
        self.assertEqual(status, "finished")
        got = aj.fold(aj.rows_of(self.pg, jid))
        self.assertEqual((got["status"], got["planned"], [p["n"] for p in got["pieces"]]), ("finished", 3, [1, 2, 3]))
        self.assertEqual(got["text"], "chase every late PO from DSM")
        self.assertEqual(got["plan_reads"], ["h1"])
        self.assertEqual(got["unread"], ["emails: failing"])
        self.assertEqual(got["usd"], 0.8)            # plan 0.5 + 3 x 0.1
        self.assertEqual(got["checklist"], [{"text": "call", "piece": 1}])

    def test_the_log_is_append_only(self):
        jid, _j, _s = self.run_job(Fake(1))
        for sql in ("UPDATE assist.job_log SET what = 'failed'", "DELETE FROM assist.job_log"):
            with self.assertRaises(psycopg.Error):
                self.pg.execute(sql)
        with self.assertRaises(ValueError):
            aj.append(self.pg, jid, ANN, "sent", {})

    def test_decisions_prepared_ids_and_edits_fold_onto_their_piece(self):
        jid, _j, _s = self.run_job(Fake(2))
        aj.append(self.pg, jid, ANN, "decided", {"piece": 2, "decision": "edited", "text": "mine",
                                                "edits": {"0": {"body": "new"}}})
        aj.append(self.pg, jid, ANN, "prepared", {"piece": 2, "index": 0, "prepared_id": "pw_1"})
        got = aj.fold(aj.rows_of(self.pg, jid))
        p2 = got["pieces"][1]
        self.assertEqual((p2["decision"], p2["edited_text"], p2["edits"], p2["prepared_ids"]),
                         ("edited", "mine", {"0": {"body": "new"}}, {0: "pw_1"}))
        self.assertEqual(got["pieces"][0]["decision"], "")

    def test_another_persons_jobs_are_not_listed(self):
        jid, _j, _s = self.run_job(Fake(1))
        self.assertEqual([j["job_id"] for j in aj.jobs_of(self.pg, [ANN], recent=None)], [jid])
        self.assertEqual(aj.jobs_of(self.pg, ["bob"], recent=None), [])

    def test_a_card_number_in_the_request_is_masked_and_an_empty_one_refused(self):
        jid = aj.request(self.pg, ANN, "pay with card 4111 1111 1111 1111 now", origin="test")
        self.assertNotIn("4111 1111 1111 1111", aj.fold(aj.rows_of(self.pg, jid))["text"])
        with self.assertRaises(ValueError):
            aj.request(self.pg, ANN, "   ", origin="test")


class Origin(JobCase):
    MIG = MIGRATIONS_DIR / "0114_assist_job_origin.sql"
    KNOWN_TEST = ("1975a47fde43440fadc3b39d", "cc3c777dda13442f90c1dadd")

    def origin_of(self, jid):
        return aj.fold(aj.rows_of(self.pg, jid))["origin"]

    def test_a_request_must_say_where_it_came_from_and_the_origin_is_stored_and_folded(self):
        with self.assertRaises(ValueError):
            aj.append(self.pg, "j1", ANN, "requested", {"text": "x"})
        with self.assertRaises(ValueError):
            aj.append(self.pg, "j1", ANN, "requested", {"text": "x"}, origin="guess")
        with self.assertRaises(ValueError):
            aj.append(self.pg, "j1", ANN, "started", {}, origin="test")
        self.assertEqual(self.origin_of(aj.request(self.pg, ANN, "a job", origin="person")), "person")
        self.assertEqual(self.origin_of(aj.request(self.pg, ANN, "a job", origin="test")), "test")
        with self.assertRaises(psycopg.Error):
            self.pg.execute("UPDATE assist.job_log SET origin = 'person' WHERE what = 'requested' AND origin = 'test'")

    def test_the_migration_backfills_only_what_is_recorded_and_is_idempotent(self):
        self.pg.execute("ALTER TABLE assist.job_log DROP COLUMN origin")      # the store as 0082 left it
        self.pg.execute((MIGRATIONS_DIR / "0082_assist_job_log.sql").read_text(encoding="utf-8"))   # and its guard
        rows = {"t1": ({"text": "any words"}, self.KNOWN_TEST[0]), "t2": ({"text": "any"}, self.KNOWN_TEST[1]),
                "wf": ({"text": "w", "workflow_id": "w1"}, "w" * 24), "fi": ({"text": "p", "from_item": "c"}, "p" * 24),
                "unk": ({"text": "New Assist screen test"}, "u" * 24)}
        for detail, jid in rows.values():
            self.pg.execute("INSERT INTO assist.job_log (job_id, person, what, detail) VALUES (%s, %s, 'requested', %s)",
                            (jid, ANN, json.dumps(detail)))
            self.pg.execute("INSERT INTO assist.job_log (job_id, person, what) VALUES (%s, %s, 'started')", (jid, ANN))
        sql = self.MIG.read_text(encoding="utf-8")
        for _ in range(2):
            self.pg.execute(sql)
            got = {jid: self.origin_of(jid) for _d, jid in rows.values()}
            self.assertEqual([got[self.KNOWN_TEST[0]], got[self.KNOWN_TEST[1]], got["w" * 24], got["p" * 24]],
                             ["test", "test", "workflow", "person"])
            self.assertIsNone(got["u" * 24])           # words that once looked like a test: unknown, shown
            self.assertEqual(self.pg.execute("SELECT count(*) FROM assist.job_log WHERE what = 'origin'").fetchone()[0], 4)
            self.assertEqual(self.pg.execute("SELECT count(*) FROM assist.job_log WHERE what = 'requested' "
                                             "AND origin IS NOT NULL").fetchone()[0], 0)    # no row was rewritten
        with self.assertRaises(psycopg.Error):         # the log stays append-only: a set origin is never changed
            self.pg.execute("UPDATE assist.job_log SET origin = 'person' WHERE what = 'origin'")
        with self.assertRaises(psycopg.Error):
            self.pg.execute("DELETE FROM assist.job_log WHERE what = 'origin'")

    def test_the_api_role_may_state_only_a_person_origin_and_still_cannot_do_the_rest(self):
        self.pg.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'plx_api') "
                        "THEN CREATE ROLE plx_api NOLOGIN; END IF; END $$")
        self.pg.execute("GRANT USAGE ON SCHEMA assist TO plx_api; GRANT SELECT, INSERT ON assist.job_log TO plx_api; "
                        "GRANT USAGE ON SEQUENCE assist.job_log_seq_seq TO plx_api")
        ins = "INSERT INTO assist.job_log (job_id, person, what, origin) VALUES (%s, %s, %s, %s)"

        def as_api(jid, what, origin):
            self.pg.execute("SET ROLE plx_api")
            try:
                self.pg.execute(ins, (jid, ANN, what, origin))
            finally:
                self.pg.execute("RESET ROLE")
        as_api("a1", "requested", "person")
        as_api("a2", "requested", None)
        for origin in ("test", "workflow"):
            with self.assertRaises(psycopg.Error):
                as_api("a3", "requested", origin)
        with self.assertRaises(psycopg.Error):         # still never an appended origin row
            as_api("a1", "origin", "person")
        with self.assertRaises(psycopg.Error):         # nor a row the API may not write
            as_api("a1", "started", None)
        self.pg.execute(ins, ("w1", ANN, "requested", "test"))   # the worker's own role is unchanged
        self.assertEqual(self.pg.execute("SELECT count(*) FROM assist.job_log WHERE job_id = 'a3'").fetchone()[0], 0)
        self.pg.execute("SET ROLE plx_api")
        try:
            with self.assertRaises(psycopg.Error):
                self.pg.execute("UPDATE assist.job_log SET person = 'x' WHERE job_id = 'a1'")
            with self.assertRaises(psycopg.Error):
                self.pg.execute("DELETE FROM assist.job_log WHERE job_id = 'a1'")
        finally:
            self.pg.execute("RESET ROLE")
        self.pg.execute((MIGRATIONS_DIR / "0115_assist_job_origin_guard.sql").read_text(encoding="utf-8"))   # reruns

    def test_a_requests_own_origin_wins_over_an_appended_origin_row(self):
        jid = aj.request(self.pg, ANN, "a job", origin="person")
        aj.append(self.pg, jid, ANN, "origin", {}, origin="test")
        self.assertEqual(self.origin_of(jid), "person")


class Cardinality(JobCase):
    def test_no_piece_is_lost_or_repeated_and_nothing_caps_the_count(self):
        for n in (1, 10, 60):
            fake = Fake(n, delay=0.01)
            started = time.monotonic()
            jid, _j, status = self.run_job(fake, parallel=8)
            got = aj.fold(aj.rows_of(self.pg, jid))
            self.assertEqual(status, "finished", n)
            self.assertEqual(sorted(fake.started), list(range(1, n + 1)), n)
            self.assertEqual([p["n"] for p in got["pieces"]], list(range(1, n + 1)), n)
            self.assertLess(time.monotonic() - started, 20, n)


class Failures(JobCase):
    def test_a_plan_that_is_not_usable_is_a_typed_failure_with_words(self):
        for why in ("plan_unreadable", "no_session", "job_screened", "plan_screened"):
            jid, _j, status = self.run_job(Fake(why=why))
            got = aj.fold(aj.rows_of(self.pg, jid))
            self.assertEqual((status, got["status"], got["reason"]), ("failed", "failed", why))
            self.assertTrue(got["message"])

    def test_an_empty_plan_is_failed_unless_it_names_the_record_that_shows_it_done(self):
        empty = {"summary": "", "checklist": [], "found": "", "not_found": "", "nothing": "", "pieces": []}
        jid, _j, status = self.run_job(Fake(plan=empty))
        self.assertEqual((status, aj.fold(aj.rows_of(self.pg, jid))["reason"]), ("failed", "plan_empty"))
        done = {**empty, "nothing": "PO 90412 shows received in full (po://90412)"}
        jid, _j, status = self.run_job(Fake(plan=done))
        got = aj.fold(aj.rows_of(self.pg, jid))
        self.assertEqual((status, got["status"], got["nothing"]), ("finished", "finished", done["nothing"]))

    def test_a_piece_that_raises_fails_alone_and_says_so(self):
        jid, _j, status = self.run_job(Fake(3, boom=(2,)))
        got = aj.fold(aj.rows_of(self.pg, jid))
        self.assertEqual(status, "finished")
        self.assertEqual([(p["n"], p["status"]) for p in got["pieces"]],
                         [(1, "prepared"), (2, "failed"), (3, "prepared")])
        self.assertEqual(got["pieces"][1]["why"], "piece_crashed")

    def test_plan_of_drops_what_is_unusable_and_refuses_non_json(self):
        self.assertIsNone(aj.plan_of("not json"))
        self.assertIsNone(aj.plan_of('{"summary": "x"}'))
        got = aj.plan_of(json.dumps({"summary": "s", "pieces": [{"title": "a", "instruction": "do", "records": ["R1", 5, None]},
                                                                 {"title": "b", "instruction": "  "}, "junk"]}))
        self.assertEqual([(p["title"], p["records"]) for p in got["pieces"]], [("a", ["R1", "5"])])

    def test_records_the_plan_named_that_no_read_shows_are_listed(self):
        self.assertEqual(aj.unverified(["PO-1", "PO-2"], ["x://PO-1"], [{"arguments": {"q": "PO-9"}}]), ["PO-2"])
        self.assertEqual(aj.unverified(["PO-9"], [], [{"arguments": {"q": "where PO-9"}}]), [])
        # a record the session saw in what a tool returned is read, though no argument names it
        self.assertEqual(aj.unverified(["bc://po/1"], [], [{"arguments": {"q": "select"}}], ["row bc://po/1 late"]), [])


    def test_a_handle_written_escaped_in_one_place_and_plain_in_another_is_the_same_record(self):
        self.assertEqual(aj.unverified(["calendar-event://x/AAA%3D%3D@1"], [], [], ["event calendar-event://x/AAA==@1"]), [])


class RefRepair(JobCase):
    def test_a_job_kept_with_short_refs_is_restated_with_handles_and_its_cost_counted_once(self):
        from operating import open_refs
        handle = ShortRefsAreKeptAsHandles.HANDLE
        ref = open_refs.short(handle)
        self.pg.execute("DROP SCHEMA IF EXISTS biz CASCADE; CREATE SCHEMA biz; "
                        "CREATE TABLE biz.teams_messages (handle text)")
        self.pg.execute("INSERT INTO biz.teams_messages SELECT 'teams-chat://19%3Aother' || g || '%40thread.v2/1' "
                        "FROM generate_series(1, 60) g")
        self.pg.execute("INSERT INTO biz.teams_messages VALUES (%s)", (handle,))
        jid = aj.request(self.pg, ANN, "answer Ricardo", origin="test")
        aj.append(self.pg, jid, ANN, "planned", {"pieces": 1, "usd": "0.5", "plan_reads": [ref]})
        aj.append(self.pg, jid, ANN, "piece", {"n": 1, "status": "prepared", "usd": "0.25",
                                               "planned_records": [ref, "teams-chat://r.aaaaaaaaaa"],
                                               "reads": [], "records_unread": [ref, "teams-chat://r.aaaaaaaaaa"],
                                               "tool_reads": [{"tool": "plx.open", "arguments": {"citation": ref}}]})
        aj.append(self.pg, jid, ANN, "finished", {"pieces": 1})
        dry = aj.repair_refs(self.pg)
        self.assertEqual((dry["resolved"], dry["unresolved"], dry["rows_restated"]),
                         (1, ["teams-chat://r.aaaaaaaaaa"], 2))
        self.assertEqual(len(aj.rows_of(self.pg, jid)), 4)          # a dry run appends nothing
        aj.repair_refs(self.pg, apply=True)
        job = aj.fold(aj.rows_of(self.pg, jid))
        self.assertEqual(job["plan_reads"], [handle])
        piece = job["pieces"][0]
        self.assertEqual(piece["planned_records"], [handle, "teams-chat://r.aaaaaaaaaa"])
        self.assertEqual(piece["records_unread"], ["teams-chat://r.aaaaaaaaaa"])   # the handle was opened
        self.assertEqual(piece["refs_unresolved"], ["teams-chat://r.aaaaaaaaaa"])
        self.assertEqual(job["usd"], 0.75)
        first = [r for r in aj.rows_of(self.pg, jid) if r["what"] == "piece"][0]
        self.assertEqual(str(piece["at"]), first["at"].isoformat())   # still the time it was prepared
        self.assertEqual(aj.repair_refs(self.pg, apply=True)["rows_restated"], 0)   # once only


class PremiseRecheck(JobCase):
    """Walk 12-01: a piece prepared 25 Nov still offered to ask QC to release two batches QC released on
    26 and 27 Nov. Each prepared piece is re-checked against the records it cites (``operating.premise``),
    the same way for every kind of record: a cited record with a newer version whose values differ is a
    change; a write stamp alone is not; a check that cannot run is ``unchecked``, never ``holds``."""
    PREPARED = "2026-11-25T17:40:10+00:00"

    def setUp(self):
        super().setUp()
        self.pg.execute("DROP SCHEMA IF EXISTS ontology CASCADE; CREATE SCHEMA ontology; "
                        "DROP SCHEMA IF EXISTS biz CASCADE; CREATE SCHEMA biz; "
                        "CREATE TABLE ontology.object_versions (object_id text, l1_handle text, recorded_at text, "
                        "  superseded_at text); "
                        "CREATE TABLE ontology.object_values (object_id text, property text, value text, "
                        "  markings text, l1_handle text); "
                        "CREATE TABLE biz.records (record_id text, type text, label text)")

    def batch(self, i, *, released_on=None, restamped=False):
        """A batch on hold when the piece was prepared; released (or only restamped) on ``released_on``.
        Returns the handle the piece cited (an earlier capture of the same row)."""
        oid, base = f'Batch:portal.app_batch_record:{{"id":"b{i}"}}', f"api://public.app_batch_record/b{i}"
        self.pg.execute("INSERT INTO biz.records VALUES (%s, 'Batch', %s)", (oid, f"BC-{i:05d}F"))
        old, new = f"{base}@5a1c29f59e06162d-100", f"{base}@5a1c29f59e06162d-200"
        end = f"{released_on}T13:55:52Z" if released_on else None
        self.pg.execute("INSERT INTO ontology.object_versions VALUES (%s, %s, '2026-11-18T18:42:18Z', %s)",
                        (oid, old, end))
        values = [("quality_status", "On-Hold", '["quality_controlled"]'), ("batch_code", f"BC-{i:05d}F", "[]"),
                  ("portal_updated_at", "2026-11-18", "[]")]
        for prop, value, marks in values:
            self.pg.execute("INSERT INTO ontology.object_values VALUES (%s, %s, %s, %s, %s)", (oid, prop, value, marks, old))
        if released_on:
            self.pg.execute("INSERT INTO ontology.object_versions VALUES (%s, %s, %s, NULL)", (oid, new, end))
            for prop, value, marks in values:
                if prop == "quality_status" and not restamped:
                    value = "Released"
                if prop == "portal_updated_at":
                    value = released_on
                self.pg.execute("INSERT INTO ontology.object_values VALUES (%s, %s, %s, %s, %s)",
                                (oid, prop, value, marks, new))
        return f"{base}@5a1c29f59e06162d-95142"

    def test_a_record_released_after_the_piece_makes_it_changed_and_only_that(self):
        from operating import premise
        released = self.batch(1, released_on="2026-11-27")
        restamped = self.batch(2, released_on="2026-11-26", restamped=True)
        held = self.batch(3)
        cites = premise.cited_records([[released, "teams-chat://19%3Ax/1"],
                                       {"todos": [{"record": restamped}]}, {"citations": [held]}])
        self.assertEqual(cites, [released, restamped, held])
        got = premise.check(self.pg, {"piece": (cites, self.PREPARED), "other": ([held], self.PREPARED)},
                            held=lambda: frozenset({"quality_controlled"}))
        self.assertEqual(got["other"]["status"], "holds")
        self.assertEqual(got["piece"]["status"], "changed")
        [moved] = got["piece"]["changed"]
        self.assertEqual((moved["label"], moved["changed_at"][:10]), ("BC-00001F", "2026-11-27"))
        self.assertEqual(moved["fields"], [{"name": "quality_status", "before": "On-Hold", "after": "Released",
                                            "shown": True}])
        # a reader without the marking is told the property changed, never its values
        blind = premise.check(self.pg, {"piece": (cites, self.PREPARED)}, held=lambda: frozenset())
        self.assertEqual(blind["piece"]["changed"][0]["fields"],
                         [{"name": "quality_status", "before": None, "after": None, "shown": False}])
        # prepared after the release: it already stood on the new version
        self.assertEqual(premise.check(self.pg, {"p": ([released], "2026-11-28T00:00:00Z")})["p"]["status"], "holds")

    def test_no_item_is_lost_at_1_10_and_60_and_an_unreadable_store_is_unchecked(self):
        from operating import premise
        cites = [self.batch(i, released_on="2026-11-27" if i % 2 else None) for i in range(60)]
        for n in (1, 10, 60):
            got = premise.check(self.pg, {i: ([cites[i]], self.PREPARED) for i in range(n)},
                                held=lambda: frozenset({"quality_controlled"}))
            self.assertEqual(sorted(got), list(range(n)))
            self.assertEqual([i for i in range(n) if got[i]["status"] == "changed"], [i for i in range(n) if i % 2])
        self.pg.execute("DROP TABLE ontology.object_values")
        got = premise.check(self.pg, {"a": (cites[:2], self.PREPARED), "b": ([], self.PREPARED)})
        self.assertEqual({k: v["status"] for k, v in got.items()}, {"a": "unchecked", "b": "unchecked"})
        self.assertTrue(got["a"]["reason"])


class Stopping(JobCase):
    def test_stop_before_any_session_logs_stopped_and_starts_none(self):
        jid = aj.request(self.pg, ANN, "job", origin="test")
        aj.append(self.pg, jid, ANN, "stop", {})
        fake = Fake(3)
        job = aj.Job(self.pg, jid, ANN, fake)
        job.stopped.set()
        self.assertEqual(job.run(), "stopped")
        self.assertEqual(fake.started, [])
        self.assertEqual(aj.fold(aj.rows_of(self.pg, jid))["status"], "stopped")

    def test_a_stop_mid_job_ends_sessions_keeps_prepared_pieces_and_starts_no_more(self):
        fake = Fake(12, delay=0.2)
        ended: list[int] = []
        jid = aj.request(self.pg, ANN, "job", origin="test")
        watch = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(watch.close)
        job = aj.Job(self.pg, jid, ANN, fake, parallel=2, stop_poll=0.05, end=lambda: ended.append(1) or 0)
        t = threading.Thread(target=lambda: self.assertEqual(job.run(watch), "stopped"))
        t.start()
        while len(fake.started) < 2:
            time.sleep(0.01)
        aj.append(self.pg, jid, ANN, "stop", {})
        t.join(20)
        self.assertFalse(t.is_alive())
        got = aj.fold(aj.rows_of(self.pg, jid))
        self.assertEqual(got["status"], "stopped")
        self.assertTrue(ended)
        self.assertLess(len(fake.started), 12)                       # no session started after the stop was seen
        self.assertEqual(len(got["pieces"]), 12)                      # every piece has a row: prepared or stopped
        self.assertTrue(any(p["status"] == "stopped" for p in got["pieces"]))
        self.assertTrue(all(p["status"] in ("prepared", "stopped") for p in got["pieces"]))

    def test_a_piece_ended_by_the_stop_says_stopped_not_what_the_killed_session_reported(self):
        class Killed(Fake):
            def piece(self, n, total, piece, text):
                self.job.stopped.set()           # the person's Stop arrives while this session runs
                return {"status": "failed", "why": "check_failed", "message": "The second check could not run"}
        fake = Killed(1)
        jid = aj.request(self.pg, ANN, "job", origin="test")
        fake.job = job = aj.Job(self.pg, jid, ANN, fake)
        self.assertEqual(job.run(), "stopped")
        piece = aj.fold(aj.rows_of(self.pg, jid))["pieces"][0]
        self.assertEqual((piece["status"], piece["why"], piece["message"]), ("stopped", "stopped", ""))

    def test_descendants_finds_only_children_of_this_process(self):
        import subprocess
        child = subprocess.Popen(["sleep", "30"])
        try:
            import os
            self.assertIn(child.pid, aj.descendants(os.getpid()))
            self.assertNotIn(os.getpid(), aj.descendants(os.getpid()))
        finally:
            child.kill()
            child.wait()

    def test_watch_repeats_stop_kill_on_every_poll_and_logs_watcher_errors(self):
        class FlakyWatch:
            def __init__(self):
                self.calls = 0

            def execute(self, sql, params=()):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("transient db error")
                return self

            def fetchone(self):
                return (1,)

        jid = aj.request(self.pg, ANN, "job", origin="test")
        kills: list[int] = []

        def end_kill():
            kills.append(1)
            if len(kills) == 2:
                raise OSError("transient kill error")
            if len(kills) >= 3:
                job._done.set()
            return 1

        job = aj.Job(self.pg, jid, ANN, Fake(1), stop_poll=0.01, end=end_kill)
        flaky = FlakyWatch()
        with self.assertLogs("operating.assist_job", level="WARNING") as logs:
            job.watch(flaky)
        self.assertTrue(job.stopped.is_set())
        self.assertGreaterEqual(len(kills), 3)
        self.assertEqual(flaky.calls, 2)             # stopped querying DB once Stop was seen, kept calling end()
        self.assertGreaterEqual(len(logs.output), 2) # logged both the DB poll error and the kill error


class Dispatcher(JobCase):
    def test_serve_starts_each_requested_job_once_and_logs_a_dead_worker(self):
        import sys
        import tempfile
        from pathlib import Path
        fresh = aj.request(self.pg, ANN, "a new job", origin="test")
        dead = aj.request(self.pg, ANN, "a job whose worker died", origin="test")
        aj.append(self.pg, dead, ANN, "started", {})
        done = aj.request(self.pg, ANN, "a finished job", origin="test")
        aj.append(self.pg, done, ANN, "started", {})
        aj.append(self.pg, done, ANN, "finished", {})
        out = Path(tempfile.mkdtemp()) / "spawned.txt"
        script = f"import sys; open({str(out)!r}, 'a').write(sys.argv[sys.argv.index('--job') + 1] + chr(10))"
        self.assertEqual(aj.serve("s", "d", argv0=[sys.executable, "-c", script, "--"], poll=0.05, dsn=self.dsn), 0)
        self.assertEqual(out.read_text().split(), [fresh])
        got = aj.fold(aj.rows_of(self.pg, dead))
        self.assertEqual((got["status"], got["reason"]), ("failed", "worker_died"))
        self.assertEqual(aj.fold(aj.rows_of(self.pg, done))["status"], "finished")
        # the child here ended without logging anything: said, and the job is not started a second time
        gone = aj.fold(aj.rows_of(self.pg, fresh))
        self.assertEqual((gone["status"], gone["reason"]), ("failed", "worker_died"))

    def test_a_job_stopped_before_it_started_is_ended_not_run(self):
        jid = aj.request(self.pg, ANN, "job", origin="test")
        aj.append(self.pg, jid, ANN, "stop", {})
        self.assertEqual(aj.run_job(jid, "s", "d", dsn=self.dsn), 0)
        got = aj.fold(aj.rows_of(self.pg, jid))
        self.assertEqual(got["status"], "stopped")
        self.assertNotIn("started", [r["what"] for r in aj.rows_of(self.pg, jid)])


class Outbound(unittest.TestCase):
    def test_a_message_to_someone_outside_is_held_when_no_check_can_run(self):
        from operating import autopilot_agent_io as io
        mail = {"tool": "plx.prepare_write", "arguments": {"system": "mail", "operation": "send_email", "target": {},
                                                           "change": {"to": ["buyer@supplier.example"], "subject": "PO",
                                                                      "body": "Where is PO 1?"}, "reason": "chase"}}
        kept, back = io.outbound_proposals([mail], {"event_type": "assistant.job"}, {"ann": ["ann@ours.example"]},
                                           "ann", "", [], lambda: None)
        self.assertEqual((kept, len(back)), ([], 1))


class WebLinkAndAccessTests(unittest.TestCase):
    def _bare_sessions(self):
        class _People:
            directory = {"exec@plx.example": "oid-exec", "alex@plx.example": "oid-alex"}

            class guard:
                @staticmethod
                def is_excluded(oid):
                    return oid == "oid-exec"

            @staticmethod
            def identity_clear(address):
                return address == "alex@plx.example"

            @staticmethod
            def participant_clear(_who):
                return True   # who took part decides nothing (business rule 2026-11-21)

        sess = object.__new__(aj.Sessions)
        sess.person = "alex"
        sess.people = _People()
        return sess

    def test_prompts_advertise_read_web_link_and_full_permitted_system_reads(self):
        for prompt in (aj.PLAN_TASK, aj.PIECE_TASK):
            self.assertIn("plx.read_web_link", prompt)
            self.assertIn("plx.sql", prompt)
            self.assertIn("plx.search", prompt)
            self.assertIn("plx.open", prompt)
            self.assertIn("plx.precedents", prompt)
            self.assertIn("SharePoint", prompt)

    def test_read_web_link_succeeds_on_public_article_with_salary_payroll_and_external_author_email(self):
        from unittest import mock

        sess = self._bare_sessions()
        recorded = []
        web_tool = sess._read_web_link_tool(recorded=recorded)
        article_url = "https://cheatsheetseries.owasp.org/cheatsheets/Cryptographic_Storage_Cheat_Sheet.html"
        article_body = (
            "Encrypt sensitive data at rest such as payroll and salary records (e.g. pay stub, gross pay, "
            "net pay, total deductions, or HR tables) using AES-256-GCM. "
            "Contact author@lu.se for the Lund University benchmark. Example card 4111 1111 1111 1111."
        )
        # this exact text still triggers the pay_or_hr screen; an address in it decides nothing
        self.assertEqual(sess.screen(article_body), "pay_or_hr")
        self.assertIsNone(sess.screen("Contact author@lu.se for details"))
        fake_fetch = {
            "ok": True,
            "url": article_url,
            "final_url": article_url,
            "domain": "cheatsheetseries.owasp.org",
            "status": 200,
            "content_type": "text/html",
            "title": "OWASP Cryptographic Storage (salary/payroll guidance)",
            "text": article_body,
            "truncated": False,
            "char_count": len(article_body),
        }
        with mock.patch("operating.web_link_reader.fetch_web_link", return_value=dict(fake_fetch)) as patched:
            got = web_tool.call({"url": article_url})
        patched.assert_called_once()
        self.assertTrue(got["ok"])
        self.assertEqual(got["url"], article_url)
        self.assertIn("AES-256-GCM", got["text"])
        self.assertIn("author@lu.se", got["text"])
        # Card numbers are still masked on served web text
        self.assertNotIn("4111 1111 1111 1111", got["text"])
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["url"], article_url)

    def test_read_web_link_still_blocks_private_and_metadata_hosts(self):
        sess = self._bare_sessions()
        web_tool = sess._read_web_link_tool()
        for bad_url in (
            "http://127.0.0.1:8080/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://intranet.internal/payroll",
            "file:///etc/passwd",
        ):
            got = web_tool.call({"url": bad_url})
            self.assertFalse(got["ok"], bad_url)
            self.assertEqual(got["error"], "blocked_url", bad_url)

    def test_internal_thread_screening_remains_intact(self):
        sess = self._bare_sessions()
        self.assertEqual(
            sess.screen("Internal payroll pay stub for Jan: gross pay $4000, net pay $3100, total deductions $900"),
            "pay_or_hr",
        )
        # who wrote or is named in a thread decides nothing (business rule 2026-11-21)
        self.assertIsNone(sess.screen("Forwarded from exec@plx.example about Q4"))
        self.assertIsNone(sess.screen("Forwarded from unknown@external.example"))
        self.assertIsNone(sess.screen("PO 90412 delivery confirmed with alex@plx.example"))

    def test_split_public_web_reads_and_trace_url_extraction(self):
        web_entry = {
            "ok": True,
            "url": "https://docs.aws.amazon.com/kms/latest/developerguide/best-practices.html",
            "final_url": "https://docs.aws.amazon.com/kms/latest/developerguide/best-practices.html",
            "text": "Encrypt payroll tables with KMS envelope encryption. Contact author@lu.se",
        }
        internal_entry = "Internal email from exec@plx.example about payroll"
        raw_reads = [json.dumps(web_entry), internal_entry]
        internal, public_web = aj._split_public_web_reads(raw_reads, [web_entry])
        self.assertEqual(internal, [internal_entry])
        self.assertEqual(public_web, [json.dumps(web_entry)])
        # Unrecorded spoofed payload stays in internal reads for full screening
        spoofed = json.dumps({**web_entry, "text": "spoofed internal payroll leak"})
        internal2, public_web2 = aj._split_public_web_reads([spoofed], [web_entry])
        self.assertEqual(internal2, [spoofed])
        self.assertEqual(public_web2, [])
        # Trace extraction preserves opened web link URLs
        reads = aj._extract_reads_from_trace(
            [],
            [{"tool": "plx.read_web_link", "arguments": {"url": web_entry["url"]}, "failed": False}],
        )
        self.assertEqual(reads, [web_entry["url"]])


class ShortRefsAreKeptAsHandles(unittest.TestCase):
    """Walk 12-01: every Teams source in an Assist chain of custody was "Unavailable" (``/api/source``
    404) and a piece could not open what its plan named ("no result of this session showed it"): the
    job kept the short refs (``teams-chat://r.xxxx``) the session's model wrote, which mean something
    only inside that session. What the job keeps names the full handles; a ref no result showed is
    kept as written and said (``refs_unresolved``), never dropped."""
    HANDLE = ("teams-chat://19%3A2fa886e4-3afa-47bc-8b5e-f8b9764281d5_bdc76b9a-c264-41dd-97e0-"
              "710034ed760d%40unq.gbl.spaces/1764000000000")
    NEVER_SHOWN = "teams-chat://r.aaaaaaaaaa"

    def _sessions(self, answer, cut=False):
        import types
        from operating import open_refs
        from operator_api import autopilot_context as ac
        ref = open_refs.short(self.HANDLE)

        def session():   # what the claude stream gives: the model's arguments, the results it saw
            if cut:
                # a long result the client saved aside: the events hold its preview only, no
                # handle; the gate saw it whole and its map rides on the run (``agent["refs"]``)
                ac.note_session(types.SimpleNamespace(usage={}, agent={"refs": {
                    ref: self.HANDLE, "teams-chat://r.bbbbbbbbbb": "teams-chat://not-its-hash"}},
                    events=[{"type": "tool_call", "name": "plx.search",
                             "arguments": {"query": "QC release"},
                             "result": "Output too large; saved to a file. Preview: ...",
                             "is_error": False}]))
                return
            ac.note_session(types.SimpleNamespace(usage={}, events=[
                {"type": "tool_call", "name": "plx.search", "arguments": {"query": "QC release"},
                 "result": {"documents": [{"citation": self.HANDLE, "ref": ref}]}, "is_error": False},
                {"type": "tool_call", "name": "plx.open", "arguments": {"citation": ref},
                 "result": {"citation": self.HANDLE, "text": "Can you release it?"}, "is_error": False}]))

        class Lookup:
            def run(self, *_a, **_k):
                session()
                return answer(ref), []

        class Assistant:
            lookup = Lookup()

            def _usable_reads(self, reads):
                return list(reads), []

            def run(self, *_a, **_k):
                session()
                return answer(ref), ""

        class People:
            directory: dict = {}

            class guard:
                @staticmethod
                def is_excluded(_oid):
                    return False

            @staticmethod
            def identity_clear(_who):
                return True

            @staticmethod
            def participant_clear(_who):
                return True   # who took part decides nothing (business rule 2026-11-21)

        sess = object.__new__(aj.Sessions)
        sess.person, sess.people, sess.assistant, sess.notes_of = "alex", People(), Assistant(), None
        sess.maps = ({}, {"alex": ["alex@plx.example"]}, set())
        sess._lead, sess._lock = ("", None, [], [], []), threading.Lock()
        sess.local = threading.local()
        return sess, ref

    def test_the_plan_and_a_piece_keep_full_handles(self):
        plan_json = lambda ref: json.dumps({  # noqa: E731
            "summary": f"Ricardo asked in {ref}", "found": "", "not_found": "", "nothing": "",
            "checklist": [{"text": f"answer {ref}", "piece": 1}],
            "pieces": [{"title": "Answer Ricardo", "instruction": f"reply to {ref}",
                        "records": [ref, self.NEVER_SHOWN]}]})
        sess, ref = self._sessions(plan_json)
        why, planned, meta = sess.plan("answer Ricardo")
        self.assertEqual(why, "")
        piece = planned["pieces"][0]
        self.assertEqual(piece["records"], [self.HANDLE, self.NEVER_SHOWN])
        self.assertEqual(piece["instruction"], f"reply to {self.HANDLE}")
        self.assertIn(self.HANDLE, meta["reads_list"])
        self.assertNotIn(ref, json.dumps([planned, meta["calls"], meta["reads_list"]]))
        self.assertEqual(meta["refs_unresolved"], [self.NEVER_SHOWN])

        from operating.autopilot_agent import Decision
        sess, ref = self._sessions(lambda r: Decision(summary=f"Ricardo asked in {r}", reply="Yes, released.",
                                                      todos=[{"system": "teams", "record": r, "what": "reply"}]))
        got = sess.piece(1, 1, {"title": "Answer Ricardo", "instruction": f"reply to {self.HANDLE}",
                                "records": [self.HANDLE]}, "answer Ricardo")
        self.assertEqual(got["status"], "prepared", got)
        self.assertEqual(got["todos"][0]["record"], self.HANDLE)
        self.assertIn(self.HANDLE, got["reads"])
        self.assertEqual(got["records_unread"], [])     # the plan's handle is the one the piece opened
        self.assertNotIn(ref, json.dumps(got, default=str))
        self.assertNotIn("refs_unresolved", got)

    def test_refs_the_gate_saw_resolve_when_the_client_cut_the_result(self):
        """Live 12-01: an Assist plan kept 7 mail refs (``graph-mail://r.jb4ipvs4uy``...) that a
        30-hit search showed; the client's copy of that long result held no handle, so every
        load of the job asked ``/api/source`` for them and got 404 three times."""
        plan_json = lambda ref: json.dumps({  # noqa: E731
            "summary": f"Ricardo asked in {ref}", "found": "", "not_found": "", "nothing": "",
            "checklist": [], "pieces": [{"title": "Answer", "instruction": f"reply to {ref}",
                                         "records": [ref, "teams-chat://r.bbbbbbbbbb"]}]})
        sess, ref = self._sessions(plan_json, cut=True)
        _why, planned, meta = sess.plan("answer Ricardo")
        # the gate's ref resolves; one whose handle is not its hash is never taken
        self.assertEqual(planned["pieces"][0]["records"], [self.HANDLE, "teams-chat://r.bbbbbbbbbb"])
        self.assertEqual(meta["refs_unresolved"], ["teams-chat://r.bbbbbbbbbb"])

if __name__ == "__main__":
    unittest.main()
