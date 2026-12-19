"""Alerts decided by the model, record by record (operating.alert_judge): each change is read
once, each kept record decided once for the people actually involved in it (never everyone
who may see it), a repeat change to a record updates its open alert whatever handle version
it comes back with, an open alert is re-read against the record as it stands and closes when
the model says so, a source the owner turned off is never alerted, a restricted reader is
never offered or written what their door may not read, and the day's money lasts the day.
isolated-fixture (a real Postgres, a stand-in model)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from operating import alert_judge as aj
from operating import org_raci as o

V1, V2 = "@5a1c29f59e06162d-100", "@5a1c29f59e06162d-200"   # two data versions of a handle
ACT = "raci-0000000001"


@dataclass
class Door:
    allowed_classes: frozenset = frozenset({1})
    allowed_col_classes: frozenset = frozenset()
    authorized: bool = True
    deny_reason: str = ""


def matrix(holder_oid: str = "oid-bob") -> o.Matrix:
    cell = lambda text, *k: o.Cell(text, tuple(o.Holder(x, x, "model", "t") for x in k))  # noqa: E731
    row = o.Row(ACT, 2, "Purchasing", "PO", "Chase a late PO", "Stated", "", "",
                {"r": cell("Buyer", holder_oid), "a": cell(""), "c": cell(""), "i": cell("")})
    return o.Matrix(1, "matrix.csv", "2026-12-15", "2026-12-15T12:00:00", "T", [row])


def change(n, *, kind="changed", cls=1, col=0, ai=True, deltas=None, fields=None,
           system="portal", handle=None):
    fields = {"supplier": "Acme", "total": 100} if fields is None else fields
    return aj.Change(object_id=f"PurchaseOrder:{n}", kind=kind, seq=n,
                     handle=handle or f"api://po/{n}{V1}", type="PurchaseOrder", system=system,
                     label=f"PO{n}", record_date="2026-12-01", access_class=cls, col_class=col,
                     ai_ok=ai, fields=fields, fields_open=fields,
                     deltas={"total": ("100", "101")} if deltas is None and kind == "changed"
                     else (deltas or {}), now=dict(fields))


class Model:
    """A stand-in model: the shared pass keeps every line; the deciding pass answers with
    ``decide(item_id, item_text) -> dict | None`` per item (None: not decided)."""

    def __init__(self, decide, cost="0.01"):
        self.decide, self.cost, self.seen = decide, cost, []

    def __call__(self, system, prompt):
        self.seen.append((system, prompt))
        if system in (aj.SHORTLIST_SYSTEM, aj.SHORTLIST_FIRST):
            ids = re.findall(r"^\[([CG]\d+)\]", prompt, re.M)
            return {"result": json.dumps({"keep": [{"id": i, "note": "n"} for i in ids]}),
                    "total_cost_usd": self.cost}
        items = re.split(r"(?m)^(?=\[[CGR]\d+\])", prompt)
        out = []
        for chunk in items:
            m = re.match(r"\[([CGR]\d+)\]", chunk)
            if m:
                d = self.decide(m.group(1), chunk)
                if d is not None:
                    out.append({"id": m.group(1), "sure": True, **d})
        return {"result": json.dumps({"decisions": out}), "total_cost_usd": self.cost}

    def prompts(self):
        return "\n".join(s + "\n" + p for s, p in self.seen)


def aj_et():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


def pid(text, name):
    """The P id an item's text gives ``name`` (people involved) or the directory does."""
    m = re.search(r"(P\d+)\]? " + re.escape(name), text)
    return m.group(1) if m else None


def alert_for(*names, title="t", why="w"):
    def decide(_iid, text):
        ids = [pid(text, n) for n in names]
        return {"decision": "alert", "people": [i for i in ids if i], "title": title,
                "why": why, "evidence": [], "when": "today"}
    return decide


class ChangesAreFactsAndShownOnce(unittest.TestCase):
    def test_a_tiny_move_and_a_huge_move_are_both_shown(self):
        tiny = change(1, deltas={"total": ("1000.00", "1000.01")})
        huge = change(2, deltas={"total": ("1000", "9000")})
        text = "\n".join(ln.short for ln in aj.lines_of(aj.shown([tiny, huge]).seen))
        self.assertIn("1000.00 -> 1000.01", text)
        self.assertIn("1000 -> 9000", text)

    def test_then_and_now_from_the_value_history(self):
        since = "2026-12-08T10:00:00.000000Z"
        rows = [("o1", "total", "100", None, "CAD", "2026-12-01T00:00:00Z", "2026-12-08T11:00:00Z"),
                ("o1", "total", "150", None, "CAD", "2026-12-08T12:00:00Z", None),
                ("o1", "status", "open", None, None, "2026-12-01T00:00:00Z", None)]
        deltas, now = aj.deltas_of(rows, since)
        self.assertEqual(deltas["o1"], {"total": ("100 CAD", "150 CAD")})
        self.assertEqual(now["o1"]["status"], "open")

    def test_a_source_turned_off_and_a_record_never_for_ai_are_counted_never_shown(self):
        mc = change(1, system="mission_control")
        no_ai = change(2, ai=False)
        sh = aj.shown([mc, no_ai, change(3)], frozenset({"mission_control"}))
        self.assertEqual([s.change.seq for s in sh.seen], [3])
        self.assertEqual(sh.off, {"mission_control": 1})
        self.assertEqual(sh.not_for_ai, 1)
        self.assertEqual(aj.sources_off({aj.SOURCES_OFF_ENV: " mission_control, x "}),
                         frozenset({"mission_control", "x"}))

    def test_the_record_key_is_the_same_whatever_version(self):
        self.assertEqual(aj.record_key(f"api://po/1{V1}"), aj.record_key(f"api://po/1{V2}"))


def people(*names):
    out = {}
    for i, n in enumerate(names, 1):
        p = aj.Person(f"{n.lower()}@ours.example", f"oid-{n.lower()}", n, pid=f"P{i}")
        out[p.email] = p
    return out


def item(open_=None, cands=("ann@ours.example",)):
    c = change(1)
    seen = aj.shown([c]).seen
    ln = aj.lines_of(seen)[0]
    return aj.Item(ln.id, aj.record_key(c.handle), "[C1] text", seen, open_,
                   {e: ["named"] for e in cands}, ln)


class TheReplyIsTrustedOnlyForWhatItWasGiven(unittest.TestCase):
    def setUp(self):
        self.people = people("Ann", "Bob", "Cy")
        self.holders = {ACT: {"bob@ours.example"}}
        self.m = matrix()

    def parse(self, decisions, items):
        return aj.parse(json.dumps({"decisions": decisions}), items, self.people, self.holders,
                        self.m)

    def test_people_are_only_those_involved_or_holding_the_named_activity(self):
        it = item()
        got = self.parse([{"id": "C1", "decision": "alert", "why": "w",
                           "people": ["P1", "P2", "P3", "P9"], "activity": ACT}], [it])
        # Ann is involved, Bob holds a role in the activity; Cy is neither; P9 is nobody
        self.assertEqual(got.decisions[0].people, ["ann@ours.example", "bob@ours.example"])
        self.assertEqual(got.people_refused, 2)
        got = self.parse([{"id": "C1", "decision": "alert", "why": "w", "people": ["P2"]}],
                         [it])   # no activity named: Bob is not involved
        self.assertEqual((got.decisions, got.refused), ([], 1))

    def test_unknown_ids_twice_decided_and_impossible_decisions_are_refused(self):
        it, with_open = item(), item(open_=aj.Open("k", [{"concerns": "ann@ours.example"}]))
        with_open.id = "C2"
        got = self.parse([
            {"id": "C7", "decision": "none"},                          # not given
            {"id": "C1", "decision": "keep"},                          # nothing open to keep
            {"id": "C1", "decision": "maybe"},                         # not a decision
            {"id": "C2", "decision": "none"},                          # an open one: decide it
            {"id": "C2", "decision": "close"},                         # a close needs a reason
            {"id": "C1", "decision": "none"},
            {"id": "C1", "decision": "alert", "why": "w", "people": ["P1"]},   # second
            {"id": "C2", "decision": "close", "why": "paid"}], [it, with_open])
        self.assertEqual([(d.item.id, d.decision) for d in got.decisions],
                         [("C1", "none"), ("C2", "close")])
        self.assertEqual(got.refused, 6)
        # an alert the per-person design raised is decided anew, never kept as it is
        legacy = item(open_=aj.Open("k", [{"concerns": "ann@ours.example", "topic": ""}]))
        got = self.parse([{"id": "C1", "decision": "keep"}], [legacy])
        self.assertEqual((got.decisions, got.refused), ([], 1))
        mine = item(open_=aj.Open("k", [{"concerns": "ann@ours.example", "topic": "k"}]))
        self.assertEqual([d.decision for d in self.parse([{"id": "C1", "decision": "keep",
                                                           "why": "still late"}],
                                                         [mine]).decisions], ["keep"])
        # a keep must say what still shows it holds
        self.assertEqual(self.parse([{"id": "C1", "decision": "keep"}], [mine]).refused, 1)
        with self.assertRaises(ValueError):
            aj.parse("not json", [it], self.people, self.holders, self.m)

    def test_a_restricted_reader_is_never_offered(self):
        inv = mock.Mock(not_offered=0, role_holders={"bob@ours.example"})
        it = aj.Item("C1", "k", "", aj.shown([change(1, cls=2)]).seen)
        doors = {"ann@ours.example": Door(), "bob@ours.example": Door(frozenset({1, 2}))}
        aj.finish(it, "[C1] x", {"ann@ours.example": ["named"], "bob@ours.example": ["named"]},
                  self.people, lambda e, a, c: aj.may_read(doors[e], a, c), inv)
        self.assertEqual(list(it.candidates), ["bob@ours.example"])
        self.assertEqual(inv.not_offered, 1)
        self.assertNotIn("Ann", it.text)
        self.assertEqual(it.barred, set())
        # a role holder who may not read it is said, and refused if named
        doors["bob@ours.example"] = Door()
        it2 = aj.Item("C1", "k", "", aj.shown([change(1, cls=2)]).seen)
        aj.finish(it2, "[C1] x", {}, self.people,
                  lambda e, a, c: aj.may_read(doors.get(e, Door()), a, c), inv)
        self.assertEqual(it2.barred, {"bob@ours.example"})
        self.assertIn("may not read this record (never name them): P2 Bob", it2.text)
        got = self.parse([{"id": "C1", "decision": "alert", "why": "w", "people": ["P2"],
                           "activity": ACT}], [it2])
        self.assertEqual((got.decisions, got.refused, got.people_refused), ([], 1, 1))
        marked = aj.Item("C1", "k", "", aj.shown([change(1, col=7)]).seen)
        self.assertEqual(marked.access(), ({1}, {7}))
        self.assertFalse(aj.may_read(Door(), *marked.access()))
        self.assertTrue(aj.may_read(Door(allowed_col_classes=frozenset({7})), *marked.access()))
        self.assertFalse(aj.may_read(Door(authorized=False), {1}, set()))
        self.assertFalse(aj.may_read(Door(allowed_classes=None), {1}, set()))


class SpendLastsTheDay(unittest.TestCase):
    def test_a_run_may_spend_its_share_of_what_is_left(self):
        # 2 AM ET: 22 hours left at 15 minutes = 88 runs; $30 left
        at = datetime(2026, 12, 16, 7, 0, tzinfo=timezone.utc)
        share, runs = aj.share_of(Decimal("30"), Decimal("0"), at, 15)
        self.assertEqual(runs, 88)
        self.assertEqual(share, Decimal("30") / 88)
        share, runs = aj.share_of(Decimal("30"), Decimal("31"), at, 15)
        self.assertEqual(share, 0)
        b = aj.Budget(Decimal("5"), Decimal("30"), share=Decimal("0.5"), runs_left=10)
        b.check()                       # nothing spent: the first call always goes
        b.run_spent = Decimal("0.5")
        with self.assertRaises(aj.CeilingReached):
            b.check()
        self.assertIn("share", b.stopped)

    def test_the_unit_and_the_default_cadence_agree(self):
        timer = (Path(__file__).resolve().parents[2] / "deploy/systemd/plx-alert-judge.timer"
                 ).read_text()
        self.assertIn(f"OnCalendar=*:7/{aj.DEFAULT_RUN_MINUTES}", timer)
        unit = (Path(__file__).resolve().parents[2] / "deploy/systemd/plx-alert-judge.service"
                ).read_text()
        self.assertIn(f"{aj.SOURCES_OFF_ENV}=mission_control", unit)


class AFailedCallSaysWhy(unittest.TestCase):
    """12-17/18: three runs failed as "ModelFailed: success" (an error reply's subtype); the
    CLI's own error line was dropped and the judge backed off 21 h with no reason anyone could
    read. The failure now carries the CLI's error line; a good reply still answers."""

    def _call(self, reply):
        import subprocess
        from operating import chat_ask_model as cam

        def runner(argv, **kw):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(reply), stderr="")
        with mock.patch.object(cam, "credential_path_safe", return_value=True):
            return aj.claude_call("haiku", run=runner)("system", "prompt")

    def test_an_error_reply_names_the_cli_error(self):
        with self.assertRaises(aj.ModelFailed) as got:
            self._call({"type": "result", "subtype": "success", "is_error": True,
                        "result": "Claude AI usage limit reached|1766073600"})
        self.assertEqual(str(got.exception), "success: Claude AI usage limit reached|1766073600")
        with self.assertRaises(aj.ModelFailed) as got:
            self._call({"type": "result", "subtype": "error_max_turns", "is_error": False})
        self.assertEqual(str(got.exception), "error_max_turns: no result text")
        with self.assertRaises(aj.ModelFailed) as got:
            self._call([])
        self.assertIn("no JSON object", str(got.exception))
        self.assertEqual(self._call({"subtype": "success", "is_error": False,
                                     "result": "{}"})["result"], "{}")


class OnPostgres(unittest.TestCase):
    """The run end to end on a throwaway database."""

    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_testdb
        from operating.pg import alerts as pg_alerts, change_feed
        import psycopg
        name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, name)
        cls.conn = psycopg.connect(cls.dsn, autocommit=True)
        cls.addClassCleanup(cls.conn.close)
        c = cls.conn
        c.execute("CREATE SCHEMA ontology")
        c.execute(change_feed.DDL)
        c.execute("CREATE TABLE ontology.object_values (object_id text, property text, "
                  "value text, unit text, currency text, recorded_at text, superseded_at text)")
        c.execute("CREATE TABLE ontology.people_excluded_objects (object_id text)")
        c.execute("CREATE SCHEMA biz")
        for stmt in pg_alerts._ddl("biz"):
            c.execute(stmt)
        c.execute("CREATE TABLE biz.records (rid bigint, record_id text, type text, system "
                  "text, source text, handle text, label text, record_date text, first_seen "
                  "text, changed_at text, access_class integer, col_class integer, ai_ok "
                  "boolean, link_ok boolean, fields jsonb, ver bigint, biz boolean, "
                  "fields_open jsonb)")
        c.execute("CREATE TABLE biz.staff (name text, email text, person_id text, active "
                  "boolean, title text, department text, manager_email text)")
        # the business views a record is read into (``record_business``): lineage, links,
        # the door's classes and three views (a master one among them)
        c.execute("CREATE TABLE biz.lineage (view text, handle text, object_ids text[])")
        c.execute("CREATE TABLE biz.record_links (from_id text, link_type text, to_id text, "
                  "tier text)")
        c.execute("CREATE TABLE biz.access_classes (id integer, audience_keys text[], "
                  "rec_marks text[], doc_marks text[], blocked boolean)")
        c.execute("CREATE TABLE biz.col_classes (id integer, marks jsonb, needs jsonb)")
        common = ("handle text, access_class integer, col_class integer, ai_ok boolean, "
                  "record_class text")
        c.execute(f"CREATE TABLE biz.purchase_orders ({common}, po_number text, status text, "
                  "total numeric, lines_total numeric, days_late integer, supplier_handle text)")
        c.execute(f"CREATE TABLE biz.purchase_order_lines ({common}, po_number text, "
                  "line_total numeric, po_handle text, product_handle text, "
                  "supplier_handle text)")
        c.execute(f"CREATE TABLE biz.products ({common}, name text, on_hand numeric)")
        c.execute("CREATE TABLE biz.emails (handle text, records text[], thread text, "
                  "mailbox text, sender text, to_addresses text[], cc_addresses text[], "
                  "excluded boolean, ai_ok boolean)")
        sql = (Path(__file__).resolve().parents[1] / "pg/migrations/0111_record_keys.sql")
        c.execute(sql.read_text())
        c.execute("INSERT INTO biz.staff VALUES ('Ann', 'ann@ours.example', 'OID-ANN', true, "
                  "'Buyer', 'Purchasing', NULL), ('Bob', 'bob@ours.example', 'OID-BOB', true, "
                  "'', '', NULL), ('Cy', 'cy@ours.example', 'OID-CY', true, '', '', NULL), "
                  "('Dee', 'dee@ours.example', 'OID-DEE', true, '', '', 'ann@ours.example')")

    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.env = {aj.PEOPLE_ENV: "all", aj.MODEL_ENV: "haiku", aj.STRONG_ENV: "off",
                    aj.SOURCES_OFF_ENV: "mission_control", aj.DAY_USD_ENV: "1000"}
        self.doors = {e: Door() for e in ("ann@ours.example", "bob@ours.example",
                                          "cy@ours.example", "dee@ours.example")}
        self.patch = mock.patch.object(aj.org_raci, "read",
                                       lambda conn: (matrix("oid-bob"), ""))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def tearDown(self):
        for t in ("biz.alerts", "biz.records", "biz.emails", "ontology.object_values",
                  "ontology.change_feed", "ontology.change_cycles", "ontology.change_cursors",
                  "biz.alert_runs", "biz.lineage", "biz.record_links", "biz.access_classes",
                  "biz.col_classes", "biz.purchase_orders", "biz.purchase_order_lines",
                  "biz.products"):
            self.conn.execute(f"DELETE FROM {t}")

    def record(self, n, *, version=V1, cls=1, fields=None, system="portal", ai=True):
        self.conn.execute("DELETE FROM biz.records WHERE record_id = %s",
                          (f"PurchaseOrder:{n}",))
        f = json.dumps(fields or {"total": 1, "buyer": "ann@ours.example"})
        self.conn.execute(
            "INSERT INTO biz.records VALUES (%s, %s, 'PurchaseOrder', %s, 'api', %s, %s, "
            "'2026-12-01', '', '', %s, 0, %s, true, %s, 1, true, %s)",
            (n, f"PurchaseOrder:{n}", system, f"api://po/{n}{version}", f"PO{n}", cls, ai, f, f))

    def change(self, ids, value, kind="c"):
        from operating.pg import change_feed
        t = aj._iso(datetime.now(timezone.utc))
        for n in ids:
            self.conn.execute("UPDATE ontology.object_values SET superseded_at = %s WHERE "
                              "object_id = %s AND superseded_at IS NULL",
                              (t, f"PurchaseOrder:{n}"))
            self.conn.execute("INSERT INTO ontology.object_values VALUES (%s, 'total', %s, "
                              "NULL, NULL, %s, NULL)", (f"PurchaseOrder:{n}", value, t))
        with self.conn.transaction(), self.conn.cursor() as cur:
            cyc = change_feed._cycle(cur, "delta:t", "delta", None)
            for n in ids:
                self.conn.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, "
                                  "object_type, kind) VALUES (%s, %s, 'PurchaseOrder', %s)",
                                  (cyc, f"PurchaseOrder:{n}", kind))
            self.conn.execute("UPDATE ontology.change_cycles SET first_seq = (SELECT min(seq) "
                              "FROM ontology.change_feed WHERE cycle_id = %s), last_seq = "
                              "(SELECT max(seq) FROM ontology.change_feed WHERE cycle_id = %s) "
                              "WHERE cycle_id = %s", (cyc, cyc, cyc))
        import time
        time.sleep(0.01)

    def judge_run(self, model, **kw):
        return aj.run(self.conn, self.state, self.env, call=model,
                      door_of=lambda p: self.doors[p.email], **kw)

    def rows(self, state="open"):
        return self.conn.execute(
            "SELECT handle, topic, concerns, state FROM biz.alerts WHERE rule = 'model_alert' "
            "AND state = %s ORDER BY concerns", (state,)).fetchall()

    def start(self):
        idle = Model(lambda i, t: None)
        got = self.judge_run(idle)
        self.assertIn("first run", got["started"])
        self.assertEqual(idle.seen, [])

    def test_one_decision_per_record_for_the_people_involved_updated_not_duplicated(self):
        self.record(1)
        self.start()
        # Ann is named on the record; Bob holds the activity; Cy is on a mail thread naming it
        # at an older version; Dee may read it but is not involved
        self.conn.execute("INSERT INTO biz.emails VALUES ('m1', %s, 't1', 'oid-x', "
                          "'cy@ours.example', '{}', '{}', false, true)",
                          ([f"api://po/1@5a1c29f59e06162d-7"],))
        self.change([1], "2")
        m = Model(alert_for("Ann", title="Late", why="PO1 total moved"))
        got = self.judge_run(m)
        self.assertEqual(got["status"], "ok", got)
        prompt = m.seen[-1][1]
        self.assertRegex(prompt, r"P\d+ Ann: named by PurchaseOrder \"PO1\" as its buyer")
        self.assertRegex(prompt, r"P\d+ Cy: on a mail thread about it: sent a message on it")
        self.assertNotRegex(prompt, r"P\d+ Dee:")
        self.assertIn("[raci-0000000001]", m.seen[-1][0])     # the activities, in the prefix
        self.assertRegex(m.seen[-1][0], r"\[P\d+\] Dee, reports to P1")   # the org chart
        key = aj.record_key(f"api://po/1{V1}")
        self.assertEqual(self.rows(), [(f"api://po/1{V1}", key, "ann@ours.example", "open")])
        first = self.conn.execute("SELECT first_seen FROM biz.alerts").fetchone()[0]
        # the record is reloaded (a new handle version) and changes again: the same alert is
        # renewed, never a second one
        self.record(1, version=V2)
        self.change([1], "3")
        m2 = Model(alert_for("Ann", why="moved again"))
        self.judge_run(m2)
        self.assertIn("An alert on this record is open since", m2.seen[-1][1])
        self.assertIn("PO1 total moved", m2.seen[-1][1])
        self.assertEqual(self.rows(), [(f"api://po/1{V2}", key, "ann@ours.example", "open")])
        row = self.conn.execute("SELECT first_seen, why FROM biz.alerts").fetchone()
        self.assertEqual(row, (first, "t: moved again"))
        # it now concerns Bob (by the activity), not Ann: Ann's is closed as superseded
        self.change([1], "4")

        def to_bob(_i, text):
            return {"decision": "alert", "people": [pid(m3.seen[-1][0], "Bob")], "why": "chase",
                    "activity": ACT}
        m3 = Model(to_bob)
        self.judge_run(m3)
        self.assertEqual(self.rows(), [(f"api://po/1{V2}", key, "bob@ours.example", "open")])
        closed = self.conn.execute("SELECT why FROM biz.alerts WHERE state = 'resolved'"
                                   ).fetchone()[0]
        self.assertIn("superseded by the judgement of", closed)
        self.assertIn("which concerns Bob", closed)
        # the one named read: Bob only
        self.assertEqual([r["concerns"] for r in aj.mine(self.conn, Door(), ["bob@ours.example"])],
                         ["bob@ours.example"])
        self.assertEqual(aj.mine(self.conn, Door(), ["ann@ours.example"]), [])
        self.assertEqual(aj.mine(self.conn, Door(authorized=False), ["bob@ours.example"]), [])
        # and the model closes it when a change shows it is dealt with
        self.change([1], "5")
        self.judge_run(Model(lambda i, t: {"decision": "close", "why": "received"}))
        self.assertEqual(self.rows(), [])

    def row(self, view, handle, oids, *, cls=1, col=0, **cols):
        """A business view row and its lineage."""
        names = ["handle", "access_class", "col_class", "ai_ok", *cols]
        self.conn.execute(f"INSERT INTO biz.{view} ({', '.join(names)}) VALUES "
                          f"({', '.join(['%s'] * len(names))})",
                          (handle, cls, col, True, *cols.values()))
        self.conn.execute("INSERT INTO biz.lineage VALUES (%s, %s, %s)", (view, handle, oids))

    def classes(self):
        """The door's classes: access 1 (everyone), 2 (Bob only), 9 (a column's need nobody
        holds); column classes 0 (open), 6 (purchasing prices alone), 7 (a price and a
        need), 8 (unreadable marks)."""
        need = {"blocked": False, "audience_keys": ["mail:box"], "rec_marks": ["[]"],
                "doc_marks": []}
        for cid, aks in ((1, []), (2, ["k:bob"]), (9, ["mail:box"])):
            self.conn.execute("INSERT INTO biz.access_classes VALUES (%s, %s, '{\"[]\"}', "
                              "'{}', false)", (cid, aks))
        for cid, marks, needs in ((0, {}, {}), (6, {"x": '["purchasing_prices"]'}, {}),
                                  (7, {"lines_total": '["purchasing_prices"]'},
                                   {"days_late": need}),
                                  (8, {"total": "not a marking set"}, {})):
            self.conn.execute("INSERT INTO biz.col_classes VALUES (%s, %s, %s)",
                              (cid, json.dumps(marks), json.dumps(needs)))

    def test_the_judge_reads_what_the_business_views_say_never_wider_than_the_record(self):
        """The 12-17 misreadings: a PO header whose source total is 0 while its value is in
        its lines. The model reads the business rows (its own, what it names, its lines), not
        the source's other fields; a row or a column fewer people may read than the record is
        never shown, and what is shown is required of whoever gets the alert."""
        self.classes()
        for e in self.doors:
            self.doors[e] = Door(frozenset({1}), frozenset({0, 6}))
        self.doors["bob@ours.example"] = Door(frozenset({1, 2}), frozenset({0, 6}))
        self.record(1, fields={"total": 0, "buyer": "ann@ours.example", "fm_code_x": "Q7"})
        self.row("purchase_orders", "po-1", ["PurchaseOrder:1"], col=7, po_number="PO1",
                 status="closed", total=0, lines_total=8332.8, days_late=4)
        self.row("purchase_order_lines", "line-1", ["PurchaseOrderLine:1"], po_number="PO1",
                 line_total=8332.8, po_handle="po-1", product_handle="prod-1")
        self.row("purchase_order_lines", "line-2", ["PurchaseOrderLine:2"], cls=2,
                 po_number="PO1", line_total=555.5, po_handle="po-1")   # Bob alone
        self.row("products", "prod-1", ["Product:1"], name="Bottle", on_hand=40)
        self.row("purchase_order_lines", "line-9", ["PurchaseOrderLine:9"], po_number="PO9",
                 line_total=777.7, po_handle="po-9", product_handle="prod-1")
        self.row("purchase_orders", "po-8", ["PurchaseOrder:1"], col=8, po_number="PO1b",
                 total=4)
        self.conn.execute("INSERT INTO biz.record_links VALUES ('PurchaseOrder:1', "
                          "'PurchaseOrder.for_item', 'Product:1', 'verified'), "
                          "('PurchaseOrder:1', 'PurchaseOrder.maybe', 'Product:2', 'lead')")
        self.row("products", "prod-2", ["Product:2"], name="Guessed", on_hand=1)
        self.start()
        self.change([1], "2")
        m = Model(alert_for("Ann", title="t", why="w"))
        got = self.judge_run(m)
        prompt = m.seen[-1][1]
        # its own row, its line (a part of it) and the product it names, by id
        self.assertRegex(prompt, r"\[B\d+\] purchase_orders: po_number=PO1; status=closed; "
                                 r"total=0; lines_total=8332.8")
        self.assertRegex(prompt, r"\[B\d+\] purchase_order_lines: po_number=PO1; "
                                 r"line_total=8332.8; po_handle=B\d+; product_handle=B\d+")
        self.assertIn("products: name=Bottle; on_hand=40", prompt)
        self.assertRegex(prompt, r"Its business records: B\d+(, B\d+)* \(its own row\); B\d+ "
                                 r"\(the row of a record it names: PurchaseOrder.for_item\); "
                                 r"B\d+ \(part of B\d+, by its po_handle\)")
        # the source's other fields are not what it is read from; the change itself is
        self.assertNotIn("fm_code_x", prompt)
        self.assertIn("total: ", prompt)
        # never shown: a lead's row, a master's other transactions, a row Bob alone reads,
        # a column whose need nobody's door meets, a column whose class cannot be read
        for hidden in ("Guessed", "777.7", "555.5", "days_late", "total=4"):
            self.assertNotIn(hidden, prompt)
        self.assertIn("purchase_orders: po_number=PO1b", prompt)
        self.assertEqual(got["business"], {"rows": 5, "rows_fewer_may_read": 1,
                                           "columns_withheld": 2})
        # what the alert rests on is required of its readers: the price column's class
        needs, cols = self.conn.execute("SELECT needs, col_needs FROM biz.alerts").fetchone()
        self.assertEqual((sorted(needs), sorted(cols)), ([1], [6]))
        # a reader of the record who may not read the price never sees it, nor is narrowed
        self.tearDown()
        self.state = Path(tempfile.mkdtemp())
        self.classes()
        self.doors["dee@ours.example"] = Door(frozenset({1}), frozenset({0}))
        self.record(1, fields={"total": 0, "buyer": "ann@ours.example",
                               "checker": "dee@ours.example"})
        self.row("purchase_orders", "po-1", ["PurchaseOrder:1"], col=7, po_number="PO1",
                 status="closed", total=0, lines_total=8332.8)
        self.start()
        self.change([1], "2")
        m = Model(alert_for("Ann", "Dee"))
        got = self.judge_run(m)
        self.assertNotIn("8332.8", m.seen[-1][1])
        self.assertEqual(sorted(r[2] for r in self.rows()), ["ann@ours.example",
                                                             "dee@ours.example"])

    def test_one_event_over_several_records_is_one_alert(self):
        """Lines of one order changed in one round: the model raises it once, naming the
        others in "also"; their open alerts close into it, their own decisions are dropped."""
        self.classes()
        for n in (1, 2):
            self.record(n)
            self.row("purchase_order_lines", f"line-{n}", [f"PurchaseOrder:{n}"],
                     po_number="PO9", line_total=n)
            self.conn.execute("INSERT INTO biz.record_links VALUES (%s, 'X.line_of', "
                              "'PurchaseOrder:9', 'verified')", (f"PurchaseOrder:{n}",))
        self.row("purchase_orders", "po-9", ["PurchaseOrder:9"], po_number="PO9")
        self.start()
        self.change([2], "5")
        self.judge_run(Model(alert_for("Ann", title="old")))     # record 2 has its alert
        self.change([1], "7")
        self.change([2], "8")
        seen = {}

        def decide(iid, text):
            seen[iid] = text
            if iid == "C1":
                return {"decision": "alert", "people": [pid(text, "Ann")], "why": "one round",
                        "also": ["C2"]}
            return {"decision": "close", "why": "nothing"}
        got = self.judge_run(Model(decide))
        po1 = seen["C1"]
        self.assertIn("\"PO1\"", po1.split("\n")[0])
        self.assertRegex(po1, r"\[A1\] for Ann.*old")          # the related open alert
        self.assertEqual(got["records"]["folded"], 1)
        key1, key2 = (aj.record_key(f"api://po/{n}{V1}") for n in (1, 2))
        self.assertEqual([(r[1], r[2]) for r in self.rows()], [(key1, "ann@ours.example")])
        why = self.conn.execute("SELECT why FROM biz.alerts WHERE topic = %s", (key2,)
                                ).fetchone()[0]
        self.assertIn(f"the same event as the alert on {key1}", why)

    def test_an_open_alert_is_reread_when_what_it_rests_on_changes(self):
        """A "needs release" alert on a receipt stays open after its lot is released: the
        lot's record is in the business row the alert rests on, so its change re-reads the
        alert at once (not a day later), and the model closes it."""
        self.classes()
        self.record(1)
        self.record(5)
        self.record(7)
        self.row("purchase_orders", "po-1", ["PurchaseOrder:1", "PurchaseOrder:5"],
                 po_number="PO1", status="open")
        self.start()
        self.change([1], "2")
        self.judge_run(Model(alert_for("Ann")))
        reread = []

        def decide(iid, text):
            if iid.startswith("R"):
                reread.append(text)
                return {"decision": "close", "why": "released"}
            return {"decision": "none"}
        self.change([7], "3")                                   # not what it rests on
        self.judge_run(Model(decide))
        self.assertEqual((reread, len(self.rows())), ([], 1))
        self.change([5], "4")                                   # in the row it rests on
        small, strong = Model(decide), Model(decide)
        got = self.judge_run(small, strong=strong)
        self.assertEqual(len(reread), 1)
        # an open alert is re-read by the strong model alone
        self.assertTrue(any("[R1]" in p for _s, p in strong.seen))
        self.assertFalse(any("[R1]" in p for _s, p in small.seen))
        self.assertEqual(got["touched_alerts"], 1)
        self.assertEqual(got["review"]["written"], {"closed": 1})
        self.assertEqual(self.rows(), [])

    def test_mail_naming_an_excluded_person_or_not_for_ai_never_makes_anyone_involved(self):
        self.record(1, fields={"total": 1})            # names nobody
        self.start()
        h = [f"api://po/1{V2}"]
        # t1: the message naming the record is clean, another on its thread names an
        # excluded person; t2: the message naming it is excluded; t3: unmarked (NULL)
        for row in (("a", h, "t1", "cy@ours.example", False, True),
                    ("b", [], "t1", "dee@ours.example", True, True),
                    ("c", h, "t2", "dee@ours.example", True, True),
                    ("d", h, "t3", "bob@ours.example", None, True),
                    ("e", h, "t3", "ann@ours.example", False, None)):
            self.conn.execute("INSERT INTO biz.emails VALUES (%s, %s, %s, 'oid-x', %s, '{}', "
                              "'{}', %s, %s)", row)
        self.change([1], "2")

        def decide(_i, text):
            return {"decision": "alert", "people": [p for p in (
                pid(m.seen[-1][0], n) for n in ("Cy", "Dee", "Bob", "Ann")) if p],
                "why": "w", "evidence": ["Dee", "Cy"]}
        m = Model(decide)
        got = self.judge_run(m)
        item_text = m.seen[-1][1]
        self.assertIn("People involved: none found", item_text)
        for name in ("Cy", "Dee", "Bob", "Ann"):
            self.assertNotRegex(item_text, rf"P\d+ {name}:")
        self.assertEqual(got["threads_barred"], 1)       # t1; t2 and t3 were never matched
        self.assertEqual(self.rows(), [])                 # nobody involved: nothing written
        self.assertEqual(got["records"]["refused"], 1)

    def test_a_chosen_person_whose_door_may_not_read_it_is_never_written(self):
        self.record(1, cls=2)
        self.start()
        self.change([1], "2")
        self.doors["ann@ours.example"] = Door(frozenset({1}))     # not class 2
        self.doors["bob@ours.example"] = Door(frozenset({1, 2}))
        m = Model(lambda i, t: {"decision": "alert", "people": [pid(m.seen[-1][0], "Ann"),
                                                                 pid(m.seen[-1][0], "Bob")],
                                "why": "w", "activity": ACT})
        got = self.judge_run(m)
        # Ann is named on it but may not read it: never offered as involved, refused when named
        self.assertNotRegex(m.seen[-1][1], r"P\d+ Ann:")
        self.assertEqual(got["not_offered"], 1)
        self.assertEqual([r[2] for r in self.rows()], ["bob@ours.example"])
        self.assertEqual(got["records"]["people_refused"], 1)

    def test_each_change_is_read_once_n_1_10_60_one_decision_each(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.tearDown()
                self.state = Path(tempfile.mkdtemp())
                ids = list(range(100, 100 + n))
                self.classes()
                for i in ids:
                    self.record(i, fields={"total": i, "buyer": "ann@ours.example"})
                    self.row("purchase_orders", f"po-{i}", [f"PurchaseOrder:{i}"],
                             po_number=f"PO-{i}", status="open")
                self.start()
                for i in ids:   # each moves differently: no group
                    self.change([i], str(i * 7))
                env = dict(self.env)
                self.env[aj.PAGE_CHARS_ENV] = "2000"        # many pages
                m = Model(alert_for("Ann"))
                got = self.judge_run(m)
                self.env = env
                self.assertEqual(got["records"]["decided"], {"alert": n}, got)
                self.assertEqual(len(self.rows()), n)
                self.assertEqual(len({r[1] for r in self.rows()}), n)
                # every record's business row reached the model, once, with how rows like it
                # read (all n open POs)
                decide = "".join(p for s_, p in m.seen if s_ not in (aj.SHORTLIST_SYSTEM,
                                                                   aj.SHORTLIST_FIRST))
                for i in ids:
                    self.assertEqual(decide.count(f"po_number=PO-{i};"), 1)
                if n > 1:
                    self.assertIn(f"every one of the {n} rows of its view with status=open",
                                  decide)
                again = Model(alert_for("Ann"))
                self.judge_run(again)
                self.assertEqual(again.seen, [])            # nothing new: no call at all

    def test_open_alerts_are_reread_against_the_record_as_it_stands(self):
        self.record(1)
        self.start()
        self.change([1], "2")
        self.judge_run(Model(alert_for("Ann")))
        self.conn.execute("UPDATE biz.alerts SET last_seen = now() - interval '2 days'")
        self.record(1, version=V2, fields={"total": 1, "buyer": "ann@ours.example",
                                           "status": "Received"})
        seen = []

        def decide(iid, text):
            seen.append(text)
            return {"decision": "close", "why": "it was received"}
        got = self.judge_run(Model(decide))
        self.assertIn("The record as it stands now", seen[0])
        self.assertIn("status=Received", seen[0])
        self.assertEqual(got["review"]["written"], {"closed": 1})
        self.assertEqual(self.rows(), [])

    def test_the_cleanup_rereads_every_per_person_row_as_one_record(self):
        """The 12-15 rows: one record raised for four people at two handle versions (topic
        ''), one on a record that is gone, one from Mission Control."""
        self.record(1)
        self.record(9, system="mission_control")
        legacy = [(f"api://po/1{V1}", "ann@ours.example", "2026-12-10"),
                  (f"api://po/1{V2}", "bob@ours.example", "2026-12-11"),
                  (f"api://po/1{V1}", "cy@ours.example", "2026-12-12"),
                  (f"api://po/1{V2}", "dee@ours.example", "2026-12-12"),
                  (f"api://gone/5{V1}", "ann@ours.example", "2026-12-09"),
                  (f"api://po/9{V1}", "bob@ours.example", "2026-12-09")]
        for h, who, at in legacy:
            self.conn.execute(
                "INSERT INTO biz.alerts (rule, kind, record_table, handle, topic, concerns, "
                "private, why, since, first_seen, last_seen, state, access_class, needs, ai_ok) "
                "VALUES ('model_alert', 'model_alert', 'records', %s, '', %s, true, %s, %s, "
                "%s, %s, 'open', 1, '{1}', true)", (h, who, f"old {who}", at, at, at))
        seen = []

        def decide(iid, text):
            seen.append(text)
            if "no longer in the business records" in text:
                return {"decision": "close", "why": "nothing left to act on"}
            return {"decision": "alert", "people": [pid(text, "Ann")], "why": "still late"}
        read_only = aj.review(self.conn, self.state, self.env, everything=True, write=False,
                              call=Model(decide), door_of=lambda p: self.doors[p.email])
        self.assertEqual(len(self.rows()), 6)                # nothing written
        self.assertEqual(len(read_only["decisions"]), 3)
        seen.clear()
        got = aj.review(self.conn, self.state, self.env, everything=True, write=True,
                        call=Model(decide), door_of=lambda p: self.doors[p.email])
        self.assertEqual(len(seen), 2)                       # one item per record, MC not asked
        po1 = next(t for t in seen if "PO1" in t)
        self.assertIn("raised separately for each of 4 people by the earlier per-person", po1)
        self.assertNotIn("Dee", po1)          # the old audience is not offered as involved
        for who in ("old ann", "old bob", "old cy", "old dee"):
            self.assertIn(who, po1)
        self.assertEqual(got["sources_off"], {"mission_control": 1})
        self.assertEqual(got["gone"], 1)
        key = aj.record_key(f"api://po/1{V1}")
        self.assertEqual(self.rows(), [(f"api://po/1{V1}", key, "ann@ours.example", "open")])
        first = self.conn.execute("SELECT first_seen::date::text FROM biz.alerts WHERE state = "
                                  "'open'").fetchone()[0]
        self.assertEqual(first, "2026-12-10")                # Ann's own earliest is kept
        whys = [r[0] for r in self.conn.execute("SELECT why FROM biz.alerts WHERE state = "
                                                 "'resolved' ORDER BY why").fetchall()]
        self.assertEqual(len(whys), 6)
        self.assertTrue(any("not alerted" in w for w in whys))
        self.assertTrue(any("nothing left to act on" in w for w in whys))
        # Ann's own old row too: her one row now is keyed by the record
        self.assertEqual(sum("superseded" in w for w in whys), 4)

    def test_the_timer_leaves_per_person_alerts_for_the_cleanup(self):
        self.record(1)
        self.start()
        self.conn.execute(
            "INSERT INTO biz.alerts (rule, kind, record_table, handle, topic, concerns, private, "
            "why, since, first_seen, last_seen, state, access_class, needs, ai_ok) VALUES "
            "('model_alert', 'model_alert', 'records', %s, '', 'ann@ours.example', true, 'old', "
            "'2026-12-01', '2026-12-01', '2026-12-01', 'open', 1, '{1}', true)",
            (f"api://po/1{V1}",))
        m = Model(lambda i, t: {"decision": "close", "why": "x"})
        got = self.judge_run(m)
        self.assertEqual(m.seen, [])
        self.assertIn("wait for the clean-up", got["review"]["reason"])
        self.assertEqual(len(self.rows()), 1)

    def test_mission_control_changes_are_not_judged(self):
        self.record(1, system="mission_control")
        self.start()
        self.change([1], "2")
        m = Model(alert_for("Ann"))
        got = self.judge_run(m)
        self.assertEqual(got["sources_off"], {"mission_control": 1})
        self.assertNotIn("PO1", m.prompts())
        self.assertEqual(self.rows(), [])

    def test_a_share_stops_asking_and_the_next_run_does_not_pay_again(self):
        for i in (1, 2):
            self.record(i, fields={"total": i, "buyer": "ann@ours.example"})
        self.start()
        for i in (1, 2):
            self.change([i], str(i * 10))
        self.env[aj.PAGE_CHARS_ENV] = "300"                # one item per page
        self.env[aj.RUN_USD_ENV] = "0.015"                 # two calls a run
        m = Model(alert_for("Ann"))
        got = self.judge_run(m)
        self.assertEqual(got["status"], "deferred", got)
        self.assertIn("ceiling", got.get("records", {}).get("reason", "") + str(got))
        pos = self.conn.execute("SELECT position FROM ontology.change_cursors WHERE consumer = "
                                "'alert_judge'").fetchone()[0]
        m2 = Model(alert_for("Ann"))
        got2 = self.judge_run(m2)
        self.assertEqual(got2["status"], "ok", got2)
        self.assertGreater(self.conn.execute("SELECT position FROM ontology.change_cursors "
                                             "WHERE consumer = 'alert_judge'").fetchone()[0], pos)
        shared = [p for s, p in m2.seen if s in (aj.SHORTLIST_SYSTEM, aj.SHORTLIST_FIRST)]
        self.assertEqual(shared, [])                       # the shared reading is not re-paid
        self.assertEqual(len(self.rows()), 2)
        decided = sum(p.count("[C") for s, p in m.seen + m2.seen
                      if s not in (aj.SHORTLIST_SYSTEM, aj.SHORTLIST_FIRST))
        self.assertEqual(decided, 2)                       # each record decided once

    def _position(self):
        return self.conn.execute("SELECT position FROM ontology.change_cursors WHERE "
                                 "consumer = 'alert_judge'").fetchone()[0]

    def test_every_paid_run_moves_the_position_and_no_change_is_decided_twice(self):
        # 12-19: a 20,000-record range was decided a few items a run, the position moved only
        # when all of it was, and the range was cut from the moving head: new changes
        # reshuffled it and decided lines were paid for again ($17, the position still)
        ids = list(range(1, 7))
        for i in ids:
            self.record(i, fields={"total": i, "buyer": "ann@ours.example"})
        self.start()
        for i in ids:
            self.change([i], str(i * 10))                  # each moves differently: no group
        self.env[aj.MAX_CHANGES_ENV] = "3"                 # two ranges
        self.env[aj.PAGE_CHARS_ENV] = "300"                # one item per page
        self.env[aj.RUN_USD_ENV] = "0.025"                 # one or two decisions a run
        seen: list = []
        positions = [self._position()]
        for n in range(12):
            m = Model(alert_for("Ann"))
            got = self.judge_run(m)
            seen += m.seen
            positions.append(self._position())
            if n == 0:
                self.assertEqual(got["status"], "deferred", got)
                self.assertIn("items wait to be decided", got["backlog"]["said"])
                self.change([1], "999")                    # decided already: a NEW change
                self.change([7], "5")                      # a record new to the feed
                self.record(7, fields={"total": 7, "buyer": "ann@ours.example"})
            if got["status"] == "ok" and not got.get("behind"):
                break
        self.assertEqual(got["status"], "ok", got)
        # every run that paid for a decision moved the position
        for a, b in zip(positions, positions[1:]):
            self.assertGreater(b, a, positions)
        decide = [p for s_, p in seen if s_ not in (aj.SHORTLIST_SYSTEM, aj.SHORTLIST_FIRST)]
        count = {i: sum(len(re.findall(rf'(?m)^\[C\d+\] [^\n]*"PO{i}"', p)) for p in decide)
                 for i in range(1, 8)}
        # each change decided once: record 1 moved twice, every other once
        self.assertEqual(count, {1: 2, 2: 1, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1}, count)
        self.assertEqual(len(self.rows()), 7)
        self.assertEqual(self._position(), self.conn.execute(
            "SELECT max(seq) FROM ontology.change_feed").fetchone()[0])

    def test_a_paid_first_read_is_finished_and_the_backlog_says_it_cannot_drain_today(self):
        for i in range(1, 5):
            self.record(i, fields={"total": i, "buyer": "ann@ours.example"})
        self.change(range(1, 5), "1")       # a cycle before the start: the run's "since"
        self.start()
        for i in range(1, 5):
            self.change([i], str(i * 10))
        self.env[aj.PAGE_CHARS_ENV] = "300"                # one item per page
        # 11 PM ET: 4 runs left today; $0.096 left: a run's share is $0.024, the shared
        # pass (two pages, $0.02) and one first read; then $0.056 is left for 3 items at
        # $0.02 each (first read and strong read)
        self.env[aj.DAY_USD_ENV] = "0.096"
        late = datetime.now(timezone.utc).astimezone(aj_et()).replace(
            hour=23, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

        class Unsure(Model):                               # the first read is never sure
            def __call__(self, system, prompt):
                got = super().__call__(system, prompt)
                return {**got, "result": got["result"].replace('"sure": true',
                                                               '"sure": false')}
        first, strong = Unsure(alert_for("Ann")), Model(alert_for("Ann"))
        pos = self._position()
        got = aj.run(self.conn, self.state, self.env, call=first, strong=strong,
                     door_of=lambda p: self.doors[p.email], now=late)
        self.assertEqual(got["status"], "deferred", {k: got.get(k) for k in (
            "feed", "since", "changes", "reused_changes", "shared", "budget")})
        # the share was spent by the first read of the page; its strong read still ran and
        # its decision stands
        self.assertEqual(len(strong.seen), 1, got.get("records"))
        self.assertEqual(got["records"]["decided"], {"alert": 1}, got)
        self.assertEqual(len(self.rows()), 1)
        self.assertGreater(self._position(), pos)          # past the decided record
        said = got["backlog"]["said"]
        self.assertIn("3 items wait to be decided", said)
        self.assertIn("does NOT drain today", said)
        self.assertFalse(got["backlog"]["drains_today"])
        reason = self.conn.execute("SELECT reason FROM biz.alert_runs WHERE rule = 'model_alert'"
                                   ).fetchone()[0]
        self.assertIn("does NOT drain today", reason)

    def test_a_failing_model_backs_off_and_moves_nothing(self):
        self.record(1)
        self.change([1], "1")
        self.start()
        self.change([1], "2")
        broken = lambda s, p: {"result": "not json", "total_cost_usd": "0.01"}  # noqa: E731
        got = self.judge_run(broken)
        self.assertTrue(got["failed"])
        self.assertEqual(self.conn.execute("SELECT status FROM biz.alert_runs").fetchone()[0],
                         "failed")
        waiting = Model(alert_for("Ann"))
        got = self.judge_run(waiting, now=datetime.now(timezone.utc) + timedelta(hours=1))
        self.assertEqual(got["status"], "backing_off")
        self.assertEqual(waiting.seen, [])
        later = Model(alert_for("Ann"))
        self.judge_run(later, now=datetime.now(timezone.utc) + timedelta(hours=4))
        self.assertIn("1 -> 2", later.prompts())
        self.assertEqual(len(self.rows()), 1)

    def test_off_or_nobody_named_judges_nothing_and_says_so(self):
        self.env[aj.MODEL_ENV] = "off"
        got = self.judge_run(Model(alert_for("Ann")))
        self.assertIn("off", got["said"])
        self.env[aj.MODEL_ENV] = "haiku"
        self.env[aj.PEOPLE_ENV] = "nobody@else.example"
        got = self.judge_run(Model(alert_for("Ann")))
        self.assertIn("nobody", got["said"])
        self.assertEqual(got["unknown_people"], ["nobody@else.example"])


if __name__ == "__main__":
    unittest.main()


class CommandLine(unittest.TestCase):
    def test_read_only_writes_no_ledger_line_and_a_held_lock_skips_the_run(self):
        from operating import model_ledger
        from operator_api import alert_judge_cli as cli
        state = Path(tempfile.mkdtemp())
        seen = {}

        def measure(conn, *a, **kw):
            seen["ledger"] = __import__("os").environ.get(model_ledger.LEDGER_ENV)
            return {}
        with mock.patch.dict("os.environ", {model_ledger.LEDGER_ENV: str(state / "l")}), \
                mock.patch("psycopg.connect"), mock.patch.object(aj, "measure", measure):
            self.assertEqual(cli.main(["measure", "--state-dir", str(state)]), 0)
        self.assertIsNone(seen["ledger"])
        with aj.run_lock(state, wait=False) as held, \
                mock.patch.object(aj, "run") as run, mock.patch("psycopg.connect") as conn:
            self.assertTrue(held)
            self.assertEqual(cli.main(["run", "--state-dir", str(state)]), 0)
            run.assert_not_called()
            conn.assert_not_called()
        with aj.run_lock(state, wait=False) as again:
            self.assertTrue(again)                         # released after use
