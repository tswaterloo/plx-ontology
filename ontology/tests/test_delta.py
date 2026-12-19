"""Row-delta updates (``ontology/delta.py``): a delta over a served generation serves, for
every changed record, exactly the rows a full build of the same captures holds.

The fixture Portal mirror (real ``SourceMirror``, injected transport) is captured, a full
build is the served generation, rows change upstream (one changed, one added, one
re-pointed to another order) and are captured again; the delta cycle then runs over the
served generation, and each object it owns is compared row for row (versions, values,
identifiers, events, links at both ends) with a full build of the new captures. Both
builds run the production build steps (``operating.build_steps.post_project``).
"""

from __future__ import annotations

from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from integrations.source_mirror import AudienceMap, SourceMirror
from integrations.workbench_read_api import WorkbenchReadApiClient
from ontology import delta
from ontology.project import MirrorCaptures, build_store
from operating import build_steps
from ontology.tests.test_projection import (AUDIENCE, BASE, CATALOG, KEY, OPS, T1, T2, Clock,
                                            FakeWorkbench, compiled_schema, normalizer)


# Two build workers: the cycles keep the parallel layer projection without a
# many-core host spawning its CPUs less two (up to 12) processes on every cycle.
WORKERS = 2


def _workers(options: dict) -> int | None:
    """The cycle's worker count: one a test asks for, else PLX_BUILD_WORKERS when a test
    sets it (``None`` lets the build read it), else ``WORKERS``."""
    if "workers" in options:
        return options.pop("workers")
    return None if os.environ.get("PLX_BUILD_WORKERS") else WORKERS


class DeltaCase(unittest.TestCase):
    """A captured fixture Portal mirror, its full builds and delta cycles over them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fake, self.clock = FakeWorkbench(), Clock()
        self.mirror_path = self.root / "mirror.sqlite"
        self.mirror = SourceMirror(self.mirror_path,
                                   WorkbenchReadApiClient(BASE, KEY, fetch=self.fake),
                                   AudienceMap(AUDIENCE, tenant="plx"), clock=self.clock,
                                   retry_delay_seconds=0, page_size=2)
        self.addCleanup(self.mirror.close)
        self.schema = compiled_schema()
        self.state = self.root / "state"
        self.state.mkdir()

    def capture(self, at):
        self.clock.now = at
        self.mirror.sync(OPS, relations=sorted(CATALOG), full=True)

    def generation_readings(self, blobs):
        """The readings a generation build keeps beside the generations (``state/projection``,
        ``project_incremental``), which a cycle seeds its own from (``delta.seed_readings``):
        a cycle parses only the files no build parsed. Since DOC-001 a cycle's sub-capture
        (its blobs a symlink to the live ones) shares no in-process memo entry with the
        build, so without these the build's files are parsed again."""
        import contextlib
        from integrations.captured_text import kept_readings
        from integrations.kept_members import kept_members
        from ontology.document_fields import kept_fields
        from ontology.project import derivation_code
        from ontology.project_incremental import FIELDS, MEMBERS, READINGS
        kept = self.state / "projection"
        kept.mkdir(parents=True, exist_ok=True)
        stack = contextlib.ExitStack()
        stack.enter_context(kept_readings(kept / READINGS))
        stack.enter_context(kept_members(kept / MEMBERS, blobs))
        stack.enter_context(kept_fields(kept / FIELDS, derivation_code()))
        return stack

    def full(self, name):
        with MirrorCaptures(self.mirror_path) as captures:
            build_store(self.root / name, self.schema, {"portal_api": captures},
                        normalizer=normalizer, clock=lambda: T2,
                        post_project=build_steps.post_project(
                            self.state, "plx", scratch=self.root / "steps"))
        return self.root / name

    def cycle(self, base, **options):
        return delta.build_delta(self.state, self.mirror_path, self.root / "delta",
                                 base_path=base, schema=self.schema, normalizer=normalizer,
                                 workers=_workers(options),
                                 environ={}, **options)

    def owned(self, store):
        with sqlite3.connect(store) as conn:
            return [r[0] for r in conn.execute("SELECT object_id FROM delta_owned ORDER BY 1")]



class RestampHistoryTests(unittest.TestCase):
    def test_every_run_and_lineage_since_the_held_version_count(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE capture(capture_id INTEGER PRIMARY KEY, reason TEXT);
            CREATE TABLE row_removal(relation TEXT, key_json TEXT);
            CREATE TABLE row_version(relation TEXT, key_json TEXT, capture_id INTEGER,
                                     run_index INTEGER, row_json TEXT);
            CREATE TABLE row_current AS SELECT * FROM row_version;
            INSERT INTO capture VALUES (1, 'lineage_reclassification'), (2, 'sync'), (3, 'sync');
            INSERT INTO row_version VALUES ('r', 'k', 1, 0, '{"a":1}'), ('r', 'k', 1, 1, '{"a":2}'),
                                           ('r', 'k', 2, 1, '{"a":2}'), ('r', 'k', 2, 0, '{"a":1}');
            INSERT INTO row_current SELECT relation, key_json, 3, run_index, row_json
                                    FROM row_version WHERE capture_id = 1;
        """)
        plan = mock.Mock(by_relation={("portal_api", "r"): ["binding"]})
        plan.read_paths.return_value = {"a"}

        def same():
            return delta._restamped(conn, plan, ("r", "k"), 1, True)

        self.assertTrue(same())  # the held capture's own reclassification is already served
        for capture in (2, 3):
            conn.execute("UPDATE capture SET reason = 'lineage_reclassification' WHERE capture_id = ?",
                         (capture,))
            self.assertFalse(same())
            conn.execute("UPDATE capture SET reason = 'sync' WHERE capture_id = ?", (capture,))
        conn.execute("UPDATE row_version SET run_index = 1 - run_index WHERE capture_id = 2")
        self.assertFalse(same())  # intermediate reordering, since reverted
        conn.execute("DELETE FROM row_version WHERE capture_id = 2 AND run_index = 0")
        self.assertFalse(same())  # first value matches, second is missing


    def test_repeated_restamps_recheck_the_tail_and_invalidate_on_changed_inputs(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE capture(capture_id INTEGER PRIMARY KEY, reason TEXT);
            CREATE TABLE row_removal(relation TEXT, key_json TEXT);
            CREATE TABLE row_version(relation TEXT, key_json TEXT, capture_id INTEGER,
                                     run_index INTEGER, row_json TEXT);
            CREATE TABLE row_current AS SELECT * FROM row_version;
            INSERT INTO capture VALUES (1, 'sync'), (2, 'sync'), (3, 'sync'),
                                       (4, 'sync'), (5, 'sync');
        """)
        for capture in (1, 2, 3):
            table = "row_current" if capture == 3 else "row_version"
            conn.executemany(f"INSERT INTO {table} VALUES ('r', 'k', ?, ?, ?)",
                             [(capture, i, json.dumps({"a": i, "b": capture == 2}))
                              for i in (0, 1)])
        plan = mock.Mock(by_relation={("portal_api", "r"): ["binding"]})
        plan.read_paths.return_value = {"a"}
        with tempfile.TemporaryDirectory() as tmp:
            state = delta.State(Path(tmp) / "state.sqlite")
            try:
                def check(capture, mark=1):
                    return delta.Restamps(state, plan, True).same(conn, ("r", "k"), mark, capture)

                initial = delta.Restamps(state, plan, True)
                self.assertTrue(initial.same(conn, ("r", "k"), 1, 3))
                with state.transaction():
                    initial.save()
                for version in (4, 5):
                    conn.execute("INSERT INTO row_version SELECT * FROM row_current")
                    conn.execute("UPDATE row_current SET capture_id = ?", (version,))
                with mock.patch("ontology.delta_restamp.json", wraps=json) as reader:
                    self.assertTrue(check(5))
                    # Both endpoints, intervening version 4, and current, no version 2.
                    self.assertEqual(reader.loads.call_count, 8)
                plan.read_paths.return_value = {"a", "b"}
                self.assertFalse(check(5))  # version 2 changed b
                plan.read_paths.return_value = {"a"}
                conn.execute("UPDATE capture SET reason = 'lineage_reclassification' WHERE capture_id=4")
                self.assertFalse(check(5))
                conn.execute("UPDATE capture SET reason = 'sync' WHERE capture_id=4")
                conn.execute("UPDATE row_version SET row_json = '{}' WHERE capture_id=4")
                self.assertFalse(check(5))  # A -> B -> A after the previous comparison
                conn.execute("UPDATE row_version SET row_json = json_object('a',run_index) WHERE capture_id=4")
                conn.execute("DELETE FROM row_version WHERE capture_id=2 AND run_index=1")
                self.assertFalse(check(5))  # partial prune
                self.assertTrue(check(5, mark=3))
                conn.execute("INSERT INTO row_removal VALUES ('r', 'k')")
                self.assertFalse(check(5))
            finally:
                state.close()


class DeltaEquivalenceTests(DeltaCase):

    def test_a_line_read_before_its_order_is_linked_when_the_order_arrives(self):
        # 11-25: Sage invoice lines were captured and served 14 minutes before their
        # invoice; the line names the invoice by the invoice's key with no identifier
        # kind (as here), so the arriving invoice could not find its lines and they were
        # served with no invoice (174,261.09 of November revenue missing)
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.tables["public.app_purchase_order_line"].append(
            {"id": "l8", "purchase_order_id": "po-new", "quantity": "4", "uom": "EA",
             "unit_cost": "2"})
        self.capture(T2)
        first = self.cycle(base)
        self.assertEqual(first["closure"]["awaiting_records"], 1, first["closure"])
        self.assertEqual([o.split(":", 2)[2] for o in self.owned(first["store"])],
                         ['{"id":"l8"}'])
        # the order arrives: the line waiting on it is projected again in the same cycle,
        # and both equal a full build of the same captures (the link at both ends)
        self.fake.tables["public.app_purchase_order"].append(
            {"id": "po-new", "po_number": "PO-3003", "supplier_id": "s1",
             "total_cost": "8.00", "currency": "CAD", "status": "OPEN",
             "order_date": "2026-09-28", "created_at": "2026-09-28T10:00:00Z",
             "custom_fields": {"source": "portal"}})
        self.capture(T2 + timedelta(hours=1))
        second = self.cycle(base)
        self.assertEqual(second["closure"]["awaited_met"], 1, second["closure"])
        owned = self.owned(second["store"])
        self.assertIn('{"id":"l8"}', [o.split(":", 2)[2] for o in owned])
        full = self.full("gen2.sqlite")
        with sqlite3.connect(second["store"]) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM links WHERE link_type = 'PurchaseOrderLine.of_order' "
                "AND from_object LIKE '%\"l8\"%' AND to_object LIKE '%po-new%'").fetchone()[0],
                1)
        result = delta.compare(Path(second["store"]), full, owned)
        self.assertEqual(result["differ"], 0, result)
        # the wait is met: nothing waits any more, a cycle finds nothing to re-project
        third = self.cycle(base)
        self.assertEqual(third["awaited"], {"records": 0, "targets": 0, "checked": 0,
                                            "arrived": 0, "oldest": None,
                                            "expired": {"records": 0, "waits": 0,
                                                        "by_type": {}}})

    def test_changed_records_equal_a_full_build_and_nothing_else_is_owned(self):
        self.capture(T1)
        base = self.full("gen1.sqlite")
        # a changed order, a changed line re-pointed to another order, a new line
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED",
                      total_cost="36.00")
        self.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        self.fake.tables["public.app_purchase_order_line"].append(
            {"id": "l9", "purchase_order_id": "po-c", "quantity": "7", "uom": "EA",
             "unit_cost": "1"})
        self.capture(T2)
        report = self.cycle(base)
        full = self.full("gen2.sqlite")
        owned = self.owned(report["store"])
        self.assertEqual(report["changed"]["portal_api"], 3)
        # no people exclusion in this environment: mail is skipped, the rest carries on
        self.assertTrue(report["mail_skipped"])
        # the orders the moved and the new line now name gain a link: owned too, so each
        # lists its new line (back-links), all equal to the full build
        self.assertEqual(sorted(o.split(":", 2)[2] for o in owned),
                         ['{"id":"l1"}', '{"id":"l9"}', '{"id":"po-a"}', '{"id":"po-b"}',
                          '{"id":"po-c"}'], owned)
        result = delta.compare(Path(report["store"]), full, owned)
        self.assertEqual((result["equal"], result["differ"]), (5, 0), result)

        # the pointer names the served generation; a second cycle with nothing new
        # projects the same records again (nothing applied twice, nothing lost)
        pointer = json.loads((self.root / "delta" / delta.POINTER).read_text())
        with sqlite3.connect(base) as conn:
            digest = conn.execute("SELECT value FROM store_meta WHERE key = "
                                  "'content_digest'").fetchone()[0]
        self.assertEqual(pointer["base_digest"], digest)
        # the layer's store facts are kept beside it as it is published: no host reads
        # them on a reader's first plx.around (operating.ontology_tools_traverse)
        from operating import ontology_tools_traverse as traverse
        self.assertIs(report["layer_facts"], True)
        self.assertTrue(traverse.facts_path(report["store"]).is_file())
        again = self.cycle(base)
        self.assertEqual(again["layer"], "none: nothing new")
        self.assertEqual(json.loads((self.root / "delta" / delta.POINTER).read_text()),
                         pointer)

        # a later change is a layer of its own over the first: it owns only that record,
        # equal to a full build of the newer captures; the first layer stays listed
        self.fake.set("public.app_purchase_order_line", "l9", quantity="8")
        self.capture(T2 + timedelta(hours=1))
        layer = self.cycle(base)
        self.assertEqual(layer["layer"], "added")
        newer = self.full("gen3.sqlite")
        later = self.owned(layer["store"])
        self.assertEqual(len(later), 2, later)   # the line, and its order (re-linked)
        self.assertEqual(delta.compare(Path(layer["store"]), newer, later)["differ"], 0)
        pointer = json.loads((self.root / "delta" / delta.POINTER).read_text())
        self.assertEqual([item["store"] for item in pointer["layers"]],
                         [layer["store"], report["store"]])

        # the fold replaces both layers by one holding every change, equal to the full
        # build of the newest captures
        fold = self.cycle(base, compact_only=True)
        self.assertEqual(fold["layer"], "compacted")
        pointer = json.loads((self.root / "delta" / delta.POINTER).read_text())
        self.assertEqual([item["store"] for item in pointer["layers"]], [fold["store"]])
        folded = self.owned(fold["store"])
        self.assertEqual(set(folded), set(owned) | set(later))
        self.assertEqual(delta.compare(Path(fold["store"]), newer, folded)["differ"], 0)

    def test_a_record_opened_without_a_mark_is_not_followed_again_on_a_restamp(self):
        """A record a cycle opens with no discovery mark (a back-link here; the reproject
        queue alike) is judged against the version served for it: a later restamp of it
        projects nothing (12-14: every purchase order re-followed with its closure after
        a migration's reproject, a 3 h cycle), and a real change is still followed."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order_line", "l1", purchase_order_id="po-b")
        self.capture(T2)
        first = self.cycle(base)
        po_b = next(o for o in self.owned(first["store"]) if '"po-b"' in o)
        key = ["public.app_purchase_order", '{"id":"po-b"}']
        state = delta.State(self.root / "delta" / "state.sqlite")
        self.addCleanup(state.close)
        self.assertIsNone(state.marks_for("portal_api", [tuple(key)])[tuple(key)])
        self.fake.set("public.app_purchase_order", "po-b",
                      custom_fields={"source": "portal", "etl_run": 3})
        self.capture(T2 + timedelta(minutes=30))
        again = self.cycle(base)
        self.assertEqual(again["new_changes"]["portal_api"], 0, again)
        self.assertEqual(again["layer"], "none: nothing new")
        self.assertEqual(again["portal_unmarked"], {"judged": 1, "served": 1, "settled": 1})
        self.assertIsNotNone(state.marks_for("portal_api", [tuple(key)])[tuple(key)])
        self.fake.set("public.app_purchase_order", "po-b", status="CLOSED")
        self.capture(T2 + timedelta(hours=1))
        later = self.cycle(base)
        self.assertIn(po_b, self.owned(later["store"]))
        # a baseline only from this mirror file's handles: another file's capture ids
        # never compare, so a record with none is followed (fail closed)
        other = sqlite3.connect(":memory:")
        other.execute("CREATE TABLE mirror_meta (name TEXT, value TEXT)")
        other.execute("INSERT INTO mirror_meta VALUES ('generation', '0123456789abcdef')")
        with closing(delta.Base(base)) as served:
            self.assertEqual(delta.served_captures(served, other, [tuple(key)]), {})

    def test_a_record_restamped_after_its_layer_is_not_projected_again(self):
        """The Portal ETL rewrites rows it did not change: a record a layer holds whose
        newer version reads the same on every path the build reads is not projected
        again (live 2026-11-07: 110,216 such rows fanned out to 418,523 records and 7.3M
        values in one cycle); a real change to it is, and a path read only by an event
        time is a change too."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        first = self.cycle(base)
        po_a = next(o for o in self.owned(first["store"]) if '"po-a"' in o)
        # a rewrite of a part of the row no projection reads
        self.fake.set("public.app_purchase_order", "po-a",
                      custom_fields={"source": "etl", "fmGeneratedPoId": 1, "etl_run": 2})
        self.capture(T2 + timedelta(minutes=30))
        again = self.cycle(base)
        self.assertEqual(again["layer"], "none: nothing new", again)
        self.assertEqual(again["new_changes"]["portal_api"], 0)
        # what serves po-a (the first layer) is what a full build of the newest captures
        # derives for it
        full = self.full("gen-restamped.sqlite")
        self.assertEqual(self.served_by(po_a), first["store"])
        # (the version history aside: the rewrite cites a newer capture, says the same)
        result = delta.compare(Path(first["store"]), full, [po_a], current=True)
        self.assertEqual((result["equal"], result["differ"]), (1, 0), result)
        # a real change to the same record is projected
        self.fake.set("public.app_purchase_order", "po-a", status="CLOSED")
        # and a receipt time (read by its event alone) is a change, not a restamp
        self.fake.set("public.app_receipt", "r1", received_at="2026-09-22T09:00:00Z")
        self.capture(T2 + timedelta(hours=1))
        later = self.cycle(base)
        owned = self.owned(later["store"])
        r1 = [o for o in owned if '"r1"' in o]
        self.assertIn(po_a, owned)
        self.assertTrue(r1, owned)
        newest = self.full("gen-changed.sqlite")
        self.assertEqual(delta.compare(Path(later["store"]), newest, [po_a, *r1])["differ"],
                         0)

    def test_restamps_compared_by_worker_processes_decide_as_one_process_does(self):
        # the same scenario with every comparison made by worker processes (a task a key)
        from ontology import delta_restamp
        with mock.patch.object(delta_restamp, "PARALLEL_JOBS", 1), \
                mock.patch.object(delta_restamp, "PARALLEL_CHUNK", 1), \
                mock.patch.object(delta, "memory_room", return_value=64 * GiB), \
                mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "3"}):
            self.test_a_record_restamped_after_its_layer_is_not_projected_again()
        state = delta.State(self.root / "delta" / "state.sqlite")
        self.addCleanup(state.close)
        self.assertGreater(state.get("portal_compared")["jobs"], 0)
        self.assertGreater(state.get("portal_compared")["workers"], 1)

    def test_the_restamp_comparisons_in_parts_equal_one_process_at_n_1_10_60(self):
        from ontology import delta_restamp
        keys = self._many_versions()
        # and orders rewritten where no projection reads (restamps, as the Portal ETL does)
        self.fake.set("public.app_purchase_order", "po-a",
                      custom_fields={"source": "etl", "fmGeneratedPoId": 1, "etl_run": 3})
        self.capture(T2 + timedelta(hours=2))
        with closing(sqlite3.connect(self.mirror_path)) as conn:
            keys = sorted(set(keys) | set(conn.execute(
                "SELECT relation, key_json FROM row_current")))
            first = dict(conn.execute("SELECT relation || key_json, min(capture_id) FROM "
                                      "row_version GROUP BY 1"))
            now = dict(conn.execute("SELECT relation || key_json, max(capture_id) FROM "
                                    "row_current GROUP BY 1"))
        jobs = [(k, first.get(k[0] + k[1], now[k[0] + k[1]]), now[k[0] + k[1]]) for k in keys]
        plan = delta.Plan(self.schema)
        for n in (1, 10, 60):
            state = delta.State(self.root / f"restamps-{n}.sqlite")
            self.addCleanup(state.close)
            one = delta.Restamps(state, plan, True)
            parts = delta.Restamps(state, plan, True)
            with closing(delta._ro(self.mirror_path)) as conn:
                serial = one.same_many(conn, self.mirror_path, jobs[:n], workers=1)
                with mock.patch.object(delta_restamp, "PARALLEL_JOBS", 1), \
                        mock.patch.object(delta_restamp, "PARALLEL_CHUNK", 4):
                    parallel = parts.same_many(conn, self.mirror_path, jobs[:n], workers=3)
            self.assertEqual(parallel, serial, n)
            self.assertEqual(parts.checked, one.checked, n)
            self.assertEqual(len(parallel), n)
            self.assertEqual(parts.compared["workers"], min(3, -(-n // 4)) if n > 1 else 1)
        self.assertIn(True, serial)
        self.assertIn(False, serial)

    def served_by(self, object_id):
        """The store of the newest published layer owning ``object_id`` (None: served)."""
        pointer = json.loads((self.root / "delta" / delta.POINTER).read_text())
        return next((item["store"] for item in pointer["layers"]
                     if object_id in self.owned(item["store"])), None)

    def test_a_fold_keeps_a_change_a_cycle_has_not_published_yet(self):
        """The fold replaces every layer it read: a change a cycle discovered but did not
        publish (still open) is folded too, so a record never falls back to the served
        version, and stays open for the next cycle."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED",
                      total_cost="36.00")
        self.capture(T2)
        first = self.cycle(base)
        po_a = next(o for o in self.owned(first["store"]) if '"po-a"' in o)
        self.fake.set("public.app_purchase_order_line", "l1", quantity="99")
        self.capture(T2 + timedelta(minutes=30))
        self.cycle(base)
        # po-a changes again; a cycle discovers it but publishes nothing
        self.fake.set("public.app_purchase_order", "po-a", status="CLOSED", total_cost="40.00")
        self.capture(T2 + timedelta(hours=1))
        self.cycle(base, publish=False)
        fold = self.cycle(base, compact_only=True)
        self.assertEqual(self.served_by(po_a), fold["store"])
        newest = self.full("gen-newest.sqlite")
        self.assertEqual(delta.compare(Path(fold["store"]), newest, [po_a])["differ"], 0)
        # still open: the next cycle projects it into a layer of its own
        again = self.cycle(base)
        self.assertEqual(again["layer"], "added")
        self.assertIn(po_a, self.owned(again["store"]))

    def test_a_cycle_that_fails_before_publishing_leaves_its_changes_to_the_next(self):
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        with mock.patch.object(delta, "project_layer", side_effect=RuntimeError("cut")):
            with self.assertRaises(RuntimeError):
                self.cycle(base)
        self.assertFalse((self.root / "delta" / delta.POINTER).exists())
        report = self.cycle(base)   # nothing new is discovered, the open change is kept
        self.assertEqual(report["new_changes"]["portal_api"], 0)
        owned = self.owned(report["store"])
        self.assertTrue(any('"po-a"' in o for o in owned), owned)
        self.assertEqual(delta.compare(Path(report["store"]), self.full("gen2.sqlite"),
                                       owned)["differ"], 0)

    def test_a_failed_subset_build_fails_the_cycle_after_the_others_finish(self):
        # the subsets are built at once: one failing still fails the cycle (nothing
        # published, its change left open), and the builds beside it ran to their end
        finished = []

        def slow():
            time.sleep(0.2)
            finished.append("slow")

        def broken():
            raise RuntimeError("subset cut")
        with self.assertRaisesRegex(RuntimeError, "subset cut"):
            delta.build_subsets({"broken": broken, "slow": slow})
        self.assertEqual(finished, ["slow"])
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        with mock.patch.object(delta, "mirror_subset", side_effect=RuntimeError("cut")):
            with self.assertRaisesRegex(RuntimeError, "cut"):
                self.cycle(base)
        self.assertFalse((self.root / "delta" / delta.POINTER).exists())
        report = self.cycle(base)
        self.assertEqual(set(report["subsets"]), {"portal_api"})
        self.assertIn("seconds", report["subsets"]["portal_api"])
        # each source's scan and each discovery step says its seconds
        self.assertLessEqual({"portal_api", "reproject", "awaited", "held"},
                             set(report["discover_seconds"]))
        owned = self.owned(report["store"])
        self.assertTrue(any('"po-a"' in o for o in owned), owned)
        self.assertEqual(delta.compare(Path(report["store"]), self.full("gen2.sqlite"),
                                       owned)["differ"], 0)

    def test_the_mirror_subset_leaves_out_the_key_log_and_keeps_every_row_read(self):
        self.capture(T1)
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        with sqlite3.connect(self.mirror_path) as live:
            logged = live.execute("SELECT count(*) FROM key_log").fetchone()[0]
            keys = live.execute("SELECT relation, key_json FROM row_current").fetchall()
        self.assertGreater(logged, 0)   # the writer's triggers filled it
        out = self.root / "subset.sqlite"
        delta.mirror_subset(self.mirror_path, out, keys)
        with sqlite3.connect(out) as sub, sqlite3.connect(self.mirror_path) as live:
            self.assertEqual(sub.execute("SELECT count(*) FROM key_log").fetchone()[0], 0)
            for table in ("row_current", "row_version", "row_removal", "capture",
                          "capture_state", "relation_state", "mirror_meta"):
                self.assertEqual(sorted(sub.execute(f"SELECT * FROM {table}").fetchall()),
                                 sorted(live.execute(f"SELECT * FROM {table}").fetchall()),
                                 table)

    def _mirror_rows(self, path):
        """Every row of every table a mirror subset holds, in its rowid order."""
        with closing(sqlite3.connect(path)) as conn:
            return {table: conn.execute(f"SELECT * FROM {table}" + (
                        "" if "WITHOUT ROWID" in sql.upper() else " ORDER BY rowid")).fetchall()
                    for table, sql in conn.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT "
                        "LIKE 'sqlite_%'")}

    def _many_versions(self):
        """A mirror with 60 more lines, each with three versions, and one removed."""
        lines = self.fake.tables["public.app_purchase_order_line"]
        for n in range(60):
            lines.append({"id": f"m{n:02d}", "purchase_order_id": "po-a", "quantity": "1",
                          "uom": "EA", "unit_cost": "1"})
        self.capture(T1)
        for step, at in enumerate((T2, T2 + timedelta(hours=1)), 2):
            for n in range(0, 60, 2):
                self.fake.set("public.app_purchase_order_line", f"m{n:02d}", quantity=str(step))
            if step == 3:
                lines[:] = [row for row in lines if row["id"] != "m05"]
            self.capture(at)
        with closing(sqlite3.connect(self.mirror_path)) as conn:
            return sorted(conn.execute("SELECT DISTINCT relation, key_json FROM row_version "
                                       "UNION SELECT relation, key_json FROM row_current"))

    def test_a_mirror_subset_read_in_parts_holds_the_one_readers_rows_in_its_order(self):
        from ontology import delta_subsets
        keys = self._many_versions()
        self.assertGreater(len(keys), 60)
        for n in (1, 10, 60):
            want = keys[:n]
            with mock.patch.object(delta_subsets, "MIRROR_READERS", 1):
                one = delta.mirror_subset(self.mirror_path, self.root / f"one-{n}.sqlite", want)
            with mock.patch.object(delta_subsets, "MIRROR_READERS", 4), \
                    mock.patch.object(delta_subsets, "MIRROR_PART_KEYS", 1), \
                    mock.patch.object(delta_subsets, "MIRROR_BLOCK_KEYS", 3):
                parts = delta.mirror_subset(self.mirror_path, self.root / f"parts-{n}.sqlite",
                                            want)
            self.assertEqual(one["serial"], "small")
            self.assertEqual((parts["parts"], parts.get("serial")), (min(4, n), None)
                             if n > 1 else (1, "small"))
            rows = self._mirror_rows(self.root / f"parts-{n}.sqlite")
            self.assertEqual(rows, self._mirror_rows(self.root / f"one-{n}.sqlite"), n)
            # every version of each wanted key, none lost or doubled, no other key
            held = {(r[0], r[1]) for t in ("row_current", "row_version") for r in rows[t]}
            self.assertEqual(held, set(want))
            self.assertEqual(rows["key_log"], [])
            self.assertEqual(list(self.root.glob(f"parts-{n}.sqlite.part-*")), [])
        # a caller with no change mark to check the readers by: the one transaction, said
        with mock.patch.object(delta_subsets, "MIRROR_READERS", 4), \
                mock.patch.object(delta_subsets, "MIRROR_PART_KEYS", 1):
            plain = delta_subsets.mirror_subset(self.mirror_path, self.root / "plain.sqlite",
                                                keys)
        with mock.patch.object(delta_subsets, "MIRROR_READERS", 1):
            delta.mirror_subset(self.mirror_path, self.root / "one.sqlite", keys)
        self.assertEqual((plain["parts"], plain["serial"]), (1, "no_mark"))
        self.assertEqual(self._mirror_rows(self.root / "plain.sqlite"),
                         self._mirror_rows(self.root / "one.sqlite"))

    def test_a_mirror_snapshot_moving_between_reader_opens_is_read_again_or_in_one(self):
        # a capture committing while the readers open moves the mark: they all open
        # again; still moving after every try, the rows are read in the one transaction
        from ontology import delta_subsets
        keys = self._many_versions()
        real = delta._snapshot_mark
        moves = {"left": 1}

        def moving(conn, schema):
            mark = real(conn, schema)
            if conn.row_factory is not sqlite3.Row and moves["left"]:   # a reader
                moves["left"] -= 1
                return ("moved",)
            return mark
        with mock.patch.object(delta_subsets, "MIRROR_READERS", 3), \
                mock.patch.object(delta_subsets, "MIRROR_PART_KEYS", 1), \
                mock.patch.object(delta_subsets, "MIRROR_BLOCK_KEYS", 4):
            with mock.patch.object(delta, "_snapshot_mark", side_effect=moving):
                again = delta.mirror_subset(self.mirror_path, self.root / "again.sqlite", keys)
            moves["left"] = 10 ** 6
            with mock.patch.object(delta, "_snapshot_mark", side_effect=moving):
                serial = delta.mirror_subset(self.mirror_path, self.root / "serial.sqlite",
                                             keys)
        with mock.patch.object(delta_subsets, "MIRROR_READERS", 1):
            delta.mirror_subset(self.mirror_path, self.root / "one.sqlite", keys)
        self.assertEqual((again["parts"], again["snapshot_tries"], again.get("serial")),
                         (3, 1, None))
        self.assertEqual((serial["parts"], serial["serial"]), (1, "snapshot_moved"))
        one = self._mirror_rows(self.root / "one.sqlite")
        self.assertEqual(self._mirror_rows(self.root / "again.sqlite"), one)
        self.assertEqual(self._mirror_rows(self.root / "serial.sqlite"), one)

    def test_a_cycle_without_room_for_its_size_is_refused_and_its_changes_kept(self):
        """11-11: cycles failed "database or disk is full" and near the memory limit an
        hour in. A cycle short of disk (work and temp) or memory for the records it follows
        is refused before its closure; its changes stay open for the next cycle."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        with mock.patch.object(delta, "PREFLIGHT_DISK_PER_RECORD", 1 << 60), \
                mock.patch.object(delta, "closure", side_effect=AssertionError("closure")):
            refused = self.cycle(base)
        self.assertEqual(refused["status"], "preflight_refused", refused)
        self.assertGreaterEqual(refused["preflight"]["records"], 1)
        self.assertTrue(all(k.startswith("disk:") for k in refused["preflight"]["short"]))
        with mock.patch.object(delta, "memory_room", return_value=1 << 20):
            refused = self.cycle(base)
        self.assertEqual(list(refused["preflight"]["short"]), ["memory"], refused)
        self.assertFalse((self.root / "delta" / delta.POINTER).exists())
        report = self.cycle(base)   # room again: the kept change is projected
        self.assertNotIn("status", report)
        self.assertTrue(any('"po-a"' in o for o in self.owned(report["store"])))

    def test_a_value_changed_and_changed_back_is_projected_with_its_history(self):
        """A -> B -> A: the current row reads as the served one, but a version in between
        differs, so the record is a change (a full build holds all three versions)."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-b", status="CANCELLED")
        self.capture(T2)
        self.fake.set("public.app_purchase_order", "po-b", status="OPEN")
        self.capture(T2 + timedelta(hours=1))
        report = self.cycle(base)
        owned = self.owned(report["store"])
        po_b = [o for o in owned if '"po-b"' in o]
        self.assertTrue(po_b, owned)
        self.assertEqual(delta.compare(Path(report["store"]), self.full("gen2.sqlite"),
                                       po_b)["differ"], 0)

    def test_an_unchanged_record_re_derived_equals_the_served_generation(self):
        """The closure is complete: re-deriving records that did not change gives the
        served generation's rows exactly, links to unchanged partners included."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.capture(T2 + timedelta(hours=1))   # a capture that changes nothing
        forced = {"portal_api": [("public.app_purchase_order", json.dumps({"id": "po-b"},
                                                                          separators=(",", ":"))),
                                 ("public.app_purchase_order_line",
                                  json.dumps({"id": "l2"}, separators=(",", ":")))]}
        report = self.cycle(base, force_changed=forced, publish=False)
        owned = self.owned(report["store"])
        self.assertEqual(len(owned), 2, owned)
        result = delta.compare(Path(report["store"]), base, owned)
        self.assertEqual(result["differ"], 0, result)



class CycleReadsTests(DeltaCase):
    """What a cycle read of each source rides in its layer (``delta.READS_KEY``), so the
    served data's reach per source is what was read and applied, never a cycle stamp
    (review 2dedd09881)."""

    def test_a_layer_says_when_each_scan_began_and_that_mail_was_skipped(self):
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        began: list[str] = []
        scan = delta.portal_changes

        def portal(*args, **kwargs):
            began.append(delta._now())
            return scan(*args, **kwargs)

        with mock.patch.object(delta, "portal_changes", side_effect=portal):
            before = delta._now()
            report = self.cycle(base)
        self.assertIn(report["layer"], ("added", "compacted"))   # the first is cumulative
        with sqlite3.connect(report["store"]) as layer:
            reads = json.loads(layer.execute("SELECT value FROM store_meta WHERE key = ?",
                                             (delta.READS_KEY,)).fetchone()[0])
        # the Portal scan's start is taken before its capture is opened (a capture
        # committed after it is not claimed), not when the layer is named after discovery
        # and the closure read
        self.assertEqual(reads["portal_api"]["state"], "complete")
        self.assertTrue(before <= reads["portal_api"]["read_from"] <= began[0], reads)
        # the Portal capture's own last refresh from the Portal, read before the scan:
        # how far into the Portal's data that read can reach (review 201871e7b7)
        refreshed = reads["portal_api"]["refreshed_at"]
        self.assertTrue(refreshed and refreshed <= reads["portal_api"]["read_from"], reads)
        stamp = Path(report["store"]).name[len("delta-"):-len(".sqlite")]
        self.assertLess(reads["portal_api"]["read_from"].replace("-", "").replace(":", "")
                        .replace(".", "")[:21], stamp)
        # no people exclusion here: mail never read, said so, never complete
        self.assertTrue(report["mail_skipped"])
        self.assertEqual({k: v for k, v in reads["graph_mail"].items() if k != "read_from"},
                         {"state": "skipped", "left": 0,
                          "reason": "people_exclusion_unavailable", "refreshed_at": None,
                          "refresh_overdue": False})
        # no capture store here: nothing said of a source no scan read
        self.assertEqual(set(reads), {"portal_api", "graph_mail"})

    def test_a_capped_or_undecided_source_is_capped_and_an_unknown_one_dropped(self):
        report = {"read_from": {"portal_api": "2026-11-17T10:00:00.000000Z",
                                "graph_mail": "2026-11-17T10:00:01.000000Z",
                                "bc": "2026-11-17T10:00:02.000000Z",
                                "nonsense": "2026-11-17T10:00:03.000000Z",
                                "teams": None},
                  "deferred": {"portal_api": 12}}
        fresh = {"graph_mail": [("undecided-box", "m1"), ("undecided-box", "m2"),
                                ("decided-box", "m3")]}
        left = delta._left_open(report, fresh, {"undecided-box"})
        self.assertEqual(left, {"portal_api": 12, "graph_mail": 2})
        reads = delta.cycle_reads(report, left)
        self.assertEqual({s: (r["state"], r["left"]) for s, r in reads.items()},
                         {"portal_api": ("capped", 12), "graph_mail": ("capped", 2),
                          "bc": ("complete", 0)})
        self.assertEqual(delta.cycle_reads({**report, "mail_skipped": "x"}, left)
                         ["graph_mail"]["state"], "skipped")


class DeltaDocumentTests(DeltaCase):
    """A cycle reads files under a budget: a file it has no time for is pending, never
    unreadable; the rows of its record publish, the record stays open, and the next
    cycle's layer equals a full build. Readings live in the delta directory, where a
    killed cycle leaves them, and the next cycle takes in what a killed one read."""

    def setUp(self):
        super().setUp()
        from integrations.tests.test_capture_sharepoint import CaptureCase, scope
        from ontology.schema import load_schema
        from ontology.tests.test_document_fields import SLIP, pdf
        os.environ.pop("PLX_WORKBENCH_API_KEY", None)
        case = CaptureCase("run")
        case.setUp()
        self.addCleanup(case.tearDown)
        case.drive.file("01SLIP", "packing list PO100235.pdf", "01AOS", pdf(SLIP))
        self.files, self.scope, self.state = case, scope, case.state
        self.schema, self.slip = load_schema(), pdf(SLIP)

    def capture(self, at):
        super().capture(at)
        self.assertTrue(self.files.capture().run(self.scope())["complete"])

    def full(self, name):
        from ontology.project import SharePointCaptures
        with MirrorCaptures(self.mirror_path) as captures, \
                SharePointCaptures(self.state) as files, \
                self.generation_readings([files.blobs]):
            build_store(self.root / name, self.schema,
                        {"portal_api": captures, "sharepoint": files},
                        normalizer=normalizer, clock=lambda: T2,
                        post_project=build_steps.post_project(
                            self.state, "plx", scratch=self.root / "steps"))
        return self.root / name

    def cycle(self, base, environ=None, **options):
        return delta.build_delta(self.state, self.mirror_path, self.root / "delta",
                                 base_path=base, schema=self.schema, normalizer=normalizer,
                                 workers=_workers(options),
                                 environ=environ or {}, **options)

    def test_a_file_without_time_is_pending_and_its_record_follows_a_layer_later(self):
        self.capture(T1)
        base = self.full("gen1.sqlite")
        # a new version of the packing list: bytes no build has read
        self.files.drive.change("01SLIP", self.slip.replace(b"PL-5512", b"PL-5513"))
        self.capture(T2)
        from integrations.tests.test_capture_sharepoint import DRIVE
        record = ("item", DRIVE, "01SLIP")
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            first = self.cycle(base, environ={"PLX_DELTA_DOCUMENT_SECONDS": "1e-9"})
        self.assertEqual(first["documents"]["held_open"], {"sharepoint": 1}, first)
        self.assertEqual(first["documents"]["timed_out"], 0)
        # the layer and the pointer say the record's document fields are pending
        with sqlite3.connect(first["store"]) as conn:
            noted = json.loads(conn.execute("SELECT value FROM store_meta WHERE key = "
                                            "'documents_pending'").fetchone()[0])
        self.assertEqual(noted["records"], {"sharepoint": [list(record)]})
        self.assertEqual(json.loads((self.root / "delta" / delta.POINTER).read_text())
                         ["documents"]["pending"], 1)
        state = delta.State(self.root / "delta" / "state.sqlite")
        self.addCleanup(state.close)
        # held: queued for a later cycle, not followed by every cycle
        self.assertEqual(state.queued(), {"sharepoint": [record]})
        self.assertNotIn(record, state.changed("sharepoint", open_only=True))
        # nothing was kept for the file: it is read, not served as unreadable, next time
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            second = self.cycle(base)
        self.assertEqual(second["held_queue"]["taken"], 1, second)
        self.assertEqual(second["documents"]["pending"], 0, second)
        self.assertEqual(state.queued(), {})
        self.assertNotIn(record, state.changed("sharepoint", open_only=True))
        full = self.full("gen2.sqlite")
        # the first layer lacks what the file's fields make; the second equals a full build
        held = self.owned(first["store"])
        self.assertGreater(delta.compare(Path(first["store"]), full, held)["differ"], 0)
        owned = self.owned(second["store"])
        self.assertLessEqual(set(held), set(owned))
        self.assertEqual(delta.compare(Path(second["store"]), full, owned)["differ"], 0)
        # the readings stay in the delta directory (none left in a work directory)
        delta_dir = self.root / "delta"
        self.assertTrue(all((delta_dir / name).is_file() for name in delta.KEPT))
        self.assertFalse([p for p in delta_dir.iterdir() if p.name.startswith("work-")])
        # the superseded version is found by every scan since the generation: once its
        # layer holds it, a cycle with nothing new projects nothing (live 2026-11-07:
        # about 1,900 such files re-projected with 25,000 records every cycle)
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            third = self.cycle(base)
        self.assertEqual(third["layer"], "none: nothing new", third)
        self.assertEqual(third["new_changes"].get("sharepoint"), 0)

    def test_a_cycle_follows_its_new_changes_and_one_batch_of_held_records(self):
        # 11-12: 200k records held for unread files were followed, with their closure,
        # by every cycle: 3.2 h for 24 new changes. Held records now wait in a queue and
        # a cycle takes back one batch; its new changes still equal a full build, and
        # the queue drains with no record lost or projected twice in one cycle.
        from integrations.tests.test_capture_sharepoint import DRIVE
        self.files.drive.file("02SLIP", "packing list 2.pdf", "01AOS", self.slip)
        self.files.drive.file("03SLIP", "packing list 3.pdf", "01AOS", self.slip)
        self.capture(T1)
        base = self.full("gen1.sqlite")
        from ontology.tests.test_document_fields import SLIP, pdf
        for n, iid in enumerate(("01SLIP", "02SLIP", "03SLIP")):   # three files, each new
            self.files.drive.change(iid, pdf([[line.replace("PL-5512", f"PL-6{n}00")
                                               for line in page] for page in SLIP]))
        self.capture(T2)
        records = [("item", DRIVE, iid) for iid in ("01SLIP", "02SLIP", "03SLIP")]
        one = {"PLX_DELTA_HELD_BATCH": "1"}
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            first = self.cycle(base, environ={**one, "PLX_DELTA_DOCUMENT_SECONDS": "1e-9"})
        self.assertEqual(first["documents"]["held_open"], {"sharepoint": 3}, first)
        self.assertEqual(first["documents"]["pending"], 3, first)
        state = delta.State(self.root / "delta" / "state.sqlite")
        self.addCleanup(state.close)
        self.assertEqual(sorted(state.queued()["sharepoint"]), records)
        # one new change: the cycle follows it and one held record, not all three
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED",
                      total_cost="36.00")
        self.capture(T2 + timedelta(hours=1))
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            second = self.cycle(base, environ=one)
        self.assertEqual(second["held_queue"], {"batch": 1, "taken": 1}, second)
        self.assertEqual(second["followed"]["sharepoint"], 1, second)
        self.assertEqual(second["followed"]["portal_api"], 1, second)
        # the layer still says every pending file and held record, not only its own
        self.assertEqual(second["documents"]["pending"], 2, second)
        self.assertEqual(second["documents"]["queued"], 2, second)
        with sqlite3.connect(second["store"]) as conn:
            noted = json.loads(conn.execute("SELECT value FROM store_meta WHERE key = "
                                            "'documents_pending'").fetchone()[0])
        self.assertEqual(sorted(map(tuple, noted["records"]["sharepoint"])),
                         sorted(state.queued()["sharepoint"]))
        full = self.full("gen2.sqlite")
        owned = self.owned(second["store"])
        self.assertTrue([o for o in owned if "po-a" in o], owned)
        self.assertEqual(delta.compare(Path(second["store"]), full, owned)["differ"], 0)
        # the queue drains one record a cycle, oldest first, each equal to a full build
        layers = {}
        for _ in range(2):
            with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
                more = self.cycle(base, environ=one)
            self.assertEqual(more["held_queue"]["taken"], 1, more)
            self.assertEqual(sum(more["followed"].values()), 1, more)
            mine = self.owned(more["store"])
            self.assertEqual(delta.compare(Path(more["store"]), full, mine)["differ"], 0)
            layers[more["store"]] = mine
        self.assertEqual(state.queued(), {})
        self.assertEqual(state.held_files().execute("SELECT count(*) FROM files")
                         .fetchone()[0], 0)
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            last = self.cycle(base, environ=one)
        self.assertEqual(last["layer"], "none: nothing new", last)
        # every held record was projected again after its file was read
        projected = {o for owned_ids in [owned, *layers.values()] for o in owned_ids}
        for iid in ("01SLIP", "02SLIP", "03SLIP"):
            self.assertTrue([o for o in projected if iid in o], (iid, projected))

    def test_a_killed_cycles_work_is_taken_in_and_its_directory_removed(self):
        delta_dir = self.root / "delta"
        killed = delta_dir / "work-20261106T090527966581"
        live = delta_dir / "work-20261106T101114626273"
        for work in (killed, live):
            (work / "gen").mkdir(parents=True)
        with sqlite3.connect(killed / "gen" / "fields.sqlite") as conn:
            conn.execute("CREATE TABLE fields (key TEXT PRIMARY KEY, code TEXT NOT NULL, "
                         "value TEXT NOT NULL, used INTEGER NOT NULL)")
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO fields VALUES ('[\"aa\"]', 'code-1', '{}', 7)")
        orphan = delta_dir / ".delta-20261106T090527966581.sqlite.build-0a1b2c"
        owned = delta_dir / ".delta-20261106T101114626273.sqlite.build-3d4e5f"
        for path in (orphan, owned):
            path.write_bytes(b"partial store")
        old = 1_000_000_000
        for path in (killed, live, orphan, owned):
            os.utime(path, (old, old))
        with delta._locked(live / ".busy"):   # a cycle still works in this one
            swept = delta.sweep(delta_dir)
        self.assertEqual(swept, {"work_dirs": 1, "files": 1, "adopted": 1, "left": 0})
        self.assertFalse(killed.exists() or orphan.exists())
        self.assertTrue(live.is_dir() and owned.is_file())
        with sqlite3.connect(delta_dir / "fields.sqlite") as conn:
            self.assertEqual(conn.execute("SELECT key, code FROM fields").fetchall(),
                             [('["aa"]', "code-1")])
        # readings that cannot be read now: the directory waits for a later sweep
        broken = delta_dir / "work-20261106T110000000000"
        (broken / "gen").mkdir(parents=True)
        (broken / "gen" / "readings.sqlite").write_bytes(b"not a database, made-up" * 64)
        recent = time.time() - 3600
        os.utime(broken, (recent, recent))
        self.assertEqual(delta.sweep(delta_dir)["left"], 1)
        self.assertTrue(broken.is_dir())


class DeltaMailDocumentTests(DeltaCase):
    """The same for a mail attachment: a message whose attachment a cycle had no time for
    stays open, and the next cycle's layer equals a full build."""

    def setUp(self):
        super().setUp()
        from integrations.capture_mail import MailCaptureStore
        from integrations.tests import test_capture_mail as tcm
        from ontology.schema import load_schema
        from ontology.tests.test_document_fields import QUOTE, SLIP, pdf
        os.environ.pop("PLX_WORKBENCH_API_KEY", None)
        self.tcm, self.schema = tcm, load_schema()
        self.graph = tcm.FakeGraph()
        self.graph.put(tcm.BOX_A, "MSG-D0", "CK-D0", subject="Documents 0",
                       body="Attached for PO100230.",
                       attachments=[tcm.file_attachment("ATT-D0", pdf(SLIP), "doc0.pdf")])
        self.quote = pdf(QUOTE)
        self.store = MailCaptureStore(self.state, clock=tcm.Clock())
        self.addCleanup(self.store.close)
        self.environ = {"PLX_EXCLUDED_PEOPLE_OIDS": tcm.ENV["PLX_EXCLUDED_PEOPLE_OIDS"]}

    def capture(self, at):
        from integrations import graph_read
        from integrations.capture_mail import MailCapture
        from integrations.graph_read import GraphMailReader
        from integrations.live_source_guard import BoundedBackoff
        super().capture(at)
        api, _ = graph_read.build_graph(self.tcm.ENV, sender=self.graph, retry=BoundedBackoff(
            sleep=lambda s: None, jitter=lambda: 0.0))
        run = MailCapture(self.store, GraphMailReader(api, self.tcm.capture_audience()),
                          self.tcm.CAPTURE, sleep=lambda s: None).run(self.tcm.SCOPE)
        self.assertTrue(run["complete"], run)

    def full(self, name):
        from ontology.project import MailCaptures
        with MirrorCaptures(self.mirror_path) as captures, MailCaptures(
                self.state, internal_domains=delta._internal_domains(self.environ)) as mail, \
                self.generation_readings([mail.blobs]):
            build_store(self.root / name, self.schema,
                        {"portal_api": captures, "graph_mail": mail},
                        normalizer=normalizer, clock=lambda: T2,
                        post_project=build_steps.post_project(
                            self.state, "plx", scratch=self.root / "steps"))
        return self.root / name

    def cycle(self, base, environ=None, **options):
        return delta.build_delta(self.state, self.mirror_path, self.root / "delta",
                                 base_path=base, schema=self.schema, normalizer=normalizer,
                                 workers=_workers(options),
                                 environ={**self.environ, **(environ or {})}, **options)

    def test_a_mailbox_the_guard_cannot_decide_after_the_closure_is_left_out_not_fatal(self):
        # CC-P-01: the changed mail is decided when it is found (``discover``); a mailbox
        # met only after the closure (a thread's context, a back-link) that the people
        # exclusion guard could not decide raised ExclusionUnavailable there, failing the
        # whole cycle after its closure was paid for (10.4 CPU-h of failed cycles). It is
        # now left out (never read) and counted; the cycle publishes the rest.
        from integrations.people_exclusion import ExclusionUnavailable, PeopleExclusion
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.graph.put(self.tcm.BOX_A, "MSG-D1", "CK-D1", subject="Documents 1",
                       body="Freight quote for PO100234.")
        self.capture(T2)
        finding = {"now": False}
        real_discover = delta.discover

        def discover(*args, **kwargs):
            finding["now"] = True
            try:
                return real_discover(*args, **kwargs)
            finally:
                finding["now"] = False

        def is_excluded(guard, value):
            if finding["now"]:
                return False
            raise ExclusionUnavailable("excluded_people_unresolved")
        with mock.patch.object(delta, "discover", discover), \
                mock.patch.object(PeopleExclusion, "is_excluded", is_excluded), \
                mock.patch.object(PeopleExclusion, "decides",
                                  lambda guard, value: finding["now"]), \
                mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            report = self.cycle(base)
        self.assertGreaterEqual(report.get("mail_undecided_mailboxes", 0), 1, report)
        self.assertIn(report["layer"], ("added", "compacted"), report)
        self.assertNotIn(self.tcm.BOX_A, json.dumps(report))     # a count, no address
        layer = sqlite3.connect(report["store"])
        self.addCleanup(layer.close)
        self.assertEqual(layer.execute(
            "SELECT count(*) FROM objects WHERE object_id LIKE '%MSG-D1%'").fetchone()[0], 0)
        # never read, so never marked done: it stays open and out of the kept context
        state = delta.State(self.root / "delta" / "state.sqlite")
        self.addCleanup(state.close)
        message = [k for k in state.changed("graph_mail") if "MSG-D1" in k[1]]
        self.assertEqual(len(message), 1, state.changed("graph_mail"))
        self.assertIn(message[0], state.changed("graph_mail", open_only=True))
        self.assertNotIn(message[0], state.context("graph_mail"))
        # the first cycle whose guard decides the mailbox projects it, as a full build does
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            second = self.cycle(base)
        self.assertNotIn("mail_undecided_mailboxes", second)
        self.assertEqual(second["layer"], "added", second)
        self.assertNotIn(message[0], state.changed("graph_mail", open_only=True))
        owned = [o for o in self.owned(second["store"]) if "MSG-D1" in o]
        self.assertTrue(owned, self.owned(second["store"]))
        full = self.full("gen2.sqlite")
        self.assertEqual(delta.compare(Path(second["store"]), full, owned)["differ"], 0)

    def test_a_mailbox_whose_exclusion_lookup_fails_is_left_open_not_fatal(self):
        # the guard decides the mailbox but its exclusion lookup is unavailable after the
        # closure: the same as undecided (left out, kept open), never a failed cycle
        from integrations.people_exclusion import ExclusionUnavailable, PeopleExclusion
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.graph.put(self.tcm.BOX_A, "MSG-D2", "CK-D2", subject="Documents 2",
                       body="Freight quote for PO100234.")
        self.capture(T2)
        finding = {"now": False}
        real_discover = delta.discover

        def discover(*args, **kwargs):
            finding["now"] = True
            try:
                return real_discover(*args, **kwargs)
            finally:
                finding["now"] = False

        def is_excluded(guard, value):
            if finding["now"]:
                return False
            raise ExclusionUnavailable("excluded_people_unresolved")
        with mock.patch.object(delta, "discover", discover), \
                mock.patch.object(PeopleExclusion, "is_excluded", is_excluded), \
                mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            report = self.cycle(base)
        self.assertGreaterEqual(report.get("mail_undecided_mailboxes", 0), 1, report)
        state = delta.State(self.root / "delta" / "state.sqlite")
        self.addCleanup(state.close)
        self.assertTrue([k for k in state.changed("graph_mail", open_only=True)
                         if "MSG-D2" in k[1]])

    def test_a_message_whose_attachment_is_pending_follows_a_layer_later(self):
        self.capture(T1)
        base = self.full("gen1.sqlite")
        # a new message carrying a quote no build has read
        self.graph.put(self.tcm.BOX_A, "MSG-D1", "CK-D1", subject="Documents 1",
                       body="Freight quote for PO100234.",
                       attachments=[self.tcm.file_attachment("ATT-D1", self.quote,
                                                             "quote.pdf")])
        self.capture(T2)
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            first = self.cycle(base, environ={"PLX_DELTA_DOCUMENT_SECONDS": "1e-9"})
        self.assertFalse(first.get("mail_skipped"), first)
        self.assertEqual(first["documents"]["held_open"], {"graph_mail": 1}, first)
        state = delta.State(self.root / "delta" / "state.sqlite")
        self.addCleanup(state.close)
        queued = state.queued().get("graph_mail", [])
        held = [k for k in queued if "MSG-D1" in k[1]]
        self.assertEqual(len(held), 1, queued)
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            second = self.cycle(base)
        self.assertEqual(second["documents"]["pending"], 0, second)
        self.assertNotIn(held[0], state.changed("graph_mail", open_only=True))
        self.assertNotIn(held[0], state.queued().get("graph_mail", []))
        full = self.full("gen2.sqlite")
        # the second layer holds the quote's own objects the first had no reading for
        first_owned, owned = self.owned(first["store"]), self.owned(second["store"])
        read = set(owned) - set(first_owned)
        self.assertTrue(read and all("ATT-D1" in o for o in read), (first_owned, owned))
        self.assertEqual(delta.compare(Path(second["store"]), full, owned)["differ"], 0)


    def test_an_attachment_the_current_version_dropped_is_not_left_current(self):
        """CAP-L96: a message whose current version no longer carries an attachment (live
        11-14: 101 Attachment objects in Postgres whose message's current version dropped
        them, still live). The changed message's layer closes the dropped attachment as a
        full build does, never leaves it current."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.graph.put(self.tcm.BOX_A, "MSG-D0", "CK-D0b", subject="Documents 0 (edited)",
                       body="Attached for PO100230.", attachments=[])
        self.capture(T2)
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            report = self.cycle(base)
        self.assertFalse(report.get("mail_skipped"), report)
        full = self.full("gen2.sqlite")
        owned = self.owned(report["store"])
        attachment = [o for o in owned if "ATT-D0" in o and o.startswith("Attachment")]
        self.assertTrue(attachment, owned)
        self.assertEqual(delta.compare(Path(report["store"]), full, owned)["differ"], 0)
        for store in (full, Path(report["store"])):
            conn = sqlite3.connect(store)
            try:
                live = conn.execute(
                    "SELECT count(*) FROM object_versions WHERE object_id = ? AND "
                    "superseded_at IS NULL", (attachment[0],)).fetchone()[0]
                missing = conn.execute("SELECT missing_from_source_since FROM objects WHERE "
                                       "object_id = ?", (attachment[0],)).fetchone()
            finally:
                conn.close()
            # missing from the source since the version that carried it was superseded,
            # as a removed message's attachments are; never current and unmarked
            self.assertTrue(missing and missing[0], (store, live, missing))
        # a current version whose attachment listing was cut says nothing about the
        # attachment: superseded as before, never marked missing on a guess
        capture = sqlite3.connect(self.state / "mail-capture" / "capture.db")
        try:
            capture.execute("UPDATE messages SET attachments_status = 'truncated' "
                            "WHERE superseded_at IS NULL AND message_id = 'MSG-D0'")
            capture.commit()
        finally:
            capture.close()
        cut = self.full("gen3.sqlite")
        conn = sqlite3.connect(cut)
        try:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM object_versions WHERE object_id = ? AND "
                "superseded_at IS NULL", (attachment[0],)).fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT missing_from_source_since FROM objects "
                                           "WHERE object_id = ?", (attachment[0],)).fetchone()[0])
        finally:
            conn.close()

    def test_a_stale_served_attachment_is_reopened_and_marked_missing(self):
        """CAP-L96: served mail objects still current although the store says they are gone
        (live 11-15: 101 attachments the current complete listing dropped, 10 of messages
        deleted, each found by no later cycle) are found (``delta_reopen``), opened in the
        delta state, and the next cycle's layer marks them missing exactly as a full build
        does. An excluded or undecidable mailbox, or no usable exclusion, opens nothing."""
        from integrations.people_exclusion import PeopleExclusion
        from operating import delta_reopen
        self.graph.put(self.tcm.BOX_A, "MSG-D9", "CK-D9", subject="Documents 9",
                       body="Attached for PO100231.",
                       attachments=[self.tcm.file_attachment("ATT-D9", self.quote, "doc9.pdf")])
        self.capture(T1)
        base = self.full("gen1.sqlite")
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            self.cycle(base)   # the state now counts from this generation
        self.graph.put(self.tcm.BOX_A, "MSG-D0", "CK-D0b", subject="Documents 0 (edited)",
                       body="Attached for PO100230.", attachments=[])
        self.graph.delete(self.tcm.BOX_A, "MSG-D9")
        self.capture(T2)
        capture_db = self.state / "mail-capture" / "capture.db"
        # a discovery that already went past these versions and events (as the live
        # cycles did): no cycle would project them again
        conn = sqlite3.connect(capture_db)
        try:
            top = conn.execute("SELECT MAX(version_id) FROM messages").fetchone()[0]
            events = conn.execute("SELECT MAX(rowid) FROM message_events").fetchone()[0]
        finally:
            conn.close()
        state = delta.State(self.root / "delta" / "state.sqlite")
        try:
            state.put("mail_version", top)
            state.put("mail_event", events + 1)
            state.put("mail_text_since", "9999")
            state.put("mail_event_basis", delta.MAIL_EVENT_BASIS)
        finally:
            state.close()
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            missed = self.cycle(base)
        self.assertFalse([o for o in self.owned(missed["store"]) if "ATT-D" in o]
                         if missed.get("store") else [], missed)

        def served():
            with sqlite3.connect(base) as conn:
                rows = conn.execute(
                    "SELECT binding_id, native_key FROM objects WHERE "
                    "missing_from_source_since IS NULL").fetchall()
            return rows + [("graph_mail.attachments", "not json"),
                           ("graph_mail.messages", json.dumps({"mailbox": 1}))]
        ro = sqlite3.connect(f"file:{capture_db}?mode=ro", uri=True)
        try:
            records, counts = delta_reopen.stale_mail_records(ro, served())
        finally:
            ro.close()
        self.assertEqual(records, {(self.tcm.BOX_A, "MSG-D0"), (self.tcm.BOX_A, "MSG-D9")})
        self.assertEqual((counts["dropped"], counts["gone"], counts["unreadable_keys"]),
                         (1, 1, 2), counts)
        state_path = self.root / "delta" / "state.sqlite"
        guard = PeopleExclusion.from_env(self.environ)
        # fail closed: no guard, an excluded mailbox, a mailbox the guard cannot decide
        self.assertEqual(delta_reopen.reopen(state_path, records, None)["opened"], 0)
        with mock.patch.object(PeopleExclusion, "is_excluded", lambda g, v: True):
            self.assertEqual(delta_reopen.reopen(state_path, records, guard),
                             {"opened": 0, "excluded": 2, "refused": 0})
        with mock.patch.object(PeopleExclusion, "decides", lambda g, v: False):
            self.assertEqual(delta_reopen.reopen(state_path, records, guard)["opened"], 0)
        state = delta.State(state_path)
        try:
            self.assertEqual(state.changed("graph_mail", open_only=True), [])
        finally:
            state.close()
        self.assertEqual(delta_reopen.reopen(state_path, records, guard)["opened"], 2)
        with mock.patch.dict(os.environ, {"PLX_BUILD_WORKERS": "1"}):
            report = self.cycle(base)
        full = self.full("gen2.sqlite")
        owned = self.owned(report["store"])
        stale = [o for o in owned if ("ATT-D0" in o or "ATT-D9" in o)
                 and o.startswith("Attachment")]
        self.assertEqual(len(stale), 2, owned)
        self.assertEqual(delta.compare(Path(report["store"]), full, owned)["differ"], 0)
        with sqlite3.connect(report["store"]) as conn:
            for oid in stale:
                self.assertTrue(conn.execute(
                    "SELECT missing_from_source_since FROM objects WHERE object_id = ?",
                    (oid,)).fetchone()[0], oid)
        # found again: nothing left to reopen once the layer is served
        with sqlite3.connect(report["store"]) as conn:
            layer = {r[0] for r in conn.execute(
                "SELECT native_key FROM objects WHERE missing_from_source_since IS NOT NULL")}
        ro = sqlite3.connect(f"file:{capture_db}?mode=ro", uri=True)
        try:
            again, _ = delta_reopen.stale_mail_records(
                ro, [r for r in served() if r[1] not in layer])
        finally:
            ro.close()
        self.assertEqual(again, set())


class DeltaReopenCardinalityTests(unittest.TestCase):
    """``delta_reopen.stale_mail_records`` over 1, 10 and 60 messages of each kind: every
    gone and every dropped message found once, none of the others, nothing lost or
    doubled, and in the store's own key casing."""

    def test_each_kind_found_once_at_n_1_10_60(self):
        from integrations.capture_mail import MailCaptureStore
        from integrations.tests import test_capture_mail as tcm
        from operating import delta_reopen
        for n in (1, 10, 60):
            with self.subTest(n=n), tempfile.TemporaryDirectory() as tmp:
                MailCaptureStore(Path(tmp), clock=tcm.Clock()).close()
                conn = sqlite3.connect(Path(tmp) / "mail-capture" / "capture.db")
                conn.execute("PRAGMA foreign_keys = OFF")
                box = "Box-1"
                conn.execute("INSERT INTO mailboxes VALUES (?, 'u', '[]', '[]', '[]', 't', 't')",
                             (box,))
                served, version = [], 0

                def message(mid, handle, *, sup=None, removed=None, status="complete"):
                    nonlocal version
                    version += 1
                    conn.execute(
                        "INSERT INTO messages (version_id, l1_handle, mailbox_id, message_id, "
                        "change_key, folder_id, record, digest, body_status, "
                        "attachments_status, recorded_at, superseded_at, removed_reason, "
                        "last_seen_at) VALUES (?, ?, ?, ?, 'c', 'f', '{}', 'd', 'none', ?, "
                        "'2026-11-01', ?, ?, '2026-11-01')",
                        (version, handle, box, mid, status, sup, removed))

                def attachment(handle, aid):
                    conn.execute("INSERT INTO attachments (message_handle, attachment_id, "
                                 "mailbox_id, metadata, content_status, recorded_at) VALUES "
                                 "(?, ?, ?, '{}', 'stored', '2026-11-01')", (handle, aid, box))
                for i in range(n):
                    for kind in ("gone", "dropped", "kept", "cut"):
                        mid = f"{kind}-{i}"
                        old, new = f"h-{mid}-1", f"h-{mid}-2"
                        message(mid, old, sup="2026-11-02")
                        attachment(old, "A")
                        if kind == "gone":
                            message(mid, old, sup="2026-11-02", removed="deleted")
                        else:
                            message(mid, new, status="truncated" if kind == "cut" else "complete")
                            if kind == "kept":
                                attachment(new, "A")
                        served.append(("graph_mail.attachments", json.dumps(
                            {"mailbox": box.lower(), "message_id": mid, "attachment_id": "A"})))
                        served.append(("graph_mail.messages",
                                       json.dumps({"mailbox": box.upper(), "id": mid})))
                served.append(("graph_mail.messages", json.dumps({"mailbox": box, "id": "nope"})))
                served.append(("portal_api.orders", json.dumps({"id": "x"})))
                conn.commit()
                records, counts = delta_reopen.stale_mail_records(conn, served)
                conn.close()
                self.assertEqual(records, {(box, f"{k}-{i}") for k in ("gone", "dropped")
                                           for i in range(n)})
                self.assertEqual((counts["gone"], counts["dropped"], counts["truncated_listing"],
                                  counts["absent"], counts["messages"], counts["served"]),
                                 (n, n, n, 1, 4 * n + 1, 8 * n + 1), counts)


class CandidateMarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = delta.State(Path(tmp.name) / "state.sqlite")
        self.addCleanup(self.state.close)

    def test_dense_decode_matches_json_loads_for_old_and_current_keys(self):
        rows = [(json.dumps(("Ω", 'a\x00b"\\☃💡')), None),
                (' ["legacy", "leading"]', "one"),
                ('["legacy", "trailing"]\n', "two"),
                ('"text"', "three"), ('42', "four"),
                (b'["bytes", "key"]', "five")]
        self.state.conn.executemany(
            "INSERT INTO changed(source,key,seen_at,mark) VALUES('portal_api',?,'t',?)", rows)
        expected = {delta._tuple(json.loads(raw)): mark for raw, mark in rows}
        self.assertEqual(self.state.marks("portal_api"), expected)

    def test_dense_decode_rejects_trailing_data(self):
        self.state.conn.execute(
            "INSERT INTO changed(source,key,seen_at) VALUES('portal_api',?,'t')",
            ('["r","k"] ["other","key"]',))
        with self.assertRaises(json.JSONDecodeError):
            self.state.restamp_marks("portal_api", [("r", "k")])

    def test_marks_match_history_across_batches_and_queue_states(self):
        keys = [("r", json.dumps({"key": i})) for i in range(1100)]
        keys.append(("r", "Ω'\\☃"))
        marks = {k: str(n) for n, k in enumerate(keys) if n}
        self.state.add("portal_api", keys, marks)
        self.state.add("graph_mail", keys, {k: "different" for k in keys})
        self.state.close_over({}, {"portal_api": keys[1:4]})
        self.state.hold({"portal_api": {keys[2]: {"digest"}}}, {})
        expected = self.state.marks("portal_api")
        wanted = keys[:-2] + [keys[-1], keys[0], ("r", "absent")]
        got = self.state.marks_for("portal_api", wanted)
        self.assertEqual(got, {k: expected[k] for k in wanted if k in expected})
        self.assertIsNone(got[keys[0]])
        self.assertEqual(got[keys[2]], marks[keys[2]])

    def test_restamp_plan_uses_source_cardinality_and_preserves_inputs(self):
        keys = [("r", str(i)) for i in range(7)]
        wanted = [keys[0], keys[1], ("r", "missing")]
        self.state.add("graph_mail", keys, {k: "other" for k in keys})
        self.state.add("portal_api", keys[:6], {keys[1]: "v1"})
        self.state.close_over({}, {"portal_api": keys[:2]})
        self.state.hold({"portal_api": {keys[1]: {"digest"}}}, {})
        with mock.patch.object(self.state, "marks", wraps=self.state.marks) as scan, \
                mock.patch.object(self.state, "marks_for", wraps=self.state.marks_for) as probe:
            dense = self.state.restamp_marks("portal_api", wanted)
            scan.assert_called_once_with("portal_api")
            probe.assert_not_called()
            self.state.add("portal_api", keys[6:])
            sparse = self.state.restamp_marks("portal_api", wanted)
            probe.assert_called_once_with("portal_api", wanted)
            self.assertEqual(scan.call_count, 1)
        expected = {keys[0]: None, keys[1]: "v1"}
        for held in (dense, sparse):
            self.assertEqual({k: held[k] for k in wanted if k in held}, expected)
        self.assertEqual(self.state.marks_for("portal_api", wanted), expected)

    def test_sparse_and_empty_marks_do_not_walk_history(self):
        keys = [("r", str(i)) for i in range(2000)]
        self.state.add("portal_api", keys)
        steps = []

        def count():
            steps.append(None)
            return 0

        self.state.conn.set_progress_handler(count, 1)
        try:
            self.assertEqual(self.state.marks_for("portal_api", []), {})
            self.assertEqual(self.state.restamp_marks("portal_api", []), {})
            self.assertFalse(steps)
            self.assertEqual(self.state.marks_for("portal_api", keys[:1]), {keys[0]: None})
            self.assertEqual(self.state.restamp_marks("portal_api", keys[:1]), {keys[0]: None})
            sparse = len(steps)
            steps.clear()
            self.state.marks("portal_api")
            self.assertLess(sparse, len(steps) // 10)
        finally:
            self.state.conn.set_progress_handler(None, 0)


class OutOfOrderCaptureTests(unittest.TestCase):
    """Mirror captures end out of id order: a capture's id is taken when it starts and its
    rows are written when it ends. A capture still running when a scan reads must never
    leave the rows of a later, shorter capture behind the cursor (12-14: a 3.5 h
    sage.ap_tcr capture wrote its rows after a 25 s sage.oe_invoice_detail one; that one's
    rows were never discovered and 18 invoices were served without lines)."""

    REL = "sage.oe_invoice_detail"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "mirror.sqlite"
        with closing(sqlite3.connect(self.path)) as c:
            c.executescript(
                "CREATE TABLE row_current (relation TEXT, key_json TEXT, capture_id INTEGER);"
                "CREATE TABLE capture (capture_id INTEGER PRIMARY KEY, reason TEXT);"
                "CREATE TABLE capture_state (capture_id INTEGER PRIMARY KEY, state TEXT);"
                "CREATE TABLE row_removal (relation TEXT, key_json TEXT, basis TEXT, "
                "since TEXT, until TEXT);")
        self.state = delta.State(Path(tmp.name) / "state.sqlite")
        self.addCleanup(self.state.close)
        self.base = mock.Mock(built_at="", freshness={})
        self.base.mark.return_value = None
        self.plan = mock.Mock()
        self.plan.relations.return_value = {self.REL, "sage.ap_tcr"}
        self.plan.by_relation = {}

    def write(self, capture: int, rows: int, relation: str = REL, *, start: bool = True,
              end: bool = True) -> None:
        """A capture starting (its id, in progress) and/or ending (its rows written)."""
        with closing(sqlite3.connect(self.path)) as c, c:
            if start:
                c.execute("INSERT INTO capture VALUES (?, 'r')", (capture,))
                c.execute("INSERT INTO capture_state VALUES (?, 'in_progress')", (capture,))
            if end:
                c.executemany("INSERT INTO row_current VALUES (?, ?, ?)",
                              [(relation, json.dumps({"k": f"{capture}-{i}"}), capture)
                               for i in range(rows)])
                c.execute("UPDATE capture_state SET state = 'complete' WHERE capture_id = ?",
                          (capture,))

    def scan(self) -> set[str]:
        delta.portal_changes(self.path, self.base, self.state, self.plan)
        return {json.loads(k)["k"] for rel, k in self.state.changed("portal_api")}

    def test_a_long_capture_ending_late_never_hides_a_shorter_later_one(self):
        self.write(1, 5)
        self.assertEqual(len(self.scan()), 5)
        self.write(2, 0, "sage.ap_tcr", end=False)   # starts, runs for hours
        self.write(3, 4)                              # starts and ends meanwhile
        self.assertEqual(len(self.scan()), 9)         # the scan sees 3 while 2 runs
        self.write(4, 2)                              # a later short one ends
        self.write(2, 40, "sage.ap_tcr", start=False)  # then the long one's rows land
        self.write(5, 3)
        found = self.scan()
        self.assertEqual(found, {f"{c}-{i}" for c, n in ((1, 5), (2, 40), (3, 4), (4, 2),
                                                          (5, 3)) for i in range(n)})
        # nothing in progress: the cursor is the newest capture read
        self.assertEqual(self.state.get("portal_capture"), 5)

    def test_the_cursor_waits_below_a_capture_in_progress(self):
        self.write(1, 2)
        self.write(2, 0, "sage.ap_tcr", end=False)
        self.write(3, 2)
        self.scan()
        self.assertEqual(self.state.get("portal_capture"), 1)
        # an older mirror keeps no capture state: its captures are written whole
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("DROP TABLE capture_state")
        self.scan()
        self.assertEqual(self.state.get("portal_capture"), 3)


class LayerMarksTests(unittest.TestCase):
    """A layer's capture marks come from the mirror's ``relation_state``, read by the
    projection minutes after the scan. A capture that ended between the two was claimed as
    served with none of its rows discovered, and the next scan skipped them as at or below
    the mark (12-17 23:39 UTC: capture 292055, 159 Sage invoice lines of 44 invoices,
    never served: invoice_lines_reconcile). The layer's marks stop at the scanned cursor."""

    REL = OutOfOrderCaptureTests.REL
    setUp, write, scan = (OutOfOrderCaptureTests.setUp, OutOfOrderCaptureTests.write,
                          OutOfOrderCaptureTests.scan)

    def marks(self, held: dict) -> None:
        self.base.mark.side_effect = lambda source, rel: held.get(rel)

    def test_a_capture_ending_after_the_scan_is_found_by_the_next_one(self):
        self.write(1, 3)
        self.scan()
        self.write(2, 4)                    # ends after the scan, before the projection
        claimed = {"portal_api": {self.REL: {"last_capture_id": 2, "last_refresh_at": "t"},
                                  "sage.ap_tcr": {"last_capture_id": 1}}}
        capped = delta.cap_marks(claimed, {"portal_api": self.state.get("portal_capture")})
        self.assertEqual(capped["portal_api"][self.REL], {"last_capture_id": 1,
                                                          "last_refresh_at": "t"})
        self.assertEqual(capped["portal_api"]["sage.ap_tcr"], {"last_capture_id": 1})
        self.assertEqual(claimed["portal_api"][self.REL]["last_capture_id"], 2)  # not changed
        self.marks({r: e["last_capture_id"] for r, e in capped["portal_api"].items()})
        self.assertEqual(self.scan(), {f"{c}-{i}" for c, n in ((1, 3), (2, 4)) for i in range(n)})
        # the same scan over the uncapped claim loses capture 2: the defect reproduced
        fresh = delta.State(Path(self.path).parent / "state2.sqlite")
        self.addCleanup(fresh.close)
        fresh.put("portal_capture", 1)
        self.marks({self.REL: 2})
        delta.portal_changes(self.path, self.base, fresh, self.plan)
        self.assertEqual({json.loads(k)["k"] for _, k in fresh.changed("portal_api")}, set())

    def test_no_cursor_or_another_family_caps_nothing(self):
        claimed = {"portal_api": {self.REL: {"last_capture_id": 9}},
                   "bc": {"x": {"last_capture_id": 9}}}
        for through in (None, {}, {"portal_api": None}, {"portal_api": "7"},
                        {"portal_api": True}):
            self.assertEqual(delta.cap_marks(claimed, through), claimed)
        self.assertEqual(delta.cap_marks(claimed, {"portal_api": 7})["bc"],
                         {"x": {"last_capture_id": 9}})

    def test_the_layer_written_claims_no_capture_past_the_cursor(self):
        store = Path(self.path).parent / "layer.sqlite"
        with closing(sqlite3.connect(store)) as c, c:
            c.executescript("CREATE TABLE object_versions (object_id TEXT, l1_handle TEXT);"
                            "CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT);")
            c.execute("INSERT INTO store_meta VALUES ('source_freshness', ?)", (json.dumps(
                {"portal_api": {self.REL: {"last_capture_id": 292055}}}),))
            c.execute("INSERT INTO store_meta VALUES ('delta_families', '[\"portal_api\"]')")
        served = sqlite3.connect(":memory:")
        self.addCleanup(served.close)
        served.row_factory = sqlite3.Row
        served.execute("CREATE TABLE store_meta (key TEXT, value TEXT)")
        served.execute("INSERT INTO store_meta VALUES ('source_freshness', ?)", (json.dumps(
            {"portal_api": {self.REL: {"last_capture_id": 291000}}}),))
        self.base.conn = served
        delta.finish_store(store, self.base, {}, None, through={"portal_api": 291999})
        with closing(sqlite3.connect(store)) as c:
            meta = dict(c.execute("SELECT key, value FROM store_meta"))
        self.assertEqual(json.loads(meta["source_freshness"])["portal_api"][self.REL]
                         ["last_capture_id"], 291999)


class HeldQueueTests(unittest.TestCase):
    """The held queue (``State.hold``/``take``): N held records come back a batch at a
    time, the longest queued first, none lost or taken twice, the open ones never more
    than the batch; a change reopens a queued record at once."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = delta.State(Path(tmp.name) / "state.sqlite")
        self.addCleanup(self.state.close)

    def test_n_held_records_drain_in_batches_with_none_lost_or_doubled(self):
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.state.reset("d")
                tuples = [("inbox", f"m{i:03d}") for i in range(n)]
                self.state.add("graph_mail", tuples, {k: "v1" for k in tuples})
                self.state.close_over({}, {"graph_mail": tuples})
                self.state.hold({"graph_mail": {k: {f"f{i}"} for i, k in enumerate(tuples)}},
                                {"graph_mail": tuples})
                self.assertEqual(self.state.open_count(), 0)
                self.assertEqual(self.state.pending_files({}, {}), n)
                seen, cycles, batch = [], 0, 4
                while self.state.queued():
                    report: dict = {}
                    taken = delta.take_held(self.state, {"PLX_DELTA_HELD_BATCH": str(batch)},
                                            report)
                    got = taken.get("graph_mail", [])
                    self.assertLessEqual(self.state.open_count(), batch)
                    self.assertEqual(len(got), min(batch, n - len(seen)))
                    seen.extend(got)
                    self.state.close_over({}, {"graph_mail": got})
                    self.state.hold({}, {"graph_mail": got})   # files read: none held
                    cycles += 1
                self.assertEqual(sorted(seen), sorted(tuples))          # none lost
                self.assertEqual(len(seen), len(set(seen)))              # none twice
                self.assertEqual(cycles, -(-n // batch))
                self.assertEqual(self.state.pending_files({}, {}), 0)
                self.assertEqual(self.state.changed("graph_mail", done_only=True),
                                 sorted(tuples, key=delta._order))

    def test_an_open_backlog_past_the_cycle_cap_drains_oldest_first_none_lost(self):
        # 11-13: a 213,931-record catch-up was one cycle. Over a Postgres base a cycle
        # follows at most the cap, the records open longest first, across sources; a
        # change arriving meanwhile waits behind the backlog; none lost or followed twice.
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.state.reset("d")
                mail = [("inbox", f"m{i:03d}") for i in range(n)]
                portal = [("r", f"p{i:03d}") for i in range(n)]
                self.state.add("graph_mail", mail)
                self.state.add("portal_api", portal)
                seen: list = []
                cycles = 0
                late = ("r", "zz-late")
                while self.state.open_count():
                    fresh = {s: self.state.changed(s, open_only=True) for s in delta.SOURCES}
                    report: dict = {}
                    part = delta.cap_followed(self.state, fresh,
                                              {"PLX_DELTA_MAX_FOLLOWED": "7"}, report)
                    got = [(s, k) for s, keys in part.items() for k in keys]
                    total = sum(map(len, fresh.values()))
                    self.assertEqual(len(got), min(7, total))
                    self.assertEqual(sum(report.get("deferred", {}).values()),
                                     total - len(got))
                    if cycles == 0 and late not in seen:
                        time.sleep(0.002)
                        self.state.add("portal_api", [late])   # arrives during the drain
                    seen.extend(got)
                    self.state.close_over({}, part)
                    cycles += 1
                expected = [("graph_mail", k) for k in mail] + [("portal_api", k)
                                                                for k in portal]
                self.assertEqual(sorted(seen), sorted(expected + [("portal_api", late)]))
                self.assertEqual(len(seen), len(set(seen)))
                self.assertEqual(seen[-1], ("portal_api", late))   # newest last
                first = min(7, 2 * n)   # the late change came after the first cut
                self.assertEqual(cycles, 1 + -(-(2 * n + 1 - first) // 7))

    def test_a_record_held_again_goes_to_the_back_and_a_change_reopens_it(self):
        keys = [("inbox", "a"), ("inbox", "b"), ("inbox", "c")]
        self.state.add("graph_mail", keys, {k: "v1" for k in keys})
        self.state.close_over({}, {"graph_mail": keys})
        self.state.hold({"graph_mail": {k: {"f-" + k[1]} for k in keys}},
                        {"graph_mail": keys})
        time.sleep(0.002)
        first = self.state.take(1)["graph_mail"]
        self.assertEqual(first, [("inbox", "a")])
        self.state.close_over({}, {"graph_mail": first})
        self.state.hold({"graph_mail": {first[0]: {"f-a"}}}, {"graph_mail": first})
        self.assertEqual(self.state.queued()["graph_mail"][-1], ("inbox", "a"))
        # the same version found again leaves it queued; a new version reopens it
        self.state.add("graph_mail", [("inbox", "b")], {("inbox", "b"): "v1"})
        self.assertNotIn(("inbox", "b"), self.state.changed("graph_mail", open_only=True))
        self.state.add("graph_mail", [("inbox", "b")], {("inbox", "b"): "v2"})
        self.assertIn(("inbox", "b"), self.state.changed("graph_mail", open_only=True))
        self.assertNotIn(("inbox", "b"), self.state.queued()["graph_mail"])
        # a record changed again while its cycle ran is not queued: it stays open
        self.state.hold({"graph_mail": {("inbox", "b"): {"f-b"}}}, {"graph_mail": []})
        self.assertIn(("inbox", "b"), self.state.changed("graph_mail", open_only=True))

    def test_the_batch_grows_when_every_file_was_read_and_shrinks_when_most_were_not(self):
        report: dict = {}
        taken = {"graph_mail": [("inbox", str(i)) for i in range(10)]}
        delta.adapt_held_batch(self.state, {}, taken, {}, report)
        self.assertEqual(self.state.get("held_batch"), 2 * delta.HELD_BATCH)
        held = {"graph_mail": {("inbox", str(i)): {"f"} for i in range(8)}}
        delta.adapt_held_batch(self.state, {}, taken, held, report)
        self.assertEqual(self.state.get("held_batch"), delta.HELD_BATCH)
        for _ in range(20):
            delta.adapt_held_batch(self.state, {}, taken, held, report)
        self.assertEqual(self.state.get("held_batch"), delta.HELD_BATCH_MIN)
        # a fixed batch (or one that is no number: adaptive) is honoured
        self.assertEqual(delta.held_batch(self.state, {"PLX_DELTA_HELD_BATCH": "7"}), (7, True))
        self.assertEqual(delta.held_batch(self.state, {"PLX_DELTA_HELD_BATCH": "x"}),
                         (delta.HELD_BATCH_MIN, False))


class StateUpgradeTests(unittest.TestCase):

    def test_a_state_holding_bc_paths_alone_reads_every_record_as_kind_and_path(self):
        """A state written when a BC record was its path alone, beside records written
        since as (kind, path): one key shape per source after opening, so every closure
        sorts and binds (live, 2026-11-06: "'<' not supported between instances of
        'tuple' and 'str'" and "Incorrect number of bindings supplied")."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            old = delta.State(path)
            old.conn.execute("DELETE FROM meta WHERE name = 'state_format'")
            bc = "production/ca41/salesOrders/4319"
            for table, rows in (
                    ("changed", [("bc", json.dumps(bc), "t", 1),
                                 ("bc", json.dumps(["bc", "production/ca41/items/1"]), "t", 0)]),
                    ("context", [("bc", json.dumps(bc)), ("bc", json.dumps(["bc", bc]))]),
                    ("owned", [("SalesOrder:bc.sales_orders:x", "bc", json.dumps(bc))])):
                marks = ", ".join("?" * len(rows[0]))
                columns = ("(source, key, seen_at, closed)" if table == "changed" else "")
                old.conn.executemany(f"INSERT INTO {table} {columns} VALUES ({marks})", rows)
            old.conn.close()
            state = delta.State(path)
            records = state.context("bc") | set(state.changed("bc"))
            self.assertEqual(sorted(records), [("bc", "production/ca41/items/1"),
                                               ("bc", bc)])
            self.assertEqual(state.changed("bc", open_only=True),
                             [("bc", "production/ca41/items/1")])
            self.assertEqual(state.owned_records(["SalesOrder:bc.sales_orders:x"]),
                             {"SalesOrder:bc.sales_orders:x": ("bc", ("bc", bc))})


    def test_a_state_without_input_marks_reopens_each_record_once_then_holds_it(self):
        """A state written before input marks: opened, it gains them; a record found again
        under the mark it was last taken at stays closed, a new mark reopens it."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            with sqlite3.connect(path) as conn:
                conn.execute("CREATE TABLE changed (source TEXT NOT NULL, key TEXT NOT NULL, "
                             "seen_at TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0, "
                             "PRIMARY KEY (source, key))")
                conn.execute("INSERT INTO changed VALUES ('teams', ?, 't', 1)",
                             (json.dumps(["teams_chat", "c/1"]),))
            conn.close()
            state = delta.State(path)
            self.addCleanup(state.conn.close)
            key = ("teams_chat", "c/1")
            self.assertEqual(state.add("teams", [key], {key: "m1"}), 1)   # unmarked: once
            state.close_over({}, {"teams": [key]})
            self.assertEqual(state.add("teams", [key], {key: "m1"}), 0)
            self.assertEqual(state.changed("teams", open_only=True), [])
            self.assertEqual(state.add("teams", [key], {key: "m2"}), 1)
            self.assertEqual(state.changed("teams", open_only=True), [key])
            state.close_over({}, {"teams": [key]})
            self.assertEqual(state.add("teams", [key]), 1)   # no mark: always reopened


class HandleTests(unittest.TestCase):

    def test_each_family_reads_a_record_from_its_handle_and_back(self):
        handles = [
            "api://public.app_purchase_order/%7B%22id%22%3A%22po-a%22%7D@5a1c29f59e06162d-18",
            "graph-mail://0211d86b-8ede/AAkALgAA-EWg0A@CQAAABYAAAA7#attachment=AAk&sha256=47",
            "bc://production/ca41a27f/salesOrders/4319a7ac@ae9590e2cdcedba5-3620",
            "teams-chat://19%3Ameeting_MDY%40thread.v2/1766155101264@c7f46f0e7f4f3f3b-412",
            "mc://live/tasks/TASK-4725@7e3f6f53ea5c2690-68827",
            "planner-task://1zvuhHH6/egEOewGr@43884bf09f09ba3c-9511",
            "sharepoint://b%21ArixYskX/01QVQSKBX7@%22%7BA4EB%7D%2C82%22",
            "sharepoint-list://petrasoap.sharepoint.com%2C6b19/50792b7b/100@f5df870b6562679a-1"]
        for handle in handles:
            with self.subTest(handle.split("://")[0]):
                source, key = delta.record_of_handle(handle)
                self.assertTrue(handle.startswith(delta.handle_prefix(source, key)))
        self.assertEqual(delta.record_of_handle(handles[6])[1], ("item", "b!ArixYskX",
                                                                 "01QVQSKBX7"))

    def test_a_person_citation_is_no_mail_record(self):
        # the closure met graph-mail://people/person/<key> (sender parties) and took
        # "people" for a mailbox the exclusion guard cannot decide: the whole cycle failed
        from ontology import delta
        from ontology.people_directory import person_handle
        for handle in (person_handle(None, "a" * 64) + "@ck",
                       "graph-mail://people/person/" + "b" * 64,
                       "graph-mail://0211d86b-8ede-4c1f-9a5e-0d1f2a3b4c5d/person/"
                       "0211d86b-8ede-4c1f-9a5e-0d1f2a3b4c5d@ck"):
            with self.subTest(handle=handle[:40]):
                self.assertIsNone(delta.record_of_handle(handle))
        self.assertEqual(delta.record_of_handle("graph-mail://0211d86b/AAkALgAA@CQ"),
                         ("graph_mail", ("0211d86b", "AAkALgAA")))


if __name__ == "__main__":
    unittest.main()


class WherePathsTest(__import__("unittest").TestCase):
    def test_a_bindings_filter_columns_are_read_paths(self):
        from ontology import delta
        where = [{"path": "categorymo", "op": "eq", "value": "AO"},
                 {"any": [{"path": "status", "op": "eq", "value": "x"}]}]
        self.assertEqual(set(delta._where_paths(where)), {"categorymo", "status"})

    def test_the_live_schema_reads_production_category_for_its_bindings(self):
        from ontology import delta
        from ontology.schema import load_schema
        schema = load_schema()
        hits = [(tid, b) for tid, t in schema.object_types.items()
                for b in (t.get("bindings") or ())
                if any(p == "categorymo" for p in delta._where_paths(b.get("where")))]
        if not hits:
            self.skipTest("no binding filters on categorymo in this schema")
        for _tid, b in hits:
            self.assertIn("categorymo", set(delta._where_paths(b.get("where"))))


class CycleTempTests(unittest.TestCase):
    def test_a_cycle_without_a_temp_place_spills_beside_its_delta_not_to_the_root_disk(self):
        """11-11: a cycle on a unit without TMPDIR sorted to /tmp on the small root disk and
        failed "database or disk is full": its temp files go beside the delta then; a
        place the unit names is kept."""
        import tempfile as tf
        with tf.TemporaryDirectory() as tmp:
            env = {}
            got = delta._temp_beside(Path(tmp), env)
            self.assertEqual(got, Path(tmp) / "tmp")
            self.assertEqual((env["SQLITE_TMPDIR"], env["TMPDIR"]), (str(got), str(got)))
            self.assertTrue(got.is_dir())
            named = {"SQLITE_TMPDIR": "/data/x", "TMPDIR": "/data/x"}
            self.assertEqual(delta._temp_beside(Path(tmp), named), Path("/data/x"))
            self.assertEqual(named, {"SQLITE_TMPDIR": "/data/x", "TMPDIR": "/data/x"})


class DeltaCaptureStoreAbsenceTests(DeltaCase):
    """A capture-store record a complete run no longer finds (DELTA-001: the absence is a
    mark on its version, no new version, no removal row) is projected again as missing,
    as a full build of the same captures holds it; one marked after the generation read
    the store but before its build time is found too (DELTA-002)."""

    def setUp(self):
        super().setUp()
        from integrations import mc_sources
        from integrations.tests import test_mc_sources as tms
        self.tms, self.mc = tms, tms.FakeMc()
        self.mc_path = mc_sources.store_path(self.state)
        self.mc_path.parent.mkdir(parents=True)
        self.at = T1

    def mc_clock(self):
        self.at += timedelta(microseconds=1)
        return self.at

    def capture(self, at):
        from integrations.capture_store import CaptureStore
        from integrations.mc_sources import CaptureSpec, McSourcesCapture
        super().capture(at)
        self.at = at
        with CaptureStore(self.mc_path, self.tms.audience(), clock=self.mc_clock) as store:
            McSourcesCapture(store, self.tms.mc_client(self.mc)).capture(
                CaptureSpec("ops", ()))

    def full(self, name):
        from ontology.project import capture_source
        with MirrorCaptures(self.mirror_path) as captures, \
                capture_source("mission_control", self.mc_path) as mc:
            build_store(self.root / name, self.schema,
                        {"portal_api": captures, "mission_control": mc},
                        normalizer=normalizer, clock=lambda: T2,
                        post_project=build_steps.post_project(
                            self.state, "plx", scratch=self.root / "steps"))
        return self.root / name

    def task(self, store, task_id):
        with sqlite3.connect(store) as conn:
            return conn.execute(
                "SELECT object_id, missing_from_source_since FROM objects WHERE object_type "
                "= 'MCTask' AND json_extract(native_key, '$.id') = ?", (task_id,)).fetchone()

    def test_a_record_gone_from_the_source_is_projected_missing_by_the_next_layer(self):
        from ontology.schema import load_schema
        self.schema = load_schema()
        self.capture(T1)
        base = self.full("gen1.sqlite")          # built at T2, read the store at T1
        oid, missing = self.task(base, "TASK-3")
        self.assertIsNone(missing)
        # gone after the generation read the store, before its build time (DELTA-002)
        del self.mc.tasks["TASK-3"]
        self.capture(T2 - timedelta(minutes=30))
        first = self.cycle(base)
        self.assertIn(oid, self.owned(first["store"]), first)
        full = self.full("gen2.sqlite")
        self.assertIsNotNone(self.task(full, "TASK-3")[1])
        self.assertEqual(self.task(first["store"], "TASK-3"), self.task(full, "TASK-3"))
        self.assertEqual(delta.compare(Path(first["store"]), full, [oid])["differ"], 0)
        # nothing new: the same absence opens nothing again
        self.assertEqual(self.cycle(base)["layer"], "none: nothing new")
        # gone after the build time (DELTA-001): the next layer serves it missing
        oid2 = self.task(base, "TASK-1")[0]
        del self.mc.tasks["TASK-1"]
        self.capture(T2 + timedelta(hours=2))
        second = self.cycle(base)
        self.assertEqual(second["layer"], "added", second)
        self.assertIn(oid2, self.owned(second["store"]))
        newer = self.full("gen3.sqlite")
        self.assertIsNotNone(self.task(newer, "TASK-1")[1])
        self.assertEqual(self.task(second["store"], "TASK-1"), self.task(newer, "TASK-1"))
        self.assertEqual(delta.compare(Path(second["store"]), newer, [oid2])["differ"], 0)



class LayerReleaseTests(unittest.TestCase):
    """Over a Postgres base a big (or old) layer Postgres applied leaves the pointer before
    ``PG_KEPT_LAYERS`` newer ones exist, once every reader following the layers by name
    has taken it in; an unreadable reader state holds it, and a file a process still holds
    open is not removed (11-12: the 37.9 GB catch-up layer was kept for 47 cycles)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.dir = self.state / "projection" / "delta"
        self.dir.mkdir(parents=True)
        self.now = time.time()
        # newest first, as the pointer lists them: one small and one big layer, applied
        self.small = self.layer("delta-20261112T050000000000.sqlite", 10)
        self.big = self.layer("delta-20261111T234712486965.sqlite", 5000)
        self.unapplied = self.layer("delta-20261111T200000000000.sqlite", 5000)
        self.pg = sqlite3.connect(":memory:")
        self.addCleanup(self.pg.close)
        self.pg.execute("CREATE TABLE load_state (name TEXT)")
        self.pg.executemany("INSERT INTO load_state VALUES (?)",
                            [("delta:" + p.name,) for p in (self.small, self.big)])
        self.env = {"PLX_DELTA_RELEASE_BYTES": "1000"}

    def layer(self, name, size):
        path = self.dir / name
        path.write_bytes(b"x" * size)
        return path

    def kept(self, env=None, keep=47):
        out = {}
        layers = [{"store": str(p)} for p in (self.small, self.big, self.unapplied)]
        rule = delta._release_rule(self.state, self.env if env is None else env, out)
        left = delta._not_in_postgres(layers, self.pg, keep=keep, release=rule)
        return [Path(item["store"]).name for item in left], out

    def search(self, layers, partial=None, hours_ago=0.1, raw=None):
        path = self.state / "search" / "follow.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                              time.gmtime(self.now - hours_ago * 3600))
        body = {"digest": "sha256:a", "layers": [str(p) for p in layers], "updated_at": stamp}
        if partial is not None:
            body["partial"] = {"layer": str(partial), "done": 1}
        path.write_text(raw if raw is not None else json.dumps(body))

    def proactive(self, layers, hours_ago=0.1, reader="postgres"):
        from operating import proactive_engine, proactive_incremental as pi
        inbox = proactive_engine.inbox_path(delta.served_store(self.state))
        inbox.write_text("")
        with __import__("contextlib").closing(pi._open(pi.changes_path(inbox))) as ch:
            ch.execute("DELETE FROM layers")
            ch.execute("DELETE FROM passes")
            pi._set_meta(ch, "reader", reader)
            ch.executemany("INSERT INTO layers VALUES (?, ?, ?)",
                           [(str(p), "sha256:a", "t") for p in layers])
            ch.execute("INSERT INTO passes (at, summary) VALUES (?, '{}')", (time.strftime(
                "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(self.now - hours_ago * 3600)),))

    def watcher(self, layers, switch="on", hours_ago=0.1):
        from operating import ai_watcher
        ai_watcher.set_switch(self.state, switch)
        with __import__("contextlib").closing(
                ai_watcher.open_store(ai_watcher.watch_dir(self.state))) as ws:
            ws.executemany("INSERT OR REPLACE INTO layers VALUES (?, ?, ?)",
                           [(str(p), "sha256:a", "t") for p in layers])
            ws.execute("INSERT INTO runs (run_at, status, model_run, summary) VALUES "
                       "(?, 'ok', 0, '{}')", (time.strftime(
                           "%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now - hours_ago * 3600)),))

    def every_reader_took(self, layers):
        self.search(layers)
        self.proactive(layers)
        self.watcher(layers)

    def test_the_readers_state_is_read_where_each_reader_keeps_it(self):
        from operating import ai_watcher, proactive_engine, proactive_incremental as pi
        from operating.embed import follow
        store = delta.served_store(self.state)
        self.assertEqual(pi.changes_path(proactive_engine.inbox_path(store)),
                         store.with_name(store.name + delta.PROACTIVE_CHANGES_SUFFIX))
        self.assertEqual(Path(*delta.SEARCH_CURSOR), follow.CURSOR_NAME)
        self.assertEqual(ai_watcher.watch_dir(self.state), self.state / delta.WATCHER_DIR)

    def test_a_big_applied_layer_every_reader_took_in_leaves_the_pointer(self):
        self.every_reader_took([self.small, self.big, self.unapplied])
        names, out = self.kept()
        # the small applied one stays (count rule), the unapplied big one stays (Postgres
        # does not hold it yet)
        self.assertEqual(names, [self.small.name, self.unapplied.name])
        self.assertEqual(out, {"layers": [self.big.name]})

    def test_a_reader_that_has_not_taken_it_in_holds_it(self):
        self.every_reader_took([self.small, self.big])
        # stopped inside the big layer (named in its list too: the slice not done holds)
        self.search([self.small, self.big], partial=self.big)
        names, out = self.kept()
        self.assertIn(self.big.name, names)
        self.assertEqual(out, {"held": {self.big.name: ["search_follow"]}})
        self.search([self.small, self.big])
        self.proactive([self.small])
        self.assertEqual(self.kept()[1], {"held": {self.big.name: ["proactive_incremental"]}})
        self.proactive([self.small, self.big])
        self.watcher([])   # its runs and layers kept; this one never saw the big layer
        with sqlite3.connect(self.state / "ai-watcher" / "watcher.sqlite") as ws:
            ws.execute("DELETE FROM layers WHERE store = ?", (str(self.big),))
        self.assertEqual(self.kept()[1], {"held": {self.big.name: ["ai_watcher"]}})
        # once ai_watcher follows the Postgres change feed, it no longer holds .sqlite layers
        with sqlite3.connect(self.state / "ai-watcher" / "watcher.sqlite") as ws:
            ws.execute("INSERT OR REPLACE INTO layers VALUES (?, ?, ?)",
                       ("feed:100-200", "sha256:a", "2026-11-30T21:00:00Z"))
        self.assertEqual(self.kept()[1], {"layers": [self.big.name]})

    def test_a_stopped_or_switched_off_reader_holds_nothing(self):
        self.every_reader_took([self.small])
        self.search([self.small, self.big])
        self.proactive([self.small], hours_ago=delta.READER_IDLE_HOURS + 1)   # stopped
        self.watcher([], switch="off")
        names, out = self.kept()
        self.assertNotIn(self.big.name, names)
        self.assertEqual(out, {"layers": [self.big.name]})
        # the incremental pass reading the generation alone takes no layer in
        self.proactive([self.small], reader="generation_only")
        self.assertNotIn(self.big.name, self.kept()[0])

    def test_unreadable_or_missing_reader_state_holds_the_layer(self):
        self.every_reader_took([self.small, self.big])
        for raw in ("{not json", "[]", json.dumps({"layers": "x"})):
            self.search([], raw=raw)
            names, out = self.kept()
            self.assertIn(self.big.name, names, raw)
            self.assertEqual(out["held"][self.big.name], ["search_follow"], raw)
        (self.state / "search" / "follow.json").unlink()   # no cursor: search holds all
        self.assertIn(self.big.name, self.kept()[0])
        self.search([self.small, self.big])
        changes = delta.served_store(self.state).with_name(
            "ontology.sqlite" + delta.PROACTIVE_CHANGES_SUFFIX)
        changes.write_bytes(b"not a database at all, longer than a header" * 4)
        for side in ("-wal", "-shm"):
            Path(str(changes) + side).unlink(missing_ok=True)
        self.assertEqual(self.kept()[1]["held"][self.big.name], ["proactive_incremental"])
        changes.unlink()   # an inbox, no change file yet: its first pass takes all in
        self.assertEqual(self.kept()[1]["held"][self.big.name], ["proactive_incremental"])
        self.proactive([self.small, self.big])
        (self.state / "ai-watcher" / "watcher.sqlite").unlink()   # on, not run yet
        for side in ("-wal", "-shm"):
            (self.state / "ai-watcher" / f"watcher.sqlite{side}").unlink(missing_ok=True)
        self.assertEqual(self.kept()[1]["held"][self.big.name], ["ai_watcher"])
        self.watcher([self.small, self.big])
        self.assertNotIn(self.big.name, self.kept()[0])
        broken = (("search_follow", mock.Mock(side_effect=RuntimeError("x"))),
                  *delta.LAYER_READERS[1:])
        with mock.patch.object(delta, "LAYER_READERS", broken):   # a reader failing
            self.assertEqual(self.kept()[1]["held"][self.big.name], ["search_follow"])

    def test_release_off_or_not_a_number_keeps_layers_by_count(self):
        self.every_reader_took([self.small, self.big, self.unapplied])
        for env in ({"PLX_DELTA_RELEASE_BYTES": "0", "PLX_DELTA_RELEASE_DAYS": "0"},
                    {"PLX_DELTA_RELEASE_BYTES": "big", "PLX_DELTA_RELEASE_DAYS": "nan"}):
            names, out = self.kept(env)
            self.assertEqual(names, [self.small.name, self.big.name, self.unapplied.name])
            self.assertEqual(out, {})
        # past the count every applied layer goes, held or not (as before)
        self.search([])
        self.assertEqual(self.kept(keep=0)[0], [self.unapplied.name])

    def test_layers_past_the_byte_budget_go_even_while_a_reader_holds_them(self):
        """GA-F5: an incremental proactive pass that stopped running held every applied
        layer (23 GB); past ``PLX_DELTA_KEEP_BYTES`` the oldest applied layers go anyway
        and the report names who held them. The newest and any layer Postgres has not
        applied always stay; 0 turns the bound off."""
        self.search([self.small, self.big, self.unapplied])
        env = {"PLX_DELTA_RELEASE_BYTES": "0", "PLX_DELTA_RELEASE_DAYS": "0",
               "PLX_DELTA_KEEP_BYTES": "100"}
        # a reader running now keeps the layer it has not taken in, budget or not
        self.proactive([self.small], hours_ago=0.1)
        names, out = self.kept(env)
        self.assertEqual(names, [self.small.name, self.big.name, self.unapplied.name])
        self.assertEqual(out, {"over_budget_held": {self.big.name: ["proactive_incremental"]}})
        # stalled (its last run 6 h ago, past PLX_DELTA_STALE_READER_HOURS 4): it goes
        self.proactive([self.small], hours_ago=6)
        names, out = self.kept(env)
        self.assertEqual(names, [self.small.name, self.unapplied.name])
        stalled = {self.big.name: ["proactive_incremental"]}
        self.assertEqual(out, {"over_budget": [self.big.name], "over_budget_stalled": stalled})
        names, out = self.kept({**env, "PLX_DELTA_KEEP_BYTES": "0"})
        self.assertEqual(names, [self.small.name, self.big.name, self.unapplied.name])
        self.assertEqual(out, {})
        # within the budget: kept by count, as before
        names, _ = self.kept({**env, "PLX_DELTA_KEEP_BYTES": str(10 ** 6)})
        self.assertEqual(names, [self.small.name, self.big.name, self.unapplied.name])

    def test_the_hourly_fold_over_postgres_lets_go_of_what_a_cycle_would(self):
        """GA-F5: the fold had nothing to fold over Postgres and returned, so layers left
        only when a cycle published. It now applies the same rules to the published
        layers: the pointer keeps its newest layer and everything else it says, marked
        partial, and the dropped files are pruned."""
        from types import SimpleNamespace
        state = delta.State(self.dir / "state.sqlite")
        self.addCleanup(state.conn.close)
        layers = [{"store": str(p), "owned": 1} for p in (self.small, self.big, self.unapplied)]
        state.put("layers", layers)
        pointer = {"base_digest": "sha256:a", "layers": layers, "store": layers[0]["store"],
                   "owned": 1, "built_at": "2026-11-13T00:00:00Z", "changed": {"bc": 3}}
        (self.dir / delta.POINTER).write_text(json.dumps(pointer))
        base = SimpleNamespace(conn=self.pg, digest="sha256:a", postgres=True)
        self.search([self.small, self.big, self.unapplied])   # the follower took all in
        old = self.now - 3600
        os.utime(self.big, (old, old))
        report = {}
        released = delta.release_applied(self.state, self.dir, state, base,
                                         {"PLX_DELTA_KEEP_BYTES": "100"}, report)
        self.assertEqual(released.get("dropped"), [self.big.name], released)
        body = json.loads((self.dir / delta.POINTER).read_text())
        self.assertEqual([Path(item["store"]).name for item in body["layers"]],
                         [self.small.name, self.unapplied.name])
        self.assertTrue(body["partial"])
        self.assertEqual((body["built_at"], body["changed"]),
                         ("2026-11-13T00:00:00Z", {"bc": 3}))
        self.assertEqual([Path(i["store"]).name for i in state.get("layers")],
                         [self.small.name, self.unapplied.name])
        self.assertFalse(self.big.exists())
        # nothing more to let go: nothing written
        again = delta.release_applied(self.state, self.dir, state, base,
                                      {"PLX_DELTA_KEEP_BYTES": "100"}, {})
        self.assertEqual(again.get("dropped"), None)

    def test_prune_leaves_the_store_of_a_cycle_still_running(self):
        """A store whose cycle's work directory is still there is not pruned (an hourly
        fold may prune while a cycle has written but not yet published its layer)."""
        old = self.now - 3600
        os.utime(self.unapplied, (old, old))
        stamp = self.unapplied.name[len("delta-"):-len(".sqlite")]
        (self.dir / f"work-{stamp}").mkdir()
        delta.prune(self.dir, keep={self.small.resolve()}, grace=0)
        self.assertTrue(self.unapplied.exists())

    def test_an_old_small_layer_leaves_by_age(self):
        self.every_reader_took([self.small, self.big])
        old = self.now - (delta.RELEASE_DAYS + 0.5) * 86400
        os.utime(self.small, (old, old))
        names, out = self.kept({"PLX_DELTA_RELEASE_BYTES": "0"})
        self.assertEqual(names, [self.big.name, self.unapplied.name])
        self.assertEqual(out, {"layers": [self.small.name]})

    def test_prune_leaves_a_layer_a_process_holds_open_to_the_next_prune(self):
        old = self.now - 3600
        for path in (self.small, self.big, self.unapplied):
            os.utime(path, (old, old))
        if delta.open_files() is None:
            self.skipTest("no /proc: prune removes by age alone")
        with open(self.big, "rb"):
            out = delta.prune(self.dir, keep={self.small.resolve()})
            self.assertTrue(self.big.exists())
        self.assertEqual(out["held_open"], [self.big.name])
        self.assertEqual(out["removed"], [self.unapplied.name])
        again = delta.prune(self.dir, keep={self.small.resolve()})
        self.assertEqual((again["removed"], again["held_open"]), ([self.big.name], []))
        self.assertTrue(self.small.exists())


class EtlCopyDeltaTests(DeltaCase):
    """CC-NY-2: the ETL re-inserts a sales order line under a fresh id and the old id
    leaves the source. A delta cycle over both changes drops the old copy (the projector
    keeps the present one) and owns its object with no rows, so the served object goes,
    as a full build of the same captures has none."""

    LINE_COLUMNS = ["id", "sales_order_id", "description", "quantity", "unit_price",
                    "total_price", "created_at", "updated_at"]

    def setUp(self):
        from ontology.tests import test_projection as tp
        patched = mock.patch.dict(tp.CATALOG, {
            "public.app_sales_order": ["id", "order_number", "created_at"],
            "public.app_sales_order_line": self.LINE_COLUMNS})
        patched.start()
        self.addCleanup(patched.stop)
        super().setUp()
        from ontology.schema import load_schema
        self.schema = load_schema()   # the served schema: its SalesOrderLine binding
        self.fake.tables["public.app_sales_order"] = [
            {"id": "so-1", "order_number": "SO-1", "created_at": "2026-01-01T00:00:00"}]
        self.fake.tables["public.app_sales_order_line"] = [self.line("old", "01")]

    @staticmethod
    def line(ident, day):
        stamp = f"2026-09-{day}T00:00:00"
        return {"id": ident, "sales_order_id": "so-1", "description": "Tub 500 g",
                "quantity": "10", "unit_price": "2.50", "total_price": "25.00",
                "created_at": stamp, "updated_at": stamp}

    def lines(self, store):
        with sqlite3.connect(store) as conn:
            return sorted(r[0].split(":", 2)[2] for r in conn.execute(
                "SELECT object_id FROM objects WHERE binding_id = "
                "'portal.app_sales_order_line'"))

    def test_the_old_copy_of_a_re_inserted_line_is_owned_and_dropped(self):
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.assertEqual(self.lines(base), ['{"id":"old"}'])
        self.fake.tables["public.app_sales_order_line"] = [self.line("new", "02")]
        self.capture(T2)
        report = self.cycle(base)
        full = self.full("gen2.sqlite")
        self.assertEqual(self.lines(full), ['{"id":"new"}'])
        self.assertEqual(self.lines(report["store"]), ['{"id":"new"}'])
        owned = [o.split(":", 2)[2] for o in self.owned(report["store"])
                 if o.startswith("SalesOrderLine:")]
        self.assertEqual(sorted(owned), ['{"id":"new"}', '{"id":"old"}'])


GiB = 1 << 30


class WorkerSizingTests(unittest.TestCase):
    """12-15: the delta ran 14 workers under a 10G bound inside a 22G slice it shares; its
    own pages were reclaimed and read again (memory.pressure full 32-83%) and cycles ran
    16-56 min. Every pool's workers are sized from the memory left when it starts: the
    least room of the system and of each cgroup level with a bound."""

    def setUp(self):
        # no stage peak of another test's cycle (``delta.PEAKS`` is the process's)
        patcher = mock.patch.dict(delta.PEAKS.peaks, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.proc, self.cg = root / "proc", root / "cg"
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "self" / "cgroup").write_text("0::/plx.slice/plx-bg.slice/plx-delta.service\n")
        self.meminfo(40 * GiB)
        self.level("plx.slice", high="max", mx="max", anon=30 * GiB)
        self.level("plx.slice/plx-bg.slice", high=22 * GiB, mx=24 * GiB, anon=18 * GiB)
        self.level("plx.slice/plx-bg.slice/plx-delta.service", high=13 * GiB, mx=14 * GiB,
                   anon=5 * GiB)

    def meminfo(self, available):
        (self.proc / "meminfo").write_text(
            f"MemTotal: {64 * GiB // 1024} kB\nMemAvailable: {available // 1024} kB\n")

    def level(self, rel, *, high, mx, anon, shmem=0):
        d = self.cg / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "memory.high").write_text(f"{high}\n")
        (d / "memory.max").write_text(f"{mx}\n")
        (d / "memory.stat").write_text(f"anon {anon}\nfile {9 * GiB}\nshmem {shmem}\n")

    def room(self, bound):
        return delta.memory_room(bound, proc=self.proc, cgroup_root=self.cg)

    def test_the_tightest_level_bounds_the_room(self):
        # the slice is the tightest: 22G high less 18G anonymous (its file cache not held)
        self.assertEqual(self.room("high"), 4 * GiB)
        self.assertEqual(self.room("max"), 6 * GiB)   # the refusal bound: the kill bound
        self.level("plx.slice/plx-bg.slice", high="max", mx="max", anon=18 * GiB)
        self.assertEqual(self.room("high"), 8 * GiB)  # then the unit's own 13G less 5G
        self.meminfo(3 * GiB)
        self.assertEqual(self.room("high"), 3 * GiB)  # then the system's

    def test_a_host_that_does_not_say_its_memory_has_no_room_figure(self):
        (self.proc / "meminfo").write_text("MemTotal: 1 kB\n")
        self.assertIsNone(self.room("high"))
        self.meminfo(40 * GiB)
        (self.proc / "self" / "cgroup").write_text("")   # no cgroup v2: the system's
        self.assertEqual(self.room("high"), 40 * GiB)

    def test_workers_fit_the_room_left_after_the_reserve_within_the_ceiling(self):
        peak = delta.WORKER_PEAK_BYTES
        for room, ceiling, want in ((delta.WORKER_RESERVE_BYTES + 5 * peak, 14, 5),
                                    (delta.WORKER_RESERVE_BYTES + 5 * peak - 1, 14, 4),
                                    (delta.WORKER_RESERVE_BYTES + 50 * peak, 12, 12),
                                    (delta.WORKER_RESERVE_BYTES - GiB, 14, 1),
                                    (-GiB, 14, 1)):
            report = {}
            self.assertEqual(delta.fit_workers(ceiling, report, "project", room=room), want)
            self.assertEqual(report["workers_sized"]["project"],
                             {"ceiling": ceiling, "room_bytes": room, "workers": want,
                              "peak_bytes": peak, "peak_basis": "cycle"})

    def test_an_unknown_room_runs_the_ceiling_and_says_so(self):
        report = {}
        self.assertEqual(delta.fit_workers(12, report, "project", room=None), 12)
        self.assertIsNone(report["workers_sized"]["project"]["room_bytes"])

    def test_the_peak_is_the_largest_the_last_cycles_measured(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = delta.State(Path(tmp) / "state.sqlite")
            self.addCleanup(state.close)
            self.assertEqual(delta.worker_peak(state),
                             {"peak_bytes": delta.WORKER_PEAK_BYTES, "basis": "prior",
                              "stage_peaks": {}})
            # no pool ran workers: nothing measured, nothing kept
            delta.note_worker_peak(state, {"workers_sized": {
                "peak_bytes": 1, "project": {"workers": 1}}})
            self.assertIsNone(state.get("worker_peaks"))
            ran = {"workers_sized": {"peak_bytes": 1, "project": {"workers": 6}}}
            usage = mock.Mock(ru_maxrss=900 * 1024)   # KiB
            with mock.patch("resource.getrusage", return_value=usage):
                delta.note_worker_peak(state, ran)
            self.assertEqual(ran["worker_peak_measured"], 900 << 20)
            self.assertEqual(delta.worker_peak(state),
                             {"peak_bytes": 900 << 20, "basis": "measured_last_1",
                              "stage_peaks": {}})
            # only the last WORKER_PEAKS_KEPT count: an old large peak ages out
            for kib in [300 * 1024] * delta.WORKER_PEAKS_KEPT:
                with mock.patch("resource.getrusage", return_value=mock.Mock(ru_maxrss=kib)):
                    delta.note_worker_peak(state, dict(ran))
            self.assertEqual(delta.worker_peak(state)["peak_bytes"], 300 << 20)
            self.assertEqual(len(state.get("worker_peaks")), delta.WORKER_PEAKS_KEPT)


    def test_each_stage_is_sized_by_its_own_workers_not_another_stages(self):
        # 12-15: a 3.78 GB child of one pool sized the projection (0.6 GB workers) to 2
        mention, project = 3780 << 20, 600 << 20
        with tempfile.TemporaryDirectory() as tmp:
            state = delta.State(Path(tmp) / "state.sqlite")
            self.addCleanup(state.close)
            ran = {"workers_sized": {"project": {"workers": 12}}}
            with mock.patch.dict(delta.PEAKS.peaks, {"mentions_graph_mail": mention,
                                                    "project": project}, clear=True), \
                    mock.patch("resource.getrusage",
                               return_value=mock.Mock(ru_maxrss=mention // 1024)):
                delta.note_worker_peak(state, ran)
            self.assertEqual(ran["worker_stage_peaks_measured"],
                             {"mentions_graph_mail": mention, "project": project})
            peak = delta.worker_peak(state)
            self.assertEqual(peak["stage_peaks"],
                             {"mentions_graph_mail": mention, "project": project})
            room = delta.WORKER_RESERVE_BYTES + 10 * project
            report = {"workers_sized": {"peak_bytes": peak["peak_bytes"],
                                        "stage_peaks": peak["stage_peaks"]}}
            self.assertEqual(delta.fit_workers(12, report, "project", room=room), 10)
            self.assertEqual(delta.fit_workers(12, report, "mentions_graph_mail", room=room), 1)
            # a stage none measured yet is sized by the cycle's largest child, as before
            self.assertEqual(delta.fit_workers(12, report, "mentions_sharepoint", room=room), 1)
            self.assertEqual(report["workers_sized"]["project"]["peak_basis"], "stage")
            self.assertEqual(report["workers_sized"]["mentions_sharepoint"]["peak_basis"],
                             "cycle")
            # a stage's own peaks age out like the cycle's: the last WORKER_PEAKS_KEPT
            for _ in range(delta.WORKER_PEAKS_KEPT):
                with mock.patch.dict(delta.PEAKS.peaks, {"project": 500 << 20}, clear=True), \
                        mock.patch("resource.getrusage",
                                   return_value=mock.Mock(ru_maxrss=500 << 10)):
                    delta.note_worker_peak(state, dict(ran))
            self.assertEqual(delta.worker_peak(state)["stage_peaks"],
                             {"mentions_graph_mail": mention, "project": 500 << 20})

    def test_a_stage_notes_its_childrens_resident_peaks_and_none_it_cannot_read(self):
        from ontology import worker_peaks
        me = os.getpid()
        task = self.proc / str(me) / "task" / str(me)
        task.mkdir(parents=True)
        (task / "children").write_text("101 102 103\n")
        for pid, kib in ((101, 600 * 1024), (102, 3780 * 1024)):
            (self.proc / str(pid)).mkdir()
            (self.proc / str(pid) / "status").write_text(
                f"Name:\tpython3\nVmHWM:\t{kib} kB\nVmRSS:\t{kib // 2} kB\n")
        watch = worker_peaks.Watch(sample_seconds=0.01, proc=self.proc)
        with watch.stage("mentions_graph_mail"):
            time.sleep(0.05)
        (task / "children").write_text("101\n")
        with watch.stage("project"):
            pass
        (task / "children").write_text("103\n")   # gone or unreadable: no peak
        with watch.stage("mentions_sharepoint"):
            pass
        self.assertEqual(watch.peaks, {"mentions_graph_mail": 3780 << 20,
                                       "project": 600 << 20})


class CycleWorkerSizingTests(DeltaCase):

    def test_a_parallel_cycle_names_its_longest_projection_tasks(self):
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        with mock.patch.object(delta, "memory_room", return_value=64 * GiB):
            report = self.cycle(base, workers=2)
        self.assertEqual(report["workers"], 2)
        tasks = report["project_tasks"]
        self.assertGreater(tasks["count"], 0)
        self.assertTrue(tasks["longest"])
        self.assertTrue(all(isinstance(v, (int, float)) for v in tasks["longest"].values()))
        self.assertEqual(list(tasks["longest"].values()),
                         sorted(tasks["longest"].values(), reverse=True))
        # the cycle's stage peaks are kept in its state, not carried to the next cycle
        self.assertEqual(delta.PEAKS.peaks, {})

    def test_a_cycle_short_of_memory_projects_with_fewer_workers_and_equals_a_full_build(self):
        """The ceiling (``--workers``) is cut to the room; the layer is the same."""
        self.capture(T1)
        base = self.full("gen1.sqlite")
        self.fake.set("public.app_purchase_order", "po-a", status="RECEIVED")
        self.capture(T2)
        with mock.patch.object(delta, "memory_room", return_value=delta.WORKER_RESERVE_BYTES):
            report = self.cycle(base, workers=4)
        sized = report["workers_sized"]
        self.assertEqual(sized["project"], {"ceiling": 4, "room_bytes":
                                            delta.WORKER_RESERVE_BYTES, "workers": 1,
                                            "peak_bytes": delta.WORKER_PEAK_BYTES,
                                            "peak_basis": "cycle"})
        self.assertEqual(report["workers"], 1)
        self.assertEqual(sized["peak_basis"], "prior")
        owned = self.owned(report["store"])
        self.assertEqual(delta.compare(Path(report["store"]), self.full("gen2.sqlite"),
                                       owned)["differ"], 0)
