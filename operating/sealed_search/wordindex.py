"""A sealed boolean word index: which rows' word lists hold every term of a query (exact lexemes
and prefixes, the only shapes ``comms_search`` writes: ``'a' & 'b':*``). Built for the comms text
tier (``ontology.chunk_words``: one tsvector per document text chunk, 27M rows), so the database
keeps only chunk ids and the text tier's joins (chunk -> field -> message, the reader's guarded
view, dates, order) run on the ids this returns, unchanged.

Per segment: the row ids (int64, the table's ``chunk_id``), the lexicons sorted by their UTF-8
bytes (a prefix is a contiguous range: two binary searches), CSR postings of row numbers. Every
array sealed like the chunk index (``sealed``); nothing readable on disk.

    PLX_CRYPTO_LOCAL_DEV=1 python3 -m operating.sealed_search.wordindex build --dsn ... \
        --out <dir> --dev-key-file <file> --workers 6
"""
from __future__ import annotations

import argparse
from array import array
from ontology import parent_watch  # workers end with this process
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Optional, Sequence

import numpy as np

from operating.sealed_search import packed
from operating.sealed_search.packed import Packed
from operating.sealed_search.sealed import DATA_CLASS, SCOPE, Sealer

FORMAT = "plx-sealed-words/v1"
SQL_LIMIT_MS = 120_000   # the probe's limit on today's whole match (a measurement bound only)
ROWS_SQL = """SELECT w.chunk_id, tsvector_to_array(w.words) FROM ontology.chunk_words w
              WHERE w.ctid >= %(lo)s::tid AND w.ctid < %(hi)s::tid"""
_TERM = re.compile(r"'((?:[^']|'')+)'(:\*)?")


class QueryShapeError(ValueError):
    pass


def parse(tsquery: str) -> list[tuple[str, bool]]:
    """``'a' & 'b':*`` (optionally in one pair of parentheses) -> [(lexeme, prefix)]; any other
    operator is refused, never approximated."""
    body = tsquery.strip()
    if body.startswith("(") and body.endswith(")"):
        body = body[1:-1]
    out = []
    for part in body.split(" & "):
        m = _TERM.fullmatch(part.strip())
        if not m:
            raise QueryShapeError("only an AND of quoted lexemes, each optionally a prefix")
        out.append((m.group(1).replace("''", "'"), bool(m.group(2))))
    return out


class Segment:
    def __init__(self, meta: dict, arrays: dict[str, np.ndarray]):
        self.meta = meta
        self.row_id = arrays["row_id"]
        self.blob = arrays["lex_blob"].tobytes()
        self.offs = arrays["lex_offs"]
        self.post = Packed.from_arrays(arrays, "p_")
        self.n_lex = len(self.offs) - 1

    def _key(self, k: int) -> bytes:
        return self.blob[self.offs[k]:self.offs[k + 1]]

    def _lower(self, b: bytes) -> int:
        lo, hi = 0, self.n_lex
        while lo < hi:
            mid = (lo + hi) // 2
            if self._key(mid) < b:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def term(self, lexeme: str, prefix: bool) -> np.ndarray:
        b = lexeme.encode("utf-8")
        lo = self._lower(b)
        if not prefix:
            if lo < self.n_lex and self._key(lo) == b:
                return self.post.get(lo)
            return np.zeros(0, np.int64)
        hi = lo
        # every lexeme that starts with b: contiguous in byte order
        step = 1
        while hi + step <= self.n_lex and self._key(hi + step - 1).startswith(b):
            step *= 2
        lo2, hi2 = hi, min(hi + step, self.n_lex)
        while lo2 < hi2:
            mid = (lo2 + hi2) // 2
            if self._key(mid).startswith(b):
                lo2 = mid + 1
            else:
                hi2 = mid
        hi = lo2
        if hi == lo:
            return np.zeros(0, np.int64)
        if hi - lo == 1:
            return self.post.get(lo)
        return np.unique(self.post.range(lo, hi))

    def match(self, terms: Sequence[tuple[str, bool]]) -> np.ndarray:
        sets = sorted((self.term(l, p) for l, p in terms), key=len)
        rows = sets[0]
        for s in sets[1:]:
            if not len(rows):
                break
            rows = np.intersect1d(rows, s, assume_unique=True)
        return self.row_id[rows]


class WordIndex:
    def __init__(self, segments: list[Segment]):
        self.segments = segments
        self._pool = ThreadPoolExecutor(max_workers=min(16, os.cpu_count() or 1))

    @classmethod
    def load(cls, directory: Path, keyring: Any) -> "WordIndex":
        head = json.loads((Path(directory) / "index.json").read_text())
        sealer = Sealer(keyring, head["index_id"])
        manifest = sealer.read_json(Path(directory) / "manifest.sealed", "manifest")
        with ThreadPoolExecutor(max_workers=16) as pool:
            jobs = {(s["name"], k): pool.submit(sealer.read_array, directory, m, 1)
                    for s in manifest["segments"] for k, m in s["arrays"].items()}
            got = {k: j.result() for k, j in jobs.items()}
        return cls([Segment(s, {k: got[(s["name"], k)] for k in s["arrays"]})
                    for s in manifest["segments"]])

    def nbytes(self) -> int:
        return sum(s.row_id.nbytes + len(s.blob) + s.offs.nbytes + s.post.nbytes()
                   for s in self.segments)

    def match(self, tsquery: str) -> np.ndarray:
        """The ``chunk_id`` of every row whose words hold every term (sorted)."""
        terms = parse(tsquery)
        parts = list(self._pool.map(lambda s: s.match(terms), self.segments))
        return np.sort(np.concatenate(parts)) if parts else np.zeros(0, np.int64)


def build_segment(dsn: str, out: str, dev_key_file: Optional[str], index_id: str, seg: int,
                  lo: int, hi: int, sub: int) -> dict[str, Any]:
    import psycopg
    from operating.sealed_search.build import _yield, keyring_for
    started = time.perf_counter()
    sealer = Sealer(keyring_for(Path(out), dev_key_file), index_id)
    conn = psycopg.connect(dsn, autocommit=True,
                           options="-c default_transaction_read_only=on -c statement_timeout=0")
    _yield(conn)
    ids = array("q")
    lexdict: dict[str, int] = {}
    p_lex, p_row = array("I"), array("I")
    try:
        for a in range(lo, hi, sub):
            for chunk_id, lexemes in conn.cursor(binary=True).execute(
                    ROWS_SQL, {"lo": f"({a},0)", "hi": f"({min(a + sub, hi)},0)"}):
                row = len(ids)
                ids.append(int(chunk_id))
                if lexemes:
                    get = lexdict.setdefault
                    p_lex.extend([get(l, len(lexdict)) for l in lexemes])
                    p_row.extend(array("I", [row]) * len(lexemes))
    finally:
        conn.close()
    lexemes = list(lexdict)
    keys = [l.encode("utf-8") for l in lexemes]
    order = sorted(range(len(keys)), key=keys.__getitem__)
    rank = np.empty(len(order), dtype=np.int64)
    rank[np.array(order, dtype=np.int64)] = np.arange(len(order))
    plex = rank[np.frombuffer(p_lex, dtype=np.uint32)] if len(p_lex) else np.zeros(0, np.int64)
    prow = np.frombuffer(p_row, dtype=np.uint32).astype(np.int32)
    sort = np.lexsort((prow, plex))
    start = np.zeros(len(lexemes) + 1, dtype=np.int64)
    np.cumsum(np.bincount(plex, minlength=len(lexemes)), out=start[1:])
    blobs = [keys[i] for i in order]
    offs = np.zeros(len(blobs) + 1, dtype=np.uint32)
    np.cumsum([len(b) for b in blobs], out=offs[1:])
    arrays = {"row_id": np.frombuffer(ids, dtype=np.int64), "lex_blob":
              np.frombuffer(b"".join(blobs), dtype=np.uint8), "lex_offs": offs,
              **packed.prefixed("p_", packed.encode(start, prow[sort]))}
    name = f"w{seg:04d}"
    metas = {k: sealer.write_array(Path(out) / f"{name}.{k}", f"{name}.{k}", v)
             for k, v in arrays.items()}
    return {"name": name, "seg": seg, "rows": len(ids), "postings": int(len(prow)),
            "lexemes": len(lexemes), "arrays": metas,
            "seconds": round(time.perf_counter() - started, 1)}


def build(dsn: str, out: Path, *, dev_key_file: Optional[str], workers: int,
          segment_blocks: int, sub_blocks: int, log=print) -> dict[str, Any]:
    import psycopg
    from operating.sealed_search.build import keyring_for
    out.mkdir(parents=True, exist_ok=False)
    os.chmod(out, 0o700)
    index_id = os.urandom(8).hex()
    keyring = keyring_for(out, dev_key_file)
    keyring.write_key(DATA_CLASS, SCOPE, index_id)
    started = time.perf_counter()
    with psycopg.connect(dsn, options="-c default_transaction_read_only=on") as conn:
        blocks = conn.execute("SELECT pg_relation_size('ontology.chunk_words') / "
                              "current_setting('block_size')::int").fetchone()[0]
    ranges = [(i, lo, min(lo + segment_blocks, blocks))
              for i, lo in enumerate(range(0, blocks, segment_blocks))]
    log(f"{blocks} blocks, {len(ranges)} segments")
    segs = {}
    with ProcessPoolExecutor(max_workers=workers, **parent_watch.pool_init()) as pool:
        jobs = [pool.submit(build_segment, dsn, str(out), dev_key_file, index_id, i, lo, hi,
                            sub_blocks) for i, lo, hi in ranges]
        for job in as_completed(jobs):
            got = job.result()
            segs[got["seg"]] = got
            log(f"{got['name']}: {got['rows']} rows {got['postings']} postings {got['seconds']} s")
    manifest = {"format": FORMAT, "index_id": index_id,
                "segments": [segs[i] for i in sorted(segs)]}
    Sealer(keyring, index_id).write_json(out / "manifest.sealed", "manifest", manifest)
    (out / "index.json").write_text(json.dumps({"format": FORMAT, "index_id": index_id}))
    summary = {"rows": sum(s["rows"] for s in segs.values()),
               "postings": sum(s["postings"] for s in segs.values()),
               "seconds": round(time.perf_counter() - started, 1),
               "bytes_on_disk": sum(p.stat().st_size for p in out.iterdir())}
    log(json.dumps(summary))
    return summary


def probe(dsn: str, index: WordIndex, queries: Sequence[str], log=print) -> dict[str, Any]:
    """Exact check against ``words @@ tsquery`` on the same table, and the time of each."""
    import psycopg
    from operating.pg import comms_search as cs
    conn = psycopg.connect(dsn, autocommit=True, options=(
        "-c default_transaction_read_only=on -c statement_timeout=%d" % SQL_LIMIT_MS))
    rows = []
    for q in queries:
        for variant in ("words", "stems"):
            try:
                tsq = cs.tsquery(q) if variant == "words" else cs.stem_tsquery(conn.execute(
                    "SELECT plainto_tsquery('english', %s)::text", (q,)).fetchone()[0])
            except cs.SearchInputError:
                continue
            if not tsq:
                continue
            t = time.perf_counter()
            try:
                sql = np.array(sorted(r[0] for r in conn.execute(
                    "SELECT chunk_id FROM ontology.chunk_words WHERE words @@ %s::tsquery",
                    (tsq,))), dtype=np.int64)
            except psycopg.errors.QueryCanceled:
                sql = None      # today's whole match did not finish within the limit
            sql_ms = (time.perf_counter() - t) * 1000
            t = time.perf_counter()
            mem = index.match(tsq)
            mem_ms = (time.perf_counter() - t) * 1000
            rows.append({"variant": variant, "timeout": sql is None,
                         "same": sql is not None and bool(np.array_equal(sql, mem)),
                         "n": int(len(mem)), "sql_ms": sql_ms, "mem_ms": mem_ms})
    conn.close()
    pct = lambda v, p: round(float(np.percentile(v, p)), 1)
    done = [r for r in rows if not r["timeout"]]
    return {"queries": len(rows), "sql_timed_out": len(rows) - len(done),
            "identical_of_finished": f"{sum(r['same'] for r in done)} of {len(done)}",
            "rows_p50_p90": [pct([r["n"] for r in rows], p) for p in (50, 90)],
            "nonempty": sum(1 for r in rows if r["n"]),
            "identical": sum(r["same"] for r in rows),
            "sql_ms": [pct([r["sql_ms"] for r in rows], p) for p in (50, 90)],
            "mem_ms": [pct([r["mem_ms"] for r in rows], p) for p in (50, 90)],
            "index_bytes": index.nbytes()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("build")
    a.add_argument("--out", required=True)
    a.add_argument("--dev-key-file")
    a.add_argument("--workers", type=int, default=6)
    a.add_argument("--segment-blocks", type=int, default=100_000)
    a.add_argument("--sub-blocks", type=int, default=4_000)
    b = sub.add_parser("probe")
    b.add_argument("--index", required=True)
    b.add_argument("--dev-key-file")
    b.add_argument("--queries", nargs="+", required=True, help="JSON files of query strings")
    args = ap.parse_args(argv)
    dsn = os.environ["DSN"]
    if args.cmd == "build":
        build(dsn, Path(args.out), dev_key_file=args.dev_key_file, workers=args.workers,
              segment_blocks=args.segment_blocks, sub_blocks=args.sub_blocks,
              log=lambda m: print(m, flush=True))
        return 0
    from operating.sealed_search.build import keyring_for
    t = time.perf_counter()
    index = WordIndex.load(Path(args.index), keyring_for(Path(args.index), args.dev_key_file))
    load_s = time.perf_counter() - t
    qs = [q for f in args.queries for q in json.loads(Path(f).read_text())]
    res = probe(dsn, index, qs)
    res["load_s"] = round(load_s, 1)
    print(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
