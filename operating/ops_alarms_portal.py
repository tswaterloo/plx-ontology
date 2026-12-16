"""The Portal mirror's freshness per relation (``operating.ops_alarms``, high).

* ``portal_relation_age``: every mirrored relation's content was read within
  ``REFRESH_BOUND_SECONDS`` (``integrations.source_mirror_values``, the bound the sync itself
  orders by). ``capture:portal`` says the source captured something; this says no relation
  was left behind (12-09: the seven relations of 1M rows or more were 100-119 h old, the
  manufacturing order lines last read 12-04, while every run succeeded).
* ``portal_removals_unapplied``: every Portal key scan's removals are in the served store.
  The delta leaves them to ``operating.pg.mass_removal`` (``ontology.delta.portal_changes``),
  so a scan whose removals were not applied leaves records the Portal deleted served as
  current until someone applies them.

Read-only: the mirror's ~1,000 ``relation_state`` rows and its key scans, and Postgres's
``load_state``. No mirror file: no checks (no Portal source here). Unreadable: unknown,
never ok.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
from typing import Any, Optional

from .ops_health import Check, _check

AGE = "portal_relation_age"
REMOVALS = "portal_removals_unapplied"
LABELS = {AGE: "Portal relations read within their bound",
          REMOVALS: "Portal deletions applied"}
NAMED = 5   # relations or scans named in a line (the count says how many in all)


def _instant(text: Any) -> Optional[datetime]:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def age_check(mirror: Path, now: datetime) -> Optional[Check]:
    from integrations.source_mirror_values import REFRESH_BOUND_SECONDS
    bound_h = REFRESH_BOUND_SECONDS / 3600
    if not mirror.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute("SELECT relation, last_refresh_at FROM relation_state"
                                ).fetchall()
            served, fetched = _served(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        check = _check(AGE, None, bound_h, None, "h",
                       f"the Portal mirror could not be read ({type(exc).__name__})")
        check["level"] = "high"
        return check
    # A relation the Portal's newest catalog no longer lists cannot be read again: its age
    # grows forever and says nothing about the sync (12-13: all 9 of 968 "late" relations,
    # 55-207 h, were gone from the catalog fetched minutes before). They are named apart and
    # not judged; an unreadable catalog judges every relation (fail closed).
    gone = sorted(r for r, _ in rows if served is not None and r not in served)
    rows = [(r, t) for r, t in rows if served is None or r in served]
    late = []
    for relation, refreshed in rows:
        moment = _instant(refreshed)
        age = (now - moment).total_seconds() / 3600 if moment else float("inf")
        if age > bound_h:
            late.append((age, relation))
    late.sort(reverse=True)
    oldest = late[0][0] if late else 0.0
    named = ", ".join(f"{rel} ({'never' if age == float('inf') else f'{age:.0f} h'})"
                      for age, rel in late[:NAMED])
    detail = (f"{len(late)} of {len(rows)} relations last read more than {bound_h:g} h ago: "
              f"{named}" + (" ..." if len(late) > NAMED else "") if late else
              f"all {len(rows)} relations read within {bound_h:g} h")
    if gone:
        detail += (f"; {len(gone)} mirrored relation(s) the Portal no longer serves (not in its "
                   f"catalog of {fetched}), not judged: {', '.join(gone[:NAMED])}"
                   + (" ..." if len(gone) > NAMED else ""))
    check = _check(AGE, None if oldest == float("inf") else round(oldest, 1), bound_h,
                   bool(late), "h", detail)
    check["level"] = "high"
    return check


def _served(conn: sqlite3.Connection) -> tuple[Optional[frozenset[str]], Optional[str]]:
    """(the relations the newest fetched upstream catalog lists, when it was fetched);
    (None, None) when there is no readable catalog."""
    try:
        row = conn.execute("SELECT relations_json, fetched_at FROM upstream_catalog "
                           "ORDER BY fetched_at DESC, id DESC LIMIT 1").fetchone()
        listed = json.loads(row[0]) if row else None
    except (sqlite3.Error, ValueError, TypeError):
        return None, None
    if isinstance(listed, dict) and listed:
        return frozenset(listed), str(row[1])
    if isinstance(listed, list) and listed:
        names = {str(e.get("name") or e.get("relation")) for e in listed if isinstance(e, dict)}
        return (frozenset(names), str(row[1])) if names else (None, None)
    return None, None


def _auto_words(auto: Optional[dict], open_ids: set[int]) -> str:
    """What the automatic apply (``mass_removal.auto``, hourly) last did with the open
    scans: when it ran and why it held each one."""
    if not auto:
        return ("; the automatic apply (plx-portal-removals.timer) has not run: by hand, "
                "python3 -m operating.pg.mass_removal (docs/runbooks/portal-mass-removal.md)")
    held = []
    for e in auto.get("scans") or ():
        if isinstance(e, dict) and e.get("scan_id") in open_ids and e.get("held"):
            share = (e.get("plan") or {}).get("share")
            held.append(f"scan {e['scan_id']} held: {e['held']}"
                        + (f" (removes {share:.2%} of served, over {auto.get('max_share', 0):.0%})"
                           if e["held"] == "share_above_automatic_bound"
                           and isinstance(share, (int, float)) else "")
                        + (f": {str(e.get('detail'))[:120]}" if e.get("detail") else ""))
    return (f"; the automatic apply last ran {auto.get('ran_at')}"
            + (": " + "; ".join(held[:NAMED]) + ": a person reads the plan "
               "(docs/runbooks/portal-mass-removal.md)" if held else
               ", applies them on its next run"))


def removals_check(mirror: Path, dsn: Optional[str],
                   now: Optional[datetime] = None,
                   auto: Optional[dict] = None) -> Optional[Check]:
    from operating.pg import mass_removal
    if not mirror.is_file():
        return None
    try:
        if not dsn:
            raise RuntimeError("no Postgres")
        import psycopg
        with psycopg.connect(dsn, autocommit=True, connect_timeout=10) as pg, \
                pg.cursor() as cur:
            applied = mass_removal.applied_scans(cur)
        conn = sqlite3.connect(f"file:{mirror}?mode=ro", uri=True, timeout=10)
        try:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'absence_scan'"
                            ).fetchone() is None:
                return None
            open_ = mass_removal.unapplied(conn, applied, now)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - unknown, never ok
        check = _check(REMOVALS, None, 0, None, "scans",
                       f"could not be read ({type(exc).__name__})")
        check["level"] = "high"
        return check
    named = ", ".join(f"scan {s['scan_id']} {s['relation']} ({s['keys_missing']:,} keys, "
                      f"closed {s['closed_at']}"
                      + ("; applied then undone: revert its marks in the mirror"
                         if s.get("undone") else "") + ")" for s in open_[:NAMED])
    detail = (f"{len(open_)} key scans found records the Portal deleted that the served data "
              f"still holds: {named}"
              + _auto_words(auto, {int(s["scan_id"]) for s in open_}) if open_ else
              "every key scan's deletions are applied")
    check = _check(REMOVALS, len(open_), 0, bool(open_), "scans", detail)
    check["level"] = "high"
    return check


def checks(state: Path, now: datetime, dsn: Optional[str]) -> list[Check]:
    from operating.pg.mass_removal import mirror_path, read_auto
    mirror = mirror_path(state)
    return [c for c in (age_check(mirror, now),
                        removals_check(mirror, dsn, now, auto=read_auto(state)))
            if c is not None]
