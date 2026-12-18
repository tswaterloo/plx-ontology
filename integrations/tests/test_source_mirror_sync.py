"""Mirror completeness (09 L1): full sync of every served relation, resumable
paging, Retry-After, key-only absence scans, batch citation resolve, SQL-side
filters, lineage and per-relation completeness counts.

Every test runs the real ``WorkbenchReadApiClient`` over the injected fake
Workbench transport of ``test_source_mirror`` (no network); the fake mirrors
Portal's keyset paging (petralabx/plx-customer-portal
services/workbench-api/src/core/query.mjs).
"""

import contextlib
import io
import json
import re
from hashlib import sha256
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from integrations.http import SourceHttpError, SourceUnavailable, get_json, retry_after_seconds
from integrations.source_mirror import (AudienceMap, SourceMirror, full_coverage_probe,
                                        load_ingest_config, make_citation)
from ontology.core import Actor
from integrations.source_mirror_query import _matches, _sql_prefilter, mirror_options
from integrations.source_mirror_rules import LINEAGES, MAX_ROWS_PER_RELATION_CAP
from integrations.source_mirror_values import MirrorError
from integrations.tests.test_source_mirror import (ALL, BASE, KEY, OPS, OUTSIDER, FakeWorkbench,
    MirrorTestCase)
from integrations.capture_store import wal_bytes
from integrations.workbench_read_api import WorkbenchReadApiClient


def generated_relation(fake, name, count, *, since=True, start=0):
    """Add a relation with ``count`` rows (id, code, qty, updated_at) to the fake."""
    columns = ["id", "code", "qty", "updated_at"]
    fake.catalog[name] = {"columns": columns, "key": ["id"], "domain": "orders",
                          "since": ({"column": "updated_at", "mode": "timestamptz"}
                                    if since else None)}
    fake.tables[name] = [{"id": start + index, "code": f"C-{start + index}",
                          "qty": str(index % 7), "updated_at": "2026-09-28T00:00:00Z"}
                         for index in range(count)]


class ScriptedFake(FakeWorkbench):
    """The fake Workbench plus scripted row-request failures and a request log."""

    def __init__(self):
        super().__init__()
        self.row_errors = []      # exceptions raised by the next row requests, in order
        self.fail_after = {}      # relation -> row requests allowed before failing
        self.timeout_above = None  # statement-timeout for limit above this
        self.reject_cursors = set()
        self.unhealthy_after = {}  # relation -> row requests after which health fails
        self.queries = []

    def __call__(self, url, headers, *, max_bytes):
        parts = urlsplit(url)
        if parts.path.endswith("/rows"):
            query = parse_qs(parts.query)
            name = parts.path.split("/")[3]
            self.queries.append((name, query))
            if self.row_errors:
                raise self.row_errors.pop(0)
            if name in self.fail_after:
                if self.fail_after[name] <= 0:
                    raise RuntimeError("connection reset")
                self.fail_after[name] -= 1
            if (self.timeout_above is not None and
                    int(query["limit"][0]) > self.timeout_above):
                raise SourceHttpError("read-only source GET failed: HTTPError", status=503,
                                      error_code="statement-timeout")
            if query.get("cursor", [None])[0] in self.reject_cursors:
                # Rejected once (e.g. a key change upstream), accepted when re-read.
                self.reject_cursors.discard(query["cursor"][0])
                raise SourceHttpError("read-only source GET failed: HTTPError", status=400,
                                      error_code="invalid-cursor")
            result = super().__call__(url, headers, max_bytes=max_bytes)
            if name in self.unhealthy_after:
                self.unhealthy_after[name] -= 1
                if self.unhealthy_after[name] <= 0:
                    del self.unhealthy_after[name]
                    self.healthy = False
            return result
        return super().__call__(url, headers, max_bytes=max_bytes)

    def queries_for(self, name):
        return [query for relation, query in self.queries if relation == name]


class SyncTestCase(MirrorTestCase):
    def setUp(self):
        super().setUp()
        self.fake = ScriptedFake()
        self.sleeps = []

    def mirror(self, audience=None, **options):
        client = WorkbenchReadApiClient(BASE, KEY, fetch=self.fake)
        options.setdefault("sleep", self.sleeps.append)
        options.setdefault("retry_delay_seconds", 0)
        mirror = SourceMirror(self.path, client, ALL if audience is None else audience,
                              clock=self.clock, **options)
        self.addCleanup(mirror.close)
        return mirror

    def covered(self, mirror, name):
        return {item["relation"]: item for item in mirror.coverage(OPS)["relations"]}[name]

    def db(self):
        connection = sqlite3.connect(str(self.path))
        self.addCleanup(connection.close)
        return connection


class FullSyncTests(SyncTestCase):
    def test_degraded_api_syncs_the_rest_and_names_the_relation_it_stopped_serving(self):
        """Live 2026-10-06: health ``ok`` false listing relations the API no longer serves.
        The others sync; a listed relation the catalog still shows fails as
        ``relation_unavailable`` on its first 404, never retried and never an outage."""
        generated_relation(self.fake, "public.gen_ok", 3)
        generated_relation(self.fake, "public.gen_gone", 3)
        gone_reads = []

        def fetch(url, headers, *, max_bytes):
            path = urlsplit(url).path
            if path == "/v1/relations/public.gen_gone/rows":
                gone_reads.append(url)
                raise SourceHttpError("read-only source GET failed: HTTPError", status=404,
                                      error_code="relation-unavailable")
            packet = self.fake(url, headers, max_bytes=max_bytes)
            if path == "/v1/health":
                packet.update(ok=False, unavailable=[{"name": "public.gen_gone",
                                                      "reason": "relation not found"}])
            return packet

        mirror = SourceMirror(self.path, WorkbenchReadApiClient(BASE, KEY, fetch=fetch), ALL,
                              clock=self.clock, sleep=self.sleeps.append,
                              retry_delay_seconds=0)
        self.addCleanup(mirror.close)
        runs = {run["relation"]: run for run in mirror.sync(
            OPS, relations=["public.gen_ok", "public.gen_gone"])["runs"]}
        self.assertEqual(runs["public.gen_ok"]["outcome"], "captured")
        self.assertEqual(runs["public.gen_gone"]["outcome"], "failed")
        self.assertTrue(runs["public.gen_gone"]["error"].startswith(
            "relation_unavailable: workbench API relation public.gen_gone unavailable"),
            runs["public.gen_gone"]["error"])
        self.assertEqual((len(gone_reads), self.sleeps), (1, []))

    def test_sync_captures_every_served_relation_with_counts(self):
        for index in range(40):
            generated_relation(self.fake, f"public.gen_rel_{index:02d}", index * 3 + 1)
        self.fake.catalog["public.not_served"] = {"columns": ["id"], "key": None,
                                                  "domain": "orders", "since": None}
        self.fake.tables["public.not_served"] = []
        # The audience's exact and family denials are what the served set leaves out
        # (2026-12-04: capture every served relation but the internal plumbing).
        generated_relation(self.fake, "public.gen_secret", 2)
        generated_relation(self.fake, "public.gen_plumbing_a", 2)
        audience = {**ALL, "public.gen_secret": [], "public.gen_plumbing_*": []}
        mirror = self.mirror(audience, page_size=4)
        report = mirror.sync(OPS)
        self.assertEqual(report["not_served"], ["public.not_served"])
        for name in ("public.gen_secret", "public.gen_plumbing_a"):
            self.assertEqual(self.fake.queries_for(name), [], name)
            del self.fake.catalog[name], self.fake.tables[name]
        coverage = report["coverage"]
        served = [name for name, entry in self.fake.catalog.items() if entry["key"]]
        self.assertEqual(coverage["catalog_relation_count"], len(self.fake.catalog))
        self.assertEqual(coverage["served_relation_count"], len(served))
        self.assertEqual(coverage["unavailable_relation_count"], 1)
        self.assertEqual(coverage["complete_relation_count"], len(served))
        self.assertTrue(coverage["all_served_complete"])
        by_name = {item["relation"]: item for item in coverage["relations"]}
        for name in served:
            self.assertEqual(by_name[name]["rows_current"], len(self.fake.tables[name]), name)
            self.assertTrue(by_name[name]["complete"], name)
            self.assertIsNone(by_name[name]["sync_in_progress"])
        # Paging: 40 rows at 4 per page is 10 pages for gen_rel_13.
        self.assertEqual(by_name["public.gen_rel_13"]["latest_capture"]["pages"], 10)
        self.assertEqual(len(self.fake.queries_for("public.gen_rel_13")), 10)
        # never held and not served: listed, not run (no unit, no failure every cycle)
        self.assertEqual({run["outcome"] for run in report["runs"]}, {"captured"})
        self.assertFalse(by_name["public.not_served"]["served"])
        self.assertFalse(coverage["atomic_upstream_snapshot"])
        self.assertFalse(coverage["deletions_proven"])
        # A second sync refreshes incrementally where since allows.
        self.clock.advance(60)
        modes = {run["relation"]: run["mode"] for run in mirror.sync(OPS)["runs"]
                 if run["outcome"] == "captured"}
        self.assertEqual(modes["public.gen_rel_05"], "incremental")
        self.assertEqual(modes["public.customer"], "full_traversal")
        # full=True forces full traversals everywhere.
        modes = {run["mode"] for run in mirror.sync(OPS, full=True)["runs"]
                 if run["outcome"] == "captured"}
        self.assertEqual(modes, {"full_traversal"})
        # A held relation the catalog stops serving still runs: its own failed run.
        self.fake.catalog["public.gen_rel_05"]["unavailable"] = "no usable pagination key"
        report = mirror.sync(OPS)
        runs = {run["relation"]: run["outcome"] for run in report["runs"]}
        self.assertEqual(runs["public.gen_rel_05"], "unavailable")
        self.assertEqual(report["not_served"], ["public.not_served"])

    def test_shipped_audience_and_projections_never_capture_plumbing_bank_or_pay(self):
        """Owner 2026-12-04: capture every served relation except the internal plumbing
        and any payroll or bank account data. The served set is read through the shipped
        mirror audience and ingest projections: a denied relation is never requested, a
        bank or pay-rate column never stored, a business relation captured whole."""
        root = Path(__file__).resolve().parents[2]
        shipped = json.loads((root / "examples" /
                              "host.all-sources.mirror-audience.live-check.json").read_text())
        host = Actor("plx", frozenset(shipped["audiences"]["public.*"]))

        def relation(name, columns):
            self.fake.catalog[name] = {"columns": ["id", *columns], "key": ["id"],
                                       "domain": "full-read", "since": None}
            self.fake.tables[name] = [{"id": 1, **{c: "v" for c in columns}}]
        for name in ("public.app_api_key", "public.app_security_event", "public.app_session",
                     "public.app_agent_run", "public.app_uat_agent_run", "sage.bk_acct",
                     "sage.xm_users", "public.app_employee_rate", "public.inventoryitem"):
            relation(name, ["code"])   # each denied by an exact or a family entry
        relation("public.app_agent_access", ["min_role"])
        relation("public.app_batch_record_material", ["lot_number", "lab_id", "qty_actual"])
        relation("public.app_credit_application", ["company_legal_name", "bank_account_number",
                                                   "bank_name", "credit_limit"])
        relation("public.people", ["name", "ratea", "rateb", "adjustmentrate", "dept"])
        mirror = self.mirror(AudienceMap.from_json(shipped),
                             **{**mirror_options(load_ingest_config()), "page_size": 4})
        report = mirror.sync(host)
        captured = {run["relation"] for run in report["runs"] if run["outcome"] == "captured"}
        requested = {relation for relation, _ in self.fake.queries}
        self.assertEqual(requested, captured)
        denied = {"public.app_api_key", "public.app_security_event", "public.app_session",
                  "public.app_agent_run", "public.app_uat_agent_run", "sage.bk_acct",
                  "sage.xm_users", "public.app_employee_rate", "public.inventoryitem"}
        self.assertFalse(denied & requested, sorted(denied & requested))
        self.assertLessEqual({"public.app_agent_access", "public.app_batch_record_material",
                              "public.app_credit_application", "public.people"}, captured)
        self.assertEqual(captured, set(self.fake.catalog) - denied)
        for name, gone, kept in (
                ("public.app_credit_application", {"bank_account_number", "bank_name"},
                 {"company_legal_name", "credit_limit"}),
                ("public.people", {"ratea", "rateb", "adjustmentrate"}, {"name", "dept"})):
            row = mirror.rows(host, name, limit=5)["rows"][0]["row"]
            self.assertFalse(gone & set(row), (name, sorted(row)))
            self.assertTrue(kept <= set(row), (name, sorted(row)))

    def test_no_captured_relation_or_column_of_the_live_catalog_is_card_bank_or_pay(self):
        """Review 12-04: Sage's card vault (sage.hp_*: vault ids, last four digits, name on
        card) was captured by default. Every relation of the recorded live catalog
        (1,178, structure only) the shipped audience grants, with the columns the mirror
        would request (ingest projections and the sensitive-column rule applied), is
        scanned with a wider pattern than the rule's own; each hit left is one read and
        explained below. A relation or column the Portal adds that looks like credentials,
        card, bank, pay or government-id data fails here until denied or explained."""
        root = Path(__file__).resolve().parents[2]
        live = json.loads((root / "integrations" / "tests" / "fixtures" /
                           "portal_catalog_live_20261204.json").read_text())["relations"]
        shipped = AudienceMap.from_file(
            root / "examples" / "host.all-sources.mirror-audience.live-check.json")
        host = Actor("plx", frozenset({"svc:workbench-host"}))
        wide = re.compile(r"card|vault|cvv|cvc|iban|swift|passw|secret|token|salar|wage|"
                          r"pay_?rate|hourly|ssn|(^|_)sin($|_)|bank|transit|routing|"
                          r"last_?4|api_?key|apikey|credential|preauth", re.I)
        # read 12-04 (values sampled through the read API): not what the pattern fears
        explained = {
            "token_count": "a text chunk's model token count",
            "routing_id": "a production routing", "routing_version": "a production routing",
            "pinned_routing_id": "a production routing",
            "pinned_routing_version": "a production routing",
            "rate_card_id": "a 3PL price list", "three_pl_rate_card_id": "a 3PL price list",
            "transitioned_by": "a project gate move", "transitionedBy": "a project gate move",
            "discard_reason": "a lead's reason (dis-CARD)", "sessnbr": "a Sage AP session no.",
            "idbank": "PLX's own Sage bank code (B1111x), no account number",
            "bankcode": "PLX's own Sage bank code (B1111x, BANK, BOA)",
            "bankcurn": "the bank code's currency", "bankrate": "its exchange rate",
            "bankrectyp": "the card brand (VISA, MC, AMEX) or CHECK",
            "bankpaymnt": "a prepayment amount", "idcard": "empty on every sampled row",
            "fromassnum": "an assembly number", "mastassnum": "an assembly number",
            "prnassnum": "an assembly number", "assnumberl": "an assembly number length"}
        explained_relations = {   # production routing and 3PL price lists, gate moves
            "public.app_fg_routing", "public.app_work_routing_identity_map",
            "public.app_work_routing_outbox", "public.app_work_routing_run",
            "public.app_three_pl_rate_card", "public.app_gate_transition",
            "public.gate_transitions"}
        mirror = SourceMirror(self.path, None, shipped, **mirror_options(load_ingest_config()))
        self.addCleanup(mirror.close)
        found = []
        for name, entry in sorted(live.items()):
            if not shipped.allows(host, name) or entry["unavailable"]:
                continue
            if wide.search(name) and name not in explained_relations:
                found.append(name)
            found += [f"{name}.{column}" for column in mirror._projection(name, entry)
                      if wide.search(column) and column not in explained]
        self.assertEqual(found, [])
        # and the rule itself drops what the review found, wherever it is served
        entry = {"columns": ["id", "vaultid", "last4", "nameoncard", "bank_account_number",
                             "hourly_rate", "access_token", "routing_id", "token_count"],
                 "key": ["id"], "since": None}
        self.assertEqual(mirror._projection("public.anything_new", entry),
                         ["id", "routing_id", "token_count"])

    def test_sync_without_coverage_captures_the_same_and_never_counts(self):
        """Live 11-13: the host ingest's Portal child spent its timeout on the coverage
        counts (whole reads of a 69 GB mirror after the capture) that its summary never
        reads. ``coverage=False`` captures exactly as before and counts nothing."""
        for index in range(3):
            generated_relation(self.fake, f"public.gen_rel_{index:02d}", index * 5 + 1)
        mirror = self.mirror(page_size=4)
        with patch.object(SourceMirror, "_coverage",
                          side_effect=AssertionError("coverage counted")):
            report = mirror.sync(OPS, coverage=False)
        self.assertIsNone(report["coverage"])
        runs = {run["relation"]: run["outcome"] for run in report["runs"]}
        served = [name for name, entry in self.fake.catalog.items() if entry["key"]]
        self.assertEqual(set(runs), set(served))
        self.assertEqual(set(runs.values()), {"captured"})
        # what it captured is what a counted sync reports
        by_name = {item["relation"]: item for item in mirror.coverage(OPS)["relations"]}
        for name in served:
            self.assertEqual(by_name[name]["rows_current"], len(self.fake.tables[name]), name)
            self.assertTrue(by_name[name]["complete"], name)
        # nothing visible: the early return counts nothing either
        outsider = mirror.sync(OUTSIDER, coverage=False)
        self.assertEqual((outsider["runs"], outsider["coverage"]), ([], None))
        # the CLI flag the host ingest passes reaches the sync
        from integrations import source_mirror as module
        seen = []

        class Stub:
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *exc): return False
            def sync(self, actor, **kwargs):
                seen.append(kwargs["coverage"])
                return {"runs": [], "coverage": None}

        with patch.object(module, "SourceMirror", Stub), \
                patch.object(module, "_build_client", lambda *a: None), \
                contextlib.redirect_stdout(io.StringIO()):
            for extra in (["--no-coverage"], []):
                self.assertEqual(module.main(["--db", str(self.path), "--audience", "/a.json",
                                              "--principal", "staff:operations",
                                              "sync", *extra]), 0)
        self.assertEqual(seen, [False, True])

    def test_a_relation_larger_than_one_page_is_read_to_the_end_and_the_total_is_logged(self):
        # 1,000-row pages, as the live Portal serves them: the capture never stops at
        # the first page, at a round row count, or at a page boundary.
        for count in (999, 1000, 1001, 2000, 2500):
            with self.subTest(rows=count):
                name = f"public.paged_{count}"
                generated_relation(self.fake, name, count)
                mirror = self.mirror(page_size=1000)
                with self.assertLogs("plx.source_mirror", level="INFO") as logged:
                    run = {item["relation"]: item
                           for item in mirror.sync(OPS, relations=[name])["runs"]}[name]
                self.assertEqual(run["outcome"], "captured")
                self.assertEqual(run["rows_received"], count)
                self.assertEqual(run["pages"], -(-count // 1000))
                self.assertEqual(mirror.rows(OPS, name, max_staleness=3600)["total_matched"],
                                 count)
                self.assertTrue(any(f"relation={name} " in line
                                    and f"rows_received={count} " in line
                                    for line in logged.output), logged.output)

    def test_sync_resumes_from_the_last_committed_page_after_a_failure(self):
        generated_relation(self.fake, "public.big", 10)
        mirror = self.mirror(page_size=3)
        self.fake.fail_after["public.big"] = 2
        first = {run["relation"]: run for run in
                 mirror.sync(OPS, relations=["public.big", "public.customer"])["runs"]}
        self.assertEqual(first["public.big"]["outcome"], "failed")
        self.assertTrue(first["public.big"]["error"].startswith("source_unavailable"))
        self.assertEqual(first["public.customer"]["outcome"], "captured")
        coverage = {item["relation"]: item for item in mirror.coverage(OPS)["relations"]}
        progress = coverage["public.big"]["sync_in_progress"]
        self.assertEqual((progress["mode"], progress["pages"], progress["rows_received"]),
                         ("lazy_fill", 2, 6))
        self.assertFalse(coverage["public.big"]["complete"])
        self.assertFalse(coverage["public.big"]["mirrored"])
        # A relation never completed is not served from its partial pages.
        with self.assertRaises(MirrorError):
            mirror.rows(OPS, "public.big")
        stored_cursor = self.db().execute(
            "SELECT cursor FROM sync_progress WHERE relation = 'public.big'").fetchone()[0]
        del self.fake.fail_after["public.big"]
        before = len(self.fake.queries_for("public.big"))
        second = {run["relation"]: run for run in
                  mirror.sync(OPS, relations=["public.big"])["runs"]}
        self.assertEqual(second["public.big"]["outcome"], "captured")
        self.assertTrue(second["public.big"]["resumed"])
        self.assertEqual(second["public.big"]["pages"], 4)
        resumed = self.fake.queries_for("public.big")[before:]
        self.assertEqual(len(resumed), 2)
        self.assertEqual(resumed[0]["cursor"], [stored_cursor])
        result = mirror.rows(OPS, "public.big", max_staleness=3600)
        self.assertEqual(result["total_matched"], 10)
        # One capture (the first one, begun before public.customer's) holds the
        # whole resumed traversal.
        self.assertEqual({item["capture_id"] for item in result["rows"]}, {1})
        self.assertTrue(self.covered(mirror, "public.big")["complete"])
        states = dict(self.db().execute("SELECT capture_id, state FROM capture_state"))
        self.assertEqual(states[1], "complete")

    def test_a_failure_after_the_last_page_resumes_into_finish(self):
        """Review a7b5bd9 F1: health failing after the last committed page must not
        wedge the relation; the next sync (also full=True) finishes without re-reading."""
        generated_relation(self.fake, "public.big", 6)
        mirror = self.mirror(page_size=2)
        self.fake.unhealthy_after["public.big"] = 3
        run = mirror.sync(OPS, relations=["public.big"])["runs"][0]
        self.assertEqual(run["outcome"], "failed")
        self.assertIn("health", run["error"])
        self.assertEqual(self.covered(mirror, "public.big")["sync_in_progress"]["pages"], 3)
        reads = len(self.fake.queries_for("public.big"))
        self.fake.healthy = True
        run = mirror.sync(OPS, relations=["public.big"], full=True)["runs"][0]
        self.assertEqual((run["outcome"], run["resumed"], run["pages"]),
                         ("captured", True, 3))
        self.assertEqual(len(self.fake.queries_for("public.big")), reads)
        self.assertTrue(self.covered(mirror, "public.big")["complete"])
        self.assertEqual(mirror.rows(OPS, "public.big", max_staleness=3600)["total_matched"], 6)
        # And a scan interrupted the same way also finishes on the next call.
        self.fake.tables["public.big"].pop()
        self.clock.advance(5)
        self.fake.unhealthy_after["public.big"] = 3
        with self.assertRaises(MirrorError):
            mirror.scan_absence(OPS, "public.big")
        self.fake.healthy = True
        reads = len(self.fake.queries_for("public.big"))
        scan = mirror.scan_absence(OPS, "public.big")
        self.assertEqual((scan["resumed"], scan["keys_missing"]), (1, 1))
        self.assertEqual(len(self.fake.queries_for("public.big")), reads)

    def test_an_interrupted_retraversal_is_never_served(self):
        """Review a7b5bd9 F2: pages of an unfinished re-read are staged, not served."""
        generated_relation(self.fake, "public.big", 6, since=False)
        mirror = self.mirror(page_size=2)
        before = self.by_id(mirror.rows(OPS, "public.big"))
        self.fake.update("public.big", 0, code="NEW-0")
        self.fake.fail_after["public.big"] = 1
        self.clock.advance(1000)
        stale = mirror.rows(OPS, "public.big")
        self.assertTrue(stale["freshness"]["refresh_error"])
        self.assertEqual(stale["freshness"]["sync_in_progress"]["pages"], 1)
        self.assertIn("staged, not served", " ".join(stale["freshness"]["caveats"]))
        rows = self.by_id(stale)
        self.assertEqual(rows[0]["row"]["code"], "C-0")
        self.assertEqual({item["capture_id"] for item in rows.values()}, {1})
        current = mirror.resolve_citation(before[0]["citation"], OPS)
        self.assertEqual((current["status"], current["row"]["code"]), ("current", "C-0"))
        self.assertEqual(mirror.resolve(OPS, "NEW-0")["candidate_count"], 0)
        del self.fake.fail_after["public.big"]
        rows = self.by_id(mirror.rows(OPS, "public.big", max_staleness=0))
        self.assertEqual(rows[0]["row"]["code"], "NEW-0")
        self.assertEqual(mirror.resolve_citation(before[0]["citation"], OPS)["status"],
                         "superseded")

    def test_a_column_drop_is_not_served_half_applied(self):
        generated_relation(self.fake, "public.big", 6, since=False)
        mirror = self.mirror(page_size=2)
        mirror.rows(OPS, "public.big")
        self.fake.catalog["public.big"]["columns"].remove("qty")
        for row in self.fake.tables["public.big"]:
            del row["qty"]
        self.fake.fail_after["public.big"] = 1
        self.clock.advance(1000)
        stale = mirror.rows(OPS, "public.big", where=[["qty", "is_null", True]])
        self.assertIn("qty", stale["columns"])
        self.assertEqual(stale["total_matched"], 0)
        del self.fake.fail_after["public.big"]
        fresh = mirror.rows(OPS, "public.big", max_staleness=0)
        self.assertNotIn("qty", fresh["columns"])
        self.assertEqual(fresh["total_matched"], 6)

    def test_budget_stops_between_pages_and_the_next_call_continues(self):
        generated_relation(self.fake, "public.big", 9)
        ticks = iter(range(1000))
        mirror = self.mirror(page_size=3, monotonic=lambda: next(ticks))
        # Deadline = start + 3 ticks: two page reads, then the budget ends.
        report = mirror.sync(OPS, relations=["public.big", "public.customer"],
                             budget_seconds=3)
        outcomes = {run["relation"]: run["outcome"] for run in report["runs"]}
        self.assertEqual(outcomes, {"public.big": "budget_exhausted",
                                    "public.customer": "budget_exhausted"})
        progress = {item["relation"]: item for item in
                    report["coverage"]["relations"]}["public.big"]["sync_in_progress"]
        self.assertGreaterEqual(progress["pages"], 1)
        report = mirror.sync(OPS, relations=["public.big", "public.customer"])
        self.assertEqual({run["outcome"] for run in report["runs"]}, {"captured"})
        self.assertTrue(self.covered(mirror, "public.big")["complete"])
        self.assertEqual(self.covered(mirror, "public.big")["rows_current"], 9)
        self.assertEqual(report["coverage"]["rows_current_total"], 11)

    def test_the_row_bound_counts_the_whole_traversal_across_budget_cut_runs(self):
        # A relation larger than one run's budget resumes run after run; the bound is
        # on the traversal's rows, so one exactly at it completes and one row more is
        # a row_bound even though no single run read more than two pages.
        for bound, outcome in ((15, "captured"), (14, "failed")):
            with self.subTest(bound=bound):
                self.path.unlink(missing_ok=True)
                generated_relation(self.fake, "public.big", 15)
                ticks = iter(range(10_000))
                mirror = self.mirror(page_size=3, max_rows_per_relation=bound,
                                     monotonic=lambda: next(ticks))
                runs = []
                for _ in range(6):
                    run = mirror.sync(OPS, relations=["public.big"],
                                      budget_seconds=3)["runs"][0]
                    runs.append(run)
                    if run["outcome"] != "budget_exhausted":
                        break
                # Every run but the last stopped on the budget, never on the bound.
                self.assertEqual([r["outcome"] for r in runs[:-1]],
                                 ["budget_exhausted"] * (len(runs) - 1), runs)
                self.assertGreaterEqual(len(runs), 3, runs)
                self.assertEqual(runs[-1]["outcome"], outcome, runs[-1])
                if outcome == "captured":
                    self.assertTrue(runs[-1]["resumed"])
                    self.assertEqual(self.covered(mirror, "public.big")["rows_current"], 15)
                    self.assertIsNone(self.covered(mirror, "public.big")["sync_in_progress"])
                else:
                    self.assertEqual(runs[-1]["failure_class"], "row_bound", runs[-1])
                    self.assertEqual(runs[-1]["rows_received"], 12)
                    # Abandoned, never left to resume into a stitched capture.
                    self.assertEqual(self.db().execute(
                        "SELECT COUNT(*) FROM sync_progress").fetchone()[0], 0)
                    self.assertEqual(self.db().execute(
                        "SELECT COUNT(*) FROM stage_row").fetchone()[0], 0)
                mirror.close()

    def test_retry_after_is_honoured_on_429_and_503(self):
        mirror = self.mirror(retry_delay_seconds=0.5)
        self.fake.row_errors = [
            SourceHttpError("x", status=429, retry_after_seconds=7.0),
            SourceHttpError("x", status=503, error_code="too-many-connections"),
            SourceHttpError("x", status=503, error_code="too-many-connections")]
        result = mirror.rows(OPS, "public.customer")
        self.assertEqual(result["total_matched"], 2)
        # Retry-After when sent; otherwise backoff from retry_delay_seconds.
        self.assertEqual(self.sleeps, [7.0, 1.0, 2.0])
        self.assertEqual(mirror.throttle_waits, [7.0, 1.0, 2.0])

    def test_throttling_beyond_policy_fails_without_sleeping(self):
        mirror = self.mirror(max_retry_after_seconds=30)
        self.fake.row_errors = [SourceHttpError("x", status=429, retry_after_seconds=600.0)]
        with self.assertRaises(MirrorError) as caught:
            mirror.rows(OPS, "public.customer")
        self.assertEqual(caught.exception.code, "source_throttled")
        self.assertIn("Retry-After 600 s", str(caught.exception))
        self.assertEqual(self.sleeps, [])
        mirror = self.mirror(throttle_attempts=2)
        self.fake.row_errors = [SourceHttpError("x", status=503)] * 3
        with self.assertRaises(MirrorError) as caught:
            mirror.rows(OPS, "public.customer")
        self.assertEqual(caught.exception.code, "source_throttled")
        self.assertEqual(len(self.sleeps), 1)

    def test_other_client_errors_are_final(self):
        mirror = self.mirror()
        self.fake.row_errors = [SourceHttpError("read-only source GET failed: HTTPError",
                                                status=401, error_code="unauthorized")]
        with self.assertRaises(MirrorError) as caught:
            mirror.rows(OPS, "public.customer")
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertIn("HTTP 401 unauthorized", str(caught.exception))
        self.assertEqual(len(self.fake.queries_for("public.customer")), 1)
        # A 503 naming a database login failure is not throttling: one request, no wait
        # (WORKBENCH-API.md@12db891 "Database errors").
        mirror = self.mirror()
        self.fake.row_errors = [SourceHttpError("x", status=503,
                                                error_code="database-login-failed")] * 3
        with self.assertRaises(MirrorError) as caught:
            mirror.rows(OPS, "public.customer")
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertIn("HTTP 503 database-login-failed", str(caught.exception))
        self.assertEqual(len(self.fake.queries_for("public.customer")), 2)
        self.assertEqual(self.sleeps, [])

    def test_statement_timeout_halves_the_page_until_it_fits(self):
        generated_relation(self.fake, "public.big", 7)
        self.fake.timeout_above = 2
        mirror = self.mirror(page_size=8, min_page_size=1)
        mirror.sync(OPS, relations=["public.big"])
        limits = [query["limit"][0] for query in self.fake.queries_for("public.big")]
        self.assertEqual(limits, ["8", "4", "2", "2", "2", "2"])
        self.assertEqual(self.covered(mirror, "public.big")["rows_current"], 7)
        self.fake.timeout_above = 0
        mirror = self.mirror(page_size=2, min_page_size=2)
        result = mirror.refresh(OPS, "public.big", full=True)
        self.assertTrue(result["refresh_error"].startswith("statement_timeout"))
        self.assertEqual(result["row_count"], 7)  # stored rows are still served, stale

    def test_http_500_halves_the_page_until_it_fits(self):
        """An HTTP 500 on a page is split like a statement
        timeout (same cursor, half the page, down to the floor)."""
        generated_relation(self.fake, "public.big", 7)
        server_error = SourceHttpError("read-only source GET failed: HTTPError", status=500,
                                       error_code="internal")
        self.fake.row_errors = [server_error, server_error]
        mirror = self.mirror(page_size=8, min_page_size=1)
        run = mirror.sync(OPS, relations=["public.big"])["runs"][0]
        self.assertEqual(run["outcome"], "captured", run)
        queries = self.fake.queries_for("public.big")
        self.assertEqual([query["limit"][0] for query in queries], ["8", "4", "2", "2", "2", "2"])
        self.assertEqual([query.get("cursor") for query in queries[:3]], [None, None, None])
        self.assertEqual(self.covered(mirror, "public.big")["rows_current"], 7)
        self.assertEqual(self.sleeps, [])  # a split is immediate, not a backoff

    def test_http_500_at_the_floor_fails_with_its_status_recorded(self):
        generated_relation(self.fake, "public.big", 7)
        server_error = SourceHttpError("read-only source GET failed: HTTPError", status=500,
                                       error_code="internal")
        self.fake.row_errors = [server_error] * 10
        mirror = self.mirror(page_size=4, min_page_size=2, read_attempts=2)
        run = mirror.sync(OPS, relations=["public.big"])["runs"][0]
        self.assertEqual(run["outcome"], "failed")
        self.assertEqual(run["http_status"], 500)
        self.assertTrue(run["error"].startswith("source_unavailable"), run)
        self.assertIn("HTTP 500 internal", run["error"])
        # 4 -> 2 (one split), then the ordinary retry policy at the floor: bounded.
        self.assertEqual([query["limit"][0] for query in self.fake.queries_for("public.big")],
                         ["4", "2", "2"])
        stored = self.db().execute(
            "SELECT error FROM refresh_failure WHERE relation = 'public.big'").fetchone()[0]
        self.assertIn("HTTP 500", stored)

    def test_sync_captures_ordered_relations_first_inside_one_budget(self):
        for name in ("public.a_rel", "public.m_rel", "public.z_rel"):
            generated_relation(self.fake, name, 3)
        mirror = self.mirror()
        runs = mirror.sync(OPS, order=["public.z_rel", "public.not_in_catalog",
                                       "public.m_rel", "public.z_rel"])["runs"]
        names = [run["relation"] for run in runs]
        rest = sorted(set(self.fake.catalog) - {"public.z_rel", "public.m_rel"})
        self.assertEqual(names, ["public.z_rel", "public.m_rel", *rest])
        self.assertEqual({run["outcome"] for run in runs[:2]}, {"captured"})
        # order composes with relations and never adds an unselected relation.
        runs = mirror.sync(OPS, relations=["public.a_rel", "public.m_rel"],
                           order=["public.m_rel", "public.z_rel"])["runs"]
        self.assertEqual([run["relation"] for run in runs], ["public.m_rel", "public.a_rel"])
        # A budget that ends after the ordered relations leaves the rest, not them.
        self.fake.queries.clear()
        mirror = self.mirror(monotonic=lambda: 100.0 if self.fake.queries else 0.0)
        runs = mirror.sync(OPS, order=["public.z_rel"], budget_seconds=15)["runs"]
        self.assertEqual(runs[0]["relation"], "public.z_rel")
        self.assertNotEqual(runs[0]["outcome"], "budget_exhausted")
        self.assertEqual({run["outcome"] for run in runs[1:]}, {"budget_exhausted"})
        with self.assertRaises(MirrorError) as raised:
            mirror.sync(OPS, order="public.z_rel")
        self.assertEqual(raised.exception.code, "invalid_relation")

    def test_a_rejected_cursor_restarts_the_traversal(self):
        generated_relation(self.fake, "public.big", 6)
        mirror = self.mirror(page_size=2)
        self.fake.fail_after["public.big"] = 1
        mirror.sync(OPS, relations=["public.big"])
        stored = self.db().execute(
            "SELECT cursor, capture_id FROM sync_progress").fetchone()
        del self.fake.fail_after["public.big"]
        self.fake.reject_cursors.add(stored[0])
        mirror.sync(OPS, relations=["public.big"])
        self.assertTrue(self.covered(mirror, "public.big")["complete"])
        states = dict(self.db().execute("SELECT capture_id, state FROM capture_state"))
        self.assertEqual(states[stored[1]], "abandoned")
        self.assertEqual(sorted(states.values()), ["abandoned", "complete"])
        reason = self.db().execute("SELECT reason FROM capture WHERE capture_id = ?",
                                   (max(states),)).fetchone()[0]
        self.assertIn("rejected the stored cursor", reason)

    def test_catalog_change_abandons_an_interrupted_traversal(self):
        generated_relation(self.fake, "public.big", 6)
        mirror = self.mirror(page_size=2)
        self.fake.fail_after["public.big"] = 1
        mirror.sync(OPS, relations=["public.big"])
        del self.fake.fail_after["public.big"]
        self.fake.catalog["public.big"]["columns"].append("note")
        for row in self.fake.tables["public.big"]:
            row["note"] = None
        report = mirror.sync(OPS, relations=["public.big"])
        self.assertFalse(report["runs"][0]["resumed"])
        self.assertTrue(self.covered(mirror, "public.big")["complete"])
        self.assertIn("note", mirror.rows(OPS, "public.big")["columns"])

    def test_outsider_syncs_scans_and_counts_nothing(self):
        mirror = self.mirror()
        citation = mirror.rows(OPS, "public.customer")["rows"][0]["citation"]
        requests = len(self.fake.row_requests())
        catalog_reads = self.fake.paths.count("/v1/relations")
        report = mirror.sync(OUTSIDER)
        self.assertEqual(self.fake.paths.count("/v1/relations"), catalog_reads)
        self.assertEqual(report["runs"], [])
        self.assertEqual(report["coverage"]["catalog_relation_count"], 0)
        self.assertEqual(report["coverage"]["relations"], [])
        self.assertEqual(mirror.coverage(OUTSIDER)["rows_current_total"], 0)
        with self.assertRaises(MirrorError) as caught:
            mirror.scan_absence(OUTSIDER, "public.customer")
        self.assertEqual(caught.exception.code, "not_visible")
        batch = mirror.resolve_citations([citation], OUTSIDER)
        self.assertEqual(batch["results"][0]["error"], "not_visible")
        self.assertNotIn("row", batch["results"][0])
        self.assertEqual(len(self.fake.row_requests()), requests)


class AbsenceTests(SyncTestCase):
    def test_missing_row_is_labelled_stays_citable_and_returns(self):
        mirror = self.mirror()
        citation = self.by_id(mirror.rows(OPS, "public.customer"))[8]["citation"]
        removed = [row for row in self.fake.tables["public.customer"] if row["id"] == 8]
        self.fake.tables["public.customer"] = [
            row for row in self.fake.tables["public.customer"] if row["id"] != 8]
        mirror.refresh(OPS, "public.customer", full=True)
        self.assertEqual(sorted(self.by_id(mirror.rows(OPS, "public.customer"))), [7])
        labelled = self.by_id(mirror.rows(OPS, "public.customer", include_missing=True))
        self.assertEqual(sorted(labelled), [7, 8])
        self.assertEqual(labelled[8]["missing_from_source_since"], "2026-09-29T12:00:00.000000Z")
        self.assertNotIn("missing_from_source_since", labelled[7])
        resolved = mirror.resolve_citation(citation, OPS)
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["row"]["code"], "C8")
        self.assertEqual(resolved["missing_from_source_since"], "2026-09-29T12:00:00.000000Z")
        self.assertEqual(resolved["missing_basis"], "full_traversal:2")
        self.assertFalse(resolved["deletions_proven"])
        self.assertEqual(mirror.coverage(OPS)["rows_missing_total"], 1)
        # It reappears unchanged: unmarked, served again, same citation.
        self.fake.tables["public.customer"] += removed
        self.clock.advance(10)
        mirror.refresh(OPS, "public.customer", full=True)
        rows = self.by_id(mirror.rows(OPS, "public.customer"))
        self.assertEqual(rows[8]["citation"], citation)
        self.assertNotIn("missing_from_source_since", rows[8])
        again = mirror.resolve_citation(citation, OPS)
        self.assertNotIn("missing_from_source_since", again)
        self.assertEqual(again["upstream_presence"], "observed_in_latest_full_traversal")
        self.assertEqual(mirror.coverage(OPS)["rows_missing_total"], 0)

    def test_key_only_scan_marks_what_since_cannot_see(self):
        mirror = self.mirror()
        mirror.rows(OPS, "public.assembly_order")
        self.fake.tables["public.assembly_order"] = [
            row for row in self.fake.tables["public.assembly_order"] if row["id"] != 10719]
        self.fake.tables["public.assembly_order"].append(
            {"id": 10999, "nameamo_c": "AO-NEW", "lotno": None, "qtytotal": "1",
             "audittimestampmodified": "2026-09-20T00:00:00"})
        self.clock.advance(1000)
        refreshed = mirror.rows(OPS, "public.assembly_order")
        self.assertEqual(refreshed["freshness"]["refreshed_now"], "incremental")
        self.assertEqual(refreshed["total_matched"], 4)  # deletion invisible to since
        before = len(self.fake.queries_for("public.assembly_order"))
        self.clock.advance(5)
        scan = mirror.scan_absence(OPS, "public.assembly_order")
        scan_queries = self.fake.queries_for("public.assembly_order")[before:]
        self.assertEqual({query["columns"][0] for query in scan_queries}, {"id"})
        self.assertEqual((scan["state"], scan["keys_seen"], scan["keys_missing"],
                          scan["keys_returned"], scan["keys_unmirrored"]),
                         ("complete", 4, 1, 0, 1))
        rows = self.by_id(mirror.rows(OPS, "public.assembly_order", max_staleness=3600))
        self.assertNotIn(10719, rows)
        self.assertNotIn(10999, rows)  # a key scan reads no content
        missing = self.by_id(mirror.rows(OPS, "public.assembly_order", max_staleness=3600,
                                         include_missing=True))[10719]
        self.assertEqual(missing["row"]["nameamo_c"], "AO-26006")
        self.assertEqual(missing["missing_from_source_since"], "2026-09-29T12:16:45.000000Z")
        self.assertEqual(mirror.resolve(OPS, "AO-26006")["candidate_count"], 0)
        resolved = mirror.resolve_citation(missing["citation"], OPS)
        self.assertEqual((resolved["missing_basis"], resolved["upstream_presence"]),
                         ("key_scan:1", "absent_from_latest_key_scan"))
        # Back upstream: the next scan unmarks it.
        self.fake.tables["public.assembly_order"].append(
            {"id": 10719, "nameamo_c": "AO-26006", "lotno": None, "qtytotal": "1509",
             "audittimestampmodified": "2026-09-29T11:00:00.5"})
        self.clock.advance(5)
        scan = mirror.scan_absence(OPS, "public.assembly_order")
        self.assertEqual((scan["keys_missing"], scan["keys_returned"]), (0, 1))
        self.assertIn(10719, self.by_id(mirror.rows(OPS, "public.assembly_order",
                                                    max_staleness=3600)))
        self.assertEqual(self.db().execute("SELECT COUNT(*) FROM absence_seen").fetchone()[0], 0)

    def test_sync_with_absence_scan_scans_after_incremental_refreshes(self):
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.assembly_order", "public.customer"])
        self.fake.tables["public.assembly_order"].pop()
        self.clock.advance(60)
        runs = {run["relation"]: run for run in mirror.sync(
            OPS, relations=["public.assembly_order", "public.customer"],
            absence_scan=True)["runs"]}
        self.assertEqual(runs["public.assembly_order"]["mode"], "incremental")
        self.assertEqual(runs["public.assembly_order"]["absence_scan"]["keys_missing"], 1)
        # A full traversal already sees absence; no scan is added after it.
        self.assertNotIn("absence_scan", runs["public.customer"])

    def test_a_small_relation_is_read_whole_every_sync_and_a_large_one_incrementally(self):
        """GA-F12: ``full_below_rows`` reads a mirrored relation of at most so many rows
        whole each sync (its removals show at once); a larger one stays incremental, and
        a bad bound fails before any request."""
        generated_relation(self.fake, "public.small", 5)
        generated_relation(self.fake, "public.large", 12)
        mirror = self.mirror()
        names = ["public.small", "public.large"]
        mirror.sync(OPS, relations=names)
        self.fake.tables["public.small"] = self.fake.tables["public.small"][1:]
        self.fake.tables["public.large"] = self.fake.tables["public.large"][1:]
        self.clock.advance(60)
        result = mirror.sync(OPS, relations=names, full_below_rows=10)
        runs = {run["relation"]: run for run in result["runs"]}
        self.assertEqual((runs["public.small"]["mode"], runs["public.large"]["mode"]),
                         ("full_traversal", "incremental"))
        self.assertEqual((result["full_below_rows"], result["read_whole"]), (10, 1))
        small = self.by_id(mirror.rows(OPS, "public.small", max_staleness=3600))
        large = self.by_id(mirror.rows(OPS, "public.large", max_staleness=3600))
        self.assertEqual((len(small), len(large)), (4, 12))   # since cannot see removals
        for bad in (0, -1, True, 1.5, "10"):
            with self.subTest(bad=bad), self.assertRaises(MirrorError):
                mirror.sync(OPS, relations=names, full_below_rows=bad)

    def test_a_relation_small_only_by_its_present_rows_is_not_read_whole(self):
        """12-18: key scans marked most rows of five ETL re-inserted relations gone (e.g.
        24,544 present of 9.1M held); by present rows each was read whole every sync, and
        each such read's close recounted every held row inside the write lock for 12+
        minutes, so the other refreshes and the scans' closes failed on a busy store.
        Small is every row the file holds of it; a truly small relation is still whole."""
        generated_relation(self.fake, "public.shrunk", 12)
        generated_relation(self.fake, "public.small", 5, start=100)
        mirror = self.mirror()
        names = ["public.shrunk", "public.small"]
        mirror.sync(OPS, relations=names)
        self.fake.tables["public.shrunk"] = self.fake.tables["public.shrunk"][9:]
        self.clock.advance(5)
        self.assertEqual(mirror.scan_absence(OPS, "public.shrunk")["keys_missing"], 9)
        self.assertEqual(tuple(self.db().execute(
            "SELECT row_count, absent_count FROM relation_state WHERE relation = ?",
            ("public.shrunk",)).fetchone()), (3, 9))
        self.clock.advance(60)
        result = mirror.sync(OPS, relations=names, full_below_rows=10)
        runs = {run["relation"]: run["mode"] for run in result["runs"]}
        self.assertEqual(runs, {"public.shrunk": "incremental",
                                "public.small": "full_traversal"})
        self.assertEqual(result["read_whole"], 1)
        # the marks stand and the present rows are served as before
        self.assertEqual(set(self.by_id(mirror.rows(OPS, "public.shrunk", max_staleness=3600))),
                         {9, 10, 11})
        result = mirror.sync(OPS, relations=names, full_below_rows=12)
        self.assertEqual({run["relation"]: run["mode"] for run in result["runs"]},
                         {"public.shrunk": "full_traversal", "public.small": "full_traversal"})

    def test_a_close_waiting_for_the_lock_at_every_range_still_completes(self):
        """12-17/18: the close of scan 41 ran beside four refresh workers; its waits for
        the write lock were summed over all its ranges against one 120 s allowance, so it
        failed as mirror_store_busy minutes into every sync. Each range now has its own
        allowance: a close whose every range waits completes, each key counted once; a
        range that waits past the allowance still fails typed, and resumes."""
        import threading
        import integrations.source_mirror as smod
        import integrations.source_mirror_absence as sm
        for n in (1, 10, 60):
            with self.subTest(n=n):
                self.path = Path(self.directory.name) / f"waits-{n}.sqlite"
                name = f"public.waits{n}"
                generated_relation(self.fake, name, n + 6)
                mirror = self.mirror()
                mirror.sync(OPS, relations=[name])
                gone = {r["id"] for r in self.fake.tables[name][:n]}
                self.fake.tables[name] = [r for r in self.fake.tables[name]
                                          if r["id"] not in gone]
                self.clock.advance(5)
                real_rows, held = mirror._range_rows, {"seconds": 0.12}

                def rows_then_another_writer(*args):
                    # another connection takes the write lock as each range is read and
                    # keeps it a while: the range's write waits for it every time
                    out = real_rows(*args)
                    taken = threading.Event()

                    def hold():
                        other = sqlite3.connect(str(self.path), timeout=5)
                        other.execute("BEGIN IMMEDIATE")
                        taken.set()
                        time.sleep(held["seconds"])
                        other.execute("ROLLBACK")
                        other.close()
                    threading.Thread(target=hold, daemon=True).start()
                    taken.wait(5)
                    return out
                ranges = (n + 6 + 2) // 3
                with patch.object(sm, "SCAN_FINISH_KEYS", 3), \
                        patch.object(smod, "LOCK_WAIT_ALLOWANCE_SECONDS", 0.5), \
                        patch.object(mirror, "_range_rows", side_effect=rows_then_another_writer):
                    if ranges * held["seconds"] > 0.5:   # summed waits pass the allowance
                        scan = mirror.scan_absence(OPS, name)
                        self.assertEqual((scan["state"], scan["keys_missing"]),
                                         ("complete", n))
                    held["seconds"] = 1.0                # one range waits past it: typed
                    generated_relation(self.fake, f"{name}b", 4, start=5000)
                    mirror.sync(OPS, relations=[f"{name}b"])
                    self.fake.tables[f"{name}b"].pop()
                    self.clock.advance(5)
                    with self.assertRaises(MirrorError) as caught:
                        mirror.scan_absence(OPS, f"{name}b")
                    self.assertEqual(caught.exception.code, "mirror_store_busy")
                self.assertEqual(mirror.scan_absence(OPS, f"{name}b")["keys_missing"], 1)
                if ranges * 0.12 > 0.5:
                    self.assertEqual(set(self.by_id(mirror.rows(OPS, name, max_staleness=3600))),
                                     {r["id"] for r in self.fake.tables[name]})
                mirror.close()

    def test_a_resumed_scan_behind_a_long_writer_fails_typed_never_internal(self):
        """The resume count of a scan was written outside the lock rules: behind a writer
        holding the file past the connection's busy timeout it raised a bare "database is
        locked", reported as internal_error. It now fails as mirror_store_busy."""
        import integrations.source_mirror as smod
        import integrations.source_mirror_absence as sm
        generated_relation(self.fake, "public.big", 30)
        mirror = self.mirror(_busy_timeout_ms=100)
        mirror.sync(OPS, relations=["public.big"])
        self.fake.tables["public.big"] = self.fake.tables["public.big"][4:]
        self.clock.advance(5)
        calls = []
        with patch.object(sm, "SCAN_FINISH_KEYS", 10), \
                patch.object(mirror, "_past", side_effect=lambda d: (
                    calls.append(d) or len(calls) > 1) if d is not None else False):
            with self.assertRaises(MirrorError):   # keys read, close cut short
                mirror._scan_absence("public.big", "plx", deadline=1e18)
        catalog = mirror._catalog(force=True)[0]
        holder = sqlite3.connect(str(self.path), timeout=0)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        try:
            with patch.object(smod, "LOCK_WAIT_ALLOWANCE_SECONDS", 0.3):
                item = mirror._rotation_scan("public.big", "plx", None, catalog,
                                             mirror._monotonic() + 600)
        finally:
            holder.execute("ROLLBACK")
        self.assertEqual((item["outcome"], item["error_code"]), ("failed", "mirror_store_busy"))
        scan = mirror.scan_absence(OPS, "public.big")
        self.assertEqual((scan["state"], scan["keys_missing"]), ("complete", 4))

    def test_rotation_confirms_every_relation_oldest_first_and_counts_deletions(self):
        # 12-08 audit: 36 large Portal relations had no deletion check since Oct 28-30
        # (incremental refreshes never see a delete). The rotation key-scans each in turn,
        # the longest unconfirmed first; closes run in key ranges of SCAN_FINISH_KEYS.
        import integrations.source_mirror_absence as sm
        for n in (1, 10, 60):
            with self.subTest(n=n), patch.object(sm, "SCAN_FINISH_KEYS", 7):
                self.path.unlink(missing_ok=True)
                self.fake = ScriptedFake()
                generated_relation(self.fake, "public.big", n)
                generated_relation(self.fake, "public.small", 3, start=1000)
                mirror = self.mirror()
                mirror.sync(OPS, relations=["public.small"])
                self.clock.advance(5)
                mirror.sync(OPS, relations=["public.big"])   # confirmed later than small
                gone = {row["id"] for row in self.fake.tables["public.big"]
                        if row["id"] % 3 == 0 or row["id"] == n - 1}
                self.fake.tables["public.big"] = [
                    r for r in self.fake.tables["public.big"] if r["id"] not in gone]
                self.fake.tables["public.small"].pop(0)
                self.clock.advance(60)
                report = mirror.absence_rotation(OPS, budget_seconds=600)
                self.assertEqual([s["relation"] for s in report["scans"]],
                                 ["public.small", "public.big"])
                self.assertEqual(report["keys_missing"], len(gone) + 1)
                self.assertEqual({s["relation"]: s["keys_missing"] for s in report["scans"]},
                                 {"public.small": 1, "public.big": len(gone)})
                self.assertEqual(report["scans_complete"], 2)
                left = self.by_id(mirror.rows(OPS, "public.big", max_staleness=3600))
                self.assertEqual(set(left), set(range(n)) - gone)   # none lost, none kept
                state = dict(self.db().execute(
                    "SELECT relation, row_count || '/' || absent_count FROM relation_state"))
                self.assertEqual(state["public.big"], f"{n - len(gone)}/{len(gone)}")
                confirmed = mirror.presence_confirmed()
                self.assertEqual(confirmed["public.big"]["basis"], "key_scan")
                self.assertEqual(report["oldest_confirmed_at"],
                                 min(c["at"] for c in confirmed.values()))
                self.assertEqual(
                    self.db().execute("SELECT COUNT(*) FROM absence_seen").fetchone()[0], 0)
                mirror.close()

    def test_a_close_reads_only_the_rows_that_can_change_and_marks_as_a_full_read(self):
        # 12-16: reading every row of each close range cost 25 s per 100,000 keys on the live
        # mirror (9 h of closes a rotation, more than a week of rotation seconds). By the key
        # indexes a close reads the keys the scan missed and the absent keys it saw again,
        # and marks exactly what reading every row marks (N = 1/10/60, deletions, returns).
        import integrations.source_mirror_absence as sm
        for n in (1, 10, 60):
            for indexed in (True, False):
                with self.subTest(n=n, indexed=indexed), patch.object(sm, "SCAN_FINISH_KEYS", 7):
                    self.path.unlink(missing_ok=True)
                    self.fake = ScriptedFake()
                    generated_relation(self.fake, "public.big", n)
                    mirror = self.mirror()
                    mirror.sync(OPS, relations=["public.big"])
                    rows = list(self.fake.tables["public.big"])
                    first = {r["id"] for r in rows if r["id"] % 4 == 1 or r["id"] == n - 1}
                    self.fake.tables["public.big"] = [r for r in rows if r["id"] not in first]
                    self.clock.advance(5)
                    self.assertEqual(mirror.scan_absence(OPS, "public.big")["keys_missing"],
                                     len(first))
                    # some come back, others go
                    back = {i for i in first if i % 8 == 1}
                    second = {r["id"] for r in rows if r["id"] % 5 == 2}
                    self.fake.tables["public.big"] = [
                        r for r in rows if (r["id"] not in first or r["id"] in back)
                        and r["id"] not in second]
                    self.clock.advance(5)
                    read = []
                    real = mirror._range_rows

                    def counted(*a):
                        got = real(*a[:-1], indexed)
                        read.append(len(got))
                        return got
                    with patch.object(mirror, "_range_rows", side_effect=counted):
                        scan = mirror.scan_absence(OPS, "public.big")
                    self.assertTrue(mirror._absences_indexed("public.big"))
                    self.assertEqual((scan["keys_missing"], scan["keys_returned"]),
                                     (len(second - first), len(back - second)))
                    absent_now = (first - back) | second
                    # by the index: the new deletions and the returns, nothing held absent
                    self.assertEqual(sum(read), len((second - first) | (back - second))
                                     if indexed else n)
                    left = set(self.by_id(mirror.rows(OPS, "public.big", max_staleness=3600)))
                    self.assertEqual(left, set(range(n)) - absent_now)   # none lost or kept
                    state = self.db().execute(
                        "SELECT row_count, absent_count FROM relation_state").fetchone()
                    self.assertEqual(tuple(state), (n - len(absent_now), len(absent_now)))
                    opened = {json.loads(k)["id"] for (k,) in self.db().execute(
                        "SELECT key_json FROM row_removal WHERE until IS NULL")}
                    self.assertEqual(opened, absent_now)
                    mirror.close()

    def test_a_mark_without_its_open_removal_closes_by_reading_every_row(self):
        # The index path rests on every absent row having its open removal. A file that
        # disagrees (a legacy mark) is detected and closed the old way, so a returned key
        # is still lifted.
        generated_relation(self.fake, "public.big", 12)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        rows = list(self.fake.tables["public.big"])
        self.fake.tables["public.big"] = [r for r in rows if r["id"] != 4]
        self.clock.advance(5)
        self.assertEqual(mirror.scan_absence(OPS, "public.big")["keys_missing"], 1)
        db = self.db()
        db.execute("DELETE FROM row_removal")
        db.commit()
        self.assertFalse(mirror._absences_indexed("public.big"))
        self.fake.tables["public.big"] = rows
        self.clock.advance(5)
        self.assertEqual(mirror.scan_absence(OPS, "public.big")["keys_returned"], 1)
        self.assertEqual(set(self.by_id(mirror.rows(OPS, "public.big", max_staleness=3600))),
                         set(range(12)))
        # unverified counts are not trusted either
        db.execute("DELETE FROM count_mark")
        db.commit()
        self.assertFalse(mirror._absences_indexed("public.big"))

    def test_the_rotation_scans_on_the_syncs_workers_oldest_first_and_loses_nothing(self):
        # 12-16: one connection scanned while the service allows four, and the refreshes
        # have released them by the time the rotation runs.
        names = [f"public.r{i}" for i in range(6)]
        for i, name in enumerate(names):
            generated_relation(self.fake, name, 5 + i, start=100 * i)
        mirror = self.mirror()
        for name in reversed(names):   # r5 confirmed first: the oldest
            mirror.sync(OPS, relations=[name])
            self.clock.advance(5)
        gone = {}
        for i, name in enumerate(names):
            gone[name] = {r["id"] for r in self.fake.tables[name][::2]}
            self.fake.tables[name] = [r for r in self.fake.tables[name]
                                      if r["id"] not in gone[name]]
        self.clock.advance(60)
        report = mirror.sync(OPS, relations=names, absence_rotation_seconds=300,
                             workers=4)["absence_rotation"]
        self.assertEqual(report["workers"], 4)
        self.assertEqual(report["scans_complete"], 6, report)
        self.assertEqual([s["relation"] for s in report["scans"]], list(reversed(names)))
        for name in names:
            left = set(self.by_id(mirror.rows(OPS, name, max_staleness=3600)))
            self.assertEqual(left, {r["id"] for r in self.fake.tables[name]})
        self.assertEqual(report["keys_missing"], sum(len(g) for g in gone.values()))
        self.assertEqual(len({s["scan_id"] for s in report["scans"]}), 6)
        self.assertEqual(self.db().execute("SELECT COUNT(*) FROM absence_seen").fetchone()[0], 0)
        with self.assertRaises(MirrorError) as caught:
            mirror.absence_rotation(OPS, budget_seconds=60, workers=5)
        self.assertEqual(caught.exception.code, "invalid_workers")

    def test_a_scan_left_to_close_closes_beside_the_refreshes_and_counts_each_key_once(self):
        # 12-16: scans 40/41 read their 24,544 and 58,702 Portal keys in seconds and then
        # had 9M and 31.7M mirror rows to close, in only the rotation's 360 s a cycle
        # (~40 h). A close reads no Portal page: it now runs for the sync's whole budget,
        # during the refreshes, and the rotation leaves it to that closer.
        import time
        import integrations.source_mirror_absence as sm
        for n in (1, 10, 60):
            with self.subTest(n=n), patch.object(sm, "SCAN_FINISH_KEYS", 7):
                self.path = Path(self.directory.name) / f"close-{n}.sqlite"
                big, other = f"public.big{n}", f"public.other{n}"
                generated_relation(self.fake, big, n + 20)
                generated_relation(self.fake, other, 6, start=1000)
                mirror = self.mirror()
                mirror.sync(OPS, relations=[big, other])
                gone = {r["id"] for r in self.fake.tables[big][:n]}
                self.fake.tables[big] = [r for r in self.fake.tables[big]
                                         if r["id"] not in gone]
                self.fake.tables[other].pop()
                self.clock.advance(5)
                calls = []
                with patch.object(mirror, "_past", side_effect=lambda d: (
                        calls.append(d) or len(calls) > 1) if d is not None else False):
                    with self.assertRaises(MirrorError):   # keys read, close cut short
                        mirror._scan_absence(big, "plx", deadline=1e18)
                row = self.db().execute("SELECT state, cursor, pages FROM absence_scan "
                                        "WHERE relation = ?", (big,)).fetchone()
                self.assertEqual((row[0], row[1]), ("in_progress", None))
                self.assertGreater(row[2], 0)
                self.clock.advance(60)
                real, closed_during = mirror._sync_one, []

                def refresh_waiting_for_the_close(name, **step):
                    # the refresh does not return until the closer has closed the scan
                    # (or 10 s): only a closer beside the refreshes can close it by then
                    probe = sqlite3.connect(str(self.path))
                    try:
                        for _ in range(200):
                            state = probe.execute(
                                "SELECT state FROM absence_scan WHERE relation = ? "
                                "ORDER BY scan_id DESC LIMIT 1", (big,)).fetchone()[0]
                            if state == "complete":
                                closed_during.append(name)
                                break
                            time.sleep(0.05)
                    finally:
                        probe.close()
                    return real(name, **step)
                with patch.object(mirror, "_sync_one",
                                  side_effect=refresh_waiting_for_the_close):
                    report = mirror.sync(OPS, relations=[big, other], budget_seconds=3600,
                                         absence_rotation_seconds=300)
                self.assertTrue(closed_during, "the close waited for the rotation")
                closes = report["absence_closes"]
                self.assertEqual(closes["relations"], [big])
                self.assertEqual([(s["relation"], s["outcome"], s["keys_missing"])
                                  for s in closes["scans"]], [(big, "complete", n)])
                self.assertEqual((report["close_scans_complete"],
                                  report["close_scans_failed"]), (1, 0))
                rotation = report["absence_rotation"]
                self.assertEqual(rotation["closed_beside"], [big])
                self.assertNotIn(big, [s["relation"] for s in rotation["scans"]])
                self.assertEqual({s["relation"]: s["keys_missing"] for s in rotation["scans"]},
                                 {other: 1})
                # every gone key marked once, its removal opened once; nothing else
                self.assertEqual(set(self.by_id(mirror.rows(OPS, big, max_staleness=3600))),
                                 {r["id"] for r in self.fake.tables[big]})
                db = self.db()
                self.assertEqual(db.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT key_json) FROM row_removal "
                    "WHERE relation = ? AND until IS NULL", (big,)).fetchone(), (n, n))
                self.assertEqual(db.execute(
                    "SELECT row_count, absent_count FROM relation_state WHERE relation = ?",
                    (big,)).fetchone(), (20, n))
                self.assertTrue(mirror._absences_indexed(big))
                mirror.close()

    def test_every_committed_step_of_a_scan_is_its_progress(self):
        # A stalled rotation must show within hours (output_late:portal_absence_rotation
        # reads absence_scan.progress_at), not only once a relation is a week unconfirmed.
        generated_relation(self.fake, "public.big", 9)
        mirror = self.mirror(page_size=3)
        mirror.sync(OPS, relations=["public.big"])
        self.clock.advance(5)
        self.fake.fail_after["public.big"] = 1
        with self.assertRaises(MirrorError):
            mirror.scan_absence(OPS, "public.big")
        first = self.db().execute("SELECT progress_at FROM absence_scan").fetchone()[0]
        self.assertEqual(first, "2026-09-29T12:00:05.000000Z")
        del self.fake.fail_after["public.big"]
        self.clock.advance(30)
        mirror.scan_absence(OPS, "public.big")
        row = self.db().execute("SELECT state, progress_at FROM absence_scan").fetchone()
        self.assertEqual(tuple(row), ("complete", "2026-09-29T12:00:35.000000Z"))

    def test_the_alarm_table_reads_the_rotations_progress_from_the_hosts_mirror(self):
        # the shipped output_late row, read from a mirror where the host keeps it: on time
        # within 4 h of the last step, late after
        from datetime import timedelta
        from operating import ops_alarms_outputs as outputs
        from operating.ingest_forever import portal_mirror
        state = Path(self.directory.name) / "state"
        self.path = portal_mirror(state)
        generated_relation(self.fake, "public.big", 4)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        mirror.scan_absence(OPS, "public.big")
        mirror.close()
        name = outputs.NAME + "portal_absence_rotation"
        for hours, late in ((1, False), (5, True)):
            found = {c["name"]: c for c in outputs.checks(
                state, self.clock() + timedelta(hours=hours), None, {}, {})}[name]
            self.assertEqual(found["state"], "breach" if late else "ok", found)

    def test_a_close_stopped_by_the_budget_resumes_and_counts_each_key_once(self):
        import integrations.source_mirror_absence as sm
        generated_relation(self.fake, "public.big", 30)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        gone = {0, 7, 14, 29}
        self.fake.tables["public.big"] = [r for r in self.fake.tables["public.big"]
                                          if r["id"] not in gone]
        self.clock.advance(5)
        real_past, calls = mirror._past, []

        def past_after_two_ranges(deadline):
            calls.append(deadline)
            return len(calls) > 2 and deadline is not None

        with patch.object(sm, "SCAN_FINISH_KEYS", 10), \
                patch.object(mirror, "_past", side_effect=lambda d: (
                    past_after_two_ranges(d) if d is not None else real_past(d))), \
                patch.object(mirror, "_read_page", wraps=mirror._read_page):
            with self.assertRaises(MirrorError) as caught:
                mirror._scan_absence("public.big", "plx", deadline=1e18)
        self.assertEqual(caught.exception.code, "sync_budget_exhausted")
        row = self.db().execute("SELECT state, finish_json FROM absence_scan").fetchone()
        self.assertEqual(row[0], "in_progress")
        self.assertFalse(json.loads(row[1])["complete"])
        with patch.object(sm, "SCAN_FINISH_KEYS", 10):
            scan = mirror.scan_absence(OPS, "public.big")
        self.assertEqual((scan["state"], scan["keys_missing"]), ("complete", len(gone)))
        self.assertEqual(set(self.by_id(mirror.rows(OPS, "public.big", max_staleness=3600))),
                         set(range(30)) - gone)

    def test_a_close_keeps_counts_a_sync_writes_between_ranges_and_survives_a_new_revision(self):
        import integrations.source_mirror_absence as sm
        generated_relation(self.fake, "public.big", 30)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        gone = {3, 17, 25}
        self.fake.tables["public.big"] = [r for r in self.fake.tables["public.big"]
                                          if r["id"] not in gone]
        self.clock.advance(5)
        calls = []
        with patch.object(sm, "SCAN_FINISH_KEYS", 10), \
                patch.object(mirror, "_past", side_effect=lambda d: (
                    calls.append(d) or len(calls) > 2) if d is not None else False):
            with self.assertRaises(MirrorError):
                mirror._scan_absence("public.big", "plx", deadline=1e18)
        # between ranges a sync writes the counts (one more row read) and the catalog moves
        self.db().execute("UPDATE relation_state SET row_count = row_count + 1 "
                          "WHERE relation = 'public.big'").connection.commit()
        self.fake.catalog["public.big"]["columns"].append("note")
        with patch.object(sm, "SCAN_FINISH_KEYS", 10):
            scan = mirror.scan_absence(OPS, "public.big")
        self.assertEqual((scan["state"], scan["keys_missing"], scan["resumed"]),
                         ("complete", len(gone), 1))
        state = self.db().execute("SELECT row_count, absent_count FROM relation_state "
                                  "WHERE relation = 'public.big'").fetchone()
        self.assertEqual(tuple(state), (30 - len(gone) + 1, len(gone)))
        self.assertEqual(set(self.by_id(mirror.rows(OPS, "public.big", max_staleness=3600))),
                         set(range(30)) - gone)

    def test_a_locked_mirror_is_said_in_the_rotation_never_an_uncaught_error(self):
        # 12-15/16: another writer held the mirror's write lock past the 10 s busy timeout as
        # the rotation began dropping an earlier scan's keys; the "database is locked" was
        # uncaught, the whole Portal sync ended uncaught:OperationalError and no absence scan
        # had run since 12-09. Now the drop waits under a scan's lock rules and a busy store
        # is said in the report; the scans still take their turns.
        import integrations.source_mirror as smod
        generated_relation(self.fake, "public.big", 10)
        mirror = self.mirror(_busy_timeout_ms=100)
        mirror.sync(OPS, relations=["public.big"])
        self.clock.advance(60)
        holder = sqlite3.connect(str(self.path), timeout=0)
        self.addCleanup(holder.close)
        drop = mirror._drop_scan_keys

        calls = []

        def held_while_dropping(deadline):   # another writer holds the lock at that moment
            calls.append(deadline)
            if len(calls) > 1:               # a scan's own close: the lock is free again
                return drop(deadline)
            holder.execute("BEGIN IMMEDIATE")
            try:
                return drop(deadline)
            finally:
                holder.execute("ROLLBACK")
        with patch.object(smod, "LOCK_WAIT_ALLOWANCE_SECONDS", 0.3), \
                patch.object(mirror, "_drop_scan_keys", side_effect=held_while_dropping):
            report = mirror.sync(OPS, relations=["public.big"], absence_rotation_seconds=300)
        rotation = report["absence_rotation"]
        self.assertEqual({k: rotation["earlier_keys"][k] for k in ("dropped", "error_code")},
                         {"dropped": 0, "error_code": "mirror_store_busy"})
        self.assertEqual(rotation["scans_complete"], 1, rotation)      # the scans still took their turns
        report = mirror.sync(OPS, relations=["public.big"], absence_rotation_seconds=300)
        self.assertEqual(set(report["absence_rotation"]["earlier_keys"]), {"dropped", "seconds"})
        self.assertEqual(report["absence_rotation"]["earlier_keys"]["dropped"], 0)
        # the host keeps a report's whole numbers: what the rotation did is among them
        from operating.ingest_forever import _numeric
        kept = _numeric(report)
        self.assertEqual({k for k in kept if k.startswith("rotation_")},
                         {"rotation_scans_complete", "rotation_scans_failed",
                          "rotation_keys_seen", "rotation_seconds", "rotation_drop_seconds"})
        self.assertEqual((kept["rotation_scans_complete"], kept["rotation_keys_seen"]), (1, 10))

    def test_sync_without_a_budget_gives_the_rotation_its_seconds_after_the_refreshes(self):
        generated_relation(self.fake, "public.big", 5)
        mono = [0.0]
        mirror = self.mirror(monotonic=lambda: mono[0])
        mirror.sync(OPS, relations=["public.big"])
        self.fake.tables["public.big"].pop()
        self.clock.advance(60)
        real = mirror._sync_one

        def slow(*a, **k):   # refreshes that outlast the rotation's seconds
            mono[0] += 500
            return real(*a, **k)
        with patch.object(mirror, "_sync_one", side_effect=slow):
            report = mirror.sync(OPS, relations=["public.big"], absence_rotation_seconds=300)
        self.assertEqual(report["absence_rotation"]["keys_missing"], 1)

    def test_sync_reserves_the_rotation_share_of_its_budget(self):
        generated_relation(self.fake, "public.big", 5)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        self.fake.tables["public.big"].pop()
        self.clock.advance(60)
        with self.assertRaises(MirrorError) as caught:
            mirror.sync(OPS, relations=["public.big"], budget_seconds=100,
                        absence_rotation_seconds=100)
        self.assertEqual(caught.exception.code, "invalid_budget")
        report = mirror.sync(OPS, relations=["public.big"], budget_seconds=600,
                             absence_rotation_seconds=300)
        self.assertEqual(report["absence_rotation"]["keys_missing"], 1)
        self.assertIsNone(mirror.sync(OPS, relations=["public.big"])["absence_rotation"])

    def test_interrupted_scan_resumes_and_marks_nothing_until_complete(self):
        generated_relation(self.fake, "public.big", 9)
        mirror = self.mirror(page_size=3)
        mirror.sync(OPS, relations=["public.big"])
        self.fake.tables["public.big"] = self.fake.tables["public.big"][1:]
        self.clock.advance(5)
        self.fake.fail_after["public.big"] = 1
        with self.assertRaises(MirrorError):
            mirror.scan_absence(OPS, "public.big")
        self.assertEqual(mirror.coverage(OPS)["rows_missing_total"], 0)
        del self.fake.fail_after["public.big"]
        scan = mirror.scan_absence(OPS, "public.big")
        self.assertEqual((scan["resumed"], scan["pages"], scan["keys_missing"]), (1, 3, 1))

    def test_a_second_scan_of_a_relation_fails_busy_and_leaves_the_owners_scan(self):
        # CAPTURE-004: a manual run beside the ingest cycle must never resume (and
        # interleave pages into) the scan another process owns.
        import fcntl
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.assembly_order", "public.customer"])
        self.fake.tables["public.assembly_order"].pop()
        self.clock.advance(60)
        locks = Path(f"{mirror._path}.scan-locks")
        locks.mkdir()
        lock_file = locks / f"{sha256(b'public.assembly_order').hexdigest()[:24]}.lock"
        with open(lock_file, "a+b") as owner:
            fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(MirrorError) as caught:
                mirror.scan_absence(OPS, "public.assembly_order")
            self.assertEqual(caught.exception.code, "absence_scan_busy")
            self.assertEqual(self.db().execute(
                "SELECT COUNT(*) FROM absence_scan WHERE relation = "
                "'public.assembly_order'").fetchone()[0], 0)
            # another relation's scan is not held up by it
            self.assertEqual(mirror.scan_absence(OPS, "public.customer")["state"], "complete")
            # in a sync the capture stands and the scan is reported failed, not done
            self.clock.advance(60)
            run = {r["relation"]: r for r in mirror.sync(
                OPS, relations=["public.assembly_order"], absence_scan=True)["runs"]}
            self.assertEqual(run["public.assembly_order"]["outcome"], "captured")
            self.assertTrue(run["public.assembly_order"]["absence_scan"]["error"]
                            .startswith("absence_scan_busy"))
            self.assertEqual(mirror.coverage(OPS)["rows_missing_total"], 0)
        # released (the owner ended): the scan runs and marks the deleted row
        scan = mirror.scan_absence(OPS, "public.assembly_order")
        self.assertEqual((scan["state"], scan["keys_missing"]), ("complete", 1))

    def test_scan_requires_a_completed_capture(self):
        mirror = self.mirror()
        with self.assertRaises(MirrorError) as caught:
            mirror.scan_absence(OPS, "public.customer")
        self.assertEqual(caught.exception.code, "not_mirrored")


class BatchResolveTests(SyncTestCase):
    def test_batch_equals_single_resolve_for_every_outcome(self):
        mirror = self.mirror()
        rows = self.by_id(mirror.rows(OPS, "public.assembly_order"))
        old = rows[10718]["citation"]
        self.fake.update("public.assembly_order", 10718, lotno="L-9",
                         audittimestampmodified="2026-09-29T11:59:00")
        self.clock.advance(1000)
        mirror.rows(OPS, "public.assembly_order")
        customer = mirror.rows(OPS, "public.customer")["rows"][0]["citation"]
        shipments = mirror.rows(OPS, "silver.shipments")["rows"][0]["citation"]
        handles = [old, rows[10719]["citation"], customer, shipments, "not a handle",
                   make_citation("public.assembly_order", {"id": 1}, 1, mirror.generation),
                   make_citation("public.assembly_order", {"id": 10719}, 1, "0" * 16),
                   make_citation("public.assembly_order", {"id": 10719}, 99,
                                 mirror.generation),
                   make_citation("public.app_quote", {"id": 1}, 1, mirror.generation)]
        audience = dict(ALL)
        audience["silver.*"] = []
        mirror.set_audience_map(audience)
        batch = mirror.resolve_citations(handles, OPS)
        singles = [mirror.resolve_citation(handle, OPS) for handle in handles]
        self.assertEqual(batch["results"], singles)
        self.assertEqual([item.get("status") or item["error"] for item in batch["results"]],
                         ["superseded", "current", "current", "not_visible", "invalid_handle",
                          "not_found", "capture_unknown", "capture_unknown", "not_found"])
        self.assertEqual(batch["ok_count"], 3)
        self.assertEqual(batch["results"][0]["row"]["lotno"], "L-1")
        with self.assertRaises(MirrorError):
            mirror.resolve_citations("api://x", OPS)

    def test_query_count_does_not_grow_with_the_number_of_handles(self):
        generated_relation(self.fake, "public.big", 400)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        handles = [item["citation"] for item in
                   mirror.rows(OPS, "public.big", limit=500, max_staleness=3600)["rows"]]
        statements = []
        mirror._db.set_trace_callback(statements.append)
        mirror.resolve_citations(handles[:5], OPS)
        small = len([s for s in statements if s.lstrip().upper().startswith("SELECT")])
        statements.clear()
        mirror.resolve_citations(handles, OPS)
        large = len([s for s in statements if s.lstrip().upper().startswith("SELECT")])
        mirror._db.set_trace_callback(None)
        self.assertEqual(small, large)

    def test_five_thousand_handles_resolve_in_under_three_seconds(self):
        generated_relation(self.fake, "public.big", 5200)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        handles = [make_citation("public.big", {"id": index}, 1, mirror.generation)
                   for index in range(5000)]
        started = time.perf_counter()
        batch = mirror.resolve_citations(handles, OPS)
        elapsed = time.perf_counter() - started
        self.assertEqual(batch["ok_count"], 5000)
        self.assertEqual(batch["results"][4321]["row"]["code"], "C-4321")
        self.assertEqual(batch["results"][4321]["lineage"], "fm_bronze")
        self.assertLess(elapsed, 3.0)


class SqlFilterTests(SyncTestCase):
    CELLS = [None, 0, 5, -5, 12, 2 ** 62, 5.0, 5.5, "5", "05", "+5", "5.0", "abc", "Abc",
             "abcdef", "", "true", True, False, {"a": 1}, ["x"], "2026-09-29", "9" * 25,
             int("9" * 19)]

    def test_sql_prefilter_never_drops_an_exact_match(self):
        values = [0, 5, -5, 5.0, 5.5, "5", "05", "+5", "5.0", "abc", "ab", "true", "false",
                  '{"a":1}', '["x"]', "", "9" * 25, "9" * 19, int("9" * 19), 2 ** 70]
        predicates = ([(op, value) for op in ("eq", "gte", "lte") for value in values] +
                      [("prefix", value) for value in values
                       if isinstance(value, str) and value] +
                      [("in", [5, "abc", 5.5]), ("in", ["true", "05"]), ("is_null", True),
                       ("is_null", False)])
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE t (n INTEGER, row_json TEXT)")
        rows = [{"c": cell} for cell in self.CELLS] + [{}]
        db.executemany("INSERT INTO t VALUES (?, ?)",
                       [(index, json.dumps(row)) for index, row in enumerate(rows)])
        for op, value in predicates:
            clause, params = _sql_prefilter("c", op, value)
            kept = {n for (n,) in db.execute(f"SELECT n FROM t WHERE {clause}", params)}
            exact = {index for index, row in enumerate(rows) if _matches(row, "c", op, value)}
            self.assertLessEqual(exact, kept, (op, value))

    def test_rows_filter_in_sql_and_return_exactly_the_full_scan_result(self):
        generated_relation(self.fake, "public.big", 60)
        mirror = self.mirror()
        mirror.sync(OPS, relations=["public.big"])
        statements = []
        mirror._db.set_trace_callback(statements.append)
        result = mirror.rows(OPS, "public.big", where=[["code", "eq", "C-17"]],
                             max_staleness=3600)
        mirror._db.set_trace_callback(None)
        self.assertEqual([item["key"]["id"] for item in result["rows"]], [17])
        self.assertTrue(any("json_extract(row_json" in s and "FROM row_current" in s
                            for s in statements))
        for where in ([["qty", "gte", 5]], [["code", "prefix", "C-1"]],
                      [["qty", "in", ["1", 2]]], [["id", "eq", "17"]],
                      [["code", "is_null", False], ["qty", "lte", "2"]]):
            filtered = mirror.rows(OPS, "public.big", where=where, limit=500,
                                   max_staleness=3600)
            everything = mirror.rows(OPS, "public.big", limit=500, max_staleness=3600)
            expected = [item["key"]["id"] for item in everything["rows"]
                        if all(_matches(self.fake_row(item), *clause) for clause in where)]
            self.assertEqual([item["key"]["id"] for item in filtered["rows"]], expected, where)

    @staticmethod
    def fake_row(item):
        return item["row"]


class LineageTests(SyncTestCase):
    def test_bundled_ingest_config_is_valid(self):
        config = load_ingest_config()
        self.assertEqual(config["sync"]["page_size"], 5000)
        self.assertTrue({rule["lineage"] for rule in config["lineage_rules"]} <= LINEAGES)
        # The row bound clears the largest relation measured live on 2026-10-29
        # (public.app_manufacturing_order_line, 31,658,270 rows), and a mirror accepts it.
        bound = config["sync"]["max_rows_per_relation"]
        self.assertGreater(bound, 31_658_270)
        self.assertLessEqual(bound, MAX_ROWS_PER_RELATION_CAP)
        self.mirror(**mirror_options(config)).close()
        with self.assertRaises(ValueError):
            self.mirror(max_rows_per_relation=MAX_ROWS_PER_RELATION_CAP + 1)
        for bad in ({"schema": "x"}, {"schema": "plx-source-mirror-ingest/v1",
                                       "sync": {"page_size": 9000}},
                    {"schema": "plx-source-mirror-ingest/v1",
                     "sync": {"max_rows_per_relation": MAX_ROWS_PER_RELATION_CAP + 1}},
                    {"schema": "plx-source-mirror-ingest/v1",
                     "lineage_rules": [{"id": "a", "relations": ["public.*"],
                                        "lineage": "production"}]}):
            with self.assertRaises(ValueError):
                load_ingest_config(bad)

    def test_rows_citations_and_coverage_carry_declared_lineage(self):
        self.fake.tables["public.app_sales_order"] += [
            {"id": 3, "order_number": "OR3", "po_reference": "PO-3", "total_amount": "1",
             "custom_fields": {"sageOrdUniq": " 70123 "}, "updated_at": "2026-09-29T09:00:00"},
            {"id": 4, "order_number": "OR4", "po_reference": "PO-4", "total_amount": "1",
             "custom_fields": {"source": "gold-so-bridge", "fmId": "9"},
             "updated_at": "2026-09-29T09:00:00"},
            {"id": 5, "order_number": "OR5", "po_reference": "PO-5", "total_amount": "1",
             "custom_fields": {"sageOrdUniq": "  "}, "updated_at": "2026-09-29T09:00:00"}]
        mirror = self.mirror()
        mirror.sync(OPS)
        orders = self.by_id(mirror.rows(OPS, "public.app_sales_order", max_staleness=3600))
        self.assertEqual({key: item["lineage"] for key, item in orders.items()},
                         {1: "gold_native_staging", 2: "gold_etl_from_fm",
                          3: "gold_etl_from_sage", 4: "gold_native_staging",
                          5: "gold_native_staging"})
        resolved = mirror.resolve_citation(orders[4]["citation"], OPS)
        self.assertEqual((resolved["lineage"], resolved["lineage_rule"]),
                         ("gold_native_staging", "sales_order_portal_bridge"))
        coverage = {item["relation"]: item["lineage_counts"]
                    for item in mirror.coverage(OPS)["relations"]}
        self.assertEqual(coverage["sage.po_header"], {"sage_bronze": 3})
        self.assertEqual(coverage["silver.shipments"], {"silver_view": 3})
        self.assertEqual(coverage["public.customer"], {"fm_bronze": 2})
        candidates = mirror.resolve(OPS, "OR4")["candidates"]
        self.assertEqual([item["lineage"] for item in candidates], ["gold_native_staging"])

    def test_a_rule_change_reclassifies_stored_rows_and_versions(self):
        mirror = self.mirror()
        citation = mirror.rows(OPS, "public.customer")["rows"][0]["citation"]
        mirror.close()
        rules = [{"id": "customers_native", "relations": ["public.customer"],
                  "when": [["code", "prefix", "C"]], "lineage": "gold_native_staging"}]
        reopened = self.mirror(lineage_rules=rules)
        self.assertEqual(reopened.resolve_citation(citation, OPS)["lineage"],
                         "gold_native_staging")
        reopened.close()
        # No matching rule at all: lineage None (unknown), the row is never dropped.
        bare = self.mirror(lineage_rules=[])
        self.assertIsNone(bare.rows(OPS, "public.customer")["rows"][0]["lineage"])

    def test_a_file_from_before_lineage_and_absence_columns_is_migrated(self):
        mirror = self.mirror()
        citation = mirror.rows(OPS, "public.customer")["rows"][0]["citation"]
        mirror.close()
        with contextlib.closing(sqlite3.connect(str(self.path))) as db:
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' "
                                      "AND (name LIKE 'change_%' OR name LIKE 'key_log_%')").fetchall():
                db.execute(f"DROP TRIGGER {name}")   # a file that old had no change counters or key log
            for table, columns in (("row_current", ("missing_from_source_since",
                                                    "missing_basis", "lineage",
                                                    "lineage_basis")),
                                   ("row_version", ("lineage", "lineage_basis"))):
                for column in columns:
                    db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            db.execute("DROP TABLE relation_lineage")
            db.commit()
        reopened = self.mirror()
        resolved = reopened.resolve_citation(citation, OPS)
        self.assertTrue(resolved["ok"])
        self.assertEqual(resolved["lineage"], "fm_bronze")


class UnchangedRowsTests(SyncTestCase):
    """Live 2026-10-27: the mirror (248 relations, 3.7 GB) wrote about 4.6 GB of WAL in 25
    minutes, a rewrite of every row each round: every full traversal staged each row and
    updated each unchanged one for its sighting. A row seen unchanged is now not written;
    its sighting is the relation's (``seen_through_*``)."""

    def fill(self, n: int, *, since: bool = False):
        self.fake.catalog, self.fake.tables = {}, {}
        generated_relation(self.fake, "public.wide", n, since=since)
        for index, row in enumerate(self.fake.tables["public.wide"]):
            row["pad"] = "x" * 300
            row["updated_at"] = f"2026-09-{1 + index % 27:02d}T{index % 24:02d}:00:00Z"
        self.fake.catalog["public.wide"]["columns"].append("pad")
        mirror = self.mirror()
        mirror.sync(OPS)
        return mirror

    def writes(self, mirror, run) -> tuple[int, int]:
        """(row_current and row_version rows written, WAL bytes) of ``run()``: a reader's
        snapshot held over it keeps every WAL frame it wrote."""
        db = mirror._db
        db.execute("CREATE TEMP TABLE IF NOT EXISTS row_writes (n INTEGER)")
        db.execute("DELETE FROM temp.row_writes")
        for table in ("row_current", "row_version"):
            for event in ("INSERT", "UPDATE", "DELETE"):
                db.execute(f"CREATE TEMP TRIGGER IF NOT EXISTS w_{table}_{event} AFTER "
                           f"{event} ON main.{table} BEGIN INSERT INTO row_writes "
                           "VALUES (1); END")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        reader = sqlite3.connect(self.path)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM row_current").fetchone()
        try:
            run()
            wal = wal_bytes(self.path)
        finally:
            reader.execute("COMMIT")
        return db.execute("SELECT COUNT(*) FROM temp.row_writes").fetchone()[0], wal

    def test_an_identical_full_traversal_writes_no_row_at_any_cardinality(self):
        for n in (1, 10, 60, 600):
            with self.subTest(rows=n):
                self.path = Path(self.directory.name) / f"wide-{n}" / "mirror.sqlite"
                mirror = self.fill(n)
                filled = self.writes(mirror, lambda: mirror.refresh(OPS, "public.wide",
                                                                    full=True))
                self.clock.advance(60)
                fill_rows, _ = filled
                again_rows, again_wal = self.writes(
                    mirror, lambda: mirror.refresh(OPS, "public.wide", full=True))
                self.assertEqual(fill_rows, 0)
                self.assertEqual(again_rows, 0)
                ids = [json.loads(k)["id"] for (k,) in mirror._db.execute(
                    "SELECT key_json FROM row_current WHERE relation = 'public.wide' AND "
                    "absent_since_capture IS NULL")]
                self.assertEqual(sorted(ids), list(range(n)))   # none lost or duplicated
                self.assertEqual(mirror._db.execute(
                    "SELECT COUNT(*) FROM row_version").fetchone()[0], 0)
                if n == 600:
                    # Against the first fill of the same rows: a whole rewrite before.
                    fresh = Path(self.directory.name) / "fresh" / "mirror.sqlite"
                    self.path = fresh
                    first = self.mirror()
                    _, fill_wal = self.writes(first, lambda: first.sync(OPS))
                    # What is left is per page (progress, capture) and per key (stage_seen).
                    self.assertLess(again_wal, fill_wal / 5, (again_wal, fill_wal))

    def test_sightings_absences_and_versions_stay_exact_without_row_writes(self):
        from ontology.project import MirrorCaptures

        mirror = self.fill(5)
        citation = mirror.rows(OPS, "public.wide")["rows"][2]["citation"]
        self.clock.advance(3600)
        mirror.refresh(OPS, "public.wide", full=True)     # every row seen unchanged
        seen_at = mirror._state("public.wide")["seen_through_at"]
        resolved = mirror.resolve_citation(citation, OPS)
        self.assertEqual((resolved["content_last_seen_at"], resolved["upstream_presence"]),
                         (seen_at, "observed_in_latest_full_traversal"))
        with MirrorCaptures(self.path) as captures:
            before = captures.records(["public.wide"])
            current = {r.row["id"]: r for r in before["public.wide"]}
            self.assertEqual({r.last_seen_at for r in current.values()}, {seen_at})
            print_before = captures.fingerprint(["public.wide"])
        # One row changes, one leaves the source; three stay as they were.
        table = self.fake.tables["public.wide"]
        table[2]["qty"] = "changed"
        gone = table.pop(4)
        self.clock.advance(3600)
        changes, _ = self.writes(mirror, lambda: mirror.refresh(OPS, "public.wide", full=True))
        self.assertLessEqual(changes, 4)   # the changed row: version, delete, insert; the absent row
        superseded = mirror.resolve_citation(citation, OPS)
        self.assertTrue(superseded["changed_since"])
        # The superseded content was last seen by the traversal that saw it unchanged.
        self.assertEqual(superseded["content_last_seen_at"], seen_at)
        missing = mirror.rows(OPS, "public.wide", include_missing=True)["rows"]
        absent = [r for r in missing if r["row"]["id"] == gone["id"]]
        self.assertEqual(len(absent), 1)
        self.assertIn("missing_from_source_since", absent[0])
        latest = mirror._state("public.wide")["seen_through_at"]
        with MirrorCaptures(self.path) as captures:
            after = captures.records(["public.wide"])
            records = list(after["public.wide"])
            self.assertNotEqual(captures.fingerprint(["public.wide"]), print_before)
        old = [r for r in records if r.row["id"] == 2 and r.superseded_at]
        self.assertEqual([r.last_seen_at for r in old], [seen_at])
        kept = [r for r in records if r.superseded_at is None and r.row["id"] in (0, 1, 3)]
        self.assertEqual({r.last_seen_at for r in kept}, {latest})
        gone_record = [r for r in records if r.row["id"] == gone["id"]]
        self.assertEqual([r.last_seen_at for r in gone_record], [seen_at])
        # Back again unchanged: its absence is lifted and it is seen by that traversal.
        table.append(gone)
        self.clock.advance(3600)
        mirror.refresh(OPS, "public.wide", full=True)
        back = mirror.resolve_citation(absent[0]["citation"], OPS)
        self.assertNotIn("missing_from_source_since", back)
        self.assertEqual(back["content_last_seen_at"],
                         mirror._state("public.wide")["seen_through_at"])

    def test_a_key_scan_lifting_an_absence_never_claims_the_traversal_saw_the_row(self):
        mirror = self.fill(3)
        table = self.fake.tables["public.wide"]
        gone = table.pop(1)
        self.clock.advance(60)
        mirror.refresh(OPS, "public.wide", full=True)   # marks it absent
        marked_at = mirror._state("public.wide")["seen_through_at"]
        citation = mirror.rows(OPS, "public.wide", include_missing=True)["rows"][1]["citation"]
        before = mirror.resolve_citation(citation, OPS)["content_last_seen_at"]
        self.assertLess(before, marked_at)
        table.insert(1, gone)
        self.clock.advance(60)
        mirror.scan_absence(OPS, "public.wide")         # the key is back, content unread
        lifted = mirror.resolve_citation(citation, OPS)
        self.assertNotIn("missing_from_source_since", lifted)
        self.assertEqual(lifted["content_last_seen_at"], before)


class ProbeTests(SyncTestCase):
    def build_catalog(self, count):
        self.fake.catalog, self.fake.tables = {}, {}
        for index in range(count):
            schema = ("public", "silver", "sage")[index % 3]
            generated_relation(self.fake, f"{schema}.probe_rel_{index:02d}", 60,
                               since=index % 2 == 0, start=index * 1000)
            for row in self.fake.tables[f"{schema}.probe_rel_{index:02d}"]:
                row["code"] = "SECRET-VALUE-" + str(row["id"])

    def test_probe_syncs_93_relations_and_reports_counts_only(self):
        self.build_catalog(93)
        client = WorkbenchReadApiClient(BASE, KEY, fetch=self.fake)
        report = full_coverage_probe(client, self.path, resolve_sample=5000,
                                     retry_delay_seconds=0, sleep=self.sleeps.append)
        self.assertEqual(report["relation_count"], 93)
        self.assertEqual(report["catalog_relation_count"], 93)
        self.assertEqual(report["complete_relation_count"], 93)
        self.assertTrue(report["all_served_complete"])
        self.assertTrue(report["complete_equals_catalog"])
        self.assertEqual(report["rows_current_total"], 93 * 60)
        self.assertEqual(report["handles_resolved"], 5000)
        self.assertTrue(report["resolve_all_ok"])
        self.assertTrue(report["batch_resolve_under_3s"])
        self.assertEqual(report["lineage_totals"],
                         {"fm_bronze": 31 * 60, "silver_view": 31 * 60, "sage_bronze": 31 * 60})
        self.assertEqual(report["relations"]["public.probe_rel_00"],
                         {"complete": True, "rows_current": 60, "rows_missing": 0,
                          "rows_deleted": 0, "pages": 1, "records": 60})
        text = json.dumps(report)
        self.assertNotIn("SECRET-VALUE", text)
        self.assertNotIn("api://", text)

    def test_probe_captures_ordered_relations_first_and_reports_their_outcomes(self):
        self.build_catalog(6)
        client = WorkbenchReadApiClient(BASE, KEY, fetch=self.fake)
        first = ["silver.probe_rel_04", "public.probe_rel_03", "public.not_served_here"]
        report = full_coverage_probe(client, self.path, resolve_sample=10, order=first,
                                     retry_delay_seconds=0, sleep=self.sleeps.append)
        rows_paths = [path for path in self.fake.paths if path.endswith("/rows")]
        self.assertEqual(rows_paths[:2], ["/v1/relations/silver.probe_rel_04/rows",
                                          "/v1/relations/public.probe_rel_03/rows"])
        self.assertEqual(report["capture_order"], "ordered_first")
        self.assertEqual(report["ordered_in_catalog_count"], 2)
        self.assertEqual(report["ordered_run_outcomes"], {"captured": 2})
        self.assertEqual(report["complete_relation_count"], 6)
        plain = full_coverage_probe(client, self.path.with_name("plain.sqlite"),
                                    resolve_sample=0, retry_delay_seconds=0)
        self.assertNotIn("capture_order", plain)

    def test_probe_cli_through_live_read_probes(self):
        from scripts import live_read_probes as probes
        self.build_catalog(4)
        client = WorkbenchReadApiClient(BASE, KEY, fetch=self.fake)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = probes.main(["mirror-full-coverage", "--db", str(self.path),
                                "--resolve-sample", "10"], environ={},
                               clients={"mirror-full-coverage": client})
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual((report["complete_relation_count"], report["handles_resolved"]),
                         (4, 10))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(probes.main(["mirror-full-coverage"], environ={}), 1)
        self.assertEqual(json.loads(err.getvalue())["error"], "LookupError")

    def test_spec_is_valid_get_only_and_counts_only(self):
        from verify import live_verify as lv
        spec = json.loads((lv.ROOT / lv.SPECS_DIR_NAME / "mirror.full_coverage.json")
                          .read_text())
        self.assertEqual(lv.validate_spec(spec), [])
        self.assertEqual(spec["command"][2], "scripts.live_read_probes")
        self.assertIn(spec["command"][2], lv.ALLOWED_MODULES)
        self.assertEqual(spec["expect"]["json_min"]["catalog_relation_count"], 93)
        self.assertEqual(spec["expect"]["json_min"]["handles_resolved"], 5000)
        self.assertTrue(spec["expect"]["json_equals"]["batch_resolve_under_3s"])


class CliTests(SyncTestCase):
    def test_coverage_and_cite_batch_run_offline_without_credentials(self):
        from integrations.source_mirror import main
        audience = Path(self.directory.name) / "audience.json"
        audience.write_text(json.dumps({"schema": "plx-source-mirror-audience/v1",
                                        "tenant": "plx", "audiences": ALL}))
        mirror = self.mirror(audience)
        handles = [item["citation"] for item in mirror.rows(OPS, "public.customer")["rows"]]
        mirror.close()
        handles_file = Path(self.directory.name) / "handles.txt"
        handles_file.write_text("\n".join(handles + ["bad"]) + "\n")
        base = ["--db", str(self.path), "--audience", str(audience),
                "--principal", "staff:operations"]
        for command, check in (
                (["coverage"], lambda out: out["complete_relation_count"] == 1),
                (["cite-batch", str(handles_file)],
                 lambda out: (out["count"], out["ok_count"]) == (3, 2))):
            output = io.StringIO()
            with patch.dict("os.environ", {}, clear=True), contextlib.redirect_stdout(output):
                self.assertEqual(main(base + command), 0)
            self.assertTrue(check(json.loads(output.getvalue())), command)
        errors = io.StringIO()
        with patch.dict("os.environ", {}, clear=True), contextlib.redirect_stderr(errors):
            self.assertEqual(main(base + ["sync"]), 2)
        self.assertEqual(json.loads(errors.getvalue())["error"], "source_unavailable")


class TransportTests(unittest.TestCase):
    def test_http_error_keeps_status_retry_after_and_error_code_only(self):
        body = io.BytesIO(b'{"error":{"code":"too-many-connections","message":"secret"}}')
        error = HTTPError("https://api.example.test/v1/x", 503, "busy",
                          {"Retry-After": "12"}, body)

        class Opener:
            def open(self, request, timeout):
                raise error

        with patch("integrations.http.build_opener", return_value=Opener()):
            with self.assertRaises(SourceHttpError) as caught:
                get_json("https://api.example.test/v1/x", {})
        exc = caught.exception
        self.assertIsInstance(exc, SourceUnavailable)
        self.assertEqual((exc.status, exc.retry_after_seconds, exc.error_code),
                         (503, 12.0, "too-many-connections"))
        self.assertEqual(str(exc), "read-only source GET failed: HTTPError")

    def test_retry_after_forms(self):
        from datetime import datetime, timezone
        now = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("30"), 30.0)
        self.assertEqual(retry_after_seconds("Thu, 01 Oct 2026 12:00:45 GMT", now=now), 45.0)
        self.assertEqual(retry_after_seconds("Thu, 01 Oct 2026 11:00:00 GMT", now=now), 0.0)
        for bad in (None, "", "soon", "-5", "1.5"):
            self.assertIsNone(retry_after_seconds(bad))


if __name__ == "__main__":
    unittest.main()
