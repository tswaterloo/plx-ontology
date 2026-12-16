"""PO value history snapshots going forward: ``biz.po_value_snapshots`` (migration 0117) and
its guarded views ``biz_sql.po_value_snapshots`` and ``biz_page.po_value_snapshots``.

Sage keeps only a PO's *outstanding* amount and clears it when the PO closes, so closed Sage
POs whose history predates this table hold ``NULL`` total (never ``0``). Each run of
``snapshot`` captures, for every row in ``biz.purchase_orders`` with a stated non-zero
``total`` and ``total_currency``, a snapshot row on ``snapshot_date`` when either:

* the PO has no earlier snapshot (``snapshot_date < day``), or
* its ``(total, total_currency, status, record_class)`` changed since its latest
  earlier snapshot.

Re-running on the same ``snapshot_date`` replaces only that day's rows idempotently, keeping
all earlier history untouched. History before ``min(snapshot_date)`` is not stated.

Permissions mirror DOOR v2 strictly (fail-closed):

* Each row's ``access_class`` strictly folds the source ``purchase_orders`` row's
  ``access_class`` (``audience_keys``, ``rec_marks``, ``doc_marks``, ``blocked``) AND every
  ``col_class`` marking/need on ``SNAP_COLS``, plus ``ai_ok``. Any missing/malformed class or
  ``door.UNREADABLE`` document-gate token fails closed (``blocked = True``).
* Tightened or changed permissions on ``purchase_orders`` (including on closed POs whose
  ``total`` is now ``NULL``) are propagated onto all historical rows of that ``po_handle``.
* Corresponding ``biz.lineage`` rows are written (folding ``SNAP_COLS`` ``col_objects`` into
  ``read_ids``) so ``door.exclude()`` and ``operating/exclusion_leak.py`` cover every
  historical snapshot row natively.
* Direct grants to reader roles are revoked; ``biz_sql`` and ``biz_page`` views are built via
  ``door.view_ddl``.

CLI: ``python3 -m operating.pg.po_value_snapshots run [--dsn ...] [--date YYYY-MM-DD]``.
Also invoked from ``business_views.refresh`` via ``refresh_snapshots``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Sequence

TABLE = "po_value_snapshots"
SOURCE = "purchase_orders"
ZONE = "America/New_York"
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
SNAP_COLS = ("po_number", "supplier", "vendor_number", "status", "total", "total_currency",
             "source_systems", "record_class")
# what makes a PO's snapshot a change (the one rule: a run's new row, a re-key's merge). The
# number: one record can form another order later (12-15 live: a BC record joined in PO5602
# on 12-08 was its own PO100408 on 12-14; 8 of 5,969 records), whose rows are another order's
ORDER_COLS = ("po_number",)
CHANGE_COLS = ("total", "total_currency", "status", "record_class") + ORDER_COLS
KEY_MIGRATION = "0144_po_value_snapshots_object_key"
BACKUP = f"{TABLE}_pre_rekey"
LINEAGE_BACKUP = f"{TABLE}_lineage_pre_rekey"
READER_ROLES = ("plx_api", "plx_eval", "plx_sql_reader", "plx_page_reader",
                "plx_sql_internal", "plx_page_internal", "plx_rls_reader")

DOC = (
    "Change-tracked purchase order value snapshots going forward (from purchase_orders): one "
    "row per PO when first observed with a stated non-zero total and whenever its total, "
    "currency, status, record class or PO number changes on a later day. Sage clears a PO's amount when closed, "
    "so PO value history before the earliest snapshot_date in this view is NOT stated (never "
    "inferred as 0). One PO (po_object_id) has one row per day its value changed: always "
    "deduplicate to one row per po_object_id (e.g. SELECT DISTINCT ON (po_object_id) ... "
    "ORDER BY po_object_id, snapshot_date DESC for latest, or WHERE snapshot_date <= <date> "
    "for point-in-time) before joining purchase_orders on po_handle = purchase_orders.handle "
    "(po_handle is the order's current handle on every row) or summing; filter record_class "
    "= 'real' for business totals."
)

COLS = (
    ("snapshot_date", "date", "the business day (America/New_York) this PO value was recorded; "
     "history before the earliest snapshot_date is not stated"),
    ("po_object_id", "text", "the purchase order's record: the one key of its history (a "
     "new version of the record is the same PO)"),
    ("po_handle", "text", "the order's current purchase_orders row (join purchase_orders on "
     "handle after deduplicating to one row per po_object_id); kept current on every row"),
    ("po_version_handle", "text", "the version of the order this snapshot read"),
    ("po_number", "text", "canonical PO number at snapshot_date"),
    ("supplier", "text", "supplier name at snapshot_date"),
    ("vendor_number", "text", "vendor number on the PO at snapshot_date"),
    ("status", "text", "PO status at snapshot_date (open, closed, draft, unknown)"),
    ("total", "numeric", "stated PO total recorded on snapshot_date (never NULL, never 0)"),
    ("total_currency", "text", "ISO currency of total (sums never mix currencies)"),
    ("total_basis", "text", "how total was stated on a snapshot before 2026-12-10 (header, "
     "lines); NULL since: purchase_orders.total is the order's copies' own statement, never "
     "a sum of its lines"),
    ("source_systems", "text", "comma-separated source systems of the PO at snapshot_date"),
    ("record_class", "text", "record class at snapshot_date (real, pilot, test)"),
)

_BLOCKED_PATTERN = ((), ("[]",), (), True)


def _schema(name: str) -> str:
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValueError(f"invalid schema: {name!r}")
    return name


def _view() -> Any:
    from operating.pg.business_views import Col
    return SimpleNamespace(name=TABLE, doc=DOC, cols=[Col(*c) for c in COLS], fallback=None)


def _fold_pattern(
    ac_row: tuple[Sequence[str], Sequence[str], Sequence[str], bool],
    cc_row: tuple[Mapping[str, Any] | None, Mapping[str, Any] | None] | None,
    *,
    col_class_missing: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], bool]:
    """Fold a source ``purchase_orders`` row's ``access_classes`` pattern and its
    ``col_classes`` marks/needs on ``SNAP_COLS`` into one fail-closed ``access_classes``
    pattern. Any missing/malformed class or ``door.UNREADABLE`` token fails closed
    (``blocked=True``)."""
    from operating.pg import door
    from operating.pg.ar_daily_snapshots import _parse_marks

    raw_aud = ac_row[0] or ()
    aud: set[str] = set()
    blocked = bool(ac_row[3]) or bool(col_class_missing)
    for k in raw_aud:
        if isinstance(k, str) and k:
            aud.add(k)
        else:
            blocked = True

    rec_marks = set(ac_row[1] or ())
    doc_marks = set(ac_row[2] or ())
    if door.UNREADABLE in doc_marks:
        blocked = True
        doc_marks.discard(door.UNREADABLE)

    col_mark_tokens: set[str] = set()
    if cc_row is not None:
        marks_map, needs_map = cc_row[0] or {}, cc_row[1] or {}
        for col in SNAP_COLS:
            if col in marks_map:
                col_mark_tokens |= _parse_marks(marks_map[col])
            if col in needs_map:
                need = needs_map[col]
                if not isinstance(need, Mapping):
                    blocked = True
                    continue
                # Match door._holds fail-closed semantics: missing or non-False blocked blocks
                if need.get("blocked", True) is not False:
                    blocked = True
                need_aud = need.get("audience_keys")
                if not isinstance(need_aud, (list, tuple)) or any(
                        not isinstance(k, str) or not k for k in need_aud):
                    blocked = True
                else:
                    aud.update(need_aud)
                for rm in need.get("rec_marks") or ():
                    rec_marks.add(rm)
                for dm in need.get("doc_marks") or ():
                    if dm == door.UNREADABLE:
                        blocked = True
                    elif isinstance(dm, str) and dm:
                        doc_marks.add(dm)

    if col_mark_tokens:
        rec_marks.add(json.dumps(sorted(col_mark_tokens), separators=(",", ":")))
    if not rec_marks:
        rec_marks.add("[]")
    if not aud:
        blocked = True
    return (tuple(sorted(aud)),
            tuple(sorted(rec_marks)),
            tuple(sorted(doc_marks)),
            blocked)


def _access_ids(
    write: Any,
    schema: str,
    patterns: Iterable[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], bool]],
) -> dict[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], bool], int]:
    """Resolve/allocate append-only class IDs in ``<schema>.access_classes`` (schema-local,
    never mutating another schema's table)."""
    from operating.pg import door

    want = sorted(set(patterns))
    if not want:
        return {}
    tbl = f"{schema}.{door.CLASSES}"
    with write.transaction():
        write.execute(f"LOCK TABLE {tbl} IN SHARE ROW EXCLUSIVE MODE")
        have = {
            (tuple(a), tuple(r), tuple(d), bool(b)): int(i)
            for i, a, r, d, b in write.execute(
                f"SELECT id, audience_keys, rec_marks, doc_marks, blocked FROM {tbl}"
            ).fetchall()
        }
        nxt = max(have.values(), default=0) + 1
        add = [p for p in want if p not in have]
        if add:
            with write.cursor() as cur:
                cur.executemany(
                    f"INSERT INTO {tbl} (id, audience_keys, rec_marks, doc_marks, blocked) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(nxt + k, list(p[0]), list(p[1]), list(p[2]), p[3]) for k, p in enumerate(add)],
                )
            for k, p in enumerate(add):
                have[p] = nxt + k
    return {p: have[p] for p in want}


def _resolve_day(write: Any, schema: str, snapshot_date: dt.date | None) -> dt.date:
    if snapshot_date is not None:
        return snapshot_date
    row = write.execute(f"SELECT max(as_of) FROM {schema}.{SOURCE}").fetchone()
    if row and row[0] is not None:
        return row[0]
    return write.execute(f"SELECT (now() AT TIME ZONE '{ZONE}')::date").fetchone()[0]


def _sync_lineage(write: Any, schema: str) -> None:
    """Keep ``<schema>.lineage`` rows for ``po_value_snapshots`` in lockstep with the table,
    folding ``SNAP_COLS`` ``col_objects`` into ``read_ids`` so ``door.exclude()`` and
    ``exclusion_leak.py`` cover every historical snapshot row natively."""
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.lineage",)).fetchone()[0] is None:
        return
    write.execute(
        f"DELETE FROM {schema}.lineage l WHERE l.view = %s "
        f"AND NOT EXISTS (SELECT 1 FROM {schema}.{TABLE} s WHERE s.handle = l.handle)",
        (TABLE,),
    )
    write.execute(
        f"""
        INSERT INTO {schema}.lineage
            (view, handle, object_ids, read_ids, col_objects, cites, systems, copies)
        SELECT %(view)s,
               s.handle,
               COALESCE(pl.object_ids, '{{}}'::text[]),
               ARRAY(
                   SELECT DISTINCT id FROM (
                       SELECT unnest(COALESCE(pl.read_ids, '{{}}'::text[])) AS id
                       UNION ALL
                       SELECT jsonb_array_elements_text(e.val) AS id
                       FROM jsonb_each(COALESCE(pl.col_objects, '{{}}'::jsonb)) e(k, val)
                       WHERE e.k = ANY(%(snap_cols)s::text[])
                         AND jsonb_typeof(e.val) = 'array'
                   ) u
                   WHERE id IS NOT NULL AND id <> ''
                   ORDER BY 1
               ),
               '{{}}'::jsonb,
               '{{}}'::jsonb,
               COALESCE(pl.systems, '{{}}'::text[]),
               COALESCE(pl.copies, 0)
        FROM {schema}.{TABLE} s
        LEFT JOIN {schema}.lineage pl
               ON pl.view = %(src)s AND pl.handle = s.po_handle
        WHERE NOT EXISTS (
            SELECT 1 FROM {schema}.lineage l
            WHERE l.view = %(view)s AND l.handle = s.handle
        )
        """,
        {"view": TABLE, "src": SOURCE, "snap_cols": list(SNAP_COLS)},
    )


def _stamp_state(write: Any, schema: str, day: dt.date, total_rows: int) -> None:
    """Record the ``purchase_orders`` build stamp that ``po_value_snapshots`` has caught up to
    in ``<schema>.state`` so ``refresh_snapshots`` self-heals after errors or out-of-band
    builds, and cache watermarks move on manual ``--date`` runs too."""
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.state",)).fetchone()[0] is None:
        return
    src_row = write.execute(
        f"SELECT built_at FROM {schema}.state WHERE view = %s", (SOURCE,)
    ).fetchone()
    stamp = (src_row[0] if src_row and src_row[0]
             else dt.datetime.now(dt.timezone.utc).isoformat())
    digest = f"{day.isoformat()}:{total_rows}"
    write.execute(
        f"""
        INSERT INTO {schema}.state (view, built_at, digest, rows, seconds, notes)
        VALUES (%s, %s, %s, %s, 0, '{{}}'::jsonb)
        ON CONFLICT (view) DO UPDATE
            SET built_at = EXCLUDED.built_at,
                digest = EXCLUDED.digest,
                rows = EXCLUDED.rows
        """,
        (TABLE, stamp, digest, total_rows),
    )


def _cols(cols: Sequence[str], alias: str | None = None) -> str:
    return ", ".join(f"{alias}.{c}" if alias else c for c in cols)


def _changed(a: str, b: str) -> str:
    """SQL: rows ``a`` and ``b`` state another value (``CHANGE_COLS``, the one change rule)."""
    return "(" + " OR ".join(f"{a}.{c} IS DISTINCT FROM {b}.{c}" for c in CHANGE_COLS) + ")"


def _row_handle(alias: str) -> str:
    """SQL: a snapshot row's handle, by its PO's record (never a version) and its day."""
    return f"'{TABLE}:' || {alias}.snapshot_date || ':' || {alias}.po_object_id"


def _same_order(snap: str, po: str) -> str:
    """SQL: snapshot row ``snap`` is of the order the ``purchase_orders`` row ``po`` is (its
    record forms the same order: ``ORDER_COLS``), not of another order the record formed."""
    return "(" + " AND ".join(f"{snap}.{c} IS NOT DISTINCT FROM {po}.{c}"
                              for c in ORDER_COLS) + ")"


def _rehandle(write: Any, schema: str) -> int:
    """Every history row of an order names the order's current ``purchase_orders`` row (the
    join); a row of another order its record formed earlier keeps the handle it read."""
    return write.execute(
        f"UPDATE {schema}.{TABLE} s SET po_handle = o.handle FROM po_snap_obj o JOIN "
        f"{schema}.{SOURCE} po ON po.handle = o.handle WHERE s.po_object_id = o.object_id "
        f"AND {_same_order('s', 'po')} AND s.po_handle IS DISTINCT FROM o.handle").rowcount


def _recount(write: Any, schema: str) -> None:
    from operating.pg import door
    write.execute(f"DELETE FROM {schema}.{door.COUNTS} WHERE view = %s", (TABLE,))
    write.execute(
        f"INSERT INTO {schema}.{door.COUNTS} (view, access_class, col_class, rows) "
        f"SELECT %s, access_class, col_class, count(*) FROM {schema}.{TABLE} GROUP BY 2, 3",
        (TABLE,),
    )


def _key_pending(write: Any, schema: str) -> dict[str, Any] | None:
    """Why a run must not write yet (None: keyed): migration 0144 not applied, or rows the
    re-key has not keyed (said, with the command; never a silent skip)."""
    cols = {r[0] for r in write.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attnum > 0 "
        "AND NOT attisdropped", (f"{schema}.{TABLE}",)).fetchall()}
    if not {"po_object_id", "po_version_handle"} <= cols:
        return {"skipped": f"{schema}.{TABLE} has no po_object_id (apply migration "
                           f"{KEY_MIGRATION})"}
    n = write.execute(f"SELECT count(*) FROM {schema}.{TABLE} WHERE po_object_id IS NULL"
                      ).fetchone()[0]
    if n:
        return {"skipped": f"{n} {schema}.{TABLE} rows wait for the re-key: python3 -m "
                           "operating.pg.po_value_snapshots rekey --apply",
                "unkeyed_rows": n}
    return None


def _po_objects(write: Any, schema: str) -> dict[str, Any]:
    """``po_snap_obj`` (temp, ON COMMIT DROP): each ``purchase_orders`` row's record (handle ->
    object id): the record whose version the row's handle is (``ontology.object_versions``),
    else the one record the row's lineage names. A row neither keys is left out of this run
    and counted (``unkeyed``, with up to 5 of its handles)."""
    versions = write.execute("SELECT to_regclass('ontology.object_versions')").fetchone()[0]
    by_version = ("(SELECT v.object_id FROM ontology.object_versions v WHERE v.l1_handle = "
                  "po.handle ORDER BY (v.superseded_at IS NULL) DESC, v.ver DESC LIMIT 1)"
                  if versions is not None else "NULL::text")
    write.execute(
        f"CREATE TEMP TABLE po_snap_all ON COMMIT DROP AS SELECT po.handle, {by_version} AS "
        "by_version, CASE WHEN cardinality(l.object_ids) = 1 THEN l.object_ids[1] END AS "
        f"by_lineage FROM {schema}.{SOURCE} po LEFT JOIN {schema}.lineage l ON "
        "l.view = %s AND l.handle = po.handle", (SOURCE,))
    write.execute("CREATE TEMP TABLE po_snap_obj ON COMMIT DROP AS SELECT handle, "
                  "coalesce(by_version, by_lineage) AS object_id FROM po_snap_all "
                  "WHERE coalesce(by_version, by_lineage) IS NOT NULL")
    write.execute("CREATE UNIQUE INDEX ON po_snap_obj (handle)")
    write.execute("CREATE INDEX ON po_snap_obj (object_id)")
    n_version, n_lineage, n_none = write.execute(
        "SELECT count(by_version), count(*) FILTER (WHERE by_version IS NULL AND by_lineage "
        "IS NOT NULL), count(*) FILTER (WHERE by_version IS NULL AND by_lineage IS NULL) "
        "FROM po_snap_all").fetchone()
    sample = [r[0] for r in write.execute(
        "SELECT handle FROM po_snap_all WHERE by_version IS NULL AND by_lineage IS NULL "
        "ORDER BY handle LIMIT 5").fetchall()]
    out: dict[str, Any] = {"by_version": n_version, "by_lineage": n_lineage, "unkeyed": n_none}
    if sample:
        out["unkeyed_handles_first_5"] = sample
    return out


def _revoke_readers(write: Any, table: str) -> None:
    write.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
    for role in READER_ROLES:
        if write.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
            write.execute(f'REVOKE ALL ON {table} FROM "{role}"')


class RekeyRefused(RuntimeError):
    """The re-key found a row it cannot key or a count that does not verify: nothing written."""


def _old_rows_keys(write: Any, schema: str) -> dict[str, str]:
    """{snapshot row handle: its PO's object id} for every unkeyed row: the record whose
    version its ``po_handle`` is, else the one record among those its lineage names whose
    current version is the same record as ``po_handle`` (``unversioned``: the handle less its
    version), else the one record its lineage names. A row none of these keys to exactly one
    record refuses the whole re-key (``RekeyRefused``)."""
    from operating.work_types import unversioned
    rows = write.execute(
        f"SELECT s.handle, s.po_handle, coalesce(l.object_ids, '{{}}'::text[]), "
        "(SELECT v.object_id FROM ontology.object_versions v WHERE v.l1_handle = s.po_handle "
        "ORDER BY (v.superseded_at IS NULL) DESC, v.ver DESC LIMIT 1) "
        f"FROM {schema}.{TABLE} s LEFT JOIN {schema}.lineage l ON l.view = %s AND "
        "l.handle = s.handle WHERE s.po_object_id IS NULL", (TABLE,)).fetchall()
    members = sorted({o for _h, _p, oids, _v in rows for o in oids})
    current: dict[str, set[str]] = {}
    if members:
        for oid, h in write.execute(
                "SELECT object_id, l1_handle FROM ontology.object_versions WHERE "
                "object_id = ANY(%s) AND superseded_at IS NULL", (members,)).fetchall():
            current.setdefault(oid, set()).add(unversioned(h))
    keys: dict[str, str] = {}
    refused: list[str] = []
    for handle, po_handle, oids, by_version in rows:
        if by_version:
            keys[handle] = by_version
            continue
        same = sorted(o for o in oids if unversioned(po_handle) in current.get(o, ()))
        if len(same) == 1:
            keys[handle] = same[0]
        elif not same and len(oids) == 1:
            keys[handle] = oids[0]
        else:
            refused.append(handle)
    if refused:
        raise RekeyRefused(f"{len(refused)} of {len(rows)} rows name no one PO record "
                           f"(first: {refused[:5]}): nothing re-keyed")
    return keys


def rekey(write: Any, schema: str = "biz", *, apply: bool = False) -> dict[str, Any]:
    """Key every unkeyed row by its PO's record (``_old_rows_keys``) and merge each PO's
    history: a row stating what the PO's previous row (by day) stated (``CHANGE_COLS``) is
    the same value seen under another version, and goes; ``po_handle`` becomes the order's
    current row, ``po_version_handle`` keeps the version read, the row handle and its lineage
    follow, and the key becomes (snapshot_date, po_object_id). The table and its lineage are
    copied first (``BACKUP``, ``LINEAGE_BACKUP``; ``undo`` puts them back). Verified before
    commit: every row keyed, rows after = rows before - merged, the same POs, and at every
    day a row had, the PO's value at that day reads the same after as before; anything else
    raises (nothing written). ``apply=False``: the same run, rolled back (the report only)."""
    schema = _schema(schema)
    waiting = _key_pending(write, schema)
    if waiting is None:
        return {"already_keyed": True}
    if "unkeyed_rows" not in waiting:
        return waiting
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.{BACKUP}",)).fetchone()[0]:
        return {"skipped": f"{schema}.{BACKUP} exists (a re-key not undone): undo first"}
    out: dict[str, Any] = {"applied": apply}

    class _DryRun(Exception):
        pass
    try:
        with write.transaction():
            write.execute(f"LOCK TABLE {schema}.{TABLE} IN EXCLUSIVE MODE")
            before = write.execute(f"SELECT count(*), count(DISTINCT po_handle) FROM "
                                   f"{schema}.{TABLE}").fetchone()
            write.execute(f"CREATE TABLE {schema}.{BACKUP} AS TABLE {schema}.{TABLE}")
            write.execute(f"CREATE TABLE {schema}.{LINEAGE_BACKUP} AS SELECT * FROM "
                          f"{schema}.lineage WHERE view = %s", (TABLE,))
            for t in (BACKUP, LINEAGE_BACKUP):
                _revoke_readers(write, f"{schema}.{t}")
            keys = _old_rows_keys(write, schema)
            write.execute("CREATE TEMP TABLE po_rekey (handle text PRIMARY KEY, object_id "
                          "text NOT NULL) ON COMMIT DROP")
            with write.cursor() as cur:
                with cur.copy("COPY po_rekey (handle, object_id) FROM STDIN") as cp:
                    for h, o in keys.items():
                        cp.write_row((h, o))
            write.execute(f"UPDATE {schema}.{TABLE} s SET po_object_id = k.object_id, "
                          "po_version_handle = s.po_handle FROM po_rekey k "
                          "WHERE k.handle = s.handle")
            # the same value seen again under another version of the record: merged
            merged = write.execute(
                f"DELETE FROM {schema}.{TABLE} s USING (SELECT handle, "
                f"(lag(snapshot_date) OVER w) IS NOT NULL AND NOT "
                f"({' OR '.join(f'{c} IS DISTINCT FROM lag({c}) OVER w' for c in CHANGE_COLS)})"
                f" AS same FROM {schema}.{TABLE} WINDOW w AS (PARTITION BY po_object_id "
                "ORDER BY snapshot_date)) d WHERE d.handle = s.handle AND d.same").rowcount
            write.execute(f"DELETE FROM {schema}.lineage l WHERE l.view = %s AND NOT EXISTS "
                          f"(SELECT 1 FROM {schema}.{TABLE} s WHERE s.handle = l.handle)",
                          (TABLE,))
            keyed = _po_objects(write, schema)
            rehandled = _rehandle(write, schema)
            write.execute(f"CREATE TEMP TABLE po_rehandle ON COMMIT DROP AS SELECT handle "
                          f"AS old, {_row_handle('s')} AS new FROM {schema}.{TABLE} s")
            write.execute(f"UPDATE {schema}.lineage l SET handle = r.new FROM po_rehandle r "
                          "WHERE l.view = %s AND l.handle = r.old AND r.old <> r.new", (TABLE,))
            write.execute(f"UPDATE {schema}.{TABLE} s SET handle = r.new FROM po_rehandle r "
                          "WHERE s.handle = r.old AND r.old <> r.new")
            write.execute(f"ALTER TABLE {schema}.{TABLE} DROP CONSTRAINT {TABLE}_pkey")
            write.execute(f"ALTER TABLE {schema}.{TABLE} ALTER COLUMN po_object_id SET NOT NULL")
            write.execute(f"ALTER TABLE {schema}.{TABLE} ADD CONSTRAINT {TABLE}_pkey "
                          "PRIMARY KEY (snapshot_date, po_object_id)")
            after = write.execute(f"SELECT count(*), count(DISTINCT po_object_id) FROM "
                                  f"{schema}.{TABLE}").fetchone()
            # every old row's day reads the PO's same value after the merge
            differs = write.execute(
                f"SELECT count(*) FROM {schema}.{BACKUP} b JOIN po_rekey k ON "
                f"k.handle = b.handle LEFT JOIN LATERAL (SELECT {_cols(CHANGE_COLS)} FROM "
                f"{schema}.{TABLE} a WHERE a.po_object_id = k.object_id AND a.snapshot_date "
                "<= b.snapshot_date ORDER BY a.snapshot_date DESC LIMIT 1) a ON true "
                f"WHERE a.total IS NULL OR {_changed('a', 'b')}").fetchone()[0]
            lineage_missing = write.execute(
                f"SELECT count(*) FROM {schema}.{TABLE} s WHERE NOT EXISTS (SELECT 1 FROM "
                f"{schema}.lineage l WHERE l.view = %s AND l.handle = s.handle)",
                (TABLE,)).fetchone()[0]
            out.update({"rows_before": before[0], "po_handles_before": before[1],
                        "rows_keyed": len(keys), "rows_merged": merged,
                        "rows_after": after[0], "pos_after": after[1],
                        "rows_rehandled": rehandled, "current_rows": keyed,
                        "rows_of_pos_no_longer_listed": write.execute(
                            f"SELECT count(*) FROM {schema}.{TABLE} s WHERE NOT EXISTS (SELECT "
                            f"1 FROM {schema}.{SOURCE} p WHERE p.handle = s.po_handle)"
                        ).fetchone()[0],
                        "days_reading_otherwise": differs,
                        "rows_without_lineage": lineage_missing,
                        "backup": [f"{schema}.{BACKUP}", f"{schema}.{LINEAGE_BACKUP}"]})
            pos_before = len(set(keys.values()))
            if (len(keys) != before[0] or after[0] != before[0] - merged
                    or after[1] != pos_before or differs or lineage_missing):
                raise RekeyRefused(f"the re-key does not verify, nothing written: {out}")
            _recount(write, schema)
            from operating.pg import door
            if door.present(write, schema):
                door._bump(write, schema)
            if not apply:
                raise _DryRun()
    except _DryRun:
        out["rolled_back"] = "dry run: nothing written (--apply writes it)"
    return out


def undo_rekey(write: Any, schema: str = "biz") -> dict[str, Any]:
    """Put back the table and its lineage as the re-key found them (``BACKUP``,
    ``LINEAGE_BACKUP``), its old key (snapshot_date, po_handle), then drop the copies. Rows
    written after the re-key go with it (the code before the re-key writes them again). Any
    access class tightened since is propagated again by the next run; the door is told now."""
    schema = _schema(schema)
    if not write.execute("SELECT to_regclass(%s)", (f"{schema}.{BACKUP}",)).fetchone()[0]:
        return {"skipped": f"no {schema}.{BACKUP}: nothing to undo"}
    from operating.pg import door
    with write.transaction():
        write.execute(f"LOCK TABLE {schema}.{TABLE} IN EXCLUSIVE MODE")
        dropped = write.execute(f"DELETE FROM {schema}.{TABLE}").rowcount
        write.execute(f"DELETE FROM {schema}.lineage WHERE view = %s", (TABLE,))
        write.execute(f"ALTER TABLE {schema}.{TABLE} DROP CONSTRAINT {TABLE}_pkey")
        write.execute(f"ALTER TABLE {schema}.{TABLE} ALTER COLUMN po_object_id DROP NOT NULL")
        cols = [r[0] for r in write.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(%s) AND attnum > 0 "
            "AND NOT attisdropped ORDER BY attnum", (f"{schema}.{BACKUP}",)).fetchall()]
        restored = write.execute(
            f"INSERT INTO {schema}.{TABLE} ({', '.join(cols)}) SELECT {', '.join(cols)} "
            f"FROM {schema}.{BACKUP}").rowcount
        write.execute(f"INSERT INTO {schema}.lineage SELECT * FROM {schema}.{LINEAGE_BACKUP}")
        write.execute(f"ALTER TABLE {schema}.{TABLE} ADD CONSTRAINT {TABLE}_pkey "
                      "PRIMARY KEY (snapshot_date, po_handle)")
        write.execute(f"DROP TABLE {schema}.{BACKUP}, {schema}.{LINEAGE_BACKUP}")
        _recount(write, schema)
        if door.present(write, schema):
            door.ensure(write, schema)
            door.bump_revoked(write, schema)
    return {"rows_dropped": dropped, "rows_restored": restored}


def snapshot(write: Any, schema: str = "biz",
             snapshot_date: dt.date | None = None) -> dict[str, Any]:
    """Snapshot stated non-zero PO values from ``<schema>.purchase_orders`` into
    ``<schema>.po_value_snapshots`` for ``snapshot_date`` (default: ``max(as_of)``).
    Propagates permission changes onto all historical rows (including closed POs), writes
    ``lineage`` rows for DOOR v2 exclusion coverage, writes a new row for every newly valued
    or changed PO, updates ``class_counts`` and ``door`` stamps. Idempotent per day."""
    from operating.pg import door

    schema = _schema(schema)
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.{TABLE}",)).fetchone()[0] is None:
        return {"skipped": f"{schema}.{TABLE} missing (apply migration 0117)"}
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.{SOURCE}",)).fetchone()[0] is None:
        return {"skipped": f"{schema}.{SOURCE} missing"}
    waiting = _key_pending(write, schema)
    if waiting:
        return waiting

    with write.transaction():
        day = _resolve_day(write, schema, snapshot_date)
        keyed = _po_objects(write, schema)
        old_by_handle = {
            h: (int(ac), bool(ai))
            for h, ac, ai in write.execute(
                f"SELECT handle, access_class, ai_ok FROM {schema}.{TABLE}"
            ).fetchall()
        }

        # Read every distinct (access_class, col_class) across both valued POs AND already-
        # snapshotted POs (including closed POs whose total is now NULL) so permission
        # tightening always propagates retroactively.
        pairs = write.execute(
            f"""
            SELECT DISTINCT po.access_class, po.col_class
            FROM {schema}.{SOURCE} po
            WHERE (po.total IS NOT NULL AND po.total <> 0 AND po.total_currency IS NOT NULL)
               OR EXISTS (SELECT 1 FROM {schema}.{TABLE} s JOIN po_snap_obj o
                          ON o.object_id = s.po_object_id WHERE o.handle = po.handle)
            """
        ).fetchall()
        ac_ids = sorted({int(a) for a, _ in pairs})
        cc_ids = sorted({int(c) for _, c in pairs if c})

        ac_rows: dict[int, tuple[Any, Any, Any, bool]] = {}
        if ac_ids:
            for r in write.execute(
                f"SELECT id, audience_keys, rec_marks, doc_marks, blocked "
                f"FROM {schema}.{door.CLASSES} WHERE id = ANY(%s)", (ac_ids,)
            ).fetchall():
                ac_rows[int(r[0])] = (r[1], r[2], r[3], bool(r[4]))

        cc_rows: dict[int, tuple[Any, Any]] = {}
        if cc_ids:
            for r in write.execute(
                f"SELECT id, marks, needs FROM {schema}.{door.COL_CLASSES} "
                f"WHERE id = ANY(%s)", (cc_ids,)
            ).fetchall():
                cc_rows[int(r[0])] = (r[1], r[2])

        folded: dict[tuple[int, int], tuple[tuple[str, ...], tuple[str, ...],
                                            tuple[str, ...], bool]] = {}
        for a, c in pairs:
            ai, ci = int(a), int(c)
            ac = ac_rows.get(ai)
            if ac is None:
                folded[(ai, ci)] = _BLOCKED_PATTERN
            else:
                folded[(ai, ci)] = _fold_pattern(
                    ac, cc_rows.get(ci), col_class_missing=(ci != 0 and ci not in cc_rows)
                )

        resolved_ids = _access_ids(write, schema, folded.values()) if folded else {}
        write.execute(
            "CREATE TEMP TABLE po_snap_map (src_ac integer, src_cc integer, "
            "dst_ac integer) ON COMMIT DROP"
        )
        if folded:
            with write.cursor() as cur:
                cur.executemany(
                    "INSERT INTO po_snap_map VALUES (%s, %s, %s)",
                    [(a, c, resolved_ids[p]) for (a, c), p in folded.items()],
                )

        # Propagate current (access_class, ai_ok) from purchase_orders onto ALL existing
        # historical snapshot rows of the same PO record (including closed POs with NULL
        # total, and rows read from an older version of the record).
        propagated = write.execute(
            f"""
            UPDATE {schema}.{TABLE} s
            SET access_class = m.dst_ac,
                ai_ok = po.ai_ok
            FROM po_snap_obj o
            JOIN {schema}.{SOURCE} po ON po.handle = o.handle
            JOIN po_snap_map m ON m.src_ac = po.access_class AND m.src_cc = po.col_class
            WHERE s.po_object_id = o.object_id AND {_same_order("s", "po")}
              AND (s.access_class IS DISTINCT FROM m.dst_ac OR s.ai_ok IS DISTINCT FROM po.ai_ok)
            """
        ).rowcount
        rehandled = _rehandle(write, schema)

        # Latest snapshot strictly before ``day`` per po_handle, so unchanged POs do not
        # duplicate across days while every new PO or value/status change is recorded.
        write.execute(
            f"""
            CREATE TEMP TABLE po_snap_day ON COMMIT DROP AS
            WITH prev AS (
                SELECT DISTINCT ON (po_object_id) po_object_id, {_cols(CHANGE_COLS)}
                FROM {schema}.{TABLE}
                WHERE snapshot_date < %(day)s::date
                ORDER BY po_object_id, snapshot_date DESC
            ),
            cur AS (
                SELECT %(day)s::date AS snapshot_date,
                       o.object_id AS po_object_id,
                       po.handle AS po_handle,
                       po.handle AS po_version_handle,
                       po.po_number,
                       po.supplier,
                       po.vendor_number,
                       po.status,
                       po.total,
                       po.total_currency,
                       NULL::text AS total_basis,
                       po.source_systems,
                       po.record_class,
                       m.dst_ac AS access_class,
                       0::integer AS col_class,
                       po.ai_ok AS ai_ok
                FROM {schema}.{SOURCE} po
                JOIN po_snap_obj o ON o.handle = po.handle
                JOIN po_snap_map m ON m.src_ac = po.access_class AND m.src_cc = po.col_class
                WHERE po.total IS NOT NULL AND po.total <> 0 AND po.total_currency IS NOT NULL
            )
            SELECT c.*, {_row_handle("c")} AS handle
            FROM cur c
            LEFT JOIN prev p ON p.po_object_id = c.po_object_id
            WHERE p.po_object_id IS NULL OR {_changed("p", "c")}
            """,
            {"day": day},
        )

        removed = write.execute(
            f"DELETE FROM {schema}.{TABLE} WHERE snapshot_date = %s", (day,)
        ).rowcount
        added = write.execute(
            f"INSERT INTO {schema}.{TABLE} "
            "(snapshot_date, po_object_id, po_handle, po_version_handle, po_number, supplier, "
            "vendor_number, status, total, total_currency, total_basis, source_systems, "
            "record_class, access_class, col_class, ai_ok, handle) "
            "SELECT snapshot_date, po_object_id, po_handle, po_version_handle, po_number, "
            "supplier, vendor_number, status, total, total_currency, total_basis, "
            "source_systems, record_class, access_class, col_class, ai_ok, handle "
            "FROM po_snap_day"
        ).rowcount
        _sync_lineage(write, schema)

        total_rows = write.execute(f"SELECT count(*) FROM {schema}.{TABLE}").fetchone()[0]
        tracked_pos = write.execute(
            f"SELECT count(DISTINCT po_object_id) FROM {schema}.{TABLE}"
        ).fetchone()[0]
        earliest = write.execute(
            f"SELECT min(snapshot_date) FROM {schema}.{TABLE}"
        ).fetchone()[0]

        _recount(write, schema)
        _stamp_state(write, schema, day, total_rows)

        new_by_handle = {
            h: (int(ac), bool(ai))
            for h, ac, ai in write.execute(
                f"SELECT handle, access_class, ai_ok FROM {schema}.{TABLE}"
            ).fetchall()
        }
        revoked = any(new_by_handle.get(h) != prev for h, prev in old_by_handle.items())
        if door.present(write, schema):
            if revoked:
                door.ensure(write, schema)
                door.bump_revoked(write, schema)
            elif added > 0 or removed > 0 or propagated > 0 or rehandled > 0:
                door._bump(write, schema)
        if keyed["unkeyed"]:   # said every run: those orders are not snapshotted until keyed
            print(json.dumps({"po_value_snapshots_unkeyed": keyed}), file=sys.stderr,
                  flush=True)

        return {
            "snapshot_date": day.isoformat(),
            "removed_rows": removed,
            "added_rows": added,
            "propagated_rows": propagated,
            "rehandled_rows": rehandled,
            "keyed": keyed,
            "total_rows": total_rows,
            "tracked_pos": tracked_pos,
            "earliest_snapshot_date": earliest.isoformat() if earliest else None,
        }


def ensure_views(write: Any, schema: str = "biz") -> dict[str, bool]:
    """Create/update guarded views ``<schema>_sql.po_value_snapshots`` (``plx_sql_reader``,
    ``ai_only=True``) and ``<schema>_page.po_value_snapshots`` (``plx_page_reader``,
    ``ai_only=False``) via ``door.view_ddl``."""
    from operating.pg import door, sql_views

    schema = _schema(schema)
    if write.execute("SELECT to_regclass(%s)", (f"{schema}.{TABLE}",)).fetchone()[0] is None:
        return {"sql": False, "page": False}

    v = _view()
    dst = sql_views.guarded_schema(schema)
    page = sql_views.page_schema(schema)
    out = {"sql": False, "page": False}
    made_any = False

    with write.transaction():
        if write.execute("SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is not None:
            made = sql_views.put(write, f"{dst}.{TABLE}",
                                 door.view_ddl(write, v, schema, dst, ai_only=True))
            sql_views.grant_select(write, sql_views.ROLE, f"{dst}.{TABLE}")
            out["sql"] = True
            made_any |= made
        if write.execute("SELECT to_regnamespace(%s)", (page,)).fetchone()[0] is not None:
            made = sql_views.put(write, f"{page}.{TABLE}",
                                 door.view_ddl(write, v, schema, page, ai_only=False))
            sql_views.grant_select(write, sql_views.PAGE_ROLE, f"{page}.{TABLE}")
            out["page"] = True
            made_any |= made
        if made_any:
            door._bump(write, schema)
    return out


def run(write: Any, schema: str = "biz",
        snapshot_date: dt.date | None = None) -> dict[str, Any]:
    """Write today's PO value snapshot and ensure both guarded views."""
    out = snapshot(write, schema=schema, snapshot_date=snapshot_date)
    if "skipped" not in out:
        out["views"] = ensure_views(write, schema=schema)
    return out


def _po_needs_snapshot(meta: Any, schema: str, rebuilt: set[str]) -> bool:
    """Whether ``po_value_snapshots`` should run: source rebuilt, table empty, guarded view
    missing, or ``purchase_orders`` built more recently than our last recorded state stamp."""
    from operating.pg import sql_views

    if SOURCE in rebuilt:
        return True
    if not meta.execute(f"SELECT EXISTS (SELECT 1 FROM {schema}.{TABLE})").fetchone()[0]:
        return True
    dst = sql_views.guarded_schema(schema)
    if (meta.execute("SELECT to_regnamespace(%s)", (dst,)).fetchone()[0] is not None
            and meta.execute("SELECT to_regclass(%s)", (f"{dst}.{TABLE}",)).fetchone()[0] is None):
        return True
    page = sql_views.page_schema(schema)
    if (meta.execute("SELECT to_regnamespace(%s)", (page,)).fetchone()[0] is not None
            and meta.execute("SELECT to_regclass(%s)", (f"{page}.{TABLE}",)).fetchone()[0] is None):
        return True
    if meta.execute("SELECT to_regclass(%s)", (f"{schema}.state",)).fetchone()[0] is not None:
        stamps = dict(meta.execute(
            f"SELECT view, built_at FROM {schema}.state WHERE view IN (%s, %s)",
            (SOURCE, TABLE),
        ).fetchall())
        if stamps.get(SOURCE) and stamps.get(TABLE) != stamps.get(SOURCE):
            return True
    return False


def refresh_snapshots(meta: Any, schema: str, remade: Iterable[str], when: dt.date,
                      out: dict[str, Any]) -> None:
    """Hook called by ``business_views.refresh``: run AR balance and PO value snapshots
    when their tables exist and their source view rebuilt, baseline/views are absent, or a
    previous run failed. Errors are reported in ``out`` and never fail the refresh."""
    schema = _schema(schema)
    rebuilt = set(remade)
    from operating.pg import ar_daily_snapshots

    if meta.execute(f"SELECT to_regclass('{schema}.ar_daily_snapshots')").fetchone()[0] is not None:
        if "customer_balances" in rebuilt or not meta.execute(
                f"SELECT EXISTS (SELECT 1 FROM {schema}.ar_daily_snapshots "
                "WHERE snapshot_date = %s)", (when,)).fetchone()[0]:
            try:
                out["ar_daily_snapshots"] = ar_daily_snapshots.run(meta, schema=schema)
            except Exception as exc:  # noqa: BLE001 - reported; never fails the refresh
                out["ar_daily_snapshots_failed"] = f"{type(exc).__name__}: {exc}"
                print(json.dumps({"ar_daily_snapshots_failed": out["ar_daily_snapshots_failed"]}),
                      file=sys.stderr, flush=True)

    if meta.execute(f"SELECT to_regclass('{schema}.{TABLE}')").fetchone()[0] is not None:
        if _po_needs_snapshot(meta, schema, rebuilt):
            try:
                out[TABLE] = run(meta, schema=schema)
            except Exception as exc:  # noqa: BLE001 - reported; never fails the refresh
                out[f"{TABLE}_failed"] = f"{type(exc).__name__}: {exc}"
                print(json.dumps({f"{TABLE}_failed": out[f"{TABLE}_failed"]}),
                      file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="po_value_snapshots")
    ap.add_argument("command", choices=("run", "rekey"))
    ap.add_argument("--apply", action="store_true",
                    help="rekey: write it (without: the same run, rolled back, reported)")
    ap.add_argument("--undo", action="store_true",
                    help="rekey: put back the table as the re-key found it")
    ap.add_argument("--dsn")
    ap.add_argument("--schema", default="biz")
    ap.add_argument("--date", dest="snapshot_date",
                    help="Override snapshot_date (YYYY-MM-DD); default max(as_of)")
    args = ap.parse_args(argv)
    day = dt.date.fromisoformat(args.snapshot_date) if args.snapshot_date else None
    import psycopg
    from operating.pg import config
    with psycopg.connect(args.dsn or config.dsn(), autocommit=True) as write:
        write.execute("SET statement_timeout = 300000")
        try:
            if args.command == "rekey":
                got = (undo_rekey(write, schema=args.schema) if args.undo
                       else rekey(write, schema=args.schema, apply=args.apply))
            else:
                got = run(write, schema=args.schema, snapshot_date=day)
        except RekeyRefused as exc:
            print(json.dumps({"po_value_snapshots_rekey_refused": str(exc)}), file=sys.stderr)
            return 1
        except psycopg.Error as exc:
            print(json.dumps({"po_value_snapshots_failed": f"{type(exc).__name__}: {exc}"}),
                  file=sys.stderr)
            return 1
    print(json.dumps(got))
    return 0


if __name__ == "__main__":
    sys.exit(main())
