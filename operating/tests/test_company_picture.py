"""The company picture (``operating.company_picture``, ``operating.pg.picture_views``; owner
Option C, 12-17), checked at its boundaries:

* the checker: an op naming an id the call was not given is refused (and logged), never matched
  to something else; a claim placed twice, ended by an older claim, a merge into itself or into a
  topic merged in the same reply, a split of claims not in the topic, an unknown op, an
  unreadable reply: refused; a new claim no op placed is said, never dropped;
* the fold over the mail parity fixture's real readings and door (three mailboxes, the finance
  owner excluded, bulk senders of 1, 10 and 60 messages): every ok reading is taken in exactly
  once (N=1/10/60 exact), placed by a stand-in model; a refused op is logged and its claim placed
  the next run; a run its day share stopped is ``deferred`` with the claims left counted, and the
  next run places them; the measured cost and tokens are kept per run;
* the views as each reader's plx.sql reads them: a claim exactly when the reader's own mail view
  shows its source (a reader of one mailbox sees nothing of another's); a topic's words only
  when the reader may read every claim they were written from, else NULL and withheld; a link
  only when every claim it cites is theirs, its words to a full reader only; a restricted claim
  to a full reader only, never its words; the tables themselves read by no reader role.

Evidence label: injected-transport (no network, made-up ids and addresses; the model is a
stand-in)."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
import re
import threading
import unittest
from unittest import mock

from operating import alert_judge as aj
from operating import company_picture as cp
from operating.tests import test_assist_readings as tar
from operating.tests import test_biz_comms as tbc
from operating.tests import test_table_mail_parity as tmp

setUpModule = tbc.setUpModule
tearDownModule = tbc.tearDownModule

_NEW = re.compile(r"^(c\d+) \[[^\]]*?(?: thread (h\d+))?\] (.*)$")
_OLD = re.compile(r"^  (k\d+) \[[^\]]*?(?: thread (h\d+))?\]")
_TOPIC = re.compile(r"^(T\d+) ")


class StandIn:
    """A stand-in model. Placement: each new claim joins the shown topic holding a claim of its
    thread, else one new topic per thread; ``refuse_first``: the first call also attaches its
    first claim to a topic it was not given and links to a person it was not given. Words: the
    title is the first claim's words. Every reply states its cost and tokens."""

    def __init__(self, refuse_first: bool = False, cost: str = "0.01") -> None:
        self.refuse_first, self.cost = refuse_first, cost
        self.calls, self.prompts, self.lock = 0, [], threading.Lock()

    def reply(self, body: dict) -> dict:
        return {"result": json.dumps(body), "total_cost_usd": float(self.cost),
                "usage": {"input_tokens": 100, "output_tokens": 20}}

    def __call__(self, system: str, prompt: str) -> dict:
        with self.lock:
            self.calls += 1
            first = self.calls == 1
            self.prompts.append((system, prompt))
        if system == cp.STATE_SYSTEM:
            first_claim = next(line for line in prompt.splitlines() if line.startswith("- "))
            return self.reply({"title": "About " + first_claim.split("] ", 1)[1][:60],
                               "state": "What the claims say."})
        if system != cp.PLACE_SYSTEM:
            raise AssertionError("an unexpected call")
        topic_of_thread: dict[str, str] = {}
        current = None
        new: list[tuple[str, str]] = []
        for line in prompt.splitlines():
            m = _NEW.match(line)
            if m:
                new.append((m.group(1), m.group(2) or m.group(1)))
                continue
            t = _TOPIC.match(line)
            if t:
                current = t.group(1)
                continue
            k = _OLD.match(line)
            if k and k.group(2) and current:
                topic_of_thread.setdefault(k.group(2), current)
        ops, opened = [], {}
        for n, (cid, thread) in enumerate(new):
            if self.refuse_first and first and n == 0:
                ops.append({"op": "attach", "claim": cid, "topic": "T999"})
                ops.append({"op": "link", "topic": "T999", "to": "p999", "relation": "x",
                            "why": "x", "claims": [cid]})
                continue
            if thread in topic_of_thread:
                ops.append({"op": "attach", "claim": cid, "topic": topic_of_thread[thread]})
            elif thread in opened:
                ops.append({"op": "attach", "claim": cid, "topic": opened[thread]})
            else:
                opened[thread] = f"N{len(opened) + 1}"
                ops.append({"op": "new", "topic": opened[thread], "claims": [cid]})
        return self.reply({"ops": ops})


def _given(**kw):
    """A ``Given`` of two new claims, one older claim of topic T1, one person, one record."""
    t0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    c1 = cp.Claim("c_new1", "emails", "m1", ["h1"], t0 + dt.timedelta(days=2))
    c2 = cp.Claim("c_new2", "emails", "m2", ["h2"], t0 + dt.timedelta(days=2))
    k1 = cp.Claim("c_old1", "emails", "m0", ["h0"], t0, topic_id="t_one")
    g = cp.Given(new={"c1": c1, "c2": c2}, old={"k1": k1},
                 topics={"T1": "t_one", "T2": "t_two"}, people={"p1": "person-1"},
                 records={"r1": "record-1"})
    return g


class Checker(unittest.TestCase):
    def check(self, ops):
        return cp.check(json.dumps({"ops": ops}), _given())

    def test_ids_it_was_not_given_are_refused_never_matched(self):
        ok, bad, unplaced = self.check([
            {"op": "attach", "claim": "c1", "topic": "T9"},
            {"op": "attach", "claim": "c9", "topic": "T1"},
            {"op": "link", "topic": "T1", "to": "p7", "claims": ["c2"]},
            {"op": "link", "topic": "T1", "to": "r1", "claims": ["k9"]},
            {"op": "end", "claim": "k1", "by": "c7"},
            {"op": "fade", "topic": "N1"},
            {"op": "relabel", "topic": "T1"}])
        self.assertEqual(ok, [])
        self.assertEqual(len(bad), 7)
        self.assertTrue(all(b.refused for b in bad))
        self.assertEqual({c.claim_id for c in unplaced}, {"c_new1", "c_new2"})

    def test_what_holds_is_kept_in_stored_ids(self):
        ok, bad, unplaced = self.check([
            {"op": "attach", "claim": "c1", "topic": "T1"},
            {"op": "new", "topic": "N1", "claims": ["c2"]},
            {"op": "end", "claim": "k1", "by": "c1", "why": "replaced"},
            {"op": "link", "topic": "N1", "to": "p1", "relation": "led by", "claims": ["c2"]},
            {"op": "merge", "topic": "T2", "into": "T1", "why": "same"}])
        self.assertEqual((bad, unplaced), ([], []))
        self.assertEqual([(o.op, o.topic, o.claims, o.target) for o in ok], [
            ("attach", "t_one", ["c_new1"], None), ("new", "N1", ["c_new2"], None),
            ("end", None, ["c_old1"], "c_new1"), ("link", "N1", ["c_new2"], "person-1"),
            ("merge", "t_two", [], "t_one")])

    def test_inconsistent_ops_are_refused(self):
        ok, bad, unplaced = self.check([
            {"op": "attach", "claim": "c1", "topic": "T1"},
            {"op": "leave", "claim": "c1", "why": "twice"},             # placed twice
            {"op": "end", "claim": "c1", "by": "k1"},                    # ended by an older one
            {"op": "end", "claim": "k1", "by": "k1"},                    # by itself
            {"op": "merge", "topic": "T1", "into": "T1"},                # into itself
            {"op": "merge", "topic": "T2", "into": "T1"},
            {"op": "merge", "topic": "T1", "into": "T2"},                # into one merged now
            {"op": "split", "topic": "T2", "into": "N1", "claims": ["k1"]},   # not its claim
            {"op": "new", "topic": "N1", "claims": []},                  # no claim
            {"op": "state", "topic": "T1", "title": "x", "state": "y"}])  # words: not here
        self.assertEqual([o.op for o in ok], ["attach", "merge"])
        self.assertEqual(len(bad), 8)
        self.assertEqual([c.claim_id for c in unplaced], ["c_new2"])

    def test_an_unreadable_reply_places_nothing_and_says_so(self):
        for text in ("no json here", json.dumps({"ops": "x"}), json.dumps([1])):
            ok, bad, unplaced = cp.check(text, _given())
            self.assertEqual(ok, [])
            self.assertEqual(len(bad), 1)
            self.assertEqual(len(unplaced), 2)

    def test_a_run_stops_at_its_share_of_the_day(self):
        now = dt.datetime(2026, 12, 17, 20, 0, tzinfo=dt.timezone.utc)   # 3 PM ET
        share, runs = aj.share_of(Decimal("9"), Decimal("3"), now, cp.RUN_MINUTES)
        self.assertEqual(runs, 9)
        books = cp.Books(aj.Budget(run_cap=Decimal("9"), day_cap=Decimal("9"),
                                   day_spent=Decimal("3"), share=share, runs_left=runs), "m")
        model = StandIn(cost="0.5")
        books.ask(model, cp.STATE_SYSTEM, "- [x] one")
        books.ask(model, cp.STATE_SYSTEM, "- [x] two")
        with self.assertRaises(aj.CeilingReached):
            books.ask(model, cp.STATE_SYSTEM, "- [x] three")
        self.assertEqual((books.calls, books.cost, books.tokens_in, books.tokens_out),
                         (2, Decimal("1.0"), 200, 40))

    def test_unknown_settings_fail_closed(self):
        for env in ({cp.PAGE_CLAIMS_ENV: "many"}, {cp.PAGE_CLAIMS_ENV: "0"},
                    {cp.PAGE_CHARS_ENV: "-5"}):
            with self.assertRaises(ValueError):
                cp.settings(env)
        with self.assertRaises(ValueError):
            cp._usd({cp.DAY_USD_ENV: "lots"}, cp.DAY_USD_ENV, cp.DEFAULT_DAY_USD)


class PictureThroughTheDoor(unittest.TestCase):
    """The fold and the views over the readings fixture's real door."""

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        from operating.pg import picture_views
        tar.ReadingsThroughTheDoor.setUpClass.__func__(cls)
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            for name in ("0150_meeting_items.sql", "0155_company_picture.sql"):
                pg.execute((MIGRATIONS_DIR / name).read_text(encoding="utf-8"))
        cls.fold_env = {**tmp.EXCLUDED_B, cp.PAGE_CLAIMS_ENV: "7", cp.WORKERS_ENV: "3"}
        # 1: the stream position set, a run whose share allows two calls: deferred
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            cp._set_mark(pg, "readings", "2000-01-01T00:00:00+00:00")
        cls.model = StandIn(refuse_first=True)
        tight = aj.Budget(run_cap=Decimal("0.015"), day_cap=Decimal("15"))
        cls.first = cp.fold(cls.dsn, call=cls.model, environ=cls.fold_env, budget=tight)
        # 2: the rest, within a day's ceiling
        cls.rest = cp.backfill(cls.dsn, 3650, call=cls.model, environ=cls.fold_env,
                               budget=aj.Budget(run_cap=Decimal("15"), day_cap=Decimal("15")))
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            cls.views = picture_views.install(pg)

    @classmethod
    def tearDownClass(cls):
        tar.ReadingsThroughTheDoor.tearDownClass.__func__(cls)

    tool = tbc.EmailsThroughTheDoor.tool
    sql = tbc.EmailsThroughTheDoor.sql
    handles = tbc.EmailsThroughTheDoor.handles
    pg = tar.ReadingsThroughTheDoor.pg

    def rows(self, actor, sql, full=False):
        from operating import ontology_tools_sql as ts
        with mock.patch.object(ts, "_transcript_reader",
                               return_value={"full": full, "ids": []}):
            out = self.sql(actor, sql)
        self.assertFalse(out["truncated"])
        return [[tbc._cell(c) for c in r["cells"]] for r in out["rows"]]

    # ------------------------------------------------------------------ the fold
    def test_every_ok_reading_is_taken_in_once_and_placed(self):
        want = {(s, k) for s, k in self.pg().execute(
            "SELECT source, message_key FROM assist.readings WHERE status = 'ok' AND "
            "summary <> ''").fetchall()}
        self.assertTrue(want)
        got = self.pg().execute("SELECT source, source_key, topic_id, placed_at IS NOT NULL "
                                "FROM picture.claims").fetchall()
        self.assertEqual({(s, k) for s, k, _t, _p in got}, want)
        self.assertEqual(len(got), len(want))                  # once each
        self.assertTrue(all(t and p for _s, _k, t, p in got))  # every one placed in a topic
        self.assertEqual(self.rest["status"], "ok")
        again = cp.fold(self.dsn, call=StandIn(), environ=self.fold_env,
                        budget=aj.Budget(run_cap=Decimal("1"), day_cap=Decimal("1")))
        self.assertEqual((again["take_in"]["readings"]["new"], again["due"], again["calls"]),
                         (0, 0, 0))

    def test_senders_of_1_10_60_messages_are_claims_exactly(self):
        def per_bulk(table, key):
            return dict(self.pg().execute(
                f"SELECT split_part(e.subject, ' ', 2), count(DISTINCT x.{key}) FROM {table} x "
                "JOIN biz.emails e ON e.handle = ANY(x.handles) WHERE e.subject LIKE 'Bulk %%' "
                + ("AND x.status = 'ok' AND x.summary <> '' " if table == "assist.readings"
                   else "") + "GROUP BY 1").fetchall())
        self.assertEqual(per_bulk("picture.claims", "source_key"),
                         per_bulk("assist.readings", "message_key"))

    def test_a_run_its_share_stopped_is_deferred_and_the_next_places_the_rest(self):
        self.assertEqual(self.first["status"], "deferred")
        self.assertIn("ceiling", self.first["reason"])
        self.assertGreater(self.first["left"], 0)
        runs = self.pg().execute(
            "SELECT status, calls, tokens_in, tokens_out, cost_usd FROM picture.runs WHERE "
            "kind IN ('fold', 'backfill') ORDER BY started_at").fetchall()
        self.assertEqual(runs[0][0], "deferred")
        self.assertEqual(runs[0][1], 2)
        for status, calls, tin, tout, cost in runs:
            self.assertEqual((tin, tout, cost), (100 * calls, 20 * calls,
                                                 Decimal("0.01") * calls))
        left = self.pg().execute("SELECT count(*) FROM picture.claims WHERE placed_at IS NULL"
                                 ).fetchone()[0]
        self.assertEqual(left, 0)

    def test_a_refused_op_is_logged_and_its_claim_placed_next_run(self):
        refused = self.pg().execute("SELECT op, refused, claims FROM picture.ops WHERE refused "
                                    "IS NOT NULL ORDER BY op_id").fetchall()
        self.assertEqual([r[0] for r in refused], ["attach", "link"])
        self.assertTrue(all("given" in r[1] for r in refused))
        tries = self.pg().execute("SELECT max(tries) FROM picture.claims").fetchone()[0]
        self.assertEqual(tries, 1)
        with self.assertRaises(Exception):        # the decisions log is append-only
            self.pg().execute("UPDATE picture.ops SET refused = NULL")

    def test_every_topic_has_words_written_from_its_own_claims(self):
        rows = self.pg().execute(
            "SELECT t.topic_id, t.title, t.basis, ARRAY(SELECT c.claim_id FROM picture.claims "
            "c WHERE c.topic_id = t.topic_id ORDER BY 1) FROM picture.topics t WHERE "
            "t.merged_into IS NULL").fetchall()
        self.assertTrue(rows)
        for tid, title, basis, claims in rows:
            self.assertTrue(title, tid)
            self.assertEqual(sorted(basis), list(claims), tid)
        # the word calls saw one topic's claims, never the index or another topic's
        for system, prompt in self.model.prompts:
            if system == cp.STATE_SYSTEM:
                self.assertNotIn("TOPICS", prompt)
        self.assertEqual(cp.stale_topics(self.pg()), [])

    def test_no_address_handle_or_stored_id_reaches_the_model(self):
        handles = [h for (hs,) in self.pg().execute("SELECT handles FROM picture.claims")
                   for h in hs]
        ids = [r[0] for r in self.pg().execute(
            "SELECT claim_id FROM picture.claims UNION SELECT topic_id FROM picture.topics")]
        for _system, prompt in self.model.prompts:
            self.assertNotIn("@", prompt)
            for h in handles[:50] + ids[:50]:
                self.assertNotIn(h, prompt)

    # ------------------------------------------------------------------ the views
    def test_each_reader_sees_exactly_the_claims_of_mail_they_read(self):
        self.assertEqual(self.views["status"], "ok", self.views)
        claims = self.pg().execute("SELECT claim_id, handles FROM picture.claims").fetchall()
        counts = []
        for actor in tbc.READERS:
            with self.subTest(actor=sorted(actor.principals)):
                mine = self.handles(actor)
                want = sorted(c for c, hs in claims if set(hs) & mine)
                got = sorted(r[0] for r in self.rows(actor, "SELECT claim_id FROM "
                                                     "picture_claims"))
                self.assertEqual(got, want)
                counts.append(len(got))
        self.assertLess(counts[0], counts[-1])

    def test_a_reader_of_one_mailbox_sees_nothing_of_anothers(self):
        """The access probe: every claim the narrow reader (the orders mailbox) sees has a
        copy in a mailbox they read; every claim whose copies are only in other mailboxes,
        and every topic made only of such claims, is absent."""
        narrow = self.handles(tmp.NARROW)
        theirs = self.pg().execute("SELECT claim_id, topic_id, handles FROM picture.claims"
                                   ).fetchall()
        others = {c for c, _t, hs in theirs if not set(hs) & narrow}
        self.assertTrue(others)
        seen = {r[0] for r in self.rows(tmp.NARROW, "SELECT claim_id FROM picture_claims")}
        self.assertEqual(seen & others, set())
        only_others = {t for t in {t for _c, t, _h in theirs}
                       if all(c in others for c, tt, _h in theirs if tt == t)}
        topics = {r[0] for r in self.rows(tmp.NARROW, "SELECT topic_id FROM picture_topics")}
        self.assertTrue(only_others)
        self.assertEqual(topics & only_others, set())
        texts = [r[0] for r in self.rows(tmp.NARROW, "SELECT text FROM picture_claims")]
        self.assertTrue(texts and all(texts))

    def test_words_show_only_to_a_reader_of_every_claim_behind_them(self):
        pg = self.pg()
        narrow, mid = self.handles(tmp.NARROW), self.handles(tmp.MID)
        claims = pg.execute("SELECT claim_id, handles, said_at FROM picture.claims ORDER BY "
                            "claim_id").fetchall()
        n = next(c for c in claims if set(c[1]) & narrow)
        m = next(c for c in claims if set(c[1]) & mid and not set(c[1]) & narrow)
        for cid, src in (("x_n", n), ("x_m", m)):
            pg.execute("INSERT INTO picture.claims (claim_id, source, source_key, handles, "
                       "said_at, run_id, topic_id, placed_at) SELECT %s, source, source_key || "
                       "'#copy', handles, said_at, 'test', NULL, now() FROM picture.claims WHERE "
                       "claim_id = %s", (cid, src[0]))
        for tid, members, title in (("x_mine", ["x_n"], "Only orders"),
                                    ("x_mixed", ["x_n", "x_m"], "Orders and sales")):
            pg.execute("INSERT INTO picture.topics (topic_id, opened_at, last_evidence_at, title, "
                       "state, basis, state_at, run_id) VALUES (%s, now(), now(), %s, 'state', "
                       "%s, now(), 'test')", (tid, title, members))
        pg.execute("UPDATE picture.claims SET topic_id = 'x_mine' WHERE claim_id = 'x_n'")
        pg.execute("UPDATE picture.claims SET topic_id = 'x_mixed' WHERE claim_id = 'x_m'")
        pg.execute("UPDATE picture.topics SET basis = ARRAY['x_n', 'x_m'] WHERE topic_id = "
                   "'x_mixed'")
        pg.execute("INSERT INTO picture.links (link_id, topic_id, target_kind, target, relation, "
                   "reason, claims, run_id) VALUES ('x_l1', 'x_mine', 'topic', 'x_mixed', "
                   "'feeds', 'why', ARRAY['x_n', 'x_m'], 'test'), ('x_l2', 'x_mine', 'person', "
                   "'person-1', 'led by', 'why', ARRAY['x_n'], 'test')")
        q = ("SELECT topic_id, title, state, array_to_string(withheld, ',') FROM picture_topics "
             "WHERE topic_id LIKE 'x_%' ORDER BY topic_id")
        # the narrow reader: x_mixed is not theirs at all (its one claim is the sales box's)
        self.assertEqual(self.rows(tmp.NARROW, q),
                         [["x_mine", "Only orders", "state", ""]])
        self.assertEqual(self.rows(tmp.MID, q), [["x_mine", "Only orders", "state", ""],
                                                  ["x_mixed", "Orders and sales", "state", ""]])
        # a basis claim they cannot read: the words withheld, the topic still theirs
        pg.execute("UPDATE picture.topics SET basis = ARRAY['x_n', 'x_m'] WHERE topic_id = "
                   "'x_mine'")
        self.assertEqual(self.rows(tmp.NARROW, q),
                         [["x_mine", None, None, "title,state"]])
        links = ("SELECT target, relation, array_to_string(withheld, ',') FROM picture_links "
                 "WHERE topic_id LIKE 'x_%' ORDER BY 1")
        self.assertEqual(self.rows(tmp.NARROW, links), [["person-1", None, "relation,reason"]])
        self.assertEqual(self.rows(tmp.MID, links),
                         [["person-1", None, "relation,reason"],
                          ["x_mixed", None, "relation,reason"]])
        self.assertEqual(self.rows(tmp.MID, links, full=True),
                         [["person-1", "led by", ""], ["x_mixed", "feeds", ""]])
        pg.execute("DELETE FROM picture.links WHERE link_id LIKE 'x_%'")
        pg.execute("DELETE FROM picture.claims WHERE claim_id LIKE 'x_%'")
        pg.execute("DELETE FROM picture.topics WHERE topic_id LIKE 'x_%'")

    def test_a_restricted_claim_is_a_full_readers_and_never_its_words(self):
        pg = self.pg()
        owner = self.handles(tmp.OWNER)
        src = pg.execute("SELECT claim_id, handles FROM picture.claims ORDER BY claim_id"
                         ).fetchall()
        cid = next(c for c, hs in src if set(hs) & owner)
        pg.execute("INSERT INTO picture.claims (claim_id, source, source_key, handles, said_at, "
                   "run_id, restricted, text) SELECT 'x_r', source, source_key || '#r', handles, "
                   "said_at, 'test', true, 'pay talk' FROM picture.claims WHERE claim_id = %s",
                   (cid,))
        q = ("SELECT claim_id, text, array_to_string(withheld, ',') FROM picture_claims WHERE "
             "claim_id = 'x_r'")
        try:
            self.assertEqual(self.rows(tmp.OWNER, q), [])
            self.assertEqual(self.rows(tmp.OWNER, q, full=True), [["x_r", None, "text"]])
        finally:
            pg.execute("DELETE FROM picture.claims WHERE claim_id = 'x_r'")

    def test_no_reader_role_reads_the_tables(self):
        pg = self.pg()
        for role in ("plx_sql_reader", "plx_api"):
            if not pg.execute("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)",
                              (role,)).fetchone()[0]:
                continue
            for table in ("claims", "topics", "links", "ops"):
                self.assertFalse(pg.execute("SELECT has_table_privilege(%s, %s, 'SELECT')",
                                            (role, f"picture.{table}")).fetchone()[0],
                                 (role, table))
        out = self.tool().call("plx.sql", {"sql": "SELECT count(*) FROM picture.claims"},
                               tmp.OWNER)
        self.assertIn("error", out)


if __name__ == "__main__":
    unittest.main()
