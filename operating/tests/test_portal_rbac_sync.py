"""Unit tests for operating.portal_rbac_sync (Portal RBAC L1-L5 feed sync & 30m fail-closed guard)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

from operating import employee_permissions as ep
from operating import employee_permissions_portal as portal
from operating import portal_rbac_sync as sync


TID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def _oid(digit: str) -> str:
    return f"{digit * 8}-{digit * 4}-{digit * 4}-{digit * 4}-{digit * 12}"


class PortalRbacSyncTests(unittest.TestCase):
    def test_parses_l1_to_l5_and_round_trips_through_portal_access_snapshot(self):
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        feed = {
            "authz_version": "portal-authz-2026-12-02.42",
            "people": [
                {
                    "id": "u-l1",
                    "email": "associate@example.com",
                    "access_level": 1,
                    "active": True,
                    "entra_tenant_id": TID,
                    "entra_object_id": _oid("1"),
                },
                {
                    "id": "u-qa-l2",
                    "email": "qa.tech@example.com",
                    "role": "STAFF",
                    "access_level": "L2",
                    "active": True,
                    "entra_tenant_id": TID,
                    "entra_object_id": _oid("2"),
                    "department_memberships": [
                        {"department_id": "dept-qa", "code": "QUALITY", "provenance": "PORTAL", "department_active": True},
                    ],
                    "access_scopes": [
                        {"scope_type": "DATA", "scope_key": "operations.quality", "effect": "ALLOW"},
                    ],
                    "policy_denies": [
                        {"id": "deny-fin", "capability": "VIEW_OPERATIONS", "state": "ACTIVE", "data_key": "operations.finance"},
                    ],
                    "mrp_warehouse": False,
                    "mrp_production": True,
                    "mrp_rnd": False,
                },
                {
                    "id": "u-l3",
                    "email": "manager@example.com",
                    "access_level": "L3",
                    "active": True,
                    "entra_tenant_id": TID,
                    "entra_object_id": _oid("3"),
                },
                {
                    "id": "u-l4",
                    "email": "admin@example.com",
                    "access_level": "L4",
                    "active": True,
                    "entra_tenant_id": TID,
                    "entra_object_id": _oid("4"),
                },
                {
                    "id": "u-l5",
                    "email": "exec@example.com",
                    "access_level": "L5",
                    "active": True,
                    "entra_tenant_id": TID,
                    "entra_object_id": _oid("5"),
                },
            ],
        }
        raw = json.dumps(feed).encode("utf-8")

        def fake_opener(req, timeout):
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(req.data)
            self.assertEqual(req.full_url, sync.PORTAL_PEOPLE_ENDPOINT)
            self.assertEqual(timeout, sync.HTTP_TIMEOUT_SECONDS)
            self.assertEqual(req.headers.get("Authorization"), "Bearer test-token")
            return raw

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "rbac" / "portal_access.json"
            audit_path = Path(tmp) / "rbac" / "sync_audit.jsonl"
            res = sync.sync_portal_people(
                snap_path,
                url="https://www.plxcustomer.io/api/internal/mc/people",
                token="test-token",
                opener=fake_opener,
                now=now,
                audit_log_path=audit_path,
            )

            self.assertEqual(res.user_count, 5)
            self.assertEqual(res.active_count, 5)
            self.assertEqual(res.levels, {"L1": 1, "L2": 1, "L3": 1, "L4": 1, "L5": 1})
            self.assertEqual(res.policy_version, portal.POLICY_VERSION)
            self.assertEqual(res.authz_version, "portal-authz-2026-12-02.42")

            # Verify atomic 0600 file in 0700 directory
            self.assertEqual(stat.S_IMODE(snap_path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(snap_path.stat().st_mode), 0o600)

            # Verify snapshot records POLICY_VERSION + authz_version and loads via PortalAccessSnapshot
            doc = json.loads(snap_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["schema"], ep.PORTAL_ACCESS_SNAPSHOT_SCHEMA)
            self.assertIn(portal.POLICY_VERSION, doc["note"])
            self.assertIn("portal-authz-2026-12-02.42", doc["note"])
            # Real accessLevel populated on all 5 users (never null!)
            self.assertTrue(all(u["accessLevel"] in portal.ACCESS_LEVELS for u in doc["users"]))

            reader = ep.PortalAccessSnapshot(snap_path, max_age_hours=0.5, clock=lambda: now)
            qa_principal = ep.EmployeePrincipal(tenant_id=TID, object_id=_oid("2"))
            qa_row = reader(qa_principal)
            self.assertIsNotNone(qa_row)
            self.assertEqual(qa_row.access_level, "L2")
            self.assertEqual(qa_row.role, "STAFF")
            self.assertIn("production", qa_row.mrp_modules)
            self.assertEqual(qa_row.clearance_departments, frozenset({"QUALITY"}))
            self.assertEqual(len(qa_row.scopes), 1)
            self.assertEqual(qa_row.scopes[0].key, "operations.quality")
            self.assertEqual(len(qa_row.explicit_denies), 1)
            self.assertEqual(qa_row.explicit_denies[0].data_key, "operations.finance")

            # Verify audit log recorded policy_version + authz_version
            audit_lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(audit_lines), 1)
            self.assertEqual(audit_lines[0]["policy_version"], portal.POLICY_VERSION)
            self.assertEqual(audit_lines[0]["authz_version"], "portal-authz-2026-12-02.42")

    def test_30_minute_fail_closed_staleness_guard(self):
        t0 = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        doc, _ = sync.build_snapshot_document(
            [{"email": "staff@example.com", "access_level": "L2", "active": True}],
            read_at=t0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "portal_access.json"
            sync.write_snapshot_atomic(p, doc)

            # Exactly at 30 minutes: still fresh
            t_30 = t0 + timedelta(minutes=30)
            self.assertTrue(sync.is_snapshot_fresh(p, max_age_minutes=30, now=t_30))
            d_ok = sync.check_session_allowed(p, access_level="L2", max_age_minutes=30, now=t_30)
            self.assertTrue(d_ok.allowed)
            self.assertTrue(d_ok.fresh)
            self.assertFalse(d_ok.alarm)

            # Past 30 minutes (30m 01s): stale -> denies L1-L4 & unknown, alarms
            t_stale = t0 + timedelta(minutes=30, seconds=1)
            self.assertFalse(sync.is_snapshot_fresh(p, max_age_minutes=30, now=t_stale))
            for lvl in ("L1", "L2", "L3", "L4", None, ""):
                dec = sync.check_session_allowed(p, access_level=lvl, max_age_minutes=30, now=t_stale)
                self.assertFalse(dec.allowed, f"level {lvl!r} must be denied when stale")
                self.assertFalse(dec.fresh)
                self.assertTrue(dec.alarm)
                self.assertEqual(dec.reason, "portal_rbac_snapshot_stale")

            # L5 gets alarmed breakglass when stale
            dec_l5 = sync.check_session_allowed(p, access_level="L5", max_age_minutes=30, now=t_stale)
            self.assertTrue(dec_l5.allowed)
            self.assertFalse(dec_l5.fresh)
            self.assertTrue(dec_l5.alarm)

            # Future-dated read_at (> 5m ahead): rejected fail-closed
            t_past = t0 - timedelta(minutes=10)
            self.assertFalse(sync.is_snapshot_fresh(p, max_age_minutes=30, now=t_past))
            dec_fut = sync.check_session_allowed(p, access_level="L2", max_age_minutes=30, now=t_past)
            self.assertFalse(dec_fut.allowed)
            self.assertEqual(dec_fut.reason, "portal_rbac_snapshot_future")

            # Missing snapshot file: fail-closed
            missing = Path(tmp) / "does_not_exist.json"
            self.assertFalse(sync.is_snapshot_fresh(missing, max_age_minutes=30, now=t0))
            dec_miss = sync.check_session_allowed(missing, access_level="L3", max_age_minutes=30, now=t0)
            self.assertFalse(dec_miss.allowed)
            self.assertEqual(dec_miss.reason, "portal_rbac_snapshot_missing")

    def test_rejects_off_route_before_credentials_leave(self):
        endpoint = sync.PORTAL_PEOPLE_ENDPOINT
        fake = mock.Mock()
        for url in (
            endpoint.replace("https:", "http:"),
            endpoint.replace("www.", "test@www."),
            endpoint.replace(".io/", ".io.invalid/"),
            endpoint.replace(".io/", ".io:443/"),
            endpoint.replace("people", "other"),
            endpoint + "/", endpoint + "?page=1", endpoint + "#", endpoint + "\n",
        ):
            with self.subTest(url=url), self.assertRaises(sync.PortalRbacSyncError) as caught:
                sync.fetch_portal_people(url=url, token="test-token", opener=fake)
            self.assertEqual(caught.exception.code, "portal_people_url_invalid")
        with self.assertRaises(sync.PortalRbacSyncError) as caught:
            sync.fetch_portal_people(url=endpoint, token="test\r\nInjected: value", opener=fake)
        self.assertEqual(caught.exception.code, "portal_people_token_invalid")
        fake.assert_not_called()

    def test_transport_requires_exact_200_and_bounds_response(self):
        for status, raw, expected in (
            (200, b"[]", None),
            (201, b"[]", "portal_people_http_201"),
            (204, b"", "portal_people_http_204"),
            (None, b"[]", "portal_people_invalid_response"),
            (200, b"[]" + b" " * 4_000_000, "portal_people_response_too_large"),
        ):
            with self.subTest(status=status, size=len(raw)), mock.patch.object(sync.http, "build_opener") as build:
                response = io.BytesIO(raw)
                response.status = status
                build.return_value.open.return_value = response
                args = dict(url=sync.PORTAL_PEOPLE_ENDPOINT, token="test-token", timeout=5)
                if expected is None:
                    self.assertEqual(sync.fetch_portal_people(**args), [])
                else:
                    with self.assertRaises(sync.PortalRbacSyncError) as caught:
                        sync.fetch_portal_people(**args)
                    self.assertEqual(caught.exception.code, expected)
                build.return_value.open.assert_called_once()
                self.assertTrue(response.closed)

    def test_redirect_never_followed_and_transport_errors_sanitized(self):
        endpoint = sync.PORTAL_PEOPLE_ENDPOINT
        other = "https://other.invalid/"
        for error, expected in (
            (HTTPError(endpoint, 302, "test-token", {"Location": other}, None), "portal_people_http_302"),
            (HTTPError(endpoint, 403, "test-token", {}, None), "portal_people_http_403"),
            (URLError("test-token"), "portal_people_network_error:URLError"),
            (TimeoutError("test-token"), "portal_people_network_error:TimeoutError"),
        ):
            with self.subTest(expected=expected), mock.patch.object(sync.http, "build_opener") as build:
                build.return_value.open.side_effect = error
                with self.assertRaises(sync.PortalRbacSyncError) as caught:
                    sync.fetch_portal_people(url=endpoint, token="test-token")
                self.assertEqual(str(caught.exception), expected)
                build.return_value.open.assert_called_once()
                request = build.return_value.open.call_args.args[0]
                handler = build.call_args.args[0]
                self.assertIsNone(handler.redirect_request(request, None, 302, "", {}, other))

    def test_injected_feed_rejects_invalid_json_encoding_and_size(self):
        for raw, expected in (
            (b"test-token", "portal_people_invalid_json:JSONDecodeError"),
            (b"\xff", "portal_people_invalid_json:UnicodeDecodeError"),
            (b" " * 4_000_001, "portal_people_response_too_large"),
        ):
            with self.subTest(expected=expected), self.assertRaises(sync.PortalRbacSyncError) as caught:
                sync.fetch_portal_people(url=sync.PORTAL_PEOPLE_ENDPOINT, token="test-token",
                                         opener=mock.Mock(return_value=raw))
            self.assertEqual(str(caught.exception), expected)

    def test_missing_env_vars_fail_closed_never_hardcoded(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(sync.PortalRbacSyncError) as ctx:
                sync.fetch_portal_people()
            self.assertEqual(ctx.exception.code, "portal_people_url_missing")

            with self.assertRaises(sync.PortalRbacSyncError) as ctx2:
                sync.fetch_portal_people(url="https://www.plxcustomer.io/api/internal/mc/people")
            self.assertEqual(ctx2.exception.code, "portal_people_token_missing")


if __name__ == "__main__":
    unittest.main()
