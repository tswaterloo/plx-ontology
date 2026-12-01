"""The comms and records search paths, measured: the word match ``plx.search`` asks of the
database (mail/Teams/file header words, ``words @@ tsquery``; record labels, every word
``ILIKE``) against the same match answered from an in-memory index, on a copy. Reports whether
the matched handle sets are identical and the time of each, aggregates only.

In the sealed design these matches come from the search process's memory and Postgres keeps
only handles: the reader's guarded view, dates and order are applied by handle afterwards,
unchanged (``= ANY(ARRAY(...))`` on the view's handle index, as comms_search already does).
"""
from __future__ import annotations

import argparse
from array import array
import bisect
import json
import os
from pathlib import Path
import re
import sys
import time

import numpy as np

HEADER_VIEWS = ("emails", "teams_messages", "sharepoint_files")
# record systems whose labels are personal or message content (encrypted in the plan); the
# business systems' labels (Sage, Portal, BC, FileMaker, Mission Control) stay plaintext
CONTENT_SYSTEMS = ("mail", "sharepoint", "teams", "meetings", "planner")


class WordIndex:
    """lexeme -> sorted row numbers; a prefix term reads the sorted lexicon's range."""

    def __init__(self) -> None:
        self.handles: list[str] = []
        self._lists: dict[str, array] = {}

    def add(self, handle: str, lexemes) -> None:
        row = len(self.handles)
        self.handles.append(handle)
        for lx in lexemes or ():
            got = self._lists.get(lx)
            if got is None:
                got = self._lists[lx] = array("I")
            got.append(row)

    def freeze(self) -> None:
        self.lexicon = sorted(self._lists)
        self.post = {k: np.frombuffer(v, dtype=np.uint32) for k, v in self._lists.items()}
        self._lists = {}

    def nbytes(self) -> int:
        return sum(v.nbytes for v in self.post.values())

    def term(self, lexeme: str, prefix: bool) -> np.ndarray:
        if not prefix:
            return self.post.get(lexeme, np.zeros(0, np.uint32))
        lo = bisect.bisect_left(self.lexicon, lexeme)
        hi = bisect.bisect_left(self.lexicon, lexeme + "\U0010ffff")
        parts = [self.post[l] for l in self.lexicon[lo:hi]]
        return np.unique(np.concatenate(parts)) if parts else np.zeros(0, np.uint32)

    def match(self, tsquery: str) -> set[str]:
        """An AND of quoted lexemes, each optionally ``:*`` (the only shape comms_search
        writes); any other operator raises: never a guessed answer."""
        body = tsquery.strip()
        if body.startswith("(") and body.endswith(")"):
            body = body[1:-1]
        terms = [t.strip() for t in body.split(" & ")]
        sets = []
        for t in terms:
            m = re.fullmatch(r"'((?:[^']|'')+)'(:\*)?", t)
            if not m:
                raise ValueError(f"unsupported tsquery term shape")
            sets.append(self.term(m.group(1).replace("''", "'"), bool(m.group(2))))
        sets.sort(key=len)
        rows = sets[0]
        for s in sets[1:]:
            rows = np.intersect1d(rows, s, assume_unique=True)
        return {self.handles[int(r)] for r in rows}


class LabelIndex:
    """Trigram postings over lower-cased labels; a word's rows are the intersection of its
    trigrams, each confirmed by a substring test (ILIKE '%word%')."""

    def __init__(self) -> None:
        self.handles, self.labels, self._tri = [], [], {}

    def add(self, handle: str, label: str) -> None:
        row = len(self.handles)
        self.handles.append(handle)
        low = label.lower()
        self.labels.append(low)
        for g in {low[i:i + 3] for i in range(len(low) - 2)}:
            self._tri.setdefault(g, array("I")).append(row)

    def freeze(self) -> None:
        self.tri = {k: np.frombuffer(v, dtype=np.uint32) for k, v in self._tri.items()}
        self._tri = {}

    def nbytes(self) -> int:
        return sum(v.nbytes for v in self.tri.values()) + sum(len(x) for x in self.labels)

    def match(self, words) -> set[str]:
        rows = None
        for w in words:
            low = w.lower()
            grams = {low[i:i + 3] for i in range(len(low) - 2)}
            if grams:
                cand = None
                for g in sorted(grams, key=lambda g: len(self.tri.get(g, ()))):
                    p = self.tri.get(g, np.zeros(0, np.uint32))
                    cand = p if cand is None else np.intersect1d(cand, p, assume_unique=True)
                cand = [int(r) for r in cand if low in self.labels[int(r)]]
            else:   # a 1-2 letter word: every label is a candidate
                cand = [r for r, lab in enumerate(self.labels) if low in lab]
            got = set(cand)
            rows = got if rows is None else rows & got
            if not rows:
                break
        return {self.handles[r] for r in (rows or ())}


def run(dsn: str, questions: list[str], trace_queries: list[str], log=print) -> dict:
    import psycopg
    from operating.pg import comms_search as cs
    from operating.pg import records_search as rs
    conn = psycopg.connect(dsn, autocommit=True,
                           options="-c default_transaction_read_only=on -c statement_timeout=0")
    out: dict = {"header": {}, "records": {}}
    queries = [("trace", q) for q in trace_queries] + [("question", q) for q in questions]
    # ---- header words of mail / Teams / files
    for view in HEADER_VIEWS:
        t = time.perf_counter()
        index = WordIndex()
        for handle, lexemes in conn.cursor(binary=True).execute(
                f"SELECT handle, tsvector_to_array(words) FROM biz.{view} WHERE words IS NOT NULL"):
            index.add(handle, lexemes)
        index.freeze()
        build_s = time.perf_counter() - t
        rows = []
        for kind, q in queries:
            for variant in ("words", "stems"):
                try:
                    tsq = cs.tsquery(q) if variant == "words" else cs.stem_tsquery(
                        conn.execute("SELECT plainto_tsquery('english', %s)::text", (q,)
                                     ).fetchone()[0])
                except cs.SearchInputError:
                    continue
                if not tsq:
                    continue
                t = time.perf_counter()
                sql = {r[0] for r in conn.execute(
                    f"SELECT handle FROM biz.{view} WHERE words @@ %s::tsquery", (tsq,))}
                sql_ms = (time.perf_counter() - t) * 1000
                t = time.perf_counter()
                mem = index.match(tsq)
                mem_ms = (time.perf_counter() - t) * 1000
                rows.append({"kind": kind, "variant": variant, "same": sql == mem,
                             "n": len(sql), "sql_ms": sql_ms, "mem_ms": mem_ms})
        out["header"][view] = summarise(rows) | {
            "rows": len(index.handles), "index_mb": round(index.nbytes() / 2 ** 20, 1),
            "build_s": round(build_s, 1)}
        log(f"{view}: {out['header'][view]['same']}")
    # ---- record labels of the content systems
    t = time.perf_counter()
    labels = LabelIndex()
    for handle, label in conn.execute(
            "SELECT handle, label FROM biz.records WHERE system = ANY(%s) AND handle IS NOT NULL "
            "AND label IS NOT NULL", (list(CONTENT_SYSTEMS),)):
        labels.add(handle, label)
    labels.freeze()
    build_s = time.perf_counter() - t
    rows = []
    for kind, q in queries:
        try:
            words = rs.terms(q)
        except rs.SearchInputError:
            continue
        pats = {f"w{i}": "%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                + "%" for i, w in enumerate(words)}
        where = " AND ".join(f"label ILIKE %(w{i})s ESCAPE '\\'" for i in range(len(words)))
        t = time.perf_counter()
        sql = {r[0] for r in conn.execute(
            f"SELECT handle FROM biz.records WHERE system = ANY(%(s)s) AND handle IS NOT NULL "
            f"AND {where}", {"s": list(CONTENT_SYSTEMS), **pats})}
        sql_ms = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        mem = labels.match(words)
        mem_ms = (time.perf_counter() - t) * 1000
        rows.append({"kind": kind, "variant": "label", "same": sql == mem, "n": len(sql),
                     "sql_ms": sql_ms, "mem_ms": mem_ms})
    out["records"] = summarise(rows) | {"rows": len(labels.handles),
                                        "index_mb": round(labels.nbytes() / 2 ** 20, 1),
                                        "build_s": round(build_s, 1)}
    conn.close()
    return out


def summarise(rows) -> dict:
    def pct(v, q):
        return round(float(np.percentile(v, q)), 1) if v else None
    s = {"same": f"{sum(r['same'] for r in rows)} of {len(rows)}",
         "nonempty_same": f"{sum(r['same'] for r in rows if r['n'])} of "
                          f"{sum(1 for r in rows if r['n'])}"}
    for key in ("sql_ms", "mem_ms"):
        v = [r[key] for r in rows]
        s[key] = {"p50": pct(v, 50), "p90": pct(v, 90)}
    s["trace_queries"] = [{"n": r["n"], "same": r["same"], "sql_ms": round(r["sql_ms"], 1),
                           "mem_ms": round(r["mem_ms"], 2)} for r in rows if r["kind"] == "trace"]
    return s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", required=True)
    ap.add_argument("--trace-queries", required=True,
                    help="JSON list of real plx.search queries from Ask traces (data, not code)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    res = run(os.environ["DSN"], json.loads(Path(args.questions).read_text()),
              json.loads(Path(args.trace_queries).read_text()),
              log=lambda m: print(m, flush=True))
    Path(args.out).write_text(json.dumps(res, indent=1))
    print(json.dumps({k: {kk: vv for kk, vv in v.items() if kk != "trace_queries"}
                      if k == "records" else {view: {kk: vv for kk, vv in d.items()
                                                     if kk != "trace_queries"}
                                              for view, d in v.items()}
                      for k, v in res.items()}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
