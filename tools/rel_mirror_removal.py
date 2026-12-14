"""The Rel* mirror rows' removal (owner 12-14): once every reader reads the raw source rows
(``operating.rel_rows``), the ``records`` rows of the removable Rel* types, the links ending at
them and both views' lineage of them go, and the records writer never copies them again.

  plan   [--dsn D]                 what goes (rows and bytes per table), read-only
  dump   --to DIR [--dsn D]        the rows that go, one zstd COPY file per table, and a
                                   manifest (row counts, sha256, the served type choice before);
                                   read-only: the undo
  apply  --dump DIR [--dsn D]      checks first (the dump's files read back to its digests, the
                                   rows that would go are the rows it holds, per type and per
                                   table; migrations 0134-0136 and every link-key index are in),
                                   then the records writer's own
                                   build with the removable types left out (``generic_records
                                   .build``: new tables beside the served ones, swapped in, the
                                   lineage applied by difference, the type choice kept: the
                                   refresh follows it), under the writer's lock; then the side
                                   tables' rows of the gone records (record_dates,
                                   other_records_side)
  undo   --dump DIR [--dsn D]      the served type choice as it was, and the dumped rows back
                                   (a row already there is kept, by each table's key: run twice,
                                   the same rows)

Afterwards ``pg_repack`` of biz.lineage returns the space the lineage deletes freed (the
upkeep's repack, ``plx-pg-upkeep``). Nothing here runs on a schedule; a person runs each step.
Evidence: the steps were run on a writable full copy of the s7d3d standby (12-14 night)."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

S = "biz"
# each table's rows that go: (table, the SELECT of them over the removable types ``%(t)s``;
# the lineage by two hash joins: an OR of two IN lists read it row by row, 20+ min on the copy)
TABLES = (
    ("records", "SELECT * FROM biz.records WHERE type = ANY(%(t)s)"),
    ("record_links", "SELECT * FROM biz.record_links WHERE from_type = ANY(%(t)s) "
                     "OR to_type = ANY(%(t)s)"),
    ("lineage", "SELECT l.* FROM biz.lineage l JOIN biz.records r ON l.view = 'records' AND "
                "l.handle = r.handle WHERE r.type = ANY(%(t)s) UNION ALL SELECT l.* FROM "
                "biz.lineage l JOIN biz.record_links k ON l.view = 'record_links' AND "
                "l.handle = k.handle WHERE k.from_type = ANY(%(t)s) OR k.to_type = ANY(%(t)s)"),
    ("record_dates", "SELECT * FROM biz.record_dates WHERE type = ANY(%(t)s)"),
    ("other_records_side", "SELECT x.* FROM biz.other_records_side x JOIN biz.records r ON "
                           "r.rid = x.rid WHERE r.type = ANY(%(t)s)"),
)
# a session's memory for the lineage's hash joins (12.7M handles: 4 GB of temp files at the
# default work_mem on the copy), and its temp files' bound, on the database's disk (/data)
SESSION = ("SET work_mem = '2GB'", "SET temp_file_limit = '20GB'")


def _session(pg: Any) -> None:
    """``SESSION`` on ``pg``; the temp bound only for a superuser (the setting is theirs; the
    box runs this as one): any other role keeps the server's bound, said in the output."""
    sup = pg.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]
    for stmt in SESSION:
        if sup or "temp_file_limit" not in stmt:
            pg.execute(stmt)
    if not sup:
        print(json.dumps({"note": "not a superuser: the server's temp_file_limit holds"}),
              flush=True)
# the side tables the build does not keep: their rows of the gone records are deleted
SIDE = ("record_dates", "other_records_side")


def _dsn(arg: str | None) -> str:
    from operating.pg import config
    return arg or config.dsn()


def removable() -> list[str]:
    from operating import rel_rows
    return sorted(rel_rows.catalog().removable())


def plan(dsn: str) -> dict[str, Any]:
    import psycopg
    types = removable()
    out: dict[str, Any] = {"removable_types": len(types), "tables": {}}
    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute("SET statement_timeout = '30min'")
        _session(pg)
        for table, where in TABLES:
            if pg.execute("SELECT to_regclass(%s)", (f"{S}.{table}",)).fetchone()[0] is None:
                continue
            total, size = pg.execute(
                f"SELECT (SELECT reltuples::bigint FROM pg_class WHERE oid = %s::regclass), "
                f"pg_total_relation_size(%s::regclass)", (f"{S}.{table}", f"{S}.{table}")
            ).fetchone()
            n = pg.execute(f"SELECT count(*) FROM ({where}) x", {"t": types}).fetchone()[0]
            out["tables"][table] = {"rows_going": int(n), "rows_estimated": int(total),
                                    "bytes": int(size)}
        out["served_choice"] = _notes(pg)
    return out


def _notes(pg: Any) -> dict[str, Any]:
    from operating.pg import generic_records as gr
    return gr.served_notes(pg, S) or {}


def dump(dsn: str, to: Path) -> dict[str, Any]:
    """Every table's rows that go, ``COPY ... TO STDOUT`` (binary) through zstd into ``to``;
    the manifest last (a dump without one is not whole)."""
    import psycopg
    to.mkdir(parents=True, exist_ok=False)
    types = removable()
    manifest: dict[str, Any] = {"made_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                                "removable_types": types, "tables": {}}
    with psycopg.connect(dsn, autocommit=True) as pg:
        _session(pg)
        manifest["served_choice"] = _notes(pg)
        with pg.transaction():
            # one snapshot for every table (the writer may move between them otherwise)
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            manifest["type_rows"] = _type_rows(pg, types)
            for table, where in TABLES:
                if pg.execute("SELECT to_regclass(%s)", (f"{S}.{table}",)).fetchone()[0] is None:
                    continue
                path = to / f"{table}.copy.zst"
                cols = [r[0] for r in pg.execute(
                    "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND "
                    "attnum > 0 AND NOT attisdropped ORDER BY attnum", (f"{S}.{table}",))]
                from psycopg import sql as pgsql
                lit = pgsql.Literal(types).as_string(pg)
                sql = f"COPY ({where.replace('%(t)s', lit)}) TO STDOUT (FORMAT binary)"
                started, rows, digest = time.monotonic(), 0, hashlib.sha256()
                with open(path, "wb") as fh:
                    z = subprocess.Popen(["zstd", "-q", "-3", "-T8", "-c"], stdin=subprocess.PIPE,
                                         stdout=fh)
                    with pg.cursor().copy(sql) as copy:
                        for chunk in copy:
                            z.stdin.write(chunk)
                            digest.update(chunk)
                    z.stdin.close()
                    if z.wait() != 0:
                        raise SystemExit(f"zstd failed on {table}")
                rows = pg.execute(f"SELECT count(*) FROM ({where}) x", {"t": types}).fetchone()[0]
                manifest["tables"][table] = {"file": path.name, "columns": cols,
                                             "rows": int(rows), "raw_sha256": digest.hexdigest(),
                                             "bytes": path.stat().st_size,
                                             "seconds": round(time.monotonic() - started, 1)}
                print(json.dumps({table: manifest["tables"][table]}), flush=True)
    (to / "manifest.json").write_text(json.dumps(manifest, indent=1))
    return manifest


def _type_rows(pg: Any, types: Sequence[str]) -> dict[str, int]:
    """Per removable type, its rows in records (the dump's and the live counts compared)."""
    return {t: int(n) for t, n in pg.execute(
        f"SELECT type, count(*) FROM {S}.records WHERE type = ANY(%s) GROUP BY 1", (types,))}


def _manifest(path: Path) -> dict[str, Any]:
    got = json.loads((path / "manifest.json").read_text())
    for table, e in got["tables"].items():
        if not (path / e["file"]).exists():
            raise SystemExit(f"the dump lacks {e['file']}: not whole, nothing done")
    return got


def verify(pg: Any, path: Path, got: Mapping[str, Any], types: Sequence[str]) -> list[str]:
    """Why the dump is not the undo of what would go now (empty: it is): its files read back
    to the digests it recorded, and the rows that would go now are the rows it holds (per
    removable type in records, per table in all): else dump again."""
    bad = []
    if sorted(got["removable_types"]) != sorted(types):
        bad.append("the dump was made for another set of types")
    for table, e in got["tables"].items():
        digest = hashlib.sha256()
        z = subprocess.Popen(["zstd", "-q", "-d", "-c", str(path / e["file"])],
                             stdout=subprocess.PIPE)
        for chunk in iter(lambda: z.stdout.read(1 << 20), b""):
            digest.update(chunk)
        if z.wait() != 0 or digest.hexdigest() != e["raw_sha256"]:
            bad.append(f"{e['file']} does not read back to the digest the dump recorded")
    live = _type_rows(pg, types)
    if live != {t: int(n) for t, n in (got.get("type_rows") or {}).items()}:
        moved = sorted(t for t in set(live) | set(got.get("type_rows") or {})
                       if live.get(t) != (got.get("type_rows") or {}).get(t))
        bad.append(f"records of {len(moved)} types changed since the dump ({moved[:5]})")
    for table, where in TABLES:
        if table in got["tables"]:
            n = pg.execute(f"SELECT count(*) FROM ({where}) x", {"t": list(types)}).fetchone()[0]
            if int(n) != int(got["tables"][table]["rows"]):
                bad.append(f"{table}: {n} rows would go, the dump holds "
                           f"{got['tables'][table]['rows']}")
    return bad


def preflight(pg: Any) -> list[str]:
    """What must hold before a single row goes: the raw path's function, LEAKPROOF (the
    index serves a reader's filter through the guarded view), and every link-key index."""
    bad = []
    row = pg.execute("SELECT proleakproof FROM pg_proc WHERE oid = "
                     "to_regprocedure('plx_ops.link_key(text)')").fetchone()
    if row is None:
        bad.append("plx_ops.link_key is missing (migration 0134)")
    elif not row[0]:
        bad.append("plx_ops.link_key is not LEAKPROOF (migration 0135)")
    return bad


def apply(dsn: str, dump_dir: Path) -> dict[str, Any]:
    import psycopg
    from operating import rel_rows
    from operating.pg import generic_records as gr
    got = _manifest(dump_dir)
    types = removable()
    with psycopg.connect(dsn, autocommit=True) as pg:
        _session(pg)
        bad = preflight(pg) + verify(pg, dump_dir, got, types)
        served = _notes(pg)
    planned = [x for x in rel_rows.ensure_indexes(dsn, dry_run=True) if x["mode"] == "planned"]
    if planned:
        bad.append(f"{len(planned)} link-key indexes are not built yet "
                   "(python3 -m operating.rel_rows indexes)")
    if bad:
        raise SystemExit("not applied (dump again, or build what is missing): "
                         + "; ".join(bad))
    # the swap applies the lineage by difference over ~55M rows: the session's memory and
    # temp bound (``SESSION``; the build's workers set their own work_mem)
    session = " ".join(f"-c {x.split()[1]}={x.split()[3].strip(chr(39))}" for x in SESSION)
    build_dsn = f"{dsn} options='{session}'"
    choice = {k: served.get(k) for k in gr.CHOICE_KEYS}
    choice["skip_types"] = sorted(set(choice.get("skip_types") or ()) | set(types))
    started = time.monotonic()
    out = gr._locked(dsn, lambda: gr.build(build_dsn, S, choice=choice, narrow=True))
    if isinstance(out, dict) and out.get("skipped"):
        raise SystemExit(f"not applied: {out['skipped']}")
    side: dict[str, int] = {}
    with psycopg.connect(dsn, autocommit=True) as pg:
        for table in SIDE:
            if pg.execute("SELECT to_regclass(%s)", (f"{S}.{table}",)).fetchone()[0] is None:
                continue
            key = "type = ANY(%(t)s)" if table == "record_dates" else \
                f"NOT EXISTS (SELECT 1 FROM {S}.records r WHERE r.rid = x.rid)"
            side[table] = pg.execute(f"DELETE FROM {S}.{table} x WHERE {key}",
                                     {"t": types}).rowcount
    return {"build": out, "side_rows_deleted": side,
            "seconds": round(time.monotonic() - started, 1)}


def undo(dsn: str, dump_dir: Path) -> dict[str, Any]:
    """The served type choice as before the removal (the refresh copies the types again),
    and the dumped rows back now (staged, then inserted where the key is free)."""
    import psycopg
    from operating.pg import door
    from operating.pg import generic_records as gr
    got = _manifest(dump_dir)
    out: dict[str, int] = {}
    # every table's own key: an undo run twice restores each row once (idempotent)
    keys = {"records": "(rid)", "record_links": "(handle)", "lineage": "(view, handle)",
            "record_dates": "(type, rid)", "other_records_side": "(rid)"}
    with psycopg.connect(dsn, autocommit=True) as pg:
        with pg.transaction():
            notes = {**_notes(pg), **{k: got["served_choice"].get(k) for k in gr.CHOICE_KEYS}}
            pg.execute(f"UPDATE {S}.state SET notes = %s WHERE view = 'records'",
                       (json.dumps(notes),))
            for table, e in got["tables"].items():
                cols = ", ".join(f'"{c}"' for c in e["columns"])
                pg.execute(f"CREATE TEMP TABLE undo_rows (LIKE {S}.{table}) ON COMMIT DROP")
                z = subprocess.Popen(["zstd", "-q", "-d", "-c", str(dump_dir / e["file"])],
                                     stdout=subprocess.PIPE)
                with pg.cursor().copy(f"COPY undo_rows ({cols}) FROM STDIN (FORMAT binary)") \
                        as copy:
                    for chunk in iter(lambda: z.stdout.read(1 << 20), b""):
                        copy.write(chunk)
                if z.wait() != 0:
                    raise SystemExit(f"zstd failed on {e['file']}: nothing restored")
                conflict = f"ON CONFLICT {keys[table]} DO NOTHING"
                out[table] = pg.execute(f"INSERT INTO {S}.{table} ({cols}) SELECT {cols} FROM "
                                        f"undo_rows {conflict}").rowcount
                pg.execute("DROP TABLE undo_rows")
            for view in ("records", "record_links"):
                door.recount(pg, S, view)
    return {"restored": out}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 tools/rel_mirror_removal.py")
    ap.add_argument("step", choices=("plan", "dump", "apply", "undo"))
    ap.add_argument("--dsn")
    ap.add_argument("--to")
    ap.add_argument("--dump")
    args = ap.parse_args(argv)
    dsn = _dsn(args.dsn)
    if args.step == "plan":
        got = plan(dsn)
    elif args.step == "dump":
        if not args.to:
            ap.error("dump needs --to DIR (a new folder, on /data2)")
        got = dump(dsn, Path(args.to))
    elif not args.dump:
        ap.error(f"{args.step} needs --dump DIR (the dump's folder)")
    elif args.step == "apply":
        got = apply(dsn, Path(args.dump))
    else:
        got = undo(dsn, Path(args.dump))
    print(json.dumps(got, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    sys.exit(main())
