"""Assist matters (``operating.assist_matters``, ASSIST specs 2.3, contract C5) on Postgres:
the migrations' own tables, made-up comms rows, MC and Planner objects, and readings written
as the reading run writes them.

Checked at the boundary: a matter opens only from a reading that names a staff actor (one
per person and thread, the newest reading its basis), an unresolved actor opens nothing and
is counted; the owner's later message or a colleague answering the asker closes it; a new ask
in the thread reopens it; a message gone from the store makes it unverified and the list
says it could not be re-checked; approvals close as decided or superseded; a task closes
when completed and for anyone it was taken from; queue items follow their item; the list
shows the last 14 days and counts the rest; nobody is shown without an opt-in, an
unreadable opt-in journal shows nobody, the owner sees every person's marked "not shown to
staff"; the door decides each item (a matter of the partners' mail reaches only the
owner's door); a role pool's matter reaches its members. 1/10/60: the cycle and the list
take the same number of statements for 1, 10 and 60 threads.

Not here: C7 identity (``record_group`` returns the handle until MODEL lands D1, so the same
order seen in two systems is two matters). Evidence label: isolated-fixture."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from operating import assist_matters as am
from operating import assist_readings as ar
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

NOW = dt.datetime(2026, 11, 23, 15, 0, tzinfo=dt.timezone.utc)
ANN, BOB, CY = "p-ann", "p-bob", "p-cy"           # staff ids (the Entra ids in production)
OUT = "buyer@customer.example"
OWNER_KEY = "plx:owner"


class Counting:
    """The connection with every statement counted (the 1/10/60 case)."""

    def __init__(self, conn):
        self.conn, self.n = conn, 0

    def execute(self, *a, **k):
        self.n += 1
        return self.conn.execute(*a, **k)

    def transaction(self):
        return self.conn.transaction()


class Matters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name, cls.dsn = pg_testdb.create_db()
        cls.addClassCleanup(pg_testdb.drop_db, cls.name)

    def setUp(self):
        self.pg = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(self.pg.close)
        from operating.pg.migrate import MIGRATIONS_DIR
        p = self.pg
        p.execute("DROP SCHEMA IF EXISTS assist CASCADE; DROP SCHEMA IF EXISTS biz CASCADE; "
                  "DROP SCHEMA IF EXISTS ontology CASCADE; CREATE SCHEMA biz; CREATE SCHEMA "
                  "ontology")
        for stmt in ar.ddl() + ar.several():
            p.execute(stmt)
        p.execute((MIGRATIONS_DIR / "0063_assist_work.sql").read_text(encoding="utf-8"))
        self.biz_tables()
        for name in ("0065_assist_api.sql", "0073_assist_items_view_columns.sql",
                     "0076_assist_activity.sql", "0104_assist_work_types.sql",
                     "0119_assist_matter_closed.sql"):
            p.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
        for pid, addr in ((ANN, "ann@ours.example"), (BOB, "bob@ours.example"),
                          (CY, "cy@ours.example")):
            p.execute("INSERT INTO biz.staff VALUES (%s, %s, %s)", (pid, addr, pid))
            p.execute("INSERT INTO biz.mailbox_owners VALUES (%s, %s)", (pid, [addr]))
        self.n = 0

    def biz_tables(self):
        p = self.pg
        p.execute("CREATE TABLE biz.emails (handle text, message_id text, thread text, mailbox "
                  "text, sender text, to_addresses text[], cc_addresses text[], subject text, "
                  "received_at timestamptz, audience_keys text[], rec_marks text[], "
                  "object_ids text[])")
        p.execute("CREATE TABLE biz.teams_messages (handle text, chat text, sender text, "
                  "created_at timestamptz, subject text, audience_keys text[], rec_marks "
                  "text[], object_ids text[])")
        p.execute("CREATE TABLE biz.staff (person_id text, email text, name text)")
        p.execute("CREATE TABLE biz.mailbox_owners (mailbox text, addrs text[])")
        p.execute("CREATE TABLE biz.alerts (rule text, handle text, topic text, concerns text, "
                  "mailbox text, why text, since timestamptz, state text, kind text)")
        p.execute("CREATE TABLE ontology.objects (object_id text, object_type text, "
                  "audience_key text, first_recorded_at text, missing_from_source_since text, native_key text)")
        p.execute("CREATE TABLE ontology.object_values (object_id text, property text, value "
                  "text, markings text, superseded_at text)")

    # ---------------------------------------------------------------- fixture writers

    def mail(self, thread, sender, to, *, box=ANN, at, cc=(), aud=None, marks="[]"):
        self.n += 1
        h = f"mail://{thread}/{self.n}"
        self.pg.execute(
            "INSERT INTO biz.emails VALUES (%s, %s, %s, %s, %s, %s, %s, 'Order 55', %s, %s, %s, "
            "%s)", (h, f"<m{self.n}>", thread, box, sender, list(to), list(cc), at,
                    aud or [f"mail:{box}"], [marks], [f"o:{self.n}"]))
        return h

    def read(self, handle, *, source="emails", thread, actor, at, needs=True, basis="address",
             act_class="reply", summary="Asks for the delivery date", key=None):
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, "
            "read_ver, needs_act, act, act_class, summary, quote, status, actor_person, "
            "actor_basis) VALUES (%s, %s, %s, %s, %s, 2, %s, 'answer them', %s, %s, 'when?', "
            "'ok', %s, %s)", (source, key or handle, [handle], thread, at, needs, act_class,
                              summary, actor, basis))

    def obj(self, oid, otype, aud, **props):
        self.pg.execute("INSERT INTO ontology.objects VALUES (%s, %s, %s, %s, NULL)",
                        (oid, otype, aud, "2026-11-20T10:00:00Z"))
        for k, v in props.items():
            self.pg.execute("INSERT INTO ontology.object_values VALUES (%s, %s, %s, '[]', NULL)",
                            (oid, k, v))

    def cycle(self, pg=None, **kw):
        out = am.cycle(pg or self.pg, now=NOW, environ={}, **kw)
        self.assertEqual(out["status"], "ok", out)
        return out

    def matters(self, kind=None):
        rows = self.pg.execute(
            "SELECT owner_person, kind, subject_key, state, done_reason, verify_note, basis_at "
            "FROM assist.matters WHERE %s::text IS NULL OR kind = %s ORDER BY 1, 3",
            (kind, kind)).fetchall()
        return rows

    def log(self, what):
        return self.pg.execute("SELECT count(*) FROM assist.matter_log WHERE what = %s",
                               (what,)).fetchone()[0]

    @staticmethod
    def everything(items):
        return {i["item_id"] for i in items}

    def later(self, handle, *, thread, sender, at, source="emails", needs=False):
        """A later message's reading in the thread (what the settle judge may read)."""
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, "
            "read_ver, needs_act, act, act_class, summary, quote, status, sender_person, "
            "actor_basis) VALUES (%s, %s, %s, %s, %s, 2, %s, '', 'reply', 'later', '', 'ok', "
            "%s, '')", (source, handle, [handle], thread, at, needs, sender))
        return handle

    def settle(self, settles=(), texts=None, pg=None):
        """The settle judge over the open matters with a stand-in model that settles an item
        when one of its later messages is in ``settles`` (quoting that message's text, which
        ``texts`` gives, else ``text of <key>``); the texts come from ``texts`` instead of the
        store (the door and text loading are tested on the real fixture:
        ``test_assist_readings``)."""
        from operating import assist_settle as st
        texts = texts or {}

        def load(pg, items, covered):
            keys = list({k for it in items for k in [it["basis"], *it["later"]]})
            rows = {(r[0], r[1]): r for r in pg.execute(
                "SELECT source, message_key, said_at, sender_person, from_side FROM assist.readings "
                "WHERE (source, message_key) IN (SELECT * FROM unnest(%s::text[], %s::text[]))",
                ([k[0] for k in keys], [k[1] for k in keys])).fetchall()}
            for it in items:
                def one(k):
                    r = rows.get(tuple(k))
                    return None if r is None else {
                        "said": r[2], "sender_person": r[3], "from_side": r[4] or "", "act": "answer",
                        "summary": "s", "waiting_on": "w", "promise": "p", "key": list(k),
                        "text": texts.get(k[1], f"text of {k[1]}")}
                basis, later = one(it["basis"]), [x for x in map(one, it["later"]) if x]
                if basis is None or not later:
                    it["withheld"] = True
                    continue
                it["message"], it["later_messages"] = basis, later
            return {}

        def judge(batch):
            out = []
            for n, it in enumerate(batch, 1):
                hit = [i for i, x in enumerate(it["later_messages"], 1) if x["key"][1] in settles]
                out.append({"n": n, "settled": bool(hit), "m": hit[0] if hit else 0, "why": "It was done.",
                            "quote": it["later_messages"][hit[0] - 1]["text"] if hit else ""})
            return out
        with mock.patch.object(st, "load", load):
            return st.judge(pg or self.pg, judge, "stand-in", 1)

    # ---------------------------------------------------------------- conversations

    def test_a_reading_naming_a_staff_actor_opens_one_matter_per_person_and_thread(self):
        t0 = NOW - dt.timedelta(hours=5)
        h1 = self.mail("t1", OUT, ["ann@ours.example"], at=t0)
        h2 = self.mail("t1", OUT, ["ann@ours.example"], at=t0 + dt.timedelta(hours=1))
        h3 = self.mail("t2", OUT, ["ann@ours.example", "bob@ours.example"], at=t0)
        self.read(h1, thread="t1", actor=ANN, at=t0)
        self.read(h2, thread="t1", actor=ANN, at=t0 + dt.timedelta(hours=1),
                  summary="Asks again")
        self.read(h3, thread="t2", actor=None, basis="unresolved:2", at=t0)   # two staff match
        h4 = self.mail("t3", OUT, ["ann@ours.example"], at=t0)
        self.read(h4, thread="t3", actor=None, basis="", at=t0)              # an outside actor
        h5 = self.mail("t4", OUT, ["ann@ours.example"], at=t0)
        self.read(h5, thread="t4", actor=ANN, needs=False, at=t0)             # nothing to do
        out = self.cycle()
        self.assertEqual(out["readings"]["actor_unresolved"], 1)
        rows = self.matters("conversation")
        self.assertEqual([(r[0], r[2], r[3]) for r in rows], [(ANN, "t1", "open")])
        self.assertEqual(rows[0][6], t0 + dt.timedelta(hours=1))       # the newest is the basis
        title, srcs = self.pg.execute("SELECT title, sources FROM assist.matters").fetchone()
        self.assertEqual(title, "Asks again")
        self.assertEqual(len(srcs["readings"]), 2)
        # a second cycle changes nothing and logs nothing new
        self.cycle()
        self.assertEqual(self.log("opened"), 1)
        self.assertEqual(self.log("basis_moved"), 0)

    def test_no_matter_is_closed_by_age_and_ancient_readings_are_not_reopened(self):
        """Audit 12-08 F2: a matter with no movement for 30 days was closed as done."""
        old = NOW - dt.timedelta(days=400)
        self.read(self.mail("t-old", OUT, ["ann@ours.example"], at=old), thread="t-old",
                  actor=ANN, at=old)
        self.cycle()
        self.assertEqual(self.matters("conversation"), [])
        recent = NOW - dt.timedelta(days=5)
        self.read(self.mail("t-age", OUT, ["ann@ours.example"], at=recent), thread="t-age",
                  actor=ANN, at=recent)
        self.cycle()
        self.assertEqual([(r[2], r[3]) for r in self.matters("conversation")], [("t-age", "open")])
        # an open Planner task two years old, past its date, is open work too (12-08: tasks
        # were closed as zombies or aged out)
        self.obj("PT-old", "PlannerTask", "meetings:plan:P", title="Renew the permit",
                 assignees=json.dumps([ANN]), created_at="2024-10-01T10:00:00Z",
                 due_at="2024-11-01T10:00:00Z")
        # 35 and 400 days on with no movement: still open (the person closes it)
        for days in (35, 400):
            out = am.cycle(self.pg, now=NOW + dt.timedelta(days=days), environ={})
            self.assertNotIn("aged_out", out)
            self.assertEqual([(r[2], r[3], r[4]) for r in self.matters("conversation")],
                             [("t-age", "open", None)])
            self.assertEqual([(r[2], r[3]) for r in self.matters("task")], [("PT-old", "open")])

    def test_an_open_ask_closes_only_when_two_readings_agree_it_asks_nothing(self):
        """12-02: the rubric changed (cold pitches, invitations, personal mail) and the open
        matters' messages are read again (``reread``). One reading can miss an ask or name
        another person (10 of 44 genuine asks on one re-read), so a matter closes only when a
        second reading, made after the first said so, agrees; a second reading that finds the
        ask keeps it open. A person's reminder to themselves stays theirs."""
        t0 = NOW - dt.timedelta(hours=5)
        hs = {}
        for t in ("pitch", "flip", "own", "real"):
            hs[t] = self.mail(t, OUT, ["ann@ours.example"], at=t0)
            self.read(hs[t], thread=t, actor=ANN, at=t0)
        self.pg.execute("UPDATE assist.readings SET sender_person = %s WHERE message_key = %s",
                        (ANN, hs["own"]))                       # Ann's note to herself
        self.cycle()
        open_now = lambda: {r[2]: r[3:5] for r in self.matters("conversation") if r[0] == ANN}
        self.assertEqual({k: v[0] for k, v in open_now().items()},
                         dict.fromkeys(("pitch", "flip", "own", "real"), "open"))
        self.assertEqual(ar.reread(self.pg), 4)
        self.cycle()                     # marked, not read yet: nothing changes
        self.assertEqual({v[0] for v in open_now().values()}, {"open"})

        def reading(key, needs, actor):
            self.pg.execute("UPDATE assist.readings SET read_ver = %s, needs_act = %s, "
                            "actor_person = %s, read_at = clock_timestamp() "
                            "WHERE message_key = %s", (ar.READ_VER, needs, actor, key))
        reading(hs["pitch"], False, None)
        reading(hs["flip"], True, BOB)    # this reading names someone else
        reading(hs["own"], True, ANN)
        reading(hs["real"], True, ANN)
        self.cycle()                     # one reading says no ask: still open, read again
        self.assertEqual({k: v[0] for k, v in open_now().items()},
                         dict.fromkeys(("pitch", "flip", "own", "real"), "open"))
        due = {k for (k,) in self.pg.execute(
            "SELECT message_key FROM assist.readings WHERE read_ver < %s", (ar.READ_VER,))}
        self.assertEqual(due, {hs["pitch"], hs["flip"]})
        reading(hs["pitch"], False, None)  # the second reading agrees
        reading(hs["flip"], True, ANN)     # the second reading finds Ann's ask
        self.cycle()
        got = open_now()
        self.assertEqual(got["pitch"], ("done", "not_asked_on_two_readings"))
        self.assertEqual(got["flip"], ("open", None))
        # flip's mark was cleared by its asking reading: one later "asks nothing" only marks it
        # again and has it read again, it never closes it alone
        self.cycle()
        reading(hs["flip"], False, None)
        self.cycle()
        self.assertEqual(open_now()["flip"], ("open", None))
        reading(hs["flip"], False, None)
        self.cycle()
        self.assertEqual(open_now()["flip"], ("done", "not_asked_on_two_readings"))
        self.assertEqual(got["own"], ("open", None))
        self.assertEqual(got["real"], ("open", None))

    def test_a_message_asking_several_people_is_on_each_ones_list(self):
        # 12-02 judge: every recall miss was a mail asking several people read as one's
        t0 = NOW - dt.timedelta(hours=3)
        h = self.mail("t9", OUT, ["ann@ours.example", "bob@ours.example"], at=t0)
        self.read(h, thread="t9", actor=ANN, at=t0)
        self.pg.execute("UPDATE assist.readings SET also_persons = %s WHERE message_key = %s", ([BOB], h))
        self.cycle()
        self.assertEqual([(r[0], r[2], r[3]) for r in self.matters("conversation")],
                         [(ANN, "t9", "open"), (BOB, "t9", "open")])
        # Bob's reply settles both (the judge reads it so): Bob's as his own act, Ann's as
        # answered for her in the thread; the reply alone closes nothing (audit 12-08 F3)
        h2 = self.mail("t9", "bob@ours.example", [OUT], box=BOB, at=t0 + dt.timedelta(hours=1))
        self.later(h2, thread="t9", sender=BOB, at=t0 + dt.timedelta(hours=1))
        self.cycle()
        self.assertEqual({r[3] for r in self.matters("conversation")}, {"open"})
        self.settle({h2})
        self.assertEqual([(r[0], r[3], r[4]) for r in self.matters("conversation")],
                         [(ANN, "done", "answered_in_thread"), (BOB, "done", "owner_acted")])

    def test_a_later_message_closes_the_ask_only_when_the_judge_reads_it_as_settling_it(self):
        # 12-02: DHL's thanks for the HS code left Ross's matter open; 12-08 (F3): any later
        # message closed one. Now the judge reads the later message against the ask.
        t0 = NOW - dt.timedelta(hours=4)
        h1 = self.mail("t8", OUT, ["ann@ours.example"], at=t0)
        self.read(h1, thread="t8", actor=ANN, at=t0)
        self.cycle()
        later = t0 + dt.timedelta(hours=1)
        h2 = self.mail("t8", "dhl@carrier.example", [OUT], at=later)
        self.read(h2, thread="t8", actor=None, at=later, needs=False, summary="Thanks for the HS code")
        self.pg.execute("UPDATE assist.readings SET answers_earlier = true WHERE message_key = %s", (h2,))
        self.cycle()
        self.assertEqual([r[3:5] for r in self.matters("conversation")], [("open", None)])  # no rule closes
        out = self.settle(set())                                     # read as not settling it
        self.assertEqual((out["kept_open"], out["closed"]), (1, 0))
        self.assertEqual([r[3:5] for r in self.matters("conversation")], [("open", None)])
        again = self.settle({h2})                       # the same evidence is never judged twice
        self.assertEqual((again["due"], again["judged_already"]), (0, 1))
        h3 = self.mail("t8", "dhl@carrier.example", [OUT], at=later + dt.timedelta(minutes=5))
        self.read(h3, thread="t8", actor=None, at=later + dt.timedelta(minutes=5), needs=False)
        self.settle({h3})                                           # new evidence: judged again
        got = self.matters("conversation")
        self.assertEqual(got[0][3:5], ("done", "answered_later"))
        self.assertIn("It was done.", got[0][5])                    # the reason is kept with it
        # and shown: Assist lists what it closed, with why, through the reader's door
        listed = am.as_items(self.pg, [ANN], shown=True, door=self.everything, now=NOW)
        self.assertEqual(listed["items"], [])
        [shut] = listed["closed"]
        self.assertEqual(shut["closed_reason"], "answered_later")
        self.assertIn("It was done.", shut["closed_why"])
        self.assertEqual(am.as_items(self.pg, [ANN], shown=True, door=lambda items: set(),
                                     now=NOW)["closed"], [])          # the door holds for it too
        self.assertEqual(am.as_items(self.pg, [BOB], shown=True, door=self.everything,
                                     now=NOW)["closed"], [])          # never another person's
        self.assertEqual(self.pg.execute("SELECT count(*) FROM assist.matter_log WHERE what = 'verified' "
                                         "AND detail->>'reason' = 'judged'").fetchone()[0], 2)

    def test_the_several_actors_reread_counts_before_it_marks(self):
        t0 = NOW - dt.timedelta(hours=6)
        h1 = self.mail("t6", OUT, ["ann@ours.example"], at=t0)
        self.read(h1, thread="t6", actor=ANN, at=t0)
        h2 = self.mail("t6", OUT, ["ann@ours.example"], at=t0 + dt.timedelta(hours=1))
        self.read(h2, thread="t6", actor=None, at=t0 + dt.timedelta(hours=1), needs=False)
        h3 = self.mail("t5", OUT, ["ann@ours.example"], at=t0 - dt.timedelta(days=90))
        self.read(h3, thread="t5", actor=None, at=t0 - dt.timedelta(days=90), needs=False)
        self.pg.execute("UPDATE assist.readings SET read_ver = %s", (ar.READ_VER,))
        self.cycle()
        # the open ask's own message (asking, recent) and the later one in its thread; not the old FYI
        self.assertEqual(ar.reread_several(self.pg, 30), {"messages": 2, "model_calls": 1, "dry_run": True})
        self.assertEqual(self.pg.execute("SELECT count(*) FROM assist.readings WHERE read_ver < %s",
                                         (ar.READ_VER,)).fetchone()[0], 0)
        self.assertEqual(ar.reread_several(self.pg, 30, dry_run=False)["marked"], 2)

    def test_the_owner_answering_closes_and_a_new_ask_reopens(self):
        t0 = NOW - dt.timedelta(hours=5)
        h1 = self.mail("t1", OUT, ["ann@ours.example"], at=t0)
        self.read(h1, thread="t1", actor=ANN, at=t0)
        self.cycle()
        h2 = self.mail("t1", "ann@ours.example", [OUT], at=t0 + dt.timedelta(hours=1))   # Ann replied
        self.later(h2, thread="t1", sender=ANN, at=t0 + dt.timedelta(hours=1))
        self.cycle()
        self.settle({h2})
        self.assertEqual([r[3:5] for r in self.matters()], [("done", "owner_acted")])
        h3 = self.mail("t1", OUT, ["ann@ours.example"], at=t0 + dt.timedelta(hours=2))
        self.read(h3, thread="t1", actor=ANN, at=t0 + dt.timedelta(hours=2))
        self.cycle()
        self.assertEqual([r[3:5] for r in self.matters()], [("open", None)])
        self.assertEqual(self.log("basis_moved"), 1)

    def say(self, matter, decision, at=None):
        """What the API writes for a person's word on a matter (its role may append this only)."""
        self.pg.execute("INSERT INTO assist.matter_log (matter_id, what, detail, at) VALUES "
                        "(%s, 'closed', %s, coalesce(%s, now()))",
                        (matter, json.dumps({"by": ["ann"], "decision": decision}), at))

    def test_a_persons_word_closes_or_drops_the_matter_and_an_older_word_closes_nothing(self):
        t0 = NOW - dt.timedelta(hours=5)
        for thread in ("t1", "t2", "t3"):
            self.read(self.mail(thread, OUT, ["ann@ours.example"], at=t0), thread=thread,
                      actor=ANN, at=t0)
        self.cycle()
        ids = {r[2]: self.pg.execute("SELECT matter_id FROM assist.matters WHERE subject_key = %s",
                                     (r[2],)).fetchone()[0] for r in self.matters()}
        self.say(ids["t1"], "accept", at=NOW - dt.timedelta(hours=4))
        self.say(ids["t2"], "reject", at=NOW - dt.timedelta(hours=4))
        self.say(ids["t3"], "accept", at=t0 - dt.timedelta(hours=1))      # before the ask
        out = self.cycle()
        self.assertEqual(out["persons"], {"person_done": 1, "person_dropped": 1})
        self.assertEqual({r[2]: r[3:5] for r in self.matters()},
                         {"t1": ("done", "person_done"), "t2": ("dropped", "person_dropped"),
                          "t3": ("open", None)})
        self.cycle()                                                      # stays closed
        self.assertEqual({r[2]: r[3] for r in self.matters()},
                         {"t1": "done", "t2": "dropped", "t3": "open"})
        self.assertEqual(self.log("closed"), 5)       # three words, two applied, none doubled
        # a newer ask on a closed thread opens it again
        t1 = NOW - dt.timedelta(hours=1)
        self.read(self.mail("t1", OUT, ["ann@ours.example"], at=t1), thread="t1", actor=ANN, at=t1)
        self.cycle()
        self.assertEqual({r[2]: r[3] for r in self.matters()}["t1"], "open")

    def test_a_colleagues_message_closes_it_only_when_the_judge_reads_it_as_settling_it(self):
        t0 = NOW - dt.timedelta(hours=5)
        h1 = self.mail("t1", OUT, ["ann@ours.example"], at=t0)
        self.read(h1, thread="t1", actor=ANN, at=t0)
        h2 = self.mail("t2", OUT, ["ann@ours.example"], at=t0)
        self.read(h2, thread="t2", actor=ANN, at=t0)
        self.cycle()
        # in t2 Bob writes a "+1" (read as not settling it); in t1 Bob answers the asker
        b2 = self.mail("t2", "bob@ours.example", ["other@else.example"], box=BOB,
                       at=t0 + dt.timedelta(hours=1))
        b1 = self.mail("t1", "bob@ours.example", [OUT], box=BOB, at=t0 + dt.timedelta(hours=1))
        for h, t in ((b2, "t2"), (b1, "t1")):
            self.later(h, thread=t, sender=BOB, at=t0 + dt.timedelta(hours=1))
        self.cycle()
        self.settle({b1})
        self.assertEqual([(r[2], r[3], r[4]) for r in self.matters()],
                         [("t1", "done", "answered_in_thread"), ("t2", "open", None)])

    def test_a_settled_verdict_whose_quote_is_not_in_the_message_closes_nothing(self):
        from operating import assist_settle as st
        t0 = NOW - dt.timedelta(hours=5)
        self.read(self.mail("t1", OUT, ["ann@ours.example"], at=t0), thread="t1", actor=ANN, at=t0)
        h = self.mail("t1", OUT, ["ann@ours.example"], at=t0 + dt.timedelta(hours=1))
        self.later(h, thread="t1", sender=None, at=t0 + dt.timedelta(hours=1))
        self.cycle()
        item = {"matter_id": "m", "kind": "wait", "owner": ANN, "basis_at": t0, "evidence": "e",
                "later_messages": [{"text": "I am out of the office until Monday.",
                                    "sender_person": None, "from_side": "outside"}]}
        for got in ({"settled": True, "m": 1, "why": "Answered.", "quote": "Here is the COA"},
                    {"settled": True, "m": 2, "why": "Answered.", "quote": "out of the office"},
                    {"settled": True, "m": 1, "why": "", "quote": "out of the office"},
                    {"settled": "yes"}):
            v, word = st.verdict_of(item, got, "stand-in")
            self.assertFalse(v["settled"], got)
            self.assertIn(word, ("unbound", "no_verdict"))
        out = self.settle({h}, texts={h: "Ok"})        # "Ok" is shorter than a quote may be
        self.assertEqual((out["unbound"], out["closed"]), (1, 0))
        self.assertEqual([r[3] for r in self.matters()], ["open"])

    def test_a_model_that_answers_nothing_closes_nothing_and_says_so(self):
        from operating import assist_settle as st
        t0 = NOW - dt.timedelta(hours=5)
        self.read(self.mail("t1", OUT, ["ann@ours.example"], at=t0), thread="t1", actor=ANN, at=t0)
        h = self.mail("t1", "ann@ours.example", [OUT], at=t0 + dt.timedelta(hours=1))
        self.later(h, thread="t1", sender=ANN, at=t0 + dt.timedelta(hours=1))
        self.cycle()
        with mock.patch.object(st, "load", lambda pg, items, covered: [
                it.update(message={"said": t0, "sender_person": None, "from_side": "", "act": "a",
                                   "summary": "", "waiting_on": "", "promise": "", "text": "x"},
                          later_messages=[{"said": t0, "sender_person": ANN, "from_side": "us",
                                           "text": "Here it is.", "key": ["emails", h]}])
                for it in items] and {}):
            out = st.judge(self.pg, lambda batch: None, "stand-in", 1)
        self.assertEqual((out["status"], out["closed"], out["calls_failed"]), ("failed", 0, 1))
        self.assertEqual([r[3] for r in self.matters()], ["open"])
        self.assertEqual(self.settle({h})["closed"], 1)            # judged when the model answers

    def test_a_moved_basis_or_an_unreadable_later_message_closes_nothing(self):
        t0 = NOW - dt.timedelta(hours=5)
        self.read(self.mail("t1", OUT, ["ann@ours.example"], at=t0), thread="t1", actor=ANN, at=t0)
        self.cycle()
        h = self.mail("t1", "ann@ours.example", [OUT], at=t0 + dt.timedelta(hours=1))   # no reading
        out = self.settle({h})
        self.assertEqual((out["due"], out["closed"]), (0, 0))
        self.later(h, thread="t1", sender=ANN, at=t0 + dt.timedelta(hours=1))
        self.pg.execute("UPDATE assist.readings SET status = 'screened', reason = 'pay_or_hr' "
                        "WHERE message_key = %s", (h,))
        self.assertEqual(self.settle({h})["closed"], 0)
        self.assertEqual([r[3] for r in self.matters()], ["open"])

    def teams_msg(self, chat, n, who, at):
        h = f"teams-chat://{chat}/{n}"
        self.pg.execute("INSERT INTO biz.teams_messages VALUES (%s, %s, %s, %s, NULL, %s, '{[]}', %s)",
                        (h, chat, json.dumps({"id": who, "display_name": who}), at, [f"teams:chat:{chat}"],
                         [f"o:{chat}{n}"]))
        return h

    def test_a_message_brings_its_senders_whole_turn_into_the_evidence(self):
        """Walk 12-01: "Kindly go through these" lost the three links its sender posted seconds before it."""
        t0 = NOW - dt.timedelta(hours=5)
        s = dt.timedelta(seconds=1)
        earlier = self.teams_msg("c9", 1, BOB, t0 - 600 * s)           # 10 minutes before: another turn
        links = [self.teams_msg("c9", n, BOB, t0 - k * s) for n, k in ((2, 30), (3, 28), (4, 10))]
        basis = self.teams_msg("c9", 5, BOB, t0)
        other = self.teams_msg("c9", 6, CY, t0 + 20 * s)
        after = self.teams_msg("c9", 7, BOB, t0 + 40 * s)                # someone else wrote in between
        self.read(basis, source="teams_messages", thread="c9", actor=ANN, at=t0, basis="teams_id")
        self.cycle()
        item = am.as_items(self.pg, [ANN], shown=True, door=self.everything, now=NOW)["items"][0]
        self.assertTrue(set(links + [basis]) <= set(item["citations"]), item["citations"])
        self.assertFalse({earlier, other, after} & set(item["citations"]))
        # the turn is never cut: 60 messages 4 minutes apart (4 hours) come back whole, 1/10/60 alike
        from operating import message_turn
        for n in (1, 10, 60):
            run = [self.teams_msg(f"r{n}", i, BOB, t0 + i * 240 * s) for i in range(n)]
            got = message_turn.turns(self.pg, "biz.teams_messages", [run[n // 2]])
            self.assertEqual([t["handle"] for t in got[run[n // 2]]], run)

    def test_a_teams_turn_closes_when_the_owner_posts_after_it_and_the_judge_reads_it_so(self):
        t0 = NOW - dt.timedelta(hours=5)
        self.pg.execute("INSERT INTO biz.teams_messages VALUES ('teams://c1/1', 'c1', %s, %s, "
                        "NULL, '{teams:chat:c1}', '{[]}', '{o:t1}')",
                        (json.dumps({"id": BOB, "display_name": "Bob"}), t0))
        self.read("teams://c1/1", source="teams_messages", thread="c1", actor=ANN, at=t0,
                  basis="teams_id")
        self.cycle()
        item = am.as_items(self.pg, [ANN], shown=True, door=self.everything,
                           now=NOW)["items"][0]
        self.assertEqual((item["channel"], item["sender"]), ("teams", "Bob"))
        self.pg.execute("INSERT INTO biz.teams_messages VALUES ('teams://c1/2', 'c1', %s, %s, "
                        "NULL, '{teams:chat:c1}', '{[]}', '{o:t2}')",
                        (json.dumps({"id": ANN, "display_name": "Ann"}),
                         t0 + dt.timedelta(minutes=5)))
        self.later("teams://c1/2", source="teams_messages", thread="c1", sender=ANN,
                   at=t0 + dt.timedelta(minutes=5))
        self.cycle()
        self.assertEqual([r[3:5] for r in self.matters()], [("open", None)])
        self.settle({"teams://c1/2"})
        self.assertEqual([r[3:5] for r in self.matters()], [("done", "owner_acted")])

    def test_a_message_gone_from_the_store_is_unverified_and_listed_as_such(self):
        t0 = NOW - dt.timedelta(hours=5)
        h1 = self.mail("t1", OUT, ["ann@ours.example"], at=t0)
        self.read(h1, thread="t1", actor=ANN, at=t0)
        self.cycle()
        self.pg.execute("DELETE FROM biz.emails")
        self.cycle()
        row = self.matters()[0]
        self.assertEqual(row[3], "unverified")
        self.assertIn("no longer in the mail store", row[5])
        got = am.as_items(self.pg, [ANN], shown=True, door=self.everything, now=NOW)
        self.assertEqual(len(got["items"]), 1)
        self.assertIn(am.UNVERIFIED_WORDS, got["items"][0]["note"])
        self.assertEqual(self.log("unverified"), 1)
        self.cycle()                                  # no second log row for the same state
        self.assertEqual(self.log("unverified"), 1)

    # ---------------------------------------------------------------- typed MC / Planner rows

    def test_approvals_open_for_the_approver_and_close_decided_or_superseded(self):
        aud = "mc:live/approvals/P1"
        self.obj("A1", "MCApproval", aud, status="pending", task_id="T1",
                 requested_at="2026-11-17T01:00:00Z", requested_by="cos@ours.example",
                 reason="Merge PR 1 at head a")
        self.obj("A2", "MCApproval", aud, status="pending", task_id="T1",
                 requested_at="2026-11-17T03:00:00Z", requested_by="cos@ours.example",
                 reason="Merge PR 1 at head b")
        self.obj("A3", "MCApproval", aud, status="approved", task_id="T2",
                 requested_at="2026-11-17T03:00:00Z", requested_by="cos@ours.example",
                 reason="done already")
        with mock.patch("operating.autopilot._approvers", return_value=[CY]):
            self.cycle()
            self.assertEqual([(r[0], r[2], r[3]) for r in self.matters("approval")],
                             [(CY, "A2", "open")])
            # A2 decided
            self.pg.execute("UPDATE ontology.object_values SET value = 'approved' WHERE "
                            "object_id = 'A2' AND property = 'status'")
            self.cycle()
        self.assertEqual([r[3:5] for r in self.matters("approval")], [("done", "approval_decided")])

    def test_a_task_opens_for_its_assignee_and_closes_when_done_or_taken_away(self):
        aud = "meetings:plan:P"
        self.obj("PT1", "PlannerTask", aud, title="Send the COA", assignees=json.dumps([ANN]),
                 created_at="2026-11-22T10:00:00Z")
        self.obj("PT2", "PlannerTask", aud, title="Book the truck", assignees=json.dumps([BOB]),
                 created_at="2026-11-22T10:00:00Z")
        self.obj("PT3", "PlannerTask", aud, title="Old", assignees=json.dumps(["p-gone"]),
                 created_at="2026-11-22T10:00:00Z")
        out = self.cycle()
        self.assertEqual(out["tasks"]["assignee_unresolved"], 1)
        self.assertEqual([(r[0], r[2]) for r in self.matters("task")], [(ANN, "PT1"), (BOB, "PT2")])
        self.pg.execute("INSERT INTO ontology.object_values VALUES ('PT1', 'completed_at', "
                        "'2026-11-23T10:00:00Z', '[]', NULL)")
        self.pg.execute("UPDATE ontology.object_values SET value = %s WHERE object_id = 'PT2' "
                        "AND property = 'assignees'", (json.dumps([CY]),))
        self.cycle()
        self.assertEqual([(r[0], r[2], r[3], r[4]) for r in self.matters("task")],
                         [(ANN, "PT1", "done", "task_closed"), (BOB, "PT2", "done", "reassigned"),
                          (CY, "PT2", "open", None)])

    # ---------------------------------------------------------------- the queue

    def queue(self, d):
        path = Path(d) / "autopilot.sqlite"
        q = sqlite3.connect(path)
        q.execute("CREATE TABLE items (item_id TEXT PRIMARY KEY, event_id TEXT, autopilot TEXT, "
                  "owner TEXT, title TEXT, body TEXT, audiences TEXT, markings TEXT, citations "
                  "TEXT, due_at TEXT, created_at TEXT, state TEXT, done_reason TEXT, done_at "
                  "TEXT, prepare_ms INTEGER, latency_s REAL)")
        rows = [("q1", "qc_hold", CY, {"happened": {"object_id": "Batch:1"}}, "open"),
                ("q2", "approval_request", CY, {"happened": {"object_id": "A9",
                                                             "event_type": "approval.requested"}},
                 "open"),
                ("q3", "teams_reply", ANN, {"happened": {"object_id": "o:t1",
                                                         "event_type": "message.received"}},
                 "done")]
        for item, auto, owner, body, state in rows:
            q.execute("INSERT INTO items VALUES (?, 'e', ?, ?, ?, ?, '[\"mc:x\"]', '[]', '[]', "
                      "'2026-11-19T00:00:00Z', '2026-11-18T00:00:00Z', ?, NULL, NULL, 0, 0)",
                      (item, auto, owner, f"title {item}", json.dumps(body), state))
        q.commit()
        q.close()
        return path

    def test_adopt_moves_the_open_items_and_the_first_reverify_decides_them(self):
        self.obj("A9", "MCApproval", "mc:x", status="approved", task_id="T9",
                 requested_at="2026-11-17T01:00:00Z", requested_by="cos@ours.example",
                 reason="r")
        with tempfile.TemporaryDirectory() as d:
            path = self.queue(d)
            with mock.patch("operating.autopilot._approvers", return_value=[CY]):
                out = am.adopt(self.pg, path, now=NOW)
            self.assertEqual((out["items"], out["moved"], out["open"],
                              out["closed_by_first_reverify"]), (2, 2, 1, 1))
            self.assertEqual([(r[1], r[3], r[4]) for r in self.matters()],
                             [("approval", "done", "approval_decided"), ("record", "open", None)])
            # the qc item follows its queue item
            q = sqlite3.connect(path)
            q.execute("UPDATE items SET state = 'done', done_reason = 'batch_released' WHERE "
                      "item_id = 'q1'")
            q.commit()
            q.close()
            self.cycle(queue=path)
        self.assertEqual([(r[1], r[3], r[4]) for r in self.matters()],
                         [("approval", "done", "approval_decided"),
                          ("record", "done", "queue:batch_released")])

    # ---------------------------------------------------------------- lists and doors

    def test_the_list_shows_14_days_counts_the_rest_and_shows_only_the_opted_in(self):
        for n, days in enumerate((1, 3, 20, 25)):
            at = NOW - dt.timedelta(days=days)
            h = self.mail(f"t{n}", OUT, ["ann@ours.example"], at=at)
            self.read(h, thread=f"t{n}", actor=ANN, at=at)
        self.cycle()
        got = am.as_items(self.pg, [ANN], shown=True, door=self.everything, now=NOW)
        self.assertEqual((len(got["items"]), got["older"], got["total"], got["status"]),
                         (2, 2, 4, "ok"))
        # a list read after the cycle stopped says it is stale, and since when (F7)
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=am.STALE_MINUTES + 1)
        stale = am.as_items(self.pg, [ANN], shown=True, door=self.everything, now=later,
                            all_ages=True)
        self.assertEqual((stale["status"], len(stale["items"])), ("stale", 4))
        self.assertIn("last re-checked", stale["reason"])
        everything = am.as_items(self.pg, [ANN], shown=True, door=self.everything,
                                 all_ages=True, now=NOW)
        self.assertEqual((len(everything["items"]), everything["older"]), (4, 0))
        off = am.as_items(self.pg, [ANN], shown=False, door=self.everything, now=NOW)
        self.assertEqual((off["items"], off["status"]), ([], "off"))
        broken = am.as_items(self.pg, [ANN], shown=None, door=self.everything, now=NOW)
        self.assertEqual((broken["status"], broken["reason"]), ("off", am.OPT_IN_UNREADABLE))
        owner = am.as_items(self.pg, [], shown=False, owner_view=True, everyone=True,
                            door=self.everything, now=NOW)
        self.assertEqual(len(owner["items"]), 2)
        self.assertTrue(all("Only you can see this" in i["note"] for i in owner["items"]))
        # the label is its own line, never run into the sentence before it, and a card that
        # is on someone else's list says whose
        for i in owner["items"]:
            first, _, label = i["note"].partition("\n")
            self.assertNotIn("Only you", first)
            self.assertTrue(label.startswith("This is on "), i["note"])
            self.assertIn("list, not yours. Only you can see this.", label)
        # the door's default is nothing
        self.assertEqual(am.as_items(self.pg, [ANN], shown=True, now=NOW)["items"], [])

    def test_owner_card_labels_resolve_staff_names_and_never_leak_raw_ids(self):
        known_uid = "11111111-2222-4333-8444-555555555555"
        email_only_uid = "22222222-3333-4444-8555-666666666666"
        unknown_uid = "99999999-8888-4777-8666-555555555555"
        fallback_uid = "33333333-4444-4555-8666-777777777777"
        self.pg.execute("INSERT INTO biz.staff VALUES (%s, %s, %s)",
                        (known_uid, "pat.mercer@ours.example", "Pat Mercer"))
        self.pg.execute("INSERT INTO biz.staff VALUES (%s, %s, %s)",
                        (email_only_uid, "sam.reed@ours.example", ""))
        t0 = NOW - dt.timedelta(hours=2)
        for tid, uid, addr in (
            ("t-known", known_uid, "pat.mercer@ours.example"),
            ("t-email", email_only_uid, "sam.reed@ours.example"),
            ("t-unknown", unknown_uid, "unknown@ours.example"),
            ("t-fallback", fallback_uid, "fallback@ours.example"),
        ):
            h = self.mail(tid, OUT, [addr], box=uid, at=t0)
            self.read(h, thread=tid, actor=uid, at=t0)
        # Teams message whose sender carries only a raw UUID (no display_name)
        self.pg.execute(
            "INSERT INTO biz.teams_messages VALUES ('teams://c-uid/1', 'c-uid', %s, %s, "
            "NULL, '{teams:chat:c-uid}', '{[]}', '{o:tu1}')",
            (json.dumps({"id": known_uid, "display_name": ""}), t0))
        self.read("teams://c-uid/1", source="teams_messages", thread="c-uid", actor=ANN,
                  at=t0, basis="teams_id")
        self.pg.execute(
            "INSERT INTO biz.teams_messages VALUES ('teams://c-uid/2', 'c-uid2', %s, %s, "
            "NULL, '{teams:chat:c-uid2}', '{[]}', '{o:tu2}')",
            (json.dumps({"id": unknown_uid, "display_name": unknown_uid}), t0))
        self.read("teams://c-uid/2", source="teams_messages", thread="c-uid2", actor=ANN,
                  at=t0, basis="teams_id")
        self.cycle()

        asked_fallback: list[list[str]] = []

        def names_of(oids):
            asked_fallback.append(sorted(oids))
            return {fallback_uid: "Dana Cole", known_uid: "Should Not Override"}

        got = am.as_items(self.pg, [], shown=False, owner_view=True, everyone=True,
                          door=self.everything, names_of=names_of, now=NOW)
        by_owner = {i["owner"]: i for i in got["items"] if i["channel"] == "mail"}
        # Known staff UUID resolves to their display name from biz.staff
        self.assertIn("This is on Pat Mercer's list, not yours. Only you can see this.",
                      by_owner[known_uid]["note"])
        self.assertNotIn(known_uid.lower(), by_owner[known_uid]["note"].lower())
        # Empty display name in biz.staff falls back cleanly to email local part
        self.assertIn("This is on Sam Reed's list, not yours. Only you can see this.",
                      by_owner[email_only_uid]["note"])
        # Unknown raw UUID never leaks raw and uses clean plain English with proper spacing
        self.assertIn("This is on another team member's list, not yours. Only you can see this.",
                      by_owner[unknown_uid]["note"])
        self.assertNotIn(unknown_uid.lower(), by_owner[unknown_uid]["note"].lower())
        self.assertNotIn("not yours.Only", by_owner[unknown_uid]["note"])
        # Caller fallback resolves an id absent from biz.staff without overriding biz.staff
        self.assertIn("This is on Dana Cole's list, not yours. Only you can see this.",
                      by_owner[fallback_uid]["note"])
        self.assertEqual(len(asked_fallback), 1)
        self.assertNotIn(known_uid, asked_fallback[0])
        # Teams sender with raw UUID resolves from biz.staff and never leaks an unknown UUID
        teams = {i["sender"]: i for i in got["items"] if i["channel"] == "teams"}
        self.assertIn("Pat Mercer", teams)
        self.assertIn("", teams)
        self.assertFalse(any(unknown_uid.lower() in s.lower() for s in teams))

    def test_person_label_and_empty_note_spacing(self):
        uid = "99999999-8888-4777-8666-555555555555"
        self.assertEqual(am.person_label(uid, {uid: "Pat Mercer"}), "Pat Mercer")
        self.assertEqual(am.person_label(uid.upper(), {uid: "Pat Mercer"}), "Pat Mercer")
        self.assertEqual(am.person_label(uid, {}), "another team member")
        self.assertEqual(am.person_label(f"tenant:{uid}", {}), "another team member")
        self.assertEqual(am.person_label(f"Person:graph_mail.people:{{\"person_key\":\"{uid}\"}}", {}),
                         "another team member")
        self.assertEqual(am.person_label("graph-mail://box/1", {}), "another team member")
        self.assertEqual(am.person_label("pool:quality", {}), "the Quality team")
        self.assertEqual(am.person_label("tenant:alex", {}), "Alex")
        self.assertEqual(am.person_label(uid, {uid: uid}), "another team member")
        # Empty base note still separates the quiet label with a newline and keeps sentence spacing
        row = {
            "matter_id": "m" * 24, "owner_person": uid, "kind": "conversation",
            "source": None, "sender": None, "tsender": None, "subject": "Subj",
            "title": "Title", "quote": "", "detail": "", "next_act": "",
            "plan": None, "plan_status": "none", "plan_reason": "", "plan_at": None,
            "requested_at": None, "basis_at": NOW, "due_at": None, "touched_at": None,
            "state": "open", "verified_at": NOW, "verify_note": "", "legacy_item_id": None,
            "sources": {}, "audiences": [], "markings": [], "handles": [],
        }
        item = am.item_of(row, mark_unshown=True, theirs=True, names={}, now=NOW)
        first, sep, label = item["note"].partition("\n")
        self.assertEqual((first, sep), ("", "\n"))
        self.assertEqual(label,
                         "This is on another team member's list, not yours. Only you can see this.")

    def test_the_api_role_reads_the_list_view_and_appends_log_rows_only(self):
        """As plx_api (not a superuser): the list's view and log appends, nothing else of
        the schema (the readings' text and the matters table stay out of its reach)."""
        from operating.pg.migrate import MIGRATIONS_DIR
        if not self.pg.execute("SELECT 1 FROM pg_roles WHERE rolname = 'plx_api'").fetchone():
            try:
                self.pg.execute("CREATE ROLE plx_api NOLOGIN")
            except psycopg.errors.DuplicateObject:
                pass
        self.pg.execute("GRANT USAGE ON SCHEMA biz TO plx_api; GRANT SELECT ON ALL TABLES IN "
                        "SCHEMA biz TO plx_api")
        self.pg.execute("DROP VIEW assist.matter_items")        # as a fresh database has none
        for f in ("0063_assist_work.sql", "0065_assist_api.sql",
                  "0073_assist_items_view_columns.sql", "0076_assist_activity.sql",
                  "0119_assist_matter_closed.sql"):   # their grants, role present
            self.pg.execute((MIGRATIONS_DIR / f).read_text(encoding="utf-8"))
        t0 = NOW - dt.timedelta(hours=1)
        h = self.mail("t1", OUT, ["ann@ours.example"], at=t0)
        self.read(h, thread="t1", actor=ANN, at=t0)
        self.cycle()
        with psycopg.connect(self.dsn, autocommit=True) as api:
            api.execute("SET ROLE plx_api")
            got = am.as_items(api, [ANN], shown=True, door=self.everything, now=NOW)
            self.assertEqual(len(got["items"]), 1)
            api.execute("INSERT INTO assist.matter_log (matter_id, what) VALUES (%s, "
                        "'requested')", (got["items"][0]["item_id"],))
            for table in ("assist.matters", "assist.readings", "assist.matter_log"):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=table):
                    api.execute(f"SELECT count(*) FROM {table}")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                api.execute("UPDATE assist.matters SET state = 'done'")

    def test_migration_0065_is_the_modules_ddl(self):
        from operating.pg.migrate import MIGRATIONS_DIR
        text = (MIGRATIONS_DIR / "0065_assist_api.sql").read_text(encoding="utf-8")
        self.assertTrue(all(stmt in text for stmt in am.items_view_ddl()))
        later = (MIGRATIONS_DIR / "0073_assist_items_view_columns.sql").read_text(encoding="utf-8")
        self.assertIn(am.items_view_ddl(True)[0], later)
        newest = (MIGRATIONS_DIR / "0076_assist_activity.sql").read_text(encoding="utf-8")
        self.assertIn(am.items_view_ddl(2)[0], newest)

    def test_the_list_view_is_made_without_the_comms_views_and_filled_in_once_they_exist(self):
        p = self.pg
        p.execute("DROP VIEW assist.matter_items; ALTER TABLE biz.emails RENAME TO emails_away; "
                  "ALTER TABLE biz.teams_messages RENAME TO teams_away")
        from operating.pg.migrate import MIGRATIONS_DIR
        p.execute((MIGRATIONS_DIR / "0065_assist_api.sql").read_text(encoding="utf-8"))
        self.assertEqual(am.ensure_items_view(p), "no_biz")
        self.assertEqual(p.execute("SELECT count(*) FROM assist.matter_items").fetchone()[0], 0)
        p.execute("ALTER TABLE biz.emails_away RENAME TO emails; ALTER TABLE biz.teams_away "
                  "RENAME TO teams_messages")
        t0 = NOW - dt.timedelta(hours=5)
        self.read(self.mail("t1", OUT, ["ann@ours.example"], at=t0), thread="t1", actor=ANN, at=t0)
        self.cycle()                                      # the cycle makes the full view
        self.assertEqual(p.execute("SELECT sender FROM assist.matter_items").fetchone()[0], OUT)

    def test_shown_to_is_an_own_opt_in_or_the_draft_file_and_fails_closed(self):
        rows = [{"event": "opt_in", "person": "ann@ours.example", "by": "ann@ours.example",
                 "workflow": "mail_thread", "on": True, "at": "2026-11-20T00:00:00Z"},
                {"event": "opt_in", "person": "bob@ours.example", "by": "ann@ours.example",
                 "workflow": "mail_thread", "on": True, "at": "2026-11-20T00:00:00Z"}]
        self.assertTrue(am.shown_to([ANN, "ann@ours.example"], rows=rows, draft={}))
        self.assertFalse(am.shown_to([BOB, "bob@ours.example"], rows=rows, draft={}))  # not by Bob
        self.assertTrue(am.shown_to([BOB, "bob@ours.example"], rows=rows,
                                    draft={"bob@ours.example": ["mail_thread"]}))
        paused = rows + [{"event": "opt_in_paused", "person": "ann@ours.example",
                          "by": "ann@ours.example", "paused": True,
                          "at": "2026-11-21T00:00:00Z"}]
        self.assertFalse(am.shown_to([ANN, "ann@ours.example"], rows=paused, draft={}))
        self.assertIsNone(am.shown_to([ANN], rows=None, draft={}))

    def test_each_reader_sees_only_what_their_door_gives_and_partner_mail_only_the_owner(self):
        t0 = NOW - dt.timedelta(hours=5)
        h1 = self.mail("t1", OUT, ["ann@ours.example"], at=t0)
        self.read(h1, thread="t1", actor=ANN, at=t0)
        h2 = self.mail("t2", OUT, ["ann@ours.example"], at=t0, aud=[OWNER_KEY])  # partner mail
        self.read(h2, thread="t2", actor=ANN, at=t0)
        h3 = self.mail("t3", OUT, ["ann@ours.example"], at=t0, marks='["finance"]')
        self.read(h3, thread="t3", actor=ANN, at=t0)
        self.cycle()

        def door(keys, held):     # the API's check: every audience key and marking held
            return lambda items: {i["item_id"] for i in items if set(i["audiences"]) <= keys
                                  and set(i["markings"]) <= held and i["citations"]}
        staff = door({f"mail:{ANN}"}, set())
        lead = door({f"mail:{ANN}"}, {"finance"})
        owner = door({f"mail:{ANN}", OWNER_KEY}, {"finance"})
        subj = lambda got: sorted(i["item_id"] for i in got["items"])   # noqa: E731
        ids = {t: am.matter_id(ANN, "conversation", t) for t in ("t1", "t2", "t3")}
        self.assertEqual(subj(am.as_items(self.pg, [ANN], shown=True, door=staff, now=NOW)),
                         sorted([ids["t1"]]))
        self.assertEqual(subj(am.as_items(self.pg, [ANN], shown=True, door=lead, now=NOW)),
                         sorted([ids["t1"], ids["t3"]]))
        self.assertEqual(subj(am.as_items(self.pg, [ANN], shown=True, door=owner, now=NOW)),
                         sorted(ids.values()))
        # every reading's handle is cited, so the door decides the message itself
        item = am.as_items(self.pg, [ANN], shown=True, door=owner, now=NOW)["items"][0]
        self.assertTrue(item["citations"])

    def test_a_role_pool_matter_reaches_each_member(self):
        self.pg.execute(
            "INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, sources, "
            "basis_at, title, audiences) VALUES (%s, 'pool:quality', 'record', 'b1', '{}', %s, "
            "'Batch on hold', '[\"mc:x\"]')", (am.matter_id("pool:quality", "record", "b1"), NOW))
        for member in (ANN, BOB):
            got = am.as_items(self.pg, [member, "pool:quality"], shown=True,
                              door=self.everything, now=NOW)
            self.assertEqual([i["summary"] for i in got["items"]], ["Batch on hold"])

    def test_qc_hold_reroute_moves_non_qa_matters_to_quality_pool_idempotently(self):
        # who does quality work is the autopilot roster's, from what people did (owner 12-08:
        # people, not boxes); the directory's departments and titles below decide nothing
        import tempfile
        from unittest import mock as _mock
        roles = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump({"roles": {"quality": ["u-ali"]}}, roles)
        roles.close()
        self.addCleanup(os.unlink, roles.name)
        patcher = _mock.patch.dict("os.environ", {"PLX_AUTOPILOT_ROLES_FILE": roles.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pg.execute("ALTER TABLE biz.staff ADD COLUMN department text, ADD COLUMN title text")
        self.pg.execute(
            "INSERT INTO biz.staff (person_id, email, name, department, title) VALUES "
            "('u-theo', 'theo@petrasoap.com', 'Theo Park', 'Production', 'Software Engineer'),"
            "('u-vince', 'vince@petrasoap.com', 'Vince Alton', 'IT', 'CEO'),"
            "('u-ali', 'ali@petrasoap.com', 'Ali Torabi', 'QA/QC', 'QA/QC Manager')"
        )
        # Seed misrouted open qc_hold matters on Theo and Vince (as audited in production)
        for owner, subj in (("u-theo", "qc-b1"), ("u-vince", "qc-b1"), ("u-theo", "qc-b2")):
            self.pg.execute(
                "INSERT INTO assist.matters (matter_id, owner_person, kind, subject_key, sources, "
                "basis_at, title, detail, next_act, audiences) VALUES (%s, %s, 'record', %s, %s, "
                "%s, 'Batch on QC hold', 'qc_hold', 'ask_person', '[\"mc:x\"]')",
                (am.matter_id(owner, "record", subj), owner, subj,
                 json.dumps({"autopilot": "qc_hold", "records": [subj]}), NOW),
            )
        first = am.reroute_qc_hold_matters(self.pg)
        self.assertEqual(first, {"closed": 3, "rerouted": 2})
        # Second call is a clean idempotent no-op
        self.assertEqual(am.reroute_qc_hold_matters(self.pg), {"rerouted": 0, "closed": 0})
        rows = self.matters("record")
        by_owner = {(r[0], r[2]): (r[3], r[4]) for r in rows}
        self.assertEqual(by_owner[("u-theo", "qc-b1")], ("done", "misrouted_role"))
        self.assertEqual(by_owner[("u-vince", "qc-b1")], ("done", "misrouted_role"))
        self.assertEqual(by_owner[("pool:quality", "qc-b1")], ("open", None))
        self.assertEqual(by_owner[("pool:quality", "qc-b2")], ("open", None))
        # QA/QC staff automatically receive pool:quality items; Theo sees none
        ali_items = am.as_items(self.pg, ["u-ali"], shown=True, door=self.everything, now=NOW)
        self.assertEqual(len(ali_items["items"]), 2)
        theo_items = am.as_items(self.pg, ["u-theo"], shown=True, door=self.everything, now=NOW)
        self.assertEqual(theo_items["items"], [])

    def test_one_on_one_teams_backfill_and_cross_channel_replies_as_evidence(self):
        vince = "29e05178-1111-4222-8333-444444444444"
        theo = "55555555-6666-4777-8888-999999999999"
        self.pg.execute("ALTER TABLE biz.teams_messages ADD COLUMN chat_type text, "
                        "ADD COLUMN member_ids text[], ADD COLUMN addresses text[], "
                        "ADD COLUMN said text")
        for pid, addr, name in (
            (vince, "vince@petrasoap.com", "Vince Alton"),
            (theo, "theo@petrasoap.com", "Theo Park"),
        ):
            self.pg.execute("INSERT INTO biz.staff VALUES (%s, %s, %s)", (pid, addr, name))
            self.pg.execute("INSERT INTO biz.mailbox_owners VALUES (%s, %s)", (pid, [addr]))

        chat_id = f"19:{vince}_{theo}@unq.gbl.spaces"
        enc_handle = f"teams-chat://19%3A{vince}_{theo}%40unq.gbl.spaces/m-1352"
        t_mail = NOW - dt.timedelta(hours=3)
        t_unrelated = NOW - dt.timedelta(hours=2, minutes=45)
        t_reply = NOW - dt.timedelta(hours=2, minutes=30)
        t_vince_teams = NOW - dt.timedelta(hours=2)

        # 13:10 ET: Vince emails Theo about Workbench instant Teams updates
        h_mail = "mail://t-wb/1"
        self.pg.execute(
            "INSERT INTO biz.emails VALUES (%s, '<wb-1>', 't-wb', %s, 'vince@petrasoap.com', "
            "ARRAY['theo@petrasoap.com'], '{}', "
            "'Workbench instant Teams updates: notification endpoint setup', %s, "
            "ARRAY['mail:' || %s], '{[]}', '{o:wb1}')",
            (h_mail, theo, t_mail, theo),
        )
        self.read(h_mail, thread="t-wb", actor=theo, at=t_mail,
                  summary="Set up Workbench instant Teams notification endpoint")

        # Another unrelated email from Vince stays open if Theo only talks about Workbench
        h_other = "mail://t-lunch/1"
        self.pg.execute(
            "INSERT INTO biz.emails VALUES (%s, '<l-1>', 't-lunch', %s, 'vince@petrasoap.com', "
            "ARRAY['theo@petrasoap.com'], '{}', 'Warehouse racking vendor quote', %s, "
            "ARRAY['mail:' || %s], '{[]}', '{o:l1}')",
            (h_other, theo, t_mail, theo),
        )
        self.read(h_other, thread="t-lunch", actor=theo, at=t_mail,
                  summary="Review warehouse racking vendor quote")

        # 13:15 ET: Theo sends an unrelated Teams note to Vince -> neither email should close
        self.pg.execute(
            "INSERT INTO biz.teams_messages (handle, chat, sender, created_at, subject, "
            "audience_keys, rec_marks, object_ids, chat_type, member_ids, addresses, said) "
            "VALUES ('teams://c/1', %s, %s, %s, NULL, '{teams:chat:c}', '{[]}', '{o:t0}', "
            "'oneOnOne', %s, %s, 'Hi Vince, grabbing coffee in 5 minutes')",
            (chat_id, json.dumps({"id": theo, "display_name": "Theo Park"}), t_unrelated,
             [vince, theo], ["vince@petrasoap.com", "theo@petrasoap.com"]),
        )
        self.cycle()
        states = {r[2]: r[3] for r in self.matters("conversation")}
        self.assertEqual(states["t-wb"], "open")
        self.assertEqual(states["t-lunch"], "open")

        # 13:30 ET: Theo replies to Vince on 1:1 Teams about the Workbench webhook endpoint
        self.pg.execute(
            "INSERT INTO biz.teams_messages (handle, chat, sender, created_at, subject, "
            "audience_keys, rec_marks, object_ids, chat_type, member_ids, addresses, said) "
            "VALUES ('teams://c/2', %s, %s, %s, NULL, '{teams:chat:c}', '{[]}', '{o:t1}', "
            "'oneOnOne', %s, %s, 'Hi Vince, quick updates: Instant Teams webhook endpoint is live')",
            (chat_id, json.dumps({"id": theo, "display_name": "Theo Park"}), t_reply,
             [vince, theo], ["vince@petrasoap.com", "theo@petrasoap.com"]),
        )
        # 13:52 ET: Vince replies back on Teams; its reading had actor_person NULL (the bug)
        self.pg.execute(
            "INSERT INTO biz.teams_messages (handle, chat, sender, created_at, subject, "
            "audience_keys, rec_marks, object_ids, chat_type, member_ids, addresses, said) "
            "VALUES (%s, %s, %s, %s, NULL, '{teams:chat:c}', '{[]}', '{o:t2}', "
            "'oneOnOne', %s, %s, 'Two things need your attention: Workbench can now send email')",
            (enc_handle, chat_id, json.dumps({"id": vince.upper(), "display_name": "Vince Alton"}),
             t_vince_teams, [vince, theo], ["vince@petrasoap.com", "theo@petrasoap.com"]),
        )
        self.read(enc_handle, source="teams_messages", thread=chat_id, actor=None, basis="",
                  at=t_vince_teams, summary="Two things need your attention on Workbench email")
        out = self.cycle()
        self.assertEqual(out["readings"]["teams_1on1_resolved"], 1)
        # Theo's Teams messages to Vince after the mails are evidence for both of Vince's mails
        # to him (paired by who, never by shared words: audit 12-08 F3); nothing closes by them
        ids = {r[2]: r[0] for r in self.pg.execute(
            "SELECT matter_id, owner_person, subject_key FROM assist.matters").fetchall()}
        ev = am.cross_channel_evidence(self.pg)
        self.assertEqual(ev[ids["t-wb"]], [("teams_messages", "teams://c/1"),
                                           ("teams_messages", "teams://c/2")])
        self.assertEqual(ev[ids["t-lunch"]], ev[ids["t-wb"]])
        by_subj = {r[2]: (r[0], r[3], r[4]) for r in self.matters("conversation")}
        self.assertEqual(by_subj["t-wb"], (theo, "open", None))
        # the judge reads Theo's reply as settling the Workbench mail only: that one closes
        self.later("teams://c/2", source="teams_messages", thread=chat_id, sender=theo, at=t_reply)
        self.settle({"teams://c/2"}, texts={})
        by_subj = {r[2]: (r[0], r[3], r[4]) for r in self.matters("conversation")}
        self.assertEqual(by_subj["t-wb"], (theo, "done", "owner_acted"))

        # Reverse direction: Theo emails Vince directly referencing Workbench email -> closes Teams matter
        self.pg.execute(
            "INSERT INTO biz.emails VALUES ('mail://t-wb-re/1', '<wb-re>', 't-wb-re', %s, "
            "'theo@petrasoap.com', ARRAY['vince@petrasoap.com'], '{}', "
            "'Re: Workbench email attention items completed', %s, ARRAY['mail:' || %s], "
            "'{[]}', '{o:wb2}')",
            (theo, t_vince_teams + dt.timedelta(minutes=10), theo),
        )
        self.cycle()
        ev = am.cross_channel_evidence(self.pg)
        self.assertEqual(ev[ids[chat_id]], [("emails", "<wb-re>")])
        by_subj2 = {r[2]: (r[0], r[3], r[4]) for r in self.matters("conversation")}
        self.assertEqual(by_subj2[chat_id], (theo, "open", None))

    def test_item_of_keeps_task_matters_as_todo_never_reply(self):
        row = {
            "matter_id": "t" * 24, "owner_person": ANN, "kind": "task",
            "source": None, "sender": None, "tsender": None, "subject": "TASK-3601",
            "title": "Finish TASK-3601 migration", "quote": "", "detail": "Mission Control task TASK-3601",
            "next_act": "ask_person",
            "plan": {"prepared": {"draft": {"body": "Status update draft"}}},
            "plan_status": "ready", "plan_reason": "", "plan_at": NOW,
            "requested_at": None, "basis_at": NOW, "due_at": NOW, "touched_at": None,
            "state": "open", "verified_at": NOW, "verify_note": "", "legacy_item_id": None,
            "sources": {"records": ["MCTask:3601"]}, "audiences": [], "markings": [], "handles": [],
        }
        item = am.item_of(row, now=NOW)
        self.assertEqual(item["kind"], "todo")

    def test_a_failed_draft_keeps_the_items_own_words_and_says_failed_as_its_state(self):
        """12-05 walk (Home, Needs you): "Get Ricardo to expand the data access" read "Could
        not prepare a draft for this item..." as its text. The item says what is asked; the
        failure is its typed plan_status, which the list shows beside it with a way to ask
        again. An item with no words of its own still says why nothing is prepared."""
        row = {
            "matter_id": "f" * 24, "owner_person": ANN, "kind": "conversation",
            "source": "teams", "sender": None, "tsender": None, "subject": "chat-1",
            "title": "Get Ricardo to expand the data access",
            "quote": "", "detail": "You said you would ask Ricardo for read access to the new mailbox",
            "next_act": "reply", "plan": {}, "plan_status": "failed",
            "plan_reason": "check_dropped: not enough verified detail", "plan_at": NOW,
            "requested_at": None, "basis_at": NOW, "due_at": None, "touched_at": None,
            "state": "open", "verified_at": NOW, "verify_note": "", "legacy_item_id": None,
            "sources": {}, "audiences": [], "markings": [], "handles": [],
        }
        item = am.item_of(row, now=NOW)
        self.assertEqual(item["note"], "You said you would ask Ricardo for read access to the new mailbox")
        self.assertNotIn("Could not prepare", item["note"])
        self.assertEqual(item["plan_status"], "failed")       # the failure is not silent
        bare = am.item_of({**row, "detail": "", "next_act": ""}, now=NOW)
        self.assertEqual(bare["note"], am.DRAFT_FAILED_NOTE)
        self.assertEqual(bare["plan_status"], "failed")

    def test_only_a_stated_due_date_is_a_conversations_due_date(self):
        """12-02 walk: an ask whose message named no date read "Overdue 6 d" (the matter stored
        said_at + 1 day, and kept it when a later message moved the basis). A due date is stored
        only when a reading of the matter states one (due by the end of that business day); rows
        holding anything else are cleared by the cycle; a stated one is kept."""
        t0 = NOW - dt.timedelta(days=3)
        for t in ("dated", "undated", "stale", "history"):
            self.read(self.mail(t, OUT, ["ann@ours.example"], at=t0), thread=t, actor=ANN, at=t0)
        self.pg.execute("UPDATE assist.readings SET due = '2026-11-30' WHERE message_key LIKE 'mail://dated/%'")
        self.pg.execute("UPDATE assist.readings SET due = '2026-11-10' WHERE message_key LIKE 'mail://history/%'")
        self.cycle()
        due = lambda: {r[0]: r[1] for r in self.pg.execute(
            "SELECT subject_key, due_at FROM assist.matters WHERE kind = 'conversation'").fetchall()}
        got = due()
        self.assertEqual(got["dated"], dt.datetime(2026, 12, 1, 5, 0, tzinfo=dt.timezone.utc))  # Nov 30, end of day (ET)
        self.assertIsNone(got["undated"])
        self.assertIsNone(got["history"])        # a date before the message itself is history, not a due date
        # a row written before the fix (a placeholder, left behind by a later basis) is cleared; the stated one is not
        self.pg.execute("UPDATE assist.matters SET due_at = basis_at - interval '20 hours' WHERE subject_key = 'stale'")
        self.pg.execute("UPDATE assist.matters SET due_at = basis_at + interval '1 day' WHERE subject_key = 'undated'")
        out = self.cycle()
        self.assertEqual(out["unstated_dues_cleared"], 2)
        again = due()
        self.assertEqual((again["dated"], again["stale"], again["undated"], again["history"]),
                         (got["dated"], None, None, None))
        self.assertEqual(self.cycle()["unstated_dues_cleared"], 0)       # idempotent

    def test_a_matter_whose_quoted_message_is_the_owners_names_the_other_person_never_the_owner(self):
        """12-02 walk: a peer's ask (where the quoted message was the owner's own earlier line in
        their one-to-one chat) showed the owner as the person. The person is who the one-to-one
        chat is with; where that cannot be told (a group chat, a person the directory does not
        name) the row names nobody, never the owner."""
        owner, peer = "11111111-2222-4333-8444-555555555555", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        chat = f"teams-chat://19%3A{owner}_{peer}%40unq.gbl.spaces/1790272837930@c7f-1"
        row = {"matter_id": "c" * 24, "owner_person": owner, "kind": "conversation", "counterpart": "",
               "source": "teams_messages", "sender": None, "subject": "",
               "tsender": json.dumps({"display_name": "Alex Rivera", "id": owner, "kind": "user"}),
               "title": "Jordan asks Alex and Morgan to choose the key model", "quote": "Can you add the app?",
               "detail": "", "next_act": "ask_person", "plan": {}, "plan_status": "none", "plan_reason": "",
               "plan_at": None, "requested_at": None, "basis_at": NOW, "due_at": None, "touched_at": None,
               "state": "open", "verified_at": NOW, "verify_note": "", "legacy_item_id": None,
               "sources": {}, "audiences": [], "markings": [], "handles": [chat]}
        names = {owner: "Alex Rivera", peer: "Jordan Patel"}
        got = am.item_of(row, names=names, now=NOW)
        self.assertEqual((got["sender"], got["message_mine"]), ("Jordan Patel", True))
        self.assertEqual(am.item_of(row, names={owner: "Alex Rivera"}, now=NOW)["sender"], "")   # not named: nobody
        group = {**row, "handles": [chat, "teams-chat://19%3Aabc%40thread.v2/1@c7f-2"]}
        self.assertEqual(am.item_of(group, names=names, now=NOW)["sender"], "")
        theirs = {**row, "tsender": json.dumps({"display_name": "Jordan Patel", "id": peer, "kind": "user"})}
        got = am.item_of(theirs, names=names, now=NOW)
        self.assertEqual((got["sender"], got["message_mine"]), ("Jordan Patel", False))

    def test_the_quoted_message_is_attributed_to_who_wrote_it(self):
        """Walk 12-01: the owner's own Teams line showed as "What they wrote" from the person waited on."""
        base = {"matter_id": "w" * 24, "owner_person": ANN, "kind": "wait", "counterpart": "Stephen",
                "subject": "", "title": "Waiting for Stephen's answers", "quote": "whats the address of your place?",
                "detail": "", "next_act": "", "plan": {}, "plan_status": "none", "plan_reason": "", "plan_at": None,
                "requested_at": None, "basis_at": NOW, "due_at": NOW, "touched_at": None, "state": "open",
                "verified_at": NOW, "verify_note": "", "legacy_item_id": None, "sources": {}, "audiences": [],
                "markings": [], "handles": []}
        teams = {**base, "source": "teams_messages", "sender": None,
                 "tsender": json.dumps({"display_name": "Ann Example", "id": ANN.upper(), "kind": "user"})}
        item = am.item_of(teams, now=NOW)
        self.assertEqual((item["sender"], item["message_from"], item["message_mine"]),
                         ("Stephen", "Ann Example", True))
        other = {**teams, "kind": "conversation",
                 "tsender": json.dumps({"display_name": "Stephen", "id": "stephen-oid", "kind": "user"})}
        self.assertIs(am.item_of(other, now=NOW)["message_mine"], False)
        addresses = {"ann@ours.example": frozenset({ANN.lower()}),
                     "shared@ours.example": frozenset({ANN.lower(), BOB.lower()})}
        mail = {**base, "kind": "conversation", "source": "emails", "tsender": None}
        for sender, mine in (("Ann@Ours.example", True), ("buyer@supplier.example", False),
                             ("shared@ours.example", None)):     # a shared box: not known, never guessed
            got = am.item_of({**mail, "sender": sender}, addresses=addresses, now=NOW)
            self.assertIs(got["message_mine"], mine, sender)

    def test_the_true20_check_samples_shown_peoples_matters_and_needs_hand_verdicts(self):
        import contextlib
        import io
        from operating import assist_checks as ac
        t0 = NOW - dt.timedelta(hours=1)
        for t, who in (("t1", ANN), ("t2", BOB)):
            h = self.mail(t, OUT, [f"{who[2:]}@ours.example"], at=t0)
            self.read(h, thread=t, actor=who, at=t0)
        self.cycle()
        with tempfile.TemporaryDirectory() as d:
            journal = Path(d) / "autopilot-write" / "autopilot-writes" / "audit.jsonl"
            journal.parent.mkdir(parents=True)
            from operating.card_actions import Journal
            with Journal(journal).locked() as held:        # the journal's own hash chain
                held.append({"event": "opt_in", "person": "ann@ours.example",
                             "by": "ann@ours.example", "workflow": "mail_thread",
                             "on": True, "at": "2026-11-20T00:00:00Z"})
            labels = Path(d) / "labels.jsonl"
            labels.write_text(json.dumps({"matter_id": am.matter_id(ANN, "conversation", "t1"),
                                          "true": True}) + "\n")
            for lab, rc_want in ((None, 2), (labels, 1)):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), \
                        mock.patch("operating.autopilot_engine.load_draft", return_value={}):
                    rc, _ = ac.as3_true20(self.pg, state=Path(d), labels=lab)
                last = out.getvalue().strip().splitlines()[-1]
                self.assertEqual(rc, rc_want, last)
            # Bob is not shown: only Ann's one matter is drawn; 1 of 1 true, short of 20
            self.assertTrue(last.startswith("as3_true20 1/1 fail"), last)
            self.assertIn("only 1 open matters", last)

    # ---------------------------------------------------------------- 1 / 10 / 60

    def test_statements_do_not_grow_with_the_number_of_threads(self):
        counts, seconds = {}, {}
        for n in (1, 10, 60):
            self.setUp()
            replies = set()
            for i in range(n):
                at = NOW - dt.timedelta(hours=1, minutes=i)
                h = self.mail(f"t{i}", OUT, ["ann@ours.example"], at=at)
                self.read(h, thread=f"t{i}", actor=ANN, at=at)
                if i % 2:
                    r = self.mail(f"t{i}", "ann@ours.example", [OUT], at=at + dt.timedelta(minutes=1))
                    self.later(r, thread=f"t{i}", sender=ANN, at=at + dt.timedelta(minutes=1))
                    replies.add(r)
            pg = Counting(self.pg)
            started = time.monotonic()
            self.cycle(pg)
            judged = self.settle(replies)      # every reply read as settling its thread
            self.assertEqual((judged["due"], judged["closed"]), (n // 2, n // 2))
            self.cycle(pg)
            got = am.as_items(pg, [ANN], shown=True, door=self.everything, now=NOW)
            seconds[n] = time.monotonic() - started
            counts[n] = pg.n
            self.assertEqual(len(got["items"]), n - n // 2)
        self.assertEqual(counts[1], counts[10])
        self.assertEqual(counts[1], counts[60])
        self.assertLess(seconds[60], 3 * seconds[1] + 1.0, seconds)

    def test_agent_teams_messages_not_backfilled(self):
        # 2) Agent-authored self-notification in 1:1 Teams chat is never assigned to the other user
        h_agent = "teams://m-agent"
        chat = f"19:{ANN}_{BOB}@unq.gbl.spaces"
        self.pg.execute(
            "INSERT INTO biz.teams_messages (handle, chat, sender, created_at, audience_keys, rec_marks) "
            "VALUES (%s, %s, %s, %s, ARRAY['teams:c1'], ARRAY['[]'])",
            (h_agent, chat, json.dumps({"id": ANN, "display_name": "Ann"}), NOW - dt.timedelta(hours=1)),
        )
        self.pg.execute(
            "INSERT INTO assist.readings (source, message_key, handles, thread_key, said_at, read_ver, "
            "needs_act, act, act_class, summary, quote, status, sender_person, actor_person, actor_basis) "
            "VALUES ('teams_messages', %s, %s, %s, %s, 2, true, 'Review', 'reply', "
            "'Agent reports two things need your attention', 'Two things need your attention', "
            "'ok', %s, NULL, '')",
            (h_agent, [h_agent], chat, NOW - dt.timedelta(hours=1), ANN),
        )
        updated = am._backfill_one_on_one_teams_actors(self.pg)
        self.assertEqual(updated, 0)
        actor = self.pg.execute(
            "SELECT actor_person FROM assist.readings WHERE message_key = %s", (h_agent,)
        ).fetchone()[0]
        self.assertIsNone(actor)


if __name__ == "__main__":
    unittest.main()
