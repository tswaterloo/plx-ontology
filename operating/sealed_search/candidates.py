"""ILIKE candidates over the sealed message text columns (contract:
docs/sealed-search-candidates-api.md): for a column and a LIKE/ILIKE pattern, the handles of
every row whose value can match (a superset, never a miss), so Postgres opens and rechecks only
those instead of every sealed value.

Values and pattern runs are normalised the same way, coarser than Postgres's case folding
(``norm``: Unicode casefold, NFKD, combining marks removed, each character mapped on its own so
norm(a + b) = norm(a) + norm(b)); a value whose text holds a literal run holds every character
3-gram of the run's normal form, so the candidates are the intersection of the 3-gram postings
of every run of 3 or more characters. Without such a run the answer is ``all`` (recheck every
row), never an empty list standing in for "unknown". Rows written after the build's snapshot
are not covered and the caller rechecks them too (``as_of``, ``recheck_sql``).
"""
from __future__ import annotations

from array import array
import json
import os
import re
from pathlib import Path
import time
import unicodedata
from typing import Any, Iterable, Optional, Sequence

import numpy as np

from operating.sealed_search import packed
from operating.sealed_search.index import lexeme_hash
from operating.sealed_search.packed import Packed

# the columns comms-enc seals (biz part)
COLUMNS = ("biz.emails.subject", "biz.emails.said", "biz.teams_messages.subject",
           "biz.teams_messages.said", "biz.teams_messages.chat_topic", "biz.attachments.name",
           "biz.sharepoint_files.name", "biz.sharepoint_files.path", "biz.meetings.subject")
# The cut-off is capture order, not item time (design review M5): every insert or update of a
# row stamps the writing transaction's id (``write_stamp_sql``), the build reads every table in
# one snapshot and keeps it, and a row the snapshot could not see is past the cut-off (a mail
# captured late with an old date, a body filled in later by teams_text.apply_fields or
# ontology_delta, a transaction that committed after the build began). Item time missed the
# first; the record version ``ver`` misses the second (a rewrite of the text keeps the version).
from operating.pg.write_stamp import WRITE_STAMP, write_stamp_sql  # noqa: E402,F401 (one definition)


def recheck_sql(as_of: dict[str, Any], alias: str = "") -> str:
    """The rows an answer does not cover, as a SQL condition on the row (the caller ORs it with
    ``handle = ANY(handles)``): written by a transaction the build's snapshot could not see. A
    row with no stamp was written before the stamp existed, and the build (which requires the
    column) saw it. ``as_of`` other than this shape raises (never a guess)."""
    snap = as_of.get("snapshot") if isinstance(as_of, dict) else None
    if not isinstance(as_of, dict) or as_of.get("column") != WRITE_STAMP or \
            not isinstance(snap, str) or not re.fullmatch(r"\d+:\d+:[\d,]*", snap):
        raise ValueError(f"not a candidate cut-off: {as_of!r}")
    col = f"{alias}.{WRITE_STAMP}" if alias else WRITE_STAMP
    return (f"({col} IS NOT NULL AND NOT pg_visible_in_snapshot({col}, "
            f"'{snap}'::pg_snapshot))")


def cutoff(snapshot: str) -> dict[str, Any]:
    """The cut-off of an index built in ``snapshot`` (``pg_current_snapshot()`` text):
    ``snapshot`` for ``recheck_sql`` (exact), and ``value`` for a caller that can only say
    ``column > value`` (plx_aead's planner hook): the snapshot's xmin less one. Every
    transaction below xmin had ended when the snapshot was taken, so a row stamped below it
    was seen (or rolled back); ``written_xid > xmin - 1`` is a superset of the exact rule (it
    also rechecks the rows of transactions between xmin and xmax the snapshot did see), never
    a row fewer."""
    if not re.fullmatch(r"\d+:\d+:[\d,]*", snapshot or ""):
        raise ValueError(f"not a pg_snapshot: {snapshot!r}")
    xmin = int(snapshot.split(":", 1)[0])
    return {"column": WRITE_STAMP, "snapshot": snapshot, "value": str(max(xmin - 1, 0))}


# a candidate set past this share of the column's rows is answered "all": opening every row
# in a scan is then no slower than fetching that many by handle (a plan choice, not a cut:
# "all" means every row is rechecked)
ALL_SHARE = 0.2


class BadPattern(ValueError):
    pass


def norm(text: str) -> str:
    if text.isascii():
        return text.lower()      # ASCII: casefold is lower, NFKD changes nothing
    out = []
    for ch in text:
        for d in unicodedata.normalize("NFKD", ch.casefold()):
            if not unicodedata.combining(d):
                out.append(d)
    return "".join(out)


def grams(text: str) -> set[str]:
    return {text[i:i + 3] for i in range(len(text) - 2)}


def literal_runs(pattern: str, escape: Optional[str] = "\\") -> list[str]:
    """The literal runs of a LIKE pattern: split at unescaped ``%`` and ``_``."""
    runs, cur, i = [], [], 0
    while i < len(pattern):
        ch = pattern[i]
        if escape and ch == escape:
            if i + 1 >= len(pattern):
                raise BadPattern("pattern ends with the escape character")
            cur.append(pattern[i + 1])
            i += 2
            continue
        if ch in "%_":
            if cur:
                runs.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        runs.append("".join(cur))
    return runs


class Handles:
    """A table's row handles, one blob for every column of that table."""

    def __init__(self, handles: Sequence[str]):
        raw = [h.encode("utf-8") for h in handles]
        self.offs = np.zeros(len(raw) + 1, dtype=np.int64)
        np.cumsum([len(r) for r in raw], out=self.offs[1:])
        self.blob = b"".join(raw)

    def __len__(self) -> int:
        return len(self.offs) - 1

    def get(self, rows: Iterable[int]) -> list[str]:
        return [self.blob[self.offs[r]:self.offs[r + 1]].decode("utf-8") for r in rows]

    def nbytes(self) -> int:
        return len(self.blob) + self.offs.nbytes


class ColumnIndex:
    def __init__(self, name: str, handles: Handles, gram_hash: np.ndarray, post: Packed,
                 watermark: Any):
        # {"column": WRITE_STAMP, "snapshot": "<pg_snapshot of the build>"} (recheck_sql)
        self.name, self.handles, self.watermark = name, handles, watermark
        self.gram_hash, self.post = gram_hash, post

    @classmethod
    def build(cls, name: str, rows: Iterable[tuple[str, Optional[str]]], as_of: Any,
              handles: Optional[Handles] = None) -> "ColumnIndex":
        """``rows``: (handle, value) in the order of ``handles`` when given, all read in the
        snapshot ``as_of`` names."""
        names: list[str] = []
        lists: dict[str, array] = {}
        for r, (handle, value) in enumerate(rows):
            if handles is None:
                names.append(handle)
            if not value:
                continue
            for g in grams(norm(value)):
                got = lists.get(g)
                if got is None:
                    got = lists[g] = array("I")
                got.append(r)
        return cls.from_lists(name, handles or Handles(names), lists, as_of)

    @classmethod
    def from_lists(cls, name: str, handles: Handles, lists: dict[str, array], as_of: Any
                   ) -> "ColumnIndex":
        by_hash: dict[int, list[str]] = {}
        for g in lists:
            by_hash.setdefault(lexeme_hash(g), []).append(g)
        keys = np.array(sorted(by_hash), dtype=np.int64)
        parts = []
        for k in keys:   # a hash shared by two 3-grams holds both rows lists: still a superset
            gs = by_hash[int(k)]
            arr = np.frombuffer(lists[gs[0]], dtype=np.uint32)
            for g in gs[1:]:
                arr = np.union1d(arr, np.frombuffer(lists[g], dtype=np.uint32))
            parts.append(arr)
        starts = np.zeros(len(keys) + 1, dtype=np.int64)
        np.cumsum([len(p) for p in parts], out=starts[1:])
        values = np.concatenate(parts) if parts else np.zeros(0, np.uint32)
        enc = packed.encode(starts, values)
        return cls(name, handles, keys, Packed(**enc), as_of)

    def nbytes(self, with_handles: bool = True) -> int:
        return (self.gram_hash.nbytes + self.post.nbytes()
                + (self.handles.nbytes() if with_handles else 0))

    def _gram_rows(self, g: str) -> np.ndarray:
        # 3-grams are hashed (64-bit); a collision can only add rows: still a superset
        h = lexeme_hash(g)
        k = int(np.searchsorted(self.gram_hash, h))
        if k < len(self.gram_hash) and self.gram_hash[k] == h:
            return self.post.get(k)
        return np.zeros(0, np.int64)

    def rows(self, needed: set[str]) -> np.ndarray:
        """The rows holding every 3-gram of ``needed`` (non-empty)."""
        lists = sorted((self._gram_rows(g) for g in needed), key=len)
        rows = lists[0]
        for other in lists[1:]:
            if not len(rows):
                break
            rows = np.intersect1d(rows, other, assume_unique=True)
        return rows

    def candidates(self, pattern: str, escape: Optional[str] = "\\") -> dict[str, Any]:
        return _answer(self.name, [self], pattern, escape)


def _answer(name: str, parts: Sequence["ColumnIndex"], pattern: str,
            escape: Optional[str]) -> dict[str, Any]:
    """The candidates of ``pattern`` over a column's parts (the build's, then each delta's:
    ``LiveColumn``), as of the newest part's cut-off: one row's handle may come from two parts
    (rewritten since: still a superset), counted once."""
    t = time.perf_counter()
    needed = set()
    for run in literal_runs(pattern, escape):
        needed |= grams(norm(run))
    base = {"index_column": name, "as_of": parts[-1].watermark}
    if not needed:
        return {**base, "status": "all", "reason": "no literal run of 3 characters",
                "elapsed_ms": round((time.perf_counter() - t) * 1000, 2)}
    got = [(part, part.rows(needed)) for part in parts]
    n = sum(len(r) for _p, r in got)
    total = sum(len(part.handles) for part in parts)
    if not n:
        status, handles = "none", []
    elif n > ALL_SHARE * total:
        return {**base, "status": "all", "reason": f"{n} candidate rows",
                "elapsed_ms": round((time.perf_counter() - t) * 1000, 2)}
    else:
        status = "some"
        handles = list(dict.fromkeys(h for part, r in got for h in part.handles.get(
            int(x) for x in r)))
    return {**base, "status": status, "handles": handles,
            "elapsed_ms": round((time.perf_counter() - t) * 1000, 2)}


class LiveColumn:
    """A column's candidate index kept current (``delta``): the build's ``ColumnIndex`` and one
    per catch-up holding the rows written past the previous cut-off (new or rewritten: their
    grams as they are now). A deleted row's handle may still be a candidate: a superset, as the
    contract allows. One tuple, replaced whole by ``add``."""

    def __init__(self, base: "ColumnIndex"):
        self.name = base.name
        self.parts: tuple[ColumnIndex, ...] = (base,)

    @property
    def watermark(self) -> Any:
        return self.parts[-1].watermark

    def add(self, part: "ColumnIndex") -> None:
        self.parts = (*self.parts, part)

    def candidates(self, pattern: str, escape: Optional[str] = "\\") -> dict[str, Any]:
        return _answer(self.name, self.parts, pattern, escape)

    def nbytes(self, with_handles: bool = True) -> int:
        return sum(p.nbytes(with_handles) for p in self.parts)


class CandidateIndex:
    def __init__(self, columns: dict[str, ColumnIndex]):
        self.columns = columns

    def candidates(self, table: str, column: str, pattern: str,
                   escape: Optional[str] = "\\") -> dict[str, Any]:
        name = f"{table}.{column}"
        if name not in self.columns:
            raise KeyError(f"no candidate index for {name}")
        if not isinstance(pattern, str):
            raise BadPattern("pattern is text")
        return self.columns[name].candidates(pattern, escape)

    def nbytes(self) -> int:
        parts = [p for c in self.columns.values()
                 for p in (c.parts if isinstance(c, LiveColumn) else (c,))]
        tables = {id(p.handles): p.handles.nbytes() for p in parts}
        return sum(p.nbytes(False) for p in parts) + sum(tables.values())

    @classmethod
    def build_from(cls, conn: Any, names: Sequence[str] = COLUMNS, log=print
                   ) -> "CandidateIndex":
        """One scan per table, every table in ONE snapshot (repeatable read) whose
        ``pg_current_snapshot()`` is the cut-off: its handles once, every indexed column's
        3-gram lists. A table without the write stamp is left out, said (its column then
        answers KeyError: the caller runs the condition as written)."""
        present = {(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT table_schema, table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'biz'")}
        tables: dict[str, list[str]] = {}
        for name in names:
            schema, table, column = name.split(".")
            if (schema, table, column) not in present:
                log(f"{name}: not in this database (skipped, said)")
                continue
            if (schema, table, WRITE_STAMP) not in present:
                log(f"{name}: no {WRITE_STAMP} column, rows written later could not be told "
                    "apart (skipped, said)")
                continue
            tables.setdefault(f"{schema}.{table}", []).append(column)
        out = {}
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            snap = conn.execute("SELECT pg_current_snapshot()::text").fetchone()[0]
            as_of = cutoff(snap)
            for qual, cols in tables.items():
                t = time.perf_counter()
                sel = ", ".join(f'"{c}"' for c in cols)
                names_: list[str] = []
                lists: list[dict[str, array]] = [{} for _ in cols]
                for r, row in enumerate(conn.execute(
                        f"SELECT handle, {sel} FROM {qual} WHERE handle IS NOT NULL")):
                    names_.append(row[0])
                    for i, value in enumerate(row[1:]):
                        if not value:
                            continue
                        li = lists[i]
                        for g in grams(norm(value)):
                            got = li.get(g)
                            if got is None:
                                got = li[g] = array("I")
                            got.append(r)
                handles = Handles(names_)
                for i, c in enumerate(cols):
                    out[f"{qual}.{c}"] = ColumnIndex.from_lists(f"{qual}.{c}", handles,
                                                                lists[i], as_of)
                    lists[i] = {}
                log(f"{qual} ({', '.join(cols)}): {len(handles)} rows, "
                    f"{sum(out[f'{qual}.{c}'].nbytes(False) for c in cols) / 2**20:.0f} MB + "
                    f"handles {handles.nbytes() / 2**20:.0f} MB, {time.perf_counter() - t:.0f} s")
        return cls(out)


_PRED = None


def predicates(sql: str) -> list[tuple[str, str, bool]]:
    """(column, pattern, case_insensitive) of each ``col [NOT] I?LIKE '<literal>'`` in a
    statement (a pattern that is not a plain literal is skipped: never guessed)."""
    import re
    global _PRED
    if _PRED is None:
        _PRED = re.compile(r"(?:\b\w+\.)?\"?(\w+)\"?\s+(NOT\s+)?(I?LIKE)\s+'((?:[^']|'')*)'",
                           re.IGNORECASE)
    out = []
    for col, neg, op, pat in _PRED.findall(sql):
        if neg:
            continue          # NOT ILIKE cannot be narrowed by candidates
        out.append((col.lower(), pat.replace("''", "'"), op.upper() == "ILIKE"))
    return out


def probe(dsn: str, statements: Sequence[str], log=print) -> dict[str, Any]:
    """Per predicate on a sealed column: candidates (superset?) and time, against Postgres's
    ILIKE over today's plaintext with today's indexes."""
    import psycopg
    conn = psycopg.connect(dsn, autocommit=True, options="-c default_transaction_read_only=on")
    t = time.perf_counter()
    rss0 = _rss_mb()
    index = CandidateIndex.build_from(conn, log=log)
    built = {"build_s": round(time.perf_counter() - t, 1), "rss_mb_added": _rss_mb() - rss0,
             "index_mb": round(index.nbytes() / 2**20)}
    by_col: dict[str, list[str]] = {}
    for name in index.columns:
        by_col.setdefault(name.split(".")[2], []).append(name)
    rows = []
    for sql in statements:
        for col, pat, ci in predicates(sql):
            for name in by_col.get(col, ()):
                schema, table, column = name.split(".")
                t = time.perf_counter()
                truth = {r[0] for r in conn.execute(
                    f'SELECT handle FROM {schema}.{table} WHERE "{column}" '
                    f"{'ILIKE' if ci else 'LIKE'} %s AND handle IS NOT NULL", (pat,))}
                sql_ms = (time.perf_counter() - t) * 1000
                t = time.perf_counter()
                got = index.candidates(f"{schema}.{table}", column, pat)
                mem_ms = (time.perf_counter() - t) * 1000
                cand = None if got["status"] == "all" else set(got.get("handles") or [])
                missed = 0 if cand is None else len(truth - cand)
                rows.append({"col": name, "status": got["status"], "truth": len(truth),
                             "candidates": None if cand is None else len(cand),
                             "missed": missed, "sql_ms": sql_ms, "mem_ms": mem_ms})
    conn.close()
    pct = lambda v, q: round(float(np.percentile(v, q)), 1) if v else None
    narrowed = [r for r in rows if r["status"] != "all"]
    built["columns"] = sorted(index.columns)
    return {**built, "predicates": len(rows), "statements": len(statements),
            "missed_rows_total": sum(r["missed"] for r in rows),
            "status": {s: sum(r["status"] == s for r in rows) for s in ("some", "none", "all")},
            "candidates_over_truth_p50": pct([r["candidates"] / max(r["truth"], 1)
                                              for r in narrowed], 50),
            "sql_ms": [pct([r["sql_ms"] for r in rows], q) for q in (50, 90)],
            "mem_ms": [pct([r["mem_ms"] for r in rows], q) for q in (50, 90)]}


def _rss_mb() -> int:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    return 0


if __name__ == "__main__":
    import sys
    stmts = json.loads(Path(sys.argv[1]).read_text())
    stmts = [s if isinstance(s, str) else (s.get("sql") or s.get("statement") or "")
             for s in stmts]
    print(json.dumps(probe(os.environ["DSN"], stmts, log=lambda m: print(m, flush=True)),
                     indent=1))
