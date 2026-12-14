"""Notebook facts that keep themselves honest: each fact may store its evidence as a
**check**, one read-only statement that says whether the fact still holds, and the notebook
re-runs it nightly and when a full reader's Ask reads the fact.

**A check** is an evidence item ``{"kind": "check", "query": "<SELECT ...>", "found":
"<what it found when the fact was written>", "at": ...}``. Its statement returns exactly one
row with a boolean ``holds`` (the fact's claim, measured now) and a text ``found`` (the
measured numbers in words). Names are the business views (``operating.pg.business_views``
schema, set as the search path), as an Ask's ``plx.sql`` statement names them. The fact's
words say what would flip it ("BC has no real postings: its newest real ... ", never "ignore
BC"); the check is how the notebook notices the day it stops being true.

**What a re-run does** (``NotebookStore.record_recheck``):

* ``holds``: the fact stands; a contradiction it had clears;
* ``contradicted``: it is shown to the Ask as contradicted, with what it found now beside
  what it found when written, from the first re-run that did not hold; after
  ``grace_days()`` (``PLX_NOTEBOOK_GRACE_DAYS``, default ``GRACE_DAYS``) it is retired:
  kept, shown as retired with why, never deleted, and no longer re-run;
* ``unrunnable``: the statement failed, timed out (``TIMEOUT_MS``) or did not answer in the
  check's shape (one row, a true/false ``holds``): neither holds nor contradicted; the fact
  says it could not be re-checked and why, and the nightly run exits 1 so the failure
  reaches a person (``deploy/systemd/plx-notebook-recheck.service``, the timer table).

A fact with no check is counted (``no_check``), never treated as re-checked.

**When**: ``nightly`` (``plx-notebook-recheck.timer``) re-runs every current fact's check;
``on_read`` re-runs the checks of the facts an Ask read matched whose last run is older than
``read_window_minutes()`` (``PLX_NOTEBOOK_READ_WINDOW_MIN``, default ``READ_WINDOW_MIN``),
``WORKERS`` at a time, before they are shown; only in a full reader's own session (a
restricted reader's door could make a fact look contradicted that holds), and the read says
what it re-ran, what it could not and why (no database address: none, and it says so).

Read-only: every statement runs in a READ ONLY transaction with ``TIMEOUT_MS``; the job
writes only the notebook.

    python3 -m operator_api.notebook_recheck nightly --state-dir DIR [--dsn DSN]

Evidence: isolated-fixture (``operator_api/tests/test_notebook_recheck.py``).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

LOG = logging.getLogger("operator_api.notebook_recheck")

CHECK_KIND = "check"
TIMEOUT_MS = 30000
GRACE_DAYS = 7.0
GRACE_ENV = "PLX_NOTEBOOK_GRACE_DAYS"
READ_WINDOW_MIN = 60.0
READ_WINDOW_ENV = "PLX_NOTEBOOK_READ_WINDOW_MIN"
WORKERS = 8
NIGHTLY_BY = "the nightly re-check"
READ_BY = "an Ask read's re-check"
_ONE_SELECT = re.compile(r"^\s*(select|with)\b", re.I)

# (columns, rows) of one statement; raises on any database error
Execute = Callable[[str], "tuple[list[str], list[tuple]]"]


def _positive(env: str, default: float) -> float:
    raw = str(os.environ.get(env, "")).strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value > 0:
        return value
    LOG.warning("%s=%r is not a positive number; using %s", env, raw, default)
    return default


def grace_days() -> float:
    return _positive(GRACE_ENV, GRACE_DAYS)


def read_window_minutes() -> float:
    return _positive(READ_WINDOW_ENV, READ_WINDOW_MIN)


def check_of(note: Mapping[str, Any]) -> Optional[str]:
    """The note's check statement; None when it has none. Two checks on one note is not a
    choice made here: the first is returned and ``run_check`` of the note reports it."""
    checks = [e for e in note.get("evidence") or ()
              if isinstance(e, Mapping) and e.get("kind") == CHECK_KIND]
    if not checks:
        return None
    return str(checks[0].get("query") or "")


def _many_checks(note: Mapping[str, Any]) -> bool:
    return sum(1 for e in note.get("evidence") or ()
               if isinstance(e, Mapping) and e.get("kind") == CHECK_KIND) > 1


def run_check(execute: Execute, query: str) -> tuple[str, Optional[str], Optional[str]]:
    """(state, found, error) of one check statement. Anything but one row with a true/false
    ``holds`` is ``unrunnable`` with the reason; nothing is guessed."""
    # one statement starting SELECT or WITH: a second one is refused by Postgres itself
    # (``pg_execute`` prepares it: one statement only; a ";" inside a quoted text is fine),
    # and the READ ONLY transaction refuses any write
    text = (query or "").strip().rstrip(";").strip()
    if not text or not _ONE_SELECT.match(text):
        return "unrunnable", None, "a check is one SELECT statement"
    try:
        columns, rows = execute(text)
    except Exception as exc:  # noqa: BLE001 - said, never swallowed
        first = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        return "unrunnable", None, f"{type(exc).__name__}: {first}"
    if len(rows) != 1:
        return "unrunnable", None, f"returned {len(rows)} rows; a check returns one row"
    row = dict(zip(columns, rows[0]))
    if "holds" not in row or "found" not in row:
        return "unrunnable", None, "a check returns the columns holds and found"
    holds = row["holds"]
    if not isinstance(holds, bool):
        return "unrunnable", None, f"holds is {holds!r}, not true or false"
    found = None if row["found"] is None else str(row["found"])
    return ("holds" if holds else "contradicted"), found, None


# what someone's own mail, chats or meetings are read from: the comms views, and any row
# whose audience is a mailbox, a chat or a meeting (its access class's audience keys); a
# business document (SharePoint files and lists, a Portal or Sage record) is not one of them
PRIVATE_VIEWS = ("emails", "teams_messages", "meetings", "meeting_transcripts", "attachments")
PRIVATE_AUDIENCES = ("mail", "mail-any", "meetings", "teams")
PRIVATE = "communications"
_WORD = re.compile(r"[a-z_][a-z0-9_]*")
_QUOTED = re.compile(r"'(?:[^']|'')*'")
_KEYWORDS = frozenset("where join on group order left right inner full cross limit union "
                      "using natural lateral having window offset fetch except intersect "
                      "and or".split())


_WHOLE_ROW = re.compile(r"\b(row_to_json|to_json|to_jsonb|json_agg|jsonb_agg|"
                        r"json_object_agg|jsonb_object_agg|row|hstore|array_agg)\s*\(", re.I)
# a star that reads every column (SELECT *, x.*, a list's *), not count(*) or a product
_STAR = re.compile(r"(?:\bselect\s+(?:distinct\s+)?|,\s*|\.)\*")
_FROM_ALIAS = re.compile(r"(?i)\b(?:FROM|JOIN)\s+([a-z_][a-z0-9_]*)(?:\s+(?:AS\s+)?"
                         r"([a-z_][a-z0-9_]*))?")


def evidence_marks(execute: Execute, statement: str) -> dict[str, Any]:
    """The access an evidence statement CAN read, from the store's own class tables, never
    from who wrote it or from what today's rows happen to hold (a later re-run may read
    rows today's did not): for every view it names, the record markings of every access
    class that view holds (any of its rows may match later), and the column markings of the
    columns it names, or of every column of the view unless it provably names only its
    columns (no ``SELECT *`` or ``x.*``, no whole-row function such as ``row_to_json``, and
    each alias or view name used only as ``alias.column``). ``private`` (full readers only)
    when it reads the comms views, a view holding rows whose audience is a mailbox, a chat or
    a meeting, a table the classes do not know, or no view they know (fail closed)."""
    bare = _QUOTED.sub(" ", (statement or "").lower())
    words = set(_WORD.findall(bare))
    _c, known = execute("SELECT DISTINCT view FROM class_counts")
    known_views = {str(v) for (v,) in known}
    views = sorted(words & known_views)
    _c, tables = execute("SELECT table_name FROM information_schema.tables "
                         "WHERE table_schema = current_schema()")
    unclassed = (words & {str(t) for (t,) in tables}) - known_views
    private = bool(words & set(PRIVATE_VIEWS)) or bool(unclassed) or not views
    if not views:
        return {"marks": [], "private": True, "views": sorted(unclassed)}
    whole = not _names_only_columns(bare, views)
    named = ", ".join("'" + v + "'" for v in views if _WORD.fullmatch(v))
    _c, rows = execute(
        "SELECT cc.view, a.rec_marks, a.doc_marks, a.audience_keys, c.marks "
        "FROM class_counts cc JOIN access_classes a ON a.id = cc.access_class "
        f"JOIN col_classes c ON c.id = cc.col_class WHERE cc.view IN ({named}) "
        "GROUP BY 1, 2, 3, 4, 5")
    marks: set[str] = set()
    for _view, rec, doc, audience, cols in rows:
        for text in [*(rec or ()), *(doc or ())]:
            marks.update(_marks_of(text))
        if any(str(k).split(":", 1)[0] in PRIVATE_AUDIENCES for k in audience or ()):
            private = True
        for col, text in (cols or {}).items():
            if whole or col in words:
                marks.update(_marks_of(text))
    return {"marks": sorted(marks), "private": private, "views": views,
            "columns": "every column" if whole else "the columns it names"}


def _names_only_columns(bare: str, views: Sequence[str]) -> bool:
    """Whether a statement (quoted text removed, lower case) provably reads only the columns
    it names: no ``*`` other than ``count(*)``, no whole-row function, and every alias of a
    view it reads (and the view's own name) used only in its FROM/JOIN or as ``x.column``."""
    if _STAR.search(bare) or _WHOLE_ROW.search(bare):
        return False
    names = set(views)
    names |= {m.group(2) for m in _FROM_ALIAS.finditer(bare)
              if m.group(1) in views and m.group(2) and m.group(2) not in _KEYWORDS}
    declared = {m.start(1) for m in _FROM_ALIAS.finditer(bare)} | {
        m.start(2) for m in _FROM_ALIAS.finditer(bare) if m.group(2)}
    for name in names:
        for m in re.finditer(rf"\b{re.escape(name)}\b", bare):
            if m.start() in declared:
                continue
            if bare[m.end():m.end() + 1] == ".":
                continue
            return False
    return True


def _marks_of(text: Any) -> list[str]:
    if text in (None, "", "[]"):
        return []
    got = json.loads(text) if isinstance(text, str) else text
    return [str(m) for m in (got if isinstance(got, list) else [got])]


def pg_execute(dsn: str) -> tuple[Execute, Callable[[], None]]:
    """A read-only executor on its own connection (lazy), and its closer."""
    held: dict[str, Any] = {}

    def execute(sql: str) -> tuple[list[str], list[tuple]]:
        import psycopg
        from operating.pg import business_views as bv
        conn = held.get("conn")
        if conn is None or conn.closed:
            conn = held["conn"] = psycopg.connect(dsn, autocommit=True, connect_timeout=10,
                                                  application_name="plx-notebook-recheck")
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(f"SET LOCAL statement_timeout = {int(TIMEOUT_MS)}")
            conn.execute(f'SET LOCAL search_path = "{bv.SCHEMA}", pg_catalog')
            cur = conn.execute(sql, prepare=True)   # one statement only (extended protocol)
            columns = [d.name for d in cur.description or ()]
            return columns, cur.fetchall()

    def close() -> None:
        conn = held.get("conn")
        if conn is not None and not conn.closed:
            conn.close()

    return execute, close


def recheck(store: Any, notes: Sequence[Mapping[str, Any]],
            executor: Callable[[], tuple[Execute, Callable[[], None]]], *, by: str,
            workers: int = WORKERS, at: Optional[str] = None) -> dict[str, Any]:
    """Re-run the checks of ``notes`` (retired ones and ones with no check are counted and
    skipped), ``workers`` at a time, each worker on its own connection (``executor()``).
    Returns the counts, the ids by state and each unrunnable one's reason."""
    out: dict[str, Any] = {"checked": 0, "holds": [], "contradicted": [], "unrunnable": {},
                           "retired": [], "no_check": 0, "already_retired": 0}
    todo, standing = [], []
    for n in notes:
        if n.get("retired_at"):
            out["already_retired"] += 1
        elif check_of(n) is None:
            out["no_check"] += 1
            if n.get("contradicted_since"):
                standing.append(n)
        else:
            todo.append(n)
    grace = grace_days()
    # a fact with no check that a newer, checked fact contradicted (``notebook._against``):
    # it stays contradicted and retires after the grace period like any other
    for n in standing:
        note = store.record_recheck(n["id"], state="contradicted", found=None, error=None,
                                    by=by, grace_days=grace, at=at)
        if note.get("retired_at"):
            out["retired"].append(n["id"])
    if not todo:
        return out

    def one(chunk: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, Optional[str],
                                                              Optional[str], Any]]:
        execute, close = executor()
        try:
            got = []
            for n in chunk:
                if _many_checks(n):
                    got.append((n["id"], "unrunnable", None,
                                "the note holds more than one check; keep one", None))
                    continue
                query = check_of(n) or ""
                try:   # what the statement can read now, decided before what it finds
                    access = evidence_marks(execute, query)
                except Exception as exc:  # noqa: BLE001 - said; nothing found is shown
                    got.append((n["id"], "unrunnable", None,
                                f"its access could not be decided ({type(exc).__name__}); "
                                "nothing it found is shown", None))
                    continue
                got.append((n["id"], *run_check(execute, query), access))
            return got
        finally:
            close()

    size = max(1, min(workers, len(todo)))
    chunks = [todo[i::size] for i in range(size)]
    with ThreadPoolExecutor(max_workers=size) as pool:
        results = [r for part in pool.map(one, chunks) for r in part]
    for nid, state, found, error, access in results:
        if access is not None:
            # widened before the new found is kept: a reader never sees what this run found
            # under the narrower marks of an earlier one
            needed = set(access["marks"]) | ({PRIVATE} if access["private"] else set())
            if store.widen_markings(nid, needed):
                out.setdefault("widened", []).append(nid)
        note = store.record_recheck(nid, state=state, found=found, error=error, by=by,
                                    grace_days=grace, at=at)
        out["checked"] += 1
        if state == "unrunnable":
            out["unrunnable"][nid] = error
        else:
            out[state].append(nid)
        if note.get("retired_at"):
            out["retired"].append(nid)
    return out


def _executor_for(backend: Any) -> Optional[Callable[[], tuple[Execute, Callable[[], None]]]]:
    own = getattr(backend, "notebook_executor", None)
    if own is not None:
        return own
    dsn = str(os.environ.get("PLX_PG_DSN", "")).strip()
    if not dsn:
        return None
    return lambda: pg_execute(dsn)


def on_read(backend: Any, store: Any, notes: Sequence[Mapping[str, Any]], *,
            whole: bool, now: Optional[datetime] = None) -> dict[str, Any]:
    """Before an Ask read shows ``notes``: re-run each current one's check last run longer
    ago than the read window. Only in a full reader's own session (``whole``); what was
    re-run, and anything not, is said."""
    due = [n for n in notes if not n.get("retired_at") and check_of(n) is not None]
    if not due:
        return {}
    if not whole:
        return {"rechecked": [], "not_rechecked": "the facts show their last nightly or full "
                                                  "reader's re-check"}
    window = read_window_minutes()
    cut = ((now or datetime.now(timezone.utc)) - timedelta(minutes=window)
           ).isoformat(timespec="seconds").replace("+00:00", "Z")
    stale = [n for n in due if (n.get("checked_at") or "") < cut]
    if not stale:
        return {"rechecked": [], "window_minutes": window}
    executor = _executor_for(backend)
    if executor is None:
        return {"rechecked": [], "not_rechecked": "no database address here; the facts show "
                                                  "their last re-check"}
    ran = recheck(store, stale, executor, by=READ_BY)
    return {"rechecked": [*ran["holds"], *ran["contradicted"], *ran["unrunnable"]],
            "window_minutes": window, "contradicted": ran["contradicted"],
            "unrunnable": ran["unrunnable"], "retired": ran["retired"]}


def api_state_dir(environ: Mapping[str, str]) -> Optional[str]:
    """The API's own ``--state-dir`` from its arguments (``PLX_API_ARGS`` in
    /etc/plx/workbench-api.env, which the unit loads): the notebook is the API's, so its
    re-check reads the same directory the API writes, never a second, fixed path (12-11: the
    unit named /var/lib/plx-workbench/state, a layout this host does not use, and failed)."""
    import shlex
    try:
        words = shlex.split(str(environ.get("PLX_API_ARGS") or ""))
    except ValueError:
        return None
    for i, word in enumerate(words):
        if word == "--state-dir" and i + 1 < len(words):
            return words[i + 1]
        if word.startswith("--state-dir="):
            return word.split("=", 1)[1]
    return None


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(prog="python3 -m operator_api.notebook_recheck")
    sub = parser.add_subparsers(dest="cmd", required=True)
    night = sub.add_parser("nightly", help="re-run every current fact's check")
    night.add_argument("--state-dir", help="default: the API's own --state-dir (PLX_API_ARGS)")
    night.add_argument("--dsn", help="default: PLX_PG_DSN (never printed)")
    args = parser.parse_args(argv)
    from . import notebook as nb
    state_dir = args.state_dir or api_state_dir(os.environ)
    if not state_dir:
        print(json.dumps({"status": "blocked", "reason": "no state directory (--state-dir or "
                                                         "the API's PLX_API_ARGS); nothing "
                                                         "re-checked"}))
        return 2
    dsn = args.dsn or str(os.environ.get("PLX_PG_DSN", "")).strip()
    if not dsn:
        print(json.dumps({"status": "blocked", "reason": "no database address (--dsn or "
                                                         "PLX_PG_DSN); nothing re-checked"}))
        return 2
    store = nb.NotebookStore(Path(state_dir) / "notebook")
    try:
        ran = recheck(store, store.all(), lambda: pg_execute(dsn), by=NIGHTLY_BY)
    finally:
        store.close()
    print(json.dumps({"checked": ran["checked"], "holds": len(ran["holds"]),
                      "contradicted": ran["contradicted"], "retired": ran["retired"],
                      "unrunnable": ran["unrunnable"], "no_check": ran["no_check"],
                      "already_retired": ran["already_retired"]}))
    return 1 if ran["unrunnable"] else 0


if __name__ == "__main__":
    sys.exit(main())
