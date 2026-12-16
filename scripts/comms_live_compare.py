"""Stored vs live mail/Teams text on recorded Ask questions (security plan part A proof,
model-free): for each recorded run, every mail and Teams item it surfaced is read live
(``integrations.comms_live``, the code Ask uses with ``PLX_COMMS_TEXT=live``) and compared
with what is stored: the text's sha256 against ``ontology.text_fields.text_digest`` (the
capture's own hash of the same Graph text body), and each ``said`` the SQL tool shows. Timing
per question is the wall time of reading all its items at Ask's concurrency.

Writes numbers, statuses and booleans only (no text, no subject, no id) to ``--out``. Items
of an excluded person's mailbox are not read and are counted (``skipped_excluded``).

Run where the Graph read credential is (the app box today; GET only, read-only, small):
    python3 -m scripts.comms_live_compare --out <file.json> <run.json or dir>...
``--runs-from <sample.json>`` takes the run paths of the 12-10 sample (35 mail questions).
Exit 0 when every comparable item matched, 1 otherwise, 2 on bad input.

Evidence label: injected-transport in tests (``tools/tests/test_comms_live_compare.py``)."""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from integrations import comms_live  # noqa: E402

# candidate handles in a recorded run; each is then validated by ``comms_live.target``
_MAIL = re.compile(r"graph-mail://[0-9a-f-]{36}/[A-Za-z0-9_\-=+/]+@[A-Za-z0-9_\-=+/%]+")
_TEAMS = re.compile(r"teams-(?:chat|channel)://[^\s'\"\]\),#]+@[A-Za-z0-9_\-.]+")


def handles(text: str) -> list[str]:
    """The whole-message mail and Teams handles a run names (attachments, pages left out)."""
    text = unquote(text)
    out = []
    for h in _MAIL.findall(text):
        pre, ck = h.rsplit("@", 1)
        out.append(pre + "@" + quote(unquote(ck), safe=""))
    for h in _TEAMS.findall(text):
        mid, ver = h.rsplit("@", 1)
        scheme, rest = mid.split("://", 1)
        out.append(f"{scheme}://" + "/".join(quote(p, safe="") for p in rest.split("/"))
                   + "@" + ver)
    return [h for h in dict.fromkeys(out) if comms_live.target(h) is not None]


def runs(paths: Sequence[str]) -> list[tuple[str, str]]:
    """``(question id, run file)`` for each recorded run file under ``paths``."""
    out = []
    for p in paths:
        files = sorted(glob.glob(os.path.join(p, "**", "*.json"), recursive=True)) \
            if os.path.isdir(p) else [p]
        for f in files:
            out.append((hashlib.sha256(f.encode()).hexdigest()[:10], f))
    return out


def stored(pg: Any, items: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Per handle: the stored text digest, the stored ``said``, whether the row is an
    excluded person's, and a Teams channel reply's parent."""
    if not items:
        return {}
    out: dict[str, dict[str, Any]] = {h: {} for h in items}
    for h, digest in pg.execute(
            "SELECT version_handle, text_digest FROM ontology.text_fields WHERE "
            "version_handle = ANY(%s) AND field_path = 'row.body_text'", (list(items),)):
        out[h]["digest"] = digest
    for view in ("emails", "teams_messages"):
        reply = "reply_to" if view == "teams_messages" else "NULL::text"
        for h, said, excluded, parent in pg.execute(
                f"SELECT handle, said, coalesce(excluded, false), {reply} FROM biz.{view} "
                "WHERE handle = ANY(%s)", (list(items),)):
            out[h].update(said=said, excluded=bool(excluded), view=view, reply_to=parent)
    return out


def said_of(pg: Any, previews: Iterable[str]) -> dict[str, Any]:
    from operating.pg import mail_said
    got = sorted(set(previews))
    if not got:
        return {}
    return dict(pg.execute(f"SELECT x, {mail_said.said_sql('x')} FROM unnest(%s::text[]) x",
                           (got,)).fetchall())


def compare(pg: Any, live: Any, qid: str, run_file: str,
            clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    items = handles(Path(run_file).read_text(encoding="utf-8", errors="replace"))
    have = stored(pg, items)
    skipped = [h for h in items if have.get(h, {}).get("excluded")]
    want = [h for h in items if h not in skipped]
    started = clock()
    got = live.read(want, reply_to={h: have[h]["reply_to"] for h in want
                                    if have.get(h, {}).get("reply_to")})
    wall = (clock() - started) * 1000
    said = said_of(pg, [g.preview for g in got.values() if g.preview is not None])
    row: dict[str, Any] = {"qid": qid, "items": len(items), "skipped_excluded": len(skipped),
                           "read": len(want), "wall_ms": round(wall, 1), "status": {},
                           "same_text": 0, "changed_text": 0, "no_stored_text": 0,
                           "said_compared": 0, "said_same": 0}
    for h in want:
        g, s = got[h], have.get(h, {})
        row["status"][g.status] = row["status"].get(g.status, 0) + 1
        if g.status != comms_live.OK:
            continue
        same = g.matches(s.get("digest"))
        key = {True: "same_text", False: "changed_text", None: "no_stored_text"}[same]
        row[key] += 1
        if s.get("said") is not None:
            row["said_compared"] += 1
            live_said = said.get(g.preview) if s.get("view") == "emails" else g.text
            row["said_same"] += int(live_said == s["said"])
    return row


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    walls = sorted(r["wall_ms"] for r in rows if r["read"])

    def pct(p: float) -> float | None:
        if not walls:
            return None
        return walls[min(len(walls) - 1, int(round(p * (len(walls) - 1))))]
    total = {k: sum(r[k] for r in rows) for k in ("items", "read", "skipped_excluded",
                                                  "same_text", "changed_text",
                                                  "no_stored_text", "said_compared",
                                                  "said_same")}
    status: dict[str, int] = {}
    for r in rows:
        for k, v in r["status"].items():
            status[k] = status.get(k, 0) + v
    return {"questions": len(rows), "with_items": len(walls), **total, "status": status,
            "wall_ms_p50": pct(0.5), "wall_ms_p90": pct(0.9),
            "wall_ms_max": walls[-1] if walls else None,
            "wall_ms_mean": round(statistics.fmean(walls), 1) if walls else None}


def main(argv: Sequence[str] | None = None, *, connect: Callable[[], Any] | None = None,
         live: Any = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="*", help="recorded run files or directories")
    ap.add_argument("--runs-from", help="a sample.json whose entries name their run file")
    ap.add_argument("--set", default="", help="a label written with the results")
    ap.add_argument("--out", required=True, help="results file; - prints the summary only")
    ap.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "postgresql:///plx"))
    args = ap.parse_args(argv)
    paths = list(args.paths)
    if args.runs_from:
        paths += [q["run"] for q in json.loads(Path(args.runs_from).read_text())]
    todo = runs(paths)
    if not todo:
        print("no recorded runs given", file=sys.stderr)
        return 2
    if connect is None:
        import psycopg

        def connect() -> Any:
            return psycopg.connect(args.dsn, autocommit=True)
    reader = live if live is not None else comms_live.LiveText()
    with connect() as pg:
        rows = [compare(pg, reader, qid, f) for qid, f in todo]
    out = {"set": args.set, "label": "live-read" if live is None else "injected",
           "reader": comms_live.reader_kind(), "summary": summary(rows), "questions": rows}
    if args.out != "-":
        Path(args.out).write_text(json.dumps(out, indent=1))
    s = out["summary"]
    print(json.dumps({"schema": "plx-live-check/v1",
                      **{k: s[k] for k in ("questions", "read", "same_text", "changed_text",
                                           "said_same", "said_compared", "status",
                                           "wall_ms_p50", "wall_ms_p90")}}))
    bad = s["changed_text"] + (s["said_compared"] - s["said_same"]) + sum(
        v for k, v in s["status"].items() if k != comms_live.OK)
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
