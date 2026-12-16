"""``operating.pg.record_gaps``: a row the source mirror holds, due (first captured no later
than the newest capture the served store holds for its binding) and not served is a gap, for
every binding the schema reads from the mirror (none listed by hand). A served row, a row
captured after the delta's reach, a row the binding's filter leaves out, one with no key and
one that does not parse are counted, never gaps; a binding the check cannot judge says why.
12-08 live: FileMaker's lines of PO5702-PO5707 were captured 12-04 and served only 12-08, so
every reader saw those orders unpriced."""
from __future__ import annotations

import io
import json
import sqlite3
from contextlib import redirect_stdout
from types import SimpleNamespace
import unittest
from unittest import mock

from ontology.project import object_id_of
from operating.pg import record_gaps as rg

REL = "public.generated_purchase_order_item"


def _schema(**extra):
    def binding(bid, rel, key=("id",), **kw):
        return {"id": bid, "source": "portal_api", "relation": rel, "key": list(key), **kw}
    types = {"Line": {"bindings": [binding("p.item", REL,
                                           where=[{"path": "kind", "op": "eq",
                                                   "value": "PO"}])]},
             # the Portal ETL re-inserts these rows under fresh ids: not judged
             "Copy": {"bindings": [binding("p.copy", "public.app_production_task")]},
             # a filter over a link, not a column: not judged
             "Odd": {"bindings": [binding("p.odd", "public.odd",
                                          where=[{"link": "x", "op": "present"}])]},
             # another source family: not this check's
             "Mail": {"bindings": [{"id": "m.mail", "source": "graph_mail", "key": ["id"]}]},
             **extra}
    return SimpleNamespace(object_types=types, link_types={})


GEN = "5a1c29f59e06162d"


def _mirror(rows, generation=None):
    """rows: (relation, key id, first capture, row dict or raw text, missing[, capture]):
    the current row's capture is its first unless given."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE row_current (relation TEXT, key_json TEXT, run_index INTEGER, "
               "row_json TEXT, first_seen_capture INTEGER, missing_from_source_since TEXT, "
               "deleted_in_source TEXT, absent_since_capture INTEGER, capture_id INTEGER)")
    for i, (rel, key, first, row, missing, *capture) in enumerate(rows):
        db.execute("INSERT INTO row_current VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?)",
                   (rel, json.dumps({"id": key}), i, row if isinstance(row, str)
                    else json.dumps(row), first, missing, capture[0] if capture else first))
    if generation is not None:
        db.execute("CREATE TABLE mirror_meta (name TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO mirror_meta VALUES ('generation', ?)", (generation,))
    return db


class _Pg:
    """Held objects (and which are missing from the source), their handles' captures, open
    removals and the people exclusion, per binding."""

    def __init__(self, served, captures, removed=None, excluded=(), missing=()):
        self.served, self.captures = served, captures
        self.removed, self.excluded, self.missing = removed or {}, set(excluded), set(missing)

    def execute(self, sql, params=()):
        if sql is rg.HELD_OF:
            return iter([(o, o in self.missing) for o in self.served.get(params[0], ())])
        if sql is rg.HANDLES_OF:
            # a capture alone (the binding's reach) or (object id, capture[, generation])
            return iter([(c[0], f"api://{REL}/%7B%7D@{c[2] if len(c) > 2 else GEN}-{c[1]}")
                         if isinstance(c, tuple) else ("?", f"api://{REL}/%7B%7D@{GEN}-{c}")
                         for c in self.captures.get(params[0], ())])
        if sql is rg.REMOVED:
            return iter([(o, b) for o, b in self.removed.items()
                         if o.split(":")[1] in params[0]])
        if sql is rg.EXCLUDED:
            return iter([(o,) for o in sorted(self.excluded) if o.split(":")[1] in params[0]])
        raise AssertionError(sql)


def _oid(n, tid="Line", bid="p.item"):
    return object_id_of(tid, bid, {"id": n})


class RecordGapsTests(unittest.TestCase):
    def test_each_captured_row_is_served_in_flight_or_a_gap_and_the_rest_counted(self):
        rows = [(REL, 1, 100, {"id": 1, "kind": "PO"}, None),        # served
                (REL, 2, 100, {"id": 2, "kind": "PO"}, None),        # the gap (PO5702's line)
                (REL, 3, 900, {"id": 3, "kind": "PO"}, None),        # captured after reach
                (REL, 4, 100, {"id": 4, "kind": "SO"}, None),        # the filter leaves it out
                (REL, 5, 100, {"kind": "PO"}, None),                 # no key column
                (REL, 6, 100, "{not json", None),                    # does not parse
                (REL, 7, 100, {"id": 7, "kind": "PO"}, "2026-12-01"),  # gone from the source
                ("public.app_production_task", 8, 100, {"id": 8}, None),
                ("public.odd", 9, 100, {"id": 9}, None)]
        pg = _Pg({"p.item": [_oid(1)], "p.copy": [], "p.odd": []},
                 {"p.item": [100, 500], "p.copy": [100], "p.odd": [100]})
        out = rg.audit(lambda: pg, _mirror(rows), _schema())
        item = out["bindings"]["p.item"]
        self.assertEqual({k: item[k] for k in ("captured", "served", "gap", "in_flight",
                                                 "filtered", "no_key", "unreadable")},
                         {"captured": 6, "served": 1, "gap": 1, "in_flight": 1, "filtered": 1,
                          "no_key": 1, "unreadable": 1})
        self.assertEqual((item["gaps"], item["reach"], out["gap"]), ([_oid(2)], 500, 1))
        self.assertEqual(out["bindings"]["p.copy"]["not_checked"], "etl_reinserted")
        self.assertEqual(out["bindings"]["p.odd"]["not_checked"], "where_over_link")
        self.assertNotIn("m.mail", out["bindings"])
        self.assertIn("graph_mail", out["families_not_checked"])
        self.assertNotIn("portal_api", out["families_not_checked"])

    def test_what_the_store_keeps_out_on_purpose_is_counted_never_a_gap(self):
        """Review 12-08: an open removal (a source soft delete, with or without its object
        row), an object missing from the source and the people exclusion are decisions of
        the store: counted by kind (removals by basis), never gaps, so a queue never
        re-projects them every run. A held object is served whatever a view later decides
        about it (a never-for-AI or pilot row is still a held record, not a gap)."""
        rows = [(REL, n, 100, {"id": n, "kind": "PO"}, None) for n in range(1, 7)]
        pg = _Pg({"p.item": [_oid(1), _oid(2), _oid(4)]}, {"p.item": [100]},
                 removed={_oid(1): "source_soft_delete",        # held, soft-deleted
                          _oid(3): "missing_from_source",       # removal, no object row
                          'Other:x.y:{"id":3}': "source_soft_delete"},  # another binding
                 excluded={_oid(5)}, missing={_oid(2)})
        item = rg.audit(lambda: pg, _mirror(rows), _schema())["bindings"]["p.item"]
        self.assertEqual({k: item[k] for k in ("served", "removed", "missing", "excluded",
                                                 "gap")},
                         {"served": 1, "removed": 2, "missing": 1, "excluded": 1, "gap": 1})
        self.assertEqual(item["removed_by"], {"source_soft_delete": 1,
                                              "missing_from_source": 1})
        self.assertEqual(item["gaps"], [_oid(6)])

    def test_no_removal_read_no_binding_judged(self):
        """Without the removals and the exclusion every held-out record would read as a
        gap: nothing is judged, every binding is said read_failed (fail closed)."""
        class NoRemovals(_Pg):
            def execute(self, sql, params=()):
                if sql is rg.REMOVED:
                    raise RuntimeError("canceled")
                return super().execute(sql, params)
        rows = [(REL, 1, 100, {"id": 1, "kind": "PO"}, None)]
        out = rg.audit(lambda: NoRemovals({}, {"p.item": [100]}), _mirror(rows), _schema())
        self.assertEqual((out["gap"], out["failed"]), (0, 3))
        self.assertTrue(all(b["not_checked"].startswith("read_failed")
                            for b in out["bindings"].values()))

    def test_a_binding_never_served_is_not_judged_and_said(self):
        """No served version: nothing measures the delta's reach (and a binding the
        projector never projects is no gap of the delta): said, never counted as gaps."""
        rows = [(REL, n, 100, {"id": n, "kind": "PO"}, None) for n in range(3)]
        out = rg.audit(lambda: _Pg({}, {}), _mirror(rows), _schema())
        self.assertEqual(out["bindings"]["p.item"]["not_checked"], "no_served_version")
        self.assertEqual(out["gap"], 0)

    def test_no_row_lost_or_doubled_at_1_10_60(self):
        for n in (1, 10, 60):
            rows = [(REL, i, 100, {"id": i, "kind": "PO"}, None) for i in range(n)]
            rows += [(REL, i, 100, {"id": i, "kind": "PO"}, None) for i in range(n)]  # 2nd run
            served = [_oid(i) for i in range(0, n, 2)]
            pg = _Pg({"p.item": served}, {"p.item": [100]})
            out = rg.audit(lambda: pg, _mirror(rows), _schema())["bindings"]["p.item"]
            self.assertEqual((out["captured"], out["served"], out["gap"]),
                             (n, len(served), n - len(served)))
            self.assertEqual(out["gaps"], sorted(_oid(i) for i in range(1, n, 2)))

    def test_a_binding_whose_read_keeps_failing_is_said_never_taken_as_complete(self):
        """12-08 on the standby: a long read was cancelled (conflict with recovery). Each
        binding reads on a fresh connection and is retried; one still failing is
        ``read_failed`` and counted, and a queue is refused from such a partial audit."""
        rows = [(REL, 1, 100, {"id": 1, "kind": "PO"}, None)]
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("conflict with recovery")
            return _Pg({"p.item": [], "p.copy": [], "p.odd": []}, {"p.item": [100]})
        out = rg.audit(flaky, _mirror(rows), _schema())
        self.assertEqual((out["bindings"]["p.item"]["gap"], out["failed"]), (1, 0))

        def broken():
            raise RuntimeError("down")
        out = rg.audit(broken, _mirror(rows), _schema())
        self.assertEqual(out["bindings"]["p.item"]["not_checked"], "read_failed: RuntimeError")
        self.assertEqual((out["gap"], out["failed"]), (0, 3))   # every judged binding
        with mock.patch.object(rg, "audit", return_value=out), \
                mock.patch("psycopg.connect") as connect, mock.patch("sqlite3.connect"):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(rg.main(["queue", "L", "--max", "5", "--dsn", "x"]), 2)
            connect.assert_not_called()
        self.assertIn("no queue from a partial audit", buf.getvalue())

    def test_queue_takes_gaps_once_in_order_and_the_summary_keeps_counts(self):
        report = {"bindings": {"b": {"gap": 3, "gaps": ["x2", "x1", "x3"]},
                               "a": {"gap": 2, "gaps": ["x1", "y"]}}, "gap": 5}
        self.assertEqual(rg.to_queue(report, 3), ["x1", "y", "x2"])
        report["bindings"]["b"]["gaps"] = [f"z{i}" for i in range(50)]
        short = rg.summary(report)["bindings"]["b"]
        self.assertEqual((short["gap"], len(short["gap_sample"])), (3, rg.SAMPLE))
        self.assertNotIn("gaps", short)

    def test_a_scoped_audit_reads_only_its_bindings_says_so_and_refuses_an_unknown_id(self):
        # 12-15: a whole audit reads every relation of a 111 GB mirror; the Sage invoice
        # lines a delta cursor skipped are one binding's gaps, audited and queued alone
        rows = [(REL, 1, 100, {"id": 1, "kind": "PO"}, None),
                (REL, 2, 100, {"id": 2, "kind": "PO"}, None),
                ("public.odd", 9, 100, {"id": 9}, None)]
        asked = []

        class Seen(_Pg):
            def execute(self, sql, params=()):
                if sql in (rg.HELD_OF, rg.HANDLES_OF, rg.REMOVED, rg.EXCLUDED):
                    asked.append(params[0])
                return super().execute(sql, params)
        pg = Seen({"p.item": [_oid(1)]}, {"p.item": [100, 500]})
        out = rg.audit(lambda: pg, _mirror(rows), _schema(), only=["p.item"])
        self.assertEqual(out["scope"], ["p.item"])
        self.assertEqual(sorted(out["bindings"]), ["p.item"])
        self.assertEqual((out["gap"], out["bindings"]["p.item"]["gaps"]), (1, [_oid(2)]))
        self.assertTrue(all(a in ("p.item", ["p.item"]) for a in asked), asked)
        self.assertEqual(rg.audit(lambda: pg, _mirror(rows), _schema())["scope"], "all")
        for bad in (["p.nope"], ["m.mail"], ["p.item", "p.nope"]):   # mail: not the mirror's
            with self.assertRaises(ValueError):
                rg.audit(lambda: pg, _mirror(rows), _schema(), only=bad)
        buf = io.StringIO()
        with mock.patch.object(rg, "audit", side_effect=ValueError("not a binding")), \
                mock.patch("psycopg.connect"), mock.patch("sqlite3.connect"), \
                redirect_stdout(buf):
            self.assertEqual(rg.main(["queue", "L", "--max", "5", "--dsn", "x",
                                      "--binding", "p.nope"]), 2)
        self.assertIn("not a binding", buf.getvalue())

    def test_a_served_record_behind_a_change_the_delta_passed_is_stale_and_queued(self):
        # 12-15 live: order 7833744 served from its 10-29 version (total 50,790) while Sage
        # has said 31,525.54 since 12-02; the delta's cursor had passed that capture
        rows = [(REL, 1, 100, {"id": 1, "kind": "PO"}, None, 400),   # changed at 400: stale
                (REL, 2, 100, {"id": 2, "kind": "PO"}, None, 400),   # restamped at 400 only
                (REL, 3, 100, {"id": 3, "kind": "PO"}, None, 600),   # past the reach: not yet
                (REL, 4, 100, {"id": 4, "kind": "PO"}, None, 400),   # served by another mirror
                (REL, 5, 100, {"id": 5, "kind": "PO"}, None, 100),   # served as captured
                (REL, 6, 100, {"id": 6, "kind": "PO"}, None)]        # never served: a gap
        asked = []

        def same(key, served, current):
            asked.append((json.loads(key[1])["id"], served, current))
            return key[1] == json.dumps({"id": 2})
        pg = _Pg({"p.item": [_oid(n) for n in range(1, 6)]},
                 {"p.item": [(_oid(1), 100), (_oid(2), 100), (_oid(3), 100),
                             (_oid(4), 100, "0000000000000000"), (_oid(5), 100), 500]})
        out = rg.audit(lambda: pg, _mirror(rows, GEN), _schema(), only=["p.item"], same=same)
        item = out["bindings"]["p.item"]
        self.assertEqual({k: item[k] for k in ("captured", "served", "stale", "gap")},
                         {"captured": 6, "served": 4, "stale": 1, "gap": 1})
        self.assertEqual((item["stale_ids"], item["gaps"], out["stale"]), ([_oid(1)], [_oid(6)], 1))
        self.assertEqual(sorted(asked), [(1, 100, 400), (2, 100, 400)])   # only those due
        self.assertNotIn("stale_not_checked", item)
        self.assertEqual(rg.to_queue(out, 10), [_oid(6), _oid(1)])
        self.assertEqual(rg.summary(out)["bindings"]["p.item"]["stale_sample"], [_oid(1)])
        with mock.patch.object(rg, "audit", return_value={"bindings": {}, "gap": 0, "stale": 1,
                                                          "failed": 0}), \
                mock.patch("psycopg.connect"), mock.patch("sqlite3.connect"), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(rg.main(["audit", "--dsn", "x"]), 1)   # stale is never "no gap"
        # a mirror that states no generation: captures do not compare, said, never "fresh"
        out = rg.audit(lambda: pg, _mirror(rows), _schema(), only=["p.item"], same=same)
        item = out["bindings"]["p.item"]
        self.assertEqual((item["stale"], item["served"]), (0, 5))
        self.assertIn("generation", item["stale_not_checked"])

    def test_capture_of_reads_only_mirror_handles(self):
        self.assertEqual(rg.capture_of(f"api://{REL}/x@5a1c29f59e06162d-154329"), 154329)
        for bad in ("graph-mail://a/b@1", None, 7, "api://x/y@gen"):
            self.assertIsNone(rg.capture_of(bad))

    def test_an_unreadable_mirror_fails_closed_with_exit_2(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rg.main(["audit", "--state", "/nonexistent/state", "--dsn", "x"])
        self.assertEqual(code, 2)
        self.assertIn("mirror_unreadable", buf.getvalue())

    def test_gaps_exit_1_and_none_exit_0(self):
        for gaps, code in ((1, 1), (0, 0)):
            report = {"bindings": {}, "gap": gaps, "failed": 0}
            with mock.patch.object(rg, "audit", return_value=report), \
                    mock.patch("psycopg.connect"), \
                    mock.patch("sqlite3.connect"), redirect_stdout(io.StringIO()):
                self.assertEqual(rg.main(["audit", "--dsn", "x"]), code)


# ------------------------------------------------------------- the other capture families

def _record(key, row, *, capture=10, superseded=None, missing=None, scheme="mc",
            path=None):
    path = path or f"live/approvals/{key}"
    return SimpleNamespace(record_key=key, row=row, superseded_at=superseded,
                           missing_from_source_since=missing, recorded_at="2026-12-01T00:00:00Z",
                           l1_handle=f"{scheme}://{path}@5a1c29f59e06162d-{capture}")


class _Source:
    def __init__(self, records, fail=False):
        self.by, self.fail = records, fail

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def records(self, relations):
        if self.fail:
            raise OSError("store unreadable")
        return {r: list(self.by.get(r, ())) for r in relations}


def _delta_state(root, marks, open_keys=(), built="2026-12-09T01:45:00Z"):
    delta = root / "projection" / "delta"
    delta.mkdir(parents=True)
    db = sqlite3.connect(delta / "state.sqlite")
    db.execute("CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT)")
    db.execute("CREATE TABLE changed (source TEXT, key TEXT, seen_at TEXT, closed INTEGER, "
               "mark TEXT)")
    db.executemany("INSERT INTO meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in marks.items()])
    db.executemany("INSERT INTO changed VALUES (?, ?, 'x', ?, NULL)",
                   [(s, json.dumps(list(k)), c) for s, k, c in open_keys])
    db.commit()
    db.close()
    (delta / "CURRENT.json").write_text(json.dumps({"built_at": built,
                                                    "seconds": {"total": 60}}))


class FamilyGapsTests(unittest.TestCase):
    """12-09: record_gaps judged only the Portal mirror; BC, mail, meetings, Mission Control,
    SharePoint and Teams are judged by the same rule through the projector's readers."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)

    def schema(self):
        def b(bid, rel, key, **kw):
            return {"id": bid, "source": "mission_control", "relation": rel, "key": key, **kw}
        return SimpleNamespace(object_types={
            "MCApproval": {"bindings": [b("mc.approvals", "approvals", ["scope", "id"])]},
            "MCField": {"bindings": [b("mc.fields", "documentFields", ["source_key"])]},
            "Stand": {"bindings": [b("mc.stand", "approvals", ["id"],
                                     stands_for={"binding": "mc.approvals"})]},
            "Line": _schema().object_types["Line"]}, link_types={})

    def run_audit(self, records, served, fail=False, families=("mission_control",)):
        oid = lambda n: object_id_of("MCApproval", "mc.approvals", {"scope": "live", "id": n})
        pg = _Pg({"mc.approvals": [oid(n) for n in served]}, {})
        pg.close = lambda: None
        with mock.patch("operating.host.capture_held", return_value=True), \
                mock.patch("operating.host.open_state_capture",
                           return_value=_Source({"approvals": records}, fail)):
            return rg.audit_families(lambda: pg, self.state, self.schema(), families), oid

    def test_each_current_record_is_served_in_flight_or_a_gap(self):
        _delta_state(self.state, {"mission_control_capture": 50},
                     [("mission_control", ("mission_control", "live/approvals/q"), 0)])
        row = lambda n: {"scope": "live", "id": n}
        records = [_record("a", row("a")),                           # served
                   _record("b", row("b")),                           # the gap
                   _record("c", row("c"), capture=60),               # past the delta's mark
                   _record("q", row("q")),                           # open in its queue
                   _record("d", row("d"), superseded="2026-12-02"),  # an old version only
                   _record("e", row("e"), missing="2026-12-03"),     # gone from the source
                   _record("f", {"scope": "live"})]                  # no key
        out, oid = self.run_audit(records, ["a"])
        got = out["bindings"]["mc.approvals"]
        self.assertEqual({k: got[k] for k in ("captured", "served", "in_flight", "gap",
                                                 "no_key", "source_missing")},
                         {"captured": 5, "served": 1, "in_flight": 2, "gap": 1, "no_key": 1,
                          "source_missing": 1})
        self.assertEqual((got["gaps"], out["gap"], out["failed"]), ([oid("b")], 1, 0))
        self.assertEqual(out["bindings"]["mc.fields"]["not_checked"], "derived_relation")
        self.assertEqual(out["bindings"]["mc.stand"]["not_checked"], "stands_for")
        self.assertNotIn("p.item", out["bindings"])   # the mirror's: not this audit's

    def test_no_record_lost_or_doubled_at_1_10_60(self):
        _delta_state(self.state, {"mission_control_capture": 50})
        for n in (1, 10, 60):
            with self.subTest(n=n):
                records = [_record(str(i), {"scope": "live", "id": str(i)}) for i in range(n)]
                out, _oid = self.run_audit(records, [str(i) for i in range(0, n, 2)])
                got = out["bindings"]["mc.approvals"]
                self.assertEqual((got["captured"], got["served"] + got["gap"]), (n, n))
                self.assertEqual(got["gap"], n // 2)

    def test_an_unreadable_store_or_delta_state_is_said_never_no_gap(self):
        _delta_state(self.state, {"mission_control_capture": 50})
        out, _oid = self.run_audit([], [], fail=True)
        self.assertEqual(out["bindings"]["mc.approvals"]["not_checked"], "read_failed: OSError")
        self.assertEqual(out["failed"], 1)
        (self.state / "projection" / "delta" / "CURRENT.json").unlink()
        out, _oid = self.run_audit([], [])
        self.assertTrue(out["bindings"]["mc.approvals"]["not_checked"].startswith("read_failed"))
        self.assertEqual((out["gap"], out["failed"]), (0, 3))
        with self.assertRaises(ValueError):
            rg.audit_families(lambda: None, self.state, self.schema(), ["portal_api"])

    def test_mail_is_read_a_mailbox_at_a_time_and_an_excluded_mailbox_is_never_a_gap(self):
        _delta_state(self.state, {"mail_version": 5})
        store = self.state / "mail-capture"
        store.mkdir()
        db = sqlite3.connect(store / "capture.db")
        db.execute("CREATE TABLE folders (mailbox_id TEXT)")
        db.execute("CREATE TABLE messages (version_id INTEGER, mailbox_id TEXT, message_id "
                   "TEXT, l1_handle TEXT, record TEXT, recorded_at TEXT, removed_reason TEXT)")
        db.execute("CREATE TABLE attachments (message_handle TEXT, attachment_id TEXT, "
                   "l1_handle TEXT, metadata TEXT, content_sha256 TEXT, content_status TEXT)")
        db.executemany("INSERT INTO folders VALUES (?)", [("mb1",), ("mbx",)])
        msgs = [(1, "mb1", "m1", "x"), (2, "mb1", "m2", None), (3, "mb1", "m2", None),
                (4, "mb1", "m3", None), (9, "mb1", "m4", None), (6, "mbx", "m9", None)]
        for version, mailbox, message, removed in msgs:
            handle = f"graph-mail://{mailbox}/{message}@ck{version}"
            db.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?, 't', ?)",
                       (version, mailbox, message, handle,
                        json.dumps({"mailbox": mailbox, "id": message, "citation": "c"}),
                        removed))
        db.execute("INSERT INTO attachments VALUES ('graph-mail://mb1/m2@ck3', 'a1', 'h', "
                   "'{\"name\": \"po.pdf\"}', 'sha', 'captured')")
        db.commit()
        db.close()
        schema = SimpleNamespace(object_types={
            "Email": {"bindings": [{"id": "g.messages", "source": "graph_mail",
                                    "relation": "messages", "key": ["mailbox", "id"]}]},
            "Attachment": {"bindings": [{"id": "g.attachments", "source": "graph_mail",
                                         "relation": "attachments",
                                         "key": ["mailbox", "message_id", "attachment_id"]}]}},
            link_types={})
        email = lambda m: object_id_of("Email", "g.messages", {"mailbox": "mb1", "id": m})
        pg = _Pg({"g.messages": [email("m2")], "g.attachments": []}, {})
        pg.close = lambda: None
        exclusion = SimpleNamespace(is_excluded=lambda mailbox: mailbox == "mbx",
                                    unavailable=None, count=1)
        with mock.patch("operating.host.capture_held", return_value=True), \
                mock.patch.object(rg, "_mail_exclusion", return_value=exclusion):
            out = rg.audit_families(lambda: pg, self.state, schema, ["graph_mail"])
        messages = out["bindings"]["g.messages"]
        # m1 removed, m2's newest version served, m3 the gap, m4 past the delta's version
        self.assertEqual({k: messages.get(k) for k in ("captured", "served", "gap", "in_flight",
                                                        "source_missing", "mailbox_excluded")},
                         {"captured": 3, "served": 1, "gap": 1, "in_flight": 1,
                          "source_missing": 1, "mailbox_excluded": 1})
        self.assertEqual(messages["gaps"], [email("m3")])
        self.assertEqual(out["bindings"]["g.attachments"]["gap"], 1)
        with mock.patch("operating.host.capture_held", return_value=True), \
                mock.patch.object(rg, "_mail_exclusion", return_value=None):
            out = rg.audit_families(lambda: pg, self.state, schema, ["graph_mail"])
        self.assertEqual(out["bindings"]["g.messages"]["not_checked"], "exclusion_unavailable")


if __name__ == "__main__":
    unittest.main()
