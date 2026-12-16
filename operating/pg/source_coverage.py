"""Source coverage through the door (ARCH addendum 9/11, owner 11-18: "everything in every
system properly searchable and reachable, always"): per type the served store holds records
of, and per system, how many records the sources hold (``served``: the catalog's count, not
removed, not an excluded person's) and how many a full reader reaches through the AI's door
(``reachable``), with the door's tables that hold the type.

Reachable is counted with the door's own rule: a full reader's held classes are decided by
``door.reader_scope`` (every audience key and marking set the classes use, every document
held), and per table:

* ``records``: its rows of the type read through the guarded view ``<biz>_sql.records`` as
  ``plx_sql_reader`` with those settings (the real door: a missing view, grant or broken
  predicate reads 0);
* a curated table holding one row per record of its first read type: the distinct records
  of that type its rows the reader holds (class held, ``ai_ok``) were made from
  (``lineage.object_ids``), with the guarded view's row or verified copy count read through the door as a
  cross-check (a difference is a ``door_mismatch``);
* a communications table: its rows' own records that the AI may read (``ai_ok``, not
  flagged excluded).

Findings: ``unreachable`` (served records, none reachable), ``door_mismatch``. ``alarming``
compares a run with the ``baseline`` (the last good share reachable/served per type and the
gaps known at the first run): ``dropped`` (a type's share fell more than ``DROP_SHARE``
below its baseline), ``new_unreachable`` (a type not known as a gap is unreachable).

  python3 -m operating.pg.source_coverage [--dsn D] [--json]
  python3 -m operating.pg.source_coverage run --state-dir STATE   (the timer: writes
      STATE/source-coverage/status.json and baseline.json; ``ops_alarms`` reads them)
Exit 0: no alarm; 1: alarms (the table says which); 2: the check could not run.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import stat
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from operating.pg import business_views as bv
from operating.pg import sql_views

PROBE_MS = 240_000
WORK_MEM = "128MB"
RETRY_WAIT_S = 90
DROP_SHARE = 0.02
# A message or document row whose text was not read when it was built is ``ai_ok`` NULL:
# withheld from the AI until a later pass decides it. A baseline of shares cannot see it (the
# share starts low and stays there), so it alarms on its own absolute count (11-23 audit:
# 21,815 documents, 13,831 of them PDFs, withheld with no alarm).
UNDECIDED_ALARM_ROWS = 1000
UNDECIDED_ALARM_SHARE = 0.005
STATUS_DIR = "source-coverage"
STATUS_SCHEMA = "plx-source-coverage/v1"


def _parse(text: Any) -> dt.datetime | None:
    try:
        got = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return got if got.tzinfo else got.replace(tzinfo=dt.timezone.utc)


def full_scope(pg: Any, s: str) -> tuple[dict[str, str], list[int]]:
    """A full reader's door settings over ``s`` (``door.reader_scope`` with every key and
    marking set the classes use but the owner's, every document held) and the classes it
    holds."""
    from operating.pg import door
    keys, marks = pg.execute(
        "SELECT COALESCE(array_agg(DISTINCT k) FILTER (WHERE k IS NOT NULL), '{}'), "
        "COALESCE(array_agg(DISTINCT m) FILTER (WHERE m IS NOT NULL), '{}') FROM "
        f"{s}.access_classes LEFT JOIN LATERAL unnest(audience_keys) k ON true "
        "LEFT JOIN LATERAL unnest(rec_marks) m ON true WHERE NOT blocked").fetchone()
    # a full reader, not the owner: the owner's alone (``OWNER_KEY``) is not what the
    # sources serve every full reader (``served`` leaves the people set out too)
    from operating.pg.access_classes import OWNER_KEY
    keys = [k for k in keys if k != OWNER_KEY]
    scope = door.reader_scope(pg, s, audience_keys=keys, marking_sets=["[]", *marks],
                              held=(), holds_every_doc=True)
    held = [int(x) for part in ("plx.classes", "plx.dclasses")
            for x in scope["settings"][part].strip("{}").split(",") if x]
    return scope["settings"], held


def _set_reader(pg: Any, settings: Mapping[str, str]) -> None:
    names = sorted(settings)
    if names:
        pg.execute("SELECT " + ", ".join("set_config(%s, %s, true)" for _ in names),
                   [x for n in names for x in (n, settings[n])])
    pg.execute(f"SET LOCAL ROLE {sql_views.INTERNAL_ROLE}")


# Only aggregates cross the role boundary. Frame handles unambiguously and sort by
# bytes. Neither the per-snapshot digest nor handles belong in a report or alarm.
_PROFILE = """
SELECT count(*), count(DISTINCT h COLLATE "C"),
       sha256(convert_to(coalesce(json_agg(h ORDER BY h COLLATE "C")::text, '[]'), 'UTF8'))
FROM admitted"""

_COPY_ROWS = "SELECT handle, copies, copy_handles FROM {dst}.{view}"


def _grouped_counts(pg: Any, s: str, settings: Mapping[str, str], held: Sequence[int],
                    view: str) -> tuple[int, int | None] | None:
    """Count copies only when every admitted handle is represented exactly once.

    Read the expected and represented counts together. A malformed group or a
    same-count substitution fails the comparison. A failed read returns None.
    """
    import psycopg
    from operating.pg import door
    try:
        with pg.transaction():
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            pg.execute(f"SET LOCAL statement_timeout = {PROBE_MS}")
            if not door.is_v2(pg, s, view):
                return None
            want = pg.execute(
                f"WITH admitted AS (SELECT t.handle AS h FROM {s}.{view} t "
                "WHERE t.ai_ok AND t.access_class = ANY(%s)) " + _PROFILE,
                (list(held),)).fetchone()
            _set_reader(pg, settings)
            rows = _COPY_ROWS.format(dst=sql_views.guarded_schema(s), view=view)
            got = pg.execute(f"""
                WITH grouped AS MATERIALIZED ({rows}),
                admitted AS (
                    SELECT x.h FROM grouped g CROSS JOIN LATERAL unnest(g.copy_handles) x(h)
                ), observed AS ({_PROFILE})
                SELECT observed.*, NOT EXISTS (
                    SELECT 1 FROM grouped WHERE
                    (copies > 0 AND array_ndims(copy_handles) = 1
                     AND copies = cardinality(copy_handles)
                     AND handle = ANY(copy_handles)) IS NOT TRUE
                ) FROM observed""").fetchone()
    except psycopg.Error:
        return None
    # COUNT(DISTINCT) also excludes nulls. Empty vs empty is valid coverage.
    verified = got[3] and want[0] == want[1] and want == got[:3]
    return want[0], got[0] if verified else None


def _door_counts(pg: Any, s: str, settings: Mapping[str, str], views: Sequence[str],
                 held: Sequence[int] = ()) -> dict[str, Any]:
    """Through the AI's guarded views as the AI side's internal role (``plx_sql_internal``:
    the reader's views and door, and the raw records view this check counts, which the
    reader role itself no longer reads, ``sql_views.RAW``): rows per view (None: no view or
    it failed) and the records view's rows per type. Each view is read in its own READ ONLY
    REPEATABLE READ transaction that first counts, as the owner, the table's rows the full
    reader holds (``held``, per view): both sides of the door cross-check are one snapshot,
    so a refresh committing between two reads is never a ``door_mismatch`` (12-12..12-15:
    the delta added purchase orders between the owner's count and the door's, every run)."""
    import psycopg
    dst = sql_views.guarded_schema(s)
    out: dict[str, Any] = {"views": {}, "records": {}, "held": {}}
    for view in views:
        if pg.execute("SELECT to_regclass(%s)", (f"{dst}.{view}",)).fetchone()[0] is None:
            out["views"][view] = None
            continue
        try:
            with pg.transaction():
                pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                pg.execute(f"SET LOCAL statement_timeout = {PROBE_MS}")
                own = None
                if view != "records":
                    own = int(pg.execute(
                        f"SELECT count(*) FROM {s}.{view} t WHERE t.ai_ok AND "
                        "t.access_class = ANY(%s)", (list(held),)).fetchone()[0])
                _set_reader(pg, settings)
                if view == "records":
                    got = pg.execute(f"SELECT type, count(*) FROM {dst}.records "
                                     "GROUP BY 1").fetchall()
                    out["records"] = {t: int(n) for t, n in got}
                    out["views"][view] = sum(out["records"].values())
                else:
                    out["views"][view] = int(pg.execute(
                        f"SELECT count(*) FROM {dst}.{view}").fetchone()[0])
                    out["held"][view] = own
        except psycopg.Error:
            out["views"][view] = None
    return out


def _owner_counts(pg: Any, s: str, held: Sequence[int]) -> dict[str, Any]:
    """Per business table built in ``s``: rows the full reader holds (the door's rule read
    as the owner) and the distinct records of its first read type they were made from."""
    from operating.pg import door
    out: dict[str, Any] = {}
    for name, v in sorted(bv.VIEWS.items()):
        if not v.reads or pg.execute("SELECT to_regclass(%s)", (f"{s}.{name}",)
                                     ).fetchone()[0] is None:
            continue
        prefix = v.reads[0] + ":"
        if v.fill:
            # GROUP BY subquery lets Postgres use Seq Scan + HashAggregate instead of a
            # random-IO Index Scan over emails_ship_object_ids_idx (11 GB -> >120s timeout
            # vs ~10s sequential hash aggregate).
            n = pg.execute(
                f"SELECT count(*) FROM (SELECT t.object_ids[1] FROM {s}.{name} t WHERE "
                "t.ai_ok AND t.excluded IS FALSE AND starts_with(t.object_ids[1], %s) "
                "GROUP BY 1) _d",
                (prefix,),
            ).fetchone()[0]
            out[name] = {"type": v.reads[0], "records": int(n), "rows": None}
            continue
        if not door.is_v2(pg, s, name):
            out[name] = {"type": v.reads[0], "records": 0, "rows": 0}
            continue
        rows, n = pg.execute(
            f"SELECT (SELECT count(*) FROM {s}.{name} t WHERE t.ai_ok AND t.access_class = "
            f"ANY(%s)), (SELECT count(*) FROM (SELECT o FROM {s}.{name} t JOIN {s}.lineage l ON "
            "l.view = %s AND l.handle = t.handle CROSS JOIN unnest(l.object_ids) o WHERE "
            "t.ai_ok AND t.access_class = ANY(%s) AND starts_with(o, %s) GROUP BY 1) _d)",
            (list(held), name, list(held), prefix)).fetchone()
        out[name] = {"type": v.reads[0], "records": int(n), "rows": int(rows)}
    return out


def undecided_counts(pg: Any, s: str) -> dict[str, dict[str, int]]:
    """Per built communications table: rows and rows withheld from the AI as undecided
    (``ai_ok`` NULL)."""
    from operating.pg import business_comms as bc
    out: dict[str, dict[str, int]] = {}
    for view in sorted(bc.SPECS):
        if pg.execute("SELECT to_regclass(%s)", (f"{s}.{view}",)).fetchone()[0] is None:
            continue
        rows, null = pg.execute(f"SELECT count(*), count(*) FILTER (WHERE ai_ok IS NULL) "
                                f"FROM {s}.{view}").fetchone()
        out[view] = {"rows": int(rows), "undecided": int(null)}
    return out


def check(dsn: str, biz: str | None = None, *, now: dt.datetime | None = None
          ) -> dict[str, Any]:
    """The coverage table: per type and per system, with the findings."""
    import psycopg
    from operating.pg import coa_identity
    s = biz or bv.SCHEMA
    now = now or dt.datetime.now(dt.timezone.utc)
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(f"SET statement_timeout = {PROBE_MS}")
        pg.execute(f"SET work_mem = '{WORK_MEM}'")
        catalog = pg.execute(f"SELECT type, systems, rows, newest, declared, tables FROM "
                             f"{s}.record_types WHERE rows > 0 ORDER BY type").fetchall()
        settings, held = full_scope(pg, s)
        owner = _owner_counts(pg, s, held)
        undecided = undecided_counts(pg, s)
        views = ["records", *sorted(n for n, o in owner.items() if o["rows"] is not None)]
        # Only keyed COAs use the grouped contract (door.view_ddl).
        grouped = coa_identity.VIEW in views and coa_identity.has_certificate_key(pg, s)
        if grouped:
            views.remove(coa_identity.VIEW)
        door_got = _door_counts(pg, s, settings, views, held)
        for _ in range(2):
            if door_got["views"].get("records") is not None:
                break
            # the records read failed (timeout, a repack or build holding locks): try again
            time.sleep(RETRY_WAIT_S)
            door_got = _door_counts(pg, s, settings, views, held)
        for name, n in door_got["held"].items():
            # the held rows read in the door's own snapshot (``_door_counts``)
            owner[name]["rows"] = n
        if door_got["views"].get("records") is None:
            # never report every records-only type unreachable (and never keep that as the
            # baseline) because the one read through the door failed: the run did not run
            raise RuntimeError("the records view could not be read through the door")
        if grouped:
            # A refresh may have committed during the other views or a retry.
            # Compare both sides of this view at the same snapshot.
            counts = _grouped_counts(pg, s, settings, held, coa_identity.VIEW)
            if counts is not None:
                owner[coa_identity.VIEW]["rows"], door_got["views"][coa_identity.VIEW] = counts
    findings: list[dict[str, Any]] = []
    for name, o in owner.items():
        seen = door_got["views"].get(name)
        if o["rows"] is not None and seen != o["rows"]:
            findings.append({"kind": "door_mismatch", "view": name, "door": seen,
                             "held": o["rows"]})
    by_type: dict[str, int] = {}
    for o in owner.values():
        by_type[o["type"]] = max(by_type.get(o["type"], 0), o["records"])
    for otype, n in door_got["records"].items():
        by_type[otype] = max(by_type.get(otype, 0), n)
    types = []
    for otype, systems, rows, newest, declared, tables in catalog:
        seen = _parse(newest)
        row = {"type": otype, "systems": list(systems or ()), "tables": list(tables or ()),
               "served": int(rows), "reachable": int(by_type.get(otype, 0)),
               "newest": newest, "declared": bool(declared),
               "age_hours": round((now - seen).total_seconds() / 3600, 1) if seen else None}
        types.append(row)
        if row["reachable"] == 0:
            findings.append({"kind": "unreachable", "type": otype, "systems": row["systems"]})
    systems: dict[str, dict[str, Any]] = {}
    for row in types:
        for name in row["systems"] or ["unknown"]:
            got = systems.setdefault(name, {"system": name, "types": 0, "served": 0,
                                            "reachable": 0, "unreachable_types": []})
            got["types"] += 1
            got["served"] += row["served"]
            got["reachable"] += min(row["reachable"], row["served"])
            if row["reachable"] == 0:
                got["unreachable_types"].append(row["type"])
    return {"schema": STATUS_SCHEMA, "checked_at": now.isoformat(), "types": types,
            "systems": [systems[k] for k in sorted(systems)], "findings": findings,
            "undecided": undecided,
            "summary": {"systems": len(systems), "types": len(types),
                        "reachable_types": sum(r["reachable"] > 0 for r in types),
                        "served": sum(r["served"] for r in types),
                        "reachable": sum(min(r["reachable"], r["served"]) for r in types)}}


def _share(row: Mapping[str, Any]) -> float:
    return min(row["reachable"], row["served"]) / row["served"] if row["served"] else 1.0


def alarming(report: Mapping[str, Any], baseline: Mapping[str, Any] | None
             ) -> list[dict[str, Any]]:
    """What a run alarms on against ``baseline``: a door mismatch, a type whose share
    reachable fell over ``DROP_SHARE`` below its baseline, an unreachable type that was not
    a known gap. With no baseline yet (the first run) every gap is the known starting
    state, listed in ``findings``, never an alarm (11-18: the first run alarmed all 192
    unreachable types and failed its unit)."""
    base = baseline or {}
    shares = base.get("shares") or {}
    known = (set(base.get("known_unreachable") or ()) if baseline is not None else
             {r["type"] for r in report["types"] if r["reachable"] == 0})
    out = [f for f in report["findings"] if f["kind"] == "door_mismatch"]
    for view, c in sorted((report.get("undecided") or {}).items()):
        # absolute, never against a baseline: the rows the AI cannot see until decided
        if c["undecided"] > UNDECIDED_ALARM_ROWS or (
                c["rows"] and c["undecided"] / c["rows"] > UNDECIDED_ALARM_SHARE):
            out.append({"kind": "undecided_text", "view": view, "rows": c["rows"],
                        "undecided": c["undecided"]})
    for row in report["types"]:
        was = shares.get(row["type"])
        if isinstance(was, (int, float)) and _share(row) < was - DROP_SHARE and \
                row["reachable"] > 0:
            out.append({"kind": "dropped", "type": row["type"], "share": round(_share(row), 4),
                        "baseline": was})
        if row["reachable"] == 0 and row["type"] not in known:
            out.append({"kind": "new_unreachable", "type": row["type"],
                        "systems": row["systems"]})
    return out


def next_baseline(report: Mapping[str, Any], baseline: Mapping[str, Any] | None
                  ) -> dict[str, Any]:
    """The baseline after ``report``: the first run's gaps are known; a type's share is
    kept at its best while it alarms (a drop keeps alarming until it recovers) and follows
    the run otherwise; a new gap alarms once (this run) and is known from then on, so it
    never fails every later run (``findings`` keeps listing it); a gap that became
    reachable is no longer known."""
    if baseline is None:
        return {"known_unreachable": sorted(r["type"] for r in report["types"]
                                            if r["reachable"] == 0),
                "shares": {r["type"]: round(_share(r), 4) for r in report["types"]
                           if r["reachable"] > 0}}
    dropped = {f["type"] for f in alarming(report, baseline) if f["kind"] == "dropped"}
    shares = dict(baseline.get("shares") or {})
    for r in report["types"]:
        if r["reachable"] > 0 and r["type"] not in dropped:
            shares[r["type"]] = round(_share(r), 4)
    known = sorted(r["type"] for r in report["types"] if r["reachable"] == 0)
    return {"known_unreachable": known, "shares": shares}


def render(report: Mapping[str, Any], alarms: Sequence[Mapping[str, Any]] = ()) -> str:
    """The coverage as plain text tables (systems, then types), findings last."""
    lines = ["system            types   served  reachable  unreachable types", "-" * 78]
    for s in report["systems"]:
        lines.append(f"{s['system'][:17]:<17} {s['types']:>5} {s['served']:>8} "
                     f"{s['reachable']:>10}  {', '.join(s['unreachable_types'])[:60]}")
    lines += ["", "type                              systems          served  reachable  "
              "tables", "-" * 90]
    for t in report["types"]:
        lines.append(f"{t['type'][:33]:<33} {','.join(t['systems'])[:16]:<16} "
                     f"{t['served']:>7} {t['reachable']:>10}  {','.join(t['tables']) or '-'}")
    sm = report["summary"]
    lines += ["", f"{sm['systems']} systems, {sm['types']} types ({sm['reachable_types']} "
              f"reachable), {sm['reachable']:,} of {sm['served']:,} records reachable"]
    lines += [f"FINDING {json.dumps(f, sort_keys=True)}" for f in report["findings"]]
    lines += [f"ALARM {json.dumps(f, sort_keys=True)}" for f in alarms]
    return "\n".join(lines)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate state key")
    return result


def _read(path: Path) -> dict[str, Any] | None:
    # Only an absent directory entry is missing. A dangling link or lost read is an error.
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError("invalid state file")
    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(value, dict):
        raise ValueError("invalid state")
    return value


def _baseline(home: Path) -> dict[str, Any] | None:
    base = _read(home / "baseline.json")
    if base is None:
        prior = _read(home / "status.json")
        if prior is None or (prior.get("schema") == STATUS_SCHEMA and
                             prior.get("ok") is False and prior.get("baseline_pending") is True):
            return None
        raise ValueError("missing baseline")
    known, shares = base.get("known_unreachable"), base.get("shares")
    if not (isinstance(known, list) and all(isinstance(t, str) and t.strip() for t in known)
            and isinstance(shares, dict) and all(t.strip() and type(v) in (int, float)
                                                 and 0 <= v <= 1 for t, v in shares.items())):
        raise ValueError("invalid baseline")
    return base


def _write(path: Path, doc: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


def run(dsn: str, state_dir: Path) -> dict[str, Any]:
    """One timer run: the check, its alarms against the kept baseline, the status file
    ``ops_alarms`` reads (``ok`` False with the error when the check could not run) and the
    next baseline."""
    home = state_dir / STATUS_DIR
    home.mkdir(parents=True, exist_ok=True)
    pending = False
    try:
        try:
            baseline = _baseline(home)
        except (OSError, ValueError, RecursionError):
            raise ValueError("source coverage baseline unavailable or invalid") from None
        pending = baseline is None
        report = check(dsn)
        # Establish the first baseline before publishing a successful initialization.
        if pending:
            _write(home / "baseline.json", next_baseline(report, None))
    except Exception as exc:   # noqa: BLE001 - the alarm says the check could not run
        status = {"schema": STATUS_SCHEMA, "ok": False,
                  "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                  "error": f"{type(exc).__name__}: {exc}"[:300]}
        if pending:
            status["baseline_pending"] = True
        _write(home / "status.json", status)
        return status
    alarms = alarming(report, baseline)
    status = {**report, "ok": True, "alarms": alarms}
    _write(home / "status.json", status)
    if not pending:
        # Publish an alarm for a newly unreachable type before acknowledging it
        # in the baseline. A failed acknowledgement must leave the alarm in view.
        try:
            _write(home / "baseline.json", next_baseline(report, baseline))
        except OSError:
            status.update(ok=False, error="source coverage baseline could not be saved")
            _write(home / "status.json", status)
    return status


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.source_coverage")
    ap.add_argument("command", nargs="?", choices=("check", "run"), default="check")
    ap.add_argument("--dsn")
    ap.add_argument("--state-dir")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from operating.pg import config
    dsn = args.dsn or config.dsn()
    if args.command == "run":
        if not args.state_dir:
            ap.error("run needs --state-dir")
        status = run(dsn, Path(args.state_dir))
        print(json.dumps({k: status.get(k) for k in ("ok", "checked_at", "summary", "alarms",
                                                      "error")}, default=str))
        return 2 if not status.get("ok") else (1 if status.get("alarms") else 0)
    try:
        report = check(dsn)
    except Exception as exc:   # noqa: BLE001 - the check could not run: say so, exit 2
        print(f"coverage check could not run: {type(exc).__name__}: {exc}"[:500],
              file=sys.stderr)
        return 2
    alarms = alarming(report, None)
    print(json.dumps({**report, "alarms": alarms}, indent=1, default=str) if args.json
          else render(report, alarms))
    return 1 if alarms else 0


if __name__ == "__main__":
    sys.exit(main())
