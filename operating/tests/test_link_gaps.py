"""``operating.pg.link_gaps``: a served record with no key-named link while the object it
names is served is a gap, for every fk link type the schema declares (none listed by
hand); a row its binding's filter leaves out, one naming nothing and one naming an object
not served are counted, never gaps; the repair queues each record once and one batch at a
time (12-01: 38,623 such records since the delta began)."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from operating.pg import link_gaps as lg
from ontology.project import object_id_of


def _schema():
    def binding(bid, key):
        return {"id": bid, "source": "portal_api", "relation": bid, "key": key}
    types = {"Task": {"bindings": [binding("t.task", ["id"])]},
             # a relation the Portal ETL re-inserts under fresh ids (ETL_REINSERTED)
             "Copy": {"bindings": [dict(binding("c.copy", ["id"]),
                                        relation="public.app_production_task")]},
             "Order": {"bindings": [binding("o.order", ["id"])]},
             "Note": {"bindings": [binding("n.note", ["id"])]}}
    fk = {"kind": "fk", "from_binding": "t.task", "to_binding": "o.order",
          "pairs": [{"from": "order_id", "to": "id", "compare": "text_id"}],
          "where": [{"path": "kind", "op": "eq", "value": "AO"}]}
    links = {"Task.order": {"bindings": [fk]},
             # not key-named: the pair's ``to`` is not the target's key
             "Task.by_code": {"bindings": [dict(fk, pairs=[{"from": "order_id",
                                                            "to": "code"}])]},
             # not a foreign key
             "Task.lead": {"bindings": [dict(fk, kind="lead")]},
             "Note.task": {"bindings": [{"kind": "fk", "from_binding": "n.note",
                                         "to_binding": "t.task",
                                         "pairs": [{"from": "task", "to": "id"}]}]},
             "Copy.order": {"bindings": [{"kind": "fk", "from_binding": "c.copy",
                                          "to_binding": "o.order",
                                          "pairs": [{"from": "mo_id", "to": "id"}]}]}}
    return SimpleNamespace(object_types=types, link_types=links)


class _Pg:
    def __init__(self, candidates, served, queued=0):
        self.candidates, self.served, self.queued = candidates, set(served), queued
        self.written: list = []

    def execute(self, sql, params=()):
        if sql is lg.CANDIDATES:
            return iter(self.candidates.get((params[0], params[2]), []))
        if sql is lg.SERVED:
            return iter([(i,) for i in params[0] if i in self.served])
        if "count(*)" in sql:
            return SimpleNamespace(fetchone=lambda: (self.queued,))
        raise AssertionError(sql)

    def cursor(self):
        pg = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def executemany(self, sql, rows):
                pg.written.extend(rows)
        return Cur()


class _Captures:
    def __init__(self, rows):
        self.by_key = rows

    def rows(self, source, key):
        return self.by_key.get(key, [])


def _handle(n):
    return f'api://t.task/%7B%22id%22%3A%22{n}%22%7D@5a1c29f59e06162d-1'


class LinkGaps(unittest.TestCase):
    def test_key_named_fk_links_are_read_from_the_schema(self):
        self.assertEqual([lid for lid, *_ in lg.key_named(_schema())],
                         ["Copy.order", "Note.task", "Task.order"])

    def test_only_a_served_named_object_with_no_link_is_a_gap(self):
        order = lambda v: object_id_of("Order", "o.order", {"id": v})  # noqa: E731
        rows = {("t.task", '{"id":"1"}'): [{"order_id": "42", "kind": "AO"}],   # int form
                ("t.task", '{"id":"2"}'): [{"order_id": "o-9", "kind": "AO"}],  # not served
                ("t.task", '{"id":"3"}'): [{"order_id": None, "kind": "AO"}],   # names none
                ("t.task", '{"id":"4"}'): [{"order_id": "o-1", "kind": "BC"}]}  # filtered
        cands = {("t.task", "Task.order"): [(f"Task:t:{n}", _handle(n)) for n in "12345"],
                 # copies of an ETL re-inserted relation: counted, never a gap (12-01)
                 ("c.copy", "Copy.order"): [("Copy:c:1", _handle(1)),
                                            ("Copy:c:2", _handle(2))]}
        pg = _Pg(cands, served={order(42), order("o-1")})
        counts, gaps = lg.audit(pg, _Captures(rows), _schema(), "2026-11-05")
        self.assertEqual(counts["Task.order"], {"checked": 5, "gap": 1, "target_missing": 1,
                                                "no_value": 1, "filtered": 1, "unread": 1})
        self.assertEqual(gaps, {"Task.order": ["Task:t:1"]})
        self.assertEqual(counts["Copy.order"]["etl_copies"], 2)
        self.assertEqual(counts["Copy.order"]["gap"], 0)

    def test_the_repair_queues_each_record_once_and_one_batch_at_a_time(self):
        for n in (1, 10, 60):
            gaps = {"A.x": [f"R:{i}" for i in range(n)], "B.y": [f"R:{i}" for i in range(n)]}
            ids = lg.to_queue(gaps, 10_000)
            self.assertEqual(ids, [f"R:{i}" for i in range(n)])
            self.assertEqual(len(lg.to_queue(gaps, 7)), min(7, n))
            pg = _Pg({}, ())
            self.assertEqual(lg.queue(pg, "lbl", ids), {"queued": n, "label": "lbl"})
            self.assertEqual(sorted(r[0] for r in pg.written), sorted(ids))
        busy = _Pg({}, (), queued=3)
        got = lg.queue(busy, "lbl", ["R:1"])
        self.assertEqual((got["queued"], busy.written), (0, []))
        self.assertIn("3 entries of lbl still queued", got["refused"])


if __name__ == "__main__":
    unittest.main()
