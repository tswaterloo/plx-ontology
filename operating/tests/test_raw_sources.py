"""The source systems' own rows in Postgres (``operating.pg.raw_sources``, migration
0128_raw_sources) as the Ask reads them through plx.sql (owner 12-10): every reader reads the
copies through the source_rows door (relations by class and audience key, cells and rows by
the reader's markings, the people rule in the view), the Ask is offered the systems and the
captures only, and a sync writes only what changed. Evidence label: isolated-fixture (a
throwaway Postgres and a mirror file made here, the committed marking rules)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from operating import ontology_tools_sql as ts
from operating.pg import raw_sources as rs
from operating.tests.test_generic_views import FULL, NOBODY, OPS, TAG, Fixture

AR = "sage.ar_oblj"                    # bound, finance-sensitive: amounts withheld from staff
CREDIT = "public.app_credit_application"   # unbound business, rows marked finance
AUDIT = "public.app_audit_log"         # classified full readers only
COLUMNS = {AR: ["_sage_pk", "idcust", "amtduehc", "qtyinvc"],
           CREDIT: ["id", "customer"], AUDIT: ["id", "action"]}
KEYS = {AR: ["_sage_pk"], CREDIT: ["id"], AUDIT: ["id"]}


def _key(relation, row):
    return json.dumps({k: row[k] for k in KEYS[relation]}, sort_keys=True,
                      separators=(",", ":"))


def mirror(path: Path, rows: dict[str, list[dict]], change: int = 1) -> None:
    """A source mirror holding ``rows`` (the tables and columns raw_sources reads)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    c = sqlite3.connect(path)
    c.executescript(
        "CREATE TABLE relation_state (relation TEXT PRIMARY KEY, columns_json TEXT, "
        "key_columns_json TEXT, catalog_entry_json TEXT, last_refresh_at TEXT, row_count INT);"
        "CREATE TABLE relation_change (relation TEXT PRIMARY KEY, n INT);"
        "CREATE TABLE row_current (relation TEXT, key_json TEXT, run_index INT, row_json TEXT, "
        "row_digest TEXT, first_seen_at TEXT, missing_from_source_since TEXT, "
        "deleted_in_source TEXT, PRIMARY KEY (relation, key_json, run_index));")
    for relation, got in rows.items():
        c.execute("INSERT INTO relation_state VALUES (?, ?, ?, ?, ?, ?)",
                  (relation, json.dumps(COLUMNS[relation]), json.dumps(KEYS[relation]),
                   json.dumps({"since": None}), "2026-12-10T10:00:00Z", len(got)))
        c.execute("INSERT INTO relation_change VALUES (?, ?)", (relation, change))
        for row in got:
            text = json.dumps(row)
            c.execute("INSERT INTO row_current VALUES (?, ?, 0, ?, ?, ?, NULL, NULL)",
                      (relation, _key(relation, row), text,
                       hashlib.sha256(text.encode()).hexdigest(), "2026-12-01T00:00:00Z"))
    c.commit()
    c.close()


def capture(path: Path, rows: list[tuple[str, str, dict, dict]]) -> None:
    """A capture store holding current versions (kind, unit, meta, row)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE versions (capture_id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, "
              "path TEXT, unit TEXT, digest TEXT, payload TEXT, recorded_at TEXT, "
              "superseded_at TEXT, missing_from_source_since TEXT)")
    for n, (kind, unit, meta, row) in enumerate(rows):
        payload = json.dumps({"meta": meta, "row": row})
        c.execute("INSERT INTO versions (kind, path, unit, digest, payload, recorded_at) "
                  "VALUES (?, ?, ?, ?, ?, '2026-12-01T00:00:00Z')",
                  (kind, f"{unit}/{n}", unit, hashlib.sha256(payload.encode()).hexdigest(),
                   payload))
    c.commit()
    c.close()


BC_PARTNER = "bc://production/c1/purchaseOrders/po-2"
BC_ROWS = [("bc", "bc:c1/purchaseOrders",
            {"entity_set": "purchaseOrders", "live_citation": f"bc://production/c1/purchaseOrders/po-{n}@W1"},
            {"id": f"po-{n}", "number": f"PO-{n}", "totalAmountIncludingTax": f"{n}50.25"})
           for n in range(1, 4)]
MC_ROWS = [("mission_control", "mc:live/tasks", {}, {"id": "TASK-1", "title": "Ship it"})]

AR_ROWS = [{"_sage_pk": f"C{n}|IN{n}|1", "idcust": f"C{n}  ", "amtduehc": f"{n}00.250",
            "qtyinvc": "2"} for n in range(1, 61)]
PARTNER = AR_ROWS[0]   # one row the people rule keeps the owner's


class RawSourcesThroughTheDoor(Fixture, unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import psycopg
        from operating.pg.migrate import MIGRATIONS_DIR
        super().setUpClass()
        with psycopg.connect(cls.dsn, autocommit=True) as c:
            c.execute((MIGRATIONS_DIR / "0128_raw_sources.sql").read_text())
            handle = (f"api://{AR}/{quote(_key(AR, PARTNER), safe='')}@5a1c29f59e06162d-7")
            c.execute("INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, "
                      "reason) VALUES (%s, %s, 'participant')",
                      (handle, cls.ids["excluded"]))
            c.execute("INSERT INTO ontology.people_excluded_objects (l1_handle, object_id, "
                      "reason) VALUES (%s, %s, 'participant')",
                      (BC_PARTNER + "@W9", cls.ids["excluded"]))
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state = Path(cls.tmp.name)
        mirror(cls.state / rs.MIRROR, {
            AR: AR_ROWS, CREDIT: [{"id": "ca1", "customer": "Acme"}],
            AUDIT: [{"id": "a1", "action": "login"}]})
        capture(cls.state / "bc-capture" / "capture.sqlite", BC_ROWS)
        capture(cls.state / "mc-capture" / "capture.sqlite", MC_ROWS)
        cls.first = rs.sync(cls.dsn, cls.state, workers=1, pressure=0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        ts._RAW_CATALOG[:] = [None, 0.0]

    def ask(self, args, actor, owner=False, sources_only=True):
        """plx.sql as the Ask's call (``SOURCES_ONLY``) for ``actor``."""
        full = (lambda base, a: TAG if a is FULL else "")
        token = ts.SOURCES_ONLY.set(sources_only)
        try:
            with mock.patch("operating.pg.people_excluded.full_reader", full):
                return ts.SqlTool(self.base(owner)).call("plx.sql", args, actor)
        finally:
            ts.SOURCES_ONLY.reset(token)

    @staticmethod
    def cells(out):
        text = lambda v: v["untrusted_text"] if isinstance(v, dict) else v  # noqa: E731
        return [[text(c) for c in r["cells"]] for r in out["rows"]]

    def test_every_relation_is_copied_whole(self):
        self.assertEqual([r.error for r in self.first if r.error], [])
        self.assertEqual({r.relation: (r.mode, r.rows) for r in self.first},
                         {AR: ("full", 60), CREDIT: ("full", 1), AUDIT: ("full", 1),
                          "bc-capture/bc/purchaseOrders": ("full", 3),
                          "mc-capture/mission_control/tasks": ("full", 1)})

    def test_a_services_own_read_reads_every_system_s_rows(self):
        """``service_read`` (Assist's and the evals' whole reads) opens a Portal view by its
        mirror relation (public.*) as well as a Sage one, and refuses what is no mirror's."""
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            for view, want in (("portal.app_credit_application", 1), ("sage.ar_oblj", 60)):
                with c.transaction():
                    rs.service_read(c, [view], owner=True)
                    got = c.execute(f"SELECT count(*) FROM {view}").fetchone()[0]
                self.assertEqual(got, want, view)
            with self.assertRaises(ValueError):
                rs.service_read(c, ["bc.purchaseOrders"], owner=True)

    def test_business_central_and_mission_control_rows_through_their_door(self):
        # a reader granted the BC units and finance reads every BC row but the partner's
        got = self.ask({"sql": "SELECT number, \"totalAmountIncludingTax\", _citation FROM "
                               "bc.\"purchaseOrders\" ORDER BY number"}, FULL)
        self.assertNotIn("error", got, got)
        self.assertEqual([r[0] for r in self.cells(got)], ["PO-1", "PO-3"])
        self.assertEqual(self.cells(got)[0][1], "150.25")
        # the owner reads the partner's row too
        owner = self.ask({"sql": "SELECT count(*) FROM bc.\"purchaseOrders\""}, FULL,
                         owner=True)
        self.assertEqual(str(self.cells(owner)[0][0]), "3")
        # staff without a BC unit, and anyone but the owner on Mission Control's units
        for actor, rel in ((OPS, "bc.\"purchaseOrders\""), (FULL, "mission_control.tasks")):
            out = self.ask({"sql": f"SELECT * FROM {rel}"}, actor)
            self.assertEqual(out.get("error", {}).get("code"), "not_readable", (rel, out))
            self.assertIn("access does not include", out["error"]["message"])
        mc = self.ask({"sql": "SELECT title FROM mission_control.tasks"}, FULL, owner=True)
        self.assertEqual(self.cells(mc), [["Ship it"]])
        # unchanged groups are not copied again
        again = {r.relation: r.mode for r in rs.sync(self.dsn, self.state, workers=1,
                                                     pressure=0)}
        self.assertEqual(again["bc-capture/bc/purchaseOrders"], "unchanged")

    def test_staff_read_rows_but_never_a_withheld_amount_or_the_partners_row(self):
        out = self.ask({"sql": f"SELECT _sage_pk, idcust, amtduehc, qtyinvc FROM {AR} "
                               "ORDER BY _sage_pk"}, OPS)
        self.assertNotIn("error", out, out)
        rows = self.cells(out)
        self.assertEqual(len(rows), 59)          # the partner's row is the owner's alone
        self.assertNotIn(PARTNER["_sage_pk"], [r[0] for r in rows])
        self.assertTrue(all(r[2] is None for r in rows), rows[:2])   # finance amount: NULL
        self.assertTrue(all(r[3] == "2" for r in rows))              # a quantity: shown
        self.assertTrue(out["partial"])
        self.assertIn("amtduehc", out["source_withheld"][AR])
        # filtering on the withheld column matches nothing (no oracle)
        probe = self.ask({"sql": f"SELECT count(*) AS n FROM {AR} WHERE amtduehc = "
                                 "'200.250'"}, OPS)
        self.assertEqual(str(self.cells(probe)[0][0]), "0")

    def test_a_finance_reader_reads_amounts_the_owner_reads_every_row(self):
        fin = self.cells(self.ask({"sql": f"SELECT amtduehc FROM {AR} ORDER BY _sage_pk"},
                                  FULL))
        self.assertEqual(len(fin), 59)
        self.assertTrue(all(r[0] is not None for r in fin))
        owner = self.ask({"sql": f"SELECT count(*) AS n FROM {AR}"}, FULL, owner=True)
        self.assertEqual(str(self.cells(owner)[0][0]), "60")

    def test_relations_a_reader_may_not_read_are_refused_by_name(self):
        for actor, relation, why in ((OPS, "portal.app_audit_log", "full readers"),
                                     (OPS, "portal.app_credit_application", "finance"),
                                     (NOBODY, AR, "api:sage.ar_oblj")):
            out = self.ask({"sql": f"SELECT * FROM {relation}"}, actor)
            self.assertEqual(out.get("error", {}).get("code"), "not_readable", out)
            self.assertIn(why, out["error"]["message"])
        # a finance holder reads the finance-marked relation; the owner reads every class
        self.assertNotIn("error", self.ask({"sql": "SELECT * FROM "
                                                   "portal.app_credit_application"}, FULL))
        self.assertNotIn("error", self.ask({"sql": "SELECT * FROM portal.app_audit_log"},
                                           FULL, owner=True))

    def test_a_copy_newer_than_the_kept_catalog_is_read_with_its_settings(self):
        stale = {k: v for k, v in ts.SqlTool(self.base())._raw_catalog(
            ts.SqlTool(self.base())._reader(FULL)[0]).items() if k != AR}
        import time
        ts._RAW_CATALOG[:] = [stale, time.monotonic()]
        out = self.ask({"sql": f"SELECT count(*) AS n FROM {AR}"}, FULL)
        self.assertEqual(str(self.cells(out)[0][0]), "59")

    def test_the_reader_role_reads_nothing_without_the_calls_settings(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            c.execute("SET ROLE plx_sql_reader")
            self.assertEqual(c.execute(f"SELECT count(*) FROM {AR}").fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                c.execute(f"SELECT count(*) FROM {rs.STORE}.sage__ar_oblj")
        with psycopg.connect(self.dsn) as c:
            # the catalog (no value of any row) is read by plx.sql's store role, whichever
            # role that is (plx_api, plx_eval): the copies by none of them
            for role in ("plx_sql_reader", "plx_eval", "plx_api"):
                if not c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
                                 ).fetchone():
                    continue
                self.assertTrue(c.execute(
                    "SELECT has_table_privilege(%s, 'raw_store.relations', 'SELECT')",
                    (role,)).fetchone()[0], role)
                self.assertFalse(c.execute(
                    "SELECT has_table_privilege(%s, 'raw_store.sage__ar_oblj', 'SELECT')",
                    (role,)).fetchone()[0], role)

    def test_the_ask_is_offered_the_systems_and_captures_never_a_cleaned_view(self):
        out = self.ask({"sql": "SELECT count(*) FROM customers"}, FULL, owner=True)
        self.assertEqual(out["error"]["code"], "not_offered", out)
        self.assertIn("sage", out["error"]["message"])
        self.assertEqual(self.ask({"sql": "SELECT * FROM records"}, FULL,
                                  owner=True)["error"]["code"], "not_offered")
        # a CTE named like a view is the statement's own
        own = self.ask({"sql": f"WITH customers AS (SELECT idcust FROM {AR}) "
                               "SELECT count(*) FROM customers"}, FULL, owner=True)
        self.assertNotIn("error", own, own)
        listed = self.ask({"describe": True}, OPS)
        self.assertNotIn("rules", listed)
        self.assertEqual(set(listed["systems"]), {"sage", "portal", "bc", "mission_control"})
        self.assertNotIn("customers", listed["captures"])
        self.assertEqual(self.ask({"describe": "customers"}, OPS)["error"]["code"],
                         "not_offered")
        self.assertNotIn("rules", self.ask({"describe": "emails"}, FULL, owner=True))
        system = self.ask({"describe": "sage"}, OPS)
        self.assertEqual(system["relations"], {AR: "60 rows, 4 columns"})
        self.assertEqual(self.ask({"describe": "sage.ar_"}, OPS)["relations"][AR]["columns"],
                         COLUMNS[AR])
        self.assertEqual(self.ask({"describe": "sage.zz"}, OPS)["error"]["code"],
                         "unknown_view")
        one = self.ask({"describe": AR}, OPS)
        self.assertEqual(one["relation_rows"], 60)
        # no statement result's keys at its top (the answer reads tables from those)
        self.assertNotIn("rows", one)
        self.assertNotIn("columns", one)
        self.assertEqual(len(one["sample_rows"]), 3)
        self.assertIn("amtduehc", one["source_withheld"][AR])
        # pages, Insights and Genie (no SOURCES_ONLY) read the views as before
        self.assertNotEqual(self.ask({"sql": "SELECT count(*) FROM customers"}, FULL,
                                     sources_only=False).get("error", {}).get("code"),
                            "not_offered")

    def test_sql_serves_one_capture_and_copy_time_per_authorized_relation_on_the_wire(self):
        from datetime import datetime
        from operating import open_refs, tool_results
        from operating.mcp_server_results import _firewall

        # A stale permission catalog must not supply the read's timestamps.
        self.ask({"describe": AR}, FULL)
        original = ts._RAW_CATALOG[0][AR]
        with mock.patch.dict(original, captured_at="stale", synced_at=None), \
                mock.patch.object(ts, "_source_times", wraps=ts._source_times) as times:
            result = self.ask({"sql": f"SELECT count(*) FROM {AR} a "
                               f"JOIN {AR} b ON b.idcust=a.idcust "
                               'CROSS JOIN bc."purchaseOrders"'}, FULL)
        self.assertNotIn("error", result, result)
        times.assert_called_once()
        clocks = result["data_as_of"]
        self.assertEqual(clocks["read_from"], "primary")
        self.assertIsNotNone(clocks["as_of"])
        stamps = clocks["source_times"]
        self.assertEqual([v["relation"] for v in stamps], ["bc.purchaseOrders", AR])
        self.assertIsNone(stamps[0]["captured_at"])  # no group-wide capture stamp
        self.assertEqual(stamps[1]["captured_at"], "2026-12-10T10:00:00Z")
        for entry in stamps:
            self.assertIsNotNone(datetime.fromisoformat(entry["copied_at"]).tzinfo)
        # The client can receive either structuredContent or only the JSON text.
        value = _firewall(open_refs.Refs().sql(result), "plx.sql")
        payload = {"content": [{"type": "text", "text": json.dumps(value)}]}
        for envelope in (payload, dict(payload, structuredContent=value)):
            sent = tool_results.result_value(envelope)["data_as_of"]["source_times"]
            self.assertEqual(len(sent), 2)
            for entry, wire in zip(stamps, sent):
                self.assertEqual({key: v.get("untrusted_text") if isinstance(v, dict) else v
                                  for key, v in wire.items()}, entry)
            self.assertNotIn("bc-capture/", json.dumps(sent))

    def test_source_times_leave_refusals_masking_and_database_time_separate(self):
        with mock.patch.object(ts, "_source_times", side_effect=AssertionError):
            refused = self.ask({"sql": 'SELECT count(*) FROM bc."purchaseOrders"'}, OPS)
            self.assertEqual(refused["error"]["code"], "not_readable")
            plain = self.ask({"sql": "SELECT 1"}, OPS)
            self.assertNotIn("source_times", plain["data_as_of"])
        replay = {"read_from": "standby", "as_of": "2030-01-01T00:00:00Z",
                  "standby_lag_seconds": 3}
        with mock.patch.object(ts, "data_as_of", return_value=dict(replay)):
            got = self.ask({"sql": f"SELECT amtduehc FROM {AR} WHERE false"}, OPS)
        self.assertIn("amtduehc", got["source_withheld"][AR])
        self.assertEqual(got["row_count"], 0)
        clocks = got["data_as_of"]
        self.assertEqual({k: clocks[k] for k in replay}, replay)
        self.assertEqual([v["relation"] for v in clocks["source_times"]], [AR])

    def test_replay_hides_live_source_and_database_clocks(self):
        moment = "2020-01-01T00:00:00+00:00"
        with mock.patch.dict(os.environ, {ts.read_ceiling.CEILING_ENV: moment}):
            pg = mock.Mock()
            self.assertEqual(ts._source_times(pg, {AR: AR}), [])
            pg.execute.assert_not_called()
            self.assertIn("error", self.ask({"sql": f"SELECT * FROM {AR}"}, FULL))
            historical = self.ask({"sql": "SELECT 1"}, FULL)
            self.assertEqual(historical["as_of"], moment)
            self.assertNotIn("data_as_of", historical)
            self.assertNotIn("source_times", historical)

    def test_describe_matches_the_catalog_case_and_only_the_readable_guide(self):
        name = "bc.purchaseOrders"
        one = self.ask({"describe": name}, FULL)
        self.assertEqual(one["relation"], name)
        self.assertEqual(len(one["sample_rows"]), 2)
        self.assertEqual(len(one["main_tables"]), 1)
        self.assertTrue(one["main_tables"][0].startswith(name + ": "))
        self.assertIn("joins:", one["main_tables"][0])
        prefix = self.ask({"describe": "bc.purchaseOr"}, FULL)
        self.assertEqual(prefix["main_tables"], one["main_tables"])
        self.assertNotIn("sample_rows", prefix)
        self.assertNotIn("main_tables", self.ask({"describe": "bc.purchaseOr"}, OPS))
        denied = self.ask({"describe": name}, OPS)
        self.assertNotIn("main_tables", denied)
        self.assertEqual(denied["error"]["code"], "not_readable")

    def test_describe_keeps_withheld_columns_and_omits_unmatched_guides(self):
        with mock.patch.object(rs, "table_map", return_value={
                "sage": [(AR, "Receivables", ""), ("sage.ar_other", "Other", "")]}):
            one = self.ask({"describe": AR.upper()}, OPS)
            self.assertIn("amtduehc", one["source_withheld"][AR])
            self.assertEqual(one["main_tables"], [f"{AR}: Receivables"])
            prefix = self.ask({"describe": "sage.ar_"}, OPS)
            self.assertEqual(prefix["main_tables"], one["main_tables"])
        with mock.patch.object(rs, "table_map", return_value={}):
            self.assertNotIn("main_tables", self.ask({"describe": AR}, OPS))
            self.assertNotIn("main_tables", self.ask({"describe": "sage.ar_"}, OPS))

    def test_budgeted_merge_from_empty_copy_across_multiple_batches(self):
        import psycopg
        state = Path(self.tmp.name) / "empty"
        self.addCleanup(rs.sync, self.dsn, self.state, only=[AR], workers=1, pressure=0,
                        force=True)
        mirror(state / rs.MIRROR, {AR: []}, change=2)
        emptied, _ = rs.merge_only(self.dsn, state, 1000000)
        self.assertEqual((emptied[0].mode, emptied[0].deleted), ("merge", len(AR_ROWS)))
        mirror(state / rs.MIRROR, {AR: AR_ROWS}, change=3)
        with mock.patch.object(rs, "CHUNK", 5), mock.patch.object(rs, "_wait",
                                                                    wraps=rs._wait) as waits:
            result, _ = rs.merge_only(self.dsn, state, 1000000)
        self.assertEqual((result[0].mode, result[0].written), ("merge", 60), result)
        self.assertEqual(waits.call_count, 12)
        self.assertTrue(all(len(call.args) == 2 for call in waits.call_args_list))
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM raw_store.sage__ar_oblj")
                             .fetchone()[0], 60)

    def test_budgeted_merge_appends_multiple_batches_after_last_copy_key(self):
        import psycopg
        state = Path(self.tmp.name) / "appended"
        self.addCleanup(rs.sync, self.dsn, self.state, only=[AR], workers=1, pressure=0,
                        force=True)
        extra = [dict(AR_ROWS[1], _sage_pk=f"Z{n:02}", idcust="é") for n in range(15)]
        mirror(state / rs.MIRROR, {AR: AR_ROWS + extra}, change=2)
        with mock.patch.object(rs, "CHUNK", 5), mock.patch.object(rs, "DIGEST_PAGE", 7), \
                mock.patch.object(rs, "_wait", wraps=rs._wait) as waits:
            result, _ = rs.merge_only(self.dsn, state, 1000000)
        self.assertEqual((result[0].mode, result[0].written), ("merge", 15), result)
        self.assertEqual([len(call.args) for call in waits.call_args_list], [3] * 12 + [2] * 3)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM raw_store.sage__ar_oblj "
                                       "WHERE idcust='é'").fetchone()[0], 15)

    def test_budgeted_merge_orders_by_indexed_size_and_never_retires_or_builds(self):
        import psycopg
        state = Path(self.tmp.name) / "small"
        rows = [dict(r) for r in AR_ROWS]
        rows[3]["qtyinvc"] = "17"
        mirror(state / rs.MIRROR, {AR: rows, CREDIT: [{"id": "ca1", "customer": "new"}]},
               change=2)
        self.addCleanup(rs.sync, self.dsn, self.state, workers=1, pressure=0, force=True)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            sizes = dict(c.execute(
                "SELECT relation, pg_total_relation_size(to_regclass('raw_store.' || "
                "quote_ident(store_table))) FROM raw_store.relations"))
            first, second = sorted((AR, CREDIT), key=lambda k: (sizes[k], k))
            with mock.patch.object(rs, "_new_table", side_effect=AssertionError), \
                    mock.patch.object(rs, "_install_view", side_effect=AssertionError), \
                    mock.patch.object(rs, "_retire", side_effect=AssertionError), \
                    mock.patch.object(rs, "ensure_join_indexes", side_effect=AssertionError):
                budget = sizes[first] + sizes[second] - 1
                got, used = rs.merge_only(self.dsn, state, budget)
                self.assertEqual([(r.relation, r.mode) for r in got],
                                 [(first, "merge"), (second, "over_budget")], got)
                self.assertEqual(used, sizes[first])
                self.assertEqual(got[0].written, 1)
                self.assertTrue(rs._locked_relation(c, second))
                got, used = rs.merge_only(self.dsn, state, sizes[second], [second])
                self.assertEqual((got[0].mode, used), ("busy", 0))
                c.execute("SELECT pg_advisory_unlock_all()")
                got, used = rs.merge_only(self.dsn, state, sizes[second], [second, second])
                self.assertEqual([(r.mode, r.written) for r in got], [("merge", 1)])
                self.assertEqual(used, sizes[second])
                got, used = rs.merge_only(self.dsn, state, 1)
                self.assertEqual(([r.mode for r in got], used), (["unchanged"] * 2, 0))
            self.assertEqual(len(rs.catalog(c)), len(sizes))
            self.assertEqual(c.execute("SELECT count(*) FROM raw_store.sage__ar_oblj "
                                       "WHERE qtyinvc='17'").fetchone()[0], 1)

    def test_budgeted_merge_refuses_full_plans_stale_views_and_source_growth(self):
        import psycopg
        state = Path(self.tmp.name) / "growth"
        rows = [dict(r) for r in AR_ROWS]
        rows.append(dict(rows[3], _sage_pk="NEW", idcust="é" * 600000))
        mirror(state / rs.MIRROR, {AR: rows}, change=2)
        with self.assertRaises(rs.SyncError):
            rs.merge_only(self.dsn, state, 0)
        with self.assertRaises(rs.SyncError):
            rs.merge_only(self.dsn, state, 1, [AR, "bc-capture/bc/purchaseOrders"])
        with mock.patch.object(rs, "_plan", return_value="full"), \
                mock.patch.object(rs, "_merge_part", side_effect=AssertionError):
            got, used = rs.merge_only(self.dsn, state, 1000000)
            self.assertEqual((got[0].mode, used), ("requires_sync", 0))
        with mock.patch.object(rs, "VIEW_VERSION", "next"):
            got, used = rs.merge_only(self.dsn, state, 1000000)
            self.assertEqual((got[0].mode, used), ("requires_sync", 0))
        got, used = rs.merge_only(self.dsn, state, 1000000)
        self.assertEqual(got[0].mode, "over_budget", got)
        self.assertLessEqual(used, 1000000)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self.assertEqual(c.execute("SELECT rows, synced_change FROM raw_store.relations "
                                       "WHERE relation=%s", (AR,)).fetchone(), (60, 1))

    def test_budgeted_merge_rolls_back_a_new_mask_or_moving_mirror(self):
        import psycopg
        state = Path(self.tmp.name) / "moving"
        rows = [dict(r) for r in AR_ROWS]
        rows[4]["qtyinvc"] = "18"
        mirror(state / rs.MIRROR, {AR: rows}, change=2)
        with mock.patch.object(rs, "_masked", return_value=["new_column"]), \
                mock.patch.object(rs, "_install_view", side_effect=AssertionError):
            got, used = rs.merge_only(self.dsn, state, 1000000)
            self.assertEqual(got[0].mode, "requires_sync", got)
            self.assertGreater(used, 0)

        original = rs._write_hide_sets

        def advance(*args):
            original(*args)
            with sqlite3.connect(state / rs.MIRROR) as db:
                db.execute("UPDATE relation_change SET n=3")

        with mock.patch.object(rs, "_write_hide_sets", side_effect=advance):
            got, _ = rs.merge_only(self.dsn, state, 1000000)
            self.assertEqual(got[0].mode, "mirror_changed", got)
        with psycopg.connect(self.dsn, autocommit=True) as c:
            self.assertEqual(c.execute("SELECT synced_change FROM raw_store.relations "
                                       "WHERE relation=%s", (AR,)).fetchone()[0], 1)
            self.assertFalse(c.execute("SELECT 1 FROM raw_store.sage__ar_oblj "
                                       "WHERE qtyinvc='18'").fetchone())

    def test_a_sync_writes_only_what_changed_and_said_failures(self):
        rows = [dict(r) for r in AR_ROWS]
        rows[5]["amtduehc"] = "999.990"          # changed
        del rows[7]                              # gone from the mirror
        rows.append({"_sage_pk": "C99|IN99|1", "idcust": "C99", "amtduehc": "1.500",
                     "qtyinvc": "1"})            # new
        state = Path(self.tmp.name) / "second"
        mirror(state / rs.MIRROR, {AR: rows, CREDIT: [{"id": "ca1", "customer": "Acme"}],
                                   AUDIT: [{"id": "a1", "action": "login"}]}, change=2)
        try:
            got = {r.relation: r for r in rs.sync(self.dsn, state, workers=1, pressure=0)}
            self.assertEqual((got[AR].mode, got[AR].written, got[AR].deleted), ("merge", 2, 1))
            self.assertEqual(got[CREDIT].mode, "merge")
            self.assertEqual(got[CREDIT].written, 0)
            fin = self.cells(self.ask({"sql": f"SELECT amtduehc FROM {AR} WHERE "
                                              "_sage_pk = 'C6|IN6|1'"}, FULL))
            self.assertEqual(fin, [["999.990"]])
            # a row holding a column the relation's state does not name: that relation fails,
            # said, and its copy stays as it was
            bad = [dict(r) for r in rows] + [{"_sage_pk": "X", "idcust": "X", "amtduehc": "1",
                                               "qtyinvc": "1", "surprise": "?"}]
            mirror(state / rs.MIRROR, {AR: bad, CREDIT: [{"id": "ca1", "customer": "Acme"}],
                                       AUDIT: [{"id": "a1", "action": "login"}]}, change=3)
            failed = {r.relation: r for r in rs.sync(self.dsn, state, workers=1, pressure=0)}
            self.assertIn("surprise", failed[AR].error or "")
            again = self.ask({"sql": f"SELECT count(*) AS n FROM {AR}"}, FULL, owner=True)
            self.assertEqual(str(self.cells(again)[0][0]), "60")
        finally:
            rs.sync(self.dsn, self.state, workers=1, pressure=0, force=True)

    def test_a_large_relation_is_copied_and_merged_in_key_ranges_every_row_once(self):
        import psycopg
        with sqlite3.connect(self.state / rs.MIRROR) as m:
            m.row_factory = sqlite3.Row
            ranges = rs.key_ranges(m, AR, 4)
            self.assertGreater(len(ranges), 1)
            seen = [r["key_json"] for lo, hi in ranges
                    for r in rs.mirror_rows(m, AR, chunk=7, lo=lo, hi=hi)]
        self.assertEqual(sorted(seen), sorted(_key(AR, r) for r in AR_ROWS))
        self.assertEqual(len(seen), len(set(seen)))
        with psycopg.connect(self.dsn, autocommit=True) as c:   # markings moved: whole copy
            c.execute(f"UPDATE {rs.STORE}.relations SET marks_digest = 'old' "
                      "WHERE relation = %s", (AR,))
        got = {r.relation: r for r in rs.sync(self.dsn, self.state, workers=2, pressure=0,
                                              split_rows=10, part_rows=15)}
        self.assertEqual((got[AR].mode, got[AR].rows, got[AR].error), ("full", 60, None))
        merged = {r.relation: r for r in rs.sync(self.dsn, self.state, workers=2, pressure=0,
                                                 force=True, split_rows=10, part_rows=15)}
        self.assertEqual((merged[AR].mode, merged[AR].rows, merged[AR].written),
                         ("merge", 60, 0))
        staff = self.cells(self.ask({"sql": f"SELECT amtduehc FROM {AR}"}, OPS))
        self.assertEqual((len(staff), {r[0] for r in staff}), (59, {None}))
        owner = self.ask({"sql": f"SELECT count(*) AS n FROM {AR}"}, FULL, owner=True)
        self.assertEqual(str(self.cells(owner)[0][0]), "60")

    def test_a_copy_without_its_key_is_copied_whole_again(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(f"TRUNCATE {rs.STORE}.portal__app_audit_log")
            name = c.execute("SELECT conname FROM pg_constraint WHERE conrelid = "
                             f"'{rs.STORE}.portal__app_audit_log'::regclass AND contype = 'p'"
                             ).fetchone()[0]
            c.execute(f"ALTER TABLE {rs.STORE}.portal__app_audit_log DROP CONSTRAINT {name}")
        got = {r.relation: r for r in rs.sync(self.dsn, self.state, workers=1, pressure=0)}
        self.assertEqual((got[AUDIT].mode, got[AUDIT].rows), ("full", 1))
        owner = self.ask({"sql": "SELECT count(*) AS n FROM portal.app_audit_log"}, FULL,
                         owner=True)
        self.assertEqual(str(self.cells(owner)[0][0]), "1")

    def test_join_window_distinguishes_an_idle_xid_from_a_writer_and_a_cursor(self):
        import psycopg
        table = "sage__ar_oblj"
        with psycopg.connect(self.dsn) as stream, \
                psycopg.connect(self.dsn, autocommit=True) as check:
            stream.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            stream.execute("SELECT pg_current_xact_id()").fetchone()
            self.assertFalse(rs._join_index_blocked(check, table, 0.0))
            stream.execute("LOCK TABLE raw_store.portal__app_audit_log IN ROW EXCLUSIVE MODE")
            self.assertFalse(rs._join_index_blocked(check, table, 0.0))
            stream.execute("LOCK TABLE raw_store.sage__ar_oblj IN ROW EXCLUSIVE MODE")
            self.assertTrue(rs._join_index_blocked(check, table, 0.0))
            stream.rollback()
            stream.execute("DECLARE snapshot_test CURSOR FOR SELECT _key FROM "
                           "raw_store.portal__app_audit_log")
            stream.execute("FETCH 1 FROM snapshot_test")
            check.execute("SELECT pg_sleep(1.1)")
            self.assertTrue(rs._join_index_blocked(check, table, 1.0))

            def release(seconds):
                self.assertEqual(seconds, rs.LOCK_TIMEOUT_MS / 1000)
                self.assertEqual(check.info.transaction_status, psycopg.pq.TransactionStatus.IDLE)
                stream.rollback()

            with mock.patch.object(rs.time, "sleep", side_effect=release) as wait:
                self.assertTrue(rs._JoinWindow(10.0).ready(check, table))
                wait.assert_called_once()

    def test_only_interrupted_in_place_join_indexes_are_owned_and_cleanup_is_bounded(self):
        import psycopg
        table = "join_retry"
        usable = [("a",)]
        with psycopg.connect(self.dsn, autocommit=True) as pg:
            pg.execute("CREATE TABLE raw_store.join_retry (a integer, b integer)")
            for suffix, unique, spec in (
                    ("12345678_j", "", "(a)"), ("12345678_j0", "", "(a)"),
                    ("custom", "", "(a)"), ("12345679_j", "", "(b)"),
                    ("12345680_j", "UNIQUE", "(a)"), ("12345681_j", "", "(a) WHERE a > 0"),
                    ("12345682_j", "", "(a) INCLUDE (b)"), ("12345683_j", "", "((a + 1))")):
                pg.execute(f"CREATE {unique} INDEX join_retry_{suffix} ON raw_store.join_retry "
                           f"{spec}")
            pg.execute("UPDATE pg_index SET indisvalid = false WHERE indrelid = "
                       "'raw_store.join_retry'::regclass")
            self.assertEqual(rs._indexed(pg, table, usable), (set(), ["join_retry_12345678_j"]))
            before = pg.execute("SHOW lock_timeout").fetchone()
            with psycopg.connect(self.dsn) as other:
                other.execute("LOCK TABLE raw_store.join_retry IN SHARE UPDATE EXCLUSIVE MODE")
                # A missing cleanup limit fails the test via the statement timeout.
                pg.execute("SET statement_timeout = '10s'")
                with self.assertRaises(psycopg.errors.LockNotAvailable):
                    rs._retry_join_index(pg, AR, table, usable, ("a",), None)
                self.assertEqual(pg.execute("SHOW lock_timeout").fetchone(), before)
                self.assertTrue(rs._locked_relation(other, AR))
                busy = rs._retry_join_index(pg, AR, table, usable, ("a",), None)
                self.assertIn("busy", busy.error)
            self.assertEqual(rs._indexed(pg, table, usable)[1], ["join_retry_12345678_j"])
            self.assertIsNone(rs._retry_join_index(pg, AR, table, usable, ("a",), None).error)
            self.assertEqual(rs._indexed(pg, table, usable), ({("a",)}, []))
            self.assertEqual(pg.execute("SELECT count(*) FROM pg_index WHERE indrelid = "
                                        "'raw_store.join_retry'::regclass AND NOT indisvalid"
                                        ).fetchone(), (7,))

    def test_the_maps_joins_are_indexed_where_an_index_serves_them_and_said_where_not(self):
        """Each join the map tells the model to use is indexed on the copy (a copy made
        before the map named it: in place, CONCURRENTLY; a build that stopped half way:
        dropped and built again); a join on a column some row withholds is said, never
        built for nothing; the owner's lookup by the key reads the copy by its index."""
        import psycopg
        doc = {"about": "fixture", "systems": {"sage": [[AR, "receivables", (
            f"{AR}.idcust = sage.ar_customer.idcust; "
            f"{AR} (amtduehc) = sage.ar_customer (amount)")]]}}
        path = Path(self.tmp.name) / "map.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        table = f"{rs.STORE}.sage__ar_oblj"

        def joined(c):
            return {tuple(cols): valid for valid, cols in c.execute(
                "SELECT i.indisvalid, array(SELECT a.attname::text FROM unnest(i.indkey) n "
                "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = n) "
                "FROM pg_index i WHERE i.indrelid = %s::regclass", (table,)).fetchall()}
        with mock.patch.object(rs, "MAP_FILE", path):
            got = rs.ensure_join_indexes(self.dsn)
            with psycopg.connect(self.dsn, autocommit=True) as c:
                self.assertTrue(joined(c).get(("idcust",)))
                self.assertNotIn(("amtduehc",), joined(c))
                # a build that stopped half way: invalid, then dropped and built again
                c.execute("UPDATE pg_index SET indisvalid = false WHERE indrelid = "
                          "%s::regclass AND indkey::text = (SELECT attnum::text FROM "
                          "pg_attribute WHERE attrelid = %s::regclass AND attname = "
                          "'idcust')", (table, table))
                self.assertFalse(joined(c)[("idcust",)])
            again = rs.ensure_join_indexes(self.dsn)
            with psycopg.connect(self.dsn, autocommit=True) as c:
                self.assertEqual(joined(c).get(("idcust",)), True)
                self.assertEqual(sum(1 for (n,) in c.execute(
                    "SELECT count(*) FROM pg_index WHERE indrelid = %s::regclass AND NOT "
                    "indisvalid", (table,)).fetchall() if n), 0)
            # nothing left to build: a run says only the join no index serves
            third = rs.ensure_join_indexes(self.dsn)
        for run in (got, again):
            built = [r for r in run if r.mode == "index"]
            self.assertEqual([(r.relation, r.error) for r in built], [(AR, None)])
            self.assertIn("idcust", built[0].note)
        said = [r for r in third if r.relation == AR]
        self.assertEqual([(r.mode, r.error) for r in said], [("join_unindexed", None)])
        self.assertIn("amtduehc: withheld from some reader", said[0].note)
        # the owner's lookup through the view reads the copy by the join's index
        with psycopg.connect(self.dsn, autocommit=True) as c, c.transaction():
            c.execute("SELECT set_config('plx.raw_read', %s, true), set_config("
                      "'plx.raw_whole', 'on', true), set_config('plx.raw_owner', 'on', true), "
                      "set_config('enable_seqscan', 'off', true)", (json.dumps([AR]),))
            plan = "\n".join(r[0] for r in c.execute(
                f"EXPLAIN SELECT * FROM {AR} WHERE idcust = 'C7  '").fetchall())
            self.assertRegex(plan, r"Index Scan using \S+_j on sage__ar_oblj")
            # and only that row, staff's reads unchanged by an index (the door is the view's)
            n = c.execute(f"SELECT count(*) FROM {AR} WHERE idcust = 'C7  '").fetchone()[0]
            self.assertEqual(n, 1)
        staff = self.cells(self.ask({"sql": f"SELECT idcust, amtduehc FROM {AR} "
                                            "WHERE idcust = 'C7  '"}, OPS))
        self.assertEqual(staff, [["C7  ", None]])

    def test_a_read_plans_its_cursor_for_every_row(self):
        """plx.sql reads every row of a result through one cursor: it is planned for all of
        them, never the first tenth a cursor is planned for by default."""
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            cols, rows, _stopped, _profile = ts.scoped_read(c, None, lambda p: ts._fetch(
                p, "SELECT current_setting('cursor_tuple_fraction') AS f"), 30, as_role=False,
                extra={"plx.raw_read": "[]"})
            self.assertEqual((cols, rows.held()), (["f"], [["1"]]))

    def test_a_copy_never_waits_inside_a_transaction(self):
        """Every pause of a copy and a merge (WAL rate, standby lag, pressure) is taken with
        each of its connections idle: no transaction pins the live database's xmin."""
        import psycopg
        states = []
        real = rs._wait

        def watched(written, *connections):
            states.append([c.info.transaction_status for c in connections if c is not None])
            return real(written, *connections)
        with mock.patch.object(rs, "_wait", watched), mock.patch.object(rs, "CHUNK", 7), \
                mock.patch.object(rs, "DIGEST_PAGE", 5), \
                psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(f"UPDATE {rs.STORE}.relations SET marks_digest = 'old' WHERE relation = %s",
                      (AR,))
            # in this process (a pool's workers would wait unseen): a whole copy, a merge
            m = sqlite3.connect(self.state / rs.MIRROR)
            m.row_factory = sqlite3.Row
            source = next(x for x in rs.sources(m) if x.relation == AR)
            m.close()
            dirs = (str(self.state),)
            full = rs.sync_relation(self.dsn, self.state / rs.MIRROR, source, dirs)
            merged = rs.sync_relation(self.dsn, self.state / rs.MIRROR, source, dirs, True)
        self.assertEqual((full.mode, full.rows, full.error), ("full", 60, None))
        self.assertEqual((merged.mode, merged.rows, merged.error), ("merge", 60, None))
        idle = psycopg.pq.TransactionStatus.IDLE
        self.assertGreater(len(states), 10)
        self.assertTrue(all(s == idle for got in states for s in got), states)
        # and a wait asked for inside an open transaction is refused, never taken
        with psycopg.connect(self.dsn) as c, c.transaction():
            c.execute("SELECT 1")
            with self.assertRaises(rs.SyncError):
                real(1, c)

    def test_a_relation_another_run_holds_is_skipped_said(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute("SELECT pg_advisory_lock(%s, hashtext(%s))", (rs.LOCK_SPACE, AR))
            got = {r.relation: r for r in rs.sync(self.dsn, self.state, workers=1,
                                                  pressure=0, force=True)}
        self.assertEqual(got[AR].mode, "busy")
        self.assertEqual(got[CREDIT].mode, "merge")

    def test_a_copy_marked_under_other_markings_is_refused_to_staff_until_synced(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            c.execute(f"UPDATE {rs.STORE}.relations SET marks_digest = 'old' "
                      "WHERE relation = %s", (AR,))
        try:
            out = self.ask({"sql": f"SELECT idcust FROM {AR}"}, OPS)
            self.assertEqual(out["error"]["code"], "not_readable")
            self.assertIn("marked", out["error"]["message"])
            # a full reader reads every cell anyway: no marking decides anything for them
            self.assertNotIn("error", self.ask({"sql": f"SELECT idcust FROM {AR}"}, FULL,
                                               owner=True))
        finally:
            with psycopg.connect(self.dsn, autocommit=True) as c:
                c.execute(f"UPDATE {rs.STORE}.relations SET marks_digest = %s WHERE "
                          "relation = %s", (rs.current_digest(AR, COLUMNS[AR], ()), AR))


class JoinRetry(unittest.TestCase):
    def test_pressure_and_blockers_share_elapsed_time_across_candidates(self):
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        pg = mock.Mock()
        pg.execute.return_value.fetchall.return_value = [
            (name, "t", ["a"], []) for name in (AR, CREDIT, AUDIT)]
        with mock.patch("operating.pg.pool.connect", return_value=pg), \
                mock.patch.object(rs, "_tablespace", return_value=None), \
                mock.patch.object(rs, "join_indexes", return_value=([("a",)], [])), \
                mock.patch.object(rs, "_indexed", return_value=(set(), ["t_12345678_j"])), \
                mock.patch.object(rs, "_retry_join_index", return_value=None) as retry, \
                mock.patch.object(rs, "_PRESSURE", [50.0]), \
                mock.patch.object(rs, "_pressure_ok", side_effect=[False, True, True, True]), \
                mock.patch.object(rs, "LOCK_TRIES", 4), \
                mock.patch.object(rs, "yield_to_box", wraps=rs.yield_to_box) as pace, \
                mock.patch.object(rs.time, "monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(rs.time, "sleep", side_effect=sleep) as waits, \
                mock.patch.object(rs, "_join_index_blocked", side_effect=[
                    True, True, True, True, False]) as probe:
            results = rs.ensure_join_indexes("fixture")
        self.assertEqual(waits.call_args_list, [mock.call(5.0), mock.call(2.0), mock.call(1.0)])
        self.assertEqual(probe.call_count, 5)
        self.assertEqual(pace.call_count, 3)
        retry.assert_called_once_with(pg, AUDIT, "t", [("a",)], ("a",), None)
        self.assertEqual([(r.relation, r.mode) for r in results], [(AR, "index"), (CREDIT, "index")])
        self.assertTrue(all("deferred" in r.error for r in results))
        pg.close.assert_called_once()

    def test_pressure_exhausts_remaining_time_without_cleanup_or_probe(self):
        now = [0.0]

        def slow_sleep(seconds):
            now[0] += seconds + 0.5

        with mock.patch.object(rs, "_PRESSURE", [50.0]), \
                mock.patch.object(rs, "_pressure_ok", return_value=False), \
                mock.patch.object(rs.time, "monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(rs.time, "sleep", side_effect=slow_sleep) as wait:
            pg = mock.Mock()
            window = rs._JoinWindow(6.0)
            self.assertFalse(window.ready(pg, "first"))
            self.assertFalse(window.ready(pg, "next"))
            self.assertEqual(window.remaining, 0)
            self.assertEqual(wait.call_args_list, [mock.call(5.0), mock.call(0.5)])
            pg.execute.assert_not_called()

    def test_failed_build_bytes_are_charged_once_and_cleanup_failure_stops_the_table(self):
        for cleanup in (False, True):
            with self.subTest(cleanup=cleanup):
                pg = mock.Mock()
                statements = []

                def execute(sql, *args):
                    statements.append(sql)
                    if "FROM pg_stat_activity" in sql:
                        return mock.Mock(fetchone=lambda: (False,))
                    if sql.startswith("SELECT relation,"):
                        return mock.Mock(fetchall=lambda: [(AR, "t", ["a", "b"], [])])
                    if sql.startswith(("CREATE INDEX", "DROP INDEX")):
                        raise TimeoutError("never echo this")
                    if sql.startswith("SELECT pg_relation_size"):
                        return mock.Mock(fetchone=lambda: (12345,))
                    return mock.Mock(fetchone=lambda: (True,))

                pg.execute.side_effect = execute
                with mock.patch("operating.pg.pool.connect", return_value=pg), \
                        mock.patch.object(rs, "_tablespace", return_value=None), \
                        mock.patch.object(rs, "join_indexes", return_value=([("a",), ("b",)], [])), \
                        mock.patch.object(rs, "_indexed", return_value=(
                            set(), ["t_12345678_j"] if cleanup else [])), \
                        mock.patch.object(rs, "yield_to_box") as pace:
                    results = rs.ensure_join_indexes("fixture")
                self.assertEqual(len(results), 1)
                self.assertIn("TimeoutError", results[0].error)
                self.assertNotIn("never echo", results[0].error)
                self.assertEqual(sum(s.startswith("CREATE INDEX") for s in statements),
                                 0 if cleanup else 1)
                preflight = mock.call(pressure_deadline=mock.ANY)
                self.assertEqual(pace.call_args_list, [preflight] if cleanup
                                 else [preflight, mock.call(12345)])
                self.assertIn("RESET lock_timeout", statements)
                self.assertTrue(statements[-1].startswith("SELECT pg_advisory_unlock"))


class WalRate(unittest.TestCase):

    def test_incremental_run_paces_all_utf8_bytes_even_on_its_last_batch(self):
        original = rs._RATE.copy()
        with mock.patch.dict(os.environ, {rs.WAL_MB_ENV: "0.125"}), \
                mock.patch.object(rs.time, "sleep") as sleep, \
                mock.patch.object(rs.time, "monotonic", return_value=10.0), \
                mock.patch.object(rs, "standby_lag_mb", return_value=0) as lag, \
                rs._incremental_rate("fixture", Path(".")):
            admission = rs._Admission(10 << 20)
            list(admission.rows([{"row_json": "é" * (4 << 20), "key_json": "k"}]))
            admission.wait()
            self.assertEqual(rs._RATE["bytes"], (8 << 20) + 1)
            sleep.assert_called_once_with(((8 << 20) + 1) / (0.125 * (1 << 20)))
            lag.assert_called_once()
        self.assertEqual(rs._RATE, original)

    def test_a_copy_keeps_its_wal_rate_and_waits_on_a_lagging_standby(self):
        import os
        from unittest import mock
        rs._RATE.update(mbps=1.0, since=0.0, bytes=0, dsn=None, pg=None)
        slept = []
        with mock.patch.object(rs.time, "sleep", slept.append), \
                mock.patch.object(rs, "standby_lag_mb", side_effect=[4096.0, 4096.0, 10.0]), \
                mock.patch.dict(os.environ, {rs.LAG_MB_ENV: "1024"}):
            rs.yield_to_box(3 << 20)     # 3 MB at 1 MB/s: about 3 s owed, then two lag waits
        self.assertGreater(slept[0], 2.5)
        self.assertEqual(slept[1:], [15.0, 15.0])
        rs._RATE.update(mbps=0.0, since=0.0, bytes=0)

    def test_a_copy_never_goes_on_while_the_standby_stays_behind(self):
        import os
        from unittest import mock
        rs._RATE.update(mbps=1000.0, since=0.0, bytes=0, dsn=None, pg=None)
        behind = [4096.0] * 500 + [10.0]     # over two hours behind, then caught up
        slept = []
        with mock.patch.object(rs.time, "sleep", slept.append), \
                mock.patch.object(rs, "standby_lag_mb", side_effect=behind), \
                mock.patch.dict(os.environ, {rs.LAG_MB_ENV: "1024"}), \
                self.assertLogs("operating.pg.raw_sources", "ERROR") as said:
            rs.yield_to_box(1)
        self.assertEqual(sum(1 for x in slept if x == 15.0), 500)   # waited it out, never cut
        self.assertEqual(len(said.records), 2)                        # one error an hour
        rs._RATE.update(mbps=0.0, since=0.0, bytes=0)

    def test_a_wait_over_an_hour_reaches_the_ops_alarm_and_clears_when_the_copy_goes_on(self):
        import datetime as _dt
        import os
        from unittest import mock
        from operating import ops_alarms, ops_alarms_raw_sources as alarm
        with tempfile.TemporaryDirectory() as state:
            seen = []

            def lagging():   # while it waits: what the alarm reads, as if an hour on
                if len(seen) < 2:
                    now = _dt.datetime.now(_dt.timezone.utc)
                    for f in (Path(state) / alarm.DIR).glob("lag-wait-*.json"):
                        doc = json.loads(f.read_text())
                        doc["since"] = (now - _dt.timedelta(minutes=61)).isoformat()
                        f.write_text(json.dumps(doc))
                    seen.append(alarm.lag_wait_check(Path(state), now))
                    return 4096.0
                return 10.0
            rs._RATE.update(mbps=1000.0, since=0.0, bytes=0, dsn=None, pg=None, state=state)
            with mock.patch.object(rs.time, "sleep", lambda s: None), \
                    mock.patch.object(rs, "standby_lag_mb", side_effect=lagging), \
                    mock.patch.dict(os.environ, {rs.LAG_MB_ENV: "1024"}):
                rs.yield_to_box(1)
            rs._RATE.update(mbps=0.0, since=0.0, bytes=0, state=None)
            self.assertIsNone(seen[0])                     # nothing written before the 1st poll
            self.assertEqual(seen[1]["state"], "breach", seen[1])  # waiting > 1 h: a breach
            self.assertEqual(seen[1]["name"], alarm.NAME)
            self.assertIn(alarm.NAME, ops_alarms.LABELS)
            now = _dt.datetime.now(_dt.timezone.utc)
            self.assertEqual(alarm.lag_wait_check(Path(state), now)["state"], "ok")   # went on
            # a file its process left behind is no wait; an unreadable one is said
            folder = Path(state) / alarm.DIR
            old = (now - _dt.timedelta(hours=3)).isoformat()
            (folder / "lag-wait-1.json").write_text(json.dumps(
                {"since": old, "seen": old, "lag_mb": 9000}))
            self.assertEqual(alarm.lag_wait_check(Path(state), now)["state"], "ok")
            (folder / "lag-wait-2.json").write_text("{")
            self.assertEqual(alarm.lag_wait_check(Path(state), now)["state"], "breach")

    def test_standby_lag_reads_the_shippers_replay_against_the_primary(self):
        import json as _json
        import os
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            Path(d, "status.json").write_text(_json.dumps({"replay_lsn": "A0/0"}))
            pg = mock.Mock(closed=False)
            pg.execute.return_value.fetchone.return_value = ("A0/40000000",)
            rs._RATE.update(dsn="x", pg=pg)
            with mock.patch.dict(os.environ, {rs.WAL_STATUS_ENV: f"{d}/*.json"}):
                self.assertEqual(rs.standby_lag_mb(), 1024.0)
            with mock.patch.dict(os.environ, {rs.WAL_STATUS_ENV: f"{d}/none-*.json"}):
                self.assertIsNone(rs.standby_lag_mb())
        rs._RATE.update(dsn=None, pg=None)


class Names(unittest.TestCase):

    def test_unknown_mirror_schema_and_long_names_fail_closed(self):
        with self.assertRaises(rs.SyncError):
            rs.pg_names("bc.customers")
        with self.assertRaises(rs.SyncError):
            rs.pg_names("sage." + "x" * 70)
        self.assertEqual(rs.pg_names("silver.inventory_items"),
                         ("filemaker", "inventory_items", "filemaker__inventory_items"))

    def test_a_withheld_key_column_withholds_the_rows_key_too(self):
        ddl = rs.view_ddl("sage.x", ["id", "amt"], ["finance"], {"id", "amt"}, ["id"])
        self.assertIn("THEN t._key END AS _key", ddl)
        plain = rs.view_ddl("sage.x", ["id", "amt"], ["finance"], {"amt"}, ["id"])
        self.assertNotIn("END AS _key", plain)

    def test_the_maps_joins_read_as_keys_and_a_join_that_does_not_fails_loudly(self):
        keys = rs.join_keys()
        self.assertEqual(keys["sage.ap_ibd"], [("cntbtch", "cntitem")])
        self.assertIn(("purchase_order_id",), keys["portal.app_purchase_order_line"])
        self.assertIn(("assembly_order_id",), keys["portal.app_manufacturing_order_line"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "map.json"
            for joins in ("sage.po_porl.porhseq ~ po_header.porhseq",
                          "sage.ap_ibd (cntbtch, cntitem) = ap_ibh (cntbtch)",
                          "po_porl porhseq = po_header.porhseq"):
                path.write_text(json.dumps({"systems": {"sage": [[
                    "sage.po_header", "purchase orders", joins]]}}), encoding="utf-8")
                with mock.patch.object(rs, "MAP_FILE", path), \
                        self.assertRaises(ValueError, msg=joins):
                    rs.join_keys()

    def test_named_reads_qualified_copies_only(self):
        known = {"sage.ar_obl": {}, "portal.batches": {}}
        self.assertEqual(rs.named("SELECT * FROM sage.ar_obl a JOIN portal.\"batches\" b "
                                  "ON true JOIN batches c ON true", known),
                         ["portal.batches", "sage.ar_obl"])
        self.assertEqual(ts._referenced_views("SELECT * FROM portal.batches", {"batches"}), [])


if __name__ == "__main__":
    unittest.main()
