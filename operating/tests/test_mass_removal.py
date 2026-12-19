"""Portal deletions a key scan found reach the served store set-based
(``operating.pg.mass_removal``), never through the delta's per-record queue
(``ontology.delta.portal_changes``), and both alarms say when they do not
(``operating.ops_alarms_portal``).

A real mirror (``SourceMirror`` over a fake Workbench API that honours the service's
documented cursor) takes real key scans; the served objects sit in a scratch Postgres with
every migration (the PG tests skip without a server)."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import timedelta
import json
from pathlib import Path
import random
import tempfile
import time
import unittest
from unittest import mock

from integrations.source_mirror import SourceMirror
from integrations.tests.test_source_mirror import (ALL, BASE, KEY, OPS, Clock,
                                                    FakeWorkbench)
from integrations.workbench_read_api import WorkbenchReadApiClient
from operating.pg import mass_removal as mr

REL = "public.app_line"
BINDING = "gen.public.app_line"
TYPE = "RelPublicAppLine"


class DocumentedCursorFake(FakeWorkbench):
    """The fake service, also reading a cursor in the service's documented shape
    (base64url ``{"r", "k", "v"}``), as the probe sends."""

    def _rows(self, name, query):
        cursor = query.get("cursor", [None])[0]
        if cursor is not None and not cursor.startswith("["):
            payload = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            assert payload["r"] == name and payload["k"] == self.catalog[name]["key"]
            query = {**query, "cursor": [json.dumps(payload["v"])]}
        return super()._rows(name, query)


def line(n: int, created: str = "2026-09-01T00:00:00", name: str | None = None) -> dict:
    return {"id": f"k{n:04d}", "name": name or f"line {n}", "created_at": created,
            "updated_at": created}


class Schema:
    object_types = {TYPE: {"bindings": [{"id": BINDING, "source": "portal_api",
                                         "relation": REL, "key": ["id"]}]}}


class MirrorFixture(unittest.TestCase):
    rows = 100

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.fake, self.clock = DocumentedCursorFake(), Clock()
        self.fake.catalog[REL] = {"columns": ["id", "name", "created_at", "updated_at"],
                                  "key": ["id"], "domain": "manufacturing", "since": None}
        self.fake.tables[REL] = [line(n) for n in range(self.rows)]
        self.client = WorkbenchReadApiClient(BASE, KEY, fetch=self.fake)
        self.mirror = SourceMirror(mr.mirror_path(self.state), self.client, ALL,
                                   clock=self.clock, retry_delay_seconds=0, page_size=40)
        self.addCleanup(self.mirror.close)
        self.mirror.refresh(OPS, REL, full=True)

    def delete(self, numbers) -> None:
        gone = {f"k{n:04d}" for n in numbers}
        self.fake.tables[REL] = [r for r in self.fake.tables[REL] if r["id"] not in gone]

    def scan(self) -> dict:
        self.clock.advance(60)
        return self.mirror.scan_absence(OPS, REL)


class DeltaLeavesKeyScansTests(MirrorFixture):
    """The delta follows a removal a full read found, never one a key scan found (it would
    hold every other change back for days at MAX_FOLLOWED a cycle); a key a scan found gone
    that comes back is followed again."""

    def changes(self) -> set:
        from ontology import delta
        found: set = set()

        class State:
            def get(self, name):
                return 10 ** 9 if name == "portal_capture" else None   # past every row

            def put(self, name, value):
                pass

            @contextmanager
            def transaction(self):
                yield

            def marks(self, source):
                return {}

            def restamp_marks(self, source, candidates):   # 1145e2574b: the delta asks this
                return {}

            def add(self, source, keys, marks):
                found.update(keys)
                return len(keys)

            def settle_marks(self, source, settled):   # the delta settles marks it followed
                pass

        base = mock.Mock(built_at=None, freshness={})
        base.mark.return_value = None
        plan = mock.Mock()
        plan.relations.return_value = {REL}
        delta.portal_changes(mr.mirror_path(self.state), base, State(), plan)
        return {key for rel, key in found if rel == REL}

    def test_key_scan_removals_are_left_to_the_bulk_path(self):
        self.delete([1, 2, 3])
        self.assertEqual(self.scan()["keys_missing"], 3)
        self.delete([4])
        self.clock.advance(60)
        self.mirror.refresh(OPS, REL, full=True)   # a full read finds k0004 gone
        self.assertEqual(self.changes(), {'{"id":"k0004"}'})
        self.fake.tables[REL].append(line(2))      # back in the Portal: followed again
        self.scan()
        self.assertEqual(self.changes(), {'{"id":"k0002"}', '{"id":"k0004"}'})


class PgCase(MirrorFixture):
    @classmethod
    def setUpClass(cls):
        from operating.tests import pg_testdb
        from operating.pg import migrate
        cls.pg_testdb = pg_testdb
        cls.name, cls.dsn = pg_testdb.create_db()
        with pg_testdb.psycopg.connect(cls.dsn, autocommit=True) as conn:
            migrate.migrate(conn)

    @classmethod
    def tearDownClass(cls):
        cls.pg_testdb.drop_db(cls.name)

    def setUp(self):
        super().setUp()
        with self.pg() as c:
            c.execute("TRUNCATE ontology.objects, ontology.object_removals, "
                      "ontology.reproject, ontology.change_feed, ontology.change_cycles")
            c.execute("DELETE FROM ontology.load_state WHERE name LIKE 'mass_removal:%'")
        self.serve(range(self.rows))
        patch = mock.patch("ontology.schema.load_schema", return_value=Schema())
        patch.start()
        self.addCleanup(patch.stop)

    def pg(self):
        return self.pg_testdb.psycopg.connect(self.dsn, autocommit=True)

    @staticmethod
    def oid(n: int) -> str:
        from ontology.project import object_id_of
        return object_id_of(TYPE, BINDING, {"id": f"k{n:04d}"})

    def serve(self, numbers) -> None:
        with self.pg() as c:
            for n in numbers:
                c.execute("INSERT INTO ontology.objects (object_id, object_type, binding_id, "
                          "native_key, audience_key, first_recorded_at) VALUES "
                          "(%s, %s, %s, %s, 'a', '2026-09-01T00:00:00.000000Z')",
                          (self.oid(n), TYPE, BINDING, json.dumps({"id": f"k{n:04d}"},
                                                                  separators=(",", ":"))))

    def removed(self) -> dict:
        with self.pg() as c:
            marks = dict(c.execute("SELECT object_id, missing_from_source_since FROM "
                                   "ontology.objects WHERE missing_from_source_since IS NOT "
                                   "NULL").fetchall())
            rows = c.execute("SELECT object_id, basis, since, until FROM "
                             "ontology.object_removals ORDER BY 1").fetchall()
            feed = c.execute("SELECT object_id, kind FROM ontology.change_feed ORDER BY 1"
                             ).fetchall()
        return {"marks": marks, "rows": rows, "feed": feed}

    def plan_verify(self, scan_id: int) -> dict:
        planned = mr.plan(self.state, self.dsn, scan_id, schema=Schema())
        checked = mr.verify(self.state, scan_id, self.client, rng=random.Random(7))
        return {"plan": planned, "verify": checked}


class MassRemovalTests(PgCase):
    def test_removals_of_1_10_and_60_keys_land_once_each_with_their_scan_time(self):
        from ontology.store import instant
        gone: set = set()
        for count in (1, 10, 60):
            fresh = [n for n in range(self.rows) if n not in gone][:count]
            self.delete(fresh)
            gone |= set(fresh)
            scan = self.scan()
            out = self.plan_verify(scan["scan_id"])
            self.assertEqual(out["plan"]["objects_to_remove"], count)
            self.assertTrue(out["verify"]["passed"], out["verify"])
            started = time.monotonic()
            applied = mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
            self.assertLess(time.monotonic() - started, 30)
            self.assertTrue(applied["complete"])
            self.assertEqual(applied["objects_removed"], count)
            # again: nothing more (each object once)
            self.assertEqual(mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
                             ["objects_removed"], count)
            since = instant(out["plan"]["scan"]["at"])
            got = self.removed()
            for n in fresh:
                self.assertEqual(got["marks"][self.oid(n)], since)
                self.assertIn((self.oid(n), "missing_from_source", since, None), got["rows"])
        got = self.removed()
        self.assertEqual(set(got["marks"]), {self.oid(n) for n in gone})
        self.assertEqual(len(got["rows"]), len(gone))
        self.assertEqual(sorted(o for o, k in got["feed"] if k == "r"),
                         sorted(self.oid(n) for n in gone))
        self.assertEqual(mr.status(self.state, self.dsn), {"unapplied": []})

    def test_a_key_the_portal_still_holds_stops_the_apply(self):
        self.delete(range(10))
        scan = self.scan()
        # the scan was wrong about k0003 (a fault): the Portal returns it
        self.fake.tables[REL].append(line(3))
        out = self.plan_verify(scan["scan_id"])
        self.assertFalse(out["verify"]["passed"])
        self.assertIn('{"id":"k0003"}', out["verify"]["failed_keys"])
        with self.assertRaises(mr.Refused) as refused:
            mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual(refused.exception.code, "verify_failed")
        self.assertEqual(self.removed()["marks"], {})
        self.assertEqual([s["scan_id"] for s in mr.status(self.state, self.dsn)["unapplied"]],
                         [scan["scan_id"]])

    def test_a_probe_the_service_ignores_never_passes(self):
        self.delete(range(10))
        scan = self.scan()
        # a page smaller than the table: read from its start, the present keys past it
        # are not found, so the probe's own controls fail it
        with mock.patch.object(mr, "PROBE_PAGE", 10), \
                mock.patch.object(DocumentedCursorFake, "_rows",
                               lambda fake, name, query: FakeWorkbench._rows(
                                   fake, name, {k: v for k, v in query.items()
                                                if k != "cursor"})):
            out = self.plan_verify(scan["scan_id"])
        self.assertFalse(out["verify"]["passed"])

    def test_the_wipe_guard_refuses_a_larger_share_than_measured(self):
        self.delete(range(20))
        scan = self.scan()
        self.plan_verify(scan["scan_id"])
        with self.pg() as c:   # the served set shrank since the plan: the share grew
            c.execute("DELETE FROM ontology.objects WHERE object_id = ANY(%s)",
                      ([self.oid(n) for n in range(50, 100)],))
        with self.assertRaises(mr.Refused) as refused:
            mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual(refused.exception.code, "wipe_guard")
        self.assertEqual(self.removed()["marks"], {})

    def test_a_scan_that_marks_everything_cannot_vouch_for_itself(self):
        self.delete(range(self.rows - 1))   # a fault: all but one key "gone"
        scan = self.scan()
        out = self.plan_verify(scan["scan_id"])
        self.assertGreater(out["plan"]["share"], 0.98)
        with self.assertRaises(mr.Refused) as refused:   # the operator accepted 10 %
            mr.apply(self.state, self.dsn, scan["scan_id"], max_share=0.1)
        self.assertEqual(refused.exception.code, "wipe_guard")
        self.assertEqual(self.removed()["marks"], {})

    def test_a_stale_verify_is_refused(self):
        self.delete(range(5))
        scan = self.scan()
        self.plan_verify(scan["scan_id"])
        path = mr.work_dir(self.state, scan["scan_id"]) / "verify.json"
        checked = json.loads(path.read_text())
        checked["verified_at"] = "2026-01-01T00:00:00Z"
        path.write_text(json.dumps(checked))
        with self.assertRaises(mr.Refused) as refused:
            mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual(refused.exception.code, "verify_stale")
        self.assertEqual(self.removed()["marks"], {})

    def test_a_rehearsal_applies_a_part_and_the_rest_resumes_under_the_guard(self):
        self.delete(range(30))
        scan = self.scan()
        self.plan_verify(scan["scan_id"])
        with mock.patch.object(mr, "BATCH", 10):
            part = mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0,
                            fraction=0.1)
            self.assertEqual((part["objects_removed"], part["complete"]), (10, False))
            rest = mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual((rest["objects_removed"], rest["complete"]), (30, True))
        undone = mr.undo(self.state, self.dsn, scan["scan_id"])
        self.assertEqual(undone["objects_restored"], 30)
        self.assertEqual(self.removed()["marks"], {})
        self.assertEqual(self.removed()["rows"], [])

    def test_refused_without_a_complete_scan_or_a_plan(self):
        for scan_id in (999,):
            with self.assertRaises(mr.Refused) as refused:
                mr.plan(self.state, self.dsn, scan_id, schema=Schema())
            self.assertEqual(refused.exception.code, "scan_unknown")
        self.delete([5])
        scan = self.scan()
        with self.assertRaises(mr.Refused) as refused:
            mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual(refused.exception.code, "plan_missing")

        class Keyed(Schema):
            object_types = {TYPE: {"bindings": [{"id": BINDING, "source": "portal_api",
                                                 "relation": REL, "key": ["name"]}]}}
        with self.assertRaises(mr.Refused) as refused:
            mr.plan(self.state, self.dsn, scan["scan_id"], schema=Keyed())
        self.assertEqual(refused.exception.code, "binding_key_differs")


class ChurnTests(PgCase):
    """12-19: a relation the Portal keeps deleting from after a scan closes (sales order
    lines) is applied; only keys the mirror holds present calibrate the probe, and the
    faults the probe exists for still fail it."""

    def test_keys_deleted_since_the_scan_do_not_fail_the_verify(self):
        self.delete(range(10))
        scan = self.scan()
        self.delete(range(10, 100, 3))      # 30 present keys deleted after the close
        out = self.plan_verify(scan["scan_id"])
        self.assertTrue(out["verify"]["passed"], out["verify"])
        self.assertTrue(out["verify"]["gone_since_scan"])
        applied = mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual(applied["objects_removed"], 10)
        # only the scan's own: the keys gone since wait for the next scan
        self.assertEqual(set(self.removed()["marks"]), {self.oid(n) for n in range(10)})

    def test_served_keys_the_mirror_does_not_hold_present_are_never_sampled(self):
        self.delete([1])
        first = self.scan()
        self.serve([500])                   # served, never in the mirror (12-04 build)
        self.delete([2])
        second = self.scan()
        out = self.plan_verify(second["scan_id"])
        self.assertEqual(out["plan"]["objects_to_remove"], 1)
        self.assertEqual(out["plan"]["objects_not_this_scan"], 2)   # k0001 and k0500
        plan_ = json.loads((mr.work_dir(self.state, second["scan_id"]) / "plan.json")
                           .read_text())
        self.assertNotIn('{"id":"k0001"}', plan_["keys_present"])
        self.assertNotIn('{"id":"k0500"}', plan_["keys_present"])
        self.assertTrue(out["verify"]["passed"], out["verify"])
        self.assertNotEqual(first["scan_id"], second["scan_id"])

    def test_a_read_cut_short_or_a_service_answering_other_rows_never_passes(self):
        self.delete(range(5))
        scan = self.scan()
        real = DocumentedCursorFake._rows

        def cut(fake, name, query):         # every page empty and said to be the last
            return {**real(fake, name, query), "rows": [], "nextCursor": None}

        def elsewhere(fake, name, query):   # a row past every key, never the asked ones
            got = real(fake, name, query)
            return {**got, "rows": [{c: "k9999" if c == "id" else None
                                     for c in got["columns"]}], "nextCursor": None}

        for fault in (cut, elsewhere):
            with mock.patch.object(DocumentedCursorFake, "_rows", fault):
                out = self.plan_verify(scan["scan_id"])
            self.assertFalse(out["verify"]["passed"], (fault.__name__, out["verify"]))
            with self.assertRaises(mr.Refused) as refused:
                mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
            self.assertEqual(refused.exception.code, "verify_failed")
        self.assertTrue(out["verify"]["no_present_key_found"])
        self.assertEqual(self.removed()["marks"], {})

    def test_a_plan_removing_nothing_passes_without_a_probe(self):
        self.delete([4])
        scan = self.scan()
        with self.pg() as c:                # k0004 no longer served: nothing to remove
            c.execute("DELETE FROM ontology.objects WHERE object_id = %s", (self.oid(4),))
        mr.plan(self.state, self.dsn, scan["scan_id"], schema=Schema())
        checked = mr.verify(self.state, scan["scan_id"], None)
        self.assertEqual((checked["passed"], checked["basis"]), (True, "nothing_to_remove"))
        out = mr.auto(self.state, self.dsn, None)
        self.assertEqual(out["scans"][0]["applied"]["complete"], True, out)
        self.assertEqual(mr.status(self.state, self.dsn), {"unapplied": []})


class ReinsertedCopyTests(PgCase):
    """An ETL re-inserted relation: the served object of a natural record the Portal still
    holds under a newer id is not removed; both go to the delta's re-projection."""

    rows = 4

    def test_a_served_copy_whose_record_lives_on_is_reprojected_not_removed(self):
        from ontology import project
        with mock.patch.dict(project.ETL_REINSERTED["portal_api"],
                             {REL: frozenset({"id", "created_at", "updated_at"})}):
            # k0010: the ETL's newer copy of k0000 (same columns but the minted ones)
            self.fake.tables[REL].append(line(10, "2026-09-02T00:00:00", name="line 0"))
            self.clock.advance(60)
            self.mirror.refresh(OPS, REL, full=True)
            self.delete([0, 1])      # k0000 has a live copy, k0001 none
            scan = self.scan()
            out = self.plan_verify(scan["scan_id"])
            self.assertEqual(out["plan"]["objects_to_remove"], 1)
            mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        got = self.removed()
        self.assertEqual(set(got["marks"]), {self.oid(1)})
        with self.pg() as c:
            queued = {r[0] for r in c.execute("SELECT object_id FROM ontology.reproject")}
        self.assertEqual(queued, {self.oid(0), self.oid(10)})


class MirrorBehindTests(PgCase):
    """12-19, scan 1055: the ETL re-inserted a sales order's lines under new ids; the scan
    marked the old copies while the new ones were not yet in the mirror, so the plan found
    no live copy and would have removed 570 live lines. Planned only once the mirror holds
    what the newest scan saw."""

    rows = 4

    def test_a_plan_waits_until_the_mirror_holds_the_new_copies(self):
        from ontology import project
        with mock.patch.dict(project.ETL_REINSERTED["portal_api"],
                             {REL: frozenset({"id", "created_at", "updated_at"})}):
            # the ETL: k0000 again as k0010, not yet captured; k0001 truly deleted
            self.fake.tables[REL].append(line(10, "2026-09-02T00:00:00", name="line 0"))
            self.delete([0, 1])
            scan = self.scan()
            self.assertEqual(scan["keys_unmirrored"], 1)
            with self.assertRaises(mr.Refused) as refused:
                mr.plan(self.state, self.dsn, scan["scan_id"], schema=Schema())
            self.assertEqual(refused.exception.code, "mirror_behind_source")
            held = mr.auto(self.state, self.dsn, self.client)
            self.assertEqual(held["scans"][0]["held"], "mirror_behind_source")
            self.assertEqual(self.removed()["marks"], {})
            self.clock.advance(60)
            self.mirror.refresh(OPS, REL, full=True)   # the new copy is captured
            later = self.scan()             # and a newer scan saw every key mirrored
            self.assertEqual(later["keys_unmirrored"], 0)
            out = self.plan_verify(scan["scan_id"])
            self.assertEqual((out["plan"]["objects_to_remove"],
                              out["plan"]["objects_reprojected"]), (1, 2))
            mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual(set(self.removed()["marks"]), {self.oid(1)})


class AutoTests(PgCase):
    """12-16: the normal path applies a scan's removals (plan, verify, apply) when it removes
    at most ``AUTO_MAX_SHARE`` of its served objects; anything else is held with why, the
    alarm names it, and nothing is removed."""

    def test_a_small_scan_is_applied_and_a_wide_one_held_without_replanning(self):
        from operating import ops_alarms_portal as alarms
        path = mr.mirror_path(self.state)
        self.delete([7])                                  # 1 of 100 served: 1%
        small = self.scan()
        out = mr.auto(self.state, self.dsn, self.client)
        self.assertEqual([e.get("held") for e in out["scans"]], [None])
        self.assertEqual(out["scans"][0]["applied"]["objects_removed"], 1)
        self.assertEqual(set(self.removed()["marks"]), {self.oid(7)})
        self.assertEqual(mr.status(self.state, self.dsn), {"unapplied": []})
        self.assertEqual(alarms.removals_check(path, self.dsn,
                                               auto=mr.read_auto(self.state))["state"], "ok")
        self.delete(range(20, 60))                        # 40 of 99: a fault or a purge
        wide = self.scan()
        out = mr.auto(self.state, self.dsn, self.client)
        self.assertEqual([(e["scan_id"], e["held"]) for e in out["scans"]],
                         [(wide["scan_id"], "share_above_automatic_bound")])
        self.assertEqual(set(self.removed()["marks"]), {self.oid(7)})   # nothing more
        with mock.patch.object(mr, "plan", side_effect=AssertionError("planned again")):
            again = mr.auto(self.state, self.dsn, self.client)
        self.assertEqual(again["scans"][0]["held"], "share_above_automatic_bound")
        self.assertTrue(again["scans"][0]["held_since"])
        line = alarms.removals_check(path, self.dsn, auto=mr.read_auto(self.state))
        self.assertEqual(line["state"], "breach")
        self.assertIn(f"scan {wide['scan_id']} held: share_above_automatic_bound "
                      "(removes 40.40% of served, over 2%)", line["detail"])
        self.assertIn("a person reads the plan", line["detail"])
        self.assertNotEqual(small["scan_id"], wide["scan_id"])
        # a newer scan of the relation can change the plan: planned again then
        self.scan()
        with mock.patch.object(mr, "plan", side_effect=mr.Refused("planned_again")) as again:
            mr.auto(self.state, self.dsn, self.client)
        self.assertTrue(again.called)

    def test_a_verify_that_fails_or_no_portal_client_holds_and_removes_nothing(self):
        self.delete([3])
        self.scan()
        self.fake.tables[REL].append(line(3))           # the scan was wrong about k0003
        out = mr.auto(self.state, self.dsn, self.client)
        self.assertEqual(out["scans"][0]["held"], "verify_failed")
        self.assertEqual(self.removed()["marks"], {})
        self.delete([3])
        out = mr.auto(self.state, self.dsn, None)
        self.assertEqual(out["scans"][0]["held"], "source_unavailable")
        self.assertEqual(self.removed()["marks"], {})
        # never run: the alarm says how to apply by hand
        from operating import ops_alarms_portal as alarms
        detail = alarms.removals_check(mr.mirror_path(self.state), self.dsn)["detail"]
        self.assertIn("has not run", detail)

    def test_one_run_at_a_time(self):
        import fcntl
        lock = mr.auto_path(self.state).with_suffix(".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(mr.Refused) as refused:
                mr.auto(self.state, self.dsn, self.client)
        self.assertEqual(refused.exception.code, "auto_running")


class AlarmTests(PgCase):
    def test_unapplied_removals_and_old_relations_alarm(self):
        from integrations.source_mirror_values import REFRESH_BOUND_SECONDS
        from operating import ops_alarms_portal as alarms
        path = mr.mirror_path(self.state)
        now = self.clock.now
        self.assertEqual(alarms.age_check(path, now)["state"], "ok")
        later = now + timedelta(seconds=REFRESH_BOUND_SECONDS + 3600)
        old = alarms.age_check(path, later)
        self.assertEqual((old["state"], old["level"]), ("breach", "high"))
        self.assertIn(REL, old["detail"])
        # 12-13: a relation the Portal's newest catalog no longer lists is named apart, not
        # judged late; a catalog that cannot be read judges every relation (fail closed)
        import sqlite3
        with sqlite3.connect(path) as db:
            (kept,) = db.execute("SELECT relations_json FROM upstream_catalog ORDER BY fetched_at "
                                 "DESC, id DESC LIMIT 1").fetchone()
            listed = json.loads(kept)
            self.assertIn(REL, listed)
            listed = ({k: v for k, v in listed.items() if k != REL} if isinstance(listed, dict)
                      else [e for e in listed if (e.get("name") or e.get("relation")) != REL])
            listed = listed or {"other.relation": {}}
            db.execute("UPDATE upstream_catalog SET relations_json = ?", (json.dumps(listed),))
        gone = alarms.age_check(path, later)
        self.assertEqual(gone["state"], "ok", gone)
        self.assertIn(f"no longer serves", gone["detail"])
        self.assertIn(REL, gone["detail"])
        with sqlite3.connect(path) as db:
            db.execute("UPDATE upstream_catalog SET relations_json = 'not json'")
        self.assertEqual(alarms.age_check(path, later)["state"], "breach")
        with sqlite3.connect(path) as db:
            db.execute("UPDATE upstream_catalog SET relations_json = ?", (kept,))
        self.assertEqual(alarms.removals_check(path, self.dsn)["state"], "ok")
        self.delete([7])
        scan = self.scan()
        open_ = alarms.removals_check(path, self.dsn)
        self.assertEqual((open_["state"], open_["value"]), ("breach", 1))
        self.plan_verify(scan["scan_id"])
        mr.apply(self.state, self.dsn, scan["scan_id"], max_share=1.0)
        self.assertEqual(alarms.removals_check(path, self.dsn)["state"], "ok")
        # unknown, never ok, when Postgres cannot be read
        self.assertEqual(alarms.removals_check(path, None)["state"], "unknown")
        # a close that began and stalled (its marks are in, the rest never came): named
        # once it is older than the refresh bound, quiet while it may still be running
        import sqlite3
        at = self.clock.now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO absence_scan (relation, state, started_at, "
                       "catalog_revision, page_size, pages, keys_seen, resumed, health_before_json, "
                       "finish_json) VALUES (?, 'in_progress', ?, 'r', 40, 3, 90, 0, '{}', ?)",
                       (REL, at, json.dumps({"at": at, "keys_missing": 5, "complete": False})))
        self.assertEqual(alarms.removals_check(path, self.dsn, self.clock.now)["state"], "ok")
        stalled = alarms.removals_check(path, self.dsn, later)
        self.assertEqual((stalled["state"], stalled["value"]), ("breach", 1))


if __name__ == "__main__":
    unittest.main()
