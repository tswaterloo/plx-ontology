"""Routines (``operating.assist_routines``): found in the action log with their counts and NO gate.
A planted weekly act is a clock candidate with precision 1; a planted chain (another kind of act on
the same record the day before) is a chain candidate; a weak coincidence is still stored with its low
numbers (nothing is dropped by a threshold); a date-only kind's same-day earlier act is counted as
``same_day``, never as preceding; the last third of the window is counted apart (fired / acted /
anticipated); a stored candidate is updated by a later mine, a live one never; 1/10/60 people give
exactly one clock candidate each. A sent message's kind carries the work type a model read from it
(``mail_sent:reporting``): that is the person's own kind of work and is shown; the bare kind or the
catch-all work type is everyone's messaging and is not; everyday work with no routine weekday is not
a weekly routine (``p_even``), and the days it happened are the routine's evidence.
Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import json
import unittest

from operating import assist_routines as ar
from operating.tests import test_assist_matters as base

UTC = dt.timezone.utc
START = dt.datetime(2026, 5, 4, 9, 0, tzinfo=UTC)      # a Monday
END = START + dt.timedelta(days=84)


def act(person, kind, at, rec=None):
    return (person, kind, at, rec)


class Found(unittest.TestCase):
    def test_a_weekly_act_is_a_clock_candidate_with_its_counts(self):
        rows = [act("p1", "planner_created", START + dt.timedelta(days=1 + 7 * w, hours=3)) for w in range(12)]
        got = [c for c in ar.candidates(rows, START, END) if c["trigger"]["relation"] == "clock"]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["trigger"]["weekday"], "Tue")
        self.assertEqual((got[0]["mined"]["acts"], got[0]["mined"]["support"], got[0]["mined"]["precision"]),
                         (12, 1.0, 1.0))

    def test_a_chain_is_found_and_a_weak_coincidence_is_kept_with_its_low_numbers(self):
        rows = []
        for i in range(10):          # shipment by q, the invoice by p the next day, same record
            t = START + dt.timedelta(days=3 * i, hours=2, minutes=i)   # real times, varying
            rows += [act("q", "sage_oe_shipment_t", t, f"S{i}"), act("p", "mail_x", t + dt.timedelta(hours=20), f"S{i}")]
        for i in range(7):           # p's other acts on records with no earlier act at all
            rows.append(act("p", "mail_x", START + dt.timedelta(days=2 * i, hours=5), f"Z{i}"))
        got = {(c["scope"], c["kind"], c["trigger"]["event"]): c for c in ar.candidates(rows, START, END)}
        chain = got[("p", "mail_x", "act:sage_oe_shipment_t")]
        self.assertEqual(chain["mined"]["preceded"], 10)
        self.assertEqual(chain["mined"]["support"], round(10 / 17, 3))      # kept though under 0.6
        self.assertEqual(chain["mined"]["precision"], 1.0)
        self.assertEqual(chain["trigger"]["lag_s"]["p50"], 20 * 3600)

    def test_a_date_only_kind_never_counts_a_same_day_act_as_preceding(self):
        noon = lambda d: dt.datetime(2026, 5, 4 + d, 12, 0, tzinfo=UTC)
        rows = [act("q", "sage_oe_shipment", noon(0), "R1"), act("p", "sage_ar_invoice", noon(0), "R1"),
                act("q", "sage_oe_shipment", noon(2), "R2"), act("p", "sage_ar_invoice", noon(3), "R2")]
        got = {c["trigger"]["event"]: c for c in ar.candidates(rows, START, END) if c["trigger"]["relation"] == "chain"
               and c["kind"] == "sage_ar_invoice"}
        c = got["act:sage_oe_shipment"]
        self.assertTrue(c["mined"]["date_only"])
        self.assertEqual((c["mined"]["preceded"], c["mined"]["same_day"]), (1, 1))   # R2 only; R1 said, not counted
        self.assertEqual(c["trigger"]["lag_s"]["p50"], 86400)

    def test_the_last_third_is_counted_apart_by_date(self):
        cand = {"scope": "p", "kind": "planner_created", "trigger": {"relation": "clock", "weekday": "Tue", "event": "time"}}
        rows = [act("p", "planner_created", START + dt.timedelta(days=1 + 7 * w, hours=3)) for w in range(0, 12, 2)]
        cut = ar.split_at(START, END)
        late = [r for r in rows if r[2] >= cut]
        v = ar.validation(late, cand, cut, END)
        self.assertEqual(cut, START + dt.timedelta(days=56))
        self.assertEqual((v["acts"], v["anticipated"]), (len(late), len(late)))
        self.assertGreater(v["fired"], v["acted"])        # Tuesdays with no act are counted as fired, not acted

    def test_1_10_60_people_give_one_clock_candidate_each(self):
        for n in (1, 10, 60):
            rows = [act(f"p{i}", "mail_sent", START + dt.timedelta(days=w, hours=i % 8)) for i in range(n) for w in range(3)]
            clock = [c for c in ar.candidates(rows, START, END) if c["trigger"]["relation"] == "clock"]
            self.assertEqual(sorted(c["scope"] for c in clock), sorted(f"p{i}" for i in range(n)))

    def test_sliding_window_chains_bounded_memory_and_precomputed_validation(self):
        # Dense record spanning 60 days: pairs outside HORIZON are skipped by sliding window
        rows = []
        for day in range(60):
            t = START + dt.timedelta(days=day, hours=1, minutes=day % 59)
            rows.append(act("q", "receipt_posted", t, "HOT-REC"))
            rows.append(act("p", "invoice_entry", t + dt.timedelta(hours=4), "HOT-REC"))
        cut = ar.split_at(START, END)
        early = [r for r in rows if r[2] < cut]
        late = [r for r in rows if r[2] >= cut]
        cands = ar.candidates(early, START, cut)
        chain_cands = [c for c in cands if c["trigger"]["relation"] == "chain" and c["scope"] == "p"]
        self.assertTrue(chain_cands)
        idx = ar._build_validation_index(late)
        for c in chain_cands:
            direct = ar.validation(late, c, cut, END)
            indexed = ar.validation(late, c, cut, END, _index=idx)
            self.assertEqual(direct, indexed)
        # Ensure lag storage never exceeds MAX_LAGS_PER_SLOT
        chains_map = ar._chains(rows, ar._date_only(rows))
        for slot in chains_map.values():
            self.assertLessEqual(len(slot["lags"]), ar.MAX_LAGS_PER_SLOT)

    def test_mine_streams_batches_and_upserts_in_chunks(self):
        class StreamingCursor:
            def __init__(self, rows):
                self._rows = list(rows)
                self._pos = 0
                self.fetchmany_calls = 0

            def fetchmany(self, size):
                self.fetchmany_calls += 1
                chunk = self._rows[self._pos : self._pos + size]
                self._pos += size
                return chunk

        class FakePG:
            def __init__(self, rows):
                self.rows = rows
                self.upserts = []
                self.cursor = None

            def execute(self, sql, params=None):
                if "FROM" in sql and "actions" in sql:
                    self.cursor = StreamingCursor(self.rows)
                    return self.cursor
                if "INSERT INTO" in sql and "routines" in sql:
                    self.upserts.append(json.loads(params["v"]))
                    return None
                raise AssertionError(f"Unexpected SQL: {sql}")

        # 250 distinct people -> 250 clock candidates -> split across 2 upsert batches (200 + 50)
        rows = [
            act(f"person{i}@example.com", "planner_created", START + dt.timedelta(days=1, minutes=i % 60), f"R{i}")
            for i in range(250)
        ]
        pg = FakePG(rows)
        out = ar.mine(pg, START, END)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["acts"], 250)
        self.assertEqual(out["candidates"], 250)
        self.assertGreaterEqual(pg.cursor.fetchmany_calls, 2)
        self.assertEqual([len(batch) for batch in pg.upserts], [200, 50])


def shown(cand, fired=4, acted=4):
    return not ar.is_low_signal_routine({**cand, "status": "candidate", "description": "",
                                         "validated": {"fired": fired, "acted": acted}})


class Kinds(unittest.TestCase):
    def test_a_message_kind_with_a_work_type_is_a_routine_and_a_bare_or_catch_all_one_is_not(self):
        mondays = [START + dt.timedelta(days=7 * w, hours=2) for w in range(12)]
        for key, want in (("mail_sent:reporting", True), ("mail_sent", False),
                          ("mail_sent:other_internal", False), ("teams_sent:shipping_freight", True)):
            rows = [act("p1", key, at) for at in mondays]
            got = [c for c in ar.candidates(rows, START, END) if c["trigger"]["relation"] == "clock"]
            self.assertEqual(len(got), 1)
            self.assertEqual(shown(got[0]), want, key)
            self.assertEqual(got[0]["mined"]["dates"], sorted(d.date().isoformat() for d in mondays))
        self.assertEqual(ar.synthesize_description(got[0] | {"validated": {}}),
                         "Regularly handles sending Teams messages about shipping and freight on Mondays "
                         "(12 times across 12 days).")
        self.assertEqual(ar.routine_title_label("mail_sent:quote_pricing"), "quotes and pricing")

    def test_everyday_work_is_not_a_weekly_routine(self):
        days = [START + dt.timedelta(days=d, hours=2) for d in range(84) if (START + dt.timedelta(days=d)).weekday() < 5]
        rows = [act("p1", "mail_sent:customer_order_intake", at) for at in days]
        got = [c for c in ar.candidates(rows, START, END) if c["trigger"]["relation"] == "clock"][0]
        self.assertGreaterEqual(got["mined"]["p_even"], ar.EVEN_SPREAD_P)
        self.assertFalse(shown(got))
        weekly = [act("p1", "mail_sent:reporting", START + dt.timedelta(days=7 * w + 2, hours=2)) for w in range(12)]
        busy = rows + weekly + [act("p1", "mail_sent:reporting", days[5])]
        got = [c for c in ar.candidates(busy, START, END) if c["kind"] == "mail_sent:reporting"
               and c["trigger"]["relation"] == "clock"][0]
        self.assertLess(got["mined"]["p_even"], ar.EVEN_SPREAD_P)
        self.assertTrue(shown(got))

    def test_a_chain_the_person_usually_follows_is_kept_and_a_coincidence_is_not(self):
        row = {"kind": "mail_sent:purchase_order_to_supplier", "status": "candidate", "description": "",
               "trigger": {"relation": "chain", "event": "act:teams_sent:production_materials_internal"},
               "mined": {"acts": 9, "preceded": 7}, "validated": {"fired": 3, "acted": 2}}
        self.assertFalse(ar.is_low_signal_routine(row))
        self.assertTrue(ar.is_low_signal_routine({**row, "trigger": {"relation": "chain",
                                                                     "event": "act:teams_sent"},
                                                  "kind": "mail_sent"}))
        # once, or in half or fewer of their acts of the kind: not what they usually do
        for preceded in (1, 4):
            self.assertTrue(ar.is_low_signal_routine({**row, "mined": {"acts": 9 if preceded == 1 else 8,
                                                                        "preceded": preceded}}))


class Stored(unittest.TestCase):
    setUpClass = classmethod(base.Matters.setUpClass.__func__)
    setUp = base.Matters.setUp
    biz_tables = base.Matters.biz_tables

    def put(self, key, person, kind, at, rec):
        self.pg.execute("INSERT INTO assist.actions (action_key, person, at, system, kind, fields, attributed_by) "
                        "VALUES (%s, %s, %s, 'sage', %s, %s, 'store_who_field')",
                        (key, person, at, kind, json.dumps({"records": [rec]})))

    def test_mine_stores_every_candidate_updates_a_candidate_and_never_a_live_routine(self):
        for w in range(12):
            self.put(f"a{w}", "p1", "planner_created", START + dt.timedelta(days=1 + 7 * w, hours=3), f"R{w}")
        out = ar.mine(self.pg, START, END)
        self.assertEqual((out["status"], out["clock"]), ("ok", 1))
        row = self.pg.execute("SELECT routine_id, status, mined->>'acts', validated->>'split' FROM assist.routines").fetchall()
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0][1], "candidate")
        self.assertIn("first two thirds", row[0][3])
        self.pg.execute("UPDATE assist.routines SET status = 'live'")
        self.put("a99", "p1", "planner_created", START + dt.timedelta(days=2, hours=3), "R99")
        ar.mine(self.pg, START, END)
        self.assertEqual(self.pg.execute("SELECT status, mined->>'acts' FROM assist.routines").fetchall(),
                         [("live", row[0][2])])                          # a live routine is left alone

    def test_a_sent_message_is_mined_under_its_work_type_and_fires_and_closes_by_it(self):
        from operating.pg.migrate import MIGRATIONS_DIR
        self.pg.execute((MIGRATIONS_DIR / "0104_assist_work_types.sql").read_text(encoding="utf-8"))
        for w in range(12):
            at = START + dt.timedelta(days=7 * w, hours=3)
            handle = f"graph-mail://p1/{w}"
            self.pg.execute("INSERT INTO assist.actions (action_key, person, at, system, kind, message_key, "
                            "fields, attributed_by) VALUES (%s, 'p1', %s, 'mail', 'mail_sent', %s, '{}', "
                            "'store_who_field')", (f"m{w}", at, handle))
            self.pg.execute("INSERT INTO assist.readings (source, message_key, handles, said_at, read_ver, "
                            "summary, status) VALUES ('emails', %s, %s, %s, 2, 'Weekly report sent', 'ok')",
                            (f"k{w}", [handle], at))
            if w != 10:                                   # one message not labelled yet
                self.pg.execute("INSERT INTO assist.work_types VALUES ('emails', %s, 'reporting', 'haiku', 1)",
                                (f"k{w}",))
        ar.mine(self.pg, START, END)
        kinds = dict(self.pg.execute("SELECT kind, (mined->>'acts')::int FROM assist.routines "
                                     "WHERE trigger->>'relation' = 'clock'").fetchall())
        self.assertEqual(kinds, {"mail_sent:reporting": 8})          # the first two thirds: 8 Mondays
        rid = self.pg.execute("SELECT routine_id FROM assist.routines").fetchone()[0]
        self.pg.execute("UPDATE assist.routines SET status = 'live', updated_at = %s WHERE routine_id = %s",
                        (START + dt.timedelta(days=77), rid))
        now = START + dt.timedelta(days=91)
        rows = self.pg.execute(ar._FIRE_CLOCK, {"now": now}).fetchall()
        # the Mondays since it went live: 77 has the labelled act, 84 and 91 have none
        self.assertEqual(sorted(r[3] for r in rows),
                         [(START + dt.timedelta(days=84)).date().isoformat(),
                          (START + dt.timedelta(days=91)).date().isoformat()])


if __name__ == "__main__":
    unittest.main()
