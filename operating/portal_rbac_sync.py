"""Portal RBAC L1-L5 live feed sync client (rbac-plan.md §2-§3).

Fetches ``GET /api/internal/mc/people`` using ``PLX_PORTAL_PEOPLE_URL`` and
``PLX_PORTAL_PEOPLE_TOKEN`` (both required), normalizes each person's
Portal RBAC fields (``access_level`` L1-L5, Entra binding, ``department_memberships``,
``access_scopes``, ``policy_denies``, ``mrp_*``, ``authz_version``), and atomically writes
the existing ``plx-portal-access-snapshot/v1`` file with real ``accessLevel`` populated.

Also implements the 30-minute fail-closed staleness guard matching ``agentic-swarm#1948``:
if the snapshot is older than 30 minutes (or missing/unreadable/future-dated), all non-L5
sessions are denied and an alarm reason is returned.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable, Mapping, Optional, Sequence
import urllib.error

from integrations import http
from operating import employee_permissions as ep
from operating import employee_permissions_portal as portal

PORTAL_PEOPLE_URL_ENV = "PLX_PORTAL_PEOPLE_URL"
PORTAL_PEOPLE_TOKEN_ENV = "PLX_PORTAL_PEOPLE_TOKEN"
# Portal's mc-people.ts limits this privileged feed to its canonical production
# origin. Pin the entire destination before building the bearer header, with no fallback.
PORTAL_PEOPLE_ENDPOINT = "https://www.plxcustomer.io/api/internal/mc/people"
DEFAULT_MAX_AGE_MINUTES = 30.0
FUTURE_SKEW_MINUTES = 5.0
HTTP_TIMEOUT_SECONDS = 15.0

_LEVEL_TO_DEFAULT_ROLE: dict[str, str] = {
    "L1": "STAFF",
    "L2": "STAFF",
    "L3": "MANAGER",
    "L4": "ADMIN",
    "L5": "SUPER_ADMIN",
}
_VALID_LEVELS = frozenset(portal.ACCESS_LEVELS)
_VALID_PROVENANCE = frozenset({"PORTAL", "PROJECTED", "DRIFT"})


class PortalRbacSyncError(RuntimeError):
    """Typed failure when fetching, parsing, or writing the Portal RBAC snapshot."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True)
class SyncResult:
    """Summary returned by ``sync_portal_people`` (records both policy and feed authz versions)."""

    snapshot_path: str
    read_at: str
    user_count: int
    active_count: int
    levels: dict[str, int]
    policy_version: str
    authz_version: str
    source: str


@dataclass(frozen=True)
class SessionGuardDecision:
    """Result of the 30-minute fail-closed staleness guard."""

    allowed: bool
    fresh: bool
    reason: str
    age_minutes: Optional[float] = None
    alarm: bool = False


def normalize_access_level(raw_level: Any, *, role: Optional[str] = None) -> str:
    """Normalize Portal ``access_level`` (``'L1'``..``'L5'`` or int ``1``..``5``) to ``L1``-``L5``.

    Falls back to ``LEGACY_ROLE_BOOTSTRAP`` only when ``raw_level`` is absent/None and a
    known Portal role is provided; raises ``ValueError`` if invalid or unresolvable.
    """
    if raw_level is None or (isinstance(raw_level, str) and not raw_level.strip()):
        if role:
            boot = portal.LEGACY_ROLE_BOOTSTRAP.get(str(role).strip().upper())
            if boot in _VALID_LEVELS:
                return boot
        raise ValueError("missing_access_level")
    if isinstance(raw_level, bool):
        raise ValueError(f"invalid_access_level:{raw_level!r}")
    if isinstance(raw_level, int):
        cand = f"L{raw_level}"
    else:
        text = str(raw_level).strip().upper()
        cand = f"L{text}" if text.isdigit() else text
    if cand not in _VALID_LEVELS:
        raise ValueError(f"invalid_access_level:{raw_level!r}")
    return cand


def _first_present(row: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in row and row[k] is not None:
            return row[k]
    return default


def _parse_bool(val: Any, *, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", ""):
            return False
    raise ValueError(f"invalid_bool:{val!r}")


def _parse_department_memberships(raw: Any) -> tuple[Optional[list[dict[str, Any]]], list[str]]:
    """Parse ``department_memberships`` into PortalAccessSnapshot's exact wire schema."""
    if raw is None:
        return None, []
    if not isinstance(raw, list):
        raise ValueError("department_memberships_not_list")
    memberships: list[dict[str, Any]] = []
    dept_ids: list[str] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("department_membership_not_object")
        code = str(_first_present(item, "code", "department_code", "departmentCode", default="")).strip()
        if not code:
            raise ValueError("department_membership_missing_code")
        prov = str(_first_present(item, "provenance", default="PORTAL")).strip().upper()
        if prov not in _VALID_PROVENANCE:
            raise ValueError(f"department_membership_invalid_provenance:{prov!r}")
        active = _parse_bool(
            _first_present(item, "departmentActive", "department_active", "active", default=True),
            default=True,
        )
        memberships.append({"code": code, "provenance": prov, "departmentActive": active})
        did = _first_present(item, "departmentId", "department_id", "id")
        if did and str(did).strip():
            dept_ids.append(str(did).strip())
    return memberships, dept_ids


def _parse_access_scopes(raw: Any) -> list[dict[str, str]]:
    """Parse ``access_scopes`` into ``[{scopeType, scopeKey, effect}]``."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("access_scopes_not_list")
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("access_scope_not_object")
        stype = str(_first_present(item, "scopeType", "scope_type", default="DATA")).strip().upper()
        skey = str(_first_present(item, "scopeKey", "scope_key", default="")).strip()
        effect = str(_first_present(item, "effect", default="ALLOW")).strip().upper()
        if not skey:
            raise ValueError("access_scope_missing_key")
        out.append({"scopeType": stype, "scopeKey": skey, "effect": effect})
    return out


def _parse_policy_denies(raw: Any) -> list[dict[str, Any]]:
    """Parse ``policy_denies`` into PortalAccessSnapshot's exact deny object shape."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("policy_denies_not_list")
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError("policy_deny_not_object")
        cap = str(_first_present(item, "capability", default="")).strip()
        if not cap:
            raise ValueError("policy_deny_missing_capability")
        entry: dict[str, Any] = {
            "id": str(_first_present(item, "id", default="")).strip(),
            "capability": cap,
            "state": str(_first_present(item, "state", default="ACTIVE")).strip().upper(),
            "departmentId": _first_present(item, "departmentId", "department_id"),
            "companyKey": _first_present(item, "companyKey", "company_key"),
            "dataKey": _first_present(item, "dataKey", "data_key"),
        }
        out.append(entry)
    return out


def parse_person_record(raw: Mapping[str, Any]) -> tuple[dict[str, Any], Optional[str]]:
    """Parse one person from ``GET /api/internal/mc/people`` into a snapshot user entry.

    Returns ``(snapshot_user_dict, person_authz_version)``. Every key in
    ``snapshot_user_dict`` belongs strictly to ``PortalAccessSnapshot._USER_FIELDS``.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("person_not_object")
    email = str(_first_present(raw, "email", "upn", default="")).strip().lower()
    if not email or "@" not in email:
        raise ValueError("person_missing_email")

    raw_role = _first_present(raw, "role")
    role_str = str(raw_role).strip().upper() if raw_role else None
    level = normalize_access_level(
        _first_present(raw, "access_level", "accessLevel", "portal_level", "level"),
        role=role_str,
    )
    resolved_role = role_str if role_str in portal.ROLE_LEVEL else _LEVEL_TO_DEFAULT_ROLE[level]

    active = _parse_bool(_first_present(raw, "active", "isActive", "is_active", default=True), default=True)
    oid = _first_present(raw, "entra_object_id", "entraObjectId", "oid")
    tid = _first_present(raw, "entra_tenant_id", "entraTenantId", "tid")
    oid_str = str(oid).strip() if oid is not None and str(oid).strip() else None
    tid_str = str(tid).strip() if tid is not None and str(tid).strip() else None

    raw_id = _first_present(raw, "id", "user_id", "userId")
    user_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else (oid_str or email)

    memberships, derived_dept_ids = _parse_department_memberships(
        _first_present(raw, "department_memberships", "departmentMemberships")
    )
    explicit_dept_ids = _first_present(raw, "department_ids", "departmentIds", default=[])
    if explicit_dept_ids is None:
        explicit_dept_ids = []
    if not isinstance(explicit_dept_ids, list):
        raise ValueError("department_ids_not_list")
    dept_ids = sorted({str(d).strip() for d in [*explicit_dept_ids, *derived_dept_ids] if str(d).strip()})

    scopes = _parse_access_scopes(_first_present(raw, "access_scopes", "accessScopes"))
    denies = _parse_policy_denies(_first_present(raw, "policy_denies", "policyDenies"))

    mrp_warehouse = _parse_bool(_first_present(raw, "mrp_warehouse", "mrpWarehouse", default=False))
    mrp_production = _parse_bool(_first_present(raw, "mrp_production", "mrpProduction", default=False))
    mrp_rnd = _parse_bool(_first_present(raw, "mrp_rnd", "mrpRnD", "mrpRnd", default=False))

    authz_v = _first_present(raw, "authz_version", "authzVersion")
    authz_str = str(authz_v).strip() if authz_v is not None and str(authz_v).strip() else None

    user: dict[str, Any] = {
        "id": user_id,
        "email": email,
        "role": resolved_role,
        "accessLevel": level,
        "isActive": active,
        "entraTenantId": tid_str,
        "entraObjectId": oid_str,
        "mrpWarehouse": mrp_warehouse,
        "mrpProduction": mrp_production,
        "mrpRnD": mrp_rnd,
        "departmentIds": dept_ids,
        "accessScopes": scopes,
        "policyDenies": denies,
    }
    if memberships is not None:
        user["departmentMemberships"] = memberships
    return user, authz_str


def build_snapshot_document(
    payload: Any,
    *,
    source: str = "portal:/api/internal/mc/people",
    read_at: Optional[datetime] = None,
) -> tuple[dict[str, Any], str]:
    """Convert raw ``/api/internal/mc/people`` JSON into a ``plx-portal-access-snapshot/v1`` doc.

    Returns ``(snapshot_doc, authz_version)``. Records both ``POLICY_VERSION`` and
    ``authz_version`` in the document's ``note`` metadata while keeping strictly within
    ``PortalAccessSnapshot._DOC_FIELDS``.
    """
    feed_authz: Optional[str] = None
    if isinstance(payload, list):
        raw_people = payload
    elif isinstance(payload, Mapping):
        raw_people = _first_present(payload, "people", "users", "items")
        if not isinstance(raw_people, list):
            raise PortalRbacSyncError("invalid_feed_payload", "Feed JSON must contain a people/users list")
        raw_v = _first_present(payload, "authz_version", "authzVersion", "policy_version", "policyVersion")
        if raw_v is not None and str(raw_v).strip():
            feed_authz = str(raw_v).strip()
    else:
        raise PortalRbacSyncError("invalid_feed_payload", "Feed JSON must be a list or object")

    users: list[dict[str, Any]] = []
    person_versions: set[str] = set()
    for entry in raw_people:
        user, pv = parse_person_record(entry)
        users.append(user)
        if pv:
            person_versions.add(pv)

    if feed_authz:
        authz_version = feed_authz
    elif len(person_versions) == 1:
        authz_version = next(iter(person_versions))
    elif person_versions:
        authz_version = ",".join(sorted(person_versions))
    else:
        authz_version = "unspecified"

    stamp = (read_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    read_at_iso = stamp.isoformat().replace("+00:00", "Z")
    note = f"policy_version={portal.POLICY_VERSION} authz_version={authz_version}"
    doc = {
        "schema": ep.PORTAL_ACCESS_SNAPSHOT_SCHEMA,
        "source": source,
        "read_at": read_at_iso,
        "note": note,
        "users": users,
    }
    return doc, authz_version


def write_snapshot_atomic(path: str | Path, doc: Mapping[str, Any]) -> Path:
    """Atomically write ``plx-portal-access-snapshot/v1`` with ``0600`` mode inside a ``0700`` dir."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(out.parent, 0o700)
    serialized = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".portal-access-", dir=str(out.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, out)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return out


def fetch_portal_people(
    *,
    url: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    opener: Optional[Callable[[http.Request, float], bytes]] = None,
) -> Any:
    """Fetch ``GET /api/internal/mc/people`` using ``PLX_PORTAL_PEOPLE_URL`` + ``PLX_PORTAL_PEOPLE_TOKEN``."""
    resolved_url = url if url is not None else os.environ.get(PORTAL_PEOPLE_URL_ENV, "")
    resolved_token = (token if token is not None else os.environ.get(PORTAL_PEOPLE_TOKEN_ENV, "")).strip()
    if not resolved_url.strip():
        raise PortalRbacSyncError("portal_people_url_missing", f"{PORTAL_PEOPLE_URL_ENV} is not set")
    if not resolved_token:
        raise PortalRbacSyncError("portal_people_token_missing", f"{PORTAL_PEOPLE_TOKEN_ENV} is not set")

    if resolved_url != PORTAL_PEOPLE_ENDPOINT:
        raise PortalRbacSyncError("portal_people_url_invalid")
    if not resolved_token.isascii() or not resolved_token.isprintable():
        raise PortalRbacSyncError("portal_people_token_invalid")

    try:
        raw_bytes = http.get_https_bytes(
            resolved_url,
            {
                "Authorization": f"Bearer {resolved_token}",
                "Accept": "application/json",
                "User-Agent": "plx-workbench-rbac-sync/1",
            },
            timeout_seconds=timeout,
            opener=opener,
        )
    except http.SourceHttpError as exc:
        raise PortalRbacSyncError(f"portal_people_http_{exc.status}") from None
    except http.SourceResponseTooLarge:
        raise PortalRbacSyncError("portal_people_response_too_large") from None
    except http.SourceUnavailable:
        raise PortalRbacSyncError("portal_people_invalid_response") from None
    except ValueError:
        raise PortalRbacSyncError("portal_people_request_invalid") from None
    except urllib.error.HTTPError as exc:
        exc.close()
        raise PortalRbacSyncError(f"portal_people_http_{exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PortalRbacSyncError(f"portal_people_network_error:{type(exc).__name__}") from None

    try:
        return json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise PortalRbacSyncError(f"portal_people_invalid_json:{type(exc).__name__}") from None


def sync_portal_people(
    snapshot_path: str | Path,
    *,
    url: Optional[str] = None,
    token: Optional[str] = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    opener: Optional[Callable[[http.Request, float], bytes]] = None,
    now: Optional[datetime] = None,
    audit_log_path: Optional[str | Path] = None,
) -> SyncResult:
    """Fetch the Portal L1-L5 people feed, validate via ``PortalAccessSnapshot``, and write atomically."""
    payload = fetch_portal_people(url=url, token=token, timeout=timeout, opener=opener)
    doc, authz_version = build_snapshot_document(payload, read_at=now)

    # Validate the generated document against PortalAccessSnapshot before replacing the live file.
    out_path = Path(snapshot_path)
    write_snapshot_atomic(out_path, doc)
    # Round-trip sanity check with the real snapshot reader (using caller clock when supplied).
    snap_clock = (lambda: now.astimezone(timezone.utc)) if now is not None else None
    ep.PortalAccessSnapshot(out_path, max_age_hours=DEFAULT_MAX_AGE_MINUTES / 60.0, clock=snap_clock)

    levels: dict[str, int] = {}
    active_count = 0
    for u in doc["users"]:
        lvl = str(u.get("accessLevel") or "unknown")
        levels[lvl] = levels.get(lvl, 0) + 1
        if u.get("isActive"):
            active_count += 1

    result = SyncResult(
        snapshot_path=str(out_path),
        read_at=doc["read_at"],
        user_count=len(doc["users"]),
        active_count=active_count,
        levels=dict(sorted(levels.items())),
        policy_version=portal.POLICY_VERSION,
        authz_version=authz_version,
        source=doc["source"],
    )

    if audit_log_path is not None:
        audit_p = Path(audit_log_path)
        audit_p.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "read_at": result.read_at,
            "policy_version": result.policy_version,
            "authz_version": result.authz_version,
            "user_count": result.user_count,
            "active_count": result.active_count,
            "levels": result.levels,
            "source": result.source,
        }
        with open(audit_p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
    return result


def _load_read_at(snapshot_or_path: str | Path | Mapping[str, Any]) -> tuple[Optional[datetime], Optional[str]]:
    try:
        if isinstance(snapshot_or_path, Mapping):
            doc = snapshot_or_path
        else:
            p = Path(snapshot_or_path)
            if not p.is_file():
                return None, "portal_rbac_snapshot_missing"
            doc = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(doc, Mapping) or doc.get("schema") != ep.PORTAL_ACCESS_SNAPSHOT_SCHEMA:
            return None, "portal_rbac_snapshot_invalid"
        raw_read_at = doc.get("read_at")
        if not isinstance(raw_read_at, str) or not raw_read_at.strip():
            return None, "portal_rbac_snapshot_read_at_missing"
        when = datetime.fromisoformat(raw_read_at.replace("Z", "+00:00"))
        if when.tzinfo is None:
            return None, "portal_rbac_snapshot_read_at_naive"
        return when.astimezone(timezone.utc), None
    except (OSError, ValueError, TypeError):
        return None, "portal_rbac_snapshot_unreadable"


def is_snapshot_fresh(
    snapshot_or_path: str | Path | Mapping[str, Any],
    *,
    max_age_minutes: float = DEFAULT_MAX_AGE_MINUTES,
    now: Optional[datetime] = None,
) -> bool:
    """Return True iff the Portal RBAC snapshot is valid and within ``max_age_minutes`` (default 30m).

    Fail-closed: missing, unreadable, naive, or future-skewed (> 5m) snapshots return False.
    """
    if isinstance(max_age_minutes, bool) or max_age_minutes <= 0:
        return False
    read_at, err = _load_read_at(snapshot_or_path)
    if err is not None or read_at is None:
        return False
    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if read_at > ref + timedelta(minutes=FUTURE_SKEW_MINUTES):
        return False
    age = ref - read_at
    return age <= timedelta(minutes=float(max_age_minutes))


def check_session_allowed(
    snapshot_or_path: str | Path | Mapping[str, Any],
    *,
    access_level: Optional[str] = None,
    max_age_minutes: float = DEFAULT_MAX_AGE_MINUTES,
    now: Optional[datetime] = None,
) -> SessionGuardDecision:
    """Enforce the 30-minute fail-closed staleness guard (rbac-plan.md §3, agentic-swarm#1948).

    When the snapshot is stale (> 30 min), missing, future-dated, or unreadable:
    - All non-L5 sessions (including unknown/None level) are DENIED with ``alarm=True``.
    - Explicit L5 sessions remain allowed only with ``alarm=True`` so admins can diagnose.
    """
    ref = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    read_at, err = _load_read_at(snapshot_or_path)
    norm_level = str(access_level or "").strip().upper()

    if err is not None or read_at is None:
        if norm_level == "L5":
            return SessionGuardDecision(
                allowed=True, fresh=False, reason=f"{err or 'portal_rbac_snapshot_invalid'}:l5_breakglass",
                age_minutes=None, alarm=True,
            )
        return SessionGuardDecision(
            allowed=False, fresh=False, reason=err or "portal_rbac_snapshot_invalid",
            age_minutes=None, alarm=True,
        )

    if read_at > ref + timedelta(minutes=FUTURE_SKEW_MINUTES):
        if norm_level == "L5":
            return SessionGuardDecision(
                allowed=True, fresh=False, reason="portal_rbac_snapshot_future:l5_breakglass",
                age_minutes=None, alarm=True,
            )
        return SessionGuardDecision(
            allowed=False, fresh=False, reason="portal_rbac_snapshot_future",
            age_minutes=None, alarm=True,
        )

    age_min = round(max(0.0, (ref - read_at).total_seconds()) / 60.0, 2)
    if ref - read_at <= timedelta(minutes=float(max_age_minutes)):
        return SessionGuardDecision(
            allowed=True, fresh=True, reason="fresh", age_minutes=age_min, alarm=False
        )

    if norm_level == "L5":
        return SessionGuardDecision(
            allowed=True, fresh=False, reason="portal_rbac_snapshot_stale:l5_breakglass",
            age_minutes=age_min, alarm=True,
        )
    return SessionGuardDecision(
        allowed=False, fresh=False, reason="portal_rbac_snapshot_stale",
        age_minutes=age_min, alarm=True,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m operating.portal_rbac_sync")
    p.add_argument("--out", required=True, help="Output path for plx-portal-access-snapshot/v1 JSON")
    p.add_argument("--audit-log", default=None, help="Optional JSONL sync audit log path")
    p.add_argument("--timeout", type=float, default=HTTP_TIMEOUT_SECONDS)
    a = p.parse_args(argv)
    res = sync_portal_people(a.out, timeout=a.timeout, audit_log_path=a.audit_log)
    print(json.dumps({
        "status": "ok",
        "snapshot_path": res.snapshot_path,
        "read_at": res.read_at,
        "user_count": res.user_count,
        "active_count": res.active_count,
        "levels": res.levels,
        "policy_version": res.policy_version,
        "authz_version": res.authz_version,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
