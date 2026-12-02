"""Unified Portal RBAC Level 1-5 policy bridge (strictly fail-closed).

Aligns Portal access levels (``1..5`` / ``L1..L5``) with Workbench read/write
entitlements without ever widening beyond Workbench's own ACLs, door grants,
markings, clearance, or people-exclusion guard.

Policy invariants:
- **Fail closed**: invalid levels, missing/invalid SSO claims, excluded people,
  unavailable people-exclusion state, or empty Workbench grants refuse access
  rather than falling back to defaults.
- **Intersection only**: ``effective_policy`` takes the strict intersection of
  the Portal level profile and the Workbench grants. Tools, write systems,
  markings, principals, and domains are intersected; clearance takes the lower
  of the two; hidden views are unioned (more restrictive).
- **People exclusion always wins**: even Level 5 (Executive) strictly enforces
  people exclusion and never bypasses it.
- **Two-step writes**: every enabled write system requires explicit human
  confirmation (draft/prepare -> confirm -> execute).

Pure module: no I/O, no network, no clock.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping

from ontology.core import LEVELS

from . import employee_permissions_portal as portal

POLICY_SCHEMA = "plx-portal-rbac-bridge/v1"

# Canonical Portal department codes aligned with operating.employee_permissions.
CANONICAL_DEPARTMENTS: frozenset[str] = frozenset({
    "ACCTMGMT",
    "ARTWORK",
    "COMPOUND",
    "EXEC",
    "FIN",
    "HR",
    "IT",
    "MAINT",
    "OPS",
    "PROC",
    "PROD",
    "QA",
    "QC",
    "QUALITY",
    "RND",
    "SALES",
    "SHIP",
    "WH",
})

# Org / directory department aliases -> canonical Portal department codes.
DEPARTMENT_ALIASES: Mapping[str, tuple[str, ...]] = {
    "account management": ("ACCTMGMT",),
    "accounting": ("FIN",),
    "artwork": ("ARTWORK",),
    "client service": ("ACCTMGMT", "SALES"),
    "compounding": ("COMPOUND",),
    "customer service": ("ACCTMGMT", "SALES"),
    "executive": ("EXEC",),
    "finance": ("FIN",),
    "human resources": ("HR",),
    "it": ("IT",),
    "lab": ("QUALITY", "QA", "QC"),
    "laboratory": ("QUALITY", "QA", "QC"),
    "logistics": ("WH", "OPS"),
    "maintenance": ("MAINT",),
    "operations": ("OPS",),
    "procurement": ("PROC",),
    "product development": ("RND",),
    "production": ("PROD",),
    "purchasing": ("PROC",),
    "qa": ("QA", "QUALITY"),
    "qa / qc": ("QUALITY", "QA", "QC"),
    "qa/qc": ("QUALITY", "QA", "QC"),
    "qc": ("QC", "QUALITY"),
    "quality": ("QUALITY", "QA", "QC"),
    "quality assurance": ("QA", "QUALITY"),
    "quality control": ("QC", "QUALITY"),
    "receiving": ("WH",),
    "regulatory": ("QUALITY",),
    "r&d": ("RND",),
    "sales": ("SALES",),
    "sales & business development": ("SALES",),
    "shipping": ("SHIP",),
    "shipping & receiving": ("SHIP", "WH"),
    "sourcing": ("PROC",),
    "supply chain": ("PROC", "OPS"),
    "warehouse": ("WH",),
}

# Domain records unlocked per department (only when Workbench grants permit them).
DEPARTMENT_DOMAINS: Mapping[str, frozenset[str]] = {
    "EXEC": frozenset({
        "executive", "finance", "operations", "procurement", "production",
        "quality", "sales", "shipments", "warehouse", "rnd",
    }),
    "FIN": frozenset({"finance", "invoices", "payables", "receivables", "purchase_orders", "sales_orders"}),
    "OPS": frozenset({"operations", "production", "batches", "schedules", "shipments", "warehouse", "assembly_orders"}),
    "PROC": frozenset({"procurement", "purchase_orders", "suppliers", "raw_materials", "receipts", "shipments"}),
    "PROD": frozenset({"production", "batches", "schedules", "assembly_orders", "stock", "tasks"}),
    "QUALITY": frozenset({"quality", "batches", "lots", "coas", "sds", "formulas", "qc_tests", "receipts", "shipments"}),
    "QA": frozenset({"quality", "batches", "lots", "coas", "sds", "formulas", "qc_tests", "receipts", "shipments"}),
    "QC": frozenset({"quality", "batches", "lots", "coas", "sds", "formulas", "qc_tests", "receipts"}),
    "RND": frozenset({"rnd", "formulas", "sds", "bulk_products", "raw_materials", "batches"}),
    "SALES": frozenset({"sales", "customers", "quotes", "sales_orders", "shipments"}),
    "ACCTMGMT": frozenset({"sales", "customers", "quotes", "sales_orders", "shipments"}),
    "WH": frozenset({"warehouse", "stock", "receipts", "shipments", "assembly_orders", "tasks"}),
    "SHIP": frozenset({"shipments", "warehouse", "sales_orders", "tasks"}),
    "COMPOUND": frozenset({"production", "batches", "formulas", "stock", "tasks"}),
    "MAINT": frozenset({"maintenance", "schedules", "tasks"}),
    "ARTWORK": frozenset({"artwork", "packaging", "tasks"}),
    "IT": frozenset({"operations", "tasks"}),
    "HR": frozenset({"tasks"}),
}

DEPARTMENT_DATA_KEYS: Mapping[str, frozenset[str]] = {
    "EXEC": frozenset({
        "crm.customers", "operations.finance", "operations.manufacturing",
        "operations.procurement", "operations.quality", "operations.rnd",
        "operations.sales", "operations.warehouse", "documents.controlled",
    }),
    "FIN": frozenset({"operations.finance", "operations.procurement", "crm.customers"}),
    "OPS": frozenset({"operations.manufacturing", "operations.warehouse", "operations.procurement"}),
    "PROC": frozenset({"operations.procurement", "operations.warehouse"}),
    "PROD": frozenset({"operations.manufacturing", "operations.warehouse"}),
    "QUALITY": frozenset({"operations.quality", "documents.controlled"}),
    "QA": frozenset({"operations.quality", "documents.controlled"}),
    "QC": frozenset({"operations.quality", "documents.controlled"}),
    "RND": frozenset({"operations.rnd", "operations.quality", "documents.controlled"}),
    "SALES": frozenset({"operations.sales", "crm.customers"}),
    "ACCTMGMT": frozenset({"operations.sales", "crm.customers"}),
    "WH": frozenset({"operations.warehouse"}),
    "SHIP": frozenset({"operations.warehouse", "operations.sales"}),
}

DEPARTMENT_WRITE_SYSTEMS: Mapping[str, frozenset[str]] = {
    "EXEC": frozenset({"bc", "portal", "mail", "sharepoint", "mc", "calendar", "planner", "teams"}),
    "FIN": frozenset({"bc", "portal", "mail", "sharepoint", "calendar", "planner"}),
    "OPS": frozenset({"bc", "portal", "mail", "sharepoint", "calendar", "planner"}),
    "PROC": frozenset({"bc", "portal", "mail", "sharepoint", "planner"}),
    "PROD": frozenset({"portal", "planner", "sharepoint"}),
    "QUALITY": frozenset({"portal", "mail", "sharepoint", "planner"}),
    "QA": frozenset({"portal", "mail", "sharepoint", "planner"}),
    "QC": frozenset({"portal", "mail", "sharepoint", "planner"}),
    "RND": frozenset({"portal", "mail", "sharepoint", "planner"}),
    "SALES": frozenset({"bc", "portal", "mail", "sharepoint", "calendar", "planner"}),
    "ACCTMGMT": frozenset({"portal", "mail", "sharepoint", "calendar", "planner"}),
    "WH": frozenset({"portal", "planner", "sharepoint"}),
    "SHIP": frozenset({"portal", "mail", "planner"}),
}

ALL_MARKINGS: frozenset[str] = frozenset({
    "finance", "l5", "pii", "purchasing_prices", "quality_controlled",
})

ALL_VIEWS: frozenset[str] = frozenset({
    "admin.audit_log",
    "admin.entra",
    "admin.global_policy",
    "exec.board",
    "exec.mail",
    "finance.ap_ar",
    "finance.gl_raw",
    "finance.margins",
    "hr.payroll",
    "mail.executive",
    "mail.shared",
    "purchasing.prices",
    "quality.controlled",
    "teams.private",
})

_AGENT_PREFIXES = ("agent:", "sp_", "svc:")
_GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class PortalRbacError(ValueError):
    """Raised when a Portal RBAC input is invalid and must fail closed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LevelProfile:
    """Canonical capability ceiling for one Portal RBAC level (1..5)."""

    level: int
    level_code: str
    role_label: str
    portal_roles: frozenset[str]
    clearance_cap: str
    tools: frozenset[str]
    write_systems: frozenset[str]
    allowed_markings: frozenset[str]
    hidden_views: frozenset[str]
    base_domains: frozenset[str]
    financial_mask: str
    department_scoped_writes: bool


LEVEL_PROFILES: Mapping[int, LevelProfile] = {
    1: LevelProfile(
        level=1,
        level_code="L1",
        role_label="Limited / Read-Only",
        portal_roles=frozenset({"CUSTOMER", "SUPPLIER", "STAFF"}),
        clearance_cap="internal",
        tools=frozenset({"ask.query", "home.overview"}),
        write_systems=frozenset(),
        allowed_markings=frozenset(),
        hidden_views=frozenset({
            "admin.audit_log", "admin.entra", "admin.global_policy",
            "exec.board", "exec.mail", "finance.ap_ar", "finance.gl_raw",
            "finance.margins", "hr.payroll", "mail.executive", "mail.shared",
            "purchasing.prices", "quality.controlled", "teams.private",
        }),
        base_domains=frozenset({"self", "public_ops"}),
        financial_mask="redacted",
        department_scoped_writes=True,
    ),
    2: LevelProfile(
        level=2,
        level_code="L2",
        role_label="Shop Floor / Scheduler",
        portal_roles=frozenset({"STAFF"}),
        clearance_cap="internal",
        tools=frozenset({"ask.query", "ask.documents", "assist.triage", "home.overview"}),
        write_systems=frozenset(),
        allowed_markings=frozenset({"quality_controlled"}),
        hidden_views=frozenset({
            "admin.audit_log", "admin.entra", "admin.global_policy",
            "exec.board", "exec.mail", "finance.ap_ar", "finance.gl_raw",
            "finance.margins", "hr.payroll", "mail.executive",
        }),
        base_domains=frozenset({
            "self", "public_ops", "production", "schedules",
            "batches", "stock", "assembly_orders", "tasks",
        }),
        financial_mask="masked",
        department_scoped_writes=True,
    ),
    3: LevelProfile(
        level=3,
        level_code="L3",
        role_label="Operational Specialist",
        portal_roles=frozenset({"STAFF", "MANAGER"}),
        clearance_cap="confidential",
        tools=frozenset({
            "ask.query", "ask.documents", "ask.comms",
            "assist.triage", "assist.draft", "assist.prepare_write",
            "home.overview",
        }),
        write_systems=frozenset({"portal", "mail", "sharepoint", "planner"}),
        allowed_markings=frozenset({"quality_controlled", "purchasing_prices"}),
        hidden_views=frozenset({
            "admin.audit_log", "admin.entra", "admin.global_policy",
            "exec.board", "hr.payroll", "finance.gl_raw",
        }),
        base_domains=frozenset({
            "self", "public_ops", "production", "schedules", "batches",
            "lots", "coas", "sds", "formulas", "purchase_orders",
            "shipments", "stock", "assembly_orders", "tasks",
        }),
        financial_mask="masked_unless_granted",
        department_scoped_writes=True,
    ),
    4: LevelProfile(
        level=4,
        level_code="L4",
        role_label="Department Lead / Ops & Finance Lead",
        portal_roles=frozenset({"MANAGER", "ADMIN"}),
        clearance_cap="confidential",
        tools=frozenset({
            "ask.query", "ask.sql", "ask.documents", "ask.comms",
            "assist.triage", "assist.draft", "assist.prepare_write",
            "home.overview",
        }),
        write_systems=frozenset({"bc", "portal", "mail", "sharepoint", "calendar", "planner"}),
        allowed_markings=frozenset({"finance", "purchasing_prices", "quality_controlled"}),
        hidden_views=frozenset({
            "admin.audit_log", "admin.entra", "admin.global_policy", "hr.payroll",
        }),
        base_domains=frozenset({
            "self", "public_ops", "operations", "finance", "procurement",
            "production", "quality", "sales", "shipments", "warehouse",
            "batches", "lots", "coas", "sds", "formulas", "purchase_orders",
            "sales_orders", "invoices", "schedules", "stock", "assembly_orders",
            "tasks",
        }),
        financial_mask="granted_only",
        department_scoped_writes=True,
    ),
    5: LevelProfile(
        level=5,
        level_code="L5",
        role_label="Executive / Owner",
        portal_roles=frozenset({"SUPER_ADMIN"}),
        clearance_cap="restricted",
        tools=frozenset({
            "ask.query", "ask.sql", "ask.documents", "ask.comms",
            "assist.triage", "assist.draft", "assist.prepare_write",
            "assist.approve", "home.overview", "ops.admin",
        }),
        write_systems=frozenset({
            "bc", "portal", "mail", "sharepoint", "mc",
            "calendar", "planner", "teams",
        }),
        allowed_markings=ALL_MARKINGS,
        hidden_views=frozenset(),
        base_domains=frozenset({
            "self", "public_ops", "executive", "operations", "finance",
            "procurement", "production", "quality", "rnd", "sales",
            "shipments", "warehouse", "batches", "lots", "coas", "sds",
            "formulas", "purchase_orders", "sales_orders", "invoices",
            "payables", "receivables", "schedules", "stock",
            "assembly_orders", "tasks",
        }),
        financial_mask="none",
        department_scoped_writes=False,
    ),
}


@dataclass(frozen=True)
class EffectivePolicy:
    """Result of intersecting a Portal RBAC level with Workbench grants."""

    level: int
    level_code: str
    role_label: str
    department: str | None
    department_codes: frozenset[str]
    tools: frozenset[str]
    write_systems: frozenset[str]
    two_step_write_required: bool
    hidden_views: frozenset[str]
    clearance: str
    markings: frozenset[str]
    principals: frozenset[str]
    domain_records: frozenset[str]
    financial_mask: str
    people_exclusion_enforced: bool
    sso_claims_valid: bool
    allowed: bool
    denied_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": POLICY_SCHEMA,
            "level": self.level,
            "level_code": self.level_code,
            "role_label": self.role_label,
            "department": self.department,
            "department_codes": sorted(self.department_codes),
            "tools": sorted(self.tools),
            "write_systems": sorted(self.write_systems),
            "two_step_write_required": self.two_step_write_required,
            "hidden_views": sorted(self.hidden_views),
            "clearance": self.clearance,
            "markings": sorted(self.markings),
            "principals": sorted(self.principals),
            "domain_records": sorted(self.domain_records),
            "financial_mask": self.financial_mask,
            "people_exclusion_enforced": self.people_exclusion_enforced,
            "sso_claims_valid": self.sso_claims_valid,
            "allowed": self.allowed,
            "denied_reason": self.denied_reason,
        }


def parse_level(level: Any) -> int:
    """Parse Portal level ``1..5`` or ``'L1'..'L5'``; refuse anything else."""
    if isinstance(level, bool):
        raise PortalRbacError("invalid_portal_level")
    if isinstance(level, int):
        if 1 <= level <= 5:
            return level
        raise PortalRbacError("invalid_portal_level")
    if isinstance(level, str):
        raw = level.strip().upper()
        if raw in portal.ACCESS_LEVELS:
            return portal.ACCESS_LEVELS.index(raw) + 1
        if raw.isdigit() and 1 <= int(raw) <= 5:
            return int(raw)
    raise PortalRbacError("invalid_portal_level")


def normalize_department_codes(department: str | Iterable[str] | None) -> frozenset[str]:
    """Normalize Portal or directory department labels to canonical codes."""
    if department is None:
        return frozenset()
    items = [department] if isinstance(department, str) else list(department)
    out: set[str] = set()
    for raw in items:
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        upper = text.upper()
        if upper in CANONICAL_DEPARTMENTS:
            out.add(upper)
            continue
        folded = text.casefold()
        if folded in DEPARTMENT_ALIASES:
            out.update(DEPARTMENT_ALIASES[folded])
    return frozenset(out)


def _str_set(value: Any) -> frozenset[str]:
    if value is None or isinstance(value, (str, bytes)):
        return frozenset()
    if not isinstance(value, Iterable):
        return frozenset()
    return frozenset(
        str(v).strip() for v in value if isinstance(v, str) and str(v).strip()
    )


def _min_clearance(a: str, b: str) -> str:
    if a not in LEVELS or b not in LEVELS:
        raise PortalRbacError("invalid_clearance")
    return a if LEVELS[a] <= LEVELS[b] else b


def _valid_guid(value: Any) -> bool:
    return isinstance(value, str) and bool(_GUID_RE.fullmatch(value.strip().lower()))


def validate_sso_claims(
    claims: Mapping[str, Any] | None,
    *,
    expected_level: int | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Validate Portal/Entra SSO claims (fail closed on missing or inconsistent claims)."""
    if not isinstance(claims, Mapping):
        return False, ("sso_claims_missing",)
    errors: list[str] = []
    if not _valid_guid(claims.get("oid") or claims.get("entra_object_id")):
        errors.append("sso_oid_invalid")
    if not _valid_guid(claims.get("tid") or claims.get("entra_tenant_id")):
        errors.append("sso_tid_invalid")
    if claims.get("active") is not True and claims.get("is_active") is not True:
        errors.append("sso_user_inactive")
    if claims.get("verified_identity") is not True:
        errors.append("sso_identity_unverified")
    if claims.get("excluded_person") is True:
        errors.append("sso_person_excluded")
    if "access_level" in claims or "level" in claims:
        raw_lvl = claims.get("access_level") if "access_level" in claims else claims.get("level")
        try:
            claim_level = parse_level(raw_lvl)
        except PortalRbacError:
            errors.append("sso_level_invalid")
        else:
            if expected_level is not None and claim_level < expected_level:
                errors.append("sso_level_below_requested")
    return not errors, tuple(errors)


def _deny_policy(
    profile: LevelProfile,
    department: str | None,
    dept_codes: frozenset[str],
    reason: str,
    *,
    sso_claims_valid: bool,
) -> EffectivePolicy:
    return EffectivePolicy(
        level=profile.level,
        level_code=profile.level_code,
        role_label=profile.role_label,
        department=department,
        department_codes=dept_codes,
        tools=frozenset(),
        write_systems=frozenset(),
        two_step_write_required=True,
        hidden_views=ALL_VIEWS,
        clearance="internal",
        markings=frozenset(),
        principals=frozenset(),
        domain_records=frozenset(),
        financial_mask="redacted",
        people_exclusion_enforced=True,
        sso_claims_valid=sso_claims_valid,
        allowed=False,
        denied_reason=reason,
    )


def _extract_grants(workbench_grants: Any) -> dict[str, Any]:
    """Normalize a grant mapping or EmployeeEntitlement-like object."""
    if isinstance(workbench_grants, Mapping):
        return dict(workbench_grants)
    # Support EmployeeEntitlement objects without coupling imports circularly.
    if hasattr(workbench_grants, "actor") and hasattr(workbench_grants, "allowed"):
        actor = getattr(workbench_grants, "actor", None)
        if not getattr(workbench_grants, "allowed", False) or actor is None:
            return {"denied": True, "denied_reason": getattr(workbench_grants, "reason", "entitlement_denied")}
        principals = frozenset(getattr(actor, "principals", ()))
        clearance = getattr(actor, "clearance", "internal")
        markings = frozenset(getattr(workbench_grants, "markings", ()))
        if getattr(workbench_grants, "qc_document_reader", False):
            markings |= {"quality_controlled"}
        return {
            "principals": principals,
            "clearance": clearance,
            "markings": markings,
            "tools": getattr(workbench_grants, "tools", None),
            "write_systems": getattr(workbench_grants, "write_systems", ()),
            "hidden_views": getattr(workbench_grants, "hidden_views", ()),
            "sso_claims_valid": True,
        }
    raise PortalRbacError("workbench_grants_invalid")


def effective_policy(
    level: int | str,
    workbench_grants: Mapping[str, Any] | Any,
    department: str | None = None,
    *,
    sso_claims: Mapping[str, Any] | None = None,
) -> EffectivePolicy:
    """Compute the fail-closed effective capability matrix for ``level`` intersected
    with ``workbench_grants``.

    Never widens beyond Workbench's own ACL/door grants, markings, clearance, or
    people exclusion.
    """
    lvl = parse_level(level)
    profile = LEVEL_PROFILES[lvl]
    grants = _extract_grants(workbench_grants)

    dept_label = department.strip() if isinstance(department, str) and department.strip() else None
    raw_depts: list[str] = []
    if dept_label:
        raw_depts.append(dept_label)
    if isinstance(grants.get("department"), str) and grants["department"].strip():
        raw_depts.append(grants["department"].strip())
    raw_depts.extend(_str_set(grants.get("departments")))
    dept_codes = normalize_department_codes(raw_depts)

    # People exclusion always wins, even for Level 5.
    if grants.get("people_exclusion_ok") is False:
        return _deny_policy(
            profile, dept_label, dept_codes, "people_exclusion_unavailable",
            sso_claims_valid=False,
        )
    if grants.get("excluded_person") is True:
        return _deny_policy(
            profile, dept_label, dept_codes, "people_excluded",
            sso_claims_valid=False,
        )

    # SSO claims validation (fail closed).
    sso_valid = True
    if sso_claims is not None:
        sso_valid, claim_errors = validate_sso_claims(sso_claims, expected_level=lvl)
        if not sso_valid:
            return _deny_policy(
                profile, dept_label, dept_codes, claim_errors[0],
                sso_claims_valid=False,
            )
    elif grants.get("sso_claims_valid") is False:
        return _deny_policy(
            profile, dept_label, dept_codes, "sso_claims_invalid",
            sso_claims_valid=False,
        )

    if grants.get("denied") is True:
        reason = str(grants.get("denied_reason") or "workbench_grant_denied")
        return _deny_policy(profile, dept_label, dept_codes, reason, sso_claims_valid=sso_valid)

    # Intersect principals and strip any service/agent principals (employees only).
    raw_principals = _str_set(grants.get("principals"))
    if any(p.startswith(_AGENT_PREFIXES) for p in raw_principals):
        return _deny_policy(
            profile, dept_label, dept_codes, "agent_principal_refused",
            sso_claims_valid=sso_valid,
        )
    principals = raw_principals

    # Clearance: strict lower bound of level cap and Workbench grant clearance.
    raw_clearance = grants.get("clearance")
    if raw_clearance is None:
        clearance = _min_clearance(profile.clearance_cap, "internal")
    elif isinstance(raw_clearance, str) and raw_clearance in LEVELS:
        clearance = _min_clearance(profile.clearance_cap, raw_clearance)
    else:
        raise PortalRbacError("invalid_clearance")

    # Markings: strict intersection of level ceiling and Workbench markings.
    granted_markings = _str_set(grants.get("markings"))
    markings = profile.allowed_markings & granted_markings

    # Tools: strict intersection. Missing or empty tools grant -> fail closed (empty).
    if "tools" in grants and grants["tools"] is not None:
        granted_tools = _str_set(grants["tools"])
        tools = profile.tools & granted_tools
    else:
        tools = frozenset()

    # Write systems: strict intersection, further scoped by department for L1-L4.
    granted_writes = _str_set(grants.get("write_systems"))
    level_writes = profile.write_systems
    if profile.department_scoped_writes and dept_codes:
        dept_allowed_writes: set[str] = set()
        for code in dept_codes:
            dept_allowed_writes.update(DEPARTMENT_WRITE_SYSTEMS.get(code, frozenset()))
        level_writes = level_writes & frozenset(dept_allowed_writes)
    write_systems = level_writes & granted_writes
    # Never expose write systems if the caller has no write-prep/draft tool granted.
    if write_systems and not (tools & {"assist.prepare_write", "assist.approve"}):
        write_systems = frozenset()

    # Domain records: level base domains (+ department domains for L3+) intersected
    # with Workbench-granted domains when specified.
    level_domains = set(profile.base_domains)
    if lvl >= 3 and dept_codes:
        for code in dept_codes:
            level_domains.update(DEPARTMENT_DOMAINS.get(code, frozenset()))
    if "domains" in grants and grants["domains"] is not None:
        domain_records = frozenset(level_domains) & _str_set(grants["domains"])
    elif principals or tools:
        domain_records = frozenset(level_domains)
    else:
        domain_records = frozenset()

    # Hidden views: monotonic union (never reveals a view hidden by either side).
    granted_hidden = _str_set(grants.get("hidden_views"))
    hidden_views = set(profile.hidden_views | granted_hidden)
    if "finance" not in markings and lvl < 5:
        hidden_views.update({"finance.gl_raw", "finance.ap_ar", "finance.margins"})
    if "purchasing_prices" not in markings and lvl < 4:
        hidden_views.add("purchasing.prices")
    if "quality_controlled" not in markings and lvl < 5:
        hidden_views.add("quality.controlled")

    # Financial mask strengthens when finance marking is absent.
    financial_mask = profile.financial_mask
    if financial_mask in ("granted_only", "masked_unless_granted") and "finance" not in markings:
        financial_mask = "masked"

    allowed = bool(tools or principals)
    denied_reason = None if allowed else "no_workbench_grants"
    return EffectivePolicy(
        level=profile.level,
        level_code=profile.level_code,
        role_label=profile.role_label,
        department=dept_label,
        department_codes=dept_codes,
        tools=tools,
        write_systems=write_systems,
        two_step_write_required=True,
        hidden_views=frozenset(hidden_views),
        clearance=clearance,
        markings=markings,
        principals=principals,
        domain_records=domain_records,
        financial_mask=financial_mask,
        people_exclusion_enforced=True,
        sso_claims_valid=sso_valid,
        allowed=allowed,
        denied_reason=denied_reason,
    )


def diagnose_entitlement_gap(
    *,
    portal_level: int | str | None,
    portal_department_ids: Iterable[str] = (),
    portal_access_scopes: Iterable[Mapping[str, Any]] = (),
    entra_department: str | None = None,
    held_principals: Iterable[str] = (),
    held_clearance: str = "internal",
    required_clearance: str = "confidential",
    required_level: int | str = 3,
) -> list[str]:
    """Return structured gap codes explaining why an employee is blocked or under-scoped."""
    gaps: list[str] = []
    req_lvl = parse_level(required_level)
    if portal_level is None:
        gaps.append("portal_access_level_missing")
    else:
        try:
            cur_lvl = parse_level(portal_level)
        except PortalRbacError:
            gaps.append("portal_access_level_invalid")
        else:
            if cur_lvl < req_lvl:
                gaps.append(f"portal_level_below_required:L{cur_lvl}<L{req_lvl}")
    if not list(portal_department_ids):
        gaps.append("portal_department_ids_empty")
    if not list(portal_access_scopes):
        gaps.append("portal_access_scopes_empty")
    if entra_department and not normalize_department_codes(entra_department):
        gaps.append("entra_department_unmapped")
    staff_principals = [p for p in held_principals if isinstance(p, str) and p.startswith("staff:")]
    if not staff_principals:
        gaps.append("no_staff_principals_held")
    if held_clearance in LEVELS and required_clearance in LEVELS:
        if LEVELS[held_clearance] < LEVELS[required_clearance]:
            gaps.append(f"clearance_below_audience:{held_clearance}<{required_clearance}")
    return gaps


__all__ = [
    "ALL_MARKINGS",
    "ALL_VIEWS",
    "CANONICAL_DEPARTMENTS",
    "DEPARTMENT_ALIASES",
    "DEPARTMENT_DATA_KEYS",
    "DEPARTMENT_DOMAINS",
    "DEPARTMENT_WRITE_SYSTEMS",
    "EffectivePolicy",
    "LEVEL_PROFILES",
    "LevelProfile",
    "POLICY_SCHEMA",
    "PortalRbacError",
    "diagnose_entitlement_gap",
    "effective_policy",
    "normalize_department_codes",
    "parse_level",
    "validate_sso_claims",
]
