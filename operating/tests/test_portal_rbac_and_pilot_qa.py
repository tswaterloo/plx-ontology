"""Unit tests for Portal RBAC Level 1-5 policy bridge and Pilot QA acceptance checker."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout

from operating import portal_rbac
from scripts import pilot_qa_gate


VALID_OID = "11111111-2222-3333-4444-555555555555"
VALID_TID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _full_grants(**overrides):
    base = {
        "principals": ["employee:emp-1", "staff:operations", "staff:quality", "staff:finance"],
        "clearance": "restricted",
        "markings": ["finance", "l5", "pii", "purchasing_prices", "quality_controlled"],
        "tools": [
            "ask.query", "ask.sql", "ask.documents", "ask.comms",
            "assist.triage", "assist.draft", "assist.prepare_write",
            "assist.approve", "home.overview", "ops.admin",
        ],
        "write_systems": ["bc", "portal", "mail", "sharepoint", "mc", "calendar", "planner", "teams"],
        "hidden_views": [],
        "people_exclusion_ok": True,
        "excluded_person": False,
        "sso_claims_valid": True,
    }
    base.update(overrides)
    return base


def _valid_sso(level="L5", **overrides):
    claims = {
        "oid": VALID_OID,
        "tid": VALID_TID,
        "active": True,
        "verified_identity": True,
        "excluded_person": False,
        "access_level": level,
    }
    claims.update(overrides)
    return claims


class TestPortalRbac(unittest.TestCase):
    def test_invalid_levels_refused_fail_closed(self) -> None:
        bad_levels = [0, 6, -1, None, True, False, "", "L0", "L6", "admin", 3.5, "9"]
        for bad in bad_levels:
            with self.subTest(level=bad):
                with self.assertRaises(portal_rbac.PortalRbacError) as ctx:
                    portal_rbac.effective_policy(bad, _full_grants())
                self.assertEqual(ctx.exception.code, "invalid_portal_level")

    def test_level_5_executive_still_intersects_and_respects_people_exclusion(self) -> None:
        # Full grants + Level 5
        full = portal_rbac.effective_policy(5, _full_grants(), sso_claims=_valid_sso("L5"))
        self.assertTrue(full.allowed)
        self.assertEqual(full.level_code, "L5")
        self.assertTrue(full.people_exclusion_enforced)
        self.assertTrue(full.two_step_write_required)
        self.assertTrue(full.sso_claims_valid)
        self.assertIn("bc", full.write_systems)
        self.assertIn("mc", full.write_systems)
        self.assertEqual(full.hidden_views, frozenset())

        # Narrow Workbench grants: Level 5 NEVER widens beyond them
        narrow = portal_rbac.effective_policy(
            "L5",
            {
                "principals": ["employee:emp-1"],
                "clearance": "internal",
                "markings": ["quality_controlled"],
                "tools": ["ask.query"],
                "write_systems": ["bc"],
                "hidden_views": ["custom.secret"],
            },
            sso_claims=_valid_sso("L5"),
        )
        self.assertEqual(narrow.tools, frozenset({"ask.query"}))
        # No write-prep tool granted -> write_systems stays empty
        self.assertEqual(narrow.write_systems, frozenset())
        self.assertEqual(narrow.clearance, "internal")
        self.assertEqual(narrow.markings, frozenset({"quality_controlled"}))
        self.assertIn("custom.secret", narrow.hidden_views)

        # Excluded person: Level 5 MUST still fail closed
        excluded = portal_rbac.effective_policy(
            5, _full_grants(excluded_person=True), sso_claims=_valid_sso("L5")
        )
        self.assertFalse(excluded.allowed)
        self.assertEqual(excluded.denied_reason, "people_excluded")
        self.assertEqual(excluded.tools, frozenset())
        self.assertEqual(excluded.write_systems, frozenset())
        self.assertEqual(excluded.hidden_views, portal_rbac.ALL_VIEWS)

        # People exclusion guard unavailable: fail closed even at Level 5
        unavailable = portal_rbac.effective_policy(
            5, _full_grants(people_exclusion_ok=False)
        )
        self.assertFalse(unavailable.allowed)
        self.assertEqual(unavailable.denied_reason, "people_exclusion_unavailable")
        self.assertEqual(unavailable.tools, frozenset())

    def test_level_4_dept_lead_scoped_writes_and_finance_marking(self) -> None:
        pol = portal_rbac.effective_policy(
            4, _full_grants(), department="Finance", sso_claims=_valid_sso("L4")
        )
        self.assertTrue(pol.allowed)
        self.assertEqual(pol.level_code, "L4")
        self.assertEqual(pol.clearance, "confidential")
        self.assertIn("ask.sql", pol.tools)
        self.assertNotIn("assist.approve", pol.tools)
        self.assertIn("bc", pol.write_systems)
        self.assertNotIn("mc", pol.write_systems)
        self.assertIn("finance", pol.markings)
        self.assertNotIn("l5", pol.markings)
        self.assertIn("hr.payroll", pol.hidden_views)
        self.assertEqual(pol.financial_mask, "granted_only")

    def test_level_3_qa_specialist_domains_and_masked_finance(self) -> None:
        pol = portal_rbac.effective_policy(
            "L3", _full_grants(), department="QA/QC", sso_claims=_valid_sso("L3")
        )
        self.assertTrue(pol.allowed)
        self.assertEqual(pol.level, 3)
        self.assertEqual(pol.department_codes, frozenset({"QUALITY", "QA", "QC"}))
        self.assertEqual(pol.clearance, "confidential")
        # Full QA/QC domain records
        for domain in ("batches", "lots", "coas", "sds", "formulas", "qc_tests"):
            self.assertIn(domain, pol.domain_records)
        # Level 3 cannot hold finance/l5 markings or BC/MC writes
        self.assertNotIn("finance", pol.markings)
        self.assertNotIn("l5", pol.markings)
        self.assertIn("quality_controlled", pol.markings)
        self.assertNotIn("bc", pol.write_systems)
        self.assertNotIn("mc", pol.write_systems)
        self.assertEqual(pol.write_systems, frozenset({"portal", "mail", "sharepoint", "planner"}))
        self.assertEqual(pol.financial_mask, "masked")
        self.assertTrue(pol.two_step_write_required)

    def test_level_2_shop_floor_zero_writes_no_hr_finance_exec_mail(self) -> None:
        pol = portal_rbac.effective_policy(2, _full_grants(), department="Production")
        self.assertTrue(pol.allowed)
        self.assertEqual(pol.clearance, "internal")
        self.assertEqual(pol.write_systems, frozenset())
        for domain in ("production", "schedules", "batches", "stock", "assembly_orders", "tasks"):
            self.assertIn(domain, pol.domain_records)
        for hidden in ("hr.payroll", "exec.mail", "mail.executive", "finance.gl_raw", "finance.margins"):
            self.assertIn(hidden, pol.hidden_views)
        self.assertEqual(pol.financial_mask, "masked")

    def test_level_1_readonly_zero_writes_redacted(self) -> None:
        pol = portal_rbac.effective_policy(1, _full_grants())
        self.assertTrue(pol.allowed)
        self.assertEqual(pol.tools, frozenset({"ask.query", "home.overview"}))
        self.assertEqual(pol.write_systems, frozenset())
        self.assertEqual(pol.markings, frozenset())
        self.assertEqual(pol.domain_records, frozenset({"self", "public_ops"}))
        self.assertEqual(pol.financial_mask, "redacted")

    def test_empty_grants_agent_principals_and_invalid_sso_fail_closed(self) -> None:
        empty = portal_rbac.effective_policy(5, {})
        self.assertFalse(empty.allowed)
        self.assertEqual(empty.denied_reason, "no_workbench_grants")
        self.assertEqual(empty.tools, frozenset())

        agent = portal_rbac.effective_policy(5, _full_grants(principals=["agent:bot-1"]))
        self.assertFalse(agent.allowed)
        self.assertEqual(agent.denied_reason, "agent_principal_refused")

        # Claim level lower than requested level fails closed
        downgrade = portal_rbac.effective_policy(4, _full_grants(), sso_claims=_valid_sso("L2"))
        self.assertFalse(downgrade.allowed)
        self.assertFalse(downgrade.sso_claims_valid)
        self.assertEqual(downgrade.denied_reason, "sso_level_below_requested")

        # Unverified identity fails closed
        unverified = portal_rbac.effective_policy(
            3, _full_grants(), sso_claims=_valid_sso("L3", verified_identity=False)
        )
        self.assertFalse(unverified.allowed)
        self.assertEqual(unverified.denied_reason, "sso_identity_unverified")

    def test_to_dict_and_entitlement_gap_diagnostics(self) -> None:
        pol = portal_rbac.effective_policy(3, _full_grants(), department="Quality Assurance")
        payload = pol.to_dict()
        self.assertEqual(payload["level"], 3)
        self.assertIn("tools", payload)
        self.assertIn("write_systems", payload)
        self.assertIn("hidden_views", payload)
        self.assertTrue(payload["sso_claims_valid"])
        # JSON round-trip succeeds
        json.dumps(payload)

        gaps = portal_rbac.diagnose_entitlement_gap(
            portal_level="L2",
            portal_department_ids=[],
            portal_access_scopes=[],
            entra_department="QA/QC",
            held_principals=["employee:emp-1"],
            held_clearance="internal",
            required_clearance="confidential",
            required_level=3,
        )
        self.assertIn("portal_level_below_required:L2<L3", gaps)
        self.assertIn("portal_department_ids_empty", gaps)
        self.assertIn("portal_access_scopes_empty", gaps)
        self.assertIn("no_staff_principals_held", gaps)
        self.assertIn("clearance_below_audience:internal<confidential", gaps)
        self.assertNotIn("entra_department_unmapped", gaps)


def _seed_fixture_state(
    root: Path,
    *,
    now: datetime,
    autopilot_items: list[tuple[str, str, str, str, str]] | None = None,
    work_log_events: list[tuple[str, str, str, str]] | None = None,
    mc_approval_decide: str = "blocked: MC grants approval.decide only to a human session",
    bc_status: str = "ready-live",
    killed: bool = False,
    templates: list[dict] | None = None,
    source_ages_minutes: dict[str, int] | None = None,
    transcript_rows: int = 2,
) -> None:
    (root / "autopilot").mkdir(parents=True, exist_ok=True)
    (root / "work-log").mkdir(parents=True, exist_ok=True)
    (root / "doc-style").mkdir(parents=True, exist_ok=True)
    (root / "host").mkdir(parents=True, exist_ok=True)
    (root / "meetings-capture").mkdir(parents=True, exist_ok=True)

    # 1. autopilot.sqlite
    adb = sqlite3.connect(root / "autopilot" / "autopilot.sqlite")
    adb.execute("""
        CREATE TABLE items (
            item_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, autopilot TEXT NOT NULL,
            owner TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
            audiences TEXT NOT NULL, markings TEXT NOT NULL, citations TEXT NOT NULL,
            due_at TEXT NOT NULL, created_at TEXT NOT NULL, state TEXT NOT NULL
        )
    """)
    for item_id, ap, title, body, state in (autopilot_items or []):
        adb.execute(
            "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (item_id, f"ev_{item_id}", ap, "emp-1", title, body, "[]", "[]", "[]",
             now.isoformat(), now.isoformat(), state),
        )
    adb.commit()
    adb.close()

    # 2. write-readiness.json
    readiness = {
        "schema": "plx-write-readiness/v1",
        "checked_at": now.isoformat(),
        "killed": killed,
        "systems": {
            "bc": {"status": bc_status, "missing": []},
            "mc": {"status": "ready-dry-run", "approval_decide": mc_approval_decide},
        },
    }
    (root / "autopilot" / "write-readiness.json").write_text(json.dumps(readiness), encoding="utf-8")

    # 3. work-log.sqlite
    wdb = sqlite3.connect(root / "work-log" / "work-log.sqlite")
    wdb.execute("""
        CREATE TABLE event (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
            reader TEXT NOT NULL, reader_name TEXT,
            kind TEXT NOT NULL, verb TEXT NOT NULL, title TEXT NOT NULL, detail TEXT,
            thread TEXT NOT NULL, source TEXT NOT NULL, source_id TEXT
        )
    """)
    for at_iso, kind, verb, detail in (work_log_events or []):
        wdb.execute(
            "INSERT INTO event (at, reader, kind, verb, title, detail, thread, source) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (at_iso, "emp-1", kind, verb, "sample question", detail, "t-1", "ask"),
        )
    wdb.commit()
    wdb.close()

    # 4. doc-style/templates.json
    tpl_list = [{"id": "tpl-1", "name": "Standard Quote"}] if templates is None else templates
    (root / "doc-style" / "templates.json").write_text(
        json.dumps({"schema": "doc-style/v1", "templates": tpl_list}), encoding="utf-8"
    )

    # 5. host/host.sqlite
    hdb = sqlite3.connect(root / "host" / "host.sqlite")
    hdb.execute("""
        CREATE TABLE source_state (
            source TEXT PRIMARY KEY, configured INTEGER, generation TEXT,
            captured_at TEXT, served_from TEXT, complete INTEGER,
            attempted_at TEXT, stale_since TEXT, error TEXT, served_path TEXT
        )
    """)
    ages = source_ages_minutes or {s: 15 for s in pilot_qa_gate.DEFAULT_CORE_SOURCES}
    for src, mins in ages.items():
        ts = (now - timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hdb.execute(
            "INSERT INTO source_state VALUES (?,1,'g1',?,NULL,1,?,NULL,NULL,NULL)",
            (src, ts, ts),
        )
    hdb.commit()
    hdb.close()

    # 6. meetings-capture/capture.db
    mdb = sqlite3.connect(root / "meetings-capture" / "capture.db")
    mdb.execute("""
        CREATE TABLE versions (
            capture_id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL, path TEXT NOT NULL, unit TEXT NOT NULL,
            superseded_at TEXT, missing_from_source_since TEXT
        )
    """)
    for idx in range(transcript_rows):
        mdb.execute(
            "INSERT INTO versions (kind, path, unit, superseded_at, missing_from_source_since) "
            "VALUES ('meeting_transcript', ?, 'meetings:organizer:u1', NULL, NULL)",
            (f"u1/m{idx}/t{idx}",),
        )
    mdb.commit()
    mdb.close()


class TestPilotQaGate(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

    def _ok_systemd(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")

    def test_clean_fixture_passes_all_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_fixture_state(
                root,
                now=self.now,
                autopilot_items=[
                    ("ap_1", "assistant", "Prepared for you: Follow up on PO-1001 delivery",
                     json.dumps({"happened": {"subject": "PO-1001 ETA", "from": "buyer@example.com"}}), "open"),
                    # Closed blank card must be ignored
                    ("ap_2", "assistant", "Prepared for you: ", "{}", "done"),
                ],
                work_log_events=[
                    (self.now.strftime("%Y-%m-%dT%H:%M:%SZ"), "ask", "asked",
                     json.dumps({"direct_answer": "PO-1001 is scheduled to arrive Friday with 500 units."})),
                ],
            )
            report = pilot_qa_gate.run_gate(root, now=self.now, systemd_runner=self._ok_systemd)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["failed"], 0)
            self.assertEqual(report["warned"], 0)

            from unittest import mock
            buf = io.StringIO()
            with mock.patch.object(pilot_qa_gate, "_utc_now", return_value=self.now), \
                    redirect_stdout(buf):
                code = pilot_qa_gate.main(["--state-dir", str(root), "--skip-systemd", "--json"])
            self.assertEqual(code, 0)
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed["ok"])

    def test_detects_blank_cards_bot_spam_and_blocked_mc_approvals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_fixture_state(
                root,
                now=self.now,
                autopilot_items=[
                    ("ap_blank", "assistant", "Prepared for you: ",
                     json.dumps({"happened": {"subject": "Normal subject"}}), "open"),
                    ("ap_ops", "assistant", "Prepared for you: Check the failed worker service",
                     json.dumps({"happened": {"subject": "[SYS ops] STILL OPEN high: worker.service (system): failed"}}), "open"),
                    ("ap_flow", "assistant", "Prepared for you: Power Automate disabled one of your flows",
                     json.dumps({"happened": {"subject": "One of your flows needs attention!"}}), "open"),
                    ("ap_mc", "job_approval", "Approval to decide: Merge PR #99", "{}", "open"),
                ],
                transcript_rows=0,
            )
            report = pilot_qa_gate.run_gate(root, now=self.now, skip_systemd=True)
            self.assertFalse(report["ok"])
            by_name = {c["name"]: c for c in report["checks"]}
            self.assertEqual(by_name["autopilot_blank_cards"]["status"], "FAIL")
            self.assertEqual(by_name["autopilot_blank_cards"]["details"]["blank_count"], 1)
            self.assertEqual(by_name["autopilot_bot_cards"]["status"], "FAIL")
            self.assertEqual(by_name["autopilot_bot_cards"]["details"]["bot_count"], 2)
            self.assertEqual(by_name["mc_blocked_approvals"]["status"], "FAIL")
            self.assertEqual(by_name["mc_blocked_approvals"]["details"]["open_job_approval_count"], 1)
            self.assertEqual(by_name["capture_freshness"]["status"], "WARN")

            # Strict transcript mode turns 0 transcripts into FAIL
            strict = pilot_qa_gate.run_gate(
                root, now=self.now, skip_systemd=True, require_transcripts=True
            )
            strict_by_name = {c["name"]: c for c in strict["checks"]}
            self.assertEqual(strict_by_name["capture_freshness"]["status"], "FAIL")

    def test_detects_recent_ask_punts_and_ignores_old_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_ts = (self.now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
            recent_ts = (self.now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            _seed_fixture_state(
                root,
                now=self.now,
                work_log_events=[
                    (old_ts, "ask", "asked",
                     json.dumps({"direct_answer": "Only titles and links are in the records."})),
                    (recent_ts, "ask", "asked",
                     json.dumps({"direct_answer": "I didn't open the PDF attachment so please paste the contents of the file."})),
                ],
            )
            res = pilot_qa_gate.check_recent_ask_punts(root, window_hours=24.0, now=self.now)
            self.assertEqual(res.status, "FAIL")
            self.assertEqual(res.details["scanned"], 1)
            self.assertEqual(res.details["hit_count"], 1)
            self.assertIn("did_not_open_file", res.details["samples"][0]["flags"])

    def test_detects_empty_templates_bc_not_live_stale_capture_and_inactive_systemd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_fixture_state(
                root,
                now=self.now,
                bc_status="blocked",
                templates=[],
                source_ages_minutes={"mail": 10, "teams": 500, "sharepoint": 20, "bc": 30, "meetings": 40},
            )
            bad_sys = lambda cmd: subprocess.CompletedProcess(
                cmd, 3 if cmd[-1] == "plx-app" else 0,
                stdout="inactive\n" if cmd[-1] == "plx-app" else "active\n",
                stderr="",
            )
            report = pilot_qa_gate.run_gate(root, now=self.now, systemd_runner=bad_sys)
            self.assertFalse(report["ok"])
            by_name = {c["name"]: c for c in report["checks"]}
            self.assertEqual(by_name["doc_style_templates"]["status"], "FAIL")
            self.assertEqual(by_name["write_readiness_bc"]["status"], "FAIL")
            self.assertEqual(by_name["capture_freshness"]["status"], "FAIL")
            self.assertEqual(by_name["systemd_services"]["status"], "FAIL")

            table = pilot_qa_gate.format_table(report)
            self.assertIn("FAIL", table)
            self.assertIn("systemd_services", table)


if __name__ == "__main__":
    unittest.main()
