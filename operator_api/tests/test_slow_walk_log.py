"""A record page's walk past ``SLOW_WALK_SECONDS`` says where its time went: each task (the
documents, the process, every hop, the timeline), when it started, how long it ran and on
which thread, so a first read that ran minutes (12-17: the biggest customer, ~7 min once,
its re-reads 10-40 s) can be told apart: one slow read, or every task one after another
on one thread (not spread). Names and timings only, never a value read."""
from __future__ import annotations

import json
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from operator_api.workspace import object_workspace as ow


def answer(tool, args):
    if tool == "plx.around":
        return {"objects": [{"object_id": "SalesOrder:1", "object_type": "SalesOrder",
                             "display": {"untrusted_text": "secret-name"}}], "set": "s1"}
    if tool == "plx.timeline":
        return {"events": []}
    if tool == "plx.process":
        return {"error": {"code": "no_process"}}
    return {"documents": [], "completeness": {}}


def walk(spread=None):
    fake = SimpleNamespace(
        access=SimpleNamespace(read=None), sources=None,
        tools={"plx.process": {}, ow.DOCUMENTS_TOOL: {}}, _call=answer,
        _listed=ow.ObjectWorkspace._listed,
        _documents_marked=lambda pages: {"status": "read"},
        _documents_unserved=lambda: {"status": "not_configured"})
    card = {"object": {"object_type": "Customer"},
            "linked_counts": [{"link_type": f"Rel{i}.customer", "direction": "reverse",
                               "count": 3} for i in range(3)]}
    token = ow.WORKSPACE_SPREAD.set(spread) if spread is not None else None
    try:
        return ow.ObjectWorkspace._walk(fake, "Customer:c1", card)
    finally:
        if token is not None:
            ow.WORKSPACE_SPREAD.reset(token)


class SlowWalkLogged(unittest.TestCase):
    def lines(self, **kw):
        with mock.patch.object(ow, "SLOW_WALK_SECONDS", 0.0), \
                self.assertLogs("operator_api.walk", "INFO") as got:
            walk(**kw)
        return [json.loads(r.getMessage()) for r in got.records]

    def test_every_task_is_named_with_its_time_and_thread(self):
        line, = self.lines()
        self.assertEqual(line["slow_walk"], "Customer:c1")
        self.assertFalse(line["spread"])
        self.assertEqual([t["task"] for t in line["tasks"]],
                         ["documents", "process", "hop Rel0.customer reverse",
                          "hop Rel1.customer reverse", "hop Rel2.customer reverse", "timeline"])
        self.assertTrue(all(t["thread"] == threading.current_thread().name
                            and t["s"] >= 0 and t["at"] >= 0 for t in line["tasks"]))
        self.assertEqual(line["threads"], 1)
        self.assertNotIn("secret-name", json.dumps(line))   # nothing read is said

    def test_a_spread_walk_names_the_threads_and_the_tasks_never_started(self):
        def spread(call, tasks, late):
            done = []

            def run(task):
                done.append(task(call))
            t = threading.Thread(target=run, args=(tasks[0],), name="app-read-walk-0")
            t.start()
            t.join()
            return done + [task(call) for task in tasks[1:]]
        line, = self.lines(spread=spread)
        self.assertTrue(line["spread"])
        self.assertEqual(line["tasks"][0]["thread"], "app-read-walk-0")
        self.assertEqual(line["threads"], 2)

        def cut(call, tasks, late):   # a spread cut short: the rest never started
            return [tasks[0](call)]
        with mock.patch.object(ow, "SLOW_WALK_SECONDS", 0.0), \
                self.assertLogs("operator_api.walk", "INFO") as got, \
                self.assertRaises(TimeoutError):
            walk(spread=cut)
        line = json.loads(got.records[0].getMessage())
        self.assertEqual(sum(1 for t in line["tasks"] if t.get("not_started")), 5)

    def test_a_walk_under_the_bound_says_nothing(self):
        with mock.patch.object(ow, "SLOW_WALK_SECONDS", 3600.0), \
                mock.patch.object(ow.WALK_LOG, "info") as said:
            walk()
        said.assert_not_called()


if __name__ == "__main__":
    unittest.main()
