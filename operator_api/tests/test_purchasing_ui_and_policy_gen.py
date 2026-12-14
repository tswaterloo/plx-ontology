"""Tests for the live 6-stage purchasing pipeline API and production policy generator."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from integrations.people_exclusion import PeopleExclusion, SCHEMA as EXCLUSION_SCHEMA
from operating import employee_permissions as ep
from operating import employee_permissions_portal as portal
from operating.purchasing_loop import (
    LOOP_EXCEPTION_NEXT_STEP,
    PURCHASING_STAGE_SEQUENCE,
    build_purchasing_loop,
    load_purchasing_loop_from_pg,
)
from operator_api.app import create_app
from operator_api.auth import DevAuth, fixture_identity
from operator_api.mock import MockBackend
from scripts import generate_production_policy as policy_gen

TENANT_OID = "11111111-1111-4111-8111-111111111111"
USER_QA_L3_OID = "22222222-2222-4222-8222-222222222222"
USER_PROC_L2_OID = "33333333-3333-4333-8333-333333333333"
USER_LIMITED_L1_OID = "44444444-4444-4444-8444-444444444444"
USER_ADMIN_L4_OID = "55555555-5555-4555-8555-555555555555"
USER_EXCLUDED_OID = "66666666-6666-4666-8666-666666666666"
USER_OWNER_OID = "77777777-7777-4777-8777-777777777777"


def _signed_in_client(backend=None) -> TestClient:
    app = create_app(
        backend if backend is not None else MockBackend(),
        DevAuth(fixture_identity("plx", ["staff:purchasing"]), mode="mock"),
        secure_cookie=False,
    )
    client = TestClient(app, base_url="http://testserver")
    resp = client.post("/api/auth/dev-login", json={})
    assert resp.status_code == 200, resp.text
    return client


class PurchasingPipelineApiTests(unittest.TestCase):
    def test_requires_authenticated_reader(self) -> None:
        app = create_app(
            MockBackend(),
            DevAuth(fixture_identity("plx", ["staff:purchasing"]), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        resp = client.get("/api/po/pipeline")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["error"]["code"], "sign_in_required")

    def test_returns_six_stage_summary_and_exception_items(self) -> None:
        client = _signed_in_client()
        resp = client.get("/api/po/pipeline")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()

        self.assertIn("summary", body)
        self.assertEqual(set(body["summary"]["stages"].keys()), set(PURCHASING_STAGE_SEQUENCE))
        self.assertEqual(set(body["summary"]["exceptions"].keys()), set(LOOP_EXCEPTION_NEXT_STEP.keys()))
        self.assertGreaterEqual(body["total"], 6)
        self.assertFalse(body["has_more"])

        by_po = {item["po_number"]: item for item in body["items"]}
        self.assertIn("90455", by_po)
        shipped = by_po["90455"]
        self.assertEqual(shipped["stage"], "shipped_bol")
        self.assertEqual(shipped["carrier"], "FedEx")
        self.assertEqual(shipped["bol_number"], "BOL-7712")
        self.assertEqual(shipped["pod_status"], "missing")
        self.assertIn("shipped_no_pod", shipped["exceptions"])
        self.assertTrue(shipped["why"])
        self.assertTrue(shipped["citations"])
        self.assertEqual(shipped["recommended_next_step"], "follow_up_supplier_for_eta")
        self.assertIsNotNone(shipped["draft_followup"])
        self.assertTrue(shipped["draft_followup"]["requires_confirmation"])

        pod_item = by_po["90460"]
        self.assertEqual(pod_item["stage"], "pod_received")
        self.assertEqual(pod_item["pod_status"], "received")
        self.assertEqual(pod_item["receipt_status"], "missing")
        self.assertIn("pod_missing_erp_receipt", pod_item["exceptions"])
        self.assertEqual(pod_item["draft_followup"]["action_kind"], "erp_entry_sheet")

    def test_stage_exception_supplier_filters_and_pagination(self) -> None:
        client = _signed_in_client()

        r_stage = client.get("/api/po/pipeline", params={"stage": "shipped_bol"})
        self.assertEqual(r_stage.status_code, 200)
        d_stage = r_stage.json()
        self.assertEqual([i["po_number"] for i in d_stage["items"]], ["90455"])
        self.assertEqual(d_stage["total"], 1)
        # Summary counts remain across the full evaluated set.
        self.assertEqual(d_stage["summary"]["stages"]["receipt_posted"], 1)

        r_exc = client.get("/api/po/pipeline", params={"exception": "receipt_missing_invoice"})
        self.assertEqual(r_exc.status_code, 200)
        d_exc = r_exc.json()
        self.assertEqual([i["po_number"] for i in d_exc["items"]], ["90472"])

        r_sup = client.get("/api/po/pipeline", params={"supplier": "ridgeway"})
        self.assertEqual(r_sup.status_code, 200)
        self.assertEqual([i["po_number"] for i in r_sup.json()["items"]], ["90455"])

        r_p1 = client.get("/api/po/pipeline", params={"limit": 2, "offset": 0})
        self.assertEqual(r_p1.status_code, 200)
        p1 = r_p1.json()
        self.assertEqual(len(p1["items"]), 2)
        self.assertTrue(p1["has_more"])

        r_p2 = client.get("/api/po/pipeline", params={"limit": 2, "offset": 2})
        self.assertEqual(r_p2.status_code, 200)
        p2 = r_p2.json()
        self.assertEqual(len(p2["items"]), 2)
        self.assertNotEqual(
            [i["po_number"] for i in p1["items"]],
            [i["po_number"] for i in p2["items"]],
        )

    def test_rejects_invalid_stage_or_exception_filter(self) -> None:
        client = _signed_in_client()
        self.assertEqual(client.get("/api/po/pipeline", params={"stage": "bogus"}).status_code, 422)
        self.assertEqual(client.get("/api/po/pipeline", params={"exception": "bogus"}).status_code, 422)

    def test_uses_readers_guarded_pg_schema_through_scoped_read(self) -> None:
        class FakeDoorObj:
            grant = {"reader": "test-reader-grant"}

        class FakeDoors:
            def __init__(self) -> None:
                self.seen_readers = []

            def decide(self, who):
                return True

            def access_mark(self, who):
                return None

            def get(self, who):
                self.seen_readers.append(who)
                return (FakeDoorObj(), "postgresql://guarded.example/db", {"plx.reader_audience": '["staff:purchasing"]'})

            def decide_now(self, who):
                return None

        class GuardedBackend(MockBackend):
            def __init__(self) -> None:
                super().__init__()
                self.doors = FakeDoors()

        fake_pg = object()

        @contextmanager
        def fake_conn():
            yield fake_pg

        class FakePool:
            def connection(self):
                return fake_conn()

        captured: dict[str, object] = {}

        def fake_scoped_read(pg, door, work, seconds, *, person=False, extra=None, **kwargs):
            captured["pg"] = pg
            captured["door_grant"] = door.grant
            captured["person"] = person
            captured["extra"] = extra
            return work(pg)

        def fake_loader(pg, guarded_schema="biz_sql", **kwargs):
            captured["guarded_schema"] = guarded_schema
            captured["limit"] = kwargs.get("limit")
            return build_purchasing_loop(
                purchase_orders=[
                    {
                        "handle": "bc://test/purchaseOrders/50001",
                        "po_number": "50001",
                        "supplier": "Granite Chemical Co",
                        "status": "open",
                        "order_date": "2026-10-01",
                        "requested_date": "2026-10-10",
                    }
                ],
                as_of=date(2026, 10, 29),
            )

        backend = GuardedBackend()
        client = _signed_in_client(backend=backend)
        with mock.patch("operating.page_reads.pool_for", return_value=FakePool()), \
             mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=fake_scoped_read), \
             mock.patch("operator_api.purchasing_routes.load_purchasing_loop_from_pg", side_effect=fake_loader):
            resp = client.get("/api/po/pipeline")

        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(captured["guarded_schema"], "biz_sql")
        self.assertFalse(captured["person"])
        self.assertEqual(captured["door_grant"], {"reader": "test-reader-grant"})
        self.assertEqual(captured["extra"], {"plx.reader_audience": '["staff:purchasing"]'})
        self.assertEqual([i["po_number"] for i in resp.json()["items"]], ["50001"])

    def test_fails_closed_when_reader_door_not_decided_or_unguarded_schema(self) -> None:
        class EmptyDoors:
            def decide(self, who):
                return False

            def access_mark(self, who):
                return None

            def get(self, who):
                return None

            def decide_now(self, who):
                return None

        class BackendWithNoDoor(MockBackend):
            def __init__(self) -> None:
                super().__init__()
                self.doors = EmptyDoors()

        client = _signed_in_client(backend=BackendWithNoDoor())
        resp = client.get("/api/po/pipeline")
        self.assertEqual(resp.status_code, 503)

        # Direct call to load_purchasing_loop_from_pg must refuse raw unguarded `biz`.
        with self.assertRaises(ValueError):
            load_purchasing_loop_from_pg(object(), guarded_schema="biz")

    def test_acl_keyed_ttl_cache_isolates_readers_doors_and_honors_refresh(self) -> None:
        from operator_api import purchasing_routes as pr

        class DynamicDoorObj:
            def __init__(self, grant_id: str) -> None:
                self.grant = {"reader": grant_id}

        class DynamicDoors:
            def __init__(self) -> None:
                self.grant_by_key: dict[str, str] = {}
                self.mark_by_key: dict[str, str] = {}
                self.revoked: set[str] = set()
                self._stamp = 1

            def decide(self, who):
                return who.key not in self.revoked

            def access_mark(self, who):
                return self.mark_by_key.get(who.key, "mark-v1")

            def stamp(self):
                return self._stamp

            def get(self, who):
                if who.key in self.revoked:
                    return None
                grant = self.grant_by_key.get(who.key, f"grant:{who.key}")
                return (DynamicDoorObj(grant), "postgresql://guarded.example/db", {"plx.reader_audience": f'["{who.key}"]'})

            def decide_now(self, who):
                return self.get(who)

        class GuardedBackend(MockBackend):
            def __init__(self) -> None:
                super().__init__()
                self.doors = DynamicDoors()

        @contextmanager
        def fake_conn():
            yield object()

        class FakePool:
            def connection(self):
                return fake_conn()

        load_calls: list[str] = []

        def fake_scoped_read(pg, door, work, seconds, *, person=False, extra=None, **kwargs):
            load_calls.append(str(door.grant.get("reader")))
            return work(pg)

        def fake_loader(pg, guarded_schema="biz_sql", **kwargs):
            call_idx = len(load_calls)
            return build_purchasing_loop(
                purchase_orders=[
                    {
                        "handle": f"bc://test/purchaseOrders/7000{call_idx}",
                        "po_number": f"7000{call_idx}",
                        "supplier": f"Supplier {call_idx}",
                        "status": "open",
                        "order_date": "2026-10-01",
                        "requested_date": "2026-10-10",
                    }
                ],
                as_of=date(2026, 10, 29),
            )

        backend = GuardedBackend()
        identity_a = fixture_identity("plx", ["staff:purchasing"])
        identity_b = fixture_identity("plx", ["staff:finance"])
        current_identity = {"fn": identity_a}

        app = create_app(
            backend,
            DevAuth(lambda: current_identity["fn"](), mode="mock"),
            secure_cookie=False,
        )
        client = TestClient(app, base_url="http://testserver")
        login_resp = client.post("/api/auth/dev-login", json={})
        self.assertEqual(login_resp.status_code, 200, login_resp.text)

        with mock.patch("operating.page_reads.pool_for", return_value=FakePool()), \
             mock.patch("operating.ontology_tools_sql.scoped_read", side_effect=fake_scoped_read), \
             mock.patch("operator_api.purchasing_routes.load_purchasing_loop_from_pg", side_effect=fake_loader):
            # 1. Cold read for reader A -> hits PG loader once.
            r1 = client.get("/api/po/pipeline")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual([i["po_number"] for i in r1.json()["items"]], ["70001"])
            self.assertEqual(len(load_calls), 1)

            # 2. Warm repeat for reader A -> hits response cache (zero PG calls).
            r2 = client.get("/api/po/pipeline")
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json(), r1.json())
            self.assertEqual(len(load_calls), 1)

            # 3. Different filter for reader A -> reuses reader A's cached report (zero PG calls).
            r3 = client.get("/api/po/pipeline", params={"stage": "sent"})
            self.assertEqual(r3.status_code, 200)
            self.assertEqual([i["po_number"] for i in r3.json()["items"]], ["70001"])
            self.assertEqual(len(load_calls), 1)

            # 4. Different reader B -> MUST NOT share reader A's cache!
            current_identity["fn"] = identity_b
            r4 = client.get("/api/po/pipeline")
            self.assertEqual(r4.status_code, 200)
            self.assertEqual([i["po_number"] for i in r4.json()["items"]], ["70002"])
            self.assertEqual(len(load_calls), 2)

            # 5. Back to reader A with changed door access_mark -> MUST invalidate and reload!
            current_identity["fn"] = identity_a
            backend.doors.mark_by_key["staff:purchasing"] = "mark-v2"
            r5 = client.get("/api/po/pipeline")
            self.assertEqual(r5.status_code, 200)
            self.assertEqual([i["po_number"] for i in r5.json()["items"]], ["70003"])
            self.assertEqual(len(load_calls), 3)

            # 6. Explicit ?refresh=1 -> bypasses cache and reloads!
            r6 = client.get("/api/po/pipeline", params={"refresh": "1"})
            self.assertEqual(r6.status_code, 200)
            self.assertEqual([i["po_number"] for i in r6.json()["items"]], ["70004"])
            self.assertEqual(len(load_calls), 4)

            # 7. Revoked door -> MUST fail closed (503), never serving cached entry!
            backend.doors.revoked.add("staff:purchasing")
            r7 = client.get("/api/po/pipeline")
            self.assertEqual(r7.status_code, 503)

        # 8. Eviction caps cleanly at 64 entries.
        bounded_cache = pr._PerReaderPipelineCache(ttl_seconds=45.0, max_entries=64)
        for i in range(80):
            bounded_cache.put_response((f"r{i}", "d1", None, None, "", 50, 0), f'{{"i":{i}}}')
        self.assertEqual(len(bounded_cache._responses), 64)
        self.assertIsNone(bounded_cache.get_response(("r0", "d1", None, None, "", 50, 0)))
        self.assertIsNotNone(bounded_cache.get_response(("r79", "d1", None, None, "", 50, 0)))


class ProductionPolicyGeneratorTests(unittest.TestCase):
    def _write_fixture_inputs(self, root: Path, *, include_excluded_in_full_read: bool = False) -> dict[str, Path]:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        portal_access = {
            "schema": ep.PORTAL_ACCESS_SNAPSHOT_SCHEMA,
            "source": "portal-test-export",
            "read_at": now_iso,
            "users": [
                {
                    "id": "usr_qa_l3",
                    "email": "qa.lead@fixture.example",
                    "role": "MANAGER",
                    "accessLevel": "L3",
                    "isActive": True,
                    "entraTenantId": TENANT_OID,
                    "entraObjectId": USER_QA_L3_OID,
                    "mrpWarehouse": False,
                    "mrpProduction": False,
                    "mrpRnD": False,
                    "departmentIds": ["dept_quality_01"],
                    "departmentMemberships": [
                        {"code": "QUALITY", "provenance": "PORTAL", "departmentActive": True}
                    ],
                    "accessScopes": [
                        {"scopeType": "COMPANY", "scopeKey": "petra-hygienic-plx", "effect": "ALLOW"},
                        {"scopeType": "DATA", "scopeKey": "operations.quality", "effect": "ALLOW"},
                    ],
                    "policyDenies": [],
                },
                {
                    "id": "usr_proc_l2",
                    "email": "buyer.staff@fixture.example",
                    "role": "STAFF",
                    "accessLevel": "L2",
                    "isActive": True,
                    "entraTenantId": TENANT_OID,
                    "entraObjectId": USER_PROC_L2_OID,
                    "mrpWarehouse": False,
                    "mrpProduction": False,
                    "mrpRnD": False,
                    "departmentIds": ["dept_proc_01"],
                    "departmentMemberships": [
                        {"code": "PROC", "provenance": "PORTAL", "departmentActive": True}
                    ],
                    "accessScopes": [
                        {"scopeType": "COMPANY", "scopeKey": "petra-hygienic-plx", "effect": "ALLOW"},
                        {"scopeType": "DATA", "scopeKey": "operations.procurement", "effect": "ALLOW"},
                        {"scopeType": "DATA", "scopeKey": "operations.finance", "effect": "ALLOW"},
                    ],
                    "policyDenies": [],
                },
                {
                    "id": "usr_limited_l1",
                    "email": "limited.l1@fixture.example",
                    "role": "STAFF",
                    "accessLevel": "L1",
                    "isActive": True,
                    "entraTenantId": TENANT_OID,
                    "entraObjectId": USER_LIMITED_L1_OID,
                    "mrpWarehouse": False,
                    "mrpProduction": False,
                    "mrpRnD": False,
                    "departmentIds": ["dept_quality_01", "dept_fin_01"],
                    "departmentMemberships": [
                        {"code": "QUALITY", "provenance": "PORTAL", "departmentActive": True}
                    ],
                    "accessScopes": [
                        {"scopeType": "COMPANY", "scopeKey": "petra-hygienic-plx", "effect": "ALLOW"},
                        {"scopeType": "DATA", "scopeKey": "operations.quality", "effect": "ALLOW"},
                        {"scopeType": "DATA", "scopeKey": "operations.finance", "effect": "ALLOW"},
                    ],
                    "policyDenies": [],
                },
                {
                    "id": "usr_admin_l4",
                    "email": "finance.admin@fixture.example",
                    "role": "ADMIN",
                    "accessLevel": "L4",
                    "isActive": True,
                    "entraTenantId": TENANT_OID,
                    "entraObjectId": USER_ADMIN_L4_OID,
                    "mrpWarehouse": False,
                    "mrpProduction": False,
                    "mrpRnD": False,
                    "departmentIds": ["dept_fin_01"],
                    "departmentMemberships": [
                        {"code": "FIN", "provenance": "PORTAL", "departmentActive": True}
                    ],
                    "accessScopes": [
                        {"scopeType": "COMPANY", "scopeKey": "petra-hygienic-plx", "effect": "ALLOW"},
                        {"scopeType": "DATA", "scopeKey": "operations.finance", "effect": "ALLOW"},
                    ],
                    "policyDenies": [],
                },
                {
                    "id": "usr_excluded",
                    "email": "excluded.person@fixture.example",
                    "role": "MANAGER",
                    "accessLevel": "L3",
                    "isActive": True,
                    "entraTenantId": TENANT_OID,
                    "entraObjectId": USER_EXCLUDED_OID,
                    "mrpWarehouse": False,
                    "mrpProduction": False,
                    "mrpRnD": False,
                    "departmentIds": ["dept_quality_01"],
                    "departmentMemberships": [
                        {"code": "QUALITY", "provenance": "PORTAL", "departmentActive": True}
                    ],
                    "accessScopes": [
                        {"scopeType": "COMPANY", "scopeKey": "petra-hygienic-plx", "effect": "ALLOW"},
                        {"scopeType": "DATA", "scopeKey": "operations.quality", "effect": "ALLOW"},
                    ],
                    "policyDenies": [],
                },
            ],
        }
        departments = [
            {"id": "dept_quality_01", "code": "QUALITY", "is_active": True},
            {"id": "dept_proc_01", "code": "PROC", "is_active": True},
            {"id": "dept_ops_01", "code": "OPS", "is_active": True},
            {"id": "dept_fin_01", "code": "FIN", "is_active": True},
            {"id": "dept_wh_01", "code": "WH", "is_active": True},
            {"id": "dept_prod_01", "code": "PROD", "is_active": True},
            {"id": "dept_sales_01", "code": "SALES", "is_active": True},
            {"id": "dept_exec_01", "code": "EXEC", "is_active": True},
        ]
        existing_policy = {
            "schema": ep.POLICY_SCHEMA,
            "tenant": "plx",
            "entra_tenant_id": TENANT_OID,
            "clearance_by_access_level": {
                "L1": "internal",
                "L2": "internal",
                "L3": "confidential",
                "L4": "confidential",
                "L5": "restricted",
            },
            "principals": {
                "staff:quality": {
                    "capability": "MANAGE_OPERATIONS",
                    "company_key": "petra-hygienic-plx",
                    "data_key": "operations.quality",
                    "department_ids": ["owner-eval-department"],
                }
            },
            "full_read": [
                {
                    "object_id": USER_EXCLUDED_OID if include_excluded_in_full_read else USER_OWNER_OID,
                    "granted_by": "test-owner",
                    "granted_at": "2026-11-01",
                    "reason": "Audited fixture executive full read",
                    "scopes": ["finance", "mail", "sharepoint", "teams"],
                    "mail_scope": "all",
                    "owner": True,
                }
            ],
            "shared_mailboxes": ["orders@fixture.example"],
            "service_principal_object_ids": [],
        }

        pa_path = root / "portal_access.json"
        dept_path = root / "departments.json"
        existing_path = root / "existing_policy.json"
        excl_path = root / "excluded_people.json"
        out_path = root / "employee_policy.json"

        pa_path.write_text(json.dumps(portal_access, indent=2), encoding="utf-8")
        dept_path.write_text(json.dumps(departments, indent=2), encoding="utf-8")
        existing_path.write_text(json.dumps(existing_policy, indent=2), encoding="utf-8")
        excl_path.write_text(
            json.dumps({"schema": EXCLUSION_SCHEMA, "object_ids": [USER_EXCLUDED_OID]}),
            encoding="utf-8",
        )
        return {
            "portal_access": pa_path,
            "departments": dept_path,
            "existing_policy": existing_path,
            "people_exclusion": excl_path,
            "out": out_path,
        }

    def test_dry_run_does_not_write_and_apply_generates_valid_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._write_fixture_inputs(Path(tmp))

            # Dry run by default: must not create output file.
            rc_dry = policy_gen.main([
                "--portal-access", str(paths["portal_access"]),
                "--departments", str(paths["departments"]),
                "--existing-policy", str(paths["existing_policy"]),
                "--people-exclusion", str(paths["people_exclusion"]),
                "--strict-departments",
                "--out", str(paths["out"]),
            ])
            self.assertEqual(rc_dry, 0)
            self.assertFalse(paths["out"].exists())

            # Explicit --apply writes atomically and validates with EmployeePermissionPolicy.from_file.
            rc_apply = policy_gen.main([
                "--portal-access", str(paths["portal_access"]),
                "--departments", str(paths["departments"]),
                "--existing-policy", str(paths["existing_policy"]),
                "--people-exclusion", str(paths["people_exclusion"]),
                "--strict-departments",
                "--out", str(paths["out"]),
                "--apply",
            ])
            self.assertEqual(rc_apply, 0)
            self.assertTrue(paths["out"].exists())

            raw_text = paths["out"].read_text(encoding="utf-8")
            self.assertNotIn("owner-eval-department", raw_text)

            loaded = ep.EmployeePermissionPolicy.from_file(paths["out"])
            self.assertEqual(loaded.tenant, "plx")
            self.assertEqual(loaded.entra_tenant_id, TENANT_OID)
            self.assertIn(USER_OWNER_OID, loaded.full_read)
            self.assertIn("orders@fixture.example", loaded.shared_mailboxes)
            for expected_principal in (
                "staff:quality",
                "staff:purchasing",
                "staff:operations",
                "staff:production",
                "staff:warehouse",
                "staff:customers",
                "staff:finance",
                "staff:executive",
                "review:identity",
            ):
                self.assertIn(expected_principal, loaded.rules)

    def test_generated_policy_grants_l3_qa_denies_l1_l2_finance_and_blocks_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._write_fixture_inputs(Path(tmp))
            policy_doc, _audit = policy_gen.generate_production_policy(
                portal_access_path=paths["portal_access"],
                departments_path=paths["departments"],
                existing_policy_path=paths["existing_policy"],
                people_exclusion_path=paths["people_exclusion"],
                strict_departments=True,
            )
            policy = ep.EmployeePermissionPolicy.from_json(policy_doc)
            snapshot = ep.PortalAccessSnapshot(paths["portal_access"])
            exclusion = PeopleExclusion([USER_EXCLUDED_OID])

            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            directories = {
                USER_QA_L3_OID: ep.EntraDirectoryRead(
                    status="read",
                    object_id=USER_QA_L3_OID,
                    user_principal_name="qa.lead@fixture.example",
                    mail="qa.lead@fixture.example",
                    department="QA/QC",
                    job_title="Quality Assurance Manager",
                    group_ids=frozenset(),
                    source="graph:directory/test",
                    read_at=now_iso,
                ),
                USER_PROC_L2_OID: ep.EntraDirectoryRead(
                    status="read",
                    object_id=USER_PROC_L2_OID,
                    user_principal_name="buyer.staff@fixture.example",
                    mail="buyer.staff@fixture.example",
                    department="Procurement",
                    job_title="Purchasing Coordinator",
                    group_ids=frozenset(),
                    source="graph:directory/test",
                    read_at=now_iso,
                ),
                USER_LIMITED_L1_OID: ep.EntraDirectoryRead(
                    status="read",
                    object_id=USER_LIMITED_L1_OID,
                    user_principal_name="limited.l1@fixture.example",
                    mail="limited.l1@fixture.example",
                    department="Finance",
                    job_title="Temporary Clerk",
                    group_ids=frozenset(),
                    source="graph:directory/test",
                    read_at=now_iso,
                ),
                USER_ADMIN_L4_OID: ep.EntraDirectoryRead(
                    status="read",
                    object_id=USER_ADMIN_L4_OID,
                    user_principal_name="finance.admin@fixture.example",
                    mail="finance.admin@fixture.example",
                    department="Finance",
                    job_title="Finance Controller",
                    group_ids=frozenset(),
                    source="graph:directory/test",
                    read_at=now_iso,
                ),
                USER_EXCLUDED_OID: ep.EntraDirectoryRead(
                    status="read",
                    object_id=USER_EXCLUDED_OID,
                    user_principal_name="excluded.person@fixture.example",
                    mail="excluded.person@fixture.example",
                    department="QA/QC",
                    job_title="Quality Specialist",
                    group_ids=frozenset(),
                    source="graph:directory/test",
                    read_at=now_iso,
                ),
            }
            resolver = ep.EmployeePermissionResolver(
                policy,
                snapshot,
                directory=lambda p: directories[p.object_id],
                people_exclusion=exclusion,
            )

            # 1. Level 3 QA/QC staff: gets staff:quality + qc_document_reader=True, no finance!
            qa_ent = resolver.resolve(ep.EmployeePrincipal(TENANT_OID, USER_QA_L3_OID))
            self.assertIsNotNone(qa_ent.actor)
            self.assertIsNone(qa_ent.denied_reason)
            self.assertIn("staff:quality", qa_ent.actor.principals)
            self.assertTrue(qa_ent.qc_document_reader)
            self.assertEqual(qa_ent.actor.clearance, "confidential")
            self.assertNotIn("staff:finance", qa_ent.actor.principals)
            self.assertNotIn("staff:executive", qa_ent.actor.principals)
            self.assertNotIn("FINANCE", qa_ent.file_clearance)

            # 2. Level 2 Purchasing staff: gets staff:purchasing, denied restricted finance!
            proc_ent = resolver.resolve(ep.EmployeePrincipal(TENANT_OID, USER_PROC_L2_OID))
            self.assertIsNotNone(proc_ent.actor)
            self.assertIsNone(proc_ent.denied_reason)
            self.assertIn("staff:purchasing", proc_ent.actor.principals)
            self.assertEqual(proc_ent.actor.clearance, "internal")
            self.assertNotIn("staff:finance", proc_ent.actor.principals)
            self.assertNotIn("FINANCE", proc_ent.file_clearance)

            # 3. Level 1 Limited staff: denied finance and operational staff principals!
            l1_ent = resolver.resolve(ep.EmployeePrincipal(TENANT_OID, USER_LIMITED_L1_OID))
            self.assertIsNotNone(l1_ent.actor)
            self.assertIsNone(l1_ent.denied_reason)
            self.assertEqual(l1_ent.actor.clearance, "internal")
            self.assertNotIn("staff:finance", l1_ent.actor.principals)
            self.assertNotIn("staff:quality", l1_ent.actor.principals)
            self.assertNotIn("FINANCE", l1_ent.file_clearance)

            # 4. Level 4 Finance Admin: holds staff:finance + FINANCE clearance, not executive.
            fin_ent = resolver.resolve(ep.EmployeePrincipal(TENANT_OID, USER_ADMIN_L4_OID))
            self.assertIsNotNone(fin_ent.actor)
            self.assertIsNone(fin_ent.denied_reason)
            self.assertIn("staff:finance", fin_ent.actor.principals)
            self.assertIn("FINANCE", fin_ent.file_clearance)
            self.assertNotIn("staff:executive", fin_ent.actor.principals)

            # 5. Excluded person: holds what their Portal membership gives (QUALITY, L3:
            # staff:quality): the exclusion bars only tuning, eval and learning on their
            # own mail (the job-title path it once barred is
            # gone, c76b13b24b); no full-read grant and no finance.
            excl_ent = resolver.resolve(ep.EmployeePrincipal(TENANT_OID, USER_EXCLUDED_OID))
            self.assertIn("staff:quality", excl_ent.actor.principals)
            self.assertIsNone(excl_ent.full_read)
            self.assertNotIn("staff:finance", excl_ent.actor.principals)
            self.assertNotIn("FINANCE", excl_ent.file_clearance)

    def test_refuses_excluded_full_read_grantee_and_synthetic_departments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._write_fixture_inputs(Path(tmp), include_excluded_in_full_read=True)
            with self.assertRaisesRegex(policy_gen.PolicyGenerationError, "full_read_grantee_is_excluded"):
                policy_gen.generate_production_policy(
                    portal_access_path=paths["portal_access"],
                    departments_path=paths["departments"],
                    existing_policy_path=paths["existing_policy"],
                    people_exclusion_path=paths["people_exclusion"],
                )

            bad_depts = Path(tmp) / "bad_departments.json"
            bad_depts.write_text(json.dumps({"QUALITY": "owner-eval-department"}), encoding="utf-8")
            with self.assertRaisesRegex(policy_gen.PolicyGenerationError, "synthetic_or_invalid_department_id"):
                policy_gen.generate_production_policy(
                    portal_access_path=paths["portal_access"],
                    departments_path=bad_depts,
                )


def setUpModule():
    # the Portal's department catalogue (operating.portal_departments) as test data: the
    # product reads app_department from the host's source mirror
    from operating.tests import portal_departments_fixture
    portal_departments_fixture.install()


def tearDownModule():
    from operating.tests import portal_departments_fixture
    portal_departments_fixture.uninstall()


if __name__ == "__main__":
    unittest.main()
