#!/usr/bin/env python3
"""Audited, fail-closed production `employee_policy.json` generator.

Replaces synthetic evaluation fixtures (`owner-eval-department` + `MANAGE_OPERATIONS`
for every principal) with a production `plx-employee-permission-policy/v1` policy
derived from:
1. A live Portal access snapshot (`--portal-access`, schema
   `plx-portal-access-snapshot/v1`) and optional Portal department catalog
   (`--departments`).
2. `operating.portal_rbac` Level 1-5 (`L1..L5`) clearance caps and department
   capabilities.
3. Optional existing policy (`--existing-policy`) to preserve audited
   `full_read` grants, `shared_mailboxes`, `library_security_classes`,
   `service_principal_object_ids`, `entra_tenant_id`, and `tenant`.
4. Optional `people_exclusion` guard (`--people-exclusion`) to verify fail-closed
   that no `full_read` grantee is excluded and the exclusion file is valid.

Dry-run by default: prints a PII-free audit summary and never modifies `--out`
unless `--apply` is explicitly supplied. Every generated policy is validated
against `operating.employee_permissions.EmployeePermissionPolicy.from_json(...)`
(and `.from_file(...)` after atomic write on `--apply`).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Iterable, Mapping, Sequence

# Ensure repository root is importable when invoked directly as a script.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from integrations.people_exclusion import PeopleExclusion
from operating import employee_permissions as ep
from operating import employee_permissions_portal as portal
from operating import portal_rbac

SYNTHETIC_DEPARTMENT_IDS: frozenset[str] = frozenset({
    "owner-eval-department",
    "eval-department",
    "placeholder",
})
_GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class PolicyGenerationError(ValueError):
    """Fail-closed error raised when policy inputs are incomplete or invalid."""


@dataclass(frozen=True)
class DepartmentPrincipalSpec:
    """Mapping from one Workbench principal to its Portal department/capability rule."""

    principal: str
    department_codes: tuple[str, ...]
    capability: str
    data_key: str
    mrp_modules: tuple[str, ...] = ()
    portal_roles: tuple[str, ...] = ()
    entra_job_title_keywords: tuple[str, ...] = ()
    note: str = ""


# Canonical production principal rules aligned with Portal RBAC Level 1-5:
# - Operational domain principals (QA/QC, Purchasing, Operations, Production, Warehouse, Sales)
#   use L2+ VIEW_OPERATIONS / VIEW_CUSTOMERS so L2/L3 non-admin staff work cleanly in their
#   own Portal department and DATA scope while staying denied outside their scope.
# - Finance uses MANAGE_OPERATIONS (L4+) + ADMIN/SUPER_ADMIN portal_roles so L1/L2/L3 staff
#   never hold staff:finance.
# - Executive uses MANAGE_OPERATIONS + SUPER_ADMIN portal_roles (L5) so L1-L4 never hold it.
PRODUCTION_PRINCIPAL_SPECS: tuple[DepartmentPrincipalSpec, ...] = (
    DepartmentPrincipalSpec(
        principal="staff:quality",
        department_codes=("QUALITY", "QA", "QC"),
        capability="VIEW_OPERATIONS",
        data_key="operations.quality",
        entra_job_title_keywords=("quality", "chemist", "formulat", "regulat"),
        note="QA/QC operational staff (L2+ VIEW_OPERATIONS in QUALITY/QA/QC department).",
    ),
    DepartmentPrincipalSpec(
        principal="staff:purchasing",
        department_codes=("PROC",),
        capability="VIEW_OPERATIONS",
        data_key="operations.procurement",
        entra_job_title_keywords=("purchas", "procure", "buyer", "sourcing"),
        note="Purchasing staff (L2+ VIEW_OPERATIONS in PROC department or verified buyer title).",
    ),
    DepartmentPrincipalSpec(
        principal="staff:operations",
        department_codes=("OPS",),
        capability="VIEW_OPERATIONS",
        data_key="operations.sales",
        note="Operations staff (L2+ VIEW_OPERATIONS in OPS department).",
    ),
    DepartmentPrincipalSpec(
        principal="staff:production",
        department_codes=("PROD", "COMPOUND"),
        capability="VIEW_OPERATIONS",
        data_key="operations.manufacturing",
        mrp_modules=("production",),
        note="Production staff (L2+ VIEW_OPERATIONS in PROD/COMPOUND with MRP production).",
    ),
    DepartmentPrincipalSpec(
        principal="staff:warehouse",
        department_codes=("WH", "SHIP"),
        capability="VIEW_OPERATIONS",
        data_key="operations.warehouse",
        mrp_modules=("warehouse",),
        note="Warehouse/shipping staff (L2+ VIEW_OPERATIONS in WH/SHIP with MRP warehouse).",
    ),
    DepartmentPrincipalSpec(
        principal="staff:customers",
        department_codes=("SALES", "ACCTMGMT"),
        capability="VIEW_CUSTOMERS",
        data_key="crm.customers",
        note="Sales and account management staff (L2+ VIEW_CUSTOMERS in SALES/ACCTMGMT).",
    ),
    DepartmentPrincipalSpec(
        principal="staff:finance",
        department_codes=("FIN",),
        capability="MANAGE_OPERATIONS",
        data_key="operations.finance",
        portal_roles=("ADMIN", "SUPER_ADMIN"),
        note="Restricted Finance access (L4+ ADMIN/SUPER_ADMIN in FIN department only).",
    ),
    DepartmentPrincipalSpec(
        principal="staff:executive",
        department_codes=("EXEC",),
        capability="MANAGE_OPERATIONS",
        data_key="operations.finance",
        portal_roles=("SUPER_ADMIN",),
        note="Executive access (L5 SUPER_ADMIN in EXEC department only).",
    ),
)

_DATA_KEY_TO_CODE: Mapping[str, str] = {
    "operations.quality": "QUALITY",
    "operations.procurement": "PROC",
    "operations.sales": "OPS",
    "operations.manufacturing": "PROD",
    "operations.warehouse": "WH",
    "crm.customers": "SALES",
    "operations.finance": "FIN",
}


def _is_valid_real_department_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if text.lower() in SYNTHETIC_DEPARTMENT_IDS:
        return False
    if text.startswith("<") or text.endswith(">") or "*" in text:
        return False
    return True


def _flag(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "active")
    return bool(value)


def clearance_by_level_from_portal_rbac() -> dict[str, str]:
    """Build `L1..L5` clearance map strictly from `operating.portal_rbac.LEVEL_PROFILES`."""
    out: dict[str, str] = {}
    for lvl_num in range(1, 6):
        profile = portal_rbac.LEVEL_PROFILES[lvl_num]
        out[profile.level_code] = profile.clearance_cap
    if set(out) != set(portal.ACCESS_LEVELS):
        raise PolicyGenerationError("clearance_levels_incomplete")
    return out


def _load_json_file(path: Path, label: str) -> Any:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PolicyGenerationError(f"{label}_unreadable:{type(exc).__name__}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PolicyGenerationError(f"{label}_invalid_json") from exc


def extract_departments_from_catalog(doc: Any) -> dict[str, str]:
    """Parse an explicit Portal departments catalog (`[{id, code, is_active}]` or `{code: id}`)."""
    code_to_id: dict[str, str] = {}
    if isinstance(doc, Mapping):
        rows = doc.get("departments")
        if isinstance(rows, list):
            return extract_departments_from_catalog(rows)
        for raw_code, raw_id in doc.items():
            codes = portal_rbac.normalize_department_codes(str(raw_code))
            if not codes:
                continue
            cand = raw_id[0] if isinstance(raw_id, list) and raw_id else raw_id
            if not _is_valid_real_department_id(cand):
                raise PolicyGenerationError(f"synthetic_or_invalid_department_id:{raw_code}")
            dept_id = str(cand).strip()
            for code in codes:
                code_to_id.setdefault(code, dept_id)
        return code_to_id

    if isinstance(doc, list):
        for row in doc:
            if not isinstance(row, Mapping):
                continue
            active = _flag(row.get("is_active", row.get("isActive", row.get("active"))), True)
            if not active:
                continue
            raw_id = row.get("id") or row.get("departmentId") or row.get("department_id")
            raw_code = row.get("code") or row.get("name")
            if not raw_code or not _is_valid_real_department_id(raw_id):
                continue
            dept_id = str(raw_id).strip()
            raw_upper = str(raw_code).strip().upper()
            if raw_upper in portal_rbac.CANONICAL_DEPARTMENTS:
                code_to_id.setdefault(raw_upper, dept_id)
            else:
                for code in portal_rbac.normalize_department_codes(str(raw_code)):
                    code_to_id.setdefault(code, dept_id)
        return code_to_id

    raise PolicyGenerationError("departments_catalog_invalid")


def extract_departments_from_portal_access(snapshot_doc: Mapping[str, Any]) -> dict[str, str]:
    """Discover real Portal department IDs from a `plx-portal-access-snapshot/v1` document.

    Never accepts synthetic fixture IDs (such as `owner-eval-department`) or DRIFT/inactive
    department memberships.
    """
    users = snapshot_doc.get("users")
    if not isinstance(users, list):
        raise PolicyGenerationError("portal_access_users_missing")

    code_to_id: dict[str, str] = {}
    for user in users:
        if not isinstance(user, Mapping) or user.get("isActive") is False:
            continue
        raw_ids = [
            str(d).strip()
            for d in (user.get("departmentIds") or [])
            if _is_valid_real_department_id(d)
        ]
        memberships = user.get("departmentMemberships") or []
        active_codes: list[str] = []
        if isinstance(memberships, list):
            for mem in memberships:
                if not isinstance(mem, Mapping):
                    continue
                if mem.get("provenance") not in ("PORTAL", "PROJECTED"):
                    continue
                if mem.get("departmentActive") is not True:
                    continue
                raw_code = str(mem.get("code") or "").strip().upper()
                if raw_code not in portal_rbac.CANONICAL_DEPARTMENTS:
                    continue
                active_codes.append(raw_code)
                # Direct ID on membership entry if present
                mem_id = mem.get("id") or mem.get("departmentId")
                if _is_valid_real_department_id(mem_id):
                    code_to_id.setdefault(raw_code, str(mem_id).strip())

        # Unambiguous 1:1 user -> single department ID & single active membership code
        unique_ids = list(dict.fromkeys(raw_ids))
        unique_codes = list(dict.fromkeys(active_codes))
        if len(unique_ids) == 1 and len(unique_codes) == 1:
            code_to_id.setdefault(unique_codes[0], unique_ids[0])
            continue

        # Fallback: single real department ID + unambiguous single operational DATA allow scope
        if len(unique_ids) == 1 and not unique_codes:
            scopes = user.get("accessScopes") or []
            allow_data = [
                str(s.get("scopeKey") or "").strip()
                for s in scopes
                if isinstance(s, Mapping)
                and s.get("scopeType") == "DATA"
                and s.get("effect") == "ALLOW"
                and str(s.get("scopeKey") or "").strip() in _DATA_KEY_TO_CODE
            ]
            unique_data = list(dict.fromkeys(allow_data))
            if len(unique_data) == 1:
                code_to_id.setdefault(_DATA_KEY_TO_CODE[unique_data[0]], unique_ids[0])

    return code_to_id


def _resolve_entra_tenant_id(
    snapshot_doc: Mapping[str, Any],
    existing_doc: Mapping[str, Any] | None,
) -> str:
    if existing_doc and isinstance(existing_doc.get("entra_tenant_id"), str):
        cand = existing_doc["entra_tenant_id"].strip().lower()
        if _GUID_RE.fullmatch(cand):
            return cand
    tenants = {
        str(u.get("entraTenantId")).strip().lower()
        for u in (snapshot_doc.get("users") or [])
        if isinstance(u, Mapping)
        and isinstance(u.get("entraTenantId"), str)
        and _GUID_RE.fullmatch(str(u.get("entraTenantId")).strip().lower())
    }
    if len(tenants) == 1:
        return next(iter(tenants))
    raise PolicyGenerationError(
        "entra_tenant_id_unresolved"
        if not tenants
        else "entra_tenant_id_ambiguous"
    )


def _resolve_company_key(
    snapshot_doc: Mapping[str, Any],
    override: str | None,
) -> str:
    if override and override.strip():
        return override.strip()
    companies = {
        str(s.get("scopeKey")).strip()
        for u in (snapshot_doc.get("users") or [])
        if isinstance(u, Mapping)
        for s in (u.get("accessScopes") or [])
        if isinstance(s, Mapping)
        and s.get("scopeType") == "COMPANY"
        and s.get("effect") == "ALLOW"
        and isinstance(s.get("scopeKey"), str)
        and s.get("scopeKey").strip()
    }
    if len(companies) == 1:
        return next(iter(companies))
    return portal.EXTERNAL_COMPANY_KEY


def _validate_people_exclusion(
    exclusion_path: Path,
    full_read_entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Verify the exclusion file loads cleanly and excludes no declared full_read grantee."""
    guard = PeopleExclusion.from_env({}, config=exclusion_path)
    if guard.unavailable:
        raise PolicyGenerationError(f"people_exclusion_unavailable:{guard.unavailable}")
    for entry in full_read_entries:
        oid = str(entry.get("object_id") or "").strip().lower()
        if oid and guard.is_excluded(oid):
            raise PolicyGenerationError("full_read_grantee_is_excluded")
    return {
        "verified": True,
        "excluded_oid_count": len(getattr(guard, "_ids", ())),
    }


def generate_production_policy(
    *,
    portal_access_path: Path,
    departments_path: Path | None = None,
    existing_policy_path: Path | None = None,
    people_exclusion_path: Path | None = None,
    tenant: str | None = None,
    company_key: str | None = None,
    strict_departments: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build and strictly validate a production `plx-employee-permission-policy/v1` document.

    Returns ``(policy_doc, audit_report)``. Raises ``PolicyGenerationError`` or
    ``ValueError`` fail-closed on any invalid input or policy validation error.
    """
    snapshot_doc = _load_json_file(portal_access_path, "portal_access")
    if (
        not isinstance(snapshot_doc, Mapping)
        or snapshot_doc.get("schema") != ep.PORTAL_ACCESS_SNAPSHOT_SCHEMA
    ):
        raise PolicyGenerationError("portal_access_schema_invalid")

    # Validate snapshot structure (ignoring staleness clock so offline/historic exports work).
    ep.PortalAccessSnapshot(portal_access_path, max_age_hours=24.0 * 3650.0)

    existing_doc: Mapping[str, Any] | None = None
    if existing_policy_path is not None:
        loaded_existing = _load_json_file(existing_policy_path, "existing_policy")
        if not isinstance(loaded_existing, Mapping):
            raise PolicyGenerationError("existing_policy_invalid")
        # Validate existing policy before trusting any preserved fields.
        ep.EmployeePermissionPolicy.from_json(loaded_existing)
        existing_doc = loaded_existing

    dept_by_code = extract_departments_from_portal_access(snapshot_doc)
    if departments_path is not None:
        catalog_doc = _load_json_file(departments_path, "departments")
        catalog_map = extract_departments_from_catalog(catalog_doc)
        # Explicit Portal department catalog takes precedence over inferred snapshot pairings.
        dept_by_code.update(catalog_map)

    entra_tenant_id = _resolve_entra_tenant_id(snapshot_doc, existing_doc)
    resolved_tenant = (
        tenant.strip()
        if isinstance(tenant, str) and tenant.strip()
        else str((existing_doc or {}).get("tenant") or "plx").strip()
    )
    resolved_company_key = _resolve_company_key(snapshot_doc, company_key)
    clearance_levels = clearance_by_level_from_portal_rbac()

    principals: dict[str, dict[str, Any]] = {}
    mapped_principals: dict[str, dict[str, Any]] = {}
    omitted_principals: list[dict[str, Any]] = []

    for spec in PRODUCTION_PRINCIPAL_SPECS:
        matched_code: str | None = None
        matched_dept_id: str | None = None
        for code in spec.department_codes:
            if code in dept_by_code and _is_valid_real_department_id(dept_by_code[code]):
                matched_code = code
                matched_dept_id = dept_by_code[code]
                break

        if matched_dept_id is None:
            omitted_principals.append(
                {
                    "principal": spec.principal,
                    "expected_codes": list(spec.department_codes),
                    "reason": "no_real_portal_department_id_found",
                }
            )
            continue

        rule: dict[str, Any] = {
            "capability": spec.capability,
            "company_key": resolved_company_key,
            "data_key": spec.data_key,
            "department_ids": [matched_dept_id],
        }
        if spec.mrp_modules:
            rule["mrp_modules"] = list(spec.mrp_modules)
        if spec.portal_roles:
            rule["portal_roles"] = list(spec.portal_roles)
        if spec.entra_job_title_keywords:
            rule["entra_job_title_keywords"] = list(spec.entra_job_title_keywords)
        if spec.note:
            rule["note"] = spec.note

        principals[spec.principal] = rule
        mapped_principals[spec.principal] = {
            "department_code": matched_code,
            "department_id": matched_dept_id,
            "capability": spec.capability,
            "data_key": spec.data_key,
            "portal_roles": list(spec.portal_roles),
        }

    if strict_departments and omitted_principals:
        missing = ",".join(item["principal"] for item in omitted_principals)
        raise PolicyGenerationError(f"missing_required_departments:{missing}")

    if not principals:
        raise PolicyGenerationError("no_real_department_principals_mapped")

    # Always include owner-confirmed non-read identity review principal.
    principals["review:identity"] = {
        "portal_roles": ["ADMIN", "SUPER_ADMIN"],
        "note": (
            "Owner-confirmed identity review role (ADMIN, SUPER_ADMIN; L4+ floor). "
            "Carries no Portal resource and grants no data read."
        ),
    }

    policy_doc: dict[str, Any] = {
        "schema": ep.POLICY_SCHEMA,
        "note": (
            "Generated by scripts/generate_production_policy.py using Portal RBAC Level 1-5 "
            "rules and real Portal department IDs (replaces synthetic evaluation department fixtures)."
        ),
        "tenant": resolved_tenant,
        "entra_tenant_id": entra_tenant_id,
        "clearance_by_access_level": clearance_levels,
        "principals": principals,
        "service_principal_object_ids": list(
            (existing_doc or {}).get("service_principal_object_ids") or []
        ),
    }

    # Preserve audited grants, shared mailboxes, and SharePoint library security classes.
    preserved_full_read = list((existing_doc or {}).get("full_read") or [])
    if preserved_full_read:
        policy_doc["full_read"] = preserved_full_read
    preserved_shared = list((existing_doc or {}).get("shared_mailboxes") or [])
    if preserved_shared:
        policy_doc["shared_mailboxes"] = preserved_shared
    preserved_libraries = dict((existing_doc or {}).get("library_security_classes") or {})
    if preserved_libraries:
        policy_doc["library_security_classes"] = preserved_libraries

    # Strict check: synthetic fixture token must never appear anywhere in output.
    serialized = json.dumps(policy_doc, sort_keys=True)
    if "owner-eval-department" in serialized:
        raise PolicyGenerationError("synthetic_department_leaked")

    exclusion_audit: dict[str, Any] = {"verified": False, "reason": "not_provided"}
    if people_exclusion_path is not None:
        exclusion_audit = _validate_people_exclusion(
            people_exclusion_path, preserved_full_read
        )

    # Strict fail-closed validation via EmployeePermissionPolicy.from_json.
    validated = ep.EmployeePermissionPolicy.from_json(policy_doc)

    audit = {
        "schema": ep.POLICY_SCHEMA,
        "tenant": validated.tenant,
        "entra_tenant_id": validated.entra_tenant_id,
        "policy_digest": validated.digest,
        "clearance_by_access_level": dict(validated.clearance_by_access_level),
        "mapped_principals": mapped_principals,
        "omitted_principals": omitted_principals,
        "preserved_full_read_count": len(validated.full_read),
        "preserved_shared_mailboxes_count": len(validated.shared_mailboxes),
        "preserved_library_classes_count": len(validated.library_security_classes),
        "people_exclusion": exclusion_audit,
    }
    return policy_doc, audit


def write_policy_atomic(out_path: Path, policy_doc: Mapping[str, Any]) -> ep.EmployeePermissionPolicy:
    """Atomically write `policy_doc` with 0o640 permissions and re-validate with `from_file`."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, prefix=f".{out_path.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(policy_doc, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.chmod(tmp_path, 0o640)
        # Validate temp file before atomic swap so bad output can never land on disk.
        ep.EmployeePermissionPolicy.from_file(tmp_path)
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return ep.EmployeePermissionPolicy.from_file(out_path)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate an audited production employee_policy.json from Portal access and "
            "department data (dry-run by default; pass --apply to write --out)."
        )
    )
    parser.add_argument(
        "--portal-access",
        required=True,
        type=Path,
        help="Path to plx-portal-access-snapshot/v1 JSON file.",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Destination path for the generated employee_policy.json (only written with --apply).",
    )
    parser.add_argument(
        "--departments",
        type=Path,
        default=None,
        help="Optional JSON catalog of active Portal departments ([{id, code, is_active}] or {code: id}).",
    )
    parser.add_argument(
        "--existing-policy",
        type=Path,
        default=None,
        help="Optional existing employee_policy.json whose full_read, shared_mailboxes, library_security_classes, and tenant settings are preserved.",
    )
    parser.add_argument(
        "--people-exclusion",
        type=Path,
        default=None,
        help="Optional people exclusion OIDs file to verify fail-closed against full_read grants.",
    )
    parser.add_argument(
        "--tenant",
        type=str,
        default=None,
        help="Optional tenant identifier override (defaults to existing policy or 'plx').",
    )
    parser.add_argument(
        "--company-key",
        type=str,
        default=None,
        help="Optional Portal company_key override (defaults to snapshot COMPANY scope or canonical key).",
    )
    parser.add_argument(
        "--strict-departments",
        action="store_true",
        help="Fail closed if any canonical department principal cannot be mapped to a real Portal department ID.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the validated policy atomically to --out. Without --apply, runs in dry-run mode.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        policy_doc, audit = generate_production_policy(
            portal_access_path=args.portal_access,
            departments_path=args.departments,
            existing_policy_path=args.existing_policy,
            people_exclusion_path=args.people_exclusion,
            tenant=args.tenant,
            company_key=args.company_key,
            strict_departments=args.strict_departments,
        )
        if args.apply:
            loaded = write_policy_atomic(args.out, policy_doc)
            audit["applied"] = True
            audit["dry_run"] = False
            audit["out"] = str(args.out)
            audit["verified_file_digest"] = loaded.digest
        else:
            audit["applied"] = False
            audit["dry_run"] = True
            audit["out"] = str(args.out)
        print(json.dumps(audit, indent=2, sort_keys=True))
        return 0
    except (PolicyGenerationError, ValueError, OSError) as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "applied": False,
                    "dry_run": not bool(args.apply),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
