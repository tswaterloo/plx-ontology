"""A saved Ask answer opened again (``ask_reopen``, ``WorkspaceBackend.ask_withheld``): its
query results are re-checked against the reader's access now instead of withheld whenever the
door digest moved (12-03 walk: every reopened chat said "A source of this answer is no longer
open to you", the owner's too). Opens when the rows still come back or the door keeps nothing
out of what the statement reads; withheld, with one line why, when the read is refused, a
kept row is gone while the door keeps something out, the result was kept for someone else,
or nothing decides it. Never a row the reader can no longer read."""
from __future__ import annotations

import contextlib
import tempfile
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace as NS
from unittest import mock

from operator_api import ask_queries as aq
from operator_api import ask_reopen as ar
from operator_api import backend as be

RID = "sql://" + "2c" * 10
RID2 = "sql://" + "3d" * 10
STATEMENT = ("SELECT customer, sum(amount_due) AS owed FROM customer_balances "
             "GROUP BY customer ORDER BY owed DESC")
COLUMNS = ["customer", "owed"]
ROWS = [["Univar", "1200.50"], ["Croda", "800.00"]]


# ``doors.reader_key`` as kept (``parts_now``): tenant, principals, clearance, access,
# service, sign-in mode, view-as
WHO = ("plx", "('employee:o',)", "internal", "full_read:finance+mail+sharepoint+teams:mail_all",
       "None", "entra", "False")


def who(**changed) -> list:
    names = ("tenant", "principals", "clearance", "access", "service", "mode", "view_as")
    return [changed.get(n, v) for n, v in zip(names, WHO)]


def parts(**changed) -> dict:
    """A door's parts (``ask_reopen_door.parts_now``) with ``changed`` set."""
    base = {"v": 1, "who": list(WHO), "rule": "r1", "state": [131, "tag"],
            "revoked": 131, "held": "{[1,10)}", "dheld": "{}", "hidden": "{}",
            "cols": {"plx.r_total": "{[1,5)}"}, "refused": [],
            "comms": {"plx.reader_people": "p1", "plx.reader_hidden": "[]",
                      "plx.reader_audience": '["a", "b"]', "plx.reader_marks": '["[]"]',
                      "plx.reader_teams": '{"teams:chat:1": "-infinity", '
                                          '"teams:chat:2": "2026-11-01T00:00:00+00:00"}',
                      "plx.reader_self": '{"full": false, "ids": ["o@plx"]}'}}
    for k, v in changed.items():
        if k in base["comms"] or k.startswith("plx.reader"):
            base["comms"] = {**base["comms"], k: v}
        else:
            base[k] = v
    return base


class DoorParts(unittest.TestCase):
    """What moves a door mark without narrowing access (new classes, new Teams chats) opens
    a kept answer as it is; anything that can narrow it does not (``widened``)."""

    def test_only_widening_moves_are_the_same_access(self) -> None:
        from operator_api import ask_reopen_door as ard
        then = parts()
        self.assertTrue(ard.widened(then, parts()))
        for grown in (dict(held="{[1,12)}"), dict(dheld="{[40,41)}"),
                      dict(cols={"plx.r_total": "{[1,9)}"}),
                      {"plx.reader_audience": '["a", "b", "c"]'},
                      {"plx.reader_teams": '{"teams:chat:1": "-infinity", "teams:chat:2": '
                                           '"-infinity", "teams:chat:3": "-infinity"}'},
                      {"plx.reader_self": '{"full": true, "ids": []}'},
                      # the same person signed in another way (12-05: the owner's walk,
                      # page-measure and link sessions): only how they signed in moved
                      dict(who=who(service="ops_walk")), dict(who=who(mode="dev")),
                      dict(who=who(service="ops_measure", mode="dev")),
                      # a views rebuild refuses a view to everyone: not this reader's access
                      dict(refused=["sales_invoices"])):
            self.assertTrue(ard.widened(then, parts(**grown)), grown)
        for narrowed in (dict(held="{[1,5),[6,12)}"), dict(revoked=132),
                         dict(state=[132, "tag"]), dict(state=[131, "tag2"]),
                         dict(who=who(principals="('employee:other',)")),
                         dict(who=who(clearance="staff")), dict(who=who(access="None")),
                         dict(who=who(view_as="True")), dict(who=who(tenant="other")),
                         dict(who=["plx", "o", "c"]), dict(who=None), dict(rule="r2"),
                         dict(hidden='{"h1"}'),
                         dict(cols={"plx.r_total": "{[1,3)}"}),
                         dict(cols={"plx.r_total": "{[1,5)}", "plx.r_price": "{[1,2)}"}),
                         {"plx.reader_audience": '["a"]'}, {"plx.reader_people": "p2"},
                         {"plx.reader_hidden": '["d1"]'},
                         {"plx.reader_teams": '{"teams:chat:1": "-infinity"}'},
                         {"plx.reader_teams": '{"teams:chat:1": "2026-01-01T00:00:00+00:00", '
                                              '"teams:chat:2": "2026-11-01T00:00:00+00:00"}'},
                         {"plx.reader_self": '{"full": false, "ids": []}'},
                         dict(comms=None), dict(v=2), dict(held="not a range")):
            self.assertFalse(ard.widened(then, parts(**narrowed)), narrowed)
        self.assertFalse(ard.widened(None, then))
        self.assertFalse(ard.widened(parts(who=["plx", "o", "c"]), parts(who=["plx", "o", "c"])))

    def test_parts_are_kept_only_when_the_mark_held_still_around_them(self) -> None:
        from operator_api import ask_reopen_door as ard
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        marks = ["m1"]
        backend = NS(state_dir=Path(tmp.name), _ask_door_mark=lambda r: marks[0])
        who = NS(key="staff:ana")
        with mock.patch.object(ard, "parts_now", lambda b, r: parts()):
            ard.remember(backend, who, "m1")
            self.assertEqual(ard.kept_parts(backend, "m1", "staff:ana"), parts())
            self.assertIsNone(ard.kept_parts(backend, "m1", "staff:ross"))
            marks[0] = "m3"                        # the mark moved while the parts were read
            ard.remember(backend, who, "m2")
            self.assertIsNone(ard.kept_parts(backend, "m2", "staff:ana"))
        with mock.patch.object(ard, "parts_now", lambda b, r: None):
            marks[0] = "m4"
            ard.remember(backend, who, "m4")       # unreadable parts: nothing kept
            self.assertIsNone(ard.kept_parts(backend, "m4", "staff:ana"))


class _Fixture(unittest.TestCase):
    """A reader's backend: the query store in a temp state dir, plx.sql's re-read
    (``reads``) answering ``self.now`` (or refusing with ``self.refuse``), the live door mark
    ``self.mark`` and what the door keeps out (``self.keeps``)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mark = "door-now"
        self.now = {"columns": COLUMNS, "rows": [{"cells": r} for r in ROWS]}
        self.refuse = None
        self.keeps = True              # the door keeps something out: results are read again
        self.full = None
        self.sql_reads: list[str] = []
        self.host_reads: list[str] = []
        self.refused_handles: set[str] = set()

        def call(tool, args):
            self.sql_reads.append(args.get("sql"))
            if self.refuse:
                return {"error": {"code": self.refuse, "message": "no"}}
            return self.now

        view = NS(_call=call)
        fake = NS(state_dir=Path(tmp.name),
                  reads=NS(run=lambda reader, fn, **kw: fn(view)),
                  _ask_door_mark=lambda reader: self.mark,
                  feedback_grant=self._grant,
                  agent_ask=NS(serves=lambda s: True, read_source=self._host_read),
                  _original_reads=lambda reader: contextlib.nullcontext())
        for name in ("ask_withheld", "_host_opens"):
            setattr(fake, name, MethodType(getattr(be.WorkspaceBackend, name), fake))
        self.backend = fake
        self.ana = NS(key="staff:ana", session=None)
        self.ross = NS(key="staff:ross", session=None)
        ar._DECIDED.clear()
        self.addCleanup(ar._DECIDED.clear)
        for name, fake in (("keeps_out", lambda b, r, s: self.keeps),
                           ("full_reader", lambda b, r: self.full)):
            patcher = mock.patch.object(ar, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _grant(self, reader, handles):
        from operator_api.workspace.object_workspace import ITEM_REFUSED, _withheld
        return frozenset(), {h: (_withheld(ITEM_REFUSED) if h in self.refused_handles
                                 or h.startswith("sharepoint://") else None)
                             for h in handles}

    def _host_read(self, session, handle, offset):
        self.host_reads.append(handle)
        if handle in self.refused_handles:
            raise KeyError("citation_unresolvable_for_actor")
        return {"text": "x"}

    def keep(self, reader=None, *, mark="door-then", rid=RID, rows=ROWS,
             statement=STATEMENT) -> dict:
        answer = {"answer_id": "a1", "cited": [{"result": rid, "query": statement,
                                                "columns": COLUMNS, "rows": rows,
                                                "records": len(rows)}]}
        aq.keep(self.backend, reader or self.ana, answer, mark)
        self.sql_reads.clear()          # keeping reads where its records are held
        return answer

    def withheld(self, answer, reader=None, handles=(RID,), *, remembered=False):
        if not remembered:
            ar._DECIDED.clear()       # each step decides afresh unless the test is of that
        again: list[str] = []
        held = self.backend.ask_withheld(reader or self.ana, list(handles), answer=answer,
                                         rechecked=again)
        return held, again


class SqlResultsReopen(_Fixture):
    def test_saved_row_in_a_shared_turn_rechecks_under_the_recipient(self):
        answer = self.keep(mark=self.mark)
        snapshot = aq.store_for(self.backend).get(aq.rid_of(RID))
        row = aq._row_handle(snapshot, 0, 0)
        self.assertTrue(row)
        self.refuse = "not_permitted"
        shaped = {**answer, "evidence": [{"handle": row}]}
        self.assertEqual(ar.withheld_now(self.backend, self.ross, shaped,
                                         shared_owner_key=self.ana.key), ar.REFUSED)
        self.assertEqual(self.sql_reads, [STATEMENT])

    def test_same_door_opens_without_reading_again(self) -> None:
        answer = self.keep(mark="door-now")
        self.assertEqual(self.withheld(answer), (None, []))
        self.assertEqual(self.sql_reads, [])

    def test_a_moved_door_reads_again_and_opens_when_the_rows_come_back(self) -> None:
        answer = self.keep()
        self.assertEqual(self.withheld(answer), (None, [RID]))
        self.assertEqual(self.sql_reads, [STATEMENT])
        # more rows now (new customers) still hold every kept one
        self.now = {"columns": COLUMNS, "rows": [{"cells": r} for r in
                                                 [["Acme", "5.00"], *ROWS]]}
        self.assertEqual(self.withheld(answer), (None, [RID]))

    def test_an_answer_saved_before_marks_were_kept_is_rechecked_from_its_own_table(self):
        # 28 of the owner's saved answers: no _door_mark, never in the query store
        answer = {"answer_id": "old", "cited": [{"result": RID, "query": STATEMENT,
                                                 "columns": COLUMNS, "rows": ROWS}]}
        self.assertEqual(self.withheld(answer), (None, [RID]))
        self.assertEqual(self.sql_reads, [STATEMENT])
        # the store's per-result mark stands in for an answer that kept none
        bare = self.keep(mark="door-now")
        bare.pop("_door_mark", None)
        self.sql_reads.clear()
        self.assertEqual(self.withheld(bare), (None, []))
        self.assertEqual(self.sql_reads, [])

    def test_tables_that_name_no_result_stand_for_the_handles_no_table_names(self):
        # answers kept before tables carried ``result`` (51 of the owner's sql citations):
        # every such table is read again; the evidence's handle and its row form both count
        answer = {"answer_id": "older", "cited": [
            {"query": STATEMENT, "columns": COLUMNS, "rows": ROWS},
            {"query": "SELECT count(*) AS n FROM sales_invoices", "columns": ["n"],
             "rows": [["3"]]}]}
        reads = {STATEMENT: self.now,
                 "SELECT count(*) AS n FROM sales_invoices": {"columns": ["n"],
                                                             "rows": [{"cells": ["3"]}]}}
        self.now = None

        def call(tool, args):
            self.sql_reads.append(args["sql"])
            return reads[args["sql"]]
        self.backend.reads = NS(run=lambda reader, fn, **kw: fn(NS(_call=call)))
        held, again = self.withheld(answer, handles=(RID, RID + "#row=0"))
        self.assertEqual((held, again), (None, ["cited:0", "cited:1"]))
        self.assertEqual(sorted(self.sql_reads), sorted(reads))
        # one of them no longer comes back, and the door keeps something out: withheld
        reads["SELECT count(*) AS n FROM sales_invoices"] = {"columns": ["n"],
                                                            "rows": [{"cells": ["2"]}]}
        self.keeps = True
        self.assertEqual(self.withheld(answer)[0], ar.MOVED)
        # not every result listed, or a table without its statement: nothing stands for it
        self.assertEqual(self.withheld({**answer, "cited_more": 1})[0], ar.NOT_KEPT)
        self.assertEqual(self.withheld({"cited": [{"columns": COLUMNS, "rows": ROWS}]})[0],
                         ar.NOT_KEPT)
        self.assertEqual(self.withheld({"cited": []})[0], ar.NOT_KEPT)
        # a full reader opens it: every table it shows was read through their own door
        self.full = frozenset()
        self.assertEqual(self.withheld({**answer, "cited_more": 1}), (None, []))
        self.full = None

    def test_a_refused_read_withholds_with_its_reason(self) -> None:
        answer = self.keep()
        self.refuse = "not_permitted"
        self.assertEqual(self.withheld(answer)[0], ar.REFUSED)
        self.refuse = "busy"
        self.assertEqual(self.withheld(answer)[0], ar.UNREAD)

    def test_a_kept_row_gone_opens_only_when_the_door_keeps_nothing_out(self) -> None:
        answer = self.keep()
        self.now = {"columns": COLUMNS, "rows": [{"cells": ["Univar", "1200.50"]}]}
        self.keeps = True              # access narrowed: the row may be one they lost
        self.assertEqual(self.withheld(answer)[0], ar.MOVED)
        self.keeps = None              # not decidable: withheld, said so
        self.assertEqual(self.withheld(answer)[0], ar.UNDECIDED)
        self.keeps = False             # nothing kept out: the data moved; nothing re-read
        self.sql_reads.clear()
        self.assertEqual(self.withheld(answer), (None, [RID]))
        self.assertEqual(self.sql_reads, [])
        # a changed value is a row gone too
        self.now = {"columns": COLUMNS, "rows": [{"cells": ["Univar", "1300.00"]},
                                                 {"cells": ["Croda", "800.00"]}]}
        self.keeps = True
        self.assertEqual(self.withheld(answer)[0], ar.MOVED)
        # a column gone is not the same result
        self.now = {"columns": ["customer"], "rows": [{"cells": ["Univar"]},
                                                      {"cells": ["Croda"]}]}
        self.assertEqual(self.withheld(answer)[0], ar.MOVED)

    def test_another_readers_result_or_an_unknown_statement_never_opens(self) -> None:
        answer = self.keep(reader=self.ross)
        self.assertEqual(self.withheld(answer, reader=self.ana)[0], ar.NOT_KEPT)
        self.assertEqual(self.sql_reads, [])
        unknown = {"answer_id": "x", "cited": []}
        self.assertEqual(self.withheld(unknown, handles=(RID2,))[0], ar.NOT_KEPT)
        self.assertEqual(self.withheld(unknown, handles=("sql://made-up",))[0], ar.NOT_KEPT)
        # another reader's result is never stood in for by the answer's tables
        answer["cited"].append({"query": STATEMENT, "columns": COLUMNS, "rows": ROWS})
        self.assertEqual(self.withheld(answer, reader=self.ana)[0], ar.NOT_KEPT)

    def test_one_refused_result_of_several_withholds_the_turn(self) -> None:
        answer = self.keep()
        second = self.keep(rid=RID2, rows=[["Zeta", "1.00"]])
        answer["cited"] += second["cited"]
        self.keeps = True
        held, _ = self.withheld(answer, handles=(RID, RID2))
        self.assertEqual(held, ar.MOVED)

    def test_a_full_reader_opens_every_result_unread(self) -> None:
        answer = self.keep()
        self.full = frozenset()
        self.now = {"columns": COLUMNS, "rows": []}     # it would not come back
        self.assertEqual(self.withheld(answer), (None, []))
        self.assertEqual(self.sql_reads, [])
        # a statement over a view refused to everyone now (a rebuild) is said to be
        # updating, never opened and never read (nobody can read it now)
        self.full = frozenset({"customer_balances"})
        self.assertEqual(self.withheld(answer)[0], ar.UPDATING)
        self.assertEqual(self.sql_reads, [])

    def test_a_door_that_only_widened_since_opens_unread_and_a_narrowed_one_rechecks(self):
        from operator_api import ask_reopen_door as ard
        answer = self.keep()
        then = parts(held="{[1,100)}")
        aq.store_for(self.backend).put_door_parts("door-then", self.ana.key, ard._pack(then))
        self.now = {"columns": COLUMNS, "rows": []}
        with mock.patch.object(ar, "parts_now", lambda b, r: parts(held="{[1,120)}")):
            self.assertEqual(self.withheld(answer), (None, []))
        self.assertEqual(self.sql_reads, [])
        with mock.patch.object(ar, "parts_now", lambda b, r: parts(held="{[1,50),[51,120)}")):
            self.assertEqual(self.withheld(answer)[0], ar.MOVED)   # class 50 lost
        self.assertEqual(self.sql_reads, [STATEMENT])
        # parts kept for another reader's mark are not this reader's
        with mock.patch.object(ar, "parts_now", lambda b, r: parts(held="{[1,120)}")):
            self.assertEqual(self.withheld(answer, reader=self.ross)[0], ar.NOT_KEPT)

    def test_a_recheck_is_remembered_for_the_same_door_only(self) -> None:
        ar._DECIDED.clear()
        self.addCleanup(ar._DECIDED.clear)
        answer = self.keep()
        self.assertEqual(self.withheld(answer, remembered=True), (None, [RID]))
        self.assertEqual(self.withheld(answer, remembered=True), (None, [RID]))
        self.assertEqual(self.sql_reads, [STATEMENT])          # read once for this door
        self.mark = "door-later"                               # the door moved: read again
        self.now = {"columns": COLUMNS, "rows": []}
        self.keeps = True
        self.assertEqual(self.withheld(answer, remembered=True)[0], ar.MOVED)
        self.assertEqual(len(self.sql_reads), 2)
        self.refuse, self.mark = "busy", "door-third"          # unread: remembered a while
        self.assertEqual(self.withheld(answer, remembered=True)[0], ar.UNREAD)
        self.refuse = None
        self.now = {"columns": COLUMNS, "rows": [{"cells": r} for r in ROWS]}
        self.assertEqual(self.withheld(answer, remembered=True)[0], ar.UNREAD)
        self.assertEqual(len(self.sql_reads), 3)               # not read again meanwhile
        real = ar.time.monotonic
        with mock.patch.object(ar.time, "monotonic",
                               lambda: real() + ar.FAILED_KEPT_SECONDS + 3600):
            self.assertEqual(self.withheld(answer, remembered=True), (None, [RID]))
        self.assertEqual(len(self.sql_reads), 4)               # the while passed: read
        self.mark = None                                       # no live mark: an opening
        self.withheld(answer, remembered=True)                 # is never remembered
        self.withheld(answer, remembered=True)
        self.assertEqual(len(self.sql_reads), 6)

    def test_a_count_over_the_whole_result_needs_every_row_back(self) -> None:
        # the table kept the 2 rows it showed of 5; the answer's words may count all 5
        answer = self.keep(rows=ROWS)
        answer["cited"][0]["records"] = 5
        aq.store_for(self.backend)._conn.execute("UPDATE query SET records = 5")
        others = [["Acme", "1.00"], ["Beta", "2.00"], ["Gamma", "3.00"]]
        self.now = {"columns": COLUMNS, "rows": [{"cells": r} for r in ROWS + others]}
        self.assertEqual(self.withheld(answer), (None, [RID]))        # all 5 back
        self.now = {"columns": COLUMNS, "rows": [{"cells": r} for r in ROWS + others[:1]]}
        self.assertEqual(self.withheld(answer)[0], ar.MOVED)          # the shown 2, of 3
        self.keeps = None
        self.assertEqual(self.withheld(answer)[0], ar.UNDECIDED)
        self.keeps = False                                             # nothing kept out
        self.assertEqual(self.withheld(answer), (None, [RID]))
        # an older answer's own table (no store row) carries its count the same way
        older = {"cited": [{"query": STATEMENT, "columns": COLUMNS, "rows": ROWS,
                            "records": 5}]}
        self.keeps = True
        self.assertEqual(self.withheld(older, handles=(RID2,))[0], ar.MOVED)

    def test_the_pages_budget_bounds_every_read(self) -> None:
        answer = self.keep()
        asked = []
        self.backend.reads = NS(run=lambda reader, fn, **kw: (asked.append(kw.get("timeout")),
                                                               fn(NS(_call=lambda t, a: self.now)))[1])
        self.assertEqual(self.backend.ask_withheld(self.ana, [RID], answer=answer), None)
        self.assertTrue(asked and all(0 < t <= ar.CHECK_SECONDS for t in asked), asked)
        ar._DECIDED.clear()
        spent = ar.Budget(0)
        self.assertEqual(self.backend.ask_withheld(self.ana, [RID], answer=answer,
                                                   budget=spent), ar.UNDECIDED)
        self.assertEqual(len(asked), 1)                                # nothing read
        self.assertEqual(self.backend.ask_withheld(self.ana, [RID], answer=answer), None)
        # the full reader's path reads nothing and spends nothing
        ar._DECIDED.clear()
        self.full = frozenset()
        self.assertIsNone(self.backend.ask_withheld(self.ana, [RID], answer=answer,
                                                    budget=spent))

    def test_a_record_read_at_a_newer_data_version_is_the_same_row(self) -> None:
        # 12-05: the Portal load moved the version of every Portal handle; a re-read row
        # naming the same record at the new version is the kept row, another record is not
        po = "api://public.app_purchase_order/%7B%22id%22%3A%22c1%22%7D@5a1c29f59e06162d-21992"
        cols = ["po_number", "handle"]
        answer = {"answer_id": "v", "cited": [{"result": RID, "query": "SELECT po_number, "
                                               "handle FROM purchase_orders", "columns": cols,
                                               "rows": [["PO1", po]], "records": 1}]}
        aq.keep(self.backend, self.ana, answer, "door-then")
        self.sql_reads.clear()
        self.keeps = True
        moved = po.rsplit("-", 1)[0] + "-157421"
        self.now = {"columns": cols, "rows": [{"cells": ["PO1", moved]}]}
        self.assertEqual(self.withheld(answer), (None, [RID]))
        other = moved.replace("c1", "c2")
        self.now = {"columns": cols, "rows": [{"cells": ["PO1", other]}]}
        self.assertEqual(self.withheld(answer)[0], ar.MOVED)
        self.now = {"columns": cols, "rows": [{"cells": ["PO2", moved]}]}
        self.assertEqual(self.withheld(answer)[0], ar.MOVED)

    def test_cardinality_every_result_is_checked(self) -> None:
        for n in (1, 10, 60):
            self.sql_reads.clear()
            answer = {"answer_id": f"n{n}", "cited": []}
            rids = [f"sql://{i:020x}" for i in range(n)]
            for i, rid in enumerate(rids):
                answer["cited"] += self.keep(rid=rid, statement=f"{STATEMENT} -- {i}")["cited"]
            self.assertEqual(self.withheld(answer, handles=rids), (None, rids))
            self.assertEqual(len(self.sql_reads), n)


class OwnAnswerReopen(_Fixture):
    """12-09: a person's OWN old chat said "could not be read again just now" on a slow
    re-read. Own answers are withheld only on a proven loss (``withheld_own``); a shared
    answer keeps the strict decision (``withheld_now``)."""

    def own(self, answer, handles=(RID,), reader=None):
        ar._DECIDED.clear()
        answer = {**answer, "facts": [{"handle": h} for h in handles]}
        note: list[str] = []
        held = ar.withheld_own(self.backend, reader or self.ana, answer, unsettled=note)
        return held, note, answer

    def test_a_slow_reread_shows_the_own_answer_with_a_note_and_strict_still_withholds(self):
        answer = self.keep()
        self.refuse = "insight_too_slow"
        held, note, shaped = self.own(answer)
        self.assertIsNone(held)
        self.assertEqual(note, [ar.UNREAD])
        self.assertIn("2026-12-09 14:30", ar.not_rechecked("2026-12-09T14:30:11Z"))
        ar._DECIDED.clear()
        self.assertEqual(ar.withheld_now(self.backend, self.ana, shaped), ar.UNREAD)

    def test_an_unread_result_never_hides_a_refused_one_or_a_refused_record(self):
        first = self.keep()
        second = self.keep(rid=RID2, statement=STATEMENT + " ORDER BY 1")
        both = {"cited": first["cited"] + second["cited"], "answer_id": "a1"}
        # the first re-read is slow (unread), the second is refused: the loss is still found
        calls = []

        def call(tool, args):
            calls.append(args.get("sql"))
            return {"error": {"code": "insight_too_slow" if len(calls) == 1
                              else "not_permitted", "message": "x"}}
        self.backend.reads = NS(run=lambda reader, fn, **kw: fn(NS(_call=call)))
        held, _note, _ = self.own(both, handles=(RID, RID2))
        self.assertEqual(held, ar.REFUSED)
        # a slow result beside a record the door refuses (finance-marked): withheld
        self.refuse = "insight_too_slow"
        self.backend.reads = NS(run=lambda reader, fn, **kw: fn(NS(_call=lambda t, a: {
            "error": {"code": "insight_too_slow", "message": "x"}})))
        record = "bc://production/c1/purchaseOrders/p9@1"
        self.refused_handles = {record}
        held, _note, _ = self.own(first, handles=(RID, record))
        self.assertEqual(held, ar.SOURCE_CLOSED)

    def test_a_refused_result_or_record_withholds_the_own_answer(self):
        answer = self.keep()
        self.refuse = "not_permitted"
        self.assertEqual(self.own(answer)[0], ar.REFUSED)
        self.refuse = None
        self.now = {"columns": COLUMNS, "rows": [{"cells": ROWS[0]}]}     # moved, door keeps rows
        self.assertEqual(self.own(answer)[0], ar.MOVED)

    def test_shared_raw_rechecks_same_digest_and_mixed_view_under_current_recipient(self):
        statement = ("SELECT customer, owed FROM portal.summary "
                     "JOIN customer_balances USING (customer)")
        saved = self.keep(mark=self.mark, statement=statement)
        answer = {**saved, "evidence": [{"handle": RID}]}
        self.keeps = False  # curated view access alone would skip the raw read
        self.full = frozenset()  # even a full view reader needs the raw grant check

        def shared(**kw):
            return ar.withheld_now(self.backend, self.ross, answer,
                                   shared_owner_key=self.ana.key, **kw)

        self.assertIsNone(shared())
        self.now = {"columns": COLUMNS, "rows": [{"cells": [r[0], None]} for r in ROWS]}
        self.assertEqual(shared(), ar.UNDECIDED)
        self.refuse = "not_permitted"
        self.assertEqual(shared(), ar.REFUSED)
        self.assertEqual(shared(budget=ar.Budget(0)), ar.UNDECIDED)
        self.assertEqual(self.sql_reads, [statement] * 3)
        self.assertIsNone(ar.withheld_own(self.backend, self.ana, answer))
        self.assertEqual(len(self.sql_reads), 3)

    def test_shared_full_reader_must_recheck_a_second_cardless_raw_table(self):
        from operator_api.errors import UserFacing
        first = "SELECT customer, owed FROM portal.summary"
        second = "SELECT customer, owed FROM portal.summary WHERE owed IS NOT NULL"
        a = self.keep(statement=first)
        b = self.keep(rid=RID2, statement=second)
        snapshot = aq.store_for(self.backend).get(aq.rid_of(RID))
        row = aq._row_handle(snapshot, 0, 0)
        answer = {**a, "cited": a["cited"] + b["cited"], "evidence": [{"handle": row}]}
        self.full = frozenset()
        masked = {"columns": COLUMNS, "rows": [{"cells": [r[0], None]} for r in ROWS]}
        for reply, expected in ((self.now, None), (masked, ar.UNDECIDED),
                                (UserFacing("insight_withheld", "refused"), ar.REFUSED)):
            with mock.patch("operator_api.insights.read_sql", side_effect=[self.now, reply]) as run:
                self.assertEqual(ar.withheld_now(self.backend, self.ross, answer,
                                                 shared_owner_key=self.ana.key), expected)
                self.assertEqual([(c.args[1], c.args[2]) for c in run.call_args_list],
                                 [(self.ross, first), (self.ross, second)])

    def test_shared_cardless_named_and_legacy_raw_queries_never_skip_the_gate(self):
        answer = self.keep(statement="SELECT customer, owed FROM portal.summary")
        self.full = frozenset()
        self.refuse = "not_permitted"
        for named in (True, False):
            if not named:
                answer["cited"][0].pop("result")
            self.assertEqual(ar.withheld_now(self.backend, self.ross, answer,
                                             shared_owner_key=self.ana.key), ar.REFUSED)
        self.assertEqual(len(self.sql_reads), 2)

    def test_shared_sql_marker_checks_stored_statement_and_rejects_a_missing_table(self):
        statement = "SELECT customer, owed FROM portal.summary"
        answer = self.keep(statement=statement)
        answer["_sql_tables"] = [0]
        answer["cited"][0].pop("query")
        self.full = frozenset()
        self.refuse = "not_permitted"

        def held(data):
            return ar.withheld_now(self.backend, self.ross, data, shared_owner_key=self.ana.key)

        self.assertEqual(held(answer), ar.REFUSED)
        self.assertEqual(self.sql_reads, [statement])
        for indices in ([0], [True], [-1], [1], None):
            self.assertEqual(held({**answer, "_sql_tables": indices, "cited": []}), ar.NOT_KEPT)
        search = {"columns": ["title"], "rows": [["Example"]], "query": None}
        self.assertIsNone(held({"cited": [search]}))
        self.assertEqual(held({"cited": [search], "_sql_tables": [0]}), ar.NOT_KEPT)

    def test_shared_saved_row_requires_the_original_snapshot_even_for_a_full_reader(self):
        a = self.keep(statement="SELECT customer, owed FROM portal.summary")
        store = aq.store_for(self.backend)
        snapshot = store.get(aq.rid_of(RID))
        h = aq._row_handle(snapshot, 0, 0)
        self.full = frozenset()
        def held(handle=h, cited=a["cited"]):
            answer = {**a, "evidence": [{"handle": handle}], "cited": cited}
            return ar.withheld_now(self.backend, self.ross, answer,
                                   shared_owner_key=self.ana.key)
        with mock.patch.object(store, "get", return_value=None):
            self.assertEqual(held(), ar.NOT_KEPT)
        self.assertEqual(held(cited=[]), ar.NOT_KEPT)
        self.assertEqual(held(h + "x"), ar.NOT_KEPT)
        self.assertEqual(held(h.replace("#saved=0.", "#saved=1.")), ar.NOT_KEPT)
        original = a["cited"][0]
        for changed in ({"query": "SELECT 1"}, {"rows": ROWS[:1]}, {"as_of": "another"}):
            self.assertEqual(held(cited=[{**original, **changed}]), ar.NOT_KEPT)
        self.assertEqual(held(cited=[original, {**original, "rows": ROWS[:1]}]), ar.NOT_KEPT)
        self.assertEqual(self.sql_reads, [])

    def test_error_inside_recipient_check_never_retries_as_own(self):
        calls = []

        def check(reader, handles, **kwargs):
            calls.append(kwargs.get("shared_owner_key"))
            if kwargs.get("shared_owner_key"):
                raise TypeError("internal read failure")
            return None

        self.backend.ask_withheld = check
        self.assertEqual(ar.withheld_now(self.backend, self.ross, {},
                                         shared_owner_key=self.ana.key), ar.UNDECIDED)
        self.assertEqual(calls, [self.ana.key])

    def test_shared_raw_duplicate_labels_cannot_hide_a_redacted_cell(self):
        self.assertFalse(ar._contained(["code", "code"], [["a", "a"]],
                                       ["code", "code"], [[None, "a"]], exact=True))
        self.assertTrue(ar._contained(["code", "code"], [["a", "b"]],
                                      ["code", "code"], [["a", "b"]], exact=True))

    def test_shared_curated_keeps_the_ordinary_decision_cache(self):
        saved = self.keep(mark=self.mark)
        answer = {**saved, "evidence": [{"handle": RID}]}
        for _ in range(2):
            self.assertIsNone(ar.withheld_now(self.backend, self.ross, answer,
                                              shared_owner_key=self.ana.key))
        self.assertEqual(self.sql_reads, [STATEMENT])

    def test_a_shared_answer_stays_strict_whatever_the_reader_is(self):
        answer = self.keep()
        self.refuse = "insight_too_slow"
        ar._DECIDED.clear()
        shaped = {**answer, "facts": [{"handle": RID}]}
        self.assertEqual(ar.withheld_now(self.backend, self.ross, shaped,
                                         shared_owner_key="staff:ana"), ar.UNREAD)


class HostSourcesReopen(_Fixture):
    def test_every_host_source_is_read_again_no_count_cut(self) -> None:
        many = [f"sharepoint://site/d{i}@1" for i in range(60)]
        self.assertEqual(self.withheld({}, handles=many), (None, []))
        self.assertEqual(set(self.host_reads), set(many))
        self.assertEqual(len(self.host_reads), len(many))
        # a yes is never remembered: the site access revoked since is seen on the next open
        self.refused_handles = {many[-1]}
        self.assertEqual(self.withheld({}, handles=many)[0], ar.SOURCE_CLOSED)
        self.assertIn(many[-1], self.host_reads[len(many):])

    def test_a_revocation_after_a_yes_is_seen_and_a_no_is_remembered(self) -> None:
        mail = "original://mail/m1@1"
        self.refused_handles = set()
        from operator_api.workspace.object_workspace import ITEM_REFUSED, _withheld
        # the store leaves a captured original to the reader's own host
        self.backend.feedback_grant = lambda reader, handles: (
            frozenset(), {h: _withheld(ITEM_REFUSED) for h in handles})
        self.assertEqual(self.withheld({}, handles=[mail]), (None, []))
        self.refused_handles = {mail}                    # the mailbox revoked
        self.assertEqual(self.withheld({}, handles=[mail])[0], ar.SOURCE_CLOSED)
        self.assertEqual(self.host_reads, [mail, mail])  # the host asked again
        self.refused_handles = set()                     # a no is remembered a while
        self.assertEqual(self.withheld({}, handles=[mail])[0], ar.SOURCE_CLOSED)
        self.assertEqual(len(self.host_reads), 2)

    def test_a_slow_host_is_not_waited_for_past_the_pages_budget(self) -> None:
        import threading
        import time as clock
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.backend.agent_ask.read_source = lambda session, handle, offset: gate.wait(30)
        with mock.patch.object(ar, "CHECK_SECONDS", 0.3):
            started = clock.monotonic()
            held, _ = self.withheld({}, handles=["sharepoint://site/slow@1"])
            self.assertLess(clock.monotonic() - started, 2.0)
        self.assertEqual(held, ar.UNDECIDED)
        gate.set()

    def test_a_store_refused_record_withholds_and_mixed_turns_check_both(self) -> None:
        self.refused_handles = {"graph-mail://box/m1@1"}
        self.assertEqual(self.withheld({}, handles=["graph-mail://box/m1@1"])[0],
                         ar.SOURCE_CLOSED)
        answer = self.keep()
        self.refused_handles = set()
        self.assertEqual(self.withheld(answer, handles=[RID, "graph-mail://box/m2@1"]),
                         (None, [RID]))


ROW_VIEW = "customer_balances"
ROW = "record://customer_balances/Univar?party=Univar"


class OnlyARefusalIsALoss(_Fixture):
    """12-09: the owner's late-PO tile said "A source of this answer is no longer open to
    you": its answer cited ``workbench://plx.sql`` (a tool's reference, no record the door
    keeps) and session results that had expired. Neither is a refusal by the reader's door,
    so neither may count as a lost source (``tiles`` withholds a pinned answer only then)."""

    def setUp(self) -> None:
        super().setUp()
        from operator_api.workspace.object_workspace import NOT_GRANTED, _withheld
        self.not_granted = {"bc://production/c1/purchaseOrders/p9@1"}
        # the real door's answer: a handle with no audience unit is "not granted"
        self.backend.feedback_grant = lambda reader, handles: (frozenset(), {
            h: (_withheld(NOT_GRANTED) if h.startswith("workbench://")
                or h in self.not_granted else None) for h in handles})

    def lost(self, why) -> bool:
        from operator_api import tiles
        return why in tiles._lost_reasons()

    def test_an_expired_session_result_and_a_tool_reference_are_unread_not_lost(self):
        expired = "sql://" + "9e" * 10            # in no store and no cited table any more
        answer = {"answer_id": "a1", "cited": []}
        for handles in ([expired], ["workbench://plx.sql"],
                        [expired, "workbench://plx.sql", "api://public.app_purchase_order/x@1"]):
            with self.subTest(handles=handles):
                why, _ = self.withheld(answer, handles=handles)
                self.assertIsNotNone(why)           # a chat turn still fails closed
                self.assertFalse(self.lost(why), why)
        # a full reader opens the expired result as it is (nothing to re-read)
        self.full = True
        self.assertIsNone(self.withheld(answer, handles=[expired])[0])

    def test_a_record_the_door_refuses_is_still_a_loss(self):
        why, _ = self.withheld({}, handles=["workbench://plx.sql",
                                            "bc://production/c1/purchaseOrders/p9@1"])
        self.assertEqual(why, ar.SOURCE_CLOSED)
        self.assertTrue(self.lost(why))
        # a handle the door left undecided is not a loss either
        self.backend.feedback_grant = lambda reader, handles: (frozenset(), {})
        why, _ = self.withheld({}, handles=["api://public.app_purchase_order/x@1"])
        self.assertEqual(why, ar.UNDECIDED)


class RowsReadWithoutTheirHandle(_Fixture):
    """A row an answer read without its record's handle (``record://<view>/<number>``) is a
    row of one of its query results and is decided as that result, never by the record read
    policy, which knows no such handle (12-05 live: every one of the 33 owner turns and the
    staff turn citing one said "A source of this answer is no longer open to you"; here the
    policy refuses it as the live one did, so reaching it fails the test)."""

    def setUp(self) -> None:
        super().setUp()
        self.refused_handles = {ROW, ROW + "#x"}

    def answer_with_rows(self, *, mark="door-then", reader=None) -> dict:
        answer = self.keep(reader, mark=mark)
        answer["evidence"] = [{"handle": ROW, "excerpt": "customer: Univar · owed: 1200.50"}]
        return answer

    def test_a_row_of_a_result_still_theirs_opens(self) -> None:
        # evidence lists only the row (the 12-05 "records" turns): its result is checked
        answer = self.answer_with_rows(mark="door-now")
        self.assertEqual(self.withheld(answer, handles=(ROW,)), (None, []))
        self.assertEqual(self.sql_reads, [])
        self.mark = "door-later"                          # the door moved: read again
        self.assertEqual(self.withheld(answer, handles=(ROW,)), (None, [RID]))
        self.assertEqual(self.sql_reads, [STATEMENT])
        self.assertEqual(self.withheld(answer, handles=(ROW, RID)), (None, [RID]))

    def test_a_row_whose_result_narrowed_is_still_withheld(self) -> None:
        answer = self.answer_with_rows()
        self.now = {"columns": COLUMNS, "rows": [{"cells": ["Croda", "800.00"]}]}
        self.keeps = True
        self.assertEqual(self.withheld(answer, handles=(ROW,))[0], ar.MOVED)
        self.refuse = "not_permitted"
        self.assertEqual(self.withheld(answer, handles=(ROW,))[0], ar.REFUSED)

    def test_a_row_no_kept_result_stands_for_is_withheld(self) -> None:
        answer = self.answer_with_rows(mark="door-now")
        # no cited statement reads the row's view
        other = "record://sales_invoices/INV1"
        self.assertEqual(self.withheld(answer, handles=(other,))[0], ar.NOT_KEPT)
        # a view named only as a column ("customer") is not read by the statement
        self.assertEqual(self.withheld(answer, handles=("record://customer/Univar",))[0],
                         ar.NOT_KEPT)
        self.assertTrue(ar.reads_view('SELECT 1 FROM biz."customer_balances" b', ROW_VIEW))
        self.assertTrue(ar.reads_view("select * from a JOIN customer_balances c", ROW_VIEW))
        self.assertFalse(ar.reads_view("SELECT customer_balances FROM t", ROW_VIEW))
        self.assertFalse(ar.reads_view("SELECT 1 FROM customer_balances_x", ROW_VIEW))
        # not a row handle of the known form
        for bad in ("record://", "record://Customer-Balances/x", "record://v/a/b"):
            self.assertEqual(self.withheld(answer, handles=(bad,))[0], ar.NOT_KEPT, bad)
        # only the answer's own tables stand for it: none, or a table without a statement
        self.assertEqual(self.withheld({"cited": []}, handles=(ROW,))[0], ar.NOT_KEPT)
        self.assertEqual(self.withheld({"cited": [{"columns": COLUMNS, "rows": ROWS}]},
                                       handles=(ROW,))[0], ar.NOT_KEPT)
        # a table naming no result stands for it only when every result is listed
        loose = {"cited": [{"query": STATEMENT, "columns": COLUMNS, "rows": ROWS}]}
        self.assertEqual(self.withheld(loose, handles=(ROW,)), (None, ["cited:0"]))
        self.assertEqual(self.withheld({**loose, "cited_more": 2}, handles=(ROW,))[0],
                         ar.NOT_KEPT)

    def test_another_readers_result_never_stands_for_a_row(self) -> None:
        answer = self.answer_with_rows(reader=self.ross, mark="door-now")
        self.assertEqual(self.withheld(answer, reader=self.ana, handles=(ROW,))[0],
                         ar.NOT_KEPT)
        self.assertEqual(self.sql_reads, [])

    def test_cardinality_rows_of_one_result(self) -> None:
        answer = self.answer_with_rows()
        for n in (1, 10, 60):
            rows = [f"record://{ROW_VIEW}/C{i}?party=P{i}" for i in range(n)]
            self.sql_reads.clear()
            self.assertEqual(self.withheld(answer, handles=rows), (None, [RID]))
            self.assertEqual(self.sql_reads, [STATEMENT])    # one result, read once


class ViewsBeingRebuilt(_Fixture):
    """A view refused to every reader during a views rebuild (its rows carry a mark its masks
    do not cover yet) is not this reader's access: a kept answer reading it says it is
    updating, is never opened and never called closed to them, and is asked again later."""

    def door(self, refused) -> None:
        decided = {"refused": list(refused), "settings": {}}
        self.backend.doors = NS(get=lambda reader: (decided, "dsn", None),
                                decide_now=lambda reader: None)

    def test_a_reader_whose_door_refuses_the_view_now_is_told_it_is_updating(self) -> None:
        answer = self.keep()
        self.door([ROW_VIEW])
        held, _ = self.withheld(answer)
        self.assertEqual(held, ar.UPDATING)
        self.assertEqual(ar.reason(held), ar.UPDATING)
        self.assertEqual(self.sql_reads, [])
        # another view being rebuilt does not touch it
        self.door(["measure_values"])
        self.assertEqual(self.withheld(answer), (None, [RID]))
        # asked again once the while passes (the rebuild done)
        ar._DECIDED.clear()
        self.door([ROW_VIEW])
        self.assertEqual(self.withheld(answer, remembered=True)[0], ar.UPDATING)
        self.door([])
        real = ar.time.monotonic
        with mock.patch.object(ar.time, "monotonic",
                               lambda: real() + ar.FAILED_KEPT_SECONDS + 1):
            self.assertEqual(self.withheld(answer, remembered=True), (None, [RID]))

    def test_access_that_only_widened_during_a_rebuild_opens_unless_it_reads_the_view(self):
        from operator_api import ask_reopen_door as ard
        answer = self.keep()
        aq.store_for(self.backend).put_door_parts("door-then", self.ana.key,
                                                  ard._pack(parts()))
        self.now = {"columns": COLUMNS, "rows": []}       # never read: it would not open
        rebuilding = parts(held="{[1,12)}", refused=["measure_values"])
        with mock.patch.object(ar, "parts_now", lambda b, r: rebuilding):
            self.assertEqual(self.withheld(answer), (None, []))
            self.assertEqual(self.sql_reads, [])
        with mock.patch.object(ar, "parts_now",
                               lambda b, r: parts(held="{[1,12)}", refused=[ROW_VIEW])):
            self.assertEqual(self.withheld(answer)[0], ar.UPDATING)
        self.assertEqual(self.sql_reads, [])

    def test_the_same_person_signed_in_another_way_opens_unread(self) -> None:
        # 12-05: answers kept under the owner's link session reopened in a walk session
        from operator_api import ask_reopen_door as ard
        answer = self.keep()
        then = parts(who=who(service="None", mode="dev"))
        aq.store_for(self.backend).put_door_parts("door-then", self.ana.key, ard._pack(then))
        self.now = {"columns": COLUMNS, "rows": []}
        with mock.patch.object(ar, "parts_now",
                               lambda b, r: parts(who=who(service="ops_walk", mode="entra"))):
            self.assertEqual(self.withheld(answer), (None, []))
        self.assertEqual(self.sql_reads, [])
        # another person's door, or a narrowed one, is still re-checked and withheld
        with mock.patch.object(ar, "parts_now",
                               lambda b, r: parts(who=who(principals="('employee:x',)"))):
            self.assertEqual(self.withheld(answer)[0], ar.MOVED)


class KeepsOutReadsTheDoor(unittest.TestCase):
    """``keeps_out`` over a throwaway Postgres database: the door's class counts, lineage
    and the guarded schema's relations, as the build writes them."""

    @classmethod
    def setUpClass(cls) -> None:
        from operating.tests import pg_testdb
        cls.name, cls.dsn = pg_testdb.create_db()
        from operating.pg import business_views as bv, door, sql_views
        import psycopg
        g = sql_views.guarded_schema()
        with psycopg.connect(cls.dsn, autocommit=True) as pg:
            pg.execute(f"CREATE SCHEMA {bv.SCHEMA}")
            pg.execute(f"CREATE SCHEMA {g}")
            pg.execute(f"CREATE TABLE {bv.SCHEMA}.{door.COUNTS} (view text, access_class "
                       "integer, col_class integer, rows bigint)")
            pg.execute(f"CREATE TABLE {bv.SCHEMA}.{door.LINEAGE} (view text, handle text)")
            for v in ("customer_balances", "sales_invoices", "emails", "comms_findings"):
                pg.execute(f"CREATE VIEW {g}.{v} AS SELECT 1 AS x")
            pg.execute(f"INSERT INTO {bv.SCHEMA}.{door.COUNTS} VALUES "
                       "('customer_balances', 1, 0, 10), ('customer_balances', 2, 0, 5), "
                       "('sales_invoices', 3, 0, 7), ('sales_invoices', 4, 0, 0)")
            pg.execute(f"INSERT INTO {bv.SCHEMA}.{door.LINEAGE} VALUES "
                       "('sales_invoices', 'h-hidden')")

    @classmethod
    def tearDownClass(cls) -> None:
        from operating.page_reads import pool_for
        from operating.tests import pg_testdb
        with contextlib.suppress(Exception):
            pool_for(cls.dsn).close()
        pg_testdb.drop_db(cls.name)

    def keeps(self, statement, classes, dclasses=(), hidden="{}", withheld=None,
              refused=(), doors=True):
        from operating.pg import door
        decided = {"settings": {door.HELD: door.ranges(classes), door.DHELD:
                                door.ranges(dclasses), "plx.d_hidden": hidden},
                   "withheld": withheld or {}, "refused": list(refused)}
        backend = NS(doors=NS(get=lambda r: (NS(decided=decided), self.dsn, None),
                              decide_now=lambda r: None) if doors else None)
        return ar.keeps_out(backend, NS(key="r", session=None), statement)

    def test_the_door_decides_what_it_keeps_out(self) -> None:
        sql = "SELECT customer, sum(amount_due) FROM customer_balances GROUP BY 1"
        self.assertIs(self.keeps(sql, [1, 2]), False)
        self.assertIs(self.keeps(sql, [1]), True)                 # class 2's 5 rows out
        self.assertIs(self.keeps(sql, [1], dclasses=[2]), False)
        self.assertIs(self.keeps(sql, []), True)                  # an empty door: nothing held
        self.assertIs(self.keeps(sql, [1, 2], withheld={"customer_balances": {"amount_due": 3}}),
                      True)                                       # masked cells
        self.assertIs(self.keeps(sql, [1, 2], refused=["customer_balances"]), True)
        # class 4 has no rows: holding it or not changes nothing
        inv = "SELECT count(*) FROM sales_invoices"
        self.assertIs(self.keeps(inv, [3]), False)
        self.assertIs(self.keeps(inv, [3], hidden='{"h-hidden"}'), True)
        self.assertIs(self.keeps(inv, [3], hidden='{"h-other"}'), False)
        # both views read: both decided
        self.assertIs(self.keeps(inv + " UNION ALL " + sql, [1, 2, 3]), False)
        self.assertIs(self.keeps(inv + " UNION ALL " + sql, [1, 3]), True)

    def test_what_it_cannot_see_is_not_decided(self) -> None:
        self.assertIsNone(self.keeps("SELECT * FROM emails", [1, 2, 3]))         # comms
        self.assertIsNone(self.keeps("SELECT * FROM comms_findings", [1, 2, 3]))  # derived
        self.assertIsNone(self.keeps(
            "SELECT * FROM customer_balances JOIN emails USING (handle)", [1, 2, 3]))
        self.assertIsNone(self.keeps("SELECT 1", [1, 2, 3]))                     # nothing named
        self.assertIsNone(self.keeps("SELECT * FROM customer_balances", [1, 2], doors=False))
        from operating.pg import door
        backend = NS(doors=NS(get=lambda r: None, decide_now=lambda r: None))
        self.assertIsNone(ar.keeps_out(backend, NS(key="r"), "SELECT 1 FROM customer_balances"))
        # a malformed door holds nothing: everything kept out (read again)
        backend = NS(doors=NS(get=lambda r: (NS(decided={"settings": {door.HELD: 5}}),
                                             self.dsn, None), decide_now=lambda r: None))
        self.assertIs(ar.keeps_out(backend, NS(key="r"), "SELECT 1 FROM customer_balances"),
                      True)

    def test_a_full_reader_is_the_owners_door_with_nothing_kept_out(self) -> None:
        from operating.pg import door
        from operator_api import ask_reopen_door as ard
        owner = NS(key="o", session=NS(full_mail=True))
        comms = {"plx.reader_self": '{"full": true, "ids": []}'}

        def full(classes, *, is_owner=True, mail=True, self_rule=comms, hidden="{}",
                 withheld=None, refused=()):
            decided = {"settings": {door.HELD: door.ranges(classes), door.DHELD: "{}",
                                    "plx.d_hidden": hidden},
                       "withheld": withheld or {}, "refused": list(refused)}
            backend = NS(doors=NS(get=lambda r: (NS(decided=decided), self.dsn, self_rule),
                                  decide_now=lambda r: None))
            reader = NS(key="o", session=NS(full_mail=mail))
            with mock.patch("operator_api.feedback.owner_open", lambda s: is_owner):
                return ard.full_reader(backend, reader)
        self.assertEqual(full([1, 2, 3, 4]), frozenset())
        self.assertEqual(full([1, 2, 3]), frozenset())   # class 4 holds no rows
        self.assertIsNone(full([1, 3]))                  # an owner-only/finance class not held
        self.assertIsNone(full([1, 2, 3], is_owner=False))
        self.assertIsNone(full([1, 2, 3], self_rule={"plx.reader_self": '{"full": false}'}))
        self.assertIsNone(full([1, 2, 3], self_rule=None))
        self.assertIsNone(full([1, 2, 3], hidden='{"h-hidden"}'))
        self.assertIsNone(full([1, 2, 3], withheld={"sales_invoices": {"total": 1}}))
        # a view refused to everyone (a rebuild state) is named back, not a narrowing
        self.assertEqual(full([1, 2, 3], refused=["measure_values"]),
                         frozenset({"measure_values"}))
        del owner


class HeavyEvidenceReopenBatchTests(unittest.TestCase):
    """Regression tests for the 13s heavy-evidence saved-chat reopen outlier (165+ person
    citations and shared door marks): batch/memoize within one call while preserving 100%
    strict ACL & people-exclusion parity."""

    def test_same_access_caches_per_door_mark(self) -> None:
        calls = 0

        def fake_kept(backend, mark, reader_key):
            nonlocal calls
            calls += 1
            return {"v": 1, "mark": mark}

        parts: dict = {}
        reader = NS(key="employee:r1")
        with mock.patch("operator_api.ask_reopen.kept_parts", side_effect=fake_kept), \
             mock.patch("operator_api.ask_reopen.parts_now", return_value={"v": 1}), \
             mock.patch("operator_api.ask_reopen.widened", return_value=False), \
             mock.patch("operator_api.ask_reopen.moved", return_value=["held"]):
            for _ in range(6):
                self.assertFalse(ar._same_access(NS(), reader, "mark-a", parts))
            self.assertEqual(calls, 1)
            self.assertFalse(ar._same_access(NS(), reader, "mark-b", parts))
            self.assertEqual(calls, 2)

    def test_person_directory_and_corresponds_batched_with_strict_exclusion_parity(self) -> None:
        import json
        import tempfile
        import uuid
        from contextlib import contextmanager
        from pathlib import Path
        from integrations.capture_mail import MailCaptureStore, visibility_scope
        from integrations.people_exclusion import PeopleExclusion
        from ontology import people_directory as pd

        with tempfile.TemporaryDirectory() as tmp:
            store = MailCaptureStore(Path(tmp))
            try:
                # Seed 60 staff mailboxes + 1 excluded staff mailbox; reader sees mailbox 0 only
                # for scoped test, or all non-excluded mailboxes for full-mail test.
                ids = [str(uuid.uuid5(uuid.NAMESPACE_DNS, f"staff-{i}.example.com")) for i in range(61)]
                excluded_oid = ids[-1]
                for idx, oid in enumerate(ids):
                    upn = f"user{idx}@example.com"
                    acl = json.dumps({"status": "derived", "kind": "mailbox_owner", "identities": [oid, upn]})
                    store.db.execute(
                        "INSERT INTO mailboxes (mailbox_id, upn, identities, resources, source_acl, "
                        "first_captured_at, identity_checked_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (oid, upn, json.dumps([oid, upn]), json.dumps([f"mail:{oid}"]), acl,
                         "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
                    )
                # Mailbox 0 corresponds with user1..user5 only
                for idx in range(1, 6):
                    rec = json.dumps({
                        "from": f"user{idx}@example.com",
                        "to": ["user0@example.com"],
                        "cc": [],
                        "subject": f"Note {idx}",
                    })
                    store.db.execute(
                        "INSERT INTO messages (l1_handle, mailbox_id, message_id, change_key, "
                        "folder_id, record, digest, body_status, attachments_status, recorded_at, "
                        "superseded_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                        (f"graph-mail://{ids[0]}/m{idx}@v1", ids[0], f"m{idx}", "v1", "inbox",
                         rec, f"d{idx}", "captured", "captured", "2026-12-01T00:00:00Z",
                         "2026-12-01T00:00:00Z"),
                    )
                store.db.commit()

                guard = PeopleExclusion([excluded_oid])
                handles = [f"graph-mail://{oid}/person/{oid}" for oid in ids]
                all_vis = set(ids)
                scoped_vis = {ids[0]}

                # 1. Full-mail reader: 61 person handles -> 1x pd.mailboxes + 1x pd.people, excluded withheld
                with mock.patch.object(pd, "mailboxes", wraps=pd.mailboxes) as m_boxes, \
                     mock.patch.object(pd, "people", wraps=pd.people) as m_people:
                    with visibility_scope():
                        results_full = [
                            store._decide_person(h, pd.parse_person_handle(h), guard, set(all_vis))
                            for h in handles
                        ]
                self.assertEqual(m_boxes.call_count, 1)
                self.assertEqual(m_people.call_count, 1)
                self.assertEqual(sum(1 for r in results_full if r is not None), 60)
                self.assertIsNone(results_full[-1])   # excluded person strictly withheld

                # 2. Scoped reader (1 mailbox): only self + 5 correspondents open; parity with unbatched
                with mock.patch.object(pd, "people", wraps=pd.people) as m_people_scoped:
                    with visibility_scope():
                        results_scoped = [
                            store._decide_person(h, pd.parse_person_handle(h), guard, set(scoped_vis))
                            for h in handles
                        ]
                self.assertEqual(m_people_scoped.call_count, 1)
                self.assertEqual(sum(1 for r in results_scoped if r is not None), 6)
                self.assertIsNone(results_scoped[-1])
                for idx in (0, 1, 5, 6, 30, 60):
                    unbatched = store._decide_person(
                        handles[idx], pd.parse_person_handle(handles[idx]), guard, set(scoped_vis)
                    )
                    self.assertEqual(results_scoped[idx], unbatched)
            finally:
                store.close()

        # 3. HostAccess.decide enters employee_gate.holding(gated) once for the batch
        from operator_api.workspace.object_workspace import HostAccess
        held_calls: list[object] = []

        @contextmanager
        def fake_holding(actor):
            held_calls.append(actor)
            yield actor

        fake_actor = NS(tenant="t", principals=frozenset({"employee:e1"}))
        fake_runtime = NS(employee_gate=NS(holding=fake_holding))
        fake_host = NS(
            per_call=lambda: contextmanager(lambda: (yield))(),
            tools=NS(item_gate=lambda actor, h: True),
        )
        access = HostAccess.__new__(HostAccess)
        access.host = fake_host
        access.runtime = fake_runtime
        access._state = lambda: (fake_actor, NS(may_read=lambda a, u: True), {})
        with mock.patch("operator_api.workspace.object_workspace._version_keys", return_value=None), \
             mock.patch("operator_api.workspace.object_workspace.read_ahead", return_value=False):
            decided = access.decide(["graph-mail://a/person/a", "graph-mail://b/person/b"])
        self.assertEqual(len(held_calls), 1)
        self.assertEqual(decided, {"graph-mail://a/person/a": None, "graph-mail://b/person/b": None})


if __name__ == "__main__":
    unittest.main()
