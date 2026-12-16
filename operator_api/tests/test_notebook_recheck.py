"""Notebook facts that keep themselves honest (``operator_api.notebook_recheck``): a fact's
stored check is re-run nightly and when a full reader's Ask reads it; a fact whose evidence
stops holding is shown contradicted with what changed, retired after the grace period and
kept as history; a check that cannot run says why and fails the nightly run; a session may
revise or retire a fact, its earlier words kept."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from operating.declared_schema import notebook as declared
from operator_api import feedback as fb
from operator_api import notebook as nb
from operator_api import notebook_recheck as rc
from operator_api.mock import MockBackend
from operator_api.tests.test_feedback import Grants, Guard
from operator_api.tests.test_notebook import classes, notes_read, reader, sql_read

CHECK = ("SELECT count(*) FILTER (WHERE record_class = 'real') = 0 AS holds, "
         "count(*) FILTER (WHERE record_class = 'real') || ' real BC rows' AS found "
         "FROM sales_invoices WHERE source_systems = 'bc'")


class Db:
    """A stand-in database: each statement answers from ``answers`` (a callable or a value:
    (columns, rows), or an exception to raise). Counts statements and connections."""

    def __init__(self, answer):
        self.answer = answer
        self.ran: list[str] = []
        self.opened = 0

    def executor(self):
        self.opened += 1

        tables = classes()()[0]

        def execute(sql):
            if "class_counts" in sql or "information_schema" in sql:
                return tables(sql)   # what a statement can read: unmarked business views
            self.ran.append(sql)
            got = self.answer(sql) if callable(self.answer) else self.answer
            if isinstance(got, Exception):
                raise got
            return got
        return execute, lambda: None


def holding(found="0 real BC rows"):
    return (["holds", "found"], [(True, found)])


def broken(found="12 real BC rows"):
    return (["holds", "found"], [(False, found)])


def fact(key="bc-pilot", query=CHECK, found="0 real BC rows", markings=()):
    return {"key": key, "status": "confirmed", "markings": list(markings),
            "text": "Business Central holds no real sales invoice: every BC-only invoice is "
                    "pilot; its first real one would flip this.",
            "evidence": [{"kind": "check", "query": query, "found": found,
                          "at": "2026-12-08T21:00:00Z"}]}


def owner(key="staff:owner"):
    who = reader(key, "Owner")
    who.session.full = True
    return who


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {
            "PLX_FEEDBACK_DIR": str(Path(self.tmp.name) / "feedback"),
            "PLX_FEEDBACK_ADMINS": "staff:owner"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(rc.GRACE_ENV, None)
        os.environ.pop(rc.READ_WINDOW_ENV, None)
        os.environ.pop("PLX_PG_DSN", None)
        for name, value in (("exclusion", lambda: Guard()),
                            ("owner_open", lambda s: bool(getattr(s, "full", False)))):
            patch = mock.patch.object(fb, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.backend = MockBackend()
        self.backend.held_markings = Grants({})
        self.backend.feedback_store = fb.FeedbackStore(Path(self.tmp.name) / "feedback")
        self.addCleanup(self.backend.feedback_store.close)
        self.store = nb.NotebookStore(Path(self.tmp.name) / "notebook")
        self.addCleanup(self.store.close)
        self.backend.notebook_store = self.store

    def seeded(self, **kw):
        self.store.seed([fact(**kw)], "seed")
        return next(n for n in self.store.all() if n["seed_key"] == kw.get("key", "bc-pilot"))

    def owner_read(self, query=None):
        got = nb.tool(self.backend, owner()).call({"action": "read",
                                                   **({"query": query} if query else {})})
        return got["notes"]


class Recheck(Base):
    def test_a_fact_whose_evidence_stops_holding_is_contradicted_then_retired_never_deleted(self):
        note = self.seeded()
        db = Db(holding())
        ran = rc.recheck(self.store, self.store.all(), db.executor, by=rc.NIGHTLY_BY,
                         at="2026-12-09T09:00:00Z")
        self.assertEqual((ran["holds"], ran["checked"]), ([note["id"]], 1))
        self.assertEqual(db.ran, [CHECK])
        # BC becomes real: the same statement now finds real rows
        db.answer = broken()
        ran = rc.recheck(self.store, self.store.all(), db.executor, by=rc.NIGHTLY_BY,
                         at="2026-12-10T09:00:00Z")
        self.assertEqual(ran["contradicted"], [note["id"]])
        shown = self.owner_read()[0]
        check = shown["evidence_check"]
        self.assertEqual((check["state"], check["found_now"], check["found_when_written"],
                          check["contradicted_since"]),
                         ("contradicted", "12 real BC rows", "0 real BC rows",
                          "2026-12-10T09:00:00Z"))
        self.assertNotIn("retired", shown)
        # still contradicted inside the grace period: not retired
        rc.recheck(self.store, self.store.all(), db.executor, by=rc.NIGHTLY_BY,
                   at="2026-12-16T09:00:00Z")
        self.assertIsNone(self.store.get(note["id"])["retired_at"])
        # past the grace period: retired, kept, shown retired, never re-run
        ran = rc.recheck(self.store, self.store.all(), db.executor, by=rc.NIGHTLY_BY,
                         at="2026-12-17T09:00:00Z")
        self.assertEqual(ran["retired"], [note["id"]])
        kept = self.store.get(note["id"])
        self.assertEqual(kept["text"], note["text"])
        self.assertIn("has not held since 2026-12-10", kept["retired_why"])
        self.assertEqual(self.owner_read()[0]["retired"]["by"], rc.NIGHTLY_BY)
        before = len(db.ran)
        again = rc.recheck(self.store, self.store.all(), db.executor, by=rc.NIGHTLY_BY)
        self.assertEqual((again["checked"], again["already_retired"], len(db.ran)),
                         (0, 1, before))
        history = self.store._conn.execute(
            "SELECT state FROM note_recheck WHERE note_id = ? ORDER BY at", (note["id"],)
        ).fetchall()
        self.assertEqual([r[0] for r in history],
                         ["holds", "contradicted", "contradicted", "contradicted"])

    def test_holding_again_inside_the_grace_period_clears_the_contradiction(self):
        note = self.seeded()
        rc.recheck(self.store, self.store.all(), Db(broken()).executor, by="x",
                   at="2026-12-10T09:00:00Z")
        rc.recheck(self.store, self.store.all(), Db(holding()).executor, by="x",
                   at="2026-12-12T09:00:00Z")
        kept = self.store.get(note["id"])
        self.assertEqual((kept["check_state"], kept["contradicted_since"], kept["retired_at"]),
                         ("holds", None, None))

    def test_a_check_that_cannot_run_says_why_and_is_neither_holding_nor_contradicted(self):
        cases = {
            "error": RuntimeError("canceling statement due to statement timeout"),
            "two rows": (["holds", "found"], [(True, "a"), (True, "b")]),
            "no rows": (["holds", "found"], []),
            "null holds": (["holds", "found"], [(None, "a")]),
            "text holds": (["holds", "found"], [("yes", "a")]),
            "no found column": (["holds"], [(True,)]),
        }
        for name, answer in cases.items():
            with self.subTest(name):
                note = self.seeded(key=name)
                ran = rc.recheck(self.store, [self.store.get(note["id"])], Db(answer).executor,
                                 by="x")
                self.assertIn(note["id"], ran["unrunnable"])
                kept = self.store.get(note["id"])
                self.assertEqual((kept["check_state"], kept["contradicted_since"]),
                                 ("unrunnable", None))
                self.assertTrue(kept["last_recheck"]["error"])
        # not a single SELECT: never sent to the database
        for query in ("DELETE FROM notes", "  UPDATE x SET y = 1", ""):
            with self.subTest(query=query):
                db = Db(holding())
                note = self.seeded(key="bad-" + query, query=query)
                ran = rc.recheck(self.store, [self.store.get(note["id"])], db.executor, by="x")
                self.assertIn(note["id"], ran["unrunnable"])
                self.assertEqual(db.ran, [])

    def test_nightly_fails_the_unit_when_a_check_cannot_run_and_says_what_it_did(self):
        self.store.seed([fact("ok"), fact("bad", query="SELECT 1 AS x")], "seed")
        self.store.add(text="no check here", source="seed", author="seed", markings=[],
                       status="confirmed")
        state = Path(self.tmp.name)
        answers = {CHECK: holding(), "SELECT 1 AS x": (["x"], [(1,)])}
        with mock.patch.object(rc, "pg_execute",
                               lambda dsn: Db(lambda sql: answers[sql]).executor()):
            out = io.StringIO()
            with redirect_stdout(out):
                code = rc.main(["nightly", "--state-dir", str(state), "--dsn", "postgresql://x"])
        said = json.loads(out.getvalue())
        self.assertEqual((code, said["checked"], said["holds"], said["no_check"]), (1, 2, 1, 1))
        self.assertEqual(len(said["unrunnable"]), 1)
        # no database address: blocked, nothing re-checked
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(rc.main(["nightly", "--state-dir", str(state)]), 2)
        self.assertEqual(json.loads(out.getvalue())["status"], "blocked")

    def test_nightly_reads_the_apis_own_state_dir_when_none_is_given(self):
        # 12-11: the unit named /var/lib/plx-workbench/state, a layout this host does not use
        self.assertEqual(rc.api_state_dir({"PLX_API_ARGS": "--entra-resource /e.json "
                                           "--state-dir /data/plx-state --ask"}), "/data/plx-state")
        self.assertEqual(rc.api_state_dir({"PLX_API_ARGS": "--state-dir=/srv/s"}), "/srv/s")
        self.assertIsNone(rc.api_state_dir({"PLX_API_ARGS": "--ask"}))
        state = Path(self.tmp.name)
        self.store.seed([fact("ok")], "seed")
        answers = {CHECK: holding()}
        with mock.patch.object(rc, "pg_execute",
                               lambda dsn: Db(lambda sql: answers[sql]).executor()), \
                mock.patch.dict(os.environ, {"PLX_API_ARGS": f"--state-dir {state}"}):
            out = io.StringIO()
            with redirect_stdout(out):
                code = rc.main(["nightly", "--dsn", "postgresql://x"])
        self.assertEqual((code, json.loads(out.getvalue())["checked"]), (0, 1))
        with mock.patch.dict(os.environ, {"PLX_API_ARGS": ""}):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(rc.main(["nightly", "--dsn", "postgresql://x"]), 2)
        self.assertEqual(json.loads(out.getvalue())["status"], "blocked")

    def test_an_ask_read_rechecks_stale_facts_only_for_a_full_readers_own_session(self):
        note = self.seeded()
        db = Db(broken())
        self.backend.notebook_executor = db.executor
        # a restricted reader: shown the last re-check, nothing re-run, and told so
        got = nb.tool(self.backend, reader("staff:ana")).call({"action": "read"})
        self.assertEqual((db.ran, got["notes"][0]["evidence_check"]["state"]),
                         ([], "not re-run yet"))
        self.assertIn("not_rechecked", got["recheck"])
        # a viewing-as session of the owner writes nothing
        viewing = owner()
        viewing.session.view_as = True
        nb.tool(self.backend, viewing).call({"action": "read"})
        self.assertEqual(db.ran, [])
        # the owner's own session: re-run, shown contradicted, ranked after current facts
        plain = self.store.add(text="Sage is the GL", source="seed", author="seed",
                               markings=[], status="unconfirmed")
        got = nb.tool(self.backend, owner()).call({"action": "read"})
        self.assertEqual(got["recheck"]["contradicted"], [note["id"]])
        self.assertEqual([n["id"] for n in got["notes"]], [plain["id"], note["id"]])
        self.assertEqual(got["notes"][1]["evidence_check"]["state"], "contradicted")
        # read again inside the window: not re-run
        nb.tool(self.backend, owner()).call({"action": "read"})
        self.assertEqual(len(db.ran), 1)
        # no database address at all: the read says so, never pretends it re-checked
        del self.backend.notebook_executor
        with mock.patch.dict(os.environ, {rc.READ_WINDOW_ENV: "0.0001"}):
            self.store._conn.execute("UPDATE note_state SET checked_at = '2000-01-01T00:00:00Z'")
            got = nb.tool(self.backend, owner()).call({"action": "read"})
        self.assertIn("no database address", got["recheck"]["not_rechecked"])

    def test_a_restricted_reader_never_sees_a_marked_facts_check_through_any_path(self):
        self.store.seed([fact("gl", markings=["finance"], found="CAD 1,184,091.82 open")],
                        "seed")
        self.backend.notebook_executor = Db(holding("CAD 1,184,091.82 open")).executor
        nb.tool(self.backend, owner()).call({"action": "read"})   # re-run, found stored
        ana = reader("staff:ana")
        self.assertEqual(nb.tool(self.backend, ana).call({"action": "read"})["notes"], [])
        self.assertEqual(nb.readable(self.backend, ana, "CAD"), [])
        nid = self.store.all()[0]["id"]
        for action in ({"action": "retire", "id": nid, "said": "x", "evidence": ["sql://r1"]},
                       {"action": "revise", "id": nid, "text": "y", "said": "x",
                        "evidence": ["sql://r1"]}):
            got = nb.tool(self.backend, ana).call(action, [sql_read("sql://r1")])
            self.assertEqual(got["error"], "not_found")
        self.assertIsNone(self.store.get(nid)["retired_at"])

    def test_a_session_revises_or_retires_a_fact_and_the_earlier_words_are_kept(self):
        note = self.seeded()
        tool = nb.tool(self.backend, owner())
        # said and evidence are needed
        self.assertEqual(tool.call({"action": "retire", "id": note["id"],
                                    "evidence": ["sql://r1"]}, [sql_read("sql://r1")])["error"],
                         "refused")
        check_read = sql_read("sql://rc1", CHECK)
        self.backend.notebook_executor = Db(broken()).executor
        # a check that does not hold now is refused: nothing changes
        got = tool.call({"action": "revise", "id": note["id"], "text": "BC is live now.",
                         "said": "BC posts real invoices", "evidence": ["sql://rc1"],
                         "check": "sql://rc1"}, [check_read])
        self.assertEqual(got["error"], "refused")
        self.assertEqual(self.store.get(note["id"])["text"], note["text"])
        flipped = "SELECT true AS holds, 'BC posts real invoices' AS found"
        self.backend.notebook_executor = Db(holding("BC posts real invoices")).executor
        got = tool.call({"action": "revise", "id": note["id"], "text": "BC posts real invoices "
                         "since 2027-01-04.", "said": "real BC invoices appear",
                         "evidence": ["sql://rf"], "check": "sql://rf"},
                        [sql_read("sql://rf", flipped)])
        self.assertTrue(got["ok"], got)
        kept = self.store.get(note["id"])
        self.assertEqual((kept["status"], rc.check_of(kept)), ("candidate", flipped))
        versions = self.store.versions(note["id"])
        self.assertEqual((versions[0]["text"], versions[0]["why"]),
                         (note["text"], "real BC invoices appear"))
        got = tool.call({"action": "retire", "id": note["id"], "said": "superseded",
                         "evidence": ["sql://r2"]}, [sql_read("sql://r2")])
        self.assertEqual(got["note"]["retired"]["why"], "superseded")
        self.assertEqual(len(self.store.all()), 1)
        self.assertEqual(nb.shown([{"type": "tool_call", "name": "plx.notes",
                                    "arguments": {"action": "retire"},
                                    "result": got}])[0]["used"], "retired")
        # a restricted reader's session may not keep a self-checking fact
        got = nb.tool(self.backend, reader("staff:ana")).call(
            {"action": "add", "text": "x holds", "evidence": ["sql://rf"], "check": "sql://rf"},
            [notes_read(), sql_read("sql://rf", flipped)])
        self.assertEqual(got["error"], "refused")
        self.assertIn("full reader", got["message"])

    def test_every_fact_is_rechecked_once_at_1_10_and_60(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                for table in ("note_recheck", "note_state", "note"):
                    self.store._conn.execute(f"DELETE FROM {table}")
                self.store.seed([fact(f"k{i}", query=f"SELECT true AS holds, '{i}' AS found")
                                 for i in range(n)], "seed")
                db = Db(lambda sql: (["holds", "found"], [(True, sql.split("'")[1])]))
                ran = rc.recheck(self.store, self.store.all(), db.executor, by="x")
                self.assertEqual((ran["checked"], len(ran["holds"]), len(set(ran["holds"]))),
                                 (n, n, n))
                self.assertEqual(sorted(db.ran), sorted(set(db.ran)))
                self.assertLessEqual(db.opened, rc.WORKERS)
                found = {x["seed_key"]: x["check_found"] for x in self.store.all()}
                self.assertEqual(found, {f"k{i}": str(i) for i in range(n)})

    def test_a_notebook_of_the_earlier_schema_keeps_every_note_when_opened(self):
        path = Path(self.tmp.name) / "old" / "notebook.sqlite"
        path.parent.mkdir()
        conn = sqlite3.connect(str(path), isolation_level=None)
        old = SimpleNamespace(STORE=declared.STORE, STEPS=declared.STEPS[:3])
        from operating import declared_schema
        declared_schema.apply(conn, old)
        conn.execute("INSERT INTO note (id, at, text, status, source, author, evidence, "
                     "updated_at) VALUES ('nb-1', 'x', 'kept', 'confirmed', 'seed', 'seed', "
                     "?, 'x')", (json.dumps(fact()["evidence"]),))
        conn.close()
        store = nb.NotebookStore(path.parent)
        self.addCleanup(store.close)
        kept = store.get("nb-1")
        self.assertEqual((kept["text"], kept["check_state"], rc.check_of(kept)),
                         ("kept", None, CHECK))


def ar_read(rid="sql://ar1", views=("receivable_documents",), query="SELECT 1"):
    return {"type": "tool_call", "name": "plx.sql", "arguments": {"sql": query},
            "result": {"result": rid, "columns": ["holds", "found"], "views": list(views),
                       "profile": {"rows": 1}, "rows": [{"cite": rid + "#row=0",
                                                         "cells": [True, "x"]}]}}


class Writes(Base):
    """Any person's Ask writes facts: judged against what the notebook holds on the subject
    (no duplicates, never two live facts saying opposite things), carrying the access of the
    evidence they rest on, with who wrote them kept for the owner."""

    def setUp(self):
        super().setUp()
        self.backend.notebook_executor = classes()

    def add(self, who, text, seen, **args):
        return nb.tool(self.backend, who).call({"action": "add", "text": text, **args}, seen)

    def test_a_write_is_judged_against_the_notebook_read_first(self):
        got = self.add(reader("staff:ana"), "Sage is the GL.", [sql_read("sql://r1")],
                       evidence=["sql://r1"])
        self.assertEqual(got["error"], "refused")
        self.assertIn("read the notebook", got["message"])
        for bad in ({"nb-nothere": "agrees"}, {"x": "same"}, ["nb-1"]):
            with self.subTest(bad=bad):
                got = self.add(reader("staff:ana"), "Sage is the GL.",
                               [notes_read(), sql_read("sql://r1")], evidence=["sql://r1"],
                               related=bad)
                self.assertIn(got["error"], ("refused", "not_found"))
        self.assertEqual(self.store.all(), [])

    def test_a_fact_that_agrees_strengthens_the_existing_one_instead_of_a_duplicate(self):
        note = self.seeded()
        got = self.add(reader("staff:ana"), "BC invoices are all pilot.",
                       [notes_read("BC"), sql_read("sql://r1")], evidence=["sql://r1"],
                       related={note["id"]: "agrees"})
        self.assertTrue(got["ok"], got)
        self.assertEqual(len(self.store.all()), 1)
        kept = self.store.get(note["id"])
        self.assertEqual([e["kind"] for e in kept["evidence"]], ["check", "sql"])
        self.assertEqual((kept["checks"][-1]["holds"], kept["checks"][-1]["kind"]),
                         (True, "run"))

    def test_a_contradicting_fact_is_kept_only_when_the_data_supports_it_now(self):
        old = self.seeded()
        tool_seen = [notes_read("BC"), ar_read("sql://new", ("sales_invoices",),
                                               "SELECT true AS holds, '3 real' AS found")]
        args = dict(evidence=["sql://new"], related={old["id"]: "contradicts"})
        # no check: the data cannot decide, refused
        got = self.add(owner(), "BC holds real invoices.", tool_seen, **args)
        self.assertEqual(got["error"], "refused")
        # the old fact's own check still holds: both hold, nothing changes
        self.backend.notebook_executor = Db(holding()).executor
        got = self.add(owner(), "BC holds real invoices.", tool_seen, check="sql://new", **args)
        self.assertEqual(got["error"], "refused")
        self.assertIn("still holds", got["message"])
        self.assertEqual(len(self.store.all()), 1)
        # the old one no longer holds: the new one is kept, the old marked contradicted
        self.backend.notebook_executor = Db(
            lambda sql: holding("3 real") if "3 real" in sql else broken("3 real BC rows")
        ).executor
        got = self.add(owner(), "BC holds real invoices.", tool_seen, check="sql://new", **args)
        self.assertTrue(got["ok"], got)
        live = [n for n in self.store.all()
                if n.get("check_state") != "contradicted" and not n.get("retired_at")]
        self.assertEqual([n["text"] for n in live], ["BC holds real invoices."])
        self.assertEqual(self.store.get(old["id"])["check_state"], "contradicted")
        # an old fact with no check: marked contradicted by the new one, kept
        plain = self.store.add(text="Sage is the only invoicing system.", source="seed",
                               author="seed", markings=[], status="confirmed")
        got = self.add(owner(), "BC invoices since 2027 are real.", tool_seen,
                       check="sql://new", evidence=["sql://new"],
                       related={plain["id"]: "contradicts"})
        self.assertTrue(got["ok"], got)
        kept = self.store.get(plain["id"])
        self.assertEqual(kept["check_state"], "contradicted")
        self.assertIn(got["note"]["id"], kept["check_found"])
        # it has no check of its own: the nightly run keeps it contradicted and retires it
        # after the grace period, kept as history
        later = "2099-01-01T00:00:00Z"
        ran = rc.recheck(self.store, self.store.all(), Db(holding("3 real")).executor,
                         by=rc.NIGHTLY_BY, at=later)
        self.assertIn(plain["id"], ran["retired"])
        self.assertEqual(self.store.get(plain["id"])["text"], plain["text"])

    def test_a_fact_carries_the_marks_of_what_its_evidence_can_read_not_of_its_writer(self):
        """The owner's Ask writes three facts: a BC PO count (unmarked view, no marked column
        named), a customer's late payments (AR rows: finance) and a mail fact (someone's
        mail: full readers only). Staff read the first, finance staff the first two."""
        self.backend.held_markings = Grants({
            "staff:owner": frozenset(fb.SENSITIVE), "staff:fin": frozenset({"finance"})})
        self.backend.feedback_grant = lambda r, h: (
            frozenset(self.backend.held_markings.get(r.key, ())), {x: None for x in h})
        self.backend.notebook_executor = classes(
            rec={"receivable_documents": ["finance", "pii"]},
            marks={"purchase_orders": {"total": ["purchasing_prices"]}})
        count_q = ("SELECT count(*) FILTER (WHERE o.record_class = 'real') = 0 AS holds, "
                   "'x' AS found FROM purchase_orders o WHERE o.source_systems = 'bc'")
        ar_q = "SELECT true AS holds, 'x' AS found FROM receivable_documents WHERE customer_code = 'NIUB01'"
        mail_q = "SELECT true AS holds, 'x' AS found FROM emails WHERE sender LIKE '%threeships%'"
        bc = self.add(owner(), "BC has no real POs yet.", [notes_read("BC"), ar_read(
            "sql://c1", ("purchase_orders",), count_q)], evidence=["sql://c1"])
        late = self.add(owner(), "Customer NIUB01 pays about 40 days late.",
                        [notes_read("NIUB01"), ar_read("sql://ar1", query=ar_q)],
                        evidence=["sql://ar1"])
        mail = self.add(owner(), "Three Ships confirms receipt of every lot by mail.",
                        [notes_read("Three Ships"), ar_read("sql://m1", ("emails",), mail_q)],
                        evidence=["sql://m1"])
        marks = {k: self.store.get(n["note"]["id"])["markings"]
                 for k, n in (("bc", bc), ("late", late), ("mail", mail))}
        self.assertEqual(marks, {"bc": [], "late": ["finance", "pii"],
                                 "mail": [nb.COMMUNICATIONS]})

        def ids(who):
            return {n["id"] for n in nb.tool(self.backend, who).call({"action": "read"})["notes"]}
        self.assertEqual(ids(reader("staff:ana")), {bc["note"]["id"]})
        self.assertEqual(ids(reader("staff:fin", "Fin")), {bc["note"]["id"]})   # no pii
        self.backend.held_markings["staff:fin"] = frozenset({"finance", "pii"})
        self.assertEqual(ids(reader("staff:fin", "Fin")), {bc["note"]["id"], late["note"]["id"]})
        self.assertEqual(ids(owner()), {bc["note"]["id"], late["note"]["id"], mail["note"]["id"]})
        # the class tables cannot be read: the widest marking, never none
        def down(sql):
            raise RuntimeError("down")
        self.backend.notebook_executor = lambda: (down, lambda: None)
        blind = self.add(owner(), "Sage is the GL.", [notes_read("GL"), ar_read(
            "sql://g1", ("gl_postings",), "SELECT true AS holds, 'x' AS found FROM gl_postings")],
            evidence=["sql://g1"])
        self.assertIn(nb.COMMUNICATIONS, self.store.get(blind["note"]["id"])["markings"])

    def test_marks_are_what_a_statement_can_read_whatever_the_rows_hold_today(self):
        from operator_api import notebook_recheck as rc_
        tables = classes(rec={"sales_invoices": ["finance", "pii"]},
                         marks={"purchase_orders": {"total": ["purchasing_prices"]}},
                         private=("records",))()[0]

        def marks(sql):
            got = rc_.evidence_marks(tables, sql)
            return (got["marks"], got["private"])
        # a view some of whose rows are marked: marked, even if today's rows matched are not
        self.assertEqual(marks("SELECT count(*) = 0 AS holds, 'x' AS found FROM sales_invoices "
                               "WHERE source_systems = 'bc'"), (["finance", "pii"], False))
        # named columns only: an unnamed marked column is not read
        self.assertEqual(marks("SELECT count(*) > 0 AS holds, 'total' AS found FROM "
                               "purchase_orders p WHERE p.status = 'open'"), ([], False))
        self.assertEqual(marks("SELECT max(total) > 0 AS holds, 'x' AS found FROM "
                               "purchase_orders"), (["purchasing_prices"], False))
        # a product is not a star
        self.assertEqual(marks("SELECT count(*) * 100 >= count(*) * 99 AS holds, 'x' AS found "
                               "FROM purchase_orders"), ([], False))
        # anything that can read a column it does not name: every column's marks
        for sql in ("SELECT true AS holds, string_agg(row_to_json(p)::text, ',') AS found FROM purchase_orders p",
                    "SELECT true AS holds, max(x::text) AS found FROM (SELECT * FROM purchase_orders) x",
                    "SELECT true AS holds, max(p.status) AS found FROM (SELECT p.* FROM purchase_orders p) q",
                    "SELECT true AS holds, max(p::text) AS found FROM purchase_orders p",
                    "SELECT true AS holds, max(purchase_orders::text) AS found FROM purchase_orders"):
            with self.subTest(sql=sql):
                self.assertEqual(marks(sql), (["purchasing_prices"], False))
        # a view holding rows whose audience is a mailbox: full readers only
        self.assertEqual(marks("SELECT true AS holds, 'x' AS found FROM records WHERE "
                               "source = 'portal.app_purchase_order'")[1], True)
        # an unclassed table or no known view: full readers only
        self.assertTrue(marks("SELECT count(*) = 0 AS holds, 'x' AS found FROM capture_coverage")[1])

    def test_a_rerun_widens_the_marks_before_its_found_is_shown(self):
        note = self.seeded(query="SELECT true AS holds, 'x' AS found FROM purchase_orders")
        self.assertEqual(note["markings"], [])
        # the view's classes now hold finance rows: the re-run widens, then keeps found
        tables = classes(rec={"purchase_orders": ["finance"]})()[0]

        def answer(sql):
            if "class_counts" in sql or "information_schema" in sql:
                return tables(sql)
            return (["holds", "found"], [(True, "a finance figure")])
        ran = rc.recheck(self.store, self.store.all(), lambda: (answer, lambda: None), by="x")
        self.assertEqual(ran["widened"], [note["id"]])
        kept = self.store.get(note["id"])
        self.assertEqual((kept["markings"], kept["check_found"]), (["finance"], "a finance figure"))
        self.assertEqual(nb.tool(self.backend, reader("staff:ana")).call({"action": "read"})["notes"], [])
        # access not decidable: nothing it found is kept
        def broken_tables(sql):
            if "class_counts" in sql:
                raise RuntimeError("down")
            return (["holds", "found"], [(True, "secret")])
        ran = rc.recheck(self.store, self.store.all(), lambda: (broken_tables, lambda: None), by="x")
        self.assertIn(note["id"], ran["unrunnable"])
        self.assertEqual(self.store.get(note["id"])["check_found"], "a finance figure")

    def test_the_owner_sees_who_wrote_each_fact_and_its_history_others_do_not(self):
        got = self.add(reader("staff:ana"), "Portal POs start on 2026-03-28.",
                       [notes_read("Portal"), ar_read("sql://p1", ("purchase_orders",),
                                                      "SELECT min(order_date) FROM purchase_orders")],
                       evidence=["sql://p1"])
        nid = got["note"]["id"]
        self.store.retire(nid, by="staff:owner", by_name="Owner", why="superseded")
        shown = next(n for n in nb.tool(self.backend, owner()).call({"action": "read"})["notes"]
                     if n["id"] == nid)
        self.assertEqual((shown["audit"]["writer_key"], shown["audit"]["versions"][0]["why"]),
                         ("staff:ana", "retired: superseded"))
        # the page's read (GET /api/notebook) fits its model; the Ask's read carries its
        # read_from besides (29c55d0ad5, 12-14), which only the model is told
        from operator_api import models as m
        page = next(n for n in nb.readable(self.backend, owner(), None) if n["id"] == nid)
        self.assertEqual(page["audit"]["writer_key"], "staff:ana")
        m.NotebookNote(**page)
        self.assertIn("read_from", shown)
        self.assertNotIn("read_from", page)
        theirs = nb.tool(self.backend, reader("staff:ben", "Ben")).call({"action": "read"})
        self.assertNotIn("audit", theirs["notes"][0])


if __name__ == "__main__":
    unittest.main()
