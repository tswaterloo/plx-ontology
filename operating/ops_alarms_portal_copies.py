"""The Portal's permission data the Workbench uses (``operating.ops_alarms``, high; owner 12-10).

* ``portal_departments``: the Portal's department catalogue (``app_department`` in the source
  mirror, ``operating.portal_departments``) reads, and every active staff member's Entra
  department (``biz.staff.department``, the directory as captured) names a Portal department
  or a Portal alias. An unknown or ambiguous department is a breach (warning) naming it and
  how many people hold it; an unreadable catalogue is high: those people get no department code, so no restricted-file or QC
  clearance, until the Portal adds the department or the directory is corrected.
* ``portal_copies``: what the Portal keeps only in code, and the Workbench therefore pins
  (the roster aliases in ``portal_departments.ALIASES``, ``RESTRICTED_CLASS_READERS`` and
  ``QC_READER_DEPARTMENTS`` in ``doc_metadata_taxonomy``, the role matrix, capability
  registry, bootstrap levels, data keys and policy version in
  ``employee_permissions_portal``), compared **by value** with the same declarations in the
  Portal's newest fetched commit (``origin/<branch>`` of the host's read-only Portal clone).
  Any difference is a breach naming the declaration; a declaration that no longer parses is
  a breach too (never read as unchanged). The clone is only read (``git show``, ``git
  rev-parse``); a missing clone or one not fetched for ``FETCH_STALE_HOURS`` is a breach.

Each extractor reads one declaration's literal (the Portal's own syntax for that block) and
the unit tests run the same extractors against the pinned Portal commits, so the pins and
the alarm share one definition.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Mapping, Optional, Sequence

from .ops_health import Check, _check

DEPARTMENTS = "portal_departments"
COPIES = "portal_copies"
LABELS = {DEPARTMENTS: "Staff departments the Portal knows",
          COPIES: "Portal permission rules the Workbench pins"}
NAMED = 8
REPO = "plx-customer-portal"
CHECKOUT_ENV = "PLX_DRIFT_CHECKOUT_PLX_CUSTOMER_PORTAL"
# the host's read-only Portal clone (kept fetched by the MC agents), under the state dir
STATE_CHECKOUT = Path("mc-agents") / "repos" / REPO
FETCH_STALE_HOURS = 72.0
PINS = Path(__file__).resolve().parent.parent / "devloop" / "upstream-pins.json"


class Unparsed(ValueError):
    """A Portal declaration this extractor could not read (the alarm says so)."""


# ------------------------------------------------------------------ extractors (TS literals)

def _block(source: str, start: str, end: str) -> str:
    if start not in source:
        raise Unparsed(f"{start!r} not found")
    tail = source.split(start, 1)[1]
    if end not in tail:
        raise Unparsed(f"end of {start!r} not found")
    return tail.split(end, 1)[0]


def _object_literal(source: str, name: str) -> str:
    """The text inside ``<name> ... = { ... }`` (brace-balanced, strings skipped)."""
    match = re.search(r"\b" + re.escape(name) + r"\b[^=\n]*(?:\n[^=\n]*)*?=\s*\{", source)
    if match is None:
        raise Unparsed(f"{name} not found")
    depth, i, quote = 1, match.end(), None
    while i < len(source):
        ch = source[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'`":
            quote = ch
        elif ch == "/" and source[i:i + 2] == "//":
            i = source.find("\n", i)
            if i < 0:
                break
            continue
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[match.end():i]
        i += 1
    raise Unparsed(f"{name} is not closed")


def roster_aliases(source: str) -> dict[str, Optional[str]]:
    """rbac-v014-staff-mapping.ts ``ROSTER_DEPT_ALIASES`` with its ``...DEPT_ALIASES`` spread,
    in JavaScript order (a later key wins)."""
    def entries(name: str, seen: frozenset[str] = frozenset()) -> dict[str, Optional[str]]:
        if name in seen:
            raise Unparsed(f"{name} spreads itself")
        out: dict[str, Optional[str]] = {}
        for line in _object_literal(source, name).splitlines():
            line = re.sub(r"//.*$", "", line).strip()
            if not line:
                continue
            spread = re.fullmatch(r"\.\.\.(\w+),?", line)
            if spread:
                out.update(entries(spread.group(1), seen | {name}))
                continue
            item = re.fullmatch(r'(?:"([^"]+)"|(\w+))\s*:\s*(?:"([^"]*)"|(null))\s*,?', line)
            if item is None:
                raise Unparsed(f"{name}: unread line {line[:60]!r}")
            out[item.group(1) or item.group(2)] = None if item.group(4) else item.group(3)
        return out
    return entries("ROSTER_DEPT_ALIASES")


def restricted_class_readers(source: str) -> dict[str, tuple[str, ...]]:
    """file-clearance.ts ``RESTRICTED_CLASS_READERS``."""
    body = _object_literal(source, "RESTRICTED_CLASS_READERS")
    found = {cls: tuple(re.findall(r'"([^"]+)"', codes))
             for cls, codes in re.findall(r"(\w+)\s*:\s*\[([^\]]*)\]", body)}
    if not found:
        raise Unparsed("RESTRICTED_CLASS_READERS is empty")
    return found


def qc_reader_departments(source: str) -> tuple[str, ...]:
    """qc-document-categories.ts ``QC_DOCUMENT_DEPARTMENT_CODES``."""
    match = re.search(r"QC_DOCUMENT_DEPARTMENT_CODES[^=]*=\s*\[([^\]]*)\]", source)
    if match is None:
        raise Unparsed("QC_DOCUMENT_DEPARTMENT_CODES not found")
    return tuple(re.findall(r'"([^"]+)"', match.group(1)))


def role_permissions(source: str) -> dict[str, frozenset[str]]:
    """roles.ts ``ROLE_PERMISSIONS`` (``...Object.values(PERMISSIONS)``: every permission)."""
    every = frozenset(permissions(source))
    block = _block(source, "const ROLE_PERMISSIONS", "\n};")
    found: dict[str, frozenset[str]] = {}
    for role, body in re.findall(r"\n  (\w+): new Set\(\[(.*?)\]\)", block, re.S):
        body = re.sub(r"//[^\n]*", "", body)
        found[role] = (every if "Object.values(PERMISSIONS)" in body
                       else frozenset(re.findall(r"PERMISSIONS\.(\w+)", body)))
    if not found:
        raise Unparsed("ROLE_PERMISSIONS is empty")
    return found


def permissions(source: str) -> tuple[str, ...]:
    """roles.ts ``PERMISSIONS``, in declaration order."""
    body = _block(source, "export const PERMISSIONS", "} as const")
    return tuple(re.findall(r'^  (\w+): "\1",$', body, re.M))


def role_levels(source: str) -> dict[str, int]:
    """roles.ts ``ROLE_LEVEL``."""
    body = _block(source, "const ROLE_LEVEL", "};")
    return {k: int(v) for k, v in re.findall(r"^  (\w+): (\d+),$", body, re.M)}


_PRESETS = {"OWNED_SCOPES": (False, True, True, True), "SCOPED": (True, True, True, False),
            "GLOBAL": (False, False, False, False)}


def capability_registry(source: str) -> dict[str, tuple[str, tuple[bool, ...], bool]]:
    """rbac-policy.ts ``CAPABILITY_REGISTRY``: name -> (level, (department, company, data,
    owner) scopes, elevatable)."""
    for preset, flags in _PRESETS.items():
        body = _block(source, f"const {preset} = {{", "}")
        if tuple(v == "true" for v in re.findall(r": (true|false)", body)) != flags:
            raise Unparsed(f"scope preset {preset} changed")
    found = {}
    for name, level, preset, no_elevate in re.findall(
            r"^  (\w+): capability\(\"(L\d)\", (\w+)(, false)?\),$", source, re.M):
        if preset not in _PRESETS:
            raise Unparsed(f"{name}: unknown scope preset {preset}")
        found[name] = (level, _PRESETS[preset], not no_elevate)
    if not found:
        raise Unparsed("CAPABILITY_REGISTRY is empty")
    return found


def bootstrap_levels(source: str) -> dict[str, str]:
    """rbac-policy.ts ``LEGACY_ROLE_BOOTSTRAP``."""
    body = _block(source, "LEGACY_ROLE_BOOTSTRAP", "} as const")
    return dict(re.findall(r'^  (\w+): "(L\d)",$', body, re.M))


def policy_version(source: str) -> str:
    match = re.search(r'export const POLICY_VERSION = "([^"]+)"', source)
    if match is None:
        raise Unparsed("POLICY_VERSION not found")
    return match.group(1)


def access_levels(source: str) -> tuple[str, ...]:
    match = re.search(r"export const ACCESS_LEVELS = \[([^\]]*)\]", source)
    if match is None:
        raise Unparsed("ACCESS_LEVELS not found")
    return tuple(re.findall(r'"([^"]+)"', match.group(1)))


def data_keys(registry: str, policy: str) -> frozenset[str]:
    """data-key-registry.ts ``RBAC_DATA_KEYS`` values (``USER_ADMIN_DATA_KEY`` from
    rbac-policy.ts)."""
    body = _block(registry, "export const RBAC_DATA_KEYS", "} as const")
    keys = set(re.findall(r': "([a-z.-]+)",', body))
    if "USER_ADMIN_DATA_KEY" in body:
        match = re.search(r'export const USER_ADMIN_DATA_KEY = "([^"]+)"', policy)
        if match is None:
            raise Unparsed("USER_ADMIN_DATA_KEY not found")
        keys.add(match.group(1))
    return frozenset(keys)


# ------------------------------------------------------------------ what the Workbench pins

AUTH = "portal/src/lib/auth/"
ROLES_TS, POLICY_TS, KEYS_TS = AUTH + "roles.ts", AUTH + "rbac-policy.ts", \
    AUTH + "data-key-registry.ts"
CLEARANCE_TS = AUTH + "file-clearance.ts"
QC_TS = "portal/src/lib/attachments/qc-document-categories.ts"


def pinned() -> list[tuple[str, tuple[str, ...], Callable[..., Any], Any]]:
    """(declaration, Portal files read, extractor, the Workbench's value)."""
    from . import doc_metadata_taxonomy as taxonomy
    from . import employee_permissions_portal as portal
    from . import portal_departments

    def caps() -> dict[str, tuple[str, tuple[bool, ...], bool]]:
        return {name: (d.minimum_level, (d.required_scopes.department, d.required_scopes.company,
                                         d.required_scopes.data, d.required_scopes.owner),
                       d.elevatable) for name, d in portal.CAPABILITY_REGISTRY.items()}
    return [
        ("ROSTER_DEPT_ALIASES", (portal_departments.ALIASES_PATH,), roster_aliases,
         dict(portal_departments.ALIASES)),
        ("RESTRICTED_CLASS_READERS", (CLEARANCE_TS,), restricted_class_readers,
         {k: tuple(v) for k, v in taxonomy.RESTRICTED_CLASS_READERS.items()}),
        ("QC_DOCUMENT_DEPARTMENT_CODES", (QC_TS,), qc_reader_departments,
         tuple(taxonomy.QC_READER_DEPARTMENTS)),
        ("ROLE_PERMISSIONS", (ROLES_TS,), role_permissions,
         {r: frozenset(p) for r, p in portal.ROLE_PERMISSIONS.items()}),
        ("PERMISSIONS", (ROLES_TS,), permissions, tuple(portal.PERMISSIONS)),
        ("ROLE_LEVEL", (ROLES_TS,), role_levels, dict(portal.ROLE_LEVEL)),
        ("CAPABILITY_REGISTRY", (POLICY_TS,), capability_registry, caps()),
        ("LEGACY_ROLE_BOOTSTRAP", (POLICY_TS,), bootstrap_levels,
         dict(portal.LEGACY_ROLE_BOOTSTRAP)),
        ("POLICY_VERSION", (POLICY_TS,), policy_version, portal.POLICY_VERSION),
        ("ACCESS_LEVELS", (POLICY_TS,), access_levels, tuple(portal.ACCESS_LEVELS)),
        ("RBAC_DATA_KEYS", (KEYS_TS, POLICY_TS), data_keys, frozenset(portal.RBAC_DATA_KEYS)),
    ]


def _difference(ours: Any, theirs: Any) -> str:
    if isinstance(ours, Mapping) and isinstance(theirs, Mapping):
        parts = []
        added = sorted(set(theirs) - set(ours))
        gone = sorted(set(ours) - set(theirs))
        moved = sorted(k for k in set(ours) & set(theirs) if ours[k] != theirs[k])
        for word, keys in (("added", added), ("removed", gone), ("changed", moved)):
            if keys:
                parts.append(f"{word} {', '.join(map(str, keys[:NAMED]))}"
                             + (" ..." if len(keys) > NAMED else ""))
        return "; ".join(parts)
    if isinstance(ours, (set, frozenset)) and isinstance(theirs, (set, frozenset)):
        return "; ".join(f"{w} {', '.join(sorted(map(str, k))[:NAMED])}" for w, k in
                         (("added", theirs - ours), ("removed", ours - theirs)) if k)
    return f"Portal {theirs!r}, Workbench {ours!r}"


def compare(read: Callable[[str], str]) -> list[str]:
    """Every pinned declaration that differs from (or cannot be read in) the Portal files
    ``read(path)`` returns. ``read`` raises ``OSError``/``LookupError`` for a missing file."""
    found = []
    for name, paths, extract, ours in pinned():
        try:
            theirs = extract(*(read(p) for p in paths))
        except (Unparsed, OSError, LookupError) as exc:
            found.append(f"{name} unreadable in {paths[0]} ({exc})")
            continue
        if theirs != ours:
            found.append(f"{name} ({paths[0]}): {_difference(ours, theirs)}")
    return found


# ------------------------------------------------------------------ the checkout (read-only)

def _git(checkout: Path, *args: str) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True,
                              text=True, timeout=30,
                              env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def checkout(state: Path, environ: Mapping[str, str]) -> Optional[Path]:
    """The Portal clone: ``PLX_DRIFT_CHECKOUT_PLX_CUSTOMER_PORTAL``, the state dir's MC-agents
    clone, the pin file's default."""
    candidates = [environ.get(CHECKOUT_ENV), str(Path(state) / STATE_CHECKOUT)]
    try:
        candidates.append(json.loads(PINS.read_text())["repos"][REPO]["default_checkout"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    for candidate in candidates:
        if candidate and _git(Path(candidate), "rev-parse", "--git-dir") is not None:
            return Path(candidate)
    return None


def _branch() -> str:
    try:
        return json.loads(PINS.read_text())["repos"][REPO]["branch"]
    except (OSError, ValueError, KeyError, TypeError):
        return "staging"


def copies_check(state: Path, now: datetime,
                 environ: Mapping[str, str] | None = None) -> Check:
    env = os.environ if environ is None else environ
    clone = checkout(state, env)
    if clone is None:
        check = _check(COPIES, None, 0, True, "rules",
                       "no Portal clone to compare the pinned permission rules with (set "
                       f"{CHECKOUT_ENV}); a change in the Portal would go unseen")
        check["level"] = "high"
        return check
    branch = _branch()
    ref = f"origin/{branch}" if _git(clone, "rev-parse", "--verify", "-q",
                                     f"origin/{branch}") else "HEAD"
    commit = (_git(clone, "rev-parse", "--short=9", ref) or "?").strip()
    stale = ""
    fetched = Path(_git(clone, "rev-parse", "--git-dir").strip())
    fetched = (fetched if fetched.is_absolute() else clone / fetched) / "FETCH_HEAD"
    try:
        age_h = (now.timestamp() - fetched.stat().st_mtime) / 3600
    except OSError:
        age_h = None
    if age_h is None or age_h > FETCH_STALE_HOURS:
        stale = (f"; the Portal clone was last fetched "
                 f"{'never' if age_h is None else f'{age_h:.0f} h ago'} (bound "
                 f"{FETCH_STALE_HOURS:g} h): newer Portal changes are not seen")

    def read(path: str) -> str:
        text = _git(clone, "show", f"{ref}:{path}")
        if text is None:
            raise LookupError(f"{path} absent at {commit}")
        return text
    drift = compare(read)
    detail = (f"{len(drift)} pinned Portal rules differ from Portal {ref} {commit}: "
              + " | ".join(drift[:NAMED]) + (" ..." if len(drift) > NAMED else "")
              + "; re-read the Portal change and update the pin"
              if drift else f"every pinned Portal rule equals Portal {ref} {commit}") + stale
    check = _check(COPIES, len(drift), 0, bool(drift or stale), "rules", detail)
    check["level"] = "high"
    return check


# ------------------------------------------------------------------ staff departments

def staff_departments(dsn: str) -> dict[str, int]:
    """Active staff per Entra department (``biz.staff``: the directory as captured)."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True, connect_timeout=10) as pg, pg.cursor() as cur:
        cur.execute("SELECT department, count(*) FROM biz.staff WHERE active "
                    "AND coalesce(btrim(department), '') <> '' GROUP BY 1")
        return {str(d): int(n) for d, n in cur.fetchall()}


def routed_codes() -> frozenset[str]:
    from . import answerers
    return answerers.departments()


def departments_check(state: Path, dsn: Optional[str],
                      people: Callable[[str], Mapping[str, int]] = staff_departments,
                      routed_codes: Callable[[], frozenset[str]] = routed_codes
                      ) -> Optional[Check]:
    from . import portal_departments
    source = portal_departments.MirrorCatalogue(state)
    if not source.path.is_file():
        return None   # no Portal source on this host
    try:
        catalogue = source()
    except portal_departments.DepartmentsUnavailable as exc:
        check = _check(DEPARTMENTS, None, 0, True, "departments",
                       f"the Portal's department catalogue could not be read ({exc.reason}): "
                       "no employee gets a department code, so no restricted-file clearance")
        check["level"] = "high"
        return check
    try:
        if not dsn:
            raise RuntimeError("no Postgres")
        held = people(dsn)
    except Exception as exc:  # noqa: BLE001 - unknown, never ok
        check = _check(DEPARTMENTS, None, 0, None, "departments",
                       f"{len(catalogue.names)} Portal departments read; staff departments "
                       f"could not be read ({type(exc).__name__})")
        check["level"] = "high"
        return check
    loud = sorted(((n, d, r.status) for d, n in held.items()
                   if (r := catalogue.resolve(d)).loud), key=lambda x: (-x[0], x[1]))
    people_n = sum(n for n, _, _ in loud)
    named = ", ".join(f"{d!r} ({n}, {s})" for n, d, s in loud[:NAMED])
    # the codes work is routed to (operating.answerers: the process format's owner_role)
    routed = sorted(set(routed_codes()) - set(catalogue.names))
    parts = []
    if loud:
        parts.append(f"{len(loud)} Entra departments of {people_n} active staff name no Portal "
                     f"department (no department code, so no restricted-file or QC "
                     f"clearance): {named}" + (" ..." if len(loud) > NAMED else "")
                     + "; add the department in the Portal or correct the directory")
    if routed:
        parts.append(f"{len(routed)} department codes work is routed to are not Portal "
                     f"departments: {', '.join(routed)} (ontology/schema/process owner_role)")
    detail = ("; ".join(parts) if parts else
              f"every active staff department ({len(held)}) and routed code names one of the "
              f"Portal's {len(catalogue.names)} departments")
    check = _check(DEPARTMENTS, len(loud) + len(routed), 0, bool(parts), "departments",
                   detail)
    # fails closed (no clearance), so a directory/Portal data gap warns; an unreadable
    # catalogue (everyone uncleared) or a changed Portal rule is high
    check["level"] = "warning"
    return check


def checks(state: Path, now: datetime, dsn: Optional[str],
           environ: Mapping[str, str] | None = None) -> list[Check]:
    """Both checks on a host holding the Portal source (its source mirror); none elsewhere."""
    from . import portal_departments
    if not portal_departments.mirror_path(state).is_file():
        return []
    return [c for c in (departments_check(state, dsn), copies_check(state, now, environ))
            if c is not None]


__all__ = ["COPIES", "DEPARTMENTS", "LABELS", "Unparsed", "access_levels", "bootstrap_levels",
           "capability_registry", "checkout", "checks", "compare", "copies_check",
           "data_keys", "departments_check", "permissions", "pinned", "policy_version",
           "qc_reader_departments", "restricted_class_readers", "role_levels",
           "role_permissions", "roster_aliases", "staff_departments"]
