"""Parity of the business views reading ``Rel*`` types: built from the stored cells
(``value_cells``, as before ``operating.pg.raw_cells``) and from the raw rows, on a Spark's
standby (read-only; never the box). Nothing is written: each view's rows are made
(``View.build``) and resolved with their access classes, column classes and lineage
(``business_views_access._resolved_rows``) as the build would write them, then hashed.

Per view: rows in each arm, rows only in one arm, rows that differ, a hash per column of each
arm (equal: the column holds the same value on every row), and build seconds per arm. Per
``Rel*`` type read: records and cells of the two reads compared (``Reader.stored_records``
against the raw read, same call), what differs counted by attribute. Output: counts, hashes,
seconds and up to 3 handles / record ids per kind of difference; no value leaves the Spark.

  python3 tools/raw_cells_parity.py --out DIR [--view NAME]... [--order stored-first|raw-first]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _h(value: Any) -> int:
    return int.from_bytes(hashlib.blake2b(
        json.dumps(value, sort_keys=True, default=str).encode(), digest_size=8).digest(), "big")


def _canon_pattern(pat: Any) -> Any:
    keys, marks, doc, blocked = pat
    return [sorted(keys), sorted(marks), list(doc), bool(blocked)]


def _canon(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canon(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_canon(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    return value


TRIES = 3


def _retried(work: Any) -> Any:
    """``work()``, again (up to ``TRIES``) when the standby cancels a long read to replay
    (a recovery conflict: the standby's, not the read's)."""
    for attempt in range(TRIES):
        try:
            return work()
        except Exception as exc:  # noqa: BLE001 - only a recovery conflict is retried
            if "conflict with recovery" not in str(exc) or attempt + 1 == TRIES:
                raise
            print(f"retry after a recovery conflict ({attempt + 1})", flush=True)
            time.sleep(30)


def view_digest(name: str, reader: Any, pg: Any, as_of: Any) -> dict[str, Any]:
    """handle -> row hash, column -> hash sum, rows, seconds of one arm's build."""
    from operating.pg import business_views as bv
    from operating.pg import business_views_access as acc
    from operating.search.document_marks import DOCUMENT_TYPES
    v = bv.VIEWS[name]
    names = [c.name for c in v.cols] + ["handle", "access_class", "col_class", "ai_ok",
                                        *(f"lineage.{c}" for c in bv.LINEAGE_COLS)]
    started = time.monotonic()
    by_handle: dict[str, int] = {}
    col_sum = [0] * len(names)
    dup = 0
    notes: Counter = Counter()
    chunk: list[Any] = []

    def put(rows: list[Any]) -> None:
        nonlocal dup
        for vals, pat, cm, ai_ok, lin in acc._resolved_rows(rows, v, name, reader, pg,
                                                             DOCUMENT_TYPES, notes):
            cells = [*vals[:len(v.cols) + 1], _canon_pattern(pat), _canon(cm), ai_ok,
                     *(_canon(x) for x in lin)]
            hashes = [_h([i, c]) for i, c in enumerate(cells)]
            handle = vals[len(v.cols)]
            if handle in by_handle:
                dup += 1
            by_handle[handle] = _h(hashes) ^ by_handle.get(handle, 0)
            for i, x in enumerate(hashes):
                col_sum[i] = (col_sum[i] + x) % (1 << 64)

    for row in v.build(reader, as_of):
        chunk.append(row)
        if len(chunk) >= 5000:
            put(chunk)
            chunk = []
    put(chunk)
    return {"rows": len(by_handle) + dup, "dup_handles": dup, "by_handle": by_handle,
            "cols": dict(zip(names, col_sum)), "seconds": round(time.monotonic() - started, 1),
            "notes": dict(notes)}


TYPE_FILTER = "WHERE o.object_type = :t"


def _chunked_class() -> Any:
    from operating.pg import business_views as bv

    class Chunked(bv.Reader):
        """A ``Reader`` whose whole-type reads run in object-id ranges (the same rows)."""
        chunk = 50_000

        def _rows(self, sql: str, params: Any) -> Iterable[Any]:
            if TYPE_FILTER not in sql or "t" not in params or "oi0" in params:
                return super()._rows(sql, params)
            ids = [r[0] for r in self.conn.execute(
                "SELECT object_id FROM objects WHERE object_type = :t ORDER BY object_id",
                {"t": params["t"]})]
            bounds = ids[::self.chunk]
            mid = sql.replace(TYPE_FILTER, TYPE_FILTER + " AND o.object_id >= :lo_ "
                              "AND o.object_id < :hi_")
            last = sql.replace(TYPE_FILTER, TYPE_FILTER + " AND o.object_id >= :lo_")

            def rows() -> Iterable[Any]:
                for i, lo in enumerate(bounds):
                    if i + 1 < len(bounds):
                        q, p = mid, {**params, "lo_": lo, "hi_": bounds[i + 1]}
                    else:
                        q, p = last, {**params, "lo_": lo}
                    yield from _retried(lambda: list(super(Chunked, self)._rows(q, p)))
            return rows()
    return Chunked


class Recording:
    """The ``records`` calls of ``Rel*`` types the raw arm made (type, props, include_empty)."""

    def __init__(self, reader: Any) -> None:
        self.calls: set[tuple[str, tuple[str, ...], bool]] = set()
        inner = reader.records

        def records(object_type: str, props: Any, *, include_empty: bool = False) -> Any:
            if reader.raw.plan(object_type, ()) is not None:
                self.calls.add((object_type, tuple(props), include_empty))
            return inner(object_type, props, include_empty=include_empty)
        reader.records = records


def _cell_key(c: Any) -> tuple:
    return (c.value, None if c.num is None else str(c.num), c.currency, c.field_path,
            c.recorded_at, c.marks, c.handle, c.unit, c.tax_basis, c.lineage)


def compare_records(reader: Any, calls: Iterable[tuple[str, tuple[str, ...], bool]]
                    ) -> dict[str, Any]:
    """Each call read both ways on ``reader``: records, handles, lineages and cells compared."""
    out: dict[str, Any] = {}
    for t, props, inc in sorted(calls):
        try:
            t0 = time.monotonic()
            raw = _retried(lambda: reader.records(t, props, include_empty=inc))
            t1 = time.monotonic()
            stored = _retried(lambda: reader.stored_records(t, props, include_empty=inc))
            t2 = time.monotonic()
        except Exception as exc:  # noqa: BLE001 - said per call, never skipped silently
            out[f"{t}|{','.join(props)}|{int(inc)}"] = {
                "counts": {"error": f"{type(exc).__name__}: {str(exc)[:200]}"},
                "examples": {}}
            continue
        c: Counter = Counter()
        ex: dict[str, list] = defaultdict(list)
        c["records_stored"], c["records_raw"] = len(stored), len(raw)
        for oid in stored.keys() - raw.keys():
            c["only_stored"] += 1
            if len(ex["only_stored"]) < 3:
                ex["only_stored"].append(oid)
        for oid in raw.keys() - stored.keys():
            c["only_raw"] += 1
            if len(ex["only_raw"]) < 3:
                ex["only_raw"].append(oid)
        for oid in stored.keys() & raw.keys():
            a, b = stored[oid], raw[oid]
            if (a.binding, a.audience_key, a.object_type) != (b.binding, b.audience_key,
                                                              b.object_type):
                c["header_differs"] += 1
            if a.handles != b.handles:
                c["handles_differ"] += 1
            if a.lineages != b.lineages:
                c["lineages_differ"] += 1
            for p in set(a.cells) | set(b.cells):
                ca = [_cell_key(x) for x in a.cells.get(p, ())]
                cb = [_cell_key(x) for x in b.cells.get(p, ())]
                if ca == cb:
                    c["cells_same"] += len(ca)
                    continue
                if len(ca) != len(cb):
                    kind = "cell_count"
                else:
                    fields = ("value", "num", "currency", "field_path", "recorded_at",
                              "marks", "handle", "unit", "tax_basis", "lineage")
                    kind = "cell_" + "+".join(f for i, f in enumerate(fields)
                                              if any(x[i] != y[i] for x, y in zip(ca, cb)))
                c[kind] += 1
                c[f"{kind}@{p}"] += 1
                if len(ex[kind]) < 3:
                    ex[kind].append([oid, p])
        c["seconds_raw"] = round(t1 - t0, 1)
        c["seconds_stored"] = round(t2 - t1, 1)
        out[f"{t}|{','.join(props)}|{int(inc)}"] = {"counts": dict(c), "examples": dict(ex)}
        print("records", t, json.dumps(dict(c)), flush=True)
        del raw, stored
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--view", action="append", default=[])
    ap.add_argument("--order", choices=("stored-first", "raw-first"), default="stored-first")
    ap.add_argument("--no-records", action="store_true")
    ap.add_argument("--chunk", type=int, default=0,
                    help="read a type's records in object-id ranges of this many (short "
                         "statements a standby's replay does not cancel); 0: whole")
    ap.add_argument("--types", nargs="*", default=None,
                    help="compare these Rel* types' records only (every mapped property, "
                         "records without cells kept); no view built; none named: all the "
                         "views' Rel* types")
    ap.add_argument("--arm", choices=("stored", "raw"),
                    help="build one arm only (seconds and peak memory of a process of its "
                         "own; no comparison)")
    args = ap.parse_args(argv)
    import psycopg
    from ontology.schema import load_schema
    from operating.pg import business_views as bv
    from operating.pg import config
    from operating.pg.raw_cells import RawCells
    from operating.pg.sqlite_compat import PgCompatConnection
    dsn = config.dsn()
    schema = load_schema()
    global Chunked
    Chunked = _chunked_class()
    generated = {t for t, o in schema.origin_of_type.items() if o == "generated"}
    names = args.view or [n for n, v in bv.VIEWS.items() if v.fill is None
                          and any(t in generated for t in v.reads)]
    as_of = bv.today()
    pg = psycopg.connect(dsn, autocommit=True)
    if not pg.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
        raise SystemExit("not a standby: the parity reads a Spark's standby only")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    def reader(raw: bool) -> Any:
        conn = PgCompatConnection(dsn, statement_timeout_ms=bv.BUILD_STATEMENT_MS)
        rd = (Chunked if args.chunk else bv.Reader)(conn, schema)
        if args.chunk:
            rd.chunk = args.chunk
        if not raw:
            rd.raw = RawCells(None, schema)   # every Rel* type read from value_cells
        return rd

    if args.types is not None:
        from operating.pg.raw_cells import mapping
        types = args.types or sorted({t for n in names for t in bv.VIEWS[n].reads
                                      if t in generated})
        rd = reader(True)
        calls = []
        for t in types:
            m, why = mapping(schema, t)
            if m is None:
                print("records", t, json.dumps({"not_mapped": why}), flush=True)
                continue
            calls.append((t, tuple(sorted(m.props)), True))
        got2 = compare_records(rd, calls)
        (out_dir / "records.json").write_text(json.dumps(
            {"records": got2, "rel_reads": dict(rd.raw.why)}, indent=1, default=str))
        return 0
    if args.arm:
        import resource
        rd = reader(args.arm == "raw")
        timing = {}
        for n in names:
            got1 = view_digest(n, rd, pg, as_of)
            timing[n] = {"rows": got1["rows"], "seconds": got1["seconds"],
                         "peak_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024}
            print(args.arm, n, json.dumps(timing[n]), flush=True)
        (out_dir / f"arm-{args.arm}.json").write_text(json.dumps(timing, indent=1))
        return 0
    arms = ("stored", "raw") if args.order == "stored-first" else ("raw", "stored")
    readers = {a: reader(a == "raw") for a in arms}
    rec = Recording(readers["raw"])
    got: dict[str, dict[str, Any]] = {a: {} for a in arms}
    report: dict[str, Any] = {"views": {}, "order": list(arms), "as_of": str(as_of)}
    for n in names:
        for a in arms:
            try:
                got[a][n] = _retried(lambda: view_digest(n, readers[a], pg, as_of))
            except Exception as exc:  # noqa: BLE001 - said per view, never skipped silently
                got[a][n] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        s, r = got["stored"][n], got["raw"][n]
        if "error" in s or "error" in r:
            report["views"][n] = {"stored_error": s.get("error"), "raw_error": r.get("error")}
        else:
            hs, hr = s["by_handle"], r["by_handle"]
            only_s, only_r = sorted(hs.keys() - hr.keys()), sorted(hr.keys() - hs.keys())
            differ = sorted(h for h in hs.keys() & hr.keys() if hs[h] != hr[h])
            report["views"][n] = {
                "rows_stored": s["rows"], "rows_raw": r["rows"],
                "only_stored": len(only_s), "only_raw": len(only_r), "differ": len(differ),
                "examples": {"only_stored": only_s[:3], "only_raw": only_r[:3],
                             "differ": differ[:3]},
                "cols_differ": sorted(c for c in s["cols"] if s["cols"][c] != r["cols"][c]),
                "cols_hash": {c: [f"{s['cols'][c]:016x}", f"{r['cols'][c]:016x}"]
                              for c in s["cols"]},
                "seconds_stored": s["seconds"], "seconds_raw": r["seconds"],
                "dup_handles": [s["dup_handles"], r["dup_handles"]]}
        got["stored"].pop(n, None)
        got["raw"].pop(n, None)
        line = report["views"][n]
        print(n, json.dumps({k: v for k, v in line.items() if k not in ("cols_hash",)}),
              flush=True)
    report["rel_reads"] = dict(readers["raw"].raw.why)
    (out_dir / "parity.json").write_text(json.dumps(report, indent=1, default=str))
    if not args.no_records:
        report["records"] = compare_records(readers["raw"], rec.calls)
        (out_dir / "parity.json").write_text(json.dumps(report, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
