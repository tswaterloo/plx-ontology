"""The nightly record-quality check: 50 random records of each core type, each scored by rule
against what its page shows, so a record page that falls back into junk is caught.

    python3 -m operating.record_quality run [--dsn DSN] [--n 50] [--seed DAY] [--state-dir STATE]
    python3 -m operating.record_quality crosswalk [--dsn DSN]

Each sampled business row (``operating.record_identity.KINDS``: purchase and customer orders,
customer and supplier invoices, customers, suppliers, items, batches, lots) passes when every
rule that applies to its type holds:

* ``identity``: the number its page shows (``record_identity.number``: the one staff quote)
  is this record's alone: no row of another counterparty holds it (``record_identity.holders``);
* ``counterparty``: an order or invoice names its customer or supplier; a party or item its name;
* ``totals``: a header total that is missing or 0 while its lines are priced is computed from
  the lines and said so (``value_basis``; a purchase order's header and lines are two statements, their difference one summary count); an invoice's subtotal equals its
  lines to the cent;
* ``dates``: its first own day is stated (ordered, invoiced, scheduled, received);
* ``links``: every document its page lists as the record's own (the newest
  ``record_evidence``-judged documents, as many as the page lists) is linked firmly or by a
  lead with a second fact (``record_evidence``);
* ``system_files``: none of them is a system file or the mail system's notice shown as
  someone's message.

The sample is ``md5(handle || seed)`` order (the seed is the day: a night's sample is
reproducible, and a before/after comparison reads the same records). Read-only, on the
standby (``PLX_RECORD_QUALITY_DSN``, default the quality watch's standby). The result goes to
``<state>/record-quality/status.json`` (0600) and is a part of the nightly quality watch
(``evals.watch.nightly``: ``records.<kind>.pct`` alarmed when it falls) and a line of the
number check's summary.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from . import record_evidence as rev
from . import record_identity as ri

LOG = logging.getLogger(__name__)
SCHEMA = "plx-record-quality/v1"
HOME, STATUS = "record-quality", "status.json"
DEFAULT_DSN = "host=/run/plx-standby2-pg dbname=plx user=plx_eval"
SAMPLE = 50
KINDS = tuple(ri.KINDS)
RULES = ("identity", "counterparty", "totals", "dates", "links", "system_files")
# the documents a record page lists as its own: the first page plx.documents answers it
# (``operator_api.workspace.object_workspace.MAX_DOCUMENTS``), newest first
PAGE_DOCUMENTS = 20
CENT = Decimal("0.01")
DOC_TYPES = ["Email", "Attachment", "SharePointFile"]

# orders whose stated header and priced lines disagree (``Kind.differs``): the whole view's
# count, said as ONE item beside the sample's score (``disagreement`` / ``line``), never one
# failure per order. Real, non-draft orders; of = those with both sides stated.
DIFFERS_SQL = ("SELECT count(*) FILTER (WHERE {h} IS NOT NULL AND {l} IS NOT NULL AND "
               "({h}_currency IS DISTINCT FROM {l}_currency OR abs({h} - {l}) >= 0.01)), "
               "count(*) FILTER (WHERE {h} IS NOT NULL AND {l} IS NOT NULL) "
               "FROM biz.{view} WHERE record_class = 'real' AND status IS DISTINCT FROM "
               "'draft'")
# the column is made by the view's rebuild: a deploy before it reads none (the check goes on)
HAS_COLUMN_SQL = ("SELECT 1 FROM information_schema.columns WHERE table_schema = 'biz' AND "
                  "table_name = %(view)s AND column_name = %(column)s")
SAMPLE_SQL = "SELECT * FROM biz.{view} ORDER BY md5(handle || %(seed)s) LIMIT %(n)s"
LINES_SQL = ("SELECT count(*), count({amount}), sum({amount}) FROM biz.{view} "
             "WHERE {key} = %(h)s")
DOCS_SQL = (
    "WITH d AS (SELECT DISTINCT from_object AS oid FROM ontology.link_rows "
    "WHERE to_object = ANY(%(r)s) AND superseded_at IS NULL AND tier <> 'contradicted' "
    "AND split_part(from_object, ':', 1) = ANY(%(types)s)) "
    "SELECT h, at FROM (SELECT e.handle AS h, coalesce(e.sent_at, e.received_at) AS at "
    "FROM biz.emails e JOIN d ON e.object_ids[1] = d.oid UNION ALL "
    "SELECT a.handle, NULL FROM biz.attachments a JOIN d ON a.object_ids[1] = d.oid UNION ALL "
    "SELECT s.handle, s.modified_at FROM biz.sharepoint_files s JOIN d ON s.object_ids[1] = d.oid"
    ") x ORDER BY at DESC NULLS LAST, h LIMIT %(most)s")


@dataclass(frozen=True)
class Shown:
    """What a record page shows, as the rules read it: the number in its title, the
    documents it lists as the record's own (by their ``rev.Verdict``), which of those it
    has confirmed, and which are junk on it (a system file, or the mail system's notice
    shown as someone's message). The defaults are today's pages; a comparison passes the
    page it compares with."""
    number: Callable[[str, Mapping[str, Any]], Optional[str]] = ri.number
    listed: Callable[[rev.Verdict], bool] = lambda v: v.shown == rev.EVIDENCE
    confirmed: Callable[[rev.Verdict], bool] = lambda v: v.shown == rev.EVIDENCE
    junk: Callable[[rev.Verdict], bool] = lambda v: v.shown == rev.LEFT_OUT


def _dec(value: Any) -> Optional[Decimal]:
    try:
        return None if value is None else Decimal(str(value))
    except ArithmeticError:
        return None


def _identity(pg: Any, kind: str, row: Mapping[str, Any], shown: Shown) -> tuple[bool, str]:
    number = shown.number(kind, row)
    if not number:
        return False, "no number shown"
    holders = ri.holders(pg, kind, number)
    if ri.shared(holders):
        return False, f"{number} is {len(holders)} records' number"
    return True, number


def _totals(pg: Any, kind: str, row: Mapping[str, Any]) -> tuple[Optional[bool], str]:
    spec = ri.KINDS[kind]
    if spec.total is None or spec.lines is None:
        return None, "no header total"
    view, key, amount = spec.lines
    n, priced, total = pg.execute(LINES_SQL.format(view=view, key=key, amount=amount),
                                  {"h": row["handle"]}).fetchone()
    header = _dec(row.get(spec.total))
    lines = _dec(total)
    basis = str(row.get(spec.total_basis) or "") if spec.total_basis else ""
    if not n:
        return (header is not None, "no lines; header " + ("stated" if header is not None
                                                           else "missing"))
    if spec.differs is not None:
        # the header and its lines are two statements of the record: their difference is the
        # view's one summary count (``DIFFERS_SQL``), never one failure per record
        if header is None or lines is None or priced < n:
            return None, f"header {header}, lines {lines} ({priced} of {n} priced): no comparison"
        return (True, "consistent") if abs(header - lines) < CENT else (
            None, f"header {header} beside its lines' {lines}: counted in the summary")
    if (header is None or header == 0) and lines not in (None, Decimal(0)):
        if priced < n:
            # a line with no trusted price (``line_total`` NULL: none stated, or a migrated line
            # no origin line checks) makes the sum partial: it says nothing of a missing header
            return None, f"{n - priced} of {n} lines have no trusted price: no sum to compare"
        return (basis not in ("", "header"),
                f"header {header} with lines {lines}: " + (f"computed ({basis})" if basis
                                                           not in ("", "header")
                                                           else "not computed"))
    if spec.total_basis is None and lines is not None and header is not None \
            and abs(header - lines) >= CENT:
        return False, f"header {header} is not its lines' {lines}"
    return True, "consistent"


def score_row(pg: Any, kind: str, row: Mapping[str, Any], *, today: date,
              shown: Shown = Shown()) -> dict[str, Any]:
    """Each rule's verdict on one business row: True, False or None (does not apply), with
    a note per rule."""
    spec = ri.KINDS[kind]
    out: dict[str, Any] = {"handle": row["handle"], "number": shown.number(kind, row),
                           "rules": {}, "notes": {}}

    def put(rule: str, ok: Optional[bool], note: str) -> None:
        out["rules"][rule], out["notes"][rule] = ok, note

    put("identity", *_identity(pg, kind, row, shown))
    named = row.get(spec.counterparty) if spec.counterparty else row.get(spec.name or "")
    put("counterparty", named not in (None, ""), str(named or "none named"))
    put("totals", *_totals(pg, kind, row))
    if spec.dates:
        first = row.get(spec.dates[0])
        put("dates", first is not None, f"{spec.dates[0]} {first or 'missing'}")
    else:
        put("dates", None, "a party or item has no own day")
    root = rev.root_of_row(pg, row["handle"])
    if root is None:
        put("links", False, "its page cannot be read: no record behind the row")
        put("system_files", None, "no record")
        return out
    roots = sorted(rev.read_root(pg, root, today).oids)
    docs = [h for h, _at in pg.execute(DOCS_SQL, {"r": roots, "types": DOC_TYPES,
                                                   "most": PAGE_DOCUMENTS}).fetchall()]
    verdicts = rev.assess(pg, root, [{"citation": h} for h in docs], today=today)
    listed = [v for v in verdicts.values() if shown.listed(v)]
    loose = [v for v in listed if not shown.confirmed(v)]
    junk = [v for v in listed if shown.junk(v)]
    put("links", not loose, f"{len(listed)} listed, {len(loose)} with no second fact")
    put("system_files", not junk, f"{len(junk)} system files listed")
    out["documents"] = {"linked": len(docs), "listed": len(listed)}
    return out


def score(pg: Any, *, n: int = SAMPLE, seed: str, today: date,
          kinds: Sequence[str] = tuple(ri.KINDS), shown: Shown = Shown(),
          sample: Optional[Mapping[str, Sequence[str]]] = None) -> dict[str, Any]:
    """Per kind: the sampled rows, how many pass every rule that applies, each rule's
    pass/fail/n.a. counts and the failing rows' notes. ``sample``: the handles to score
    (a before/after comparison over the same records) instead of drawing them."""
    out: dict[str, Any] = {"seed": seed, "n": n, "kinds": {}}
    for kind in kinds:
        spec = ri.KINDS[kind]
        if sample is not None:
            cur = pg.execute(f"SELECT * FROM biz.{spec.view} WHERE handle = ANY(%(h)s)",
                             {"h": list(sample.get(kind) or ())})
        else:
            cur = pg.execute(SAMPLE_SQL.format(view=spec.view), {"seed": seed, "n": n})
        cols = [c.name for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        scored, failed = [], 0
        tally = {r: {"pass": 0, "fail": 0, "na": 0} for r in RULES}
        for row in rows:
            try:
                got = score_row(pg, kind, row, today=today, shown=shown)
            except Exception as exc:  # noqa: BLE001 - a row that cannot be scored fails, said
                LOG.warning("record %s not scored: %s", row.get("handle"), exc)
                got = {"handle": row.get("handle"), "rules": {"read": False},
                       "notes": {"read": f"{type(exc).__name__}: {exc}"[:200]}}
                if hasattr(pg, "rollback"):
                    pg.rollback()   # the failed statement ends its transaction; read on
            ok = all(v is not False for v in got["rules"].values())
            failed += not ok
            for rule, v in got["rules"].items():
                if rule in tally:
                    tally[rule]["na" if v is None else "pass" if v else "fail"] += 1
            scored.append(got)
        total = len(rows)
        out["kinds"][kind] = {
            "n": total, "pass": total - failed,
            "pct": round(100.0 * (total - failed) / total, 1) if total else None,
            "rules": tally, "handles": [r["handle"] for r in scored],
            "fails": [{"handle": r["handle"], "number": r.get("number"),
                       "failed": {k: r["notes"].get(k) for k, v in r["rules"].items()
                                  if v is False}}
                      for r in scored if any(v is False for v in r["rules"].values())]}
    out["disagreements"] = {}
    for kind in kinds:
        spec = ri.KINDS[kind]
        if not spec.differs:
            continue
        shown = {"noun": spec.noun, "count": None, "of": None, "share_pct": None}
        out["disagreements"][kind] = shown
        head, lines = spec.differs
        if pg.execute(HAS_COLUMN_SQL, {"view": spec.view, "column": head}).fetchone():
            count, of = pg.execute(DIFFERS_SQL.format(h=head, l=lines, view=spec.view)).fetchone()
            shown.update(count=int(count or 0), of=int(of or 0),
                         share_pct=round(100.0 * count / of, 1) if of else None)
    every = [k for k in out["kinds"].values() if k["n"]]
    passed = sum(k["pass"] for k in every)
    total = sum(k["n"] for k in every)
    out["all"] = {"n": total, "pass": passed,
                  "pct": round(100.0 * passed / total, 1) if total else None}
    return out


def line(result: Mapping[str, Any]) -> str:
    """One line: the share passing per type and in all, then one clause per kind whose header
    and lines disagree (the count, its share and the change since the last run)."""
    parts = [f"{k} {v['pct']}%" for k, v in (result.get("kinds") or {}).items()
             if v.get("pct") is not None]
    allp = (result.get("all") or {}).get("pct")
    said = [f"{d['count']} of {d['of']} {d['noun']}s ({d['share_pct']}%) state a total and "
            "lines that disagree" + ("" if d.get("change") is None else
                                     f" ({d['change']:+d} since the last run" + (
                                         "" if d.get("share_change") is None else
                                         f", its share {d['share_change']:+.1f} points") + ")")
            for d in (result.get("disagreements") or {}).values() if d.get("count")]
    return (f"records passing {allp}% of {(result.get('all') or {}).get('n')}"
            + (f" ({', '.join(parts)})" if parts else "") + "".join(f"; {t}" for t in said))


def _baseline(prior: Mapping[str, Any], kind: str, day: str) -> Optional[dict[str, Any]]:
    """What a run on ``day`` is compared with: the last run of an earlier day. A status already
    written today passes on its own baseline, so a second run in a day does not reset the
    change to nothing. An earlier run that read no count carries its own baseline forward (an
    unreadable night does not start the next one afresh); None when there is none."""
    was = (prior.get("disagreements") or {}).get(kind) or {}
    seen = str(prior.get("checked_at") or "")[:10]
    if seen < day:
        if isinstance(was.get("count"), int) and isinstance(was.get("of"), int):
            return {"day": seen, "count": was["count"], "of": was["of"]}
        return was.get("baseline")   # that run could not read it: its baseline stands, unchanged
    return was.get("baseline")


def track(prior: Mapping[str, Any], kind: str, d: dict[str, Any], day: str) -> None:
    """Give disagreement ``d`` (``count`` of ``of``) of ``kind`` its change since ``prior``'s
    last run of an earlier day (``baseline``, ``change``, ``share_change``): the one reading
    of "is it getting worse" for every standing disagreement (the numbers check's stock items
    use it too, ``numbers_check.run``)."""
    base = _baseline(prior, kind, day)
    read = isinstance(d.get("count"), int) and isinstance(d.get("of"), int)
    d["baseline"] = base
    d["change"] = d["count"] - base["count"] if base and read else None
    # the share, not the count: a count that rises with the table is no worsening
    d["share_change"] = round(100.0 * (d["count"] / d["of"] - base["count"] / base["of"]), 4) \
        if base and read and d["of"] > 0 and base["of"] > 0 else None


def write_status(state: Path, result: Mapping[str, Any], now: Optional[datetime] = None) -> Path:
    home = state / HOME
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = home / STATUS
    tmp = path.with_suffix(".tmp")
    now = now or datetime.now(timezone.utc)
    prior = read_status(state) or {}
    for kind, d in (result.get("disagreements") or {}).items():
        track(prior, kind, d, now.date().isoformat())
    tmp.write_text(json.dumps({"schema": SCHEMA, "checked_at": now.isoformat(),
                               "line": line(result), **result}, default=str))
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def read_status(state: Path) -> Optional[dict[str, Any]]:
    try:
        got = json.loads((state / HOME / STATUS).read_text())
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def run(dsn: str, *, n: int = SAMPLE, seed: Optional[str] = None,
        kinds: Iterable[str] = tuple(ri.KINDS)) -> dict[str, Any]:
    import psycopg
    today = datetime.now(timezone.utc).date()
    with psycopg.connect(dsn) as pg:
        pg.read_only = True
        return score(pg, n=n, seed=seed or today.isoformat(), today=today, kinds=list(kinds))


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="operating.record_quality")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dsn", default=os.environ.get("PLX_RECORD_QUALITY_DSN", DEFAULT_DSN))
    r.add_argument("--n", type=int, default=SAMPLE)
    r.add_argument("--seed")
    r.add_argument("--kinds", default=",".join(ri.KINDS))
    r.add_argument("--state-dir", type=Path)
    c = sub.add_parser("crosswalk")
    c.add_argument("--dsn", default=os.environ.get("PLX_RECORD_QUALITY_DSN", DEFAULT_DSN))
    a = ap.parse_args(argv)
    if a.cmd == "crosswalk":
        import psycopg
        with psycopg.connect(a.dsn) as pg:
            print(json.dumps(ri.crosswalk(pg), indent=1))
        return 0
    kinds = [k for k in a.kinds.split(",") if k]
    unknown = sorted(set(kinds) - set(ri.KINDS))
    if unknown:
        print(f"unknown kinds: {unknown}", file=sys.stderr)
        return 2
    result = run(a.dsn, n=a.n, seed=a.seed, kinds=kinds)
    if a.state_dir is not None:
        write_status(a.state_dir, result)
    print(json.dumps({"line": line(result), "all": result["all"],
                      "kinds": {k: {x: v[x] for x in ("n", "pass", "pct", "rules")}
                                for k, v in result["kinds"].items()}}, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
