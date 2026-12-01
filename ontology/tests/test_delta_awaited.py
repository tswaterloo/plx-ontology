"""The delta's waiting records stay bounded (12-01 review of the awaited table): a wait
older than ``AWAIT_DAYS`` expires, counted by type; each cycle checks at most its share
of the waited-on objects, in rotation, so every wait is still checked and none twice in a
round, at 1, 10 and 60 records; a met wait opens its record."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest

from ontology import delta
from ontology import delta_awaited as aw

NOW = dt.datetime(2026, 12, 1, 18, 0, tzinfo=dt.timezone.utc)


def _at(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class _Base:
    """The served store: holds ``present``."""

    def __init__(self, present=()):
        self.present = set(present)
        self.asked: list[str] = []

    def exists(self, ids):
        self.asked.extend(ids)
        return {i for i in ids if i in self.present}


class AwaitedBounds(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.state = delta.State(self.root / "state.sqlite")
        self.addCleanup(self.state.close)

    def wait(self, n, since, kind="SalesInvoice"):
        rows = [(f"{kind}:b:{{\"id\":{i}}}", "portal_api", json.dumps(["rel", f"k{i}"]),
                 _at(since)) for i in range(n)]
        self.state.conn.executemany("INSERT INTO awaited VALUES (?, ?, ?, ?)", rows)
        return [r[0] for r in rows]

    def test_old_waits_expire_counted_by_type_and_young_ones_stay(self):
        self.wait(3, NOW - dt.timedelta(days=aw.AWAIT_DAYS, hours=1), kind="Product")
        self.wait(2, NOW - dt.timedelta(hours=1))
        _arrived, counts = self.state.arrived(_Base(), now=NOW)
        self.assertEqual(counts["expired"], {"records": 3, "waits": 3,
                                             "by_type": {"Product": 3}})
        self.assertEqual((counts["records"], counts["targets"]), (2, 2))
        self.assertEqual(counts["oldest"], _at(NOW - dt.timedelta(hours=1)))
        # nothing left to expire the next cycle; the young waits are still there
        _arrived, again = self.state.arrived(_Base(), now=NOW)
        self.assertEqual(again["expired"]["records"], 0)
        self.assertEqual(again["records"], 2)

    def test_each_cycle_checks_its_share_in_rotation_and_every_wait_is_reached(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.state.conn.execute("DELETE FROM awaited")
                self.state.put(aw.CURSOR, "")
                targets = self.wait(n, NOW - dt.timedelta(minutes=5))
                cap = 7
                base = _Base()
                rounds = -(-n // cap)
                checked: list[str] = []
                for _ in range(rounds):
                    _arrived, counts = self.state.arrived(base, now=NOW, cap=cap)
                    self.assertLessEqual(counts["checked"], cap)
                    self.assertEqual(counts["targets"], n)
                    checked += base.asked
                    base.asked = []
                # one round: every waited-on object checked, none twice, none lost
                self.assertEqual(sorted(checked), sorted(targets))
                # the object of the last one arrives: its record opens once in a round
                base.present = {targets[-1]}
                opened = {}
                for _ in range(rounds):
                    arrived, counts = self.state.arrived(base, now=NOW, cap=cap)
                    for source, keys in arrived.items():
                        opened.setdefault(source, []).extend(keys)
                self.assertEqual(opened, {"portal_api": [("rel", f"k{n - 1}")]})

    def test_a_record_with_no_wait_left_is_one_indexed_delete(self):
        self.wait(2, NOW)
        self.state.await_targets({"portal_api": {("rel", "k0"): set(),
                                                 ("rel", "k1"): {"SalesInvoice:b:{\"id\":1}"},
                                                 ("rel", "k9"): set()}})
        left = self.state.conn.execute("SELECT target, key FROM awaited").fetchall()
        self.assertEqual(left, [("SalesInvoice:b:{\"id\":1}", json.dumps(["rel", "k1"]))])
        plan = " ".join(r[-1] for r in self.state.conn.execute(
            "EXPLAIN QUERY PLAN DELETE FROM awaited WHERE source = ? AND key = ? AND "
            "target NOT IN (SELECT value FROM json_each(?))", ("s", "k", "[]")))
        self.assertIn("awaited_by_record", plan)


if __name__ == "__main__":
    unittest.main()
