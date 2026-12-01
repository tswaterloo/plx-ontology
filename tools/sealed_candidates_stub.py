#!/usr/bin/env python3
"""The sealed candidate socket (docs/sealed-search-candidates-api.md)
served for tests and for measurement on a Spark copy.

* ``serve(path, answer)``: the wire format (4-byte big-endian length + JSON, both ways; one
  request per connection) over ``answer(request) -> dict``.
* ``memory_answer(rows, as_of)``: rows {table: {handle: {column: text}}}: the exact match set
  (as ids when asked: v2; or handles: v1), "all" for a pattern without a 3-character literal
  run (the contract's rule), the watermark ``as_of`` names.
Refuses a non-copy.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import struct
import sys
import threading
from typing import Callable, Mapping, Optional


def like_regex(pattern: str, sensitive: bool) -> "re.Pattern[str]":
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
        i += 1
    return re.compile("".join(out), re.S | (0 if sensitive else re.I))


def _run3(pattern: str) -> bool:
    run, i = 0, 0
    while i < len(pattern):
        if pattern[i] in "%_":
            run = 0
        else:
            if pattern[i] == "\\":
                i += 1
            run += 1
            if run >= 3:
                return True
        i += 1
    return False


def handle_id(handle: str) -> int:
    """The id a candidate set names a row by (plx_aead's plx_handle_id): the first 8 bytes of
    SHA-256 of the handle, big-endian, signed."""
    import hashlib
    return int.from_bytes(hashlib.sha256(handle.encode("utf-8")).digest()[:8], "big", signed=True)


def memory_answer(rows: Mapping[str, Mapping[str, Mapping[str, str]]],
                  as_of: Optional[Mapping[str, dict]] = None, ids: bool = True) -> Callable:
    """``as_of`` {table: {"column", "value"}}: the watermark the answers name (absent: none,
    which the asking side must refuse to narrow on); ``ids``: answer ids when asked for them
    (contract v2), else handles (v1)."""
    import base64

    def answer(req: dict) -> dict:
        if req.get("op") != "candidates":
            return {"ok": False, "error": "UnknownOp"}
        wm = {"as_of": dict(as_of[req["table"]])} if as_of and req["table"] in as_of else {}
        if not _run3(req["pattern"]):
            return {"ok": True, "status": "all", **wm}
        rx = like_regex(req["pattern"], req.get("case") == "sensitive")
        got = [h for h, cols in rows.get(req["table"], {}).items()
               if cols.get(req["column"]) is not None and rx.fullmatch(cols[req["column"]])]
        out = {"ok": True, "status": "some" if got else "none", **wm}
        if ids and req.get("want") == "ids":
            out["ids"] = base64.b64encode(b"".join(
                handle_id(h).to_bytes(8, "big", signed=True) for h in got)).decode("ascii")
        else:
            out["handles"] = got
        return out
    return answer


def their_answer(code_dir: str, dsn: str, schema: str = "biz", log=None) -> Callable:
    """Their ``CandidateIndex`` over the copy: ``schema`` "biz" (their own ``build_from``, every
    row of the copy's tables) or the schema holding the rows the measured statements read (the
    harness's ``cmp_off``): the index then covers exactly the table it serves, as in production.
    ``log``: one line per request (table.column, status, candidate count, ms; never a pattern)."""
    sys.path.insert(0, code_dir)
    import base64
    import hashlib
    import time
    import numpy as np
    from array import array
    import psycopg
    from operating.sealed_search import candidates as cand
    with psycopg.connect(dsn) as conn:
        if schema == "biz":
            index = cand.CandidateIndex.build_from(conn, log=lambda m: print(m, file=sys.stderr))
        else:
            out: dict = {}
            tables: dict = {}
            ids: dict = {}
            for name in cand.COLUMNS:
                _, table, column = name.split(".")
                tables.setdefault(table, []).append(column)
            for table, cols in tables.items():
                have = {r[0] for r in conn.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = %s "
                    "AND table_name = %s", (schema, table))}
                cols = [c for c in cols if c in have]
                if not cols:
                    continue
                when = cand.COLUMNS[f"biz.{table}.{cols[0]}"]
                names, lists, newest = [], [{} for _ in cols], None
                sel = ", ".join(f'"{c}"' for c in cols)
                for r, row in enumerate(conn.execute(
                        f'SELECT handle, {sel}, "{when}" FROM {schema}.{table} '
                        "WHERE handle IS NOT NULL")):
                    names.append(row[0])
                    if row[-1] is not None and (newest is None or row[-1] > newest):
                        newest = row[-1]
                    for i, value in enumerate(row[1:-1]):
                        if value:
                            for g in cand.grams(cand.norm(value)):
                                got = lists[i].get(g)
                                if got is None:
                                    got = lists[i][g] = array("I")
                                got.append(r)
                handles = cand.Handles(names)
                ids[table] = np.array([int.from_bytes(hashlib.sha256(h.encode("utf-8")).digest()[:8],
                                                      "big", signed=True) for h in names], dtype=">i8")
                for i, c in enumerate(cols):
                    out[f"biz.{table}.{c}"] = cand.ColumnIndex.from_lists(
                        f"biz.{table}.{c}", handles, lists[i], newest)
                print(f"{schema}.{table} ({', '.join(cols)}): {len(handles)} rows",
                      file=sys.stderr, flush=True)
            index = cand.CandidateIndex(out)

    def rows_of(col, pattern: str, escape: str):
        """Their ``ColumnIndex.candidates`` (same steps, their parts) returning row numbers."""
        needed = set()
        for run in cand.literal_runs(pattern, escape):
            needed |= cand.grams(cand.norm(run))
        if not needed:
            return None
        lists = sorted((col._gram_rows(g) for g in needed), key=len)
        rows = lists[0]
        for other in lists[1:]:
            if not len(rows):
                break
            rows = np.intersect1d(rows, other, assume_unique=True)
        if len(rows) > cand.ALL_SHARE * len(col.handles):
            return None
        return rows

    def answer(req: dict) -> dict:
        t = time.perf_counter()
        try:
            name = f"{req['table']}.{req['column']}"
            if req.get("want") == "ids" and schema != "biz":
                # ids (8 bytes a row, made once per row at build) and the watermark named with
                # its column (contract v2 proposal, docs/sealed-candidates-api.md)
                col = index.columns[name]
                rows = rows_of(col, req["pattern"], req.get("escape", "\\"))
                as_of = {"column": cand.COLUMNS[name], "value": col.watermark}
                if rows is None:
                    got = {"ok": True, "status": "all", "as_of": as_of}
                else:
                    blob = ids[req["table"].split(".")[1]][np.asarray(rows, dtype=np.int64)]
                    got = {"ok": True, "status": "some" if len(rows) else "none",
                           "ids": base64.b64encode(blob.tobytes()).decode("ascii"),
                           "n": int(len(rows)), "as_of": as_of}
            else:
                got = {"ok": True, **index.candidates(req["table"], req["column"],
                                                      req["pattern"], req.get("escape", "\\"))}
        except Exception as exc:   # noqa: BLE001 - the contract's error answer, with its kind
            got = {"ok": False, "error": type(exc).__name__}
        if log is not None:
            log(f"{req.get('table')}.{req.get('column')} {got.get('status', got.get('error'))} "
                f"{got.get('n', len(got.get('handles') or ()))} "
                f"{(time.perf_counter() - t) * 1e3:.2f}")
        return got
    return answer


def _recv(conn: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        part = conn.recv(n - len(data))
        if not part:
            raise ConnectionError("short read")
        data += part
    return data


def serve(path: str, answer: Callable) -> socket.socket:
    """Listen on ``path`` (made fresh) in a daemon thread."""
    if os.path.exists(path):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(64)

    def one(conn: socket.socket) -> None:
        with conn:
            try:
                req = json.loads(_recv(conn, struct.unpack(">I", _recv(conn, 4))[0]))
                out = answer(req)
            except Exception as exc:   # noqa: BLE001 - the error answer, with its kind
                out = {"ok": False, "error": type(exc).__name__}
            body = json.dumps(out).encode("utf-8")
            conn.sendall(struct.pack(">I", len(body)) + body)

    def loop() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=one, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--copy-dsn", required=True)
    ap.add_argument("--their-code", required=True, help="a checkout of lane/search-enc-1130")
    ap.add_argument("--schema", default="biz", help="build from this schema's tables (the "
                    "harness's cmp_off: the rows the statements read)")
    ap.add_argument("--log", help="append one line per request here (no pattern text)")
    ap.add_argument("--i-am-a-copy", action="store_true", required=True)
    a = ap.parse_args()
    log = None
    if a.log:
        sink = open(a.log, "a", buffering=1)
        log = lambda m: sink.write(m + "\n")   # noqa: E731
    serve(a.socket, their_answer(a.their_code, a.copy_dsn, a.schema, log))
    print("ready", file=sys.stderr, flush=True)
    threading.Event().wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
