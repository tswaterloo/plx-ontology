"""The Ask's one row per message over the door (``comms_identity``, ``comms_ranks``), on
the mail fixture of ``test_biz_comms`` (``EmailsThroughTheDoor``'s store, built again for
this class): each reader's ``emails`` is one row per message of the copies their own door
admits, its handle always one of those copies, also when the copy every other reader is
shown (the newest) is one this reader may not read, by its mailbox or by the door's other
conditions. Evidence label: injected-transport (no network, made-up ids and addresses)."""
from __future__ import annotations

import json
import unittest

from operating.pg import business_views as bv
from operating.pg import comms_identity, comms_ranks
from operating.tests import test_biz_comms as tbc

tmp = tbc.tmp
READERS, JOINT_SUBJECT = tbc.READERS, tbc.JOINT_SUBJECT


def setUpModule():
    tbc.setUpModule()


def tearDownModule():
    tbc.tearDownModule()


class MessagesThroughTheDoor(unittest.TestCase):
    _door = tbc.EmailsThroughTheDoor
    setUpClass = classmethod(_door.setUpClass.__func__)
    tearDownClass = classmethod(_door.tearDownClass.__func__)
    tool, sql, handles, rows = _door.tool, _door.sql, _door.handles, _door.rows

    def copies(self, pg):
        """{mailbox: (handle, unit)} of the joint message's two stored copies."""
        return {r[0]: (r[1], r[2]) for r in pg.execute(
            f"SELECT mailbox, handle, unit FROM {bv.SCHEMA}.emails WHERE subject = %s",
            (JOINT_SUBJECT,))}

    def newest(self, box, *, refused=False, at="2026-09-24T09:05:00Z"):
        """``box``'s copy of the joint message the newest (written as a refresh writes it:
        its keys noted, then followed), and refused by the door when ``refused`` (its row in
        the people set); put back after the test."""
        import psycopg

        def write(at, excluded):
            with psycopg.connect(self.dsn) as pg:
                where = f"t.subject = '{JOINT_SUBJECT}'"
                comms_ranks.note(pg, "emails", where)
                pg.execute(f"UPDATE {bv.SCHEMA}.emails SET received_at = CASE WHEN mailbox = %s "
                           "THEN %s::timestamptz ELSE '2026-09-24T09:00:00Z' END, excluded = "
                           "CASE WHEN mailbox = %s THEN %s ELSE excluded END WHERE subject = %s",
                           (box, at, box, excluded, JOINT_SUBJECT))
                comms_ranks.follow(pg, "emails", where)
        write(at, refused)
        self.addCleanup(write, "2026-09-24T09:00:00Z", False)

    def joint(self, actor, owner=False):
        """[(handle, copies)] of the joint message's rows in ``actor``'s ``emails``."""
        return [(h, int(n)) for h, n in self.rows(
            actor, "SELECT handle, copies FROM emails WHERE subject = '%s'" % JOINT_SUBJECT,
            owner)]

    def test_emails_is_one_row_per_message_of_the_copies_the_reader_may_read(self):
        """``emails`` (the Ask's) is one row per Internet Message-ID of the copies the reader's
        own door admits (``email_copies``): the message in two mailboxes is one row for a
        reader of both, its ``mailboxes`` and ``copies`` the two; one row of one copy for a
        reader of one; its handle one of the reader's own copies."""
        import psycopg
        a, c = tmp.BOX_A.lower(), tmp.BOX_C.lower()
        with psycopg.connect(self.dsn) as pg:   # not vacuous: two stored copies, one id
            self.assertEqual(pg.execute(
                f"SELECT count(*), count(DISTINCT message_id) FROM {bv.SCHEMA}.emails WHERE "
                "subject = %s AND excluded IS FALSE", (JOINT_SUBJECT,)).fetchone(), (2, 1))
        q = ("SELECT mailboxes, copies, handle FROM emails WHERE subject = '%s'"
             % JOINT_SUBJECT)
        for actor, boxes in ((tmp.MID, [a, c]), (tmp.OWNER, [a, c]), (tmp.NARROW, [a])):
            with self.subTest(actor=sorted(actor.principals)):
                got = self.rows(actor, q)
                self.assertEqual(len(got), 1, got)
                mailboxes, copies, handle = got[0]
                self.assertEqual(json.loads(mailboxes) if isinstance(mailboxes, str)
                                 else mailboxes, boxes)
                self.assertEqual(int(copies), len(boxes))
                self.assertIn(handle, self.handles(actor))
                self.assertEqual(len(self.rows(actor, "SELECT handle FROM email_copies WHERE "
                                                      "subject = '%s'" % JOINT_SUBJECT)),
                                 len(boxes))
        self.assertEqual(int(self.rows(tmp.NARROW, "SELECT count(*) FROM emails WHERE '%s' = "
                                                   "ANY(mailboxes)" % c)[0][0]), 0)

    def test_every_readers_messages_are_their_copies_counted_once(self):
        """For every reader: ``count(*)`` of ``emails`` is the number of distinct messages
        among their copies (a copy without a Message-ID one of its own), every identity
        handle is one of their copies', and someone's mail (``= ANY(mailboxes)``) is the
        messages of that mailbox's copies they may read."""
        distinct = ("SELECT count(DISTINCT coalesce(nullif(message_id, ''), handle)) FROM "
                    "email_copies")
        for actor, owner in [(r, False) for r in READERS] + [(tmp.OWNER, True)]:
            with self.subTest(actor=sorted(actor.principals), owner=owner):
                ident = self.handles(actor, owner=owner, view="emails")
                copies = self.handles(actor, owner=owner)
                self.assertTrue(ident)
                self.assertLessEqual(ident, copies)
                (n,), = self.rows(actor, "SELECT count(*) FROM emails", owner)
                (want,), = self.rows(actor, distinct, owner)
                self.assertEqual(int(n), int(want))
                self.assertEqual(int(n), len(ident))
                for box in (tmp.BOX_A, tmp.BOX_C):
                    (mine,), = self.rows(actor, "SELECT count(*) FROM emails WHERE '%s' = "
                                                "ANY(mailboxes)" % box.lower(), owner)
                    (of_box,), = self.rows(actor, distinct + " WHERE mailbox = '%s'"
                                           % box.lower(), owner)
                    self.assertEqual(int(mine), int(of_box))

    def test_the_people_sets_mail_stays_out_of_the_message_and_copy_views(self):
        """The people exclusion holds for ``emails`` and ``email_copies`` as for the door: no
        reader but the owner reads a copy of the set's mail (the excluded person's own
        mailbox, a message naming them), nor sees their mailbox in ``mailboxes``."""
        import psycopg
        with psycopg.connect(self.dsn) as pg:
            in_set = {r[0] for r in pg.execute(
                f"SELECT handle FROM {bv.SCHEMA}.emails WHERE excluded AND ai_ok")}
            subjects = {r[0] for r in pg.execute(
                f"SELECT subject FROM {bv.SCHEMA}.emails WHERE excluded AND ai_ok")}
        self.assertTrue(in_set)
        self.assertIn("Finance note", subjects)    # the excluded person's own mailbox
        b = tmp.BOX_B.lower()
        for actor in READERS:
            with self.subTest(actor=sorted(actor.principals)):
                for view in ("emails", "email_copies"):
                    self.assertFalse(self.handles(actor, view=view) & in_set, view)
                    got = {r[0] for r in self.rows(actor, f"SELECT subject FROM {view}")}
                    self.assertFalse(got & subjects, view)
                self.assertEqual(int(self.rows(actor, "SELECT count(*) FROM emails WHERE '%s' "
                                                      "= ANY(mailboxes)" % b)[0][0]), 0)
                self.assertEqual(int(self.rows(actor, "SELECT count(*) FROM email_copies "
                                                      "WHERE mailbox = '%s'" % b)[0][0]), 0)

    def test_the_outranked_copies_are_named_with_the_rows(self):
        """``comms_ranks`` keeps one row per copy another copy outranks: the joint message's
        older copy, with the newer copy's unit; the newer copy has none. Made again from the
        table (``ensure``) it is the same."""
        import psycopg
        a, c = tmp.BOX_A.lower(), tmp.BOX_C.lower()
        self.newest(c)
        side = f"{bv.SCHEMA}.{comms_ranks.SIDE['emails']}"
        with psycopg.connect(self.dsn) as pg:
            got = self.copies(pg)
            rows = pg.execute(f"SELECT handle, outranked::text FROM {side} WHERE handle = "
                              "ANY(%s)", ([h for h, _ in got.values()],)).fetchall()
            self.assertEqual(rows, [(got[a][0], f"{{[{got[c][1]},{got[c][1] + 1})}}")])
            before = pg.execute(f"SELECT key, handle, outranked FROM {side} ORDER BY handle"
                                ).fetchall()
            pg.execute(f"DROP TABLE {side} CASCADE")
            pg.commit()
            self.addCleanup(self.remade)
            self.assertTrue(comms_ranks.ensure(pg, "emails"))
            self.assertEqual(pg.execute(f"SELECT key, handle, outranked FROM {side} ORDER BY "
                                        "handle").fetchall(), before)
            self.assertFalse(comms_ranks.ensure(pg, "emails"))   # made: nothing to do

    def test_the_outranked_copies_are_the_ones_another_copy_outranks(self):
        """The side table's rows are exactly the copies the identity view's own pairwise
        rule (``comms_identity._outranks``) finds another copy ahead of, a copy with no
        time included (it ranks last)."""
        import psycopg
        from operating.pg.comms_identity import _key, _outranks
        shared, same = _key("emails", "c")
        ahead = " ".join(f"WHEN {w} THEN EXISTS (SELECT 1 FROM {bv.SCHEMA}.emails d WHERE "
                         f"{same} AND {a})" for w, a in _outranks("emails") if w)
        rest = next(a for w, a in _outranks("emails") if w is None)
        pairwise = (f"SELECT c.handle FROM {bv.SCHEMA}.emails c WHERE {shared} AND CASE {ahead} "
                    f"ELSE EXISTS (SELECT 1 FROM {bv.SCHEMA}.emails d WHERE {same} AND {rest}) "
                    "END ORDER BY 1")
        side = f"SELECT handle FROM {bv.SCHEMA}.{comms_ranks.SIDE['emails']} ORDER BY 1"
        c = tmp.BOX_C.lower()
        for at in (None, "2026-09-24T09:05:00Z"):
            with self.subTest(at=at):
                self.newest(c, at=at)
                with psycopg.connect(self.dsn) as pg:
                    want = pg.execute(pairwise).fetchall()
                    self.assertTrue(want)
                    self.assertEqual(pg.execute(side).fetchall(), want)
                    handles = {m: h for m, (h, _) in self.copies(pg).items()}
                older = tmp.BOX_A.lower() if at else c
                self.assertIn((handles[older],), want)
                self.doCleanups()

    def remade(self):
        from operating.pg import sql_views
        sql_views.install(self.dsn)

    def test_a_reader_who_may_not_read_the_newest_copy_is_shown_an_older_one(self):
        """The newest copy (sales) is every full reader's representative; a reader of the
        orders mailbox alone may not read it and is shown their own older copy, once (no
        lookup: the newest copy's unit is not one they hold)."""
        import psycopg
        a, c = tmp.BOX_A.lower(), tmp.BOX_C.lower()
        self.newest(c)
        with psycopg.connect(self.dsn) as pg:
            got = self.copies(pg)
        self.assertEqual(self.joint(tmp.NARROW), [(got[a][0], 1)])
        self.assertEqual(self.joint(tmp.MID), [(got[c][0], 2)])
        self.assertEqual(self.joint(tmp.OWNER, owner=True), [(got[c][0], 2)])

    def test_a_newest_copy_the_door_refuses_leaves_the_reader_an_older_one(self):
        """The newest copy sits in a mailbox the reader holds, but the door refuses it (its
        row is in the people set): the identity view looks it up through the door's own
        conditions and shows the reader's older copy, once; the owner, whom the people set
        does not hold back, is shown the newest."""
        import psycopg
        a, c = tmp.BOX_A.lower(), tmp.BOX_C.lower()
        self.newest(c, refused=True)
        with psycopg.connect(self.dsn) as pg:
            got = self.copies(pg)
        self.assertNotIn(got[c][0], self.handles(tmp.MID))
        self.assertEqual(self.joint(tmp.MID), [(got[a][0], 1)])
        self.assertEqual(self.joint(tmp.OWNER, owner=True), [(got[c][0], 2)])

    def test_the_view_reads_the_outranked_copies_by_the_readers_units(self):
        ddl = comms_identity.view_ddl("emails", "biz_sql", [c.name for c in bv.VIEWS[
            "emails"].cols], probe=comms_identity.table_probe("emails", "biz", "biz_sql"),
            ranks=comms_identity.side_probe("emails", "biz", "biz_sql"))
        self.assertIn("LEFT JOIN (SELECT o.handle FROM biz.email_outranked o WHERE o.outranked "
                      "&& (SELECT coalesce(range_agg(int4range(u.unit, u.unit, '[]'))", ddl)
