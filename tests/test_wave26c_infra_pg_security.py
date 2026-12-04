"""Regression & verification tests for Wave 26C — Pass H P0 Infrastructure, PG Slow-Query
Optimization, Alarm Clearing, Watchdog, Security & Cache Overhead Overhaul.

Evidence label: isolated-fixture + disposable PG (pg_testdb) where psycopg/PG is available;
zero live external mutations."""
from __future__ import annotations

import base64
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from integrations import graph_subscriptions as gs
from integrations import graph_subscription_sender as gss
from integrations import live_source_guard as guard
from integrations import write_transports as wt
from ontology import window_lock as wl
from operating import autopilot_write_adapters as wa
from operating import exclusion_leak
from operating import instruct_files as files
from operating.pg import comms_indexes
from operating.pg import door
from operating.pg import ontology_delta
from operating.pg import view_state as vs
from operating.pg.migrate import MIGRATIONS_DIR, migrate as pg_migrate_run, status as pg_migrate_status
from operator_api import ask_answer_cache as aac
from operator_api import ask_optionality as ao
from operator_api.errors import UserFacing
from operator_api.instruct_api import InstructMixin
from tests.test_write_transports import OPEN, Sender, token

ROOT = Path(__file__).resolve().parents[1]
HOST_DIR = ROOT / "deploy" / "ops" / "host"
PLX_RELEASE = ROOT / "deploy" / "release" / "plx-release"

try:
    import psycopg
    from operating.tests import pg_testdb
except ImportError:
    psycopg = None
    pg_testdb = None


class AskOptionalitySecurityAndPoolTests(unittest.TestCase):
    def test_can_see_finance_is_fail_closed_and_exact_token(self) -> None:
        def _reader(principals=(), grants=()):
            return SimpleNamespace(
                session=SimpleNamespace(principals=tuple(principals), marking_grants=tuple(grants))
            )

        # Fail-closed on None or empty principals/grants
        self.assertFalse(ao._can_see_finance(None))
        self.assertFalse(ao._can_see_finance(_reader()))
        self.assertFalse(ao._can_see_finance(_reader(principals=("", "   "), grants=("",))))

        # Reject substring false positives and non-allowlisted composite principals
        for bad_principal in (
            "staff:call",
            "staff:call_center",
            "staff:stops",
            "staff:workshops",
            "staff:nonexec",
            "staff:fuller",
            "staff:administrator",
            "staff:purchasing",
            "staff:sales",
            "staff:quality",
            "staff:operations",
            "admin:audit",
            "user:all-hands",
            "scope:all",
            "finance_read",
        ):
            self.assertFalse(ao._can_see_finance(_reader(principals=(bad_principal,))), bad_principal)
            self.assertFalse(ao._can_see_finance(_reader(grants=(bad_principal,))), bad_principal)

        # Accept explicitly allowlisted finance/exec/owner/admin principals & grants
        for good_principal in (
            "finance",
            "staff:finance",
            "role:FINANCE",
            "marking:finance",
            "staff:exec",
            "staff:executive",
            "exec",
            "executive",
            "owner",
            "role:owner",
            "staff:ops",
            "staff:admin",
            "full",
            "all",
        ):
            self.assertTrue(ao._can_see_finance(_reader(principals=(good_principal,))), good_principal)
        self.assertTrue(ao._can_see_finance(_reader(grants=("finance",))))
        self.assertTrue(ao._can_see_finance(_reader(grants=("marking:finance",))))
        # Dead standalone router was removed (P1-1)
        self.assertFalse(hasattr(ao, "router"))
        self.assertFalse(hasattr(ao, "_reader_from_request"))

    def test_dynamic_transcripts_count_uses_pooled_connection(self) -> None:
        ao._DYNAMIC_CACHE.clear()
        called_pool: list[tuple] = []

        class _FakeCur:
            def fetchone(self):
                return (1,)

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                return _FakeCur()

        def _fake_pool_connect(*args, **kwargs):
            called_pool.append((args, kwargs))
            return _FakeConn()

        with mock.patch("operating.pg.pool.connect", side_effect=_fake_pool_connect), \
                mock.patch("operating.pg.config.dsn", return_value="postgresql://fake/db"):
            got = ao._dynamic_transcripts_count()
        self.assertEqual(got, 1)
        self.assertEqual(len(called_pool), 1)
        self.assertIn("statement_timeout", called_pool[0][1].get("options", ""))


class UnitAlarmClearAndReleaseTests(unittest.TestCase):
    def _import_host_modules(self):
        if str(HOST_DIR) not in sys.path:
            sys.path.insert(0, str(HOST_DIR))
        import install as host_install
        import unit_alarm
        return unit_alarm, host_install

    def test_unit_alarm_clear_removes_key_atomically_and_preserves_others(self) -> None:
        unit_alarm, _ = self._import_host_modules()
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp)
            unit_alarm.raise_alarm("host-drift", "2 files differ", ops=ops)
            unit_alarm.raise_alarm("release-migrate", "lock timeout", ops=ops)
            unit_alarm.raise_alarm("other-key", "unrelated issue", ops=ops)

            res = unit_alarm.clear_alarm("host-drift", ops=ops)
            self.assertTrue(res["cleared"])
            self.assertEqual(res["removed_raised"], 1)
            self.assertEqual(res["removed_attention"], 1)

            status = json.loads((ops / "status.json").read_text())
            keys = [r["key"] for r in status["raised"]]
            self.assertNotIn("host-drift", keys)
            self.assertIn("release-migrate", keys)
            self.assertIn("other-key", keys)
            self.assertFalse(any(a.endswith(", host-drift)") for a in status["attention"]))
            self.assertTrue(any(a.endswith(", release-migrate)") for a in status["attention"]))

            # CLI `clear` subcommand works cleanly
            proc = subprocess.run(
                [sys.executable, str(HOST_DIR / "unit_alarm.py"),
                 "--ops-dir", str(ops), "clear", "release-migrate"],
                capture_output=True, text=True, check=True,
            )
            cli_out = json.loads(proc.stdout)
            self.assertTrue(cli_out["cleared"])
            status2 = json.loads((ops / "status.json").read_text())
            self.assertEqual([r["key"] for r in status2["raised"]], ["other-key"])

            # Idempotent clearing of absent key returns cleared=False and does NOT rewrite status.json
            status_path = ops / "status.json"
            before_mtime = status_path.stat().st_mtime_ns
            res2 = unit_alarm.clear_alarm("host-drift", ops=ops)
            self.assertFalse(res2["cleared"])
            self.assertEqual(status_path.stat().st_mtime_ns, before_mtime)

            # Malformed non-mapping entry in raised does not crash clear_alarm
            raw_doc = json.loads(status_path.read_text())
            raw_doc["raised"].append("corrupt-entry")
            status_path.write_text(json.dumps(raw_doc))
            res3 = unit_alarm.clear_alarm("other-key", ops=ops)
            self.assertTrue(res3["cleared"])

    def test_view_state_passes_http_egress_gate_zero_findings(self) -> None:
        from scripts import check_http_egress as egress
        src = (ROOT / "operating/pg/view_state.py").read_text(encoding="utf-8")
        self.assertEqual(egress.scan_source(src, "operating/pg/view_state.py"), set())

    def test_install_check_alarm_clears_host_drift_when_zero_drift(self) -> None:
        unit_alarm, host_install = self._import_host_modules()
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            env_file = Path(tmp) / "deploy.env"
            env_file.write_text(f"PLX_HOST_OPS={ops}\n")
            unit_alarm.raise_alarm("host-drift", "stale drift", ops=ops)

            with mock.patch.object(host_install.render, "load_env",
                                   return_value={"PLX_HOST_OPS": str(ops)}), \
                    mock.patch.object(host_install, "drift", return_value=[]):
                rc = host_install.main(["--check", "--alarm", "--env", str(env_file)])
            self.assertEqual(rc, 0)
            status = json.loads((ops / "status.json").read_text())
            self.assertEqual(status.get("raised"), [])
            self.assertEqual(status.get("attention"), [])

    def test_plx_release_restarts_plan_residents_and_clears_release_migrate(self) -> None:
        text = PLX_RELEASE.read_text(encoding="utf-8")
        self.assertIn("plx-plan-resident@*.service", text)
        self.assertIn("systemctl list-units", text)
        self.assertNotIn("plx-plan-resident@0 ", text)
        self.assertIn("clear_alarm()", text)
        self.assertIn("clear_alarm release-migrate", text)

    def test_staged_rows_closes_tempfile_on_iterator_exception(self) -> None:
        def _boom():
            yield (1, "ok")
            raise RuntimeError("sqlite read failed")

        created: list[Any] = []
        import tempfile as _tf
        real_spool = _tf.SpooledTemporaryFile

        def _spy(*args, **kwargs):
            f = real_spool(*args, **kwargs)
            created.append(f)
            return f

        with mock.patch("tempfile.SpooledTemporaryFile", side_effect=_spy):
            with self.assertRaises(RuntimeError):
                ontology_delta._StagedRows(_boom())
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)


class OntologyDeltaLimitsAndWindowLockTests(unittest.TestCase):
    def test_follow_limits_cap_idle_in_transaction_and_lock_timeout(self) -> None:
        opts = ontology_delta.FOLLOW_LIMITS["options"]
        self.assertIn("idle_in_transaction_session_timeout=180000", opts)
        self.assertIn("lock_timeout=60000", opts)
        self.assertIn("statement_timeout=", opts)

    def test_window_lock_job_running_and_cooperative_yield_for_pg_upkeep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            self.assertFalse(wl.job_running("pg-upkeep", state_dir=state_dir))
            self.assertIsNone(ontology_delta._upkeep_or_window_yield(state_dir))

            running_dir = state_dir / "windows" / "running"
            running_dir.mkdir(parents=True, exist_ok=True)
            lock_path = running_dir / "pg-upkeep.lock"
            lock_path.touch()
            fd = os.open(lock_path, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                self.assertTrue(wl.job_running("pg-upkeep", state_dir=state_dir))
                self.assertEqual(
                    ontology_delta._upkeep_or_window_yield(state_dir),
                    "pg-upkeep is running",
                )
            finally:
                os.close(fd)
            self.assertFalse(wl.job_running("pg-upkeep", state_dir=state_dir))


class SharePointUploadGuardComplianceTests(unittest.TestCase):
    def _make_reader(
        self,
        key: str = "ops@plx.example",
        *,
        view_as: bool = False,
        identities: tuple[str, ...] | None = None,
    ):
        ids = frozenset(identities if identities is not None else (key,))
        session = SimpleNamespace(
            view_as=view_as,
            identities=ids,
            subject_oid="oid-ops-1",
        )
        return SimpleNamespace(key=key, session=session)

    def _acl_entry(self, *identities: str, roles: list[str] | None = None) -> dict:
        from datetime import datetime, timezone
        return {
            "status": "read",
            "read_at": datetime.now(timezone.utc).isoformat(),
            "grants": [
                {
                    "roles": list(roles or ["write"]),
                    "identities": list(identities),
                    "inherited": False,
                },
            ],
        }

    def _make_backend(
        self,
        tmp: Path,
        *,
        folders: list[dict],
        send: Sender,
        folder_acls: dict[str, dict] | None = None,
        guard_obj=None,
        may_result: bool = True,
        capture_dir: Path | None = None,
    ):
        transport = wt.GraphWriteTransport(
            "sharepoint", OPEN, bearer=lambda: token("Sites.ReadWrite.All"), send=send,
        )
        adapter = wa.SharePointAdapter(transport, environ=OPEN)

        class _Exec:
            adapters = {"sharepoint_write": adapter}
            guard = guard_obj

            def live_kinds(self, item):
                return frozenset({"sharepoint_write"})

            def may(self, me, kind):
                return may_result

        if guard_obj is None:
            # Omit .guard attribute when not explicitly configuring an exclusion guard
            delattr(_Exec, "guard")

        acls = dict(folder_acls or {})

        class _Backend(InstructMixin):
            def __init__(self):
                self._desk = files.UploadDesk(tmp / "uploads")
                self._exec = _Exec()
                self.sharepoint_capture_dir = capture_dir
                self.folder_acls = (lambda d, i: acls.get(f"{d}/{i}")) if acls else None

            def _uploads(self):
                return self._desk

            def _instruct_guard(self):
                return guard_obj

            def sharepoint_folders(self, reader, *, limit=80):
                return list(folders)

            def _sharepoint_scope_drives(self):
                return [{"drive_id": "b!drive-live-1", "site": "Main", "prefix": ""}]

            def _apa_state(self):
                return tmp

            def _apa_executor(self, state):
                return self._exec

            def _apa_me(self, reader):
                return [reader.key]

        return _Backend()

    def test_live_upload_sends_guard_compliant_fail_only_request_with_parent_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            send = Sender((201, {"id": "item-99", "eTag": '"{ITEM},1"', "webUrl": "https://sp.example/f.docx"}))
            backend = self._make_backend(
                Path(tmp),
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "01FOLDERID123",
                    "site": "Main",
                    "file_count": 5,
                    "source": "capture",
                }],
                send=send,
                folder_acls={"b!drive-live-1/01FOLDERID123": self._acl_entry("ops@plx.example")},
            )
            reader = self._make_reader()
            out = backend.sharepoint_upload_artifact(
                reader,
                title="Q4 Operations Brief",
                fmt="docx",
                folder_path="Shared Documents/Operations",
                create_folder_if_missing=True,
                content_markdown="# Q4 Operations Brief\n\nAll lines green.",
            )
            self.assertEqual(out["status"], "uploaded")
            self.assertEqual(out["web_url"], "https://sp.example/f.docx")
            self.assertEqual(len(send.calls), 1)
            method, url, _headers, _body = send.calls[0]
            self.assertEqual(method, "PUT")
            self.assertIn("/drives/b!drive-live-1/items/01FOLDERID123:/", url)
            self.assertTrue(url.endswith(f"?{guard.UPLOAD_QUERY}"), url)
            self.assertNotIn("/root:", url)

    def test_view_as_session_fails_closed_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            send = Sender((201, {"id": "should-not-run"}))
            backend = self._make_backend(
                Path(tmp),
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "01FOLDERID123",
                    "site": "Main",
                    "file_count": 5,
                    "source": "capture",
                }],
                send=send,
                folder_acls={"b!drive-live-1/01FOLDERID123": self._acl_entry("ops@plx.example")},
            )
            reader = self._make_reader(view_as=True)
            with self.assertRaises(UserFacing) as caught:
                backend.sharepoint_upload_artifact(
                    reader,
                    title="Impersonated Upload",
                    fmt="docx",
                    folder_path="Shared Documents/Operations",
                    content_markdown="# Blocked",
                )
            self.assertEqual(caught.exception.status, 403)
            self.assertEqual(send.calls, [])

    def test_malformed_parent_id_rejected_422(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            send = Sender((201, {"id": "should-not-run"}))
            backend = self._make_backend(
                Path(tmp),
                folders=[],
                send=send,
                folder_acls={"b!drive-live-1/01FOLDERID123": self._acl_entry("ops@plx.example")},
            )
            reader = self._make_reader()
            for bad_parent in ("root", "bad.id", "../escape"):
                with self.assertRaises(UserFacing) as caught:
                    backend.sharepoint_upload_artifact(
                        reader,
                        title="Bad Parent",
                        fmt="docx",
                        folder_path="Shared Documents/Operations",
                        drive_id="b!drive-live-1",
                        parent_id=bad_parent,
                        content_markdown="# Bad",
                    )
                self.assertEqual(caught.exception.status, 422, bad_parent)
            self.assertEqual(send.calls, [])

    def test_read_only_folder_acl_fails_closed_403_and_unknown_acl_queues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            send = Sender((201, {"id": "should-not-run"}))
            # 1. Explicit read-only ACL -> 403
            backend_ro = self._make_backend(
                Path(tmp) / "ro",
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "01FOLDERID123",
                    "site": "Main",
                    "file_count": 5,
                    "source": "capture",
                }],
                send=send,
                folder_acls={
                    "b!drive-live-1/01FOLDERID123": self._acl_entry(
                        "ops@plx.example", roles=["read"],
                    ),
                },
            )
            reader = self._make_reader()
            with self.assertRaises(UserFacing) as caught:
                backend_ro.sharepoint_upload_artifact(
                    reader,
                    title="Read Only Test",
                    fmt="docx",
                    folder_path="Shared Documents/Operations",
                    content_markdown="# Read Only",
                )
            self.assertEqual(caught.exception.status, 403)
            self.assertEqual(send.calls, [])

            # 2. Missing/unknown ACL -> queues approval instead of live upload
            backend_unk = self._make_backend(
                Path(tmp) / "unk",
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "01FOLDERID123",
                    "site": "Main",
                    "file_count": 5,
                    "source": "capture",
                }],
                send=send,
                folder_acls={},
            )
            out = backend_unk.sharepoint_upload_artifact(
                reader,
                title="Unknown ACL Test",
                fmt="docx",
                folder_path="Shared Documents/Operations",
                content_markdown="# Unknown ACL",
            )
            self.assertEqual(out["status"], "approval_queued")
            self.assertEqual(send.calls, [])

    def test_people_exclusion_blocks_live_upload_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            send = Sender((201, {"id": "should-not-run"}))

            class _Guard:
                def excludes_email(self, email: str) -> bool:
                    return email.lower() == "excluded@plx.example"

                def is_excluded(self, email: str) -> bool:
                    return self.excludes_email(email)

                def sanitize(self, text: str) -> str:
                    return text

            backend = self._make_backend(
                Path(tmp),
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "01FOLDERID123",
                    "site": "Main",
                    "file_count": 5,
                    "source": "capture",
                }],
                send=send,
                folder_acls={"b!drive-live-1/01FOLDERID123": self._acl_entry("ops@plx.example")},
                guard_obj=_Guard(),
            )
            reader = self._make_reader()
            with self.assertRaises(UserFacing) as caught:
                backend.sharepoint_upload_artifact(
                    reader,
                    title="Excluded Mention",
                    fmt="docx",
                    folder_path="Shared Documents/Operations",
                    content_markdown="Please send to excluded@plx.example.",
                )
            self.assertEqual(caught.exception.status, 403)
            self.assertEqual(send.calls, [])

    def test_explicit_drive_id_never_cross_drive_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cap = Path(tmp) / "capture"
            cap.mkdir()
            (cap / "items.jsonl").write_text(
                json.dumps({
                    "drive_id": "b!other-drive",
                    "id": "01OTHERFOLDER",
                    "folder": {},
                    "name": "Operations",
                    "parentReference": {"path": "/drives/b!other-drive/root:/Shared Documents"},
                }) + "\n",
                encoding="utf-8",
            )
            send = Sender((201, {"id": "should-not-run"}))
            backend = self._make_backend(
                Path(tmp),
                folders=[],
                send=send,
                capture_dir=cap,
            )
            d, p = backend._resolve_sharepoint_folder_id("b!explicit-drive", "Shared Documents/Operations")
            self.assertEqual(d, "b!explicit-drive")
            self.assertEqual(p, "")

    def test_unresolved_folder_queues_approval_instead_of_502_guard_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            send = Sender((201, {"id": "should-not-run"}))
            backend = self._make_backend(
                Path(tmp),
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "",
                    "site": "Main",
                    "file_count": 0,
                    "source": "default",
                }],
                send=send,
            )
            reader = self._make_reader()
            out = backend.sharepoint_upload_artifact(
                reader,
                title="New Folder Report",
                fmt="docx",
                folder_path="Shared Documents/Brand New Folder",
                create_folder_if_missing=True,
                content_markdown="# Report\n\nBody.",
            )
            self.assertEqual(out["status"], "approval_queued")
            self.assertEqual(send.calls, [])
            self.assertTrue(any("resolved folder ID" in r for r in out["missing_for_live"]))

    def test_live_409_conflict_and_sanitized_502_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            send_409 = Sender((409, {"error": {"code": "nameAlreadyExists"}}))
            backend = self._make_backend(
                Path(tmp) / "c409",
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "01FOLDERID123",
                    "site": "Main",
                    "file_count": 5,
                    "source": "capture",
                }],
                send=send_409,
                folder_acls={"b!drive-live-1/01FOLDERID123": self._acl_entry("ops@plx.example")},
            )
            reader = self._make_reader()
            with self.assertRaises(UserFacing) as caught:
                backend.sharepoint_upload_artifact(
                    reader,
                    title="Existing Report",
                    fmt="docx",
                    folder_path="Shared Documents/Operations",
                    content_markdown="# Report",
                )
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(caught.exception.code, "sharepoint_file_exists")

            # Raw 500 transport detail must not leak to client on 502
            send_500 = Sender((500, {"error": {"message": "INTERNAL_SECRET_TRACE_12345"}}))
            backend_500 = self._make_backend(
                Path(tmp) / "c500",
                folders=[{
                    "path": "Shared Documents/Operations",
                    "label": "Operations",
                    "drive_id": "b!drive-live-1",
                    "parent_id": "01FOLDERID123",
                    "site": "Main",
                    "file_count": 5,
                    "source": "capture",
                }],
                send=send_500,
                folder_acls={"b!drive-live-1/01FOLDERID123": self._acl_entry("ops@plx.example")},
            )
            with self.assertRaises(UserFacing) as caught_502:
                backend_500.sharepoint_upload_artifact(
                    reader,
                    title="Upstream Failure",
                    fmt="docx",
                    folder_path="Shared Documents/Operations",
                    content_markdown="# Report",
                )
            self.assertEqual(caught_502.exception.status, 502)
            self.assertNotIn("INTERNAL_SECRET_TRACE_12345", str(caught_502.exception))
            self.assertNotIn("guard_refused", str(caught_502.exception))


class PgMigrateAutocommitTests(unittest.TestCase):
    def test_run_concurrent_stmt_drops_prior_invalid_index_and_verifies_valid(self) -> None:
        from operating import pg_migrate

        executed: list[str] = []

        class _FakeCur:
            def __init__(self, responses):
                self._responses = list(responses)

            def execute(self, stmt, params=None):
                executed.append(stmt.as_string(None) if hasattr(stmt, "as_string") else str(stmt))
                val = self._responses.pop(0) if self._responses else None
                return SimpleNamespace(fetchone=lambda: val)

        ddl = (
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS emails_lower_sender_idx "
            "ON biz.emails (lower(sender));"
        )
        # 1. Existing INVALID index is dropped before recreating, then verified valid
        cur = _FakeCur([(1,), None, None, (True,)])
        pg_migrate._run_concurrent_stmt(cur, ddl)
        self.assertTrue(any("DROP INDEX CONCURRENTLY IF EXISTS" in s for s in executed))
        self.assertTrue(any("CREATE INDEX CONCURRENTLY IF NOT EXISTS" in s for s in executed))

        # 2. If index ends up invalid after creation, MigrationError is raised
        executed.clear()
        cur_bad = _FakeCur([None, None, (False,)])
        with self.assertRaises(pg_migrate.MigrationError) as err:
            pg_migrate._run_concurrent_stmt(cur_bad, ddl)
        self.assertIn("concurrent_index_invalid:biz.emails_lower_sender_idx", str(err.exception))


class GraphSubscriptionsRetryTests(unittest.TestCase):
    def _settings(self) -> gs.Settings:
        return gs.Settings(
            wanted=(gs.Wanted(
                name="mail-ops",
                source="mail",
                resource="users/u1/mailFolders('inbox')/messages",
                notification_url="https://hooks.example.com/graph/mail",
                lifecycle_url=None,
                change_type="created,updated",
                lifetime_minutes=4200,
            ),),
            client_state="x" * 24,
            tenant="11111111-2222-3333-4444-555555555555",
            client_id="cid",
            client_secret="sec",
        )

    def test_retries_transient_connection_and_5xx_then_succeeds(self) -> None:
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc)
        future = (now + timedelta(minutes=3500)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        slept: list[float] = []
        attempts = {"token": 0, "list": 0}

        def fake_req(method, url, headers, body, timeout):
            if "oauth2/v2.0/token" in url:
                attempts["token"] += 1
                if attempts["token"] == 1:
                    raise ConnectionResetError("deploy restart")
                return 200, json.dumps({"access_token": "tok"}).encode()
            attempts["list"] += 1
            if attempts["list"] == 1:
                return 503, b"service unavailable"
            return 200, json.dumps({"value": [{
                "id": "sub-1",
                "resource": "users/u1/mailFolders('inbox')/messages",
                "notificationUrl": "https://hooks.example.com/graph/mail",
                "expirationDateTime": future,
            }]}).encode()

        with tempfile.TemporaryDirectory() as tmp:
            renewer = gs.Renewer(
                self._settings(), Path(tmp), request=fake_req, now=lambda: now,
                retry_delays=(5.0, 5.0), sleep=slept.append,
            )
            doc = renewer.run()
        self.assertEqual(doc["entries"]["mail-ops"]["state"], "ok")
        self.assertEqual(attempts, {"token": 2, "list": 2})
        self.assertEqual(slept, [5.0, 5.0])

    def test_does_not_retry_sender_refused(self) -> None:
        slept: list[float] = []
        calls = 0

        def fake_req(*_a):
            nonlocal calls
            calls += 1
            raise gss.SenderRefused("bad_url")

        with tempfile.TemporaryDirectory() as tmp:
            renewer = gs.Renewer(
                self._settings(), Path(tmp), request=fake_req,
                retry_delays=(5.0, 5.0), sleep=slept.append,
            )
            doc = renewer.run()
        self.assertEqual(doc["entries"]["mail-ops"]["error"], "request_refused")
        self.assertEqual(calls, 1)
        self.assertEqual(slept, [])


from contextlib import contextmanager


@contextmanager
def _temp_pg_db():
    if psycopg is None or pg_testdb is None:
        raise unittest.SkipTest("psycopg/pg_testdb unavailable")
    name, dsn = pg_testdb.create_db()
    try:
        yield dsn
    finally:
        pg_testdb.drop_db(name)


@unittest.skipIf(psycopg is None or pg_testdb is None, "psycopg/pg_testdb unavailable")
class PostgresWave26CTests(unittest.TestCase):
    def test_lineage_gin_rewrite_matches_unnest_semantics_and_uses_indexes(self) -> None:
        with _temp_pg_db() as dsn, psycopg.connect(dsn) as conn:
            conn.execute("CREATE SCHEMA ontology; CREATE SCHEMA biz;")
            conn.execute(
                "CREATE TABLE ontology.people_excluded_objects (object_id text NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE biz.door_state (id int PRIMARY KEY)"
            )
            conn.execute(
                "CREATE TABLE biz.access_classes ("
                "id int PRIMARY KEY, audience_keys text[] NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE biz.lineage ("
                "view text NOT NULL, handle text NOT NULL, "
                "object_ids text[] NOT NULL DEFAULT '{}', "
                "read_ids text[] NOT NULL DEFAULT '{}', "
                "PRIMARY KEY (view, handle))"
            )
            conn.execute("CREATE INDEX lineage_object_ids ON biz.lineage USING gin (object_ids)")
            conn.execute("CREATE INDEX lineage_read_ids ON biz.lineage USING gin (read_ids)")
            conn.execute(
                "CREATE TABLE biz.orders (handle text PRIMARY KEY, access_class int NOT NULL)"
            )
            from operating.pg.access_classes import OWNER_KEY
            conn.execute("INSERT INTO biz.access_classes VALUES (1, %s), (2, %s)",
                         (["staff:ops"], ["staff:ops", OWNER_KEY]))
            conn.execute("INSERT INTO biz.orders VALUES ('h1', 1), ('h2', 1), ('h3', 1), ('h4', 2), ('h5', 1)")
            conn.execute(
                "INSERT INTO biz.lineage (view, handle, object_ids, read_ids) VALUES "
                "('orders', 'h1', ARRAY['obj:exc1'], '{}'), "
                "('orders', 'h2', ARRAY['obj:ok'], ARRAY['obj:exc2']), "
                "('orders', 'h3', ARRAY['obj:ok'], ARRAY['obj:ok2']), "
                "('orders', 'h4', ARRAY['obj:exc1'], '{}'), "
                "('orders', 'h5', ARRAY[NULL, 'obj:ok'], ARRAY[NULL::text])"
            )
            conn.commit()

            # 1. Empty people_excluded_objects -> 0 unmarked
            with conn.cursor() as cur:
                self.assertEqual(exclusion_leak.business_unmarked(cur), 0)

            # 2. Populate excluded objects (including duplicate) -> exact match (h1 + h2 = 2; h4 already owner)
            conn.execute(
                "INSERT INTO ontology.people_excluded_objects VALUES ('obj:exc1'), ('obj:exc1'), ('obj:exc2')"
            )
            conn.commit()
            with conn.cursor() as cur:
                got = exclusion_leak.business_unmarked(cur)
                cur.execute(
                    "SELECT count(*) FROM biz.orders t JOIN biz.lineage l "
                    "ON l.view = 'orders' AND l.handle = t.handle "
                    "JOIN biz.access_classes a ON a.id = t.access_class "
                    "WHERE NOT (%s = ANY(a.audience_keys)) AND EXISTS ("
                    "SELECT 1 FROM unnest(l.object_ids || l.read_ids) o "
                    "JOIN ontology.people_excluded_objects p ON p.object_id = o)",
                    (OWNER_KEY,),
                )
                expected = int(cur.fetchone()[0])
            self.assertEqual(got, 2)
            self.assertEqual(got, expected)

            # 3. Wave 28C: verify indexed EXISTS semi-join uses people_excluded_objects_by_object
            # (never array_agg + && over 1.28M rows) AND small-among GIN still uses both GIN indexes.
            conn.execute(
                "CREATE INDEX people_excluded_objects_by_object "
                "ON ontology.people_excluded_objects USING hash (object_id)"
            )
            conn.commit()
            conn.execute("SET LOCAL enable_seqscan = off")
            exists_plan = "\n".join(
                r[0] for r in conn.execute(
                    "EXPLAIN SELECT count(*) FROM biz.orders t "
                    "JOIN biz.lineage l ON l.view = 'orders' AND l.handle = t.handle "
                    "JOIN biz.access_classes a ON a.id = t.access_class "
                    "WHERE NOT (%s = ANY(a.audience_keys)) AND EXISTS ("
                    "SELECT 1 FROM unnest("
                    "coalesce(l.object_ids, '{}'::text[]) || coalesce(l.read_ids, '{}'::text[])"
                    ") AS o(id) JOIN ontology.people_excluded_objects p ON p.object_id = o.id)",
                    (OWNER_KEY,),
                ).fetchall()
            )
            self.assertIn("people_excluded_objects_by_object", exists_plan)
            gin_plan = "\n".join(
                r[0] for r in conn.execute(
                    "EXPLAIN SELECT l.handle FROM biz.lineage l "
                    "WHERE l.object_ids && %s::text[] OR l.read_ids && %s::text[]",
                    (["obj:exc1", "obj:exc2"], ["obj:exc1", "obj:exc2"]),
                ).fetchall()
            )
            self.assertIn("lineage_object_ids", gin_plan)
            self.assertIn("lineage_read_ids", gin_plan)

    def test_migration_0107_concurrent_indexes_and_comms_indexes_parity(self) -> None:
        from operating.pg import generic_records
        self.assertIn(("btree", "lower(sender)"), comms_indexes.for_table("emails"))
        self.assertIn(("btree", "(coalesce(message_id, handle))"), comms_indexes.for_table("emails"))

        # Test migration 0107 in isolation (without 0106) both without and with biz.emails
        with tempfile.TemporaryDirectory() as tmp:
            mig_dir = Path(tmp)
            src = MIGRATIONS_DIR / "0107_emails_sender_msgkey_idx.sql"
            self.assertTrue(src.is_file())
            (mig_dir / src.name).write_text(src.read_text("utf-8"), "utf-8")

            # A. Fresh DB without biz.emails -> clean no-op, recorded in ledger
            with _temp_pg_db() as dsn, psycopg.connect(dsn) as conn:
                ran = pg_migrate_run(conn, values={}, directory=mig_dir)
                self.assertEqual(ran, ["0107_emails_sender_msgkey_idx"])
                self.assertEqual(pg_migrate_status(conn, directory=mig_dir)["pending"], [])

            # B. DB with biz.emails -> creates BOTH indexes CONCURRENTLY outside a transaction,
            #    and verifies comms_indexes SQL + generic_records._index_shape parity!
            with _temp_pg_db() as dsn, psycopg.connect(dsn) as conn:
                conn.execute("CREATE SCHEMA biz")
                conn.execute(
                    "CREATE TABLE biz.emails (handle text PRIMARY KEY, sender text, "
                    "message_id text, subject text, said text, sender_domain text, "
                    "received_at timestamptz, mailbox text)"
                )
                conn.commit()
                ran = pg_migrate_run(conn, values={}, directory=mig_dir)
                self.assertEqual(ran, ["0107_emails_sender_msgkey_idx"])
                defs = {
                    name: ddl for name, ddl in conn.execute(
                        "SELECT indexname, indexdef FROM pg_indexes "
                        "WHERE schemaname = 'biz' AND tablename = 'emails'"
                    ).fetchall()
                }
                self.assertIn("emails_lower_sender_idx", defs)
                self.assertIn("emails_message_key_idx", defs)
                self.assertIn("lower(sender)", defs["emails_lower_sender_idx"].lower())
                self.assertIn("coalesce(message_id, handle)", defs["emails_message_key_idx"].lower())

                # Verify comms_indexes DDL executes cleanly on PG AND _index_shape matches pg_get_indexdef
                import re as _re
                for method, key in (("btree", "lower(sender)"), ("btree", "(coalesce(message_id, handle))")):
                    want = generic_records._index_shape(method, key)
                    matched_def = any(
                        _re.sub(r"\s+", "", ddl).lower().endswith(want)
                        for ddl in defs.values()
                    )
                    self.assertTrue(matched_def, f"_index_shape {want!r} did not match {defs!r}")
                # Direct CREATE INDEX using comms_indexes syntax executes without syntax error
                conn.execute("DROP INDEX biz.emails_message_key_idx")
                conn.execute("CREATE INDEX emails_message_key_idx ON biz.emails USING btree ((coalesce(message_id, handle)))")
                conn.commit()

    def test_snapshot_all_watermarks_single_round_trip_and_exact_parity(self) -> None:
        with _temp_pg_db() as dsn, psycopg.connect(dsn) as conn:
            conn.execute("CREATE SCHEMA biz; CREATE SCHEMA assist; CREATE SCHEMA ontology;")
            conn.execute(
                "CREATE TABLE biz.view_state (view text PRIMARY KEY, watermark bigint, "
                "newest_source_at timestamptz, last_ok_at timestamptz, version text)"
            )
            # Match real migration 0041: biz.state.built_at is TEXT NOT NULL (e.g. '...Z' format)!
            conn.execute(
                "CREATE TABLE biz.state (view text PRIMARY KEY, built_at text NOT NULL, digest text)"
            )
            conn.execute(
                "CREATE TABLE biz.comm_text_state (built_at timestamptz, built_field_id bigint)"
            )
            conn.execute(
                "CREATE TABLE ontology.load_state (name text PRIMARY KEY, value jsonb)"
            )
            conn.execute(
                "CREATE TABLE assist.matters_heartbeat (last_cycle_at timestamptz)"
            )
            conn.execute("CREATE TABLE assist.card_readings (read_at timestamptz)")
            conn.execute("CREATE TABLE assist.findings_feed (said_at timestamptz)")
            conn.execute("CREATE TABLE assist.po_events (read_at timestamptz)")
            conn.execute(
                "CREATE TABLE biz.daily_changes_mark (id int PRIMARY KEY, ver bigint, updated_at timestamptz)"
            )
            conn.execute("CREATE TABLE biz.ar_daily_snapshots (snapshot_date date)")

            conn.execute(
                "INSERT INTO biz.view_state VALUES "
                "('purchase_orders', 42, '2026-12-03T09:00:00Z', '2026-12-03T09:05:00Z', 'v1'), "
                "('customer_balances', 50, '2026-12-03T09:10:00Z', '2026-12-03T09:15:00Z', 'v2')"
            )
            conn.execute(
                "INSERT INTO biz.state VALUES "
                "('purchase_orders', '2026-12-03T09:05:00Z', 'dig1'), "
                "('records', '2026-12-03T09:06:00Z', 'dig2')"
            )
            conn.execute("INSERT INTO biz.comm_text_state VALUES ('2026-12-03T09:07:00Z', 77)")
            conn.execute(
                "INSERT INTO ontology.load_state VALUES "
                "('change_seq', '1234'::jsonb), ('delta_at', '\"2026-12-03T09:08:00Z\"'::jsonb)"
            )
            conn.execute("INSERT INTO assist.matters_heartbeat VALUES ('2026-12-03T09:09:00Z')")
            conn.execute("INSERT INTO assist.card_readings VALUES ('2026-12-03T09:10:00Z')")
            conn.execute("INSERT INTO assist.findings_feed VALUES ('2026-12-03T09:11:00Z')")
            conn.execute("INSERT INTO assist.po_events VALUES ('2026-12-03T09:12:00Z')")
            conn.execute("INSERT INTO biz.daily_changes_mark VALUES (1, 9, '2026-12-03T09:13:00Z')")
            conn.execute("INSERT INTO biz.ar_daily_snapshots VALUES ('2026-12-03')")
            conn.commit()

            # Compute reference snapshot via the multi-query fallback
            expected = aac._snapshot_pg_watermarks_fallback(conn, "biz")
            self.assertIsNotNone(expected)

            # Clear cache so first call probes once + runs 1 query; second call runs STRICTLY 1 query!
            with aac._WATERMARK_RELS_LOCK:
                aac._WATERMARK_RELS_CACHE.clear()

            class _CountingConn:
                _single_query_watermarks = True

                def __init__(self, inner):
                    self._inner = inner
                    self.count = 0

                @property
                def info(self):
                    return self._inner.info

                def execute(self, *args, **kwargs):
                    self.count += 1
                    return self._inner.execute(*args, **kwargs)

                def rollback(self):
                    return self._inner.rollback()

            wrapped = _CountingConn(conn)
            first = aac._snapshot_pg_watermarks_single_query(wrapped, "biz")
            self.assertEqual(first, expected)
            self.assertEqual(wrapped.count, 2)  # 1 catalog probe (cached) + 1 UNION ALL

            wrapped.count = 0
            second = aac._snapshot_pg_watermarks_single_query(wrapped, "biz")
            self.assertEqual(second, expected)
            self.assertEqual(wrapped.count, 1)  # Warm call: STRICTLY 1 Postgres round-trip!


if __name__ == "__main__":
    unittest.main()
