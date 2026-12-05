"""``operator_api/open_work_tool.store``: the person's own built-up store of work, every
age and every channel; an off or unreadable store says so; only the owner reads another
person's.
Evidence label: ``isolated-fixture`` (a fake pool and ``as_items``; the SQL is tested in
operating/tests/test_assist_matters)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from operator_api import open_work_tool as ow

NOW = datetime(2026, 11, 24, 17, 0, tzinfo=timezone.utc)


def matter(n, channel="mail", days=0, kind="conversation"):
    return {"item_id": f"{n:024x}", "kind_of_matter": kind, "state": "open", "channel": channel,
            "sender": f"p{n}", "subject": f"S{n}", "summary": f"Do {n}", "message": "q" * 100,
            "note": "n", "ask": "", "body": "", "basis_at": NOW - timedelta(days=days),
            "due_at": None, "still_open": days > 30}


class Pool:
    def connection(self): return self
    def __enter__(self): return self
    def __exit__(self, *e): return False


class Memory:
    def __init__(self, rows=None, fail=False): self.rows, self.fail, self.asked = rows or [], fail, []
    def items(self, reader, **kw):
        self.asked.append(kw)
        if self.fail: raise OSError("down")
        return self.rows


class Backend:
    def __init__(self, owner=False, memory=None):
        self.memory = memory or Memory()
        self.memory.pool = Pool()
        self.owner = owner
        self.autopilot_grant = None
    def _apa_is_owner(self, r): return self.owner
    def _apa_me(self, r): return {"vince@plx.example"}
    def _apa_pools(self, r): return ()
    def _apa_state(self): return None
    def _apa_rows(self, s): return []


class Reader: key = "k"


def run(backend, items, person="", status="ok", shown=True, older=0):
    got = {"items": items, "older": older, "status": status, "reason": "", "as_of": NOW}
    seen = {}

    def as_items(pg, owners, **kw):
        seen.update(kw, owners=owners)
        return got
    with patch("operating.assist_matters.as_items", as_items), \
            patch("operating.assist_matters.shown_to", return_value=shown), \
            patch("operating.autopilot_engine.load_draft", return_value={}):
        return ow.store(backend, Reader(), person=person), seen


class OpenWork(unittest.TestCase):
    def test_every_age_and_channel_is_read(self):
        out, seen = run(Backend(), [matter(1, "teams", 90), matter(2, "mail", 0)])
        self.assertTrue(seen["all_ages"])               # no 14-day window
        self.assertEqual([m["channel"] for m in out["items"]], ["teams", "mail"])

    def test_a_store_that_is_off_or_stale_says_so(self):
        out, _ = run(Backend(), [], status="off")
        self.assertEqual(out["status"], "off")
        out, _ = run(Backend(), [matter(1)], status="stale")
        self.assertEqual(out["status"], "stale")
        self.assertEqual(len(out["items"]), 1)

    def test_only_the_owner_reads_another_person(self):
        out, seen = run(Backend(owner=False), [matter(1)], person="x@plx.example")
        self.assertEqual(out["status"], "refused")
        self.assertEqual(out["items"], [])
        self.assertEqual(seen, {})                       # nothing was read
        out, seen = run(Backend(owner=True), [matter(1)], person="X@plx.example")
        self.assertEqual(seen["owners"], {"x@plx.example"})
        self.assertEqual(len(out["items"]), 1)

    def test_no_store_is_a_typed_status(self):
        b = Backend(); b.memory.pool = None
        out = ow.store(b, Reader())
        self.assertEqual(out["status"], "not_connected")
        self.assertEqual(out["items"], [])
        self.assertNotIn("plx.", out["reason"])

    def test_pool_falls_back_to_backend_pg_when_memory_unattached(self):
        from operator_api import assist_routes as routes
        fallback_pool = Pool()

        class WarmBackend(Backend):
            def __init__(self):
                super().__init__()
                self.memory = None
                self.pg_dsn = "postgresql://unit-test/db"

            def pg(self):
                return fallback_pool

        b = WarmBackend()
        self.assertIs(routes._pool(b), fallback_pool)
        out, _ = run(b, [matter(1)])
        self.assertEqual(out["status"], "ok")
        self.assertEqual(len(out["items"]), 1)


if __name__ == "__main__":
    unittest.main()
