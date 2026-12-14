"""The Portal's departments, read from the Portal, never copied (owner 12-10).

An employee's Entra ``department`` (free text a person types into the directory) decides
which Portal Department it names, and that code decides restricted file clearance
(``employee_permissions.clearance_from_department_codes``) and QC reading. Until 12-10 the
name -> code table was a hand copy of the Portal's ``seed-rules.ts`` ROUTING_DEPARTMENTS, so a
department the Portal added (Sourcing, QA Escalation were already missing) or renamed
silently gave a person no or an old clearance. Now:

* **Names and codes** are the Portal's own ``app_department`` rows (``name``, ``code``,
  ``is_active``) as the Portal reporting API served them into the host's source mirror
  (``<state>/case-runtime/source-mirror.sqlite``, ``row_current`` of ``public.app_department``,
  refreshed by the capture). The file is re-read whenever it changes (stat on every call,
  one short autocommit read; a failed read is never cached).
* **Aliases** (an Entra/roster spelling -> the Portal department name, ``"QA/QC"`` ->
  ``"Quality"``) exist only in Portal code: ``ROSTER_DEPT_ALIASES`` (which spreads
  ``DEPT_ALIASES``) in ``portal/src/lib/auth/rbac-v014-staff-mapping.ts``, the table the
  Portal's own roster apply uses. ``ALIASES`` is that table pinned at ``ALIASES_SOURCE``;
  ``operating.ops_alarms_portal_copies`` compares it by value with the Portal checkout's
  HEAD and alarms when the Portal's table changes. An alias to ``None`` is the Portal saying
  the spelling has no department (``no_department``), not an unknown one.

**Fails closed and loud.** A department matching no Portal name or alias is ``unknown``: no
code (so no clearance), logged once per spelling per process, and named on the Admin page by
the ``portal_departments`` alarm. A catalogue that cannot be read gives every department no
code (``catalogue_unavailable``), logged on every read and alarmed. A name two Portal rows
share with different codes resolves to nothing (``ambiguous``), said the same way.

Evidence: isolated-fixture (``operating/tests/test_portal_departments.py``); the live mirror
read is checked by the ``portal_departments`` alarm on the host.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable, Iterable, Mapping, Optional

LOG = logging.getLogger("operating.portal_departments")

RELATION = "public.app_department"
MIRROR = Path("case-runtime") / "source-mirror.sqlite"
DEFAULT_STATE_DIR = "/data/plx-state"

# How one Entra department resolved (one definition; the alarm and the resolver's notes use it).
KNOWN, ALIAS, NO_DEPARTMENT, UNKNOWN, AMBIGUOUS, BLANK, UNAVAILABLE = (
    "portal_name", "portal_alias", "no_department", "unknown", "ambiguous", "blank",
    "catalogue_unavailable")
LOUD = frozenset({UNKNOWN, AMBIGUOUS, UNAVAILABLE})

# portal/src/lib/auth/rbac-v014-staff-mapping.ts ROSTER_DEPT_ALIASES (spreading DEPT_ALIASES),
# pinned here: the Portal keeps it in code only (no table holds it). Drift is alarmed by value
# (operating.ops_alarms_portal_copies). Keys are matched trimmed and case-blind.
ALIASES_REPO = "plx-customer-portal"
ALIASES_PATH = "portal/src/lib/auth/rbac-v014-staff-mapping.ts"
ALIASES_SOURCE = f"{ALIASES_REPO}@beec37238d1678a620f2838822595c900afdac03:{ALIASES_PATH}"
ALIASES: Mapping[str, Optional[str]] = {
    "Quality Control": "Quality Control",
    "Shipping & Receiving": "Shipping",
    "Material Handling": None,
    "Accounts Payable": None,
    "Accounts Payable / Purchasing": None,
    "Purchasing": "Procurement",
    "QC": "Quality Control",
    "QA": "Quality Assurance",
    "R&D": "Product Development",
    "Sales": "Sales & Business Development",
    "Sales & Business Development": "Sales & Business Development",
    "Product Development": "Product Development",
    "Procurement": "Procurement",
    "Sourcing": "Sourcing",
    "QA/QC": "Quality",
}


class DepartmentsUnavailable(Exception):
    """The Portal's department catalogue could not be read (``reason`` is safe to log)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Resolution:
    """One Entra department as the Portal names it: its code (None: no department) and how."""

    department: Optional[str]
    code: Optional[str]
    status: str

    @property
    def loud(self) -> bool:
        return self.status in LOUD


@dataclass(frozen=True)
class Catalogue:
    """The Portal's departments at one read: case-blind name -> code, code -> name."""

    codes: Mapping[str, str]
    names: Mapping[str, str]
    source: str
    read_at: Optional[str] = None
    active: frozenset[str] = frozenset()
    ambiguous: frozenset[str] = frozenset()
    aliases: Mapping[str, Optional[str]] = field(default_factory=lambda: ALIASES)

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping[str, Any]], *, source: str,
                  read_at: Optional[str] = None,
                  aliases: Mapping[str, Optional[str]] = ALIASES) -> "Catalogue":
        """``app_department`` rows (``name``, ``code``, ``is_active``). A row without a name or
        code is refused (the catalogue is misread, not partly right)."""
        by_name: dict[str, set[str]] = {}
        names: dict[str, str] = {}
        active: set[str] = set()
        count = 0
        for row in rows:
            name, code = row.get("name"), row.get("code")
            if not (isinstance(name, str) and name.strip() and isinstance(code, str)
                    and code.strip()):
                raise DepartmentsUnavailable("department_row_invalid")
            count += 1
            code = code.strip()
            by_name.setdefault(name.strip().casefold(), set()).add(code)
            names.setdefault(code, name.strip())
            if row.get("is_active") is not False:
                active.add(code)
        if not count:
            raise DepartmentsUnavailable("no_departments")
        return cls(codes={n: next(iter(c)) for n, c in by_name.items() if len(c) == 1},
                   names=names, source=source, read_at=read_at, active=frozenset(active),
                   ambiguous=frozenset(n for n, c in by_name.items() if len(c) > 1),
                   aliases={k.strip().casefold(): v for k, v in aliases.items()})

    def resolve(self, department: Optional[str]) -> Resolution:
        text = department.strip() if isinstance(department, str) else ""
        if not text:
            return Resolution(department, None, BLANK)
        key = text.casefold()
        if key in self.ambiguous:
            return Resolution(department, None, AMBIGUOUS)
        if key in self.codes:
            return Resolution(department, self.codes[key], KNOWN)
        if key in self.aliases:
            target = self.aliases[key]
            if target is None:
                return Resolution(department, None, NO_DEPARTMENT)
            target_key = target.casefold()
            if target_key in self.ambiguous:
                return Resolution(department, None, AMBIGUOUS)
            if target_key in self.codes:
                return Resolution(department, self.codes[target_key], ALIAS)
        return Resolution(department, None, UNKNOWN)


def read_mirror(path: Path | str) -> Catalogue:
    """``public.app_department`` from a source mirror (rows still present upstream), read-only
    in one autocommit statement. Raises ``DepartmentsUnavailable``."""
    path = Path(path)
    if not path.is_file():
        raise DepartmentsUnavailable("mirror_absent")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error as exc:
        raise DepartmentsUnavailable(f"mirror_unreadable:{type(exc).__name__}") from None
    try:
        state = conn.execute("SELECT last_refresh_at FROM relation_state WHERE relation = ?",
                             (RELATION,)).fetchone()
        if state is None:
            raise DepartmentsUnavailable("relation_not_captured")
        rows = [json.loads(r[0]) for r in conn.execute(
            "SELECT row_json FROM row_current WHERE relation = ? "
            "AND missing_from_source_since IS NULL AND deleted_in_source IS NULL", (RELATION,))]
    except (sqlite3.Error, ValueError) as exc:
        raise DepartmentsUnavailable(f"mirror_unreadable:{type(exc).__name__}") from None
    finally:
        conn.close()
    return Catalogue.from_rows(rows, source=f"source-mirror:{RELATION}", read_at=state[0])


def mirror_path(state_dir: Path | str | None = None,
                environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    base = state_dir or env.get("PLX_STATE_DIR") or DEFAULT_STATE_DIR
    return Path(base) / MIRROR


class MirrorCatalogue:
    """A provider: ``()`` -> the catalogue of one state directory's mirror, re-read when the
    file changes (stat every call); a failed read raises and is never cached."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self._path = mirror_path(state_dir)
        self._lock = threading.Lock()
        self._key: Any = None
        self._catalogue: Optional[Catalogue] = None

    @property
    def path(self) -> Path:
        return self._path

    def __call__(self) -> Catalogue:
        try:
            st = self._path.stat()
        except OSError:
            raise DepartmentsUnavailable("mirror_absent") from None
        # the WAL holds the newest rows: its size moves when the capture commits
        wal = self._path.with_name(self._path.name + "-wal")
        try:
            wal_size = wal.stat().st_size
        except OSError:
            wal_size = -1
        key = (st.st_ino, st.st_size, st.st_mtime_ns, wal_size)
        with self._lock:
            if key == self._key and self._catalogue is not None:
                return self._catalogue
        catalogue = read_mirror(self._path)
        with self._lock:
            self._key, self._catalogue = key, catalogue
        return catalogue


_DEFAULTS: dict[str, MirrorCatalogue] = {}
_DEFAULTS_LOCK = threading.Lock()


def provider(state_dir: Path | str | None = None) -> MirrorCatalogue:
    """The shared provider for a state directory (``PLX_STATE_DIR`` / ``/data/plx-state``
    when None)."""
    key = str(mirror_path(state_dir))
    with _DEFAULTS_LOCK:
        if key not in _DEFAULTS:
            _DEFAULTS[key] = MirrorCatalogue(state_dir)
        return _DEFAULTS[key]


_SAID: set[tuple[str, str]] = set()
_SAID_LOCK = threading.Lock()


def resolve(department: Optional[str],
            catalogue: Callable[[], Catalogue] | None = None) -> Resolution:
    """``department`` through the catalogue (the default state directory's when None). A loud
    outcome is logged (an unknown spelling once per process; an unreadable catalogue every
    time)."""
    if not (isinstance(department, str) and department.strip()):
        return Resolution(department, None, BLANK)   # nothing to name: no catalogue read
    try:
        found = (catalogue or provider())().resolve(department)
    except DepartmentsUnavailable as exc:
        LOG.error("portal departments unavailable (%s): department %r gets no code",
                  exc.reason, department)
        return Resolution(department, None, UNAVAILABLE)
    if found.loud:
        with _SAID_LOCK:
            first = (found.status, str(department)) not in _SAID
            _SAID.add((found.status, str(department)))
        if first:
            LOG.warning("entra department %r is %s in the Portal's departments: no code, no "
                        "clearance (named by the portal_departments alarm)",
                        department, found.status)
    return found


def names(catalogue: Callable[[], Catalogue] | None = None) -> dict[str, str]:
    """Portal department code -> its Portal name; {} (logged) when it cannot be read."""
    try:
        return dict((catalogue or provider())().names)
    except DepartmentsUnavailable as exc:
        LOG.error("portal departments unavailable (%s): codes are not named", exc.reason)
        return {}


__all__ = ["ALIAS", "ALIASES", "ALIASES_PATH", "ALIASES_REPO", "ALIASES_SOURCE", "AMBIGUOUS",
           "BLANK", "Catalogue", "DepartmentsUnavailable", "KNOWN", "LOUD", "MirrorCatalogue",
           "NO_DEPARTMENT", "RELATION", "Resolution", "UNAVAILABLE", "UNKNOWN", "mirror_path",
           "names", "provider", "read_mirror", "resolve"]
