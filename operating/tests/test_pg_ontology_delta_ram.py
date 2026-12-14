"""Regression tests for bounded RAM in ``ontology_delta --follow``,
``prime_pg_facts`` / ``_read_pg_facts_parallel``, ``PgStoreReader`` slice streaming,
and ``autopilot_fast.serve``."""
from __future__ import annotations

from datetime import datetime, timezone
import io
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from operating import autopilot_fast
from operating import ontology_tools_traverse as tt
from operating.pg import ontology_delta, ontology_reader

ROOT = Path(__file__).resolve().parents[2]


class _FakeServerCursor:
    """Server-side cursor double: fails loudly if ``fetchall`` is ever called."""

    def __init__(self, rows: list[tuple]) -> None:
        self._rows = list(rows)
        self._pos = 0
        self.itersize = 0
        self.fetchmany_calls = 0

    def fetchall(self) -> list[tuple]:
        raise AssertionError("fetchall() must not be called on streamed slice cursors")

    def fetchmany(self, size: int = 1) -> list[tuple]:
        self.fetchmany_calls += 1
        part = self._rows[self._pos:self._pos + size]
        self._pos += len(part)
        return part


class SliceStreamingMemoryTests(unittest.TestCase):
    def test_fold_plain_slice_cursor_streams_and_caps_handles_early(self):
        rows = [
            ("Email", "[]", f"graph-mail://m/{i}", "~") for i in range(25)
        ] + [
            ("Email", '["pii"]', "graph-mail://m/999", "2026-12-01T00:00:00.000000Z"),
            ("Order", "[]", "", "~"),
            ("Order", "[]", "sharepoint://sp/1", "~"),
            ("Order", "[]", "sharepoint://sp/2", "2026-11-01T00:00:00.000000Z"),
            ("PreOver", "[]", None, "~"),
            ("PreOver", '["hr"]', None, "2026-10-01T00:00:00.000000Z"),
        ]
        cur = _FakeServerCursor(rows)
        with mock.patch.object(ontology_reader, "_SLICE_STREAM_BATCH", 4):
            folded = ontology_reader._fold_plain_slice_cursor(
                cur, cap=5, pre_over=("PreOver",),
            )
        self.assertGreater(cur.fetchmany_calls, 5)
        # Email passed cap=5 open handles -> handles dropped to None, markings preserved
        self.assertEqual(folded["Email"][1], None)
        self.assertEqual(
            folded["Email"][0],
            {"[]": "~", '["pii"]': "2026-12-01T00:00:00.000000Z"},
        )
        # Order stayed below cap -> exact handles preserved
        self.assertEqual(folded["Order"][0], {"[]": "~"})
        self.assertEqual(
            folded["Order"][1],
            {"sharepoint://sp/1": "~", "sharepoint://sp/2": "2026-11-01T00:00:00.000000Z"},
        )
        # PreOver passed pre_over -> handles stay None even though SQL returned NULL
        self.assertEqual(folded["PreOver"][1], None)
        self.assertEqual(
            folded["PreOver"][0],
            {"[]": "~", '["hr"]': "2026-10-01T00:00:00.000000Z"},
        )

    def test_fold_plain_slice_cursor_closed_handles_do_not_trip_open_cap(self):
        rows = [
            ("Receipt", "[]", f"sharepoint://r/{i}", "2026-11-01T00:00:00.000000Z")
            for i in range(12)
        ] + [
            ("Receipt", "[]", "sharepoint://r/open-1", "~"),
        ]
        cur = _FakeServerCursor(rows)
        folded = ontology_reader._fold_plain_slice_cursor(cur, cap=3)
        self.assertIsNotNone(folded["Receipt"][1])
        self.assertEqual(len(folded["Receipt"][1]), 13)

    def test_grouped_slices_delegates_to_folded_slices(self):
        rows = [
            ("Email", "[]", f'["graph-mail://m/{i}"]', "~") for i in range(8)
        ]
        tools = object.__new__(tt.TraverseTools)
        tools.store = mock.MagicMock()
        tools.store.conn.execute.return_value = iter(rows)
        with mock.patch.object(tt, "HOP_SCAN_CAP", 3):
            out = tools._grouped_slices("SELECT 1", {})
        self.assertEqual(out, {"Email": ({"[]": "~"}, None)})


class ParallelFactsStreamingTests(unittest.TestCase):
    def test_read_pg_facts_parallel_uses_folded_link_marks_and_propagates_over_cap(self):
        over_seen: list[tuple[str, tuple[str, ...]]] = []

        class _FakePg:
            def execute(self, sql, params=None):
                m = mock.MagicMock()
                m.fetchone.return_value = ("snap-1",)
                return m

            def cursor(self):
                cm = mock.MagicMock()
                cm.__enter__.return_value = cm
                return cm

        class _FakeReader:
            def __init__(self, idx: int) -> None:
                self.idx = idx
                self.lock = threading.RLock()
                self.conn = mock.MagicMock()
                self.conn._lock = threading.RLock()
                self.conn._pg = _FakePg()
                self.conn.postgres = True
                self.link_marks_called = False
                self.link_marks_folded_called = False

            def link_odd(self):
                return []

            def link_marks(self, schemes, name=None):
                self.link_marks_called = True
                raise AssertionError("raw link_marks(name=None) must not be called")

            def link_marks_folded(self, schemes, *, cap=5000):
                self.link_marks_folded_called = True
                return {"Email.sent_by_person": ({"[]": "~"}, None)}

            def range_slice_folded(self, kind, schemes, lo, hi, *, collate="", over=(), cap=5000):
                over_seen.append((kind, tuple(sorted(over))))
                if kind == "object":
                    if lo is None:
                        return {"Email": ({"[]": "~"}, None), "Order": ({"[]": "~"}, {})}
                    return {"Email": ({"[]": "~"}, None if "Email" in over else {"graph-mail://x": "~"})}
                return {"EventA": ({"[]": "~"}, {})}

            def close(self):
                pass

        created: list[_FakeReader] = []

        def fake_open(*_args, **_kwargs):
            r = _FakeReader(len(created))
            created.append(r)
            return r

        with mock.patch("operating.pg.ontology_reader.PgStoreReader.open", side_effect=fake_open), \
             mock.patch.object(tt, "_pg_identity", return_value=("/tmp/m", {"data_version": "1"})), \
             mock.patch.object(tt, "_pg_key_bounds", side_effect=lambda _cur, kind, _p:
                               [None, "m", None] if kind == "object" else [None, None]), \
             mock.patch("ontology.pg_byte_order.key_collate", return_value=' COLLATE "C"'), \
             mock.patch.object(tt, "_fact_value", return_value=()), \
             mock.patch.object(tt, "_range_event_types", return_value=({}, {})), \
             mock.patch("operating.ontology_tools.OntologyTools", side_effect=lambda r, _p: mock.MagicMock(store=r)), \
             mock.patch.object(tt, "TraverseTools", side_effect=lambda base: mock.MagicMock(store=base.store)):
            identity, facts = tt._read_pg_facts_parallel("postgresql:///test", (), workers=1)

        self.assertEqual(identity[1]["data_version"], "1")
        self.assertTrue(created[0].link_marks_folded_called)
        self.assertFalse(created[0].link_marks_called)
        self.assertEqual(facts[("slices", "link")], {"Email.sent_by_person": ({"[]": "~"}, None)})
        self.assertEqual(facts[("slices", "object")]["Email"], ({"[]": "~"}, None))
        obj_overs = [ov for kind, ov in over_seen if kind == "object"]
        self.assertEqual(len(obj_overs), 2)
        self.assertIn(("Email",), obj_overs)


class DeltaReclaimAndCloseTests(unittest.TestCase):
    def test_reclaim_memory_clears_loaded_facts_cache_and_calls_gc(self):
        with tt._LOADED_LOCK:
            tt._LOADED[("/tmp/fake", '{"v": 1}')] = {"audience_keys": ("a",)}
        with mock.patch("gc.collect") as gc_collect:
            ontology_delta._reclaim_memory()
        self.assertEqual(gc_collect.call_count, 1)
        with tt._LOADED_LOCK:
            self.assertEqual(tt._LOADED, {})

    def test_apply_listed_reclaims_after_each_applied_layer(self):
        results = [
            {"layer": "l1.sqlite", "applied": True, "owned": 5},
            {"layer": "l2.sqlite", "applied": False, "reason": "already_applied", "owned": 3},
            {"layer": "l3.sqlite", "applied": True, "owned": 7},
        ]
        with mock.patch.object(ontology_delta, "_feed_mark", return_value=1), \
             mock.patch.object(ontology_delta, "apply_layer", side_effect=results), \
             mock.patch.object(ontology_delta, "recompute_whole_steps", return_value={"pending": False}), \
             mock.patch.object(ontology_delta, "recompute_person_links", return_value={"pending": False}), \
             mock.patch.object(ontology_delta, "recompute_sender_links", return_value={"pending": False}), \
             mock.patch.object(ontology_delta, "_reclaim_memory") as reclaim:
            out = ontology_delta.apply_listed(
                ["/tmp/l3.sqlite", "/tmp/l2.sqlite", "/tmp/l1.sqlite"],
                "postgresql:///test",
                log=io.StringIO(),
            )
        self.assertEqual(out["applied_now"], 2)
        self.assertEqual(reclaim.call_count, 2)

    def test_apply_layer_closes_newer_sqlite_connections(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "l1.sqlite"
            top = Path(tmp) / "l2.sqlite"
            for p, oid in ((base, "Order:1"), (top, "Order:2")):
                c = sqlite3.connect(p)
                c.execute("CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT)")
                c.execute("INSERT INTO store_meta VALUES ('content_digest', 'sha256:abc')")
                c.execute("CREATE TABLE delta_owned (object_id TEXT PRIMARY KEY)")
                c.execute("INSERT INTO delta_owned VALUES (?)", (oid,))
                c.commit()
                c.close()

            opened: list[sqlite3.Connection] = []
            real_connect = sqlite3.connect

            def tracked_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                opened.append(conn)
                return conn

            fake_pg = mock.MagicMock()
            fake_cur = mock.MagicMock()
            fake_cur.fetchone.return_value = ({"content_digest": "sha256:other"},)
            fake_pg.__enter__.return_value = fake_pg
            fake_pg.cursor.return_value.__enter__.return_value = fake_cur

            with mock.patch.object(ontology_delta.sqlite3, "connect", side_effect=tracked_connect), \
                 mock.patch("psycopg.connect", return_value=fake_pg), \
                 mock.patch.object(ontology_delta.comms, "attach"):
                res = ontology_delta.apply_layer(base, "postgresql:///test", newer=[top])

            self.assertEqual(res["reason"], "other_generation")
            self.assertEqual(len(opened), 2)
            for conn in opened:
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")


class AutopilotFastAndSystemdTests(unittest.TestCase):
    def test_autopilot_serve_trims_heap_across_cycles_and_reloads(self):
        import itertools
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            ticks = itertools.count(0.0, 600.0)
            stops = iter([False, False, True])
            ctxs: list[mock.MagicMock] = []

            def make_ctx():
                c = mock.MagicMock()
                c.stale.return_value = False
                c.run.return_value = {"events": 1}
                ctxs.append(c)
                return c

            with mock.patch.object(autopilot_fast, "signal_times", return_value={"mail": 1.0}), \
                 mock.patch.object(autopilot_fast, "idle", return_value=False), \
                 mock.patch.object(autopilot_fast, "_trim_heap") as trim:
                ran = autopilot_fast.serve(
                    state,
                    queue=None,
                    load=make_ctx,
                    environ={},
                    clock=lambda: datetime(2026, 12, 3, tzinfo=timezone.utc),
                    out=lambda _s: None,
                    stop=lambda: next(stops),
                    sleep=lambda _s: None,
                    monotonic=lambda: next(ticks),
                    backstop_s=0.0,
                    reload_s=500.0,
                )
            self.assertEqual(ran, 2)
            self.assertEqual(len(ctxs), 2)
            self.assertGreaterEqual(trim.call_count, 3)

    def test_systemd_units_set_malloc_arena_max(self):
        for name in (
            "plx-ontology-pg-follow.service",
            "plx-delta.service",
            "plx-autopilot-fast-serve.service",
            "plx-autopilot-follow.service",
        ):
            text = (ROOT / "deploy" / "systemd" / name).read_text(encoding="utf-8")
            self.assertIn("Environment=MALLOC_ARENA_MAX=4", text, name)


# downstream of the decision: cycles here are decided by the old rules, scripted
# (``autopilot_rules_model``); who decides is tested in ``test_autopilot_propose``
from operating.tests.autopilot_rules_model import rules_decide  # noqa: E402
setUpModule, tearDownModule = rules_decide()


if __name__ == "__main__":
    unittest.main()
