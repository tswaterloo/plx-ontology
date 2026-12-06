"""``customers_waiting`` and ``customers_reply_unknown`` (one definition,
``operating.mail_conversations``): a conversation is every mailbox's copy of its messages, so
an answer in any mailbox answers it; a conversation only mailboxes with no mail we sent
captured hold is "reply unknown", not waiting. Each figure is worked out by hand below.
isolated-fixture."""
from __future__ import annotations

import unittest

from operator_api import charts
from operator_api import insights as ins
from operating import measures
from operating.tests import pg_testdb

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

S = "cw_fixture"
OUR = "plx.example"
# person id (the mailbox), address; "m3" and "m5" never sent anything we captured
STAFF = [("m1", "a@plx.example"), ("m2", "b@plx.example"), ("m3", "c@plx.example"),
         ("m4", "d@plx.example"), ("m5", "e@plx.example")]
# message id, mailbox, thread (that mailbox's own conversation id), sender, days ago, customer
MAIL = [
    # every mailbox that sent something: a mail sent by its owner
    ("s1", "m1", "ts1", "a@plx.example", 20, None), ("s2", "m2", "ts2", "b@plx.example", 20, None),
    ("s4", "m4", "ts4", "d@plx.example", 20, None),
    # Alpha: asked in m1 and m2 under different thread ids; m2's owner answered in m2 only
    ("a1", "m1", "ta1", "x@alpha.example", 4, "c_alpha"), ("a1", "m2", "ta2", "x@alpha.example", 4, "c_alpha"),
    ("a2", "m2", "ta2", "b@plx.example", 3, None),
    # Beta: asked in m1 and m2, nobody answered; both mailboxes hold mail we sent
    ("b1", "m1", "tb1", "y@beta.example", 5, "c_beta"), ("b1", "m2", "tb2", "y@beta.example", 5, "c_beta"),
    # Gamma: asked in m3 only (m3 holds nothing we sent): the answer would not show
    ("g1", "m3", "tg1", "z@gamma.example", 6, "c_gamma"),
    # Delta: a chase reached m2 and m4 (the first ask reached m1 and m2); m4's owner answered
    # in m4 only: answered through two links
    ("d1", "m1", "td1", "w@delta.example", 8, "c_delta"), ("d1", "m2", "td2", "w@delta.example", 8, "c_delta"),
    ("d2", "m2", "td2", "w@delta.example", 7, "c_delta"), ("d2", "m4", "td4", "w@delta.example", 7, "c_delta"),
    ("d3", "m4", "td4", "d@plx.example", 6, None),
    # Epsilon: asked in m1 and m3, no answer: m1 holds mail we sent, so it is waiting
    ("e1", "m1", "te1", "v@eps.example", 4, "c_eps"), ("e1", "m3", "te3", "v@eps.example", 4, "c_eps"),
    # Zeta: asked in m5 only, no mail we sent there, and a later colleague note: answered
    ("z1", "m5", "tz5", "u@zeta.example", 4, "c_zeta"), ("z2", "m5", "tz5", "c@plx.example", 3, None),
    # Eta: asked 2 hours ago (not yet a day): in no list
    ("h1", "m1", "th1", "t@eta.example", 0.08, "c_eta"),
    # Theta: the asker is one of our own domains: not a customer
    ("t1", "m1", "tt1", "a@plx.example", 4, "c_theta"),
    # Iota: no request found in it by the reading: not counted
    ("i1", "m1", "ti1", "q@iota.example", 4, "c_iota"),
]
# the model's reading is joined on whichever copy of the message it was made on
FINDINGS = [("m1/a1", "request"), ("m2/b1", "request"), ("m3/g1", "complaint"),
            ("m4/d2", "request"), ("m3/e1", "request"), ("m5/z1", "request"),
            ("m1/h1", "request"), ("m1/t1", "request")]
CUSTOMERS = ["alpha", "beta", "gamma", "delta", "eps", "zeta", "eta", "theta", "iota"]


def spec(sid: str) -> ins.Spec:
    return next(s for s in ins.builtin() if s.id == sid)


@unittest.skipIf(psycopg is None, "psycopg not installed")
class CustomerConversations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db, cls.dsn = pg_testdb.create_db()
        with psycopg.connect(cls.dsn) as pg:
            pg.execute(f"CREATE SCHEMA {S}")
            pg.execute(f"CREATE TABLE {S}.staff (email text, person_id text)")
            pg.execute(f"CREATE TABLE {S}.email_copies (message_id text, mailbox text, "
                       "thread text, sender text, received_at timestamptz, customers text[], "
                       "subject text, is_bulk boolean, bulk_sender boolean, "
                       "owner_replied_at timestamptz, "
                       "sender_domain text GENERATED ALWAYS AS (split_part(sender, '@', 2)) STORED, "
                       "handle text GENERATED ALWAYS AS (mailbox || '/' || message_id) STORED)")
            pg.execute(f"CREATE TABLE {S}.comms_findings (handle text, kind text, summary text, "
                       "said_at timestamptz)")
            pg.execute(f"CREATE TABLE {S}.customers (handle text, name text, chain text, "
                       "customer_code text)")
            for pid, addr in STAFF:
                pg.execute(f"INSERT INTO {S}.staff VALUES (%s, %s)", (addr, pid))
            for mid, box, thread, sender, days, cust in MAIL:
                pg.execute(f"INSERT INTO {S}.email_copies (message_id, mailbox, thread, sender, "
                           "received_at, customers, subject, is_bulk, bulk_sender) VALUES (%s, %s, "
                           "%s, %s, now() - make_interval(secs => %s), %s, 'Hello', false, false)",
                           (mid, box, thread, sender, days * 86400,
                            [cust] if cust else []))
            for handle, kind in FINDINGS:
                pg.execute(f"INSERT INTO {S}.comms_findings VALUES (%s, %s, %s, now())",
                           (handle, kind, f"ask {handle}"))
            for n in CUSTOMERS:
                pg.execute(f"INSERT INTO {S}.customers VALUES (%s, %s, NULL, %s)",
                           (f"c_{n}", n.capitalize(), n.upper()))

    @classmethod
    def tearDownClass(cls):
        pg_testdb.drop_db(cls.db)

    def run_tile(self, sid: str, extra: str = "") -> tuple[list[str], list[list]]:
        s = spec(sid)
        with psycopg.connect(self.dsn) as pg:
            pg.execute(f"SET search_path = {S}")
            cur = pg.execute(s.sql)
            cols = [d.name for d in cur.description]
            rows = [list(r) for r in cur.fetchall()]
        charts.build(s.chart, cols, [[None if v is None else str(v) for v in r] for r in rows],
                     title=s.title)
        return cols, rows

    def by(self, sid: str, count: str) -> dict:
        cols, rows = self.run_tile(sid)
        return {r[0]: r[cols.index(count)] for r in rows}

    def test_an_answer_from_any_mailbox_answers_the_conversation(self):
        got = self.by("customers_waiting", "threads_waiting")
        # Alpha (answered in m2) and Delta (answered in m4, two links away) are not waiting;
        # per mailbox each would have counted
        self.assertNotIn("Alpha", got)
        self.assertNotIn("Delta", got)
        self.assertEqual(got, {"Beta": 1, "Eps": 1})

    def test_a_conversation_no_mailbox_could_show_an_answer_for_is_reply_unknown(self):
        waiting = self.by("customers_waiting", "threads_waiting")
        unknown = self.by("customers_reply_unknown", "threads_reply_unknown")
        self.assertNotIn("Gamma", waiting)
        self.assertEqual(unknown, {"Gamma": 1})
        _, rows = self.run_tile("customers_reply_unknown")
        self.assertIn("no mail we sent", rows[0][4])

    def test_the_two_tiles_never_overlap_and_leave_out_what_is_not_a_request(self):
        names = set(self.by("customers_waiting", "threads_waiting")) | set(
            self.by("customers_reply_unknown", "threads_reply_unknown"))
        # Eta is under a day, Theta is our own domain, Iota has no reading, Zeta was answered
        self.assertEqual(names, {"Beta", "Eps", "Gamma"})

    def test_mailboxes_count_only_the_conversations_still_waiting(self):
        cols, rows = self.run_tile("customers_waiting")
        got = {r[0]: r[cols.index("people_waited_on")] for r in rows}
        self.assertEqual(got, {"Beta": 2, "Eps": 2})

    def test_a_reading_made_on_another_copy_still_counts(self):
        # Beta's reading is on m2's copy; the conversation's latest copy is m1's or m2's
        self.assertIn("Beta", self.by("customers_waiting", "threads_waiting"))

    def test_both_tiles_read_the_one_shared_definition(self):
        from operating.mail_conversations import customer_conversations_sql
        shared = measures.fill(customer_conversations_sql())
        for sid in ("customers_waiting", "customers_reply_unknown"):
            self.assertIn(shared, spec(sid).sql, sid)
            self.assertNotIn("{customer_conversations}", spec(sid).sql)


if __name__ == "__main__":
    unittest.main()
