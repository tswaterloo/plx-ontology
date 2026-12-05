"""Real access door for Assist business-event workflows (AL1, owner 2026-11-17 rule).

Replaces the old department/title regex gate (``_workflow_dept_allowed``) that blocked 112 of
165 staff from business-event triggers while never checking ``biz.alerts.access_class``.

Contract (strictly fail-closed):
* **Ordinary active staff** (every active row in ``biz.staff`` when the directory exists,
  regardless of department or title; or any non-excluded reader in minimal fixtures without
  ``biz.staff``) hold ordinary unmarked business classes (``api:*``, ``bc:*``, ``mc:*``,
  ``sharepoint-list:*``, ``org:chart`` with ``rec_marks = ['[]']`` and no ``doc_marks``).
* **Markings**: ordinary staff hold what every staff reader holds on every other route
  (``operating.ontology_host.STAFF_MARKINGS``: ``quality_controlled`` and the supply-cost
  ``purchasing_prices``); ``finance``, ``pii``,
  ``l5`` and the rest stay strictly withheld from them. Only an explicitly configured full
  reader (``PLX_FULL_READERS``, not excluded) or a caller-supplied verified marking set holds
  ``FULL_READ_MARKINGS`` (``finance``, ``purchasing_prices``).
* **Private, blocked, owner-only, and people-excluded** rows (``blocked IS TRUE``,
  ``access_classes.OWNER_KEY``, ``private IS TRUE``, ``mailbox IS NOT NULL``,
  ``cardinality(units) > 0``, or ``ontology.people_excluded_objects``) never pass.
* **Excluded or unauthorized readers** (a person named by ``PeopleExclusion``, an unreadable
  configured exclusion list, an account absent from a populated ``biz.staff`` directory, or
  an inactive staff row) are denied fail-closed with an explicit ``deny_reason`` for logging
  and tick counters.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

from operating import employee_permissions as ep
from operating import staff_scope
from operating.pg.access_classes import FULL_KEY, OWNER_KEY
from operating.pg.door import UNREADABLE

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkflowDoor:
    """Resolved business-event access door for one workflow owner on one Postgres snapshot."""

    person: str
    identities: frozenset[str]
    authorized: bool
    deny_reason: str
    is_full: bool
    held_markings: frozenset[str]
    allowed_classes: Optional[frozenset[int]]
    allowed_col_classes: Optional[frozenset[int]]

    def alert_sql(self, cols: set[str], alias: str = "a") -> tuple[str, list[Any]]:
        """SQL predicate fragment + params enforcing ``access_class``, ``needs``, ``col_needs``
        and ``ai_ok`` on ``biz.alerts``."""
        if not self.authorized:
            return " AND FALSE", []
        p = f"{alias}." if alias else ""
        sql = ""
        params: list[Any] = []
        if "ai_ok" in cols:
            sql += f" AND {p}ai_ok IS TRUE"
        if "access_class" in cols and self.allowed_classes is not None:
            sql += f" AND {p}access_class IS NOT NULL AND {p}access_class = ANY(%s::integer[])"
            params.append(sorted(self.allowed_classes))
        if "needs" in cols and self.allowed_classes is not None:
            sql += f" AND coalesce({p}needs, '{{}}'::integer[]) <@ %s::integer[]"
            params.append(sorted(self.allowed_classes))
        if "col_needs" in cols and self.allowed_col_classes is not None:
            sql += f" AND coalesce({p}col_needs, '{{}}'::integer[]) <@ %s::integer[]"
            params.append(sorted(self.allowed_col_classes))
        return sql, params

    def table_sql(self, cols: set[str], alias: str = "") -> tuple[str, list[Any]]:
        """SQL predicate fragment + params enforcing ``access_class`` on a direct ``biz.*`` table."""
        if not self.authorized:
            return " AND FALSE", []
        p = f"{alias}." if alias else ""
        if "access_class" in cols and self.allowed_classes is not None:
            return (
                f" AND {p}access_class IS NOT NULL AND {p}access_class = ANY(%s::integer[])",
                [sorted(self.allowed_classes)],
            )
        return "", []


@contextmanager
def _subtx(pg: Any) -> Any:
    """Wrap an optional table probe in a savepoint so a privilege denial never poisons an open
    transaction, while never committing a caller-managed non-autocommit transaction."""
    tx = getattr(pg, "transaction", None)
    if not callable(tx) or getattr(pg, "autocommit", None) is True:
        yield
        return
    info = getattr(pg, "info", None)
    status = getattr(info, "transaction_status", None)
    if getattr(status, "name", None) == "IDLE" or status == 0:
        pg.execute("SELECT 1")
    with tx():
        yield


def _regclass_exists(pg: Any, relation: str) -> Optional[bool]:
    """True when ``relation`` exists, False when absent, None when the check itself errored."""
    try:
        with _subtx(pg):
            row = pg.execute(f"SELECT to_regclass('{relation}') IS NOT NULL").fetchone()
        return bool(row and row[0])
    except Exception as exc:  # noqa: BLE001 - caller decides fail-closed vs minimal fixture
        LOG.debug("assist workflow door: to_regclass(%s) failed (%s)", relation, type(exc).__name__)
        return None


def _marking_set_held(raw: Any, held: frozenset[str]) -> bool:
    """True iff ``raw`` is a valid canonical marking-set JSON array whose every token is held."""
    if not isinstance(raw, str):
        return False
    text = raw.strip()
    if text in ("", "[]"):
        return True
    try:
        parsed = json.loads(text)
    except ValueError:
        return False
    if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
        return False
    return all(tok in held for tok in parsed)


def _load_exclusion_guard(state_dir: Optional[str | Path]) -> tuple[Any, Optional[str]]:
    """Return ``(usable_guard_or_None, fatal_reason_or_None)``.

    Absent env config (``excluded_people_oids_absent``) is not fatal in isolated tests;
    an unreadable or malformed configured exclusion file fails closed."""
    try:
        from integrations import people_exclusion as pe
        guard = pe.PeopleExclusion.from_env(os.environ)
        if state_dir and hasattr(pe, "with_directory"):
            guard = pe.with_directory(guard, Path(state_dir))
    except Exception as exc:  # noqa: BLE001 - unreadable exclusion fails closed
        return None, f"exclusion_error:{type(exc).__name__}"
    unavail = getattr(guard, "unavailable", None)
    if unavail is None:
        return guard, None
    if unavail == "excluded_people_oids_absent":
        return None, None
    return None, f"exclusion:{unavail}"


def _person_is_excluded(guard: Any, identities: Iterable[str]) -> bool:
    if guard is None:
        return False
    for ident in identities:
        try:
            if guard.decides(ident) and guard.is_excluded(ident):
                return True
        except Exception:  # noqa: BLE001 - fail closed on exclusion evaluation error
            return True
    return False


def _load_audience_units(pg: Any) -> dict[str, tuple[str, frozenset[str]]]:
    exists = _regclass_exists(pg, "search.audience_units")
    if not exists:
        return {}
    from operating.pg import meta_cache
    if meta_cache.db_identity(pg) is not None:
        try:
            shared = meta_cache.load_audience_units(pg)
            if shared is not None:
                return {
                    key: (unit.sharing.strip().lower(), unit.people)
                    for key, unit in shared.items()
                }
        except Exception as exc:  # noqa: BLE001 - fall through to live query below
            LOG.warning("assist workflow door: audience_units cache fallback (%s)", type(exc).__name__)
    try:
        with _subtx(pg):
            rows = pg.execute("SELECT audience_key, sharing, people FROM search.audience_units").fetchall()
    except Exception as exc:  # noqa: BLE001 - unreadable units stay empty (personal keys fail closed)
        LOG.warning("assist workflow door: search.audience_units unreadable (%s)", type(exc).__name__)
        return {}
    out: dict[str, tuple[str, frozenset[str]]] = {}
    for key, sharing, people in rows or ():
        if not isinstance(key, str):
            continue
        out[key] = (
            str(sharing or "").strip().lower(),
            frozenset(str(p).strip().lower() for p in (people or ()) if isinstance(p, str) and p.strip()),
        )
    return out


def _audience_key_allowed(
    key: Any,
    *,
    identities: frozenset[str],
    is_full: bool,
    units: Mapping[str, tuple[str, frozenset[str]]],
    excl_guard: Any,
) -> bool:
    if not isinstance(key, str) or not key or "*" in key:
        return False
    if key == OWNER_KEY:
        return False
    if key == FULL_KEY:
        return is_full
    unit = units.get(key)
    if unit is not None and unit[1] and _person_is_excluded(excl_guard, unit[1]):
        return False
    family = key.partition(":")[0]
    if family in staff_scope.BUSINESS_FAMILIES:
        if unit is not None and unit[0] == "personal" and not is_full:
            return bool(identities & unit[1])
        return True
    if key == staff_scope.ORG_CHART_KEY:
        return True
    if family == "mail":
        owner = key[len("mail:"):].strip().lower()
        return is_full or (bool(owner) and owner in identities)
    if family in ("teams", "sharepoint"):
        if is_full:
            return True
        if unit is None:
            return False
        if family == "teams":
            return (unit[0] == "shared" and key.startswith("teams:channel:")) or bool(identities & unit[1])
        return unit[0] == "shared" or bool(identities & unit[1])
    return False


def _need_held(
    need: Any,
    *,
    identities: frozenset[str],
    is_full: bool,
    held_markings: frozenset[str],
    units: Mapping[str, tuple[str, frozenset[str]]],
    excl_guard: Any,
) -> bool:
    if not isinstance(need, Mapping) or need.get("blocked", True) is not False:
        return False
    aks = need.get("audience_keys")
    rms = need.get("rec_marks")
    dms = need.get("doc_marks")
    if not all(isinstance(p, list) for p in (aks, rms, dms)):
        return False
    if not all(_audience_key_allowed(k, identities=identities, is_full=is_full, units=units, excl_guard=excl_guard) for k in aks):
        return False
    if not all(_marking_set_held(m, held_markings) for m in rms):
        return False
    if any(not isinstance(d, str) or d == UNREADABLE or d not in held_markings for d in dms):
        return False
    return True


def _check_staff_authorization(
    pg: Any,
    identities: frozenset[str],
    *,
    is_full: bool,
) -> tuple[bool, str]:
    """Verify ``identities`` against ``biz.staff`` when the directory exists and is populated.
    Every active staff member is authorized (no department/title regex gating)."""
    has_staff = _regclass_exists(pg, "biz.staff")
    if has_staff is False:
        return True, ""
    if has_staff is None:
        return (True, "") if is_full else (False, "staff_directory_unreadable")
    try:
        with _subtx(pg):
            rows = pg.execute(
                "SELECT lower(coalesce(person_id, '')), lower(coalesce(email, '')), to_jsonb(s) "
                "FROM biz.staff s WHERE person_id IS NOT NULL OR email IS NOT NULL"
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 - unreadable directory fails closed unless full reader
        LOG.warning("assist workflow door: biz.staff unreadable (%s)", type(exc).__name__)
        return (True, "") if is_full else (False, "staff_directory_unreadable")
    if not rows:
        return True, ""
    matched_rows: list[Mapping[str, Any]] = []
    for pid, email, raw_row in rows:
        row_ids = {x for x in (str(pid or "").strip().lower(), str(email or "").strip().lower()) if x}
        if identities & row_ids:
            matched_rows.append(raw_row if isinstance(raw_row, Mapping) else {})
    if not matched_rows:
        return (True, "") if is_full else (False, "not_staff")
    # If biz.staff carries an explicit active/is_active flag, require at least one active match.
    flags = [
        r.get("is_active") if "is_active" in r else r.get("active")
        for r in matched_rows
        if ("is_active" in r and r.get("is_active") is not None) or ("active" in r and r.get("active") is not None)
    ]
    if flags and not any(bool(f) for f in flags) and not is_full:
        return False, "inactive_staff"
    return True, ""


def workflow_door(
    pg: Any,
    person: str,
    *,
    mailboxes: Sequence[str] = (),
    state_dir: Optional[str | Path] = None,
    held_markings: Optional[Iterable[str]] = None,
) -> WorkflowDoor:
    """Resolve the real business-event access door for ``person`` against ``biz.access_classes``
    and ``biz.col_classes`` (fail-closed on exclusions, finance/private markings, and non-staff)."""
    identities = frozenset(
        str(x).strip().lower() for x in (person, *mailboxes) if str(x or "").strip()
    )
    if not identities:
        return WorkflowDoor(
            person=str(person or ""), identities=identities, authorized=False,
            deny_reason="no_identity", is_full=False, held_markings=frozenset(),
            allowed_classes=frozenset(), allowed_col_classes=frozenset(),
        )

    excl_guard, excl_err = _load_exclusion_guard(state_dir)
    if excl_err is not None:
        return WorkflowDoor(
            person=str(person), identities=identities, authorized=False,
            deny_reason=excl_err, is_full=False, held_markings=frozenset(),
            allowed_classes=frozenset(), allowed_col_classes=frozenset(),
        )
    if _person_is_excluded(excl_guard, identities):
        return WorkflowDoor(
            person=str(person), identities=identities, authorized=False,
            deny_reason="excluded_person", is_full=False, held_markings=frozenset(),
            allowed_classes=frozenset(), allowed_col_classes=frozenset(),
        )

    full_readers = ep.full_readers_from(os.environ.get(ep.FULL_READERS_ENV, ""))
    is_full = bool(identities & full_readers)

    authorized, deny_reason = _check_staff_authorization(pg, identities, is_full=is_full)
    if not authorized:
        return WorkflowDoor(
            person=str(person), identities=identities, authorized=False,
            deny_reason=deny_reason, is_full=False, held_markings=frozenset(),
            allowed_classes=frozenset(), allowed_col_classes=frozenset(),
        )

    if held_markings is not None:
        held = frozenset(str(m).strip() for m in held_markings if str(m or "").strip())
    elif is_full:
        held = frozenset(ep.FULL_READ_MARKINGS)
    else:
        # the one definition of a staff reader's markings (Ask, pages and exports read it too)
        from operating.ontology_host import STAFF_MARKINGS
        held = frozenset(STAFF_MARKINGS)

    units = _load_audience_units(pg)

    from operating.pg import meta_cache
    cached_door = None
    if meta_cache.db_identity(pg) is not None:
        try:
            cached_door = meta_cache.load_door_classes(pg, "biz")
        except Exception as exc:  # noqa: BLE001 - fall through to live fail-closed blocks
            LOG.warning("assist workflow door: door classes cache fallback (%s)", type(exc).__name__)
            cached_door = None

    allowed_classes: Optional[frozenset[int]]
    has_ac = True if cached_door is not None else _regclass_exists(pg, "biz.access_classes")
    if has_ac is False:
        allowed_classes = None
    elif has_ac is None:
        LOG.warning("assist workflow door: biz.access_classes probe failed; failing closed")
        allowed_classes = frozenset()
    else:
        try:
            if cached_door is not None:
                ac_iter = ((cid, aks, rms, dms, False) for cid, aks, rms, dms in cached_door[0])
            else:
                with _subtx(pg):
                    ac_iter = pg.execute(
                        "SELECT id, audience_keys, rec_marks, doc_marks, blocked FROM biz.access_classes"
                    ).fetchall() or ()
            kept: set[int] = set()
            for cid, aks, rms, dms, blocked in ac_iter:
                if blocked is not False:
                    continue
                if aks is None or rms is None or dms is None:
                    continue
                if not all(
                    _audience_key_allowed(k, identities=identities, is_full=is_full, units=units, excl_guard=excl_guard)
                    for k in aks
                ):
                    continue
                if not all(_marking_set_held(m, held) for m in rms):
                    continue
                if any(not isinstance(d, str) or d == UNREADABLE or d not in held for d in dms):
                    continue
                kept.add(int(cid))
            allowed_classes = frozenset(kept)
        except Exception as exc:  # noqa: BLE001 - fail closed if access_classes cannot be read
            LOG.warning("assist workflow door: biz.access_classes unreadable (%s)", type(exc).__name__)
            allowed_classes = frozenset()

    allowed_col_classes: Optional[frozenset[int]]
    has_cc = True if cached_door is not None else _regclass_exists(pg, "biz.col_classes")
    if has_cc is False:
        allowed_col_classes = None
    elif has_cc is None:
        LOG.warning("assist workflow door: biz.col_classes probe failed; failing closed")
        allowed_col_classes = frozenset()
    else:
        try:
            if cached_door is not None:
                cc_rows = cached_door[1]
            else:
                with _subtx(pg):
                    cc_rows = pg.execute("SELECT id, marks, needs FROM biz.col_classes").fetchall()
            kept_cc: set[int] = set()
            for cid, raw_marks, raw_needs in cc_rows or ():
                marks = raw_marks if isinstance(raw_marks, Mapping) else (
                    json.loads(raw_marks) if isinstance(raw_marks, str) else None
                )
                needs = raw_needs if isinstance(raw_needs, Mapping) else (
                    json.loads(raw_needs or "{}") if isinstance(raw_needs, str) else None
                )
                if not isinstance(marks, Mapping) or not isinstance(needs, Mapping):
                    continue
                if not all(_marking_set_held(m, held) for m in marks.values()):
                    continue
                if not all(
                    _need_held(n, identities=identities, is_full=is_full, held_markings=held, units=units, excl_guard=excl_guard)
                    for n in needs.values()
                ):
                    continue
                kept_cc.add(int(cid))
            allowed_col_classes = frozenset(kept_cc)
        except Exception as exc:  # noqa: BLE001 - fail closed if col_classes cannot be read
            LOG.warning("assist workflow door: biz.col_classes unreadable (%s)", type(exc).__name__)
            allowed_col_classes = frozenset()

    return WorkflowDoor(
        person=str(person),
        identities=identities,
        authorized=True,
        deny_reason="",
        is_full=is_full,
        held_markings=held,
        allowed_classes=allowed_classes,
        allowed_col_classes=allowed_col_classes,
    )
