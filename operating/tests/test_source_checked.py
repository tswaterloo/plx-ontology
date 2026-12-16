"""``operating.pg.source_checked``: every source binding says when its source last confirmed
which records exist, and how (12-09: 36 Portal relations had no deletion check since Oct
28-30 and no reader could tell). A Portal key scan later than the last full traversal is the
confirmation; a family states a whole read or its oldest unit's read; nothing stated is
said, never a guessed time."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
import unittest

from operating.pg import source_checked as sc


def _mirror(states, scans):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE relation_state (relation TEXT, last_full_traversal_at TEXT, "
               "last_refresh_at TEXT)")
    db.execute("CREATE TABLE absence_scan (relation TEXT, state TEXT, started_at TEXT)")
    db.executemany("INSERT INTO relation_state VALUES (?, ?, ?)", states)
    db.executemany("INSERT INTO absence_scan VALUES (?, ?, ?)", scans)
    return db


def _schema():
    def b(bid, source, relation):
        return {"id": bid, "source": source, "relation": relation, "key": ["id"]}
    return SimpleNamespace(object_types={
        "MoLine": {"bindings": [b("p.mo_lines", "portal_api", "public.mo_line")]},
        "Po": {"bindings": [b("p.po", "portal_api", "public.po"),
                            b("p.never", "portal_api", "public.never")]},
        "BcItem": {"bindings": [b("bc.items", "bc", "items")]},
        "Event": {"bindings": [b("m.events", "meetings", "calendarEvents")]},
        "Email": {"bindings": [b("g.messages", "graph_mail", "messages")]},
        "Odd": {"bindings": [{"id": "x.no_relation", "source": "bc", "key": ["id"]}]}},
        link_types={})


class SourceCheckedTests(unittest.TestCase):
    def test_each_binding_says_when_and_how_its_records_were_last_confirmed(self):
        mirror = _mirror([("public.mo_line", "2026-10-30T16:04:15Z", "2026-12-04T06:19:35Z"),
                          ("public.po", "2026-12-08T10:00:00Z", "2026-12-08T10:00:00Z")],
                         [("public.mo_line", "complete", "2026-12-09T03:00:00Z"),
                          ("public.mo_line", "in_progress", "2026-12-09T05:00:00Z"),
                          ("public.po", "complete", "2026-12-01T00:00:00Z")])
        freshness = {"bc": {"items": {"last_full_traversal_at": "2026-12-09T01:10:34Z",
                                      "last_refresh_at": "2026-12-09T01:10:34Z"}},
                     "meetings": {"calendarEvents": {"unit_times": [
                         "2026-12-09T01:03:00Z", "2026-12-08T22:00:00Z"]}},
                     "graph_mail": {"messages": {"last_full_traversal_at": None,
                                                 "last_refresh_at": "2026-12-08T22:04:28Z"}}}
        got = {r["source"]: r for r in sc.rows(_schema(), freshness, mirror)}
        self.assertNotIn("x.no_relation", got)
        mo = got["p.mo_lines"]
        self.assertEqual((mo["checked_by"], mo["checked_at"][:19], mo["refreshed_at"][:10],
                          mo["check_in_progress_since"][:13]),
                         ("key_scan", "2026-12-09T03:00:00", "2026-12-04", "2026-12-09T05"))
        # a full traversal after the last key scan is the later confirmation
        self.assertEqual((got["p.po"]["checked_by"], got["p.po"]["checked_at"][:10]),
                         ("full_traversal", "2026-12-08"))
        self.assertEqual((got["p.never"]["checked_by"], got["p.never"]["checked_at"]),
                         ("not_stated", None))
        self.assertEqual(got["bc.items"]["checked_by"], "full_read")
        self.assertEqual((got["m.events"]["checked_by"], got["m.events"]["checked_at"][:13]),
                         ("oldest_unit_read", "2026-12-08T22"))
        self.assertEqual((got["g.messages"]["checked_by"], got["g.messages"]["checked_at"],
                          got["g.messages"]["refreshed_at"][:10]),
                         ("not_stated", None, "2026-12-08"))

    def test_current_through_is_the_newest_read_and_a_retired_table_is_said(self):
        """12-15: the model was told mail was current to 12-13 and Teams to 11-10 (one
        quiet folder's and one chat's read) and the Portal stale since 12-05 (a table the
        Portal no longer offers), while all were read within the hour."""
        import json
        mirror = _mirror([("public.mo_line", None, "2026-12-15T20:00:00Z"),
                          ("public.po", None, "2026-12-05T08:09:36Z")], [])
        mirror.execute("CREATE TABLE upstream_catalog (id INTEGER, fetched_at TEXT, "
                       "relations_json TEXT)")
        mirror.execute("INSERT INTO upstream_catalog VALUES (1, 'x', ?)",
                       (json.dumps({"public.mo_line": {}, "public.never": {}}),))
        freshness = {"graph_mail": {"messages": {"last_refresh_at": "2026-12-13T23:04:02Z"}},
                     "meetings": {"calendarEvents": {"unit_times": [
                         "2026-12-15T19:09:00Z", "2026-12-01T00:00:00Z"]}}}
        got = {r["source"]: r for r in sc.rows(
            _schema(), freshness, mirror, {"graph_mail": "2026-12-15T19:42:48Z"})}
        mail = got["g.messages"]
        self.assertEqual((mail["refreshed_at"][:10], mail["current_through"][:16]),
                         ("2026-12-13", "2026-12-15T19:42"))
        self.assertEqual(got["m.events"]["current_through"][:13], "2026-12-15T19")
        self.assertEqual((got["p.po"]["offered"], got["p.mo_lines"]["offered"]), (False, True))
        self.assertEqual(got["p.mo_lines"]["current_through"][:13], "2026-12-15T20")
        self.assertIsNone(got["bc.items"]["current_through"])   # nothing stated: none

    def test_an_unreadable_mirror_states_nothing_for_the_portal(self):
        got = {r["source"]: r for r in sc.rows(_schema(), {}, None)}
        self.assertEqual({got[b]["checked_by"] for b in ("p.mo_lines", "p.po")}, {"not_stated"})
        self.assertTrue(all(got[b]["checked_at"] is None for b in got))


if __name__ == "__main__":
    unittest.main()
