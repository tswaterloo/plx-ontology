"""Alerts decided by the model (operating.alert_judge): change detection is plumbing with
no cut-off, a reader sees only what their door allows in every pass and in what is stored,
the model's reply is trusted only for ids it was given, every change is judged however many
there are, and nothing is called when nothing changed. isolated-fixture."""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import unittest
from dataclasses import dataclass, field

from operating import alert_judge as aj


@dataclass
class Door:
    allowed_classes: frozenset = frozenset({1})
    allowed_col_classes: frozenset = frozenset()
    authorized: bool = True
    deny_reason: str = ""


def change(n, *, kind="changed", cls=1, col=0, ai=True, deltas=None, type_="PurchaseOrder",
           fields=None, fields_open=None, label=None, system="portal"):
    fields = {"supplier": "Acme", "total": 100} if fields is None else fields
    return aj.Change(
        object_id=f"{type_}:{n}", kind=kind, seq=n, handle=f"h{n}", type=type_, system=system,
        label=label if label is not None else f"PO{n}", record_date="2026-12-01",
        access_class=cls, col_class=col, ai_ok=ai, fields=fields,
        fields_open=fields if fields_open is None else fields_open,
        deltas={"total": ("100", "101")} if deltas is None and kind == "changed" else
        (deltas or {}), now={"supplier": "Acme", "total": "101"})


class Reply:
    """A stand-in model: per call, the system prompt and prompt seen, and a reply made by
    ``answer(system, prompt)`` (JSON text) with a stated cost."""

    def __init__(self, answer, cost="0.01"):
        self.answer, self.cost, self.seen = answer, cost, []

    def __call__(self, system, prompt):
        self.seen.append((system, prompt))
        return {"result": self.answer(system, prompt), "total_cost_usd": self.cost}


def keep_all(system, prompt):
    if system in (aj.SHORTLIST_SYSTEM, aj.SHORTLIST_FIRST):
        return json.dumps({"keep": [{"id": i, "note": "n"} for i in
                                    re.findall(r"^\[([CG]\d+)\]", prompt, re.M)]})
    ids = re.findall(r"^\[([CG]\d+)\]", prompt, re.M)
    return json.dumps({"alerts": [{"about": [i], "title": "t", "why": "w " + i} for i in ids]})


PERSON = aj.Person("ann@ours.example", "oid-ann", "Ann")


def now() -> str:
    import time
    from datetime import datetime, timezone
    time.sleep(0.01)   # each step strictly after the one before
    return aj._iso(datetime.now(timezone.utc))


class ChangesAreFactsNotThresholds(unittest.TestCase):
    def test_a_tiny_move_and_a_huge_move_are_both_shown_to_the_model(self):
        tiny = change(1, deltas={"total": ("1000.00", "1000.01")})
        huge = change(2, deltas={"total": ("1000", "9000")})
        lines = aj.lines_of(aj.visible([tiny, huge], Door()))
        text = "\n".join(ln.short for ln in lines)
        self.assertIn("1000.00 -> 1000.01", text)
        self.assertIn("1000 -> 9000", text)

    def test_then_and_now_from_the_value_history(self):
        since = "2026-12-08T10:00:00.000000Z"
        rows = [  # (oid, prop, value, unit, currency, recorded_at, superseded_at)
            ("o1", "total", "100", None, "CAD", "2026-12-01T00:00:00Z", "2026-12-08T11:00:00Z"),
            ("o1", "total", "120", None, "CAD", "2026-12-08T11:00:00Z", "2026-12-08T12:00:00Z"),
            ("o1", "total", "150", None, "CAD", "2026-12-08T12:00:00Z", None),
            ("o1", "status", "open", None, None, "2026-12-01T00:00:00Z", None),   # unmoved
            ("o1", "eta", "2026-12-20", None, None, "2026-12-08T11:00:00Z", None),  # new field
        ]
        deltas, now = aj.deltas_of(rows, since)
        self.assertEqual(deltas["o1"], {"total": ("100 CAD", "150 CAD"),
                                        "eta": (None, "2026-12-20")})
        self.assertEqual(now["o1"]["status"], "open")

    def test_identical_changes_are_one_group_with_every_record_kept(self):
        fields = {"supplier": "Acme", "total": 100, "as_of": "2026-12-08"}
        same = [change(i, fields=fields, deltas={"as_of": ("2026-12-07", "2026-12-08")})
                for i in range(1, 6)]
        other = change(9, deltas={"total": ("1", "2")})
        lines = aj.lines_of(aj.visible([*same, other], Door()))
        self.assertEqual([ln.id for ln in lines], ["G1", "C1"])
        self.assertEqual(len(lines[0].seen), 5)
        self.assertIn("5 PurchaseOrder records", lines[0].short)
        verdict = aj.parse(json.dumps({"alerts": [{"about": ["G1"], "why": "dates moved"}]}),
                           lines, [])
        row = aj.alert_rows(PERSON, verdict)[0]
        self.assertEqual(sorted(row["sources"]), [f"h{i}" for i in range(1, 6)])


class ARestrictedReaderSeesNothingTheyMayNot(unittest.TestCase):
    def setUp(self):
        self.secret = change(1, cls=2)                               # a class not held
        self.no_ai = change(2, ai=False)                             # never for AI
        self.marked = change(3, col=7, fields={"supplier": "Acme", "cost": 55},
                             fields_open={"supplier": "Acme"},
                             deltas={"cost": ("50", "55"), "supplier": ("Old", "Acme")})
        self.only_marked = change(4, col=7, fields={"cost": 1}, fields_open={},
                                  deltas={"cost": ("1", "2")})
        self.plain = change(5)
        self.all = [self.secret, self.no_ai, self.marked, self.only_marked, self.plain]

    def test_every_pass_and_every_stored_alert_holds_only_what_the_door_allows(self):
        call = Reply(keep_all)
        seen = aj.visible(self.all, Door())
        kept, g = aj.shortlist(aj.lines_of(seen), call=call, since=None)
        stored = []
        aj.judge_person(PERSON, kept, call=call, notes=None, open_now=[], since=None,
                        write=lambda v: (stored.extend(aj.alert_rows(PERSON, v)), (1, 0))[1])
        prompts = "\n".join(p for _s, p in call.seen)
        for hidden in ("PO1", "PO2", "PO4", "cost", "55"):
            self.assertNotIn(hidden, prompts)
        self.assertIn("supplier: Old -> Acme", prompts)
        self.assertEqual({r["handle"] for r in stored}, {"h3", "h5"})
        for r in stored:
            self.assertEqual(r["needs"], {1})
            self.assertEqual(r["col_needs"], set())   # marked cells were not shown

    def test_holding_the_column_class_shows_the_marked_cells_and_the_alert_needs_it(self):
        seen = aj.visible([self.marked], Door(allowed_col_classes=frozenset({7})))
        self.assertIn("cost: 50 -> 55", aj.lines_of(seen)[0].short)
        verdict = aj.parse(json.dumps({"alerts": [{"about": ["C1"], "why": "w"}]}),
                           aj.lines_of(seen), [])
        self.assertEqual(aj.alert_rows(PERSON, verdict)[0]["col_needs"], {7})

    def test_a_door_that_cannot_say_what_it_allows_sees_nothing(self):
        for door in (None, Door(authorized=False), Door(allowed_classes=None),
                     Door(allowed_col_classes=None)):
            self.assertEqual(aj.visible(self.all, door), [], door)


class TheReplyIsTrustedOnlyForWhatItWasGiven(unittest.TestCase):
    def setUp(self):
        self.lines = aj.lines_of(aj.visible(
            [change(1), change(2, deltas={"total": ("5", "6")})], Door()))
        self.assertEqual([ln.id for ln in self.lines], ["C1", "C2"])
        self.open = [{"handle": "h9", "topic": "", "why": "old", "since": "2026-12-01",
                      "subject": "PO9"}]

    def test_unknown_ids_and_reasonless_items_are_refused_never_guessed(self):
        reply = json.dumps({"alerts": [
            {"about": ["C1"], "why": "real"}, {"about": ["C1", "C99"], "why": "half unknown"},
            {"about": ["C2"], "why": ""}, {"about": "C2", "why": "not a list"}],
            "close": [{"alert": "A1", "why": "done"}, {"alert": "A2", "why": "no such"},
                      {"alert": "A1"}]})
        v = aj.parse(reply, self.lines, self.open)
        self.assertEqual([[ln.id for ln in a["lines"]] for a in v.alerts], [["C1"]])
        self.assertEqual([c["alert"]["handle"] for c in v.close], ["h9"])
        self.assertEqual(v.refused, 5)
        kept, refused = aj.parse_shortlist(json.dumps({"keep": [{"id": "C2"}, {"id": "G7"}]}),
                                           self.lines)
        self.assertEqual(([ln.id for ln in kept], refused), (["C2"], 1))

    def test_a_reply_that_is_not_the_asked_json_fails_the_person_and_writes_nothing(self):
        wrote = []
        got = aj.judge_person(PERSON, self.lines, call=Reply(lambda s, p: "sorry, no"),
                              notes=None, open_now=[], since=None,
                              write=lambda v: wrote.append(v) or (0, 0))
        self.assertEqual(got.status, "failed")
        self.assertEqual(wrote, [])

        def broken(system, prompt):
            raise aj.ModelFailed("timeout")
        kept, g = aj.shortlist(self.lines, call=broken, since=None)
        self.assertEqual((kept, g.status), ([], "failed"))


class EveryChangeIsJudgedAndNothingIsCalledForNothing(unittest.TestCase):
    def test_n_1_10_60_every_line_on_exactly_one_page_and_judged(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                changes = [change(i, deltas={"total": (str(i), str(i + 1))}) for i in range(n)]
                call = Reply(keep_all)
                lines = aj.lines_of(aj.visible(changes, Door()))
                kept, g = aj.shortlist(lines, call=call, since=None, page_chars=400)
                ids = [i for _s, p in call.seen for i in re.findall(r"^\[(C\d+)\]", p, re.M)]
                self.assertEqual(sorted(ids), sorted(ln.id for ln in lines))   # once each
                self.assertEqual(g.calls, g.pages)
                self.assertEqual(len(kept), n)
                if n > 1:
                    self.assertIn("every part is read", call.seen[0][1])
                stored = []
                out = aj.judge_person(PERSON, kept, call=call, notes=[], open_now=[],
                                      since=None, page_chars=400,
                                      write=lambda v: (stored.extend(v.alerts), (0, 0))[1])
                self.assertEqual(sorted(a["lines"][0].id for a in stored),
                                 sorted(ln.id for ln in lines))
                self.assertEqual(out.calls, out.pages)

    def test_no_call_when_nothing_visible_changed_or_nothing_was_kept(self):
        call = Reply(lambda s, p: json.dumps({"keep": []}))
        kept, g = aj.shortlist(aj.lines_of(aj.visible([change(1, cls=2)], Door())),
                               call=call, since=None)
        self.assertEqual((g.status, call.seen), ("nothing_changed", []))
        kept, g = aj.shortlist(aj.lines_of(aj.visible([change(1)], Door())), call=call,
                               since=None)
        self.assertEqual((g.status, len(call.seen)), ("nothing_kept", 1))
        out = aj.judge_person(PERSON, kept, call=call, notes=None, open_now=[], since=None)
        self.assertEqual((out.status, len(call.seen)), ("nothing_kept", 1))


class SmallModelFirstStrongWhenUnsure(unittest.TestCase):
    """Cost (owner 12-09): a small model reads every change first and names what it could
    not tell; only those lines go to the strong model, whose reading stands. Nothing forces
    "sure": an unsure reading with no strong model stands and is counted, never silent."""

    def setUp(self):
        self.lines = aj.lines_of(aj.visible(
            [change(1), change(2, deltas={"total": ("5", "6")}),
             change(3, deltas={"total": ("7", "8")})], Door()))

    def first(self, system, prompt):
        ids = re.findall(r"^\[(C\d+)\]", prompt, re.M)
        if system == aj.SHORTLIST_FIRST:
            # C1 kept, C2 plainly not, C3 unsure
            return json.dumps({"keep": [{"id": "C1", "note": "n"}], "unsure": ["C3"]})
        self.assertEqual(system, aj.FIRST)
        return json.dumps({"alerts": [{"about": [i], "title": "t", "why": "small " + i,
                                       "sure": i == "C1"} for i in ids if i != "C3"],
                           "unsure": [i for i in ids if i == "C3"]})

    def strong(self, system, prompt):
        ids = re.findall(r"^\[(C\d+)\]", prompt, re.M)
        if system == aj.SHORTLIST_SYSTEM:
            return json.dumps({"keep": [{"id": i, "note": "strong"} for i in ids]})
        self.assertEqual(system, aj.SYSTEM)
        return json.dumps({"alerts": [{"about": [i], "title": "t", "why": "strong " + i}
                                      for i in ids]})

    def test_only_what_the_small_model_was_unsure_of_reaches_the_strong_model(self):
        small, big = Reply(self.first, "0.001"), Reply(self.strong, "0.05")
        kept, g = aj.shortlist(self.lines, call=small, since=None, strong=big)
        self.assertEqual(sorted(ln.id for ln in kept), ["C1", "C3"])
        self.assertEqual((g.calls, g.strong_calls, g.strong_lines), (2, 1, 1))
        self.assertEqual(re.findall(r"^\[(C\d+)\]", big.seen[0][1], re.M), ["C3"])
        stored = []
        out = aj.judge_person(PERSON, kept, call=small, notes=[], open_now=[], since=None,
                              write=lambda v: (stored.extend(v.alerts), (0, 0))[1],
                              strong=big)
        # C1 the small model was sure of; C3 it could not decide: the strong model's
        self.assertEqual(sorted((a["lines"][0].id, a["why"]) for a in stored),
                         [("C1", "small C1"), ("C3", "strong C3")])
        self.assertEqual(re.findall(r"^\[(C\d+)\]", big.seen[-1][1], re.M), ["C3"])
        self.assertEqual((out.strong_calls, out.strong_lines, out.alerts), (1, 1, 2))
        self.assertEqual(str(g.cost_usd + out.cost_usd), "0.102")

    def test_no_strong_model_the_first_reading_stands_and_is_counted(self):
        small = Reply(self.first)
        kept, g = aj.shortlist(self.lines, call=small, since=None)
        self.assertEqual(([ln.id for ln in kept], g.strong_unavailable), (["C1"], 1))
        out = aj.judge_person(PERSON, self.lines, call=small, notes=[], open_now=[],
                              since=None, write=lambda v: (0, 0))
        self.assertEqual((out.alerts, out.strong_unavailable), (2, 2))   # C2 not sure, C3 undecided


class Notes(unittest.TestCase):
    class Store:
        def __init__(self, notes):
            self.notes = notes

        def about(self, oid):
            return self.notes if oid == "oid-ann" else []

    def test_live_readable_notes_go_in_their_own_words_first_and_none_is_said(self):
        store = self.Store([
            {"text": "Buys oils", "source": "activity", "handles": '["h1"]'},
            {"text": "I also approve POs", "source": "person", "handles": []},
            {"text": "faded", "source": "activity", "faded_at": "x", "handles": []},
            {"text": "disputed", "source": "activity", "status": "disputed", "handles": []},
            {"text": "outranked", "source": "activity", "outranked_by": "c", "handles": []},
            {"text": "cites a secret", "source": "activity", "handles": ["h2"]}])
        notes = aj.notes_for(store, PERSON, lambda hs: "h2" not in hs)
        self.assertEqual([n["text"] for n in notes], ["I also approve POs", "Buys oils"])
        page = aj.lines_of(aj.visible([change(1)], Door()))
        self.assertIn("(their own words) I also approve POs",
                      aj.prompt_of(PERSON, notes, [], page, since=None, page_no=1,
                                   page_count=1))
        self.assertIsNone(aj.notes_for(object(), PERSON, lambda hs: True))
        self.assertIn("none available", aj.prompt_of(PERSON, None, [], page, since=None,
                                                     page_no=1, page_count=1))


class NoAlertGap(unittest.TestCase):
    def test_old_alerts_stay_until_the_judge_runs_for_them_and_home_shows_it(self):
        me = ["ann@ours.example", "oid-ann"]
        named = {aj.PEOPLE_ENV: "ann@ours.example"}
        self.assertEqual(aj.retired_for(me, named), frozenset())          # Home not wired
        self.assertEqual(aj.retired_for(me, {aj.HOME_ENV: "1"}), frozenset())   # not named
        self.assertEqual(aj.retired_for(["bob@ours.example"], {**named, aj.HOME_ENV: "1"}),
                         frozenset())
        self.assertEqual(aj.retired_for(me, {**named, aj.HOME_ENV: "1", aj.MODEL_ENV: "off"}),
                         frozenset())
        self.assertEqual(aj.retired_for(me, {**named, aj.HOME_ENV: "1"}), aj.REPLACES)
        self.assertEqual(aj.retired_for(["x@ours.example"],
                                        {aj.PEOPLE_ENV: "all", aj.HOME_ENV: "1"}), aj.REPLACES)
        self.assertEqual(aj.retired_for([], {aj.PEOPLE_ENV: "all", aj.HOME_ENV: "1"}),
                         frozenset())

    def test_nothing_is_retired_for_everyone(self):
        from operating import alert_kinds as ak
        from operating.pg import alerts as pg_alerts
        for name in aj.REPLACES:
            self.assertIsNotNone(ak.entry(name), name)   # every replaced type is a real type
            self.assertFalse(ak.retired(name), name)     # and still on for everyone else
        self.assertEqual(getattr(pg_alerts, "RETIRED", frozenset()), frozenset())


class CostCeilings(unittest.TestCase):
    def test_a_ceiling_stops_asking_and_defers_the_rest(self):
        changes = [change(i, deltas={"total": (str(i), str(i + 1))}) for i in range(30)]
        lines = aj.lines_of(aj.visible(changes, Door()))
        call = Reply(keep_all, cost="0.40")
        budget = aj.Budget(aj.Decimal("1.00"), aj.Decimal("100"))
        kept, g = aj.shortlist(lines, call=call, since=None, page_chars=300, budget=budget)
        self.assertEqual((g.status, len(call.seen)), ("deferred", 3))   # 0.40 x3 >= 1.00
        self.assertIn("run's ceiling", g.reason)
        day = aj.Budget(aj.Decimal("100"), aj.Decimal("5"), day_spent=aj.Decimal("5"))
        out = aj.judge_person(PERSON, lines, call=call, notes=None, open_now=[], since=None,
                              budget=day)
        self.assertEqual((out.status, out.calls), ("deferred", 0))


class OneRunOnPostgres(unittest.TestCase):
    """The run end to end on a throwaway database: first sight starts at the head, a
    change is judged into a private alert the door re-checks, a failed model call leaves the
    person's changes to be judged again, and the retired kinds never come back."""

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
        for table, cols in pg_alerts._ADDED.items():
            for col, decl in cols:
                c.execute(f"ALTER TABLE biz.{table} ADD COLUMN IF NOT EXISTS {col} {decl}")
        c.execute("CREATE TABLE biz.records (rid bigint, record_id text, type text, system "
                  "text, source text, handle text, label text, record_date text, first_seen "
                  "text, changed_at text, access_class integer, col_class integer, ai_ok "
                  "boolean, link_ok boolean, fields jsonb, ver bigint, biz boolean, "
                  "fields_open jsonb)")
        c.execute("CREATE TABLE biz.staff (name text, email text, person_id text, active "
                  "boolean)")
        # the people map's record read joins these (its markings)
        c.execute("CREATE TABLE biz.access_classes (id integer, rec_marks text[])")
        c.execute("CREATE TABLE biz.col_classes (id integer, marks jsonb)")
        c.execute("INSERT INTO biz.staff VALUES ('Ann', 'ann@ours.example', 'OID-ANN', true), "
                  "('Bob', 'bob@ours.example', 'OID-BOB', true)")

    def record(self, rid, cls=1, fields=None, type_="PurchaseOrder"):
        from datetime import date
        self.conn.execute(
            "INSERT INTO biz.records VALUES (%s, %s, %s, 'portal', 'api', %s, %s, "
            "%s, '', '', %s, 0, true, true, %s, 1, true, %s)",
            (rid, f"{type_}:{rid}", type_, f"h{rid}", f"PO{rid}", date.today().isoformat(), cls,
             json.dumps(fields or {"total": 1}), json.dumps(fields or {"total": 1})))

    def cycle(self, ids, kind="c"):
        from operating.pg import change_feed
        with self.conn.transaction(), self.conn.cursor() as cur:
            cyc = change_feed._cycle(cur, "delta:t", "delta", None)
            for oid in ids:
                self.conn.execute("INSERT INTO ontology.change_feed (cycle_id, object_id, "
                                  "object_type, kind) VALUES (%s, %s, 'PurchaseOrder', %s)",
                                  (cyc, oid, kind))
            self.conn.execute("UPDATE ontology.change_cycles SET first_seq = (SELECT min(seq) "
                              "FROM ontology.change_feed WHERE cycle_id = %s), last_seq = "
                              "(SELECT max(seq) FROM ontology.change_feed WHERE cycle_id = %s) "
                              "WHERE cycle_id = %s", (cyc, cyc, cyc))

    def value(self, rid, prop, value, recorded, superseded=None):
        self.conn.execute("INSERT INTO ontology.object_values VALUES (%s, %s, %s, NULL, NULL, "
                          "%s, %s)", (f"PurchaseOrder:{rid}", prop, value, recorded, superseded))

    def test_a_run_end_to_end(self):
        from operating.pg import alerts as pg_alerts
        env = {aj.PEOPLE_ENV: "ann@ours.example", aj.MODEL_ENV: "sonnet"}
        doors = {"ann@ours.example": Door()}
        state = Path(tempfile.mkdtemp())
        self.record(1)
        self.record(2, cls=2)
        call = Reply(keep_all)
        first = aj.run(self.conn, state, env, call=call, notebook=None,
                       door_of=lambda p: doors[p.email])
        self.assertEqual(first["people"]["ann@ours.example"]["status"], "started")
        self.assertEqual(call.seen, [])
        # both records change; ann may read only the first
        t1 = now()
        self.value(1, "total", "1", "2000-01-01T00:00:00Z", t1)
        self.value(1, "total", "2", t1)
        self.value(2, "total", "5", "2000-01-01T00:00:00Z", t1)
        self.value(2, "total", "6", t1)
        self.cycle(["PurchaseOrder:1", "PurchaseOrder:2"])
        got = aj.run(self.conn, state, env, call=call, notebook=None,
                     door_of=lambda p: doors[p.email])
        self.assertFalse(got["failed"], got)
        self.assertEqual(got["people"]["ann@ours.example"]["opened"], 1)
        self.assertNotIn("PO2", "\n".join(p for _s, p in call.seen))
        row = self.conn.execute("SELECT handle, concerns, private, needs, why, state FROM "
                                "biz.alerts WHERE rule = 'model_alert'").fetchall()
        self.assertEqual(row, [("h1", "ann@ours.example", True, [1], "t: w C1", "open")])
        # the one named read: only ann, holding class 1, sees it
        read = lambda **kw: [r["handle"] for r in pg_alerts.read(self.conn, schema="biz", **kw)]
        self.assertEqual(read(classes=[1, 2], me=["ann@ours.example"]), ["h1"])
        self.assertEqual(read(classes=[1, 2], me=["bob@ours.example"]), [])
        self.assertEqual(read(classes=[2], me=["ann@ours.example"]), [])
        mine = lambda door, who: [r["handle"] for r in aj.mine(self.conn, door, who)]
        self.assertEqual(mine(Door(), ["ann@ours.example"]), ["h1"])
        self.assertEqual(mine(Door(), ["bob@ours.example"]), [])
        self.assertEqual(mine(Door(allowed_classes=frozenset({2})), ["ann@ours.example"]), [])
        self.assertEqual(mine(Door(authorized=False), ["ann@ours.example"]), [])
        runs = self.conn.execute("SELECT status, ok_at IS NOT NULL FROM biz.alert_runs WHERE "
                                 "rule = 'model_alert'").fetchone()
        self.assertEqual(runs, ("ok", True))
        # a failing model: the change is judged again next run, and the run says so
        t2 = now()
        self.value(1, "total", "3", t2)
        self.conn.execute("UPDATE ontology.object_values SET superseded_at = %s WHERE "
                          "value = '2'", (t2,))
        self.cycle(["PurchaseOrder:1"])
        broken = Reply(lambda s, p: "not json")
        bad = aj.run(self.conn, state, env, call=broken, notebook=None,
                     door_of=lambda p: doors[p.email])
        self.assertTrue(bad["failed"])
        self.assertEqual(self.conn.execute("SELECT status FROM biz.alert_runs WHERE rule = "
                                           "'model_alert'").fetchone()[0], "failed")
        # it backs off: the next run within 3 hours asks nothing and says why
        from datetime import datetime, timedelta, timezone
        t0 = datetime.now(timezone.utc)
        waiting = Reply(keep_all)
        got = aj.run(self.conn, state, env, call=waiting, notebook=None,
                     door_of=lambda p: doors[p.email], now=t0 + timedelta(hours=1))
        self.assertEqual(got["people"]["ann@ours.example"]["status"], "backing_off")
        self.assertEqual(waiting.seen, [])
        again = Reply(keep_all)
        aj.run(self.conn, state, env, call=again, notebook=None,
               door_of=lambda p: doors[p.email], now=t0 + timedelta(hours=4))
        self.assertTrue(any("2 -> 3" in p for _s, p in again.seen))
        # nothing changed since and the standing facts are not due: no model call at all
        idle = Reply(keep_all)
        aj.run(self.conn, state, env, call=idle, notebook=None,
               door_of=lambda p: doors[p.email], now=t0 + timedelta(hours=5))
        self.assertEqual(idle.seen, [])
        # the reader's own read shows the records each alert rests on
        cited = aj.mine(self.conn, Door(), ["ann@ours.example"])[0]["cited"]
        self.assertEqual([c["handle"] for c in cited], ["h1"])
        self.assertEqual(cited[0]["label"], "PO1")

    def test_their_own_records_of_any_type_are_weighed_paged_and_resumed(self):
        """No list of kinds: every business record that names the person (the people map's
        identity forms) as it stands now, whatever its type, that they may read; paged,
        a ceiling stops it and the next run resumes; a raised one says so next time."""
        from datetime import datetime, timedelta, timezone
        env = {aj.PEOPLE_ENV: "bob@ours.example", aj.MODEL_ENV: "sonnet",
               aj.PAGE_CHARS_ENV: "50", aj.RUN_USD_ENV: "0.015"}
        state = Path(tempfile.mkdtemp())
        self.record(30, fields={"buyer": "bob@ours.example", "status": "Pending"})
        self.record(31, fields={"assignee": "Bob"}, type_="MCTask")
        self.record(32, fields={"carrier": "bob"}, type_="Shipment")
        self.record(33, fields={"total": 5})                           # names nobody
        self.record(34, cls=2, fields={"buyer": "bob@ours.example"})   # not theirs to read
        self.record(35, fields={"buyer": "ann@ours.example"})          # someone else's
        t0 = datetime.now(timezone.utc)
        aj.run(self.conn, state, env, call=Reply(keep_all), notebook=None,
               door_of=lambda p: Door(), now=t0)                        # started
        first = Reply(keep_all)
        got = aj.run(self.conn, state, env, call=first, notebook=None, door_of=lambda p: Door(),
                     now=t0 + timedelta(minutes=1))
        own = got["people"]["bob@ours.example"]["own_records"]
        self.assertEqual((own["status"], own["of"], own["lines_done"]), ("deferred", 3, 2))
        second = Reply(keep_all)
        got = aj.run(self.conn, state, env, call=second, notebook=None,
                     door_of=lambda p: Door(), now=t0 + timedelta(minutes=2))
        own = got["people"]["bob@ours.example"]["own_records"]
        self.assertEqual((own["status"], own["from"]), ("judged", 2))
        seen = "\n".join(p for _s, p in [*first.seen, *second.seen])
        for shown in ("PO30", "PO31", "PO32", "their record as it stands now", "MCTask",
                      "Shipment"):
            self.assertIn(shown, seen)
        for hidden in ("PO33", "PO34", "PO35"):
            self.assertNotIn(hidden, seen)
        self.assertEqual(len(first.seen) + len(second.seen), 3)    # each page once
        later = Reply(keep_all)
        aj.run(self.conn, state, env, call=later, notebook=None, door_of=lambda p: Door(),
               now=t0 + timedelta(hours=3))
        self.assertEqual(later.seen, [])                         # not due again yet
        next_week = Reply(keep_all)
        aj.run(self.conn, state, env, call=next_week, notebook=None, door_of=lambda p: Door(),
               now=t0 + timedelta(hours=170))
        self.assertTrue(any("raised for them before, still open" in p
                            for _s, p in next_week.seen))
        self.conn.execute("DELETE FROM biz.records WHERE rid BETWEEN 30 AND 35")

    def test_after_an_outage_the_newest_changes_first_and_the_rest_is_said(self):
        env = {aj.PEOPLE_ENV: "bob@ours.example", aj.MODEL_ENV: "sonnet",
               aj.MAX_CHANGES_ENV: "1", aj.STATE_HOURS_ENV: "100000"}
        state = Path(tempfile.mkdtemp())
        aj.run(self.conn, state, env, call=Reply(keep_all), notebook=None,
               door_of=lambda p: Door())
        self.record(40)
        self.record(41)
        t = now()
        for rid in (40, 41):
            self.value(rid, "total", "1", "2000-01-01T00:00:00Z", t)
            self.value(rid, "total", "9", t)
        self.cycle(["PurchaseOrder:40"])
        self.cycle(["PurchaseOrder:41"])
        call = Reply(keep_all)
        got = aj.run(self.conn, state, env, call=call, notebook=None, door_of=lambda p: Door())
        prompts = "\n".join(p for _s, p in call.seen)
        self.assertIn("PO41", prompts)
        self.assertNotIn("PO40", prompts)
        self.assertEqual(got["skipped_changes"]["count"], 1)
        reason = self.conn.execute("SELECT reason FROM biz.alert_runs WHERE rule = "
                                   "'model_alert'").fetchone()[0]
        self.assertIn("1 older changes were not judged", reason)

    def test_off_or_nobody_named_judges_nobody_and_says_so(self):
        state = Path(tempfile.mkdtemp())
        for env in ({aj.MODEL_ENV: "off", aj.PEOPLE_ENV: "ann@ours.example"},
                    {aj.PEOPLE_ENV: ""}, {aj.PEOPLE_ENV: "nobody@ours.example"}):
            call = Reply(keep_all)
            got = aj.run(self.conn, state, env, call=call, notebook=None,
                         door_of=lambda p: Door())
            self.assertTrue(got["said"], env)
            self.assertEqual(call.seen, [])


if __name__ == "__main__":
    unittest.main()
