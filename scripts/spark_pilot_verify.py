#!/usr/bin/env python3
"""Zero-LLM-cost, real-data pilot acceptance and stress verification harness.

Designed to run both in isolated unit tests (with temporary fixtures and mock
database connections) and against copied production state + standby Postgres on
Spark hosts via ``deploy/spark/spark_pilot_verify.sh``.

Executes 6 read-only pilot verification suites:
1. ``rbac_persona_isolation`` — Portal RBAC L1..L5 matrix + production policy
   generation (QA/QC L3 ``staff:quality`` + ``qc_document_reader=True`` without
   Finance/Payroll, Purchasing L3 ``staff:purchasing``, fail-closed rejection of
   synthetic ``owner-eval-department`` and excluded people).
2. ``chain_of_custody_urls`` — Samples live handles across mail (including
   ``#attachment=``), SharePoint/OneDrive, Teams (chat + channel), and
   meetings/calendar capture stores, asserting >=95% resolve to ``https://``
   URLs and zero 0-byte decoy failures.
3. ``purchasing_loop_pg`` — Runs ``load_purchasing_loop_from_pg`` inside
   ``BEGIN READ ONLY`` with ``plx.held`` against ``biz_sql``, reporting latency,
   PO volume, 6-stage distribution, exception counts, and citation coverage.
4. ``projects_roadmap_synthesis`` — Reads MC projects and Planner plans (timing),
   asserts every project row's progress is its own task count, and verifies
   personal-scope cross-reader isolation.
5. ``currency_audit_pg`` — Runs read-only currency audit across financial rows
   in ``biz.purchase_orders``, ``biz.sales_orders``, and ``biz.quotes`` (CAD vs
   USD vs missing-currency counts) plus ``operating.currency_audit`` math and
   fail-closed invariants.
6. ``templates_and_assist_cleanliness`` — Verifies ``doc-style/templates.json``
   loads cleanly with editable ``.xlsx``/``.docx`` quote templates ranked #1+,
   and verifies ``autopilot.sqlite`` has 0 open blank, automated-bot, or
   blocked-MC approval cards.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from integrations.people_exclusion import PeopleExclusion, SCHEMA as EXCLUSION_SCHEMA
from operating import currency_audit
from operating import doc_style
from operating import employee_permissions as ep
from operating import portal_rbac
from operating import project_sources, projects_roadmap
from operating import purchasing_loop
from operator_api import source_links
from scripts import generate_production_policy as policy_gen
from scripts import pilot_qa_gate

REPORT_SCHEMA = "plx-spark-pilot-verify/v1"
EXIT_STANDBY_REQUIRED = 98

# Synthetic RFC-4122 UUID fixtures for Suite 1 isolation checks (never real OIDs).
_SYNTH_TENANT_OID = "10000000-0000-4000-8000-000000000001"
_SYNTH_QA_L3_OID = "20000000-0000-4000-8000-000000000011"
_SYNTH_PROC_L3_OID = "20000000-0000-4000-8000-000000000012"
_SYNTH_VIEWER_L1_OID = "20000000-0000-4000-8000-000000000013"
_SYNTH_FIN_L4_OID = "20000000-0000-4000-8000-000000000014"
_SYNTH_OWNER_L5_OID = "20000000-0000-4000-8000-000000000015"
_SYNTH_EXCLUDED_OID = "20000000-0000-4000-8000-000000000019"

_SYNTH_DEPTS: dict[str, str] = {
    "QUALITY": "dept-real-quality-001",
    "PROC": "dept-real-proc-002",
    "OPS": "dept-real-ops-003",
    "PROD": "dept-real-prod-004",
    "WH": "dept-real-wh-005",
    "SALES": "dept-real-sales-006",
    "FIN": "dept-real-fin-007",
    "EXEC": "dept-real-exec-008",
}

# The synthetic Portal's department names (its ``app_department`` rows, with _SYNTH_DEPTS):
# the resolver names an Entra department through this catalogue, as the host does through the
# mirror's (``operating.portal_departments``); without one every department gets no code.
_SYNTH_DEPT_NAMES: dict[str, str] = {
    "QUALITY": "Quality", "PROC": "Procurement", "OPS": "Operations", "PROD": "Production",
    "WH": "Warehouse", "SALES": "Sales & Business Development", "FIN": "Finance",
    "EXEC": "Executive",
}

_EDITABLE_TEMPLATE_FORMATS = frozenset({"xlsx", "docx"})
_QUOTE_TEMPLATE_KINDS = frozenset({"quote", "customer_quote", "pricing_quote"})


@dataclass(frozen=True)
class SuiteResult:
    """Structured outcome for one pilot verification suite."""

    name: str
    status: str  # PASS | FAIL | SKIP
    elapsed_ms: float
    summary: str
    metrics: dict[str, Any] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _open_sqlite_ro(path: Path) -> Optional[sqlite3.Connection]:
    if not path.is_file():
        return None
    try:
        if path.stat().st_size == 0:
            return None
    except OSError:
        return None
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
        return conn
    except sqlite3.Error:
        return None


def _is_https_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlsplit(url.strip())
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


# ---------------------------------------------------------------------------
# Suite 1: RBAC & Multi-Persona Isolation Check
# ---------------------------------------------------------------------------

def _full_rbac_grants(**overrides: Any) -> dict[str, Any]:
    grants: dict[str, Any] = {
        "principals": [
            "employee:fixture-user",
            "staff:quality",
            "staff:purchasing",
            "staff:operations",
            "staff:finance",
            "staff:executive",
        ],
        "clearance": "restricted",
        "markings": list(portal_rbac.ALL_MARKINGS),
        "tools": sorted(portal_rbac.LEVEL_PROFILES[5].tools),
        "write_systems": sorted(portal_rbac.LEVEL_PROFILES[5].write_systems),
        "hidden_views": [],
        "people_exclusion_ok": True,
        "excluded_person": False,
        "sso_claims_valid": True,
    }
    grants.update(overrides)
    return grants


def _build_synthetic_portal_snapshot(now_iso: str) -> dict[str, Any]:
    return {
        "schema": ep.PORTAL_ACCESS_SNAPSHOT_SCHEMA,
        "source": "portal-pilot-verify-fixture",
        "read_at": now_iso,
        "users": [
            {
                "id": "usr_qa_l3",
                "email": "qa.tech@fixture.example",
                "role": "MANAGER",
                "accessLevel": "L3",
                "isActive": True,
                "entraTenantId": _SYNTH_TENANT_OID,
                "entraObjectId": _SYNTH_QA_L3_OID,
                "mrpWarehouse": False,
                "mrpProduction": False,
                "mrpRnD": False,
                "departmentIds": [_SYNTH_DEPTS["QUALITY"]],
                "departmentMemberships": [
                    {
                        "code": "QUALITY",
                        "provenance": "PORTAL",
                        "departmentActive": True,
                    }
                ],
                "accessScopes": [
                    {"scopeType": "COMPANY", "scopeKey": "CORP_MAIN", "effect": "ALLOW"},
                    {"scopeType": "DATA", "scopeKey": "operations.quality", "effect": "ALLOW"},
                ],
                "policyDenies": [],
            },
            {
                "id": "usr_proc_l3",
                "email": "buyer.lead@fixture.example",
                "role": "MANAGER",
                "accessLevel": "L3",
                "isActive": True,
                "entraTenantId": _SYNTH_TENANT_OID,
                "entraObjectId": _SYNTH_PROC_L3_OID,
                "mrpWarehouse": False,
                "mrpProduction": False,
                "mrpRnD": False,
                "departmentIds": [_SYNTH_DEPTS["PROC"]],
                "departmentMemberships": [
                    {
                        "code": "PROC",
                        "provenance": "PORTAL",
                        "departmentActive": True,
                    }
                ],
                "accessScopes": [
                    {"scopeType": "COMPANY", "scopeKey": "CORP_MAIN", "effect": "ALLOW"},
                    {"scopeType": "DATA", "scopeKey": "operations.procurement", "effect": "ALLOW"},
                ],
                "policyDenies": [],
            },
            {
                "id": "usr_viewer_l1",
                "email": "viewer.l1@fixture.example",
                "role": "STAFF",
                "accessLevel": "L1",
                "isActive": True,
                "entraTenantId": _SYNTH_TENANT_OID,
                "entraObjectId": _SYNTH_VIEWER_L1_OID,
                "mrpWarehouse": False,
                "mrpProduction": False,
                "mrpRnD": False,
                "departmentIds": [_SYNTH_DEPTS["QUALITY"], _SYNTH_DEPTS["FIN"]],
                "departmentMemberships": [
                    {
                        "code": "QUALITY",
                        "provenance": "PORTAL",
                        "departmentActive": True,
                    }
                ],
                "accessScopes": [
                    {"scopeType": "COMPANY", "scopeKey": "CORP_MAIN", "effect": "ALLOW"},
                    {"scopeType": "DATA", "scopeKey": "operations.quality", "effect": "ALLOW"},
                    {"scopeType": "DATA", "scopeKey": "operations.finance", "effect": "ALLOW"},
                ],
                "policyDenies": [],
            },
            {
                "id": "usr_fin_l4",
                "email": "fin.lead@fixture.example",
                "role": "ADMIN",
                "accessLevel": "L4",
                "isActive": True,
                "entraTenantId": _SYNTH_TENANT_OID,
                "entraObjectId": _SYNTH_FIN_L4_OID,
                "mrpWarehouse": False,
                "mrpProduction": False,
                "mrpRnD": False,
                "departmentIds": [_SYNTH_DEPTS["FIN"]],
                "departmentMemberships": [
                    {
                        "code": "FIN",
                        "provenance": "PORTAL",
                        "departmentActive": True,
                    }
                ],
                "accessScopes": [
                    {"scopeType": "COMPANY", "scopeKey": "CORP_MAIN", "effect": "ALLOW"},
                    {"scopeType": "DATA", "scopeKey": "operations.finance", "effect": "ALLOW"},
                ],
                "policyDenies": [],
            },
            {
                "id": "usr_owner_l5",
                "email": "exec.owner@fixture.example",
                "role": "SUPER_ADMIN",
                "accessLevel": "L5",
                "isActive": True,
                "entraTenantId": _SYNTH_TENANT_OID,
                "entraObjectId": _SYNTH_OWNER_L5_OID,
                "mrpWarehouse": False,
                "mrpProduction": False,
                "mrpRnD": False,
                "departmentIds": [_SYNTH_DEPTS["EXEC"], _SYNTH_DEPTS["FIN"]],
                "departmentMemberships": [
                    {
                        "code": "EXEC",
                        "provenance": "PORTAL",
                        "departmentActive": True,
                    }
                ],
                "accessScopes": [
                    {"scopeType": "COMPANY", "scopeKey": "CORP_MAIN", "effect": "ALLOW"},
                    {"scopeType": "DATA", "scopeKey": "operations.finance", "effect": "ALLOW"},
                ],
                "policyDenies": [],
            },
            {
                "id": "usr_excluded",
                "email": "excluded.user@fixture.example",
                "role": "STAFF",
                "accessLevel": "L3",
                "isActive": True,
                "entraTenantId": _SYNTH_TENANT_OID,
                "entraObjectId": _SYNTH_EXCLUDED_OID,
                "mrpWarehouse": False,
                "mrpProduction": False,
                "mrpRnD": False,
                "departmentIds": [_SYNTH_DEPTS["QUALITY"]],
                "departmentMemberships": [
                    {
                        "code": "QUALITY",
                        "provenance": "PORTAL",
                        "departmentActive": True,
                    }
                ],
                "accessScopes": [
                    {"scopeType": "COMPANY", "scopeKey": "CORP_MAIN", "effect": "ALLOW"},
                    {"scopeType": "DATA", "scopeKey": "operations.quality", "effect": "ALLOW"},
                ],
                "policyDenies": [],
            },
        ],
    }


def _inspect_live_employee_policy(state_dir: Optional[Path]) -> dict[str, Any]:
    """Non-destructive, PII-free check of live employee_policy.json if present."""
    if state_dir is None:
        return {"present": False}
    for rel in (
        "employee-permissions/employee_policy.json",
        "employee_policy.json",
        "permissions/employee_policy.json",
    ):
        cand = state_dir / rel
        if cand.is_file():
            try:
                raw_text = cand.read_text(encoding="utf-8")
                doc = json.loads(raw_text)
                principals = doc.get("principals") if isinstance(doc, Mapping) else {}
                return {
                    "present": True,
                    "path": str(cand),
                    "has_synthetic_owner_eval_department": "owner-eval-department" in raw_text,
                    "principal_count": len(principals) if isinstance(principals, Mapping) else 0,
                    "schema": doc.get("schema") if isinstance(doc, Mapping) else None,
                }
            except (OSError, ValueError):
                return {"present": True, "path": str(cand), "unreadable": True}
    return {"present": False}


def run_suite_rbac_persona_isolation(state_dir: Optional[Path] = None) -> SuiteResult:
    """Suite 1: Verify Portal RBAC L1..L5, QA/QC L3 & Purchasing L3 isolation, and fail-closed policy gen."""
    started = time.monotonic()
    failures: list[str] = []
    levels_verified: dict[str, dict[str, Any]] = {}

    # 1. Verify all 5 Portal RBAC levels (L1 Viewer -> L5 Owner)
    expected_clearances = {
        1: "internal",
        2: "internal",
        3: "confidential",
        4: "confidential",
        5: "restricted",
    }
    for lvl in range(1, 6):
        sso = {
            "oid": _SYNTH_OWNER_L5_OID,
            "tid": _SYNTH_TENANT_OID,
            "active": True,
            "verified_identity": True,
            "excluded_person": False,
            "access_level": f"L{lvl}",
        }
        dept = {1: None, 2: "PROD", 3: "QUALITY", 4: "FIN", 5: "EXEC"}[lvl]
        pol = portal_rbac.effective_policy(lvl, _full_rbac_grants(), department=dept, sso_claims=sso)
        if not pol.allowed:
            failures.append(f"L{lvl} unexpectedly denied: {pol.denied_reason}")
        if pol.clearance != expected_clearances[lvl]:
            failures.append(f"L{lvl} clearance={pol.clearance!r}, expected {expected_clearances[lvl]!r}")
        if not pol.two_step_write_required:
            failures.append(f"L{lvl} missing two_step_write_required")
        if not pol.people_exclusion_enforced:
            failures.append(f"L{lvl} missing people_exclusion_enforced")
        if lvl in (1, 2) and pol.write_systems:
            failures.append(f"L{lvl} must have empty write_systems, got {sorted(pol.write_systems)}")
        if lvl < 4 and "finance" in pol.markings:
            failures.append(f"L{lvl} must not hold finance marking")
        if lvl < 5 and "hr.payroll" not in pol.hidden_views:
            failures.append(f"L{lvl} must hide hr.payroll")
        levels_verified[f"L{lvl}"] = {
            "allowed": pol.allowed,
            "clearance": pol.clearance,
            "tool_count": len(pol.tools),
            "write_systems": sorted(pol.write_systems),
            "markings": sorted(pol.markings),
            "hr_payroll_hidden": "hr.payroll" in pol.hidden_views,
            "finance_gl_hidden": "finance.gl_raw" in pol.hidden_views,
        }

    # Verify invalid levels & L5 people-exclusion fail-closed
    invalid_levels_rejected = 0
    for bad in (0, 6, -1, None, True, "L0", "L6"):
        try:
            portal_rbac.effective_policy(bad, _full_rbac_grants())
            failures.append(f"invalid level {bad!r} was not rejected")
        except portal_rbac.PortalRbacError:
            invalid_levels_rejected += 1

    l5_excluded = portal_rbac.effective_policy(5, _full_rbac_grants(excluded_person=True))
    if l5_excluded.allowed or l5_excluded.denied_reason != "people_excluded":
        failures.append(f"L5 excluded_person did not fail closed: {l5_excluded.denied_reason}")

    l5_unavail = portal_rbac.effective_policy(5, _full_rbac_grants(people_exclusion_ok=False))
    if l5_unavail.allowed or l5_unavail.denied_reason != "people_exclusion_unavailable":
        failures.append(f"L5 unavailable exclusion did not fail closed: {l5_unavail.denied_reason}")

    # 2. Verify production policy generation + EmployeePermissionResolver personas
    persona_metrics: dict[str, Any] = {}
    synthetic_dept_rejected = False
    excluded_full_read_rejected = False

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        now_iso = _utc_now_iso()
        snap_path = root / "portal_access.json"
        snap_path.write_text(json.dumps(_build_synthetic_portal_snapshot(now_iso)), encoding="utf-8")
        depts_path = root / "departments.json"
        depts_path.write_text(json.dumps(_SYNTH_DEPTS), encoding="utf-8")
        excl_path = root / "people_exclusion.json"
        excl_path.write_text(
            json.dumps({"schema": EXCLUSION_SCHEMA, "object_ids": [_SYNTH_EXCLUDED_OID]}),
            encoding="utf-8",
        )

        policy_doc, audit = policy_gen.generate_production_policy(
            portal_access_path=snap_path,
            departments_path=depts_path,
            people_exclusion_path=excl_path,
            tenant="pilot-verify",
            company_key="CORP_MAIN",
            strict_departments=True,
        )
        policy = ep.EmployeePermissionPolicy.from_json(policy_doc)
        snapshot = ep.PortalAccessSnapshot(snap_path)
        exclusion = PeopleExclusion([_SYNTH_EXCLUDED_OID])
        from operating import portal_departments
        synth_departments = portal_departments.Catalogue.from_rows(
            [{"id": _SYNTH_DEPTS[c], "code": c, "name": n, "is_active": True}
             for c, n in _SYNTH_DEPT_NAMES.items()], source="synthetic:app_department")

        directories = {
            _SYNTH_QA_L3_OID: ep.EntraDirectoryRead(
                status="read",
                object_id=_SYNTH_QA_L3_OID,
                user_principal_name="qa.tech@fixture.example",
                mail="qa.tech@fixture.example",
                department="QA/QC",
                job_title="Quality Control Specialist",
                group_ids=frozenset(),
                source="graph:directory/verify",
                read_at=now_iso,
            ),
            _SYNTH_PROC_L3_OID: ep.EntraDirectoryRead(
                status="read",
                object_id=_SYNTH_PROC_L3_OID,
                user_principal_name="buyer.lead@fixture.example",
                mail="buyer.lead@fixture.example",
                department="Purchasing",
                job_title="Purchasing Specialist",
                group_ids=frozenset(),
                source="graph:directory/verify",
                read_at=now_iso,
            ),
            _SYNTH_VIEWER_L1_OID: ep.EntraDirectoryRead(
                status="read",
                object_id=_SYNTH_VIEWER_L1_OID,
                user_principal_name="viewer.l1@fixture.example",
                mail="viewer.l1@fixture.example",
                department="Finance",
                job_title="Viewer Clerk",
                group_ids=frozenset(),
                source="graph:directory/verify",
                read_at=now_iso,
            ),
            _SYNTH_FIN_L4_OID: ep.EntraDirectoryRead(
                status="read",
                object_id=_SYNTH_FIN_L4_OID,
                user_principal_name="fin.lead@fixture.example",
                mail="fin.lead@fixture.example",
                department="Finance",
                job_title="Finance Lead",
                group_ids=frozenset(),
                source="graph:directory/verify",
                read_at=now_iso,
            ),
            _SYNTH_OWNER_L5_OID: ep.EntraDirectoryRead(
                status="read",
                object_id=_SYNTH_OWNER_L5_OID,
                user_principal_name="exec.owner@fixture.example",
                mail="exec.owner@fixture.example",
                department="Executive",
                job_title="Executive Director",
                group_ids=frozenset(),
                source="graph:directory/verify",
                read_at=now_iso,
            ),
            _SYNTH_EXCLUDED_OID: ep.EntraDirectoryRead(
                status="read",
                object_id=_SYNTH_EXCLUDED_OID,
                user_principal_name="excluded.user@fixture.example",
                mail="excluded.user@fixture.example",
                department="QA/QC",
                job_title="Quality Specialist",
                group_ids=frozenset(),
                source="graph:directory/verify",
                read_at=now_iso,
            ),
        }
        resolver = ep.EmployeePermissionResolver(
            policy,
            snapshot,
            directory=lambda p: directories[p.object_id],
            people_exclusion=exclusion,
            departments=lambda: synth_departments,
        )

        # QA/QC L3 persona
        qa_ent = resolver.resolve(ep.EmployeePrincipal(_SYNTH_TENANT_OID, _SYNTH_QA_L3_OID))
        qa_principals = set(qa_ent.actor.principals) if qa_ent.actor else set()
        qa_eff = portal_rbac.effective_policy(
            3,
            {
                "principals": qa_principals,
                "clearance": qa_ent.actor.clearance if qa_ent.actor else "internal",
                "markings": ["quality_controlled"] if qa_ent.qc_document_reader else [],
                "tools": sorted(portal_rbac.LEVEL_PROFILES[3].tools),
                "write_systems": ["portal", "mail", "sharepoint", "planner"],
            },
            department="QA/QC",
        )
        if not qa_ent.actor or qa_ent.denied_reason is not None:
            failures.append(f"QA/QC L3 denied: {qa_ent.denied_reason}")
        if "staff:quality" not in qa_principals:
            failures.append("QA/QC L3 missing staff:quality")
        if not qa_ent.qc_document_reader:
            failures.append("QA/QC L3 qc_document_reader is not True")
        if "staff:finance" in qa_principals or "FINANCE" in qa_ent.file_clearance:
            failures.append("QA/QC L3 leaked Finance entitlement")
        if not ({"hr.payroll", "finance.gl_raw", "finance.ap_ar", "finance.margins"} <= qa_eff.hidden_views):
            failures.append("QA/QC L3 effective policy did not hide Finance/Payroll views")
        persona_metrics["qa_qc_l3"] = {
            "has_staff_quality": "staff:quality" in qa_principals,
            "qc_document_reader": bool(qa_ent.qc_document_reader),
            "clearance": qa_ent.actor.clearance if qa_ent.actor else None,
            "finance_denied": "staff:finance" not in qa_principals and "FINANCE" not in qa_ent.file_clearance,
            "payroll_hidden": "hr.payroll" in qa_eff.hidden_views,
        }

        # Purchasing L3 persona
        proc_ent = resolver.resolve(ep.EmployeePrincipal(_SYNTH_TENANT_OID, _SYNTH_PROC_L3_OID))
        proc_principals = set(proc_ent.actor.principals) if proc_ent.actor else set()
        if not proc_ent.actor or proc_ent.denied_reason is not None:
            failures.append(f"Purchasing L3 denied: {proc_ent.denied_reason}")
        if "staff:purchasing" not in proc_principals:
            failures.append("Purchasing L3 missing staff:purchasing")
        if "staff:finance" in proc_principals or "FINANCE" in proc_ent.file_clearance:
            failures.append("Purchasing L3 leaked Finance entitlement")
        persona_metrics["purchasing_l3"] = {
            "has_staff_purchasing": "staff:purchasing" in proc_principals,
            "clearance": proc_ent.actor.clearance if proc_ent.actor else None,
            "finance_denied": "staff:finance" not in proc_principals and "FINANCE" not in proc_ent.file_clearance,
        }

        # L1 Viewer persona
        l1_ent = resolver.resolve(ep.EmployeePrincipal(_SYNTH_TENANT_OID, _SYNTH_VIEWER_L1_OID))
        l1_principals = set(l1_ent.actor.principals) if l1_ent.actor else set()
        if any(p.startswith("staff:") for p in l1_principals):
            failures.append(f"L1 Viewer unexpectedly held staff principals: {sorted(l1_principals)}")
        persona_metrics["viewer_l1"] = {
            "staff_principals": sorted(p for p in l1_principals if p.startswith("staff:")),
            "clearance": l1_ent.actor.clearance if l1_ent.actor else None,
        }

        # L4 Finance Lead persona
        fin_ent = resolver.resolve(ep.EmployeePrincipal(_SYNTH_TENANT_OID, _SYNTH_FIN_L4_OID))
        fin_principals = set(fin_ent.actor.principals) if fin_ent.actor else set()
        if "staff:finance" not in fin_principals or "staff:executive" in fin_principals:
            failures.append(f"L4 Finance principal mismatch: {sorted(fin_principals)}")
        persona_metrics["finance_l4"] = {
            "has_staff_finance": "staff:finance" in fin_principals,
            "has_staff_executive": "staff:executive" in fin_principals,
        }

        # L5 Owner persona
        own_ent = resolver.resolve(ep.EmployeePrincipal(_SYNTH_TENANT_OID, _SYNTH_OWNER_L5_OID))
        own_principals = set(own_ent.actor.principals) if own_ent.actor else set()
        if "staff:executive" not in own_principals:
            failures.append("L5 Owner missing staff:executive")
        persona_metrics["owner_l5"] = {
            "has_staff_executive": "staff:executive" in own_principals,
            "clearance": own_ent.actor.clearance if own_ent.actor else None,
        }

        # Excluded person: holds what their Portal membership gives (QUALITY: staff:quality);
        # the people exclusion bars only tuning, eval and learning on their own mail (owner
        # decisions 2026-11-21/23); never finance, never a full-read grant
        excl_ent = resolver.resolve(ep.EmployeePrincipal(_SYNTH_TENANT_OID, _SYNTH_EXCLUDED_OID))
        excl_principals = set(excl_ent.actor.principals) if excl_ent.actor else set()
        if "staff:finance" in excl_principals or "FINANCE" in excl_ent.file_clearance \
                or excl_ent.full_read is not None:
            failures.append(f"Excluded person over-granted: {sorted(excl_principals)}")
        persona_metrics["excluded_person"] = {
            "has_staff_quality": "staff:quality" in excl_principals,
            "finance_denied": "staff:finance" not in excl_principals,
        }

        # Synthetic owner-eval-department MUST be rejected fail-closed
        bad_depts = root / "bad_departments.json"
        bad_depts.write_text(json.dumps({"QUALITY": "owner-eval-department"}), encoding="utf-8")
        try:
            policy_gen.generate_production_policy(
                portal_access_path=snap_path,
                departments_path=bad_depts,
            )
            failures.append("Synthetic owner-eval-department was NOT rejected fail-closed")
        except policy_gen.PolicyGenerationError as exc:
            if "synthetic_or_invalid_department_id" in str(exc):
                synthetic_dept_rejected = True
            else:
                failures.append(f"Unexpected error for synthetic dept: {exc}")

        # Excluded person in existing full_read MUST be rejected fail-closed
        bad_existing = dict(policy_doc)
        bad_existing["full_read"] = [
            {
                "object_id": _SYNTH_EXCLUDED_OID,
                "granted_by": "fixture-owner",
                "granted_at": "2026-11-01",
                "reason": "Fixture excluded full_read check",
                "scopes": ["finance", "mail", "sharepoint", "teams"],
                "mail_scope": "all",
                "owner": True,
            }
        ]
        bad_existing_path = root / "bad_existing.json"
        bad_existing_path.write_text(json.dumps(bad_existing), encoding="utf-8")
        try:
            policy_gen.generate_production_policy(
                portal_access_path=snap_path,
                departments_path=depts_path,
                existing_policy_path=bad_existing_path,
                people_exclusion_path=excl_path,
            )
            failures.append("Excluded full_read grantee was NOT rejected fail-closed")
        except policy_gen.PolicyGenerationError as exc:
            if "full_read_grantee_is_excluded" in str(exc):
                excluded_full_read_rejected = True
            else:
                failures.append(f"Unexpected error for excluded full_read: {exc}")

        mapped_count = len(audit.get("mapped_principals") or {})

    live_policy_info = _inspect_live_employee_policy(state_dir)
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    status = "PASS" if not failures else "FAIL"
    summary = (
        f"L1-L5 matrix verified ({len(levels_verified)} levels, {mapped_count} mapped principals); "
        f"QA/QC L3 staff:quality+qc_reader OK (Finance/Payroll denied); Purchasing L3 OK; "
        f"owner-eval-department rejected fail-closed={synthetic_dept_rejected}"
        if status == "PASS"
        else f"{len(failures)} RBAC/policy failure(s): {failures[0]}"
    )
    return SuiteResult(
        name="rbac_persona_isolation",
        status=status,
        elapsed_ms=elapsed_ms,
        summary=summary,
        metrics={
            "levels": levels_verified,
            "invalid_levels_rejected": invalid_levels_rejected,
            "personas": persona_metrics,
            "synthetic_owner_eval_department_rejected": synthetic_dept_rejected,
            "excluded_full_read_rejected": excluded_full_read_rejected,
            "mapped_principal_count": mapped_count,
            "live_employee_policy": live_policy_info,
        },
        failures=failures,
    )


# ---------------------------------------------------------------------------
# Suite 2: Chain of Custody Real-Handle URL Check
# ---------------------------------------------------------------------------

def _sample_handles_from_capture_stores(
    state_dir: Path,
    *,
    sample_size: int = 25,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Sample up to ``sample_size`` live handles across mail, sharepoint, teams, and meetings."""
    # Balanced target quotas across the 7 handle categories (sum = 25 by default)
    quotas = {
        "mail_message": max(1, round(sample_size * 0.20)),
        "mail_attachment": max(1, round(sample_size * 0.16)),
        "sharepoint": max(1, round(sample_size * 0.16)),
        "onedrive": max(1, round(sample_size * 0.12)),
        "teams_chat": max(1, round(sample_size * 0.12)),
        "teams_channel": max(1, round(sample_size * 0.12)),
        "calendar_event": max(1, round(sample_size * 0.12)),
    }

    samples: list[dict[str, str]] = []
    seen_handles: set[str] = set()
    store_meta: dict[str, Any] = {
        "zero_byte_decoys_detected": [],
        "category_sampled": {k: 0 for k in quotas},
    }

    def _add(category: str, handle: str) -> None:
        h = (handle or "").strip()
        if not h or h in seen_handles or len(samples) >= sample_size:
            return
        seen_handles.add(h)
        samples.append({"category": category, "handle": h})
        store_meta["category_sampled"][category] += 1

    # Detect any 0-byte decoy capture files across all 4 capture directories
    for subdir in ("mail-capture", "sharepoint-capture", "teams-capture", "meetings-capture"):
        folder = state_dir / subdir
        for fname in ("capture.db", "capture.sqlite"):
            fpath = folder / fname
            if fpath.is_file():
                try:
                    if fpath.stat().st_size == 0:
                        store_meta["zero_byte_decoys_detected"].append(f"{subdir}/{fname}")
                except OSError:
                    pass

    # 1. Mail messages + attachments (#attachment=)
    mail_conn = _open_sqlite_ro(state_dir / "mail-capture" / "capture.db") or _open_sqlite_ro(
        state_dir / "mail-capture" / "capture.sqlite"
    )
    if mail_conn is not None:
        try:
            rows = mail_conn.execute(
                "SELECT l1_handle FROM messages "
                "WHERE superseded_at IS NULL AND l1_handle LIKE 'graph-mail://%' "
                "ORDER BY version_id DESC LIMIT ?",
                (quotas["mail_message"] * 3,),
            ).fetchall()
            count = 0
            for (h,) in rows:
                if count >= quotas["mail_message"]:
                    break
                _add("mail_message", h)
                count += 1
        except sqlite3.Error:
            pass
        try:
            att_rows = mail_conn.execute(
                "SELECT l1_handle FROM attachments "
                "WHERE l1_handle LIKE 'graph-mail://%#attachment=%' "
                "ORDER BY rowid DESC LIMIT ?",
                (quotas["mail_attachment"] * 3,),
            ).fetchall()
            count = 0
            for (h,) in att_rows:
                if count >= quotas["mail_attachment"]:
                    break
                _add("mail_attachment", h)
                count += 1
        except sqlite3.Error:
            pass
        finally:
            mail_conn.close()

    # 2. SharePoint + OneDrive
    sp_conn = _open_sqlite_ro(state_dir / "sharepoint-capture" / "capture.db") or _open_sqlite_ro(
        state_dir / "sharepoint-capture" / "capture.sqlite"
    )
    if sp_conn is not None:
        try:
            # Sample recent items, splitting into SharePoint vs OneDrive (-my.sharepoint.com)
            rows = sp_conn.execute(
                "SELECT l1_handle, COALESCE("
                "json_extract(record, '$.original_url'), "
                "json_extract(record, '$.webUrl'), "
                "json_extract(record, '$.web_url'), '') AS url "
                "FROM items "
                "WHERE superseded_at IS NULL AND l1_handle LIKE 'sharepoint://%' "
                "ORDER BY version_id DESC LIMIT ?",
                (max(60, sample_size * 8),),
            ).fetchall()
            sp_count = 0
            od_count = 0
            for h, url in rows:
                if "-my.sharepoint.com" in str(url or "").lower():
                    if od_count < quotas["onedrive"]:
                        _add("onedrive", h)
                        od_count += 1
                else:
                    if sp_count < quotas["sharepoint"]:
                        _add("sharepoint", h)
                        sp_count += 1
                if sp_count >= quotas["sharepoint"] and od_count >= quotas["onedrive"]:
                    break
        except sqlite3.Error:
            pass
        finally:
            sp_conn.close()

    # 3. Teams chat + channel
    teams_conn = _open_sqlite_ro(state_dir / "teams-capture" / "capture.db") or _open_sqlite_ro(
        state_dir / "teams-capture" / "capture.sqlite"
    )
    if teams_conn is not None:
        try:
            for kind, scheme, cat in (
                ("teams_chat", "teams-chat://", "teams_chat"),
                ("teams_channel", "teams-channel://", "teams_channel"),
            ):
                rows = teams_conn.execute(
                    "SELECT path FROM versions "
                    "WHERE kind = ? AND superseded_at IS NULL AND path IS NOT NULL AND path <> '' "
                    "ORDER BY capture_id DESC LIMIT ?",
                    (kind, quotas[cat] * 3),
                ).fetchall()
                count = 0
                for (path_val,) in rows:
                    if count >= quotas[cat]:
                        break
                    _add(cat, f"{scheme}{path_val}")
                    count += 1
        except sqlite3.Error:
            pass
        finally:
            teams_conn.close()

    # 4. Meetings / Calendar events
    cal_conn = _open_sqlite_ro(state_dir / "meetings-capture" / "capture.db") or _open_sqlite_ro(
        state_dir / "meetings-capture" / "capture.sqlite"
    )
    if cal_conn is not None:
        try:
            rows = cal_conn.execute(
                "SELECT path FROM versions "
                "WHERE kind = 'calendar_event' AND superseded_at IS NULL "
                "AND path IS NOT NULL AND path <> '' "
                "ORDER BY capture_id DESC LIMIT ?",
                (quotas["calendar_event"] * 3,),
            ).fetchall()
            count = 0
            for (path_val,) in rows:
                if count >= quotas["calendar_event"]:
                    break
                _add("calendar_event", f"calendar-event://{path_val}")
                count += 1
        except sqlite3.Error:
            pass
        finally:
            cal_conn.close()

    return samples[:sample_size], store_meta


def _verify_zero_byte_decoy_immunity() -> bool:
    """Confirm source_links skips 0-byte decoy capture.db/capture.sqlite files cleanly."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        mail_dir = root / "mail-capture"
        mail_dir.mkdir(parents=True)
        # 0-byte capture.db decoy alongside real capture.sqlite
        (mail_dir / "capture.db").write_bytes(b"")
        handle = "graph-mail://00000000-0000-0000-0000-000000000099/DECOY_CHECK_MSG@v1"
        with sqlite3.connect(mail_dir / "capture.sqlite") as conn:
            conn.execute(
                "CREATE TABLE messages (version_id INTEGER PRIMARY KEY, l1_handle TEXT, "
                "mailbox_id TEXT, message_id TEXT, record TEXT, superseded_at TEXT)"
            )
            conn.execute(
                "INSERT INTO messages VALUES (1, ?, ?, ?, ?, NULL)",
                (
                    handle,
                    "00000000-0000-0000-0000-000000000099",
                    "DECOY_CHECK_MSG",
                    json.dumps({"web_link": "https://outlook.office365.com/owa/?ItemID=DECOY_CHECK"}),
                ),
            )
        got = source_links.resolve_external_links_batch([{"handle": handle}], state_dir=root)
        url, label = got.get(handle, (None, None))
        return _is_https_url(url) and label == "Open in Outlook"


def run_suite_chain_of_custody_urls(
    state_dir: Path,
    *,
    sample_size: int = 25,
    min_resolve_rate: float = 0.95,
) -> SuiteResult:
    """Suite 2: Sample real live handles across capture stores and verify >=95% https:// resolution."""
    started = time.monotonic()
    failures: list[str] = []

    samples, store_meta = _sample_handles_from_capture_stores(state_dir, sample_size=sample_size)
    decoy_check_ok = _verify_zero_byte_decoy_immunity()
    if not decoy_check_ok:
        failures.append("0-byte decoy immunity check failed")

    if not samples:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        return SuiteResult(
            name="chain_of_custody_urls",
            status="FAIL",
            elapsed_ms=elapsed_ms,
            summary="0 live handles sampled from capture stores",
            metrics={
                "sampled": 0,
                "resolved": 0,
                "resolve_rate_pct": 0.0,
                "decoy_immunity_ok": decoy_check_ok,
                **store_meta,
            },
            failures=[*failures, "no_live_handles_found"],
        )

    batch_input = [{"handle": s["handle"]} for s in samples]
    resolved_map = source_links.resolve_external_links_batch(batch_input, state_dir=state_dir)

    by_category: dict[str, dict[str, int]] = {}
    resolved_https = 0
    non_https_count = 0
    unresolved_categories: dict[str, int] = {}

    for s in samples:
        cat = s["category"]
        h = s["handle"]
        bucket = by_category.setdefault(cat, {"sampled": 0, "resolved": 0})
        bucket["sampled"] += 1
        hit = resolved_map.get(h)
        if hit is not None:
            url, label = hit
            if _is_https_url(url) and isinstance(label, str) and label.strip():
                resolved_https += 1
                bucket["resolved"] += 1
            else:
                non_https_count += 1
        else:
            unresolved_categories[cat] = unresolved_categories.get(cat, 0) + 1

    total = len(samples)
    rate = resolved_https / total if total else 0.0
    if non_https_count > 0:
        failures.append(f"{non_https_count} resolved link(s) were not valid https:// URLs")
    if rate < min_resolve_rate:
        failures.append(
            f"URL resolution rate {rate * 100:.1f}% ({resolved_https}/{total}) "
            f"below threshold {min_resolve_rate * 100:.0f}%"
        )

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    status = "PASS" if not failures else "FAIL"
    summary = (
        f"{resolved_https}/{total} ({rate * 100:.1f}%) real handles resolved to https:// "
        f"across {len(by_category)} categories; 0-byte decoy failures=0"
        if status == "PASS"
        else f"Chain of custody URL check failed: {'; '.join(failures)}"
    )
    return SuiteResult(
        name="chain_of_custody_urls",
        status=status,
        elapsed_ms=elapsed_ms,
        summary=summary,
        metrics={
            "sampled": total,
            "resolved_https": resolved_https,
            "non_https_count": non_https_count,
            "resolve_rate_pct": round(rate * 100.0, 2),
            "threshold_pct": round(min_resolve_rate * 100.0, 2),
            "by_category": by_category,
            "unresolved_by_category": unresolved_categories,
            "decoy_immunity_ok": decoy_check_ok,
            "zero_byte_decoys_detected": store_meta["zero_byte_decoys_detected"],
        },
        failures=failures,
    )


# ---------------------------------------------------------------------------
# Postgres Read-Only Scope Helper (for Suites 3, 4, 5)
# ---------------------------------------------------------------------------

def _open_pg_readonly_connection(pg_dsn: str) -> Any:
    import psycopg

    conn = psycopg.connect(pg_dsn, connect_timeout=10)
    conn.autocommit = False
    return conn


def _configure_biz_sql_readonly_scope(
    pg: Any,
    *,
    statement_timeout_ms: int = 60_000,
    lock_timeout_ms: int = 5_000,
) -> dict[str, Any]:
    """Inside an open ``BEGIN READ ONLY`` transaction, populate ``plx.held``,
    column range settings, and comms reader settings, then switch to
    ``plx_sql_reader`` so all subsequent reads traverse ``biz_sql`` guarded views."""
    from operating.pg import door as pg_door

    # Verify standby status when available (informational)
    pg_is_standby: Optional[bool] = None
    try:
        row = pg.execute("SELECT pg_is_in_recovery()").fetchone()
        pg_is_standby = bool(row[0]) if row is not None else None
    except Exception:
        pg_is_standby = None

    classes: list[int] = []
    dclasses: list[int] = []
    for cid, dms in pg.execute(
        "SELECT id, doc_marks FROM biz.access_classes WHERE NOT blocked ORDER BY 1"
    ).fetchall():
        if dms and pg_door.UNREADABLE in dms:
            dclasses.append(int(cid))
        else:
            classes.append(int(cid))

    col_ids: list[int] = []
    masked_cols: set[str] = set()
    for cid, marks, needs in pg.execute(
        "SELECT id, marks, needs FROM biz.col_classes"
    ).fetchall():
        col_ids.append(int(cid))
        m_dict = marks if isinstance(marks, dict) else json.loads(marks or "{}")
        n_dict = needs if isinstance(needs, dict) else json.loads(needs or "{}")
        masked_cols.update(m_dict.keys())
        masked_cols.update(n_dict.keys())

    aud_keys: list[str] = []
    marks_list: list[str] = []
    try:
        aud_keys = [
            str(r[0])
            for r in pg.execute(
                "SELECT DISTINCT audience_key FROM biz.comms_units WHERE audience_key IS NOT NULL"
            ).fetchall()
        ]
        marks_list = [
            str(r[0])
            for r in pg.execute(
                "SELECT DISTINCT m FROM biz.comms_units, unnest(marks) AS m WHERE m IS NOT NULL"
            ).fetchall()
        ]
    except Exception:
        aud_keys = []
        marks_list = []

    exclusion_tag = ""
    try:
        ex_row = pg.execute(
            "SELECT exclusion FROM ontology.people_excluded_state LIMIT 1"
        ).fetchone()
        if ex_row and ex_row[0]:
            exclusion_tag = str(ex_row[0])
    except Exception:
        exclusion_tag = ""

    def _arr(xs: Sequence[int]) -> str:
        return "{" + ",".join(str(x) for x in xs) + "}"

    settings: dict[str, str] = {
        "plx.classes": _arr(classes),
        "plx.dclasses": _arr(dclasses),
        pg_door.HELD: pg_door.ranges(classes),
        pg_door.DHELD: pg_door.ranges(dclasses),
        "plx.d_hidden": "{}",
        "plx.reader_audience": json.dumps(sorted(set(aud_keys))),
        "plx.reader_marks": json.dumps(sorted(set(marks_list))),
        "plx.reader_hidden": "[]",
        "plx.reader_people": exclusion_tag,
        "search_path": "biz_sql, plx_ops, pg_catalog",
        "statement_timeout": str(int(statement_timeout_ms)),
        "lock_timeout": str(int(lock_timeout_ms)),
    }
    all_col_arr = _arr(sorted(set(col_ids)))
    all_col_range = pg_door.ranges(col_ids)
    for col in sorted(masked_cols):
        settings[pg_door.setting_for(col)] = all_col_arr
        settings[pg_door.range_setting_for(col)] = all_col_range

    try:
        from operating.crypto import comms

        if comms.keys_needed():
            settings.update(comms.attach_door(pg, tuple(sorted(set(aud_keys)))))
    except Exception:
        pass

    # Switch to plx_sql_reader when the role exists
    has_sql_role = False
    try:
        role_row = pg.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = 'plx_sql_reader'"
        ).fetchone()
        has_sql_role = role_row is not None
    except Exception:
        has_sql_role = False
    if has_sql_role:
        settings["role"] = "plx_sql_reader"

    pairs: list[str] = []
    for k, v in settings.items():
        pairs.extend([k, v])
    pg.execute(
        "SELECT " + ", ".join("set_config(%s, %s, true)" for _ in settings),
        pairs,
    )
    return {
        "pg_is_standby": pg_is_standby,
        "access_classes_held": len(classes),
        "doc_classes_held": len(dclasses),
        "comms_audiences": len(aud_keys),
        "switched_to_sql_reader": has_sql_role,
    }


# ---------------------------------------------------------------------------
# Suite 3: Ross 6-Stage PO Pipeline Real-PG Stress & Timing Check
# ---------------------------------------------------------------------------

def run_suite_purchasing_loop_pg(
    *,
    pg_dsn: Optional[str] = None,
    pg_conn_factory: Optional[Callable[[], Any]] = None,
    configure_scope: bool = True,
    limit: int = 200,
    include_closed_recent_days: int = 30,
    as_of: Optional[date] = None,
) -> SuiteResult:
    """Suite 3: Run load_purchasing_loop_from_pg inside BEGIN READ ONLY with plx.held on biz_sql."""
    started = time.monotonic()
    failures: list[str] = []

    if pg_conn_factory is None and not pg_dsn:
        return SuiteResult(
            name="purchasing_loop_pg",
            status="SKIP",
            elapsed_ms=0.0,
            summary="Skipped (no --pg-dsn provided)",
        )

    conn = pg_conn_factory() if pg_conn_factory is not None else _open_pg_readonly_connection(pg_dsn or "")
    scope_meta: dict[str, Any] = {}
    query_ms = 0.0
    try:
        conn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        if configure_scope:
            scope_meta = _configure_biz_sql_readonly_scope(conn)
        q_start = time.monotonic()
        report = purchasing_loop.load_purchasing_loop_from_pg(
            conn,
            guarded_schema="biz_sql",
            as_of=as_of,
            include_closed_recent_days=include_closed_recent_days,
            limit=limit,
        )
        query_ms = round((time.monotonic() - q_start) * 1000.0, 2)
        conn.execute("ROLLBACK")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        return SuiteResult(
            name="purchasing_loop_pg",
            status="FAIL",
            elapsed_ms=elapsed_ms,
            summary=f"load_purchasing_loop_from_pg failed: {type(exc).__name__}: {exc}",
            metrics={"scope": scope_meta},
            failures=[f"{type(exc).__name__}: {exc}"],
        )
    finally:
        try:
            conn.close()
        except Exception:
            pass

    evaluated = len(report.items)
    items_with_citations = sum(1 for item in report.items if len(item.citations) > 0)
    citation_coverage_pct = round((items_with_citations / evaluated) * 100.0, 2) if evaluated else 0.0
    total_exceptions = len(report.exceptions)
    exceptions_with_citations = sum(1 for exc in report.exceptions if len(exc.citations) > 0)
    exceptions_with_confirm_draft = sum(
        1 for exc in report.exceptions if exc.draft.requires_confirmation
    )

    if report.total == 0:
        failures.append("total POs evaluated is 0 (expected >0 active/recent POs)")
    if evaluated > 0 and items_with_citations < evaluated:
        failures.append(f"PO citation coverage incomplete: {items_with_citations}/{evaluated}")
    if total_exceptions > 0 and exceptions_with_citations < total_exceptions:
        failures.append(f"Exception citation coverage incomplete: {exceptions_with_citations}/{total_exceptions}")
    if total_exceptions > 0 and exceptions_with_confirm_draft < total_exceptions:
        failures.append("Not all purchasing exception drafts enforce requires_confirmation=True")

    # Verify fail-closed rejection of unguarded schema
    unguarded_rejected = False
    try:
        purchasing_loop.validate_guarded_schema("biz")
        failures.append("Unguarded schema 'biz' was not rejected")
    except ValueError:
        unguarded_rejected = True

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    status = "PASS" if not failures else "FAIL"
    summary = (
        f"Evaluated {evaluated}/{report.total} POs in {query_ms:.1f}ms (biz_sql READ ONLY); "
        f"exceptions={total_exceptions}, citation_coverage={citation_coverage_pct:.1f}%"
        if status == "PASS"
        else f"Purchasing loop PG check failed: {'; '.join(failures)}"
    )
    return SuiteResult(
        name="purchasing_loop_pg",
        status=status,
        elapsed_ms=elapsed_ms,
        summary=summary,
        metrics={
            "query_ms": query_ms,
            "total_pos_matching": report.total,
            "evaluated_pos": evaluated,
            "has_more": report.has_more,
            "as_of": report.as_of.isoformat(),
            "stage_counts": dict(report.stage_counts),
            "exception_counts": dict(report.exception_counts),
            "total_exceptions": total_exceptions,
            "citation_coverage_pct": citation_coverage_pct,
            "exceptions_with_citations": exceptions_with_citations,
            "exceptions_requiring_confirmation": exceptions_with_confirm_draft,
            "unguarded_schema_rejected": unguarded_rejected,
            "scope": scope_meta,
        },
        failures=failures,
    )


# ---------------------------------------------------------------------------
# Suite 4: Projects read from Mission Control and Planner
# ---------------------------------------------------------------------------

def _check_project_items(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """Every row is an MC project or a Planner plan whose progress is its own task count."""
    bad: list[str] = []
    for it in items:
        if not str(it.get("id") or "").startswith(("mc:", "planner:")):
            bad.append(f"row {it.get('id')!r} is not an MC project or Planner plan")
        m = it.get("measure") or {}
        total, done = int(m.get("total") or 0), int(m.get("done") or 0)
        want = round(100 * done / total) if total else None
        if it.get("progress_pct") != want or done > total:
            bad.append(f"{it.get('id')}: progress {it.get('progress_pct')} is not {done}/{total}")
    return bad


def run_suite_projects_roadmap_synthesis(
    *,
    pg_dsn: Optional[str] = None,
    pg_conn_factory: Optional[Callable[[], Any]] = None,
    configure_scope: bool = True,
) -> SuiteResult:
    """Suite 4: projects from MC and Planner rows (live timing, progress = task counts) and
    personal-item isolation between two readers."""
    started = time.monotonic()
    failures: list[str] = []
    live_ms: Optional[float] = None
    live_count = 0
    parts: list[dict[str, Any]] = []
    if pg_conn_factory is not None or pg_dsn:
        conn = pg_conn_factory() if pg_conn_factory is not None else _open_pg_readonly_connection(pg_dsn or "")
        rows = project_sources.SourceRows()
        try:
            conn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if configure_scope:
                _configure_biz_sql_readonly_scope(conn, statement_timeout_ms=15_000)
            q_start = time.monotonic()
            by_type = {"MCProject": rows.mc_projects, "MCBucket": rows.mc_buckets, "MCTask": rows.mc_tasks,
                       "MCApproval": rows.mc_gates, "PlannerTask": rows.planner_tasks}
            for typ, handle, label, changed_at, fields in conn.execute(
                    project_sources.SQL_RECORDS.replace("FROM records", "FROM biz_sql.records"),
                    {"types": project_sources.TYPES}).fetchall():
                by_type[typ].append({"handle": handle, "label": label, "changed_at": changed_at,
                                     "fields": fields if isinstance(fields, Mapping) else {}})
            rows.staff = [{"name": n, "email": e, "person_id": p} for n, e, p in conn.execute(
                project_sources.SQL_STAFF.replace("FROM staff", "FROM biz_sql.staff")).fetchall()]
            live_ms = round((time.monotonic() - q_start) * 1000.0, 2)
            conn.execute("ROLLBACK")
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            failures.append(f"Live MC/Planner read failed: {type(exc).__name__}: {exc}")
        finally:
            try:
                conn.close()
            except Exception:
                pass
        items, got_parts, _ = project_sources.build_items(rows)
        parts = [p.as_dict() for p in got_parts]
        live_count = len(items)
        failures.extend(_check_project_items(items))

    personal_isolation_ok = False
    with tempfile.TemporaryDirectory() as tmp:
        store = projects_roadmap.ProjectsRoadmapStore(
            Path(tmp) / "roadmap.sqlite",
            source_reader=lambda _b, _r: (project_sources.SourceRows(), None),
        )
        try:
            reader_a = SimpleNamespace(key="reader-alpha", display_name="Reader Alpha", email="alpha@fixture.example")
            reader_b = SimpleNamespace(key="reader-beta", display_name="Reader Beta", email="beta@fixture.example")
            personal_item = store.create_project(None, reader_a, {"title": "Private review checklist", "scope": "personal"})
            company_item = store.create_project(None, reader_a, {"title": "Shared line qualification", "scope": "company"})
            ids_a = {i["id"] for i in store.list_projects(None, reader_a)["items"]}
            ids_b = {i["id"] for i in store.list_projects(None, reader_b)["items"]}
            a_sees_both = personal_item["id"] in ids_a and company_item["id"] in ids_a
            b_blocked_personal = personal_item["id"] not in ids_b and company_item["id"] in ids_b
            if not a_sees_both:
                failures.append("Reader A did not see own personal + company projects")
            if not b_blocked_personal:
                failures.append("Reader B saw Reader A's personal project (cross-reader leak!)")
            personal_isolation_ok = a_sees_both and b_blocked_personal
        finally:
            store.close()

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    status = "PASS" if not failures else "FAIL"
    timing = f"{live_ms:.1f}ms ({live_count} projects)" if live_ms is not None else "unit-only"
    summary = (f"MC/Planner read {timing}; every progress is its task count; personal-scope isolation OK"
               if status == "PASS" else f"Projects check failed: {'; '.join(failures)}")
    return SuiteResult(
        name="projects_roadmap_synthesis",
        status=status,
        elapsed_ms=elapsed_ms,
        summary=summary,
        metrics={"live_read_ms": live_ms, "live_projects": live_count, "parts": parts,
                 "personal_scope_isolation_ok": personal_isolation_ok},
        failures=failures,
    )


# ---------------------------------------------------------------------------
# Suite 5: Dual-Currency & Financial Audit
# ---------------------------------------------------------------------------

def run_suite_currency_audit_pg(
    *,
    pg_dsn: Optional[str] = None,
    pg_conn_factory: Optional[Callable[[], Any]] = None,
) -> SuiteResult:
    """Suite 5: Audit CAD vs USD vs missing-currency across biz.purchase_orders, biz.sales_orders, biz.quotes."""
    started = time.monotonic()
    failures: list[str] = []

    # 1. Verify operating.currency_audit exact Decimal & fail-closed math invariants
    cad_cost = currency_audit.DualAmount.from_input(
        Decimal("14.3250"),
        "CAD",
        erp_system="bc",
        fx_rate=Decimal("1.4325"),
        fx_source="Bank of Canada",
        fx_date="2026-12-01",
    )
    if cad_cost.usd != Decimal("10.00") or not cad_cost.fx_attributed:
        failures.append(f"DualAmount CAD->USD mismatch: usd={cad_cost.usd}, attributed={cad_cost.fx_attributed}")

    margin_ok = currency_audit.audit_quote_margin(
        unit_cost=Decimal("14.3250"),
        unit_cost_currency="CAD",
        unit_cost_erp="bc",
        proposed_price=Decimal("20.00"),
        proposed_price_currency="USD",
        proposed_price_erp="bc",
        fx_rate=Decimal("1.4325"),
        fx_source="Bank of Canada",
        fx_date="2026-12-01",
        units_per_case=12,
        cases_per_pallet=40,
    )
    if margin_ok.refused or margin_ok.gross_margin_pct != Decimal("50.00"):
        failures.append(f"audit_quote_margin expected 50.00%, got {margin_ok.gross_margin_pct} (refused={margin_ok.refused})")

    margin_refused = currency_audit.audit_quote_margin(
        unit_cost=Decimal("14.3250"),
        unit_cost_currency="CAD",
        proposed_price=Decimal("20.00"),
        proposed_price_currency="USD",
        fx_rate=None,
    )
    if not margin_refused.refused or "missing_fx_rate" not in margin_refused.flags:
        failures.append("Cross-currency margin audit without FX rate did not refuse fail-closed")

    # 2. Read-only live PG financial currency distribution audit
    tables_audit: dict[str, dict[str, int]] = {}
    pg_is_standby: Optional[bool] = None
    query_ms: Optional[float] = None

    if pg_conn_factory is not None or pg_dsn:
        conn = pg_conn_factory() if pg_conn_factory is not None else _open_pg_readonly_connection(pg_dsn or "")
        specs = (
            ("biz.purchase_orders", "total", "total_currency"),
            ("biz.sales_orders", "value", "value_currency"),
            ("biz.quotes", "total", "total_currency"),
        )
        try:
            conn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            try:
                rec_row = conn.execute("SELECT pg_is_in_recovery()").fetchone()
                pg_is_standby = bool(rec_row[0]) if rec_row is not None else None
            except Exception:
                pg_is_standby = None

            q_start = time.monotonic()
            for table_name, amt_col, cur_col in specs:
                row = conn.execute(
                    f"SELECT "
                    f"COUNT(*) AS total_rows, "
                    f"COUNT(*) FILTER (WHERE {amt_col} IS NOT NULL) AS rows_with_amount, "
                    f"COUNT(*) FILTER (WHERE UPPER(TRIM(COALESCE({cur_col}, ''))) = 'CAD') AS cad_count, "
                    f"COUNT(*) FILTER (WHERE UPPER(TRIM(COALESCE({cur_col}, ''))) = 'USD') AS usd_count, "
                    f"COUNT(*) FILTER (WHERE NULLIF(TRIM(COALESCE({cur_col}, '')), '') IS NOT NULL "
                    f"  AND UPPER(TRIM({cur_col})) NOT IN ('CAD', 'USD')) AS other_currency_count, "
                    f"COUNT(*) FILTER (WHERE {amt_col} IS NOT NULL "
                    f"  AND NULLIF(TRIM(COALESCE({cur_col}, '')), '') IS NULL) AS amount_missing_currency_count, "
                    f"COUNT(*) FILTER (WHERE NULLIF(TRIM(COALESCE({cur_col}, '')), '') IS NULL) "
                    f"  AS missing_currency_count "
                    f"FROM {table_name}"
                ).fetchone()
                rec = {
                    "total_rows": int(row[0]),
                    "rows_with_amount": int(row[1]),
                    "cad_count": int(row[2]),
                    "usd_count": int(row[3]),
                    "other_currency_count": int(row[4]),
                    "amount_missing_currency_count": int(row[5]),
                    "missing_currency_count": int(row[6]),
                }
                tables_audit[table_name] = rec
                if rec["amount_missing_currency_count"] > 0:
                    failures.append(
                        f"{table_name} has {rec['amount_missing_currency_count']} priced row(s) with missing currency"
                    )
            query_ms = round((time.monotonic() - q_start) * 1000.0, 2)
            conn.execute("ROLLBACK")
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            failures.append(f"Live PG currency audit failed: {type(exc).__name__}: {exc}")
        finally:
            try:
                conn.close()
            except Exception:
                pass

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    status = "PASS" if not failures else "FAIL"
    if tables_audit:
        parts = [
            f"{tbl.split('.')[-1]}: CAD={d['cad_count']} USD={d['usd_count']} "
            f"priced_no_cur={d['amount_missing_currency_count']} null_cur={d['missing_currency_count']}"
            for tbl, d in tables_audit.items()
        ]
        summary = f"Currency audit OK ({query_ms:.1f}ms) | " + "; ".join(parts)
    else:
        summary = "currency_audit math & fail-closed FX checks OK (no PG DSN)"
    if status == "FAIL":
        summary = f"Currency audit failed: {'; '.join(failures)}"

    return SuiteResult(
        name="currency_audit_pg",
        status=status,
        elapsed_ms=elapsed_ms,
        summary=summary,
        metrics={
            "pg_is_standby": pg_is_standby,
            "query_ms": query_ms,
            "tables": tables_audit,
            "math_invariants_ok": not any("DualAmount" in f or "margin" in f for f in failures),
        },
        failures=failures,
    )


# ---------------------------------------------------------------------------
# Suite 6: Mined Templates & Assist Cleanliness Check
# ---------------------------------------------------------------------------

def _rank_templates_for_quote(
    templates: Sequence[Mapping[str, Any]],
    exemplars_dir: Path,
) -> list[dict[str, Any]]:
    """Rank quote templates identically to ``assistant_tools._learned_templates_list``."""
    ranked: list[tuple[tuple[bool, int, str], dict[str, Any]]] = []
    for t in templates:
        kind = str(t.get("kind") or "").strip().lower()
        if kind not in _QUOTE_TEMPLATE_KINDS:
            continue
        fmt = str(t.get("format") or "").strip().lower().lstrip(".")
        exemplar = t.get("exemplar") if isinstance(t.get("exemplar"), Mapping) else {}
        digest = str(exemplar.get("digest") or "").strip()
        if not fmt:
            fmt = str(exemplar.get("ext") or exemplar.get("kind") or "").strip().lower().lstrip(".")
        has_exemplar = bool(digest) and (
            (exemplars_dir / digest).is_file()
            or (bool(fmt) and (exemplars_dir / f"{digest}.{fmt}").is_file())
        )
        editable = fmt in _EDITABLE_TEMPLATE_FORMATS and has_exemplar
        support = int(t.get("support") or len(t.get("members") or ()))
        sent = str(exemplar.get("sent") or "")
        entry = {
            "id": str(t.get("id") or ""),
            "kind": kind,
            "format": f".{fmt}" if fmt else "",
            "editable": editable,
            "has_exemplar": has_exemplar,
            "support": support,
            "last_sent": sent[:10] if sent else None,
        }
        ranked.append(((editable, support, sent), entry))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _key, entry in ranked]


def run_suite_templates_and_assist_cleanliness(state_dir: Path) -> SuiteResult:
    """Suite 6: Verify mined templates.json ranking (#1+ editable .xlsx/.docx quotes) and Assist cleanliness."""
    started = time.monotonic()
    failures: list[str] = []

    # 1. Mined doc-style/templates.json check
    templates_path = state_dir / "doc-style" / "templates.json"
    exemplars_dir = state_dir / "doc-style" / "exemplars"
    templates_metrics: dict[str, Any] = {
        "path": str(templates_path),
        "total_templates": 0,
        "quote_templates_total": 0,
        "editable_quote_templates": 0,
        "top_quote_template": None,
        "kinds": {},
    }
    try:
        templates, learned_at = doc_style.load_kept(templates_path)
        templates_metrics["total_templates"] = len(templates)
        templates_metrics["learned_at"] = learned_at
        kinds_dist: dict[str, int] = {}
        for t in templates:
            k = str(t.get("kind") or "unknown").strip().lower()
            kinds_dist[k] = kinds_dist.get(k, 0) + 1
        templates_metrics["kinds"] = kinds_dist

        if len(templates) == 0:
            failures.append("doc-style/templates.json contains 0 templates")
        ranked_quotes = _rank_templates_for_quote(templates, exemplars_dir)
        editable_quotes = [q for q in ranked_quotes if q["editable"]]
        templates_metrics["quote_templates_total"] = len(ranked_quotes)
        templates_metrics["editable_quote_templates"] = len(editable_quotes)
        if ranked_quotes:
            templates_metrics["top_quote_template"] = ranked_quotes[0]
            if not ranked_quotes[0]["editable"]:
                failures.append(
                    f"Top-ranked quote template is not an editable .xlsx/.docx with exemplar "
                    f"(format={ranked_quotes[0]['format']!r}, has_exemplar={ranked_quotes[0]['has_exemplar']})"
                )
        else:
            failures.append("No quote templates found in doc-style/templates.json")
    except (doc_style.StyleRefused, OSError, ValueError) as exc:
        failures.append(f"doc-style/templates.json load failed: {exc}")

    # 2. Assist cleanliness checks via pilot_qa_gate (blank, automated-bot, blocked-MC cards)
    blank_res = pilot_qa_gate.check_blank_prepared_cards(state_dir)
    bot_res = pilot_qa_gate.check_automated_bot_cards(state_dir)
    mc_res = pilot_qa_gate.check_blocked_mc_approvals(state_dir)
    for chk in (blank_res, bot_res, mc_res):
        if chk.status != "PASS":
            failures.append(f"{chk.name}: {chk.summary}")

    # 3. Informational: meeting_transcript count in meetings-capture/capture.db
    transcript_count: Optional[int] = None
    meetings_db = state_dir / "meetings-capture" / "capture.db"
    mconn = _open_sqlite_ro(meetings_db)
    if mconn is not None:
        try:
            transcript_count = int(
                mconn.execute(
                    "SELECT count(*) FROM versions "
                    "WHERE kind = 'meeting_transcript' AND superseded_at IS NULL "
                    "AND missing_from_source_since IS NULL"
                ).fetchone()[0]
            )
        except sqlite3.Error:
            transcript_count = None
        finally:
            mconn.close()

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    status = "PASS" if not failures else "FAIL"
    top_q = templates_metrics.get("top_quote_template") or {}
    summary = (
        f"templates.json OK ({templates_metrics['total_templates']} total, "
        f"{templates_metrics['editable_quote_templates']}/{templates_metrics['quote_templates_total']} editable quote templates, "
        f"#1={top_q.get('format') or 'none'}); Assist clean "
        f"(blank=0, bot=0, blocked_mc=0); transcripts={transcript_count}"
        if status == "PASS"
        else f"Templates/Assist check failed: {'; '.join(failures)}"
    )
    return SuiteResult(
        name="templates_and_assist_cleanliness",
        status=status,
        elapsed_ms=elapsed_ms,
        summary=summary,
        metrics={
            "templates": templates_metrics,
            "assist_blank_cards": blank_res.details,
            "assist_bot_cards": bot_res.details,
            "assist_blocked_mc": mc_res.details,
            "meeting_transcripts_count": transcript_count,
        },
        failures=failures,
    )


# ---------------------------------------------------------------------------
# Orchestrator & Scorecard Formatter
# ---------------------------------------------------------------------------

def run_all_suites(
    *,
    state_dir: Path,
    pg_dsn: Optional[str] = None,
    pg_conn_factory: Optional[Callable[[], Any]] = None,
    configure_pg_scope: bool = True,
    sample_size: int = 25,
    po_limit: int = 200,
    as_of: Optional[date] = None,
) -> dict[str, Any]:
    """Execute all 6 pilot verification suites and return a structured report."""
    started = time.monotonic()
    suites = [
        run_suite_rbac_persona_isolation(state_dir=state_dir),
        run_suite_chain_of_custody_urls(state_dir, sample_size=sample_size),
        run_suite_purchasing_loop_pg(
            pg_dsn=pg_dsn,
            pg_conn_factory=pg_conn_factory,
            configure_scope=configure_pg_scope,
            limit=po_limit,
            as_of=as_of,
        ),
        run_suite_projects_roadmap_synthesis(
            pg_dsn=pg_dsn,
            pg_conn_factory=pg_conn_factory,
            configure_scope=configure_pg_scope,
        ),
        run_suite_currency_audit_pg(
            pg_dsn=pg_dsn,
            pg_conn_factory=pg_conn_factory,
        ),
        run_suite_templates_and_assist_cleanliness(state_dir),
    ]
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    passed = sum(1 for s in suites if s.status == "PASS")
    failed = sum(1 for s in suites if s.status == "FAIL")
    skipped = sum(1 for s in suites if s.status == "SKIP")
    return {
        "schema": REPORT_SCHEMA,
        "ok": failed == 0,
        "checked_at": _utc_now_iso(),
        "state_dir": str(state_dir),
        "pg_enabled": bool(pg_dsn or pg_conn_factory),
        "elapsed_ms": elapsed_ms,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "suites": [s.to_dict() for s in suites],
    }


def format_scorecard(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable scorecard table for terminal & launch packets."""
    verdict = "PASS" if report.get("ok") else "FAIL"
    lines = [
        f"Spark Pilot Verification Scorecard — {verdict} "
        f"[pass={report['passed']} fail={report['failed']} skip={report['skipped']} "
        f"elapsed={report['elapsed_ms']}ms]",
        "=" * 108,
        f"{'SUITE':<34} {'STATUS':<7} {'TIME':>9}  SUMMARY",
        "-" * 108,
    ]
    for s in report.get("suites") or ():
        lines.append(
            f"{s['name']:<34} {s['status']:<7} {s['elapsed_ms']:>7.1f}ms  {s['summary']}"
        )
        for fail in s.get("failures") or ():
            lines.append(f"    -> FAIL: {fail}")
    lines.append("=" * 108)
    return "\n".join(lines)


def _check_pg_is_standby(
    *,
    pg_dsn: Optional[str] = None,
    pg_conn_factory: Optional[Callable[[], Any]] = None,
) -> bool:
    """Return True iff the target Postgres connection is in hot-standby recovery mode."""
    conn = pg_conn_factory() if pg_conn_factory is not None else _open_pg_readonly_connection(pg_dsn or "")
    try:
        row = conn.execute("SELECT pg_is_in_recovery()").fetchone()
        return bool(row and row[0])
    finally:
        try:
            conn.close()
        except Exception:
            pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the 6-suite zero-LLM-cost real-data pilot verification harness."
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path("/data/plx-state"),
        help="Copied or local state directory (default: /data/plx-state).",
    )
    parser.add_argument(
        "--pg-dsn",
        type=str,
        default="dbname=plx",
        help="Read-only Postgres DSN (pass empty string or --skip-pg to skip PG suites).",
    )
    parser.add_argument(
        "--skip-pg",
        action="store_true",
        help="Skip Postgres-backed suites (runs SQLite + pure unit verification suites only).",
    )
    parser.add_argument(
        "--require-standby",
        action="store_true",
        help="Refuse (exit 98) before running any PG queries unless pg_is_in_recovery() is true.",
    )
    parser.add_argument(
        "--sample-size",
        type=int,
        default=25,
        help="Maximum live handles to sample in Chain-of-Custody URL suite (default: 25).",
    )
    parser.add_argument(
        "--po-limit",
        type=int,
        default=200,
        help="Maximum POs evaluated per page in Purchasing Loop suite (default: 200).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON to stdout instead of the human scorecard.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write the full structured JSON report.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    pg_conn_factory: Optional[Callable[[], Any]] = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    pg_dsn = None if (args.skip_pg or not str(args.pg_dsn or "").strip()) else str(args.pg_dsn).strip()

    if args.require_standby and (pg_dsn or pg_conn_factory is not None):
        try:
            in_recovery = _check_pg_is_standby(pg_dsn=pg_dsn, pg_conn_factory=pg_conn_factory)
        except Exception as exc:
            print(
                f"spark_pilot_verify: standby check failed ({type(exc).__name__}: {exc}); refusing primary fallback",
                file=sys.stderr,
            )
            return EXIT_STANDBY_REQUIRED
        if not in_recovery:
            print(
                "spark_pilot_verify: target Postgres is NOT a standby (pg_is_in_recovery()=false); "
                "refusing to run heavy verification against primary (exit 98)",
                file=sys.stderr,
            )
            return EXIT_STANDBY_REQUIRED

    report = run_all_suites(
        state_dir=args.state_dir,
        pg_dsn=pg_dsn,
        pg_conn_factory=pg_conn_factory,
        sample_size=max(1, int(args.sample_size)),
        po_limit=max(1, int(args.po_limit)),
    )

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_scorecard(report))

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
