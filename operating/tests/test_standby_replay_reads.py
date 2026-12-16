"""Standby reads that survive WAL replay (``operating.standby_route.survive`` / ``keyed_pages``).

12-15: link_judge's export on the Ask's standby (archive shipping, max_standby_archive_delay
30 s, hot_standby_feedback off) was cancelled "conflict with recovery" three times in a row: a
whole-table statement held the replay back. A long read is now short keyed pages, each repeated
when the replay cancels it; nothing is cut, and a read cancelled past the bound raises.
Evidence label: ``isolated-fixture`` (a stand-in connection that serves pages by key and cancels
the ones it is told to)."""
from __future__ import annotations

import re
import unittest
from typing import Any

from operating import standby_route as sr


class Conflict(Exception):
    sqlstate = "40001"


def conflict() -> Conflict:
    return Conflict("canceling statement due to conflict with recovery")


class Conn:
    """A stand-in autocommit connection over ``rows`` (key first): it answers the page
    statements ``keyed_pages`` sends, by key and limit, and cancels the statements numbered in
    ``cancel`` (1-based) as a replaying standby does."""

    def __init__(self, rows: list[tuple], cancel: set[int] = frozenset(), autocommit: bool = True):
        self.rows = sorted(rows)
        self.cancel = set(cancel)
        self.autocommit = autocommit
        self.statements = 0

    def execute(self, sql: str, args: dict[str, Any]) -> "Conn":
        self.statements += 1
        if self.statements in self.cancel:
            raise conflict()
        limit = int(re.search(r"LIMIT (\d+)", sql).group(1))
        after = args.get("plx_after")
        self.result = [r for r in self.rows if after is None or r[0] > after][:limit]
        return self

    def fetchall(self) -> list[tuple]:
        return self.result

    def fetchone(self) -> tuple:
        """A bound statement (``key_ranges``): the page's max key and its count."""
        keys = [r[0] for r in self.result]
        return (max(keys) if keys else None, len(keys))


class KeyedPagesTests(unittest.TestCase):
    def read(self, conn: Conn, page_rows: int) -> list[tuple]:
        return list(sr.keyed_pages(conn, "SELECT t.object_ids[1] AS k, t.subject FROM biz.emails t",
                                   "k", page_rows=page_rows, sleep=lambda s: None))

    def test_every_row_once_at_1_10_60_rows_with_cancelled_pages(self):
        for n in (1, 10, 60):
            for page_rows in (1, 7, 60, 100):
                with self.subTest(n=n, page_rows=page_rows):
                    rows = [(f"o{i:03d}", f"subject {i}") for i in range(n)]
                    conn = Conn(rows, cancel={1, 3, 4})     # the first page and later ones cut
                    got = self.read(conn, page_rows)
                    self.assertEqual(got, sorted(rows))        # none lost, none twice, in key order

    def test_each_page_is_its_own_short_statement_by_key(self):
        conn = Conn([(f"o{i:03d}", "") for i in range(20)])
        sent: list[tuple[str, dict]] = []
        real = conn.execute
        conn.execute = lambda sql, args: (sent.append((sql, dict(args))), real(sql, args))[1]
        self.read(conn, 7)
        self.assertEqual(len(sent), 3)                    # 7 + 7 + 6 rows: the short page ends it
        self.assertNotIn("plx_after", sent[0][1])
        self.assertIn("WHERE k > %(plx_after)s ORDER BY 1 LIMIT 7", sent[1][0])
        self.assertEqual((sent[1][1]["plx_after"], sent[2][1]["plx_after"]), ("o006", "o013"))

    def test_a_transaction_or_a_bad_page_size_is_refused(self):
        with self.assertRaises(ValueError):
            self.read(Conn([("a", "")], autocommit=False), 5)
        with self.assertRaises(ValueError):
            self.read(Conn([("a", "")]), 0)


class KeyRangesTests(unittest.TestCase):
    def test_the_ranges_cover_every_key_once_at_1_10_60_with_cancelled_bounds(self):
        for n in (0, 1, 10, 60):
            for page_rows in (1, 7, 60, 100):
                with self.subTest(n=n, page_rows=page_rows):
                    keys = [f"o{i:03d}" for i in range(n)]
                    conn = Conn([(k,) for k in keys], cancel={1, 2})
                    ranges = list(sr.key_ranges(conn, "SELECT t.object_ids[1] AS k FROM biz.emails t",
                                                "k", page_rows=page_rows, sleep=lambda s: None))
                    covered = [k for k in keys for lo, hi in ranges
                               if (lo is None or k > lo) and k <= hi]
                    self.assertEqual(covered, keys)            # each key in exactly one range
                    self.assertTrue(all(lo is None for lo, _ in ranges[:1]))


class SurviveTests(unittest.TestCase):
    def test_a_replay_cancel_is_repeated_and_anything_else_raised(self):
        calls = []

        def read():
            calls.append(1)
            if len(calls) < 3:
                raise conflict()
            return "rows"
        waits: list[float] = []
        self.assertEqual(sr.survive(read, sleep=waits.append), "rows")
        self.assertEqual(waits, [sr.CONFLICT_BACKOFF_S, 2 * sr.CONFLICT_BACKOFF_S])

        def broken():
            raise Conflict("deadlock detected")         # 40001 but no replay: never repeated
        with self.assertRaises(Conflict):
            sr.survive(broken, sleep=lambda s: self.fail("repeated"))

    def test_cancelled_past_the_bound_raises_never_a_partial_answer(self):
        calls = []

        def always():
            calls.append(1)
            raise conflict()
        with self.assertLogs("operating.standby_route", "ERROR"), self.assertRaises(Conflict):
            sr.survive(always, tries=3, sleep=lambda s: None)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
