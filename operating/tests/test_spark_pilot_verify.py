"""Unit tests for the 6-suite Spark real-data pilot verification harness and wrapper."""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from typing import Any, Sequence

from operating import doc_style
from scripts import spark_pilot_verify as verify


class _FakeCursor:
    def __init__(self, rows: Sequence[tuple[Any, ...]], columns: Sequence[str] = ()) -> None:
        self._rows = list(rows)
        self.description = [(c,) for c in columns]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeReadOnlyPG:
    """Minimal read-only PG double supporting Suites 3, 4, and 5."""

    def __init__(self, *, priced_missing_currency: int = 0, in_recovery: bool = True) -> None:
        self.queries: list[str] = []
        self.closed = False
        self.saw_begin_readonly = False
        self.saw_rollback = False
        self._priced_missing_currency = priced_missing_currency
        self._in_recovery = in_recovery

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        self.queries.append(sql)
        low = " ".join(sql.lower().split())
        if low.startswith("begin") and "read only" in low:
            self.saw_begin_readonly = True
            return _FakeCursor([])
        if low == "rollback":
            self.saw_rollback = True
            return _FakeCursor([])
        if "pg_is_in_recovery" in low:
            return _FakeCursor([(self._in_recovery,)], ("pg_is_in_recovery",))

        # Suite 3: purchasing_loop queries against biz_sql
        if "select count(*) as total from biz_sql.purchase_orders" in low:
            return _FakeCursor([(2,)], ("total",))
        if "from biz_sql.purchase_orders" in low and "supplier_po_number" in low:
            return _FakeCursor(
                [
                    (
                        "bc://prod/po/PO-9001",
                        "PO-9001",
                        "PO9001",
                        "Acme Botanicals",
                        "bc://prod/vendor/V-1",
                        date(2026, 11, 20),
                        date(2026, 11, 28),
                        None,
                        "open",
                        4500.0,
                        "Buyer Desk",
                    ),
                    (
                        "bc://prod/po/PO-9002",
                        "PO-9002",
                        "PO9002",
                        "Northwind Packaging",
                        "bc://prod/vendor/V-2",
                        date(2026, 11, 25),
                        date(2026, 12, 10),
                        date(2026, 12, 8),
                        "open",
                        12000.0,
                        "Buyer Desk",
                    ),
                ],
                (
                    "handle",
                    "po_number",
                    "supplier_po_number",
                    "supplier",
                    "supplier_handle",
                    "order_date",
                    "requested_date",
                    "promised_date",
                    "status",
                    "total",
                    "purchaser",
                ),
            )
        if "from biz_sql.receipts" in low:
            return _FakeCursor(
                [],
                (
                    "handle",
                    "receipt_number",
                    "received_date",
                    "status",
                    "po_number",
                    "po_handle",
                    "supplier",
                    "total_received_qty",
                    "pilot",
                ),
            )
        if "from biz_sql.supplier_invoices" in low:
            return _FakeCursor(
                [],
                (
                    "handle",
                    "supplier",
                    "document_number",
                    "document_type",
                    "document_date",
                    "original_amount",
                    "amount_due",
                    "paid",
                    "po_number",
                    "pilot",
                ),
            )
        if "to_regclass('biz_sql.suppliers')" in low:
            return _FakeCursor([(False,)], ("there",))
        if "to_regclass('biz_sql.po_events')" in low:
            return _FakeCursor([(False,)], ("there",))
        if "from biz_sql.emails" in low:
            return _FakeCursor(
                [
                    (
                        "graph-mail://mbx-1/MSG-9001@v1",
                        "2026-11-21T10:00:00Z",
                        date(2026, 11, 21),
                        "2026-11-21T09:59:00Z",
                        "PO-9001 order sent to Acme Botanicals",
                        "purchasing@fixture.example",
                        "purchasing@fixture.example",
                        "MSG-9001",
                        "Please confirm ETA for PO-9001.",
                        ["bc://prod/po/PO-9001"],
                    ),
                ],
                (
                    "handle",
                    "received_at",
                    "received_date",
                    "sent_at",
                    "subject",
                    "sender",
                    "mailbox",
                    "message_id",
                    "said",
                    "records",
                ),
            )
        if "from biz_sql.attachments" in low:
            return _FakeCursor(
                [],
                (
                    "handle",
                    "seen_at",
                    "name",
                    "extension",
                    "content_type",
                    "message_ref",
                    "mailbox",
                    "records",
                ),
            )

        # Suite 4: MC projects and Planner plans
        if "from biz_sql.records" in low:
            return _FakeCursor([
                ("MCProject", "mc://live/projects/PRJ-A@v1", "Alpha", None,
                 {"project_id": "PRJ-A", "name": "Alpha", "owner": "lead", "status": "active"}),
                ("MCBucket", "mc://live/buckets/B1@v1", "B1", None, {"bucket_id": "B1", "project": "PRJ-A"}),
                ("MCTask", "mc://live/tasks/T1@v1", "T1", None, {"task_id": "T1", "stage": "merged", "bucket": "B1"}),
                ("MCTask", "mc://live/tasks/T2@v1", "T2", None, {"task_id": "T2", "stage": "progress", "bucket": "B1"}),
                ("PlannerTask", "planner-task://P/x@v1", "x", None,
                 {"id": "x", "plan_id": "P", "plan_title": "Plan P", "percent_complete": 100, "assignees": "[]"}),
            ])
        if "from biz_sql.staff" in low:
            return _FakeCursor([("Lead Person", "lead@fixture.example", "aad-1")])

        # Suite 5: currency audit aggregates on biz.*
        if "from biz.purchase_orders" in low:
            return _FakeCursor([(120, 118, 95, 23, 0, self._priced_missing_currency, 2)])
        if "from biz.sales_orders" in low:
            return _FakeCursor([(85, 80, 30, 50, 0, 0, 5)])
        if "from biz.quotes" in low:
            return _FakeCursor([(40, 36, 14, 22, 0, 0, 4)])

        raise AssertionError(f"Unexpected SQL in fake PG: {sql}")

    def close(self) -> None:
        self.closed = True


def _build_fixture_state(
    root: Path,
    *,
    include_editable_quote: bool = True,
    include_blank_card: bool = False,
    include_bot_card: bool = False,
    include_blocked_mc_card: bool = False,
    break_mail_urls: bool = False,
) -> None:
    """Populate a complete temporary state directory matching live capture & doc-style layouts."""
    # 1. mail-capture/capture.db (+ 0-byte decoy capture.sqlite)
    (root / "mail-capture").mkdir(parents=True)
    (root / "mail-capture" / "capture.sqlite").write_bytes(b"")
    with sqlite3.connect(root / "mail-capture" / "capture.db") as conn:
        conn.execute(
            "CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
            "mailbox_id TEXT, message_id TEXT, record TEXT, superseded_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE attachments (message_handle TEXT, attachment_id TEXT, "
            "l1_handle TEXT, mailbox_id TEXT, metadata TEXT)"
        )
        for idx in range(1, 6):
            handle = f"graph-mail://00000000-0000-0000-0000-000000000001/MSG_{idx:04d}@v1"
            rec = {} if break_mail_urls else {"original_url": f"https://outlook.office365.com/owa/?ItemID=MSG_{idx:04d}"}
            conn.execute(
                "INSERT INTO messages VALUES (?, ?, ?, ?, ?, NULL)",
                (idx, handle, "00000000-0000-0000-0000-000000000001", f"MSG_{idx:04d}", json.dumps(rec)),
            )
            if idx <= 4:
                att_handle = f"{handle}#attachment=ATT-{idx}&sha256={'a' * 64}"
                conn.execute(
                    "INSERT INTO attachments VALUES (?, ?, ?, ?, ?)",
                    (handle, f"ATT-{idx}", att_handle, "00000000-0000-0000-0000-000000000001", json.dumps({"name": f"doc_{idx}.pdf"})),
                )

    # 2. sharepoint-capture/capture.db (SharePoint + OneDrive + 0-byte decoy)
    (root / "sharepoint-capture").mkdir(parents=True)
    (root / "sharepoint-capture" / "capture.sqlite").write_bytes(b"")
    with sqlite3.connect(root / "sharepoint-capture" / "capture.db") as conn:
        conn.execute(
            "CREATE TABLE items (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
            "drive_id TEXT, item_id TEXT, record TEXT, superseded_at TEXT)"
        )
        for idx in range(1, 5):
            conn.execute(
                "INSERT INTO items VALUES (?, ?, ?, ?, ?, NULL)",
                (
                    idx,
                    f"sharepoint://b%21DriveSP0001/ITEM_SP_{idx:04d}@etag{idx}",
                    "b!DriveSP0001",
                    f"ITEM_SP_{idx:04d}",
                    json.dumps({"webUrl": f"https://fixture.sharepoint.com/sites/Ops/Doc_{idx}.xlsx"}),
                ),
            )
        for idx in range(5, 8):
            conn.execute(
                "INSERT INTO items VALUES (?, ?, ?, ?, ?, NULL)",
                (
                    idx,
                    f"sharepoint://b%21DriveOD0002/ITEM_OD_{idx:04d}@etag{idx}",
                    "b!DriveOD0002",
                    f"ITEM_OD_{idx:04d}",
                    json.dumps({"webUrl": f"https://fixture-my.sharepoint.com/personal/u/File_{idx}.pdf"}),
                ),
            )

    # 3. teams-capture/capture.db (chat + channel)
    (root / "teams-capture").mkdir(parents=True)
    with sqlite3.connect(root / "teams-capture" / "capture.db") as conn:
        conn.execute(
            "CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
            "payload TEXT, superseded_at TEXT)"
        )
        for idx in range(1, 4):
            conn.execute(
                "INSERT INTO versions VALUES (?, 'teams_chat', ?, ?, NULL)",
                (
                    idx,
                    f"19%3Achat_fixture_{idx}%40thread.v2/170000100{idx}",
                    json.dumps({"row": {"original_url": f"https://teams.microsoft.com/l/message/chat_{idx}/170000100{idx}"}}),
                ),
            )
        for idx in range(4, 7):
            conn.execute(
                "INSERT INTO versions VALUES (?, 'teams_channel', ?, ?, NULL)",
                (
                    idx,
                    f"team-001/19%3Achan_ops_{idx}%40thread.tacv2/170000200{idx}",
                    json.dumps({"row": {"original_url": f"https://teams.cloud.microsoft/l/channel/chan_{idx}/170000200{idx}"}}),
                ),
            )

    # 4. meetings-capture/capture.db (calendar_event + 0 transcripts)
    (root / "meetings-capture").mkdir(parents=True)
    with sqlite3.connect(root / "meetings-capture" / "capture.db") as conn:
        conn.execute(
            "CREATE TABLE versions (capture_id INTEGER PRIMARY KEY, kind TEXT, path TEXT, "
            "payload TEXT, superseded_at TEXT, missing_from_source_since TEXT)"
        )
        for idx in range(1, 4):
            conn.execute(
                "INSERT INTO versions VALUES (?, 'calendar_event', ?, ?, NULL, NULL)",
                (
                    idx,
                    f"mbx-001/EV_FIXTURE_{idx:04d}",
                    json.dumps({"row": {"web_link": f"https://outlook.office365.com/owa/?itemid=EV_{idx:04d}"}}),
                ),
            )

    # 5. doc-style/templates.json + exemplars
    ds_dir = root / "doc-style"
    ex_dir = ds_dir / "exemplars"
    ex_dir.mkdir(parents=True)
    pdf_digest = "1" * 64
    xlsx_digest = "2" * 64
    (ex_dir / pdf_digest).write_bytes(b"%PDF-1.4 fixture")
    templates: list[dict[str, Any]] = [
        {
            "id": "tpl-quote-pdf",
            "author": "sales@fixture.example",
            "kind": "quote",
            "format": "pdf",
            "support": 12,
            "members": [{"source": "mail://1", "digest": pdf_digest}],
            "exemplar": {"digest": pdf_digest, "sent": "2026-11-28T10:00:00Z"},
            "units": [{"uid": "u1", "label": "Customer", "role": "slot"}],
        }
    ]
    if include_editable_quote:
        (ex_dir / xlsx_digest).write_bytes(b"PK\x03\x04fixture-xlsx")
        templates.append(
            {
                "id": "tpl-quote-xlsx",
                "author": "sales@fixture.example",
                "kind": "quote",
                "format": "xlsx",
                "support": 5,
                "members": [{"source": "mail://2", "digest": xlsx_digest}],
                "exemplar": {"digest": xlsx_digest, "sent": "2026-11-29T10:00:00Z"},
                "units": [{"uid": "u1", "label": "Unit Price", "role": "slot"}],
            }
        )
    doc_style.save(ds_dir / "templates.json", templates, "2026-12-01T00:00:00Z")

    # 6. autopilot/autopilot.sqlite + write-readiness.json
    ap_dir = root / "autopilot"
    ap_dir.mkdir(parents=True)
    (ap_dir / "write-readiness.json").write_text(
        json.dumps(
            {
                "killed": False,
                "systems": {
                    "bc": {"status": "ready-live"},
                    "mc": {"approval_decide": "blocked: endpoint pending"},
                },
            }
        ),
        encoding="utf-8",
    )
    with sqlite3.connect(ap_dir / "autopilot.sqlite") as conn:
        conn.execute(
            "CREATE TABLE items (item_id TEXT PRIMARY KEY, state TEXT, autopilot TEXT, title TEXT, body TEXT)"
        )
        conn.execute(
            "INSERT INTO items VALUES ('item-ok-1', 'open', 'po_followup', 'Follow up PO-9001 ETA', '{}')"
        )
        if include_blank_card:
            conn.execute(
                "INSERT INTO items VALUES ('item-blank', 'open', 'draft', 'Prepared for you: ', '{}')"
            )
        if include_bot_card:
            conn.execute(
                "INSERT INTO items VALUES ('item-bot', 'open', 'mail', '[ops] STILL OPEN: plx-api.service (system): failed', '{}')"
            )
        if include_blocked_mc_card:
            conn.execute(
                "INSERT INTO items VALUES ('item-mc', 'open', 'job_approval', 'Approve MC job #42', '{}')"
            )


class SparkPilotVerifyTest(unittest.TestCase):
    def test_suite_1_rbac_and_persona_isolation_passes(self) -> None:
        res = verify.run_suite_rbac_persona_isolation()
        self.assertEqual(res.status, "PASS", res.failures)
        self.assertEqual(set(res.metrics["levels"].keys()), {"L1", "L2", "L3", "L4", "L5"})
        self.assertTrue(res.metrics["personas"]["qa_qc_l3"]["has_staff_quality"])
        self.assertTrue(res.metrics["personas"]["qa_qc_l3"]["qc_document_reader"])
        self.assertEqual(res.metrics["personas"]["qa_qc_l3"]["clearance"], "confidential")
        self.assertTrue(res.metrics["personas"]["qa_qc_l3"]["finance_denied"])
        self.assertTrue(res.metrics["personas"]["qa_qc_l3"]["payroll_hidden"])
        self.assertTrue(res.metrics["personas"]["purchasing_l3"]["has_staff_purchasing"])
        self.assertTrue(res.metrics["personas"]["purchasing_l3"]["finance_denied"])
        self.assertTrue(res.metrics["synthetic_owner_eval_department_rejected"])
        self.assertTrue(res.metrics["excluded_full_read_rejected"])

    def test_suite_2_chain_of_custody_urls_passes_and_ignores_zero_byte_decoys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _build_fixture_state(state)
            res = verify.run_suite_chain_of_custody_urls(state, sample_size=25)
            self.assertEqual(res.status, "PASS", res.failures)
            self.assertEqual(res.metrics["sampled"], 25)
            self.assertEqual(res.metrics["resolved_https"], 25)
            self.assertEqual(res.metrics["resolve_rate_pct"], 100.0)
            self.assertTrue(res.metrics["decoy_immunity_ok"])
            self.assertIn("mail-capture/capture.sqlite", res.metrics["zero_byte_decoys_detected"])
            self.assertGreater(res.metrics["by_category"]["mail_attachment"]["resolved"], 0)
            self.assertGreater(res.metrics["by_category"]["onedrive"]["resolved"], 0)

    def test_suite_2_fails_when_resolution_rate_drops_below_95_pct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _build_fixture_state(state, break_mail_urls=True)
            res = verify.run_suite_chain_of_custody_urls(state, sample_size=25)
            self.assertEqual(res.status, "FAIL")
            self.assertLess(res.metrics["resolve_rate_pct"], 95.0)

    def test_suite_3_purchasing_loop_pg_readonly_and_citations(self) -> None:
        fake = _FakeReadOnlyPG()
        res = verify.run_suite_purchasing_loop_pg(
            pg_conn_factory=lambda: fake,
            configure_scope=False,
            as_of=date(2026, 12, 2),
        )
        self.assertEqual(res.status, "PASS", res.failures)
        self.assertTrue(fake.saw_begin_readonly)
        self.assertTrue(fake.saw_rollback)
        self.assertTrue(fake.closed)
        self.assertEqual(res.metrics["evaluated_pos"], 2)
        self.assertEqual(res.metrics["citation_coverage_pct"], 100.0)
        self.assertTrue(res.metrics["unguarded_schema_rejected"])

    def test_suite_4_projects_from_mc_and_planner_and_personal_isolation(self) -> None:
        fake = _FakeReadOnlyPG()
        res = verify.run_suite_projects_roadmap_synthesis(
            pg_conn_factory=lambda: fake,
            configure_scope=False,
        )
        self.assertEqual(res.status, "PASS", res.failures)
        self.assertTrue(res.metrics["personal_scope_isolation_ok"])
        self.assertEqual(res.metrics["live_projects"], 2)
        self.assertEqual(verify._check_project_items([{"id": "ont-po-1", "progress_pct": 45, "measure": {}}]),
                         ["row 'ont-po-1' is not an MC project or Planner plan",
                          "ont-po-1: progress 45 is not 0/0"])

    def test_suite_5_currency_audit_pg_pass_and_missing_currency_failure(self) -> None:
        res_ok = verify.run_suite_currency_audit_pg(pg_conn_factory=lambda: _FakeReadOnlyPG())
        self.assertEqual(res_ok.status, "PASS", res_ok.failures)
        self.assertEqual(res_ok.metrics["tables"]["biz.purchase_orders"]["cad_count"], 95)
        self.assertEqual(res_ok.metrics["tables"]["biz.sales_orders"]["usd_count"], 50)
        self.assertTrue(res_ok.metrics["pg_is_standby"])

        res_bad = verify.run_suite_currency_audit_pg(
            pg_conn_factory=lambda: _FakeReadOnlyPG(priced_missing_currency=3)
        )
        self.assertEqual(res_bad.status, "FAIL")
        self.assertTrue(any("missing currency" in f for f in res_bad.failures))

    def test_suite_6_templates_ranking_and_assist_cleanliness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _build_fixture_state(state)
            res = verify.run_suite_templates_and_assist_cleanliness(state)
            self.assertEqual(res.status, "PASS", res.failures)
            top = res.metrics["templates"]["top_quote_template"]
            self.assertEqual(top["format"], ".xlsx")
            self.assertTrue(top["editable"])
            self.assertEqual(res.metrics["meeting_transcripts_count"], 0)

        # Fails when only PDF quote template exists (no editable .xlsx/.docx)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _build_fixture_state(state, include_editable_quote=False)
            res = verify.run_suite_templates_and_assist_cleanliness(state)
            self.assertEqual(res.status, "FAIL")
            self.assertTrue(any("not an editable .xlsx/.docx" in f for f in res.failures))

        # Fails when blank, bot, or blocked-MC card exists
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            _build_fixture_state(
                state,
                include_blank_card=True,
                include_bot_card=True,
                include_blocked_mc_card=True,
            )
            res = verify.run_suite_templates_and_assist_cleanliness(state)
            self.assertEqual(res.status, "FAIL")
            self.assertGreaterEqual(len(res.failures), 3)

    def test_run_all_suites_and_cli_json_and_scorecard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            out_json = Path(tmp) / "out" / "verify.json"
            _build_fixture_state(state)

            report = verify.run_all_suites(
                state_dir=state,
                pg_conn_factory=lambda: _FakeReadOnlyPG(),
                configure_pg_scope=False,
                as_of=date(2026, 12, 2),
            )
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["passed"], 6)
            self.assertEqual(report["failed"], 0)
            card = verify.format_scorecard(report)
            self.assertIn("Spark Pilot Verification Scorecard — PASS", card)
            self.assertIn("rbac_persona_isolation", card)
            self.assertIn("templates_and_assist_cleanliness", card)

            # CLI smoke (--skip-pg)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = verify.main(["--state-dir", str(state), "--skip-pg", "--json", "--json-out", str(out_json)])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertTrue(parsed["ok"])
            self.assertTrue(out_json.is_file())

            # CLI --require-standby refuses primary (exit 98) before running any suites
            rc_primary = verify.main(
                ["--state-dir", str(state), "--require-standby"],
                pg_conn_factory=lambda: _FakeReadOnlyPG(in_recovery=False),
            )
            self.assertEqual(rc_primary, verify.EXIT_STANDBY_REQUIRED)

    def test_spark_wrapper_script_syntax_and_fallback_behavior(self) -> None:
        wrapper = Path(__file__).resolve().parents[2] / "deploy" / "spark" / "spark_pilot_verify.sh"
        self.assertTrue(wrapper.is_file())
        syntax = subprocess.run(["bash", "-n", str(wrapper)], capture_output=True, text=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            calls_log = tmp_path / "calls.log"
            stub = tmp_path / "stub_spark_run.sh"
            stub.write_text(
                "#!/bin/bash\n"
                f"echo \"$*\" >> {calls_log}\n"
                "if [[ \"$*\" == *\"--host sb4ec\"* ]]; then exit 98; fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

            env = dict(os.environ)
            env["SPARK_RUN_SH"] = str(stub)
            env["PILOT_VERIFY_OUT"] = str(tmp_path / "out")
            proc = subprocess.run(
                ["bash", str(wrapper), "HEAD"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = calls_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("--host sb4ec", lines[0])
            self.assertIn("--state copy --pg standby --name plx-pilot-verify", lines[0])
            self.assertIn("--require-standby", lines[0])
            self.assertFalse(lines[0].rstrip().endswith(" sb4ec"))
            self.assertIn("--host s7d3d", lines[1])
            self.assertFalse(lines[1].rstrip().endswith(" s7d3d"))


if __name__ == "__main__":
    unittest.main()
