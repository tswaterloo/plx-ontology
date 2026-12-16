"""Insights: questions that stay answered. An insight is ONE read-only SELECT over the
guarded business views (the statement ``plx.sql`` runs for the Ask), a title, its
definition in plain words and how to draw it. Every time it is shown it reads again
through ``plx.sql`` AS THE PERSON LOOKING (their door: their rows, their cells, no
Freightcom row), so a dashboard tile is as live as the business tables and never shows
anyone more than their own Ask would.

One kind: **saved**, a person's own (``insights.insight``, migration 0046): a chart the Ask
drew pinned to their dashboard (the chart keeps the statement it was drawn from:
``simple_ask.charts``), or a statement they wrote. Only its owner lists, opens or deletes it.
The declared built-in tiles (a catalogue of fixed formulas for every reader) are
retired (owner 12-08/12-09: no fixed definitions behind a screen); Home's lists and Team's
standings are the model's own answers (``panel_answers``, ``tile_insights``).

Who sees which rows of a people view (the Team rule, ``TeamViewMixin._team_scope``, decided
per request from the signed-in session only) is applied to rows the door already scoped: it
only ever removes.

Evidence: isolated-fixture (``operator_api/tests/test_insights.py``) until the live walk
in MASTER."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence, TypeVar

from . import models as m
from .backend_pages import same_answer_access
from .errors import UserFacing

SCOPES = ("self", "org", "full", "everyone")
SCHEDULES = ("", "hourly", "daily", "weekly")
NOTIFY = ("never", "rows", "new_rows", "every_run", "crosses")
WATCH_OPS = ("above", "below")
# which rows a watched line is read on: "any" row past it; the "latest" row (along the
# chart's axis, ``order``, per currency when no ``where`` names one), so old months never
# come to them; the "total" of the column over the rows (of one currency)
WATCH_ROWS = ("any", "latest", "total")
_COLUMN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
STREAM_WORKERS = 8      # tiles of the one-response dashboard read at the same time
log = logging.getLogger(__name__)
RUN_SECONDS = 1800.0    # a read that has hung (no socket answer), queue wait included: never a cut for speed
AHEAD_PRIORITY = 3      # reads nobody waits on: after page reads (-1..1) and warm-ups (2)
SAVED_ID = re.compile(r"^s([1-9][0-9]{0,17})$")

# Every refusal names what is missing in plain words (the app shows these sentences as
# they are: ``app/src/lib/errors.ts`` INSIGHT_CODES). A tile someone did not write is never
# answered with a nudge to rephrase it.
REFUSED = {
    "unavailable": ("Saved insights aren't switched on on this server.", 503),
    "view_as_refused": ("Nothing is saved while you view as someone else.", 403),
    "insight_not_saved": ("Insights can't be saved just now: who may be named in them "
                          "could not be checked. Try again shortly.", 503),
    "insight_invalid_sql": ("That statement can't be saved: {detail}", 422),
    "insight_result_gone": ("That result is no longer kept, so it can't be pinned. Ask again "
                            "and pin the new answer.", 404),
    "insight_chart": ("That chart can't be drawn from this statement: {detail}", 422),
    "insight_watch": ("A number to watch needs its line: {detail}.", 422),
    "insight_not_built": ("This view needs {detail}, which the business tables on this server "
                          "don't have yet. It shows once they are next rebuilt.", 503),
    "insight_gone": ("This statement reads {detail}, which the business tables don't have "
                     "(it may have been renamed or removed).", 422),
    "insight_not_ready": ("The business tables are being rebuilt just now. This view reads "
                          "again when they are done.", 503),
    "insight_too_slow": ("This view took longer than the {detail} read limit, so nothing is "
                         "shown. Refresh to try again.", 504),
    "insight_withheld": ("This view reads something outside what you can see, so nothing is "
                         "shown.", 403),
    "insight_unreadable": ("This view could not be read just now. Refresh to try again; if it "
                           "keeps failing, tell the Workbench team.", 503),
    "not_found": ("No such insight.", 404),
    "filter_unworkable": ("That filter can't be applied: {detail}.", 422),
    "statement_unreadable": ("That statement can't be read: {detail}.", 422),
    "view_as_statement": ("Changed filters aren't read while you view as someone else.", 403),
}


class Refused(UserFacing):
    def __init__(self, code: str, detail: str = "") -> None:
        message, status = REFUSED[code]
        super().__init__(code, message.format(detail=str(detail)[:300]), status)


@dataclass(frozen=True)
class Spec:
    id: str
    title: str
    about: str
    sql: str
    chart: Mapping[str, Any] = field(default_factory=dict)
    group: str = "Mine"
    person: str = ""          # the column holding the person's directory id (person rows)
    scope: str = "everyone"
    # people counted after the Team rule: {"by": [columns], "count": <name>, "counted":
    # <person column>, "order": "count_desc" | "as_read"} (``rolled_up``)
    rollup: Mapping[str, Any] = field(default_factory=dict)
    question: str = ""
    # a measure the data cannot support (``operating.fill_contract``): its tile says so, with
    # the fills, instead of a figure
    unmeasurable: str = ""
    schedule: str = ""
    notify: str = "never"
    watch: Mapping[str, Any] = field(default_factory=dict)   # notify "crosses": the line
    saved: bool = False
    last_run: str = ""        # a scheduled one: when it last ran by itself, what it found
    page_id: str = ""         # saved answer page id (PLAN-P2-A7), when part of a saved page
    page_title: str = ""      # saved answer page title, when part of a saved page
    # pinned from a cited result (``InsightSave.result``): its statement stays on the server;
    # the tile shows ``said`` (the model's plain description) and never the statement
    result: str = ""


def _chart_spec(raw: Any) -> dict[str, Any]:
    """The chart spec (``charts.parse``) of ``raw``, else {} (drawn as a table)."""
    from .charts import parse
    return parse(raw) or {}


# brief wait on a single-tile GET before returning 425 FILLING so fast urgent tiles answer 200
FILL_WAIT_SECONDS = 2.0


def ahead_refs(specs: Sequence[Spec]) -> list[str]:
    """The statements read ahead of a dashboard listing ``specs`` (the reader's pinned charts),
    in their order."""
    return [ref(s) for s in specs]


# ----------------------------------------------------------------------------- the store

class Store:
    """Saved insights over the backend's Postgres (beside memory and templates):
    ``connect`` gives a connection; ``rules`` is the memory store, whose people exclusion
    decides every write as it does there."""

    COLS = ("id", "title", "question", "sql", "chart", "schedule", "notify", "watch")

    def __init__(self, connect: Callable[[], Any], rules: Any) -> None:
        self.connect, self.rules = connect, rules

    @classmethod
    def for_backend(cls, backend: Any) -> Optional["Store"]:
        memory = getattr(backend, "memory", None)
        pool = getattr(memory, "pool", None)
        return cls(pool.connection, memory) if pool is not None else None

    def _writable(self, reader: Any) -> None:
        from . import work_log as wl
        if getattr(getattr(reader, "session", None), "view_as", False):
            raise Refused("view_as_refused")
        try:
            guard = self.rules._guard()
        except Exception:  # noqa: BLE001 - undecidable: closed
            guard = None
        if guard is None or wl._actor_excluded(guard, reader):
            raise Refused("insight_not_saved")

    @staticmethod
    def _spec(row: Sequence[Any]) -> Spec:
        from .insights_pages import page_meta
        rid, title, question, sql, chart, schedule, notify, watch = row
        raw_chart = chart if isinstance(chart, Mapping) else json.loads(chart or "{}")
        pmeta = page_meta(raw_chart)
        kept_from = raw_chart.get("_from") if isinstance(raw_chart.get("_from"), Mapping) else {}
        group = f"Page: {pmeta['title']}" if pmeta.get("title") else "Mine"
        return Spec(id=f"s{rid}", title=title,
                    about=str(kept_from.get("said") or "") or question or "", sql=sql,
                    result=str(kept_from.get("result") or ""),
                    chart=_chart_spec(raw_chart), group=group,
                    question=question or "", schedule=schedule, notify=notify,
                    watch=watch_of(watch), saved=True,
                    page_id=pmeta.get("id", ""), page_title=pmeta.get("title", ""))

    def list(self, owner: str) -> list[Spec]:
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {', '.join('i.' + c for c in self.COLS)}, r.ran_at, r.status, "
                "r.reason, r.row_count, r.new_rows FROM insights.insight i LEFT JOIN LATERAL "
                "(SELECT * FROM insights.run x WHERE x.insight_id = i.id ORDER BY x.ran_at "
                "DESC, x.id DESC LIMIT 1) r ON i.schedule <> '' WHERE i.owner = %s AND "
                "i.deleted_at IS NULL ORDER BY i.position, i.id", (owner,)).fetchall()
        return [Spec(**{**self._spec(r[:len(self.COLS)]).__dict__,
                        "last_run": last_run(*r[len(self.COLS):])}) for r in rows]

    def set_schedule(self, reader: Any, sid: str, schedule: str, notify: str,
                     watch: Optional[Mapping[str, Any]] = None) -> Optional[Spec]:
        """Set when one of ``reader``'s saved insights runs by itself and when it comes to
        them (``crosses``: when a number of it crosses ``watch``'s line); None when it is not
        theirs."""
        self._writable(reader)
        hit = SAVED_ID.match(sid or "")
        if not hit or schedule not in SCHEDULES or notify not in NOTIFY:
            return None
        line = watch_of(watch)
        if notify == "crosses" and not line:
            raise Refused("insight_watch", "name the column, above or below, and a number")
        with self.connect() as conn:
            got = conn.execute(
                "UPDATE insights.insight SET schedule = %s, notify = %s, watch = %s, "
                "updated_at = now() WHERE id = %s AND owner = %s AND deleted_at IS NULL "
                "RETURNING id", (schedule, notify, json.dumps(line if notify == "crosses"
                                                               else {}),
                                 int(hit.group(1)), reader.key)).fetchone()
            conn.commit()
        return self.get(reader.key, sid) if got else None

    def layout(self, owner: str) -> tuple[list[str], list[str]]:
        """A person's own arrangement of their dashboard: (order, hidden), tile ids; nothing
        kept is ([], [])."""
        with self.connect() as conn:
            row = conn.execute("SELECT tile_order, hidden FROM insights.layout WHERE owner = %s",
                               (owner,)).fetchone()
        return (list(row[0] or []), list(row[1] or [])) if row else ([], [])

    def list_and_layout(self, owner: str) -> tuple[list[Spec], tuple[list[str], list[str]]]:
        """Fetch saved insights and dashboard layout on a single pooled connection."""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {', '.join('i.' + c for c in self.COLS)}, r.ran_at, r.status, "
                "r.reason, r.row_count, r.new_rows FROM insights.insight i LEFT JOIN LATERAL "
                "(SELECT * FROM insights.run x WHERE x.insight_id = i.id ORDER BY x.ran_at "
                "DESC, x.id DESC LIMIT 1) r ON i.schedule <> '' WHERE i.owner = %s AND "
                "i.deleted_at IS NULL ORDER BY i.position, i.id", (owner,)).fetchall()
            lrow = conn.execute("SELECT tile_order, hidden FROM insights.layout WHERE owner = %s",
                                (owner,)).fetchone()
        specs = [Spec(**{**self._spec(r[:len(self.COLS)]).__dict__,
                         "last_run": last_run(*r[len(self.COLS):])}) for r in rows]
        lay = (list(lrow[0] or []), list(lrow[1] or [])) if lrow else ([], [])
        return specs, lay

    def set_layout(self, reader: Any, order: Sequence[str], hidden: Sequence[str]) -> None:
        """Keep ``reader``'s order and hidden tiles (whole: what is sent replaces what was)."""
        self._writable(reader)
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO insights.layout (owner, tile_order, hidden) VALUES (%s, %s, %s) "
                "ON CONFLICT (owner) DO UPDATE SET tile_order = EXCLUDED.tile_order, "
                "hidden = EXCLUDED.hidden, updated_at = now()",
                (reader.key, list(order), list(hidden)))
            conn.commit()

    def get(self, owner: str, sid: str) -> Optional[Spec]:
        hit = SAVED_ID.match(sid or "")
        if not hit:
            return None
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(self.COLS)} FROM insights.insight WHERE id = %s AND "
                "owner = %s AND deleted_at IS NULL", (int(hit.group(1)), owner)).fetchone()
        return self._spec(row) if row else None

    def save(self, reader: Any, spec: Spec) -> Spec:
        self._writable(reader)
        with self.connect() as conn:
            (n,) = conn.execute("SELECT count(*) FROM insights.insight WHERE owner = %s AND "
                                "deleted_at IS NULL", (reader.key,)).fetchone()
            (rid,) = conn.execute(
                "INSERT INTO insights.insight (owner, title, question, sql, chart, schedule, "
                "notify, watch, position) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id",
                (reader.key, spec.title, spec.question, spec.sql,
                 json.dumps({**dict(spec.chart), **({"_from": {"result": spec.result,
                                                               "said": spec.about}}
                                                    if spec.result else {})}),
                 spec.schedule, spec.notify, json.dumps(watch_of(spec.watch)
                                                        if spec.notify == "crosses" else {}),
                 n)).fetchone()
            conn.commit()
        return Spec(**{**spec.__dict__, "id": f"s{rid}", "saved": True})

    def delete(self, reader: Any, sid: str) -> bool:
        self._writable(reader)
        hit = SAVED_ID.match(sid or "")
        if not hit:
            return False
        with self.connect() as conn:
            got = conn.execute(
                "UPDATE insights.insight SET deleted_at = now(), updated_at = now() WHERE "
                "id = %s AND owner = %s AND deleted_at IS NULL RETURNING id",
                (int(hit.group(1)), reader.key)).fetchone()
            conn.commit()
        return got is not None


_Placed = TypeVar("_Placed", Spec, m.InsightInfo)


def arranged(specs: Sequence[_Placed], order: Sequence[str], hidden: Sequence[str]
             ) -> tuple[list[_Placed], list[_Placed]]:
    """(shown, hidden) as the person arranged them: shown tiles in their order, then tiles
    they have not placed (new ones, in their default order); hidden ones apart. Ids the
    person kept that no longer exist are ignored, never an error."""
    away = set(hidden)
    by_id = {s.id: s for s in specs}
    placed = [by_id[i] for i in dict.fromkeys(order) if i in by_id and i not in away]
    seen = {s.id for s in placed}
    rest = [s for s in specs if s.id not in seen and s.id not in away]
    return placed + rest, [s for s in specs if s.id in away]


# ----------------------------------------------------------------------------- reading

def _every_row(view: Any, sql: str) -> Any:
    """``plx.sql``'s result of ``sql`` with EVERY row: the tool shows one page of a result
    and holds the rest under its id (``{"page": id, "offset": n}``), so a tile or page that
    does arithmetic on rows reads page after page until the result's last row. An error
    from a later page is returned as the error (never a first page said whole)."""
    out = view._call("plx.sql", {"sql": sql})
    if not isinstance(out, Mapping) or "error" in out or not isinstance(out.get("rows"), list):
        return out
    rows = list(out["rows"])
    page = out
    while (page.get("profile") or {}).get("page") and page.get("result"):
        page = view._call("plx.sql", {"page": page["result"], "offset": len(rows)})
        if not isinstance(page, Mapping) or "error" in page or not page.get("rows"):
            return page if isinstance(page, Mapping) and "error" in page else {
                "error": {"code": "query_failed", "message": "a result page came back empty"}}
        rows.extend(page["rows"])
    if len(rows) == len(out["rows"]):
        return out
    # every row held is now read: rows past the first page are no longer unseen
    return {**out, "rows": rows, "row_count": len(rows),
            "truncated": bool(page.get("truncated")),
            "profile": {**(out.get("profile") or {}), "shown": len(rows)}}


def read_sql(backend: Any, reader: Any, sql: str,
             seconds: float = RUN_SECONDS, ahead: bool = False) -> Mapping[str, Any]:
    """``plx.sql``'s result of ``sql`` as ``reader`` (their door), or ``Refused`` saying in
    plain words what kept it from being read (``why_unread``); ``seconds``: its time,
    queue wait included."""
    # on the page read workers, never the access workers: those decide every request's
    # door and search policy (2 threads), and a dashboard's dozen tiles plus the reads
    # ahead held both, so every page waited behind them (live: tiles 11-13 s, Home 15 s).
    # ``ahead`` (nobody waits: reads ahead, scheduled runs): after every page read and
    # as a long read, so one read worker always stays free for the pages.
    worker = getattr(backend, "reads", None) or getattr(backend, "access_worker", None)
    try:
        out = worker.run(reader, lambda view: _every_row(view, sql),
                         timeout=seconds, priority=AHEAD_PRIORITY if ahead else 0,
                         long=ahead)
    except TimeoutError:
        raise Refused("insight_too_slow", f"{RUN_SECONDS:.0f}-second") from None
    if not isinstance(out, Mapping) or "error" in out or not isinstance(out.get("columns"),
                                                                       list):
        err = (out or {}).get("error") if isinstance(out, Mapping) else None
        raise why_unread(err if isinstance(err, Mapping) else {}, sql)
    return out


_MISSING = re.compile(r'(column|relation) "?([A-Za-z_][A-Za-z0-9_."]*?)"? does not exist')
_LIMIT = re.compile(r"past (\d+) s\b")


def _declared(sql: str, kind: str, name: str) -> Optional[str]:
    """Plain words for a column or view the business views declare (``business_views.VIEWS``)
    that ``sql`` reads and the served tables lack: "staff.person_id (their directory id)";
    None when no declared view of the statement has it."""
    from operating.pg import business_views as bv
    leaf = name.replace('"', "").rsplit(".", 1)[-1].lower()
    said = sql.lower()
    for vname, v in sorted(bv.VIEWS.items()):
        if not re.search(rf"(?<![a-z0-9_]){re.escape(vname)}(?![a-z0-9_])", said):
            continue
        if kind == "relation" and vname == leaf:
            return f"the {vname} table ({v.doc.split('(')[0].split(',')[0].strip()})"
        for col in v.cols:
            if kind == "column" and col.name == leaf:
                return f"{vname}.{leaf} ({col.doc.split(':')[0].split('(')[0].strip()})"
    # the views made over the communications views (``comms_findings``)
    from operating.ontology_tools_sql import COMMS_DERIVED_ABOUT
    if kind == "relation" and leaf in COMMS_DERIVED_ABOUT:
        about = COMMS_DERIVED_ABOUT[leaf][0].split("(")[0].strip()
        return f"the {leaf} table ({about})"
    return None


def why_unread(err: Mapping[str, Any], sql: str) -> UserFacing:
    """What a reader is told when ``plx.sql`` did not read ``sql`` (its error ``err``): what
    is missing or why, never a nudge to rephrase. A column or view the business views
    declare but the served tables lack is "not built yet"; one nobody declares is gone; a
    statement past the time limit is too slow; a rebuild in progress says so; a refused
    read says it is outside what they can see; anything else is the server's failure."""
    code = str(err.get("code") or "")
    message = str(err.get("message") or "")
    if code == "busy":
        from .errors import BUSY
        return BUSY
    if code in ("timeout", "too_costly"):
        hit = _LIMIT.search(message)
        return Refused("insight_too_slow", f"{hit.group(1)}-second" if hit else "time")
    if code == "not_ready":
        return Refused("insight_not_ready")
    if code in ("not_readable", "egress_withheld", "not_permitted", "forbidden", "refused",
                "denied"):
        return Refused("insight_withheld")
    hit = _MISSING.search(message) if code in ("sql_error", "unknown_view") else None
    if hit:
        kind, name = hit.group(1), hit.group(2).replace('"', "")
        declared = _declared(sql, kind, name)
        if declared:
            return Refused("insight_not_built", declared)
        return Refused("insight_gone", f"{'the column' if kind == 'column' else 'the table'} "
                       f"{name.rsplit('.', 1)[-1]}")
    if code == "invalid_sql":
        return Refused("insight_invalid_sql", message or "plx.sql refused it")
    return Refused("insight_unreadable")


def _text(cell: Any) -> Optional[str]:
    from .simple_ask import _cell_text
    return _cell_text(cell)


def rolled_up(spec: Spec, columns: Sequence[str], rows: Sequence[Sequence[Any]],
              gone: Callable[[str], bool]) -> tuple[list[str], list[list[Any]]]:
    """A counting view's rows (one per counted person) grouped by ``rollup.by`` with how
    many people each holds (``rollup.count``), a person the Team rule hides or the people
    exclusion does not clear counted nowhere; the counted person's column dropped."""
    r = spec.rollup
    if not r:
        return list(columns), [list(x) for x in rows]
    cols = list(columns)
    if r["counted"] not in cols or any(c not in cols for c in r["by"]):
        return [*r["by"], r["count"]], []
    at = cols.index(r["counted"])
    keys = [cols.index(c) for c in r["by"]]
    groups: dict[tuple, list[Any]] = {}
    for row in rows:
        pid = (_text(row[at]) or "").strip().lower() if len(row) > at else ""
        if not pid or gone(pid):
            continue
        key = tuple(_text(row[i]) if i < len(row) else None for i in keys)
        if key not in groups:
            groups[key] = [row[i] if i < len(row) else None for i in keys] + [0]
        groups[key][-1] += 1
    out = list(groups.values())
    if r["order"] == "count_desc":
        out.sort(key=lambda g: -g[-1])
    return [*r["by"], r["count"]], out


def visible_rows(spec: Spec, columns: Sequence[str], rows: Sequence[Sequence[Any]],
                 everyone: bool, me: frozenset[str], gone: Callable[[str], bool]
                 ) -> tuple[list[str], list[list[Any]], list[Optional[str]]]:
    """(columns, rows, each row's person id) a reader is shown of a result: a counting
    view's people counted first (``rolled_up``); a person view's rows only for the people
    the Team rule shows them (``spec.scope``), its person column dropped; a result without
    one as it came (the door scoped it)."""
    columns, rows = rolled_up(spec, columns, rows, gone)
    if not spec.person:
        return list(columns), [list(r) for r in rows], [None] * len(rows)
    if spec.person not in columns:
        return [c for c in columns if c != spec.person], [], []
    at = list(columns).index(spec.person)
    kept, people = [], []
    for row in rows:
        pid = (_text(row[at]) or "").strip().lower() if len(row) > at else ""
        if not pid or gone(pid):
            continue
        if spec.scope == "self" and not everyone and pid not in me:
            continue
        kept.append([c for i, c in enumerate(row) if i != at])
        people.append(pid)
    return [c for c in columns if c != spec.person], kept, people


def last_run(ran_at: Any, status: Any, reason: Any, rows: Any, new: Any) -> str:
    """A scheduled insight's last run in plain words ('' when it has not run)."""
    if ran_at is None:
        return ""
    from .insights_runs import business_now
    when = business_now(ran_at).strftime("%b %d, %I:%M %p ET").replace(" 0", " ")
    if status != "ok":
        return f"Last ran {when}: it could not be read. {reason}".strip()
    found = f"{rows} row" + ("" if rows == 1 else "s")
    return f"Last ran {when}: {found}" + (f", {new} new" if new else "") + "."


def watch_of(raw: Any) -> dict[str, Any]:
    """A watched line (column, above/below, a finite number) from stored or sent JSON; {}
    when it is not one."""
    import math
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            return {}
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    if not isinstance(raw, Mapping):
        return {}
    column, op, value = raw.get("column"), raw.get("op"), raw.get("value")
    if not isinstance(column, str) or not _COLUMN.match(column) or op not in WATCH_OPS \
            or isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(float(value)):
        return {}
    out: dict[str, Any] = {"column": column, "op": op, "value": float(value)}
    row = raw.get("row") or "any"
    if row not in WATCH_ROWS:
        return {}
    if row != "any":
        out["row"] = row
    where = raw.get("where")
    if hasattr(where, "model_dump"):
        where = where.model_dump()
    if where is not None:
        wcol, wval = (where.get("column"), where.get("value")) \
            if isinstance(where, Mapping) else (None, None)
        if not isinstance(wcol, str) or not _COLUMN.match(wcol) \
                or not isinstance(wval, str) or not 0 < len(wval.strip()) <= 200:
            return {}
        out["where"] = {"column": wcol, "value": wval.strip()}
    order = raw.get("order")
    if order is not None:
        if not isinstance(order, str) or not _COLUMN.match(order):
            return {}
        out["order"] = order
    return out


MOVE_COLUMN = "move_pct"     # a measure monitor's watched column (``measure_watch``)
WATCH_DAYS = 7               # a measure monitor's default period: this week against the last
WATCH_PCT = 20.0             # the line of a "moves by" monitor when none is named
UNUSUAL_COLUMN = "unusual"   # a "tell me when it is unusual" monitor's watched column
UNUSUAL_LINE = 2.0           # how many spreads from its usual level counts as unusual
UNUSUAL_PERIODS = 12         # the earlier periods its usual level is read from
UNUSUAL_LEAST = 4            # fewer earlier periods with any record: nothing is judged


def measure_watch(name: str, days: Any = None, move_pct: Any = None, above: Any = None,
                  below: Any = None) -> Spec:
    """A monitor over one catalogue measure (``operating.measures``), as an unsaved insight
    to save and schedule: either "tell me when it moves" (a dated measure: its last ``days``
    against the ``days`` before, watched on ``move_pct``, the size of the move either way in
    percent of the earlier period, past ``move_pct``) or "tell me when it goes above / below
    a number" (any measure, its ``value``). Its ``question`` is the why question the alert
    offers to ask, so the reason is read live, as the person, when it fires. Refuses
    (``Refused("insight_watch")``) a name, period or line the measure does not hold."""
    import math
    from operating import measures as ms
    from operating.ontology_tools_sql import ToolError
    entry = next((e for k, e in ms.measures().items()
                  if isinstance(name, str) and name.strip().lower() in (k, e["name"].lower())),
                 None)
    if entry is None:
        raise Refused("insight_watch", "name a measure of the catalogue")
    number = lambda v: (v is not None and not isinstance(v, bool)   # noqa: E731
                        and isinstance(v, (int, float)) and math.isfinite(float(v)))
    lines = [(op, v) for op, v in (("above", above), ("below", below)) if v is not None]
    if len(lines) > 1 or (lines and (move_pct is not None or days is not None)) \
            or any(not number(v) for _, v in lines) \
            or (move_pct is not None and not (number(move_pct) and 0 < move_pct <= 1000)):
        raise Refused("insight_watch", "a move in percent, or one number above or below")
    label = entry["name"]
    try:
        if not lines and move_pct is None:
            if not entry["date"]:
                raise Refused("insight_watch", f"{label} is a snapshot as it stands now: "
                              "watch it above or below a number")
            n = WATCH_DAYS if days is None else ms._days(days, WATCH_DAYS)
            sql = unusual_sql(entry, n)
            title = f"{label}: unusual against the last {UNUSUAL_PERIODS} periods of {n} days"
            question = (f"Why is {label.lower()} unusual in the last {n} days against the "
                        "periods before? Break it down and say what drove it.")
            watch = {"column": UNUSUAL_COLUMN, "op": "above", "value": UNUSUAL_LINE}
        elif lines:
            sql, _ = ms.statement(entry["id"])
            op, value = lines[0]
            title = f"{label} {op} {float(value):g}"
            question = (f"Why is {label.lower()} {op} {float(value):g} now? Break it down "
                        "and say what changed.")
            watch = {"column": "value", "op": op, "value": float(value)}
        else:
            n = WATCH_DAYS if days is None else days
            inner, _ = ms.statement(entry["id"], None, n, True)
            # no change (a period with rows but no readable value) or nothing before: no
            # move (NULL), never "up from 0"
            sql = (f"SELECT m.*, round(abs(100.0 * m.change / nullif(m.previous, 0)), 1) "
                   f"AS {MOVE_COLUMN} FROM ({inner}) m")
            pct = WATCH_PCT if move_pct is None else float(move_pct)
            title = f"{label}: moves {pct:g}% or more, last {n} days against the {n} before"
            question = (f"Why did {label.lower()} change in the last {n} days against the "
                        f"{n} days before? Break it down and say what drove it.")
            watch = {"column": MOVE_COLUMN, "op": "above", "value": pct}
    except ToolError as exc:
        raise Refused("insight_watch", str(exc)) from None
    return Spec(id="", title=title[:200], about=entry["definition"], sql=sql,
                question=question, notify="crosses", watch=watch)


def unusual_sql(entry: Mapping[str, Any], days: int) -> str:
    """One dated catalogue measure over rolling periods of ``days`` ending now (0 = the
    latest, 1 the one before, up to ``UNUSUAL_PERIODS`` back), per its ``per`` column:
    the latest period's value (``current``), the earlier ones' mean (``usual``), spread
    (sample standard deviation), lowest and highest, how many had any record, and
    ``unusual``: how many spreads the latest is from the usual level. A period with no record
    is not one of them (a source captured only lately is judged on what it holds); fewer
    than ``UNUSUAL_LEAST`` earlier periods, or no spread, judges nothing (NULL)."""
    from operating.measures import value_sql
    per, date, n = entry["per"], entry["date"], int(days)
    keys = f"{per}, " if per else ""
    where = f"({entry['where']}) AND " if entry["where"] else ""
    group = f" GROUP BY {per}" if per else ""
    return (
        f"WITH b AS (SELECT {keys}floor(extract(epoch FROM now() - {date}) / {n * 86400})"
        f"::int AS ago, {value_sql(entry)} AS value FROM {entry['view']} WHERE {where}{date} "
        f"> now() - interval '{n * (UNUSUAL_PERIODS + 1)} days' AND {date} <= now() "
        f"GROUP BY {keys}ago), s AS (SELECT {keys}"
        "max(value) FILTER (WHERE ago = 0) AS current, "
        "round(avg(value) FILTER (WHERE ago > 0), 2) AS usual, "
        "round(stddev_samp(value) FILTER (WHERE ago > 0), 2) AS spread, "
        "min(value) FILTER (WHERE ago > 0) AS lowest, "
        "max(value) FILTER (WHERE ago > 0) AS highest, "
        f"count(*) FILTER (WHERE ago > 0) AS periods_before FROM b{group}) "
        "SELECT s.*, CASE WHEN periods_before >= "
        f"{UNUSUAL_LEAST} THEN round(abs(coalesce(current, 0) - usual) / nullif(spread, 0), 1) "
        f"END AS {UNUSUAL_COLUMN} FROM s")


def hide_builder_result(read: dict[str, Any]) -> dict[str, Any]:
    """One chart's read (as sent) for a reader who is not the owner or a Team reader: its
    statement and the views and filters parsed from it are the builder's (12-02: SQL and table
    names stay Advanced-only on the server too, not only hidden on the page). The rows, chart,
    definition in words, period and exclusions are everyone's."""
    return {**read, "sql": "", "work": None}


def hide_builder_fields(listed: dict[str, Any]) -> dict[str, Any]:
    """The dashboard list (as sent) for a reader who is not the owner or a Team reader: each
    measure's governed SQL and source table are the builder's, so they are not sent (the page
    hides them too, but a hidden field still travels)."""
    return {**listed, "measures": [{**mi, "sql": None, "source": ""}
                                   for mi in listed.get("measures") or []]}


# What a read of a measure carries from its statement: the governed SQL (``sql``), the measure's
# own entry's copy of it, the table work-out of the statement (``work``) and the scope line the
# host writes from its conditions. The builder sees them; every other reader gets the figures.
_STATEMENT_KEYS = frozenset({"sql", "statement", "work", "scope"})


def hide_statement(payload: Any) -> Any:
    """``payload`` (a measure read as the genie tool returns it, any depth) without the
    statement it was worked out from: the same rule as ``hide_builder_fields`` on the list."""
    if isinstance(payload, dict):
        return {k: hide_statement(v) for k, v in payload.items() if k not in _STATEMENT_KEYS}
    if isinstance(payload, list):
        return [hide_statement(v) for v in payload]
    return payload


def info(spec: Spec) -> m.InsightInfo:
    return m.InsightInfo(id=spec.id, title=spec.title, about=spec.about, group=spec.group,
                         saved=spec.saved, question=spec.question or None,
                         chart=m.ChartSpec(**spec.chart) if spec.chart else None,
                         schedule=spec.schedule, notify=spec.notify,
                         watch=m.InsightWatch(**spec.watch) if spec.watch else None,
                         last_run=spec.last_run or None,
                         fixed_dates=fixed_dates(spec.sql) if spec.saved else None,
                         page_id=spec.page_id or None,
                         page_title=spec.page_title or None)


_DATE_LITERAL = re.compile(r"'(\d{4}-\d{2}-\d{2})")


def _plain_day(iso: str) -> str:
    """'2026-11-25' -> '25 Nov 2026'; invalid date stays as-is."""
    try:
        d = dt.date.fromisoformat(iso)
    except ValueError:
        return iso
    return f"{d.day} {d.strftime('%b %Y')}"


def fixed_dates(sql: str) -> Optional[str]:
    """The first and last fixed dates a saved statement names ('1 Jan 2026 to
    21 Nov 2026', or the one date), None when it names none (its periods are read from
    now(), so it moves with the date)."""
    days = sorted(set(_DATE_LITERAL.findall(sql or "")))
    if not days:
        return None
    if len(days) == 1:
        return _plain_day(days[0])
    return f"{_plain_day(days[0])} to {_plain_day(days[-1])}"


def count_rows(backend: Any, reader: Any, sql: str, seconds: float = RUN_SECONDS,
               ahead: bool = False) -> Optional[int]:
    """How many rows ``sql`` has in all as ``reader`` reads it (a second read; only for a
    result a cap cut), None when it could not be counted: a cut list says so, never a
    cut count taken for the whole."""
    try:
        got = read_sql(backend, reader, f"SELECT count(*) AS n FROM (\n{sql.strip().rstrip(';')}\n) AS plx_all",
                       seconds, ahead=ahead)
        return int(str(got["rows"][0]["cells"][0]))
    except Exception:  # noqa: BLE001 - the list still shows, saying only its first rows
        return None


def read_now(backend: Any, reader: Any, sql: str,
             seconds: float = RUN_SECONDS, ahead: bool = False) -> dict[str, Any]:
    """``read_sql`` with when it was read, and (when a cap cut it) how many rows there are."""
    started = dt.datetime.now(dt.timezone.utc)
    got = read_sql(backend, reader, sql, seconds, ahead=ahead)
    out: dict[str, Any] = {"got": got, "read_at": started.isoformat(timespec="seconds")}
    if got.get("truncated"):
        out["total"] = count_rows(backend, reader, sql, seconds, ahead=ahead)
    return out


def result(backend: Any, reader: Any, spec: Spec, scope: tuple,
           read: Optional[Mapping[str, Any]] = None, stored: bool = False) -> m.InsightResult:
    """``spec`` as ``reader`` reads it (``read``: an answer ``read_now`` gave them, kept
    a few minutes; else read now): its rows (cells as text), its chart drawn from them, the
    people its rows are about (their Team keys) and its definition. The Team rule and the
    chart are applied here on every open."""
    from .charts import draw
    from .team_view import key_of
    everyone, me, gone = scope[:3]
    read = read or read_now(backend, reader, spec.sql)
    got = read["got"]
    raw = [r.get("cells", []) for r in got.get("rows") or () if isinstance(r, Mapping)]
    columns, rows, people = visible_rows(spec, [str(c) for c in got["columns"]], raw,
                                         everyone, frozenset(me), gone)
    if spec.unmeasurable:
        unknown = spec.unmeasurable     # the data is too thin for a figure: said, whatever rows read
    elif rows:
        unknown = None
    else:
        unknown = read.get("unknown_base") if stored else None
    total = None
    if got.get("truncated") and not spec.person and not spec.rollup and \
            not (stored and "total" not in read):
        # a statement the Team rule can drop rows of (person rows, a rolled-up count) has no
        # total the count read could give: it says only its first rows, never a wrong "of M"
        total = read["total"] if "total" in read else count_rows(backend, reader, spec.sql)
    chart = None
    if spec.chart:
        drawn = draw(spec.chart, columns, rows, title=spec.title, as_of=got.get("as_of"),
                     sql=spec.sql, truncated=bool(got.get("truncated")))
        if drawn and spec.result:
            drawn["sql"] = None       # the checks above used it; the tile never sends it
        if drawn and total is not None:
            drawn["rows_total"] = total
        chart = m.AskChart(**drawn) if drawn else None
    return m.InsightResult(
        **info(spec).model_dump(), sql="" if spec.result else spec.sql, columns=columns,
        rows=[[_text(c) for c in r] for r in rows],
        people=[key_of(p) if p else None for p in people],
        row_count=len(rows), truncated=bool(got.get("truncated")), total_rows=total,
        checked=(m.InsightChecked(**read["checked"]) if isinstance(read.get("checked"), Mapping)
                 else None),
        not_measurable=unknown, as_of=_text(got.get("as_of")), read_at=read["read_at"], drawn=chart,
        work=None if spec.result else work_of(spec.sql),
        served=m.InsightServed(**read["fast"]) if isinstance(read.get("fast"), Mapping) else None)


def work_of(sql: str) -> Optional[m.QueryWork]:
    """What a statement reads and filters on (``sql_work``), its views among the business
    views and the views made over them."""
    from operating.pg import business_views as bv
    from operating.pg.comms_identity import TABLE_OF
    from operating.sql_work import work
    got = work(sql, (*bv.VIEWS, "comms_findings", *TABLE_OF, "records", "record_links",
                     "ar_daily_snapshots"))
    return m.QueryWork(**got) if got else None


def statement_as_is(sql: str) -> str:
    """``sql`` read as it is (no filter changed: an answer's chart opened to show its work),
    checked as ``plx.sql`` checks any statement; ``Refused`` in plain words otherwise."""
    from operating.ontology_tools_sql import ToolError, check
    try:
        return check(sql)
    except ToolError as exc:
        raise Refused("statement_unreadable", exc.message) from None


def filtered_sql(sql: str, edits: Sequence[Any]) -> str:
    """``sql`` with the reader's filter edits (``sql_work.edited``), checked as ``plx.sql``
    checks any statement; ``Refused`` in plain words otherwise."""
    from operating.ontology_tools_sql import ToolError, check
    from operating.sql_work import Unworkable, edited
    try:
        return check(edited(sql, [e.model_dump() if hasattr(e, "model_dump") else e
                                  for e in edits]))
    except Unworkable as exc:
        raise Refused("filter_unworkable", str(exc)) from None
    except ToolError as exc:
        raise Refused("filter_unworkable", exc.message) from None


# ----------------------------------------------------------------------------- the backend

def ref(spec: Spec) -> str:
    """What a tile's answer is kept and read ahead under: its statement (read as the reader)."""
    return spec.sql


def _viewing_as(reader: Any) -> bool:
    return bool(getattr(getattr(reader, "session", None), "view_as", False))


class StreamOnce:
    """What one dashboard stream reads once for all its tiles, each part on first use:
    the door's stamp and the reader's access state (``_insight_access``). A tile's own answer,
    door and refusals are its own."""

    def __init__(self, host: Any, reader: Any, scope: tuple) -> None:
        self._host, self._reader, self._scope = host, reader, scope
        self._lock = threading.Lock()
        self._got: dict[str, Any] = {}

    def _once(self, name: str, read: Callable[[], Any]) -> Any:
        with self._lock:
            if name not in self._got:
                self._got[name] = read()
            return self._got[name]

    def stamp(self) -> Optional[int]:
        return self._once("stamp", lambda: self._host._insight_keeper().kept._stamp())

    def access(self) -> Any:
        return self._once("access", lambda: self._host._insight_access(self._reader))

    def tile_faces(self) -> list[dict[str, Any]]:
        """The reader's tiles as shown (``tile_insights.faces``), read once for the stream."""
        from . import tile_insights
        return self._once("tiles", lambda: tile_insights.faces(self._host, self._reader)[0])


class NotStored(Exception):
    """Nothing stored for this reader's tile yet (stored-only reads, ``insight_result``): its
    read has been started in the background; the request never waits for it."""


FILLING = UserFacing("insight_filling", "This chart is being prepared. It appears here when "
                     "its first read is stored.", 425)


class NotKept(Exception):
    """``insight_result(kept_only=True)``: nothing kept would answer the tile now."""


class InsightsMixin:
    """``/api/insights``: the reader's dashboard (their own tiles and pinned charts), one
    insight read now, save (pin) and delete."""

    _insight_store: Any = None

    def insight_store(self) -> Optional[Store]:
        if self._insight_store is None:
            self._insight_store = Store.for_backend(self)
        return self._insight_store

    def _insight_scope(self, reader: Any) -> tuple:
        from . import team_accounts as ta_accounts
        from . import team_view as tv
        everyone, me, gone, known = self._team_scope(reader)   # type: ignore[attr-defined]
        snap = tv.snapshot(self._team_file()) if hasattr(self, "_team_file") else None
        people = (snap or {}).get("people") if isinstance(snap, Mapping) else None
        shared = ta_accounts.shared_ids(getattr(self, "state_dir", None), people)
        if not shared:
            return everyone, me, gone, known

        def gone_or_shared(oid: str) -> bool:
            return gone(oid) or oid in shared
        return everyone, me, gone_or_shared, known

    def _insight(self, reader: Any, iid: str, everyone: bool) -> Spec:
        store = self.insight_store() if SAVED_ID.match(iid or "") \
            and not _viewing_as(reader) else None
        spec = store.get(reader.key, iid) if store is not None else None
        if spec is None:
            raise Refused("not_found")
        return spec

    def insights_list(self, reader: Any, *,
                      warm_ids: Optional[Sequence[str]] = None) -> m.InsightList:
        """The reader's Insights list and Home's cards (owner 12-09: every number the model's,
        nothing preloaded): the tiles they asked (``tile_insights``: their own, then those
        shared with them) and the charts they pinned from Ask answers (saved, ``Store``), in
        their own arrangement. ``home`` names Home's cards: their own tiles whose model chose
        a headline figure; none when they have none. No catalogue tile (the retired
        built-ins, the measures) is listed or read."""
        from . import tile_insights
        everyone = self._insight_scope(reader)[0]
        problem = None
        try:
            faces, _note = tile_insights.faces(self, reader)
        except Exception:  # noqa: BLE001 - said on the page, never an empty list unsaid
            log.exception("insights: the reader's tiles could not be read")
            faces = []
            problem = "Your own charts could not be read just now. Refresh to try again."
        items: list[m.InsightInfo] = [tile_insights.info(f) for f in faces]
        # viewing as someone shows nothing of their own: each tile is asked as its reader
        store = None if _viewing_as(reader) else self.insight_store()
        saved_specs: list[Spec] = []
        order: Sequence[str] = ()
        hidden: Sequence[str] = ()
        if store is not None:
            try:
                saved_specs, (order, hidden) = store.list_and_layout(reader.key)
            except Exception:  # noqa: BLE001 - each part read on its own below, said
                log.exception("insights: a reader's saved charts and arrangement could not be "
                              "read together")
                try:
                    saved_specs = store.list(reader.key)
                except Exception:  # noqa: BLE001 - said, not silent
                    log.exception("insights: a reader's pinned charts could not be read")
                    problem = problem or ("Your pinned charts could not be read just now. "
                                          "Refresh to try again.")
                try:
                    order, hidden = store.layout(reader.key)
                except Exception:  # noqa: BLE001 - said, not silent
                    log.exception("insights layout of a reader could not be read")
                    problem = problem or ("Your own arrangement could not be read; the "
                                          "standard one is shown.")
        items += [info(s) for s in saved_specs]
        shown, away = arranged(items, order, hidden)
        if saved_specs:
            want = set(warm_ids) if warm_ids is not None else None
            warm = [s for s in saved_specs if want is None or s.id in want]
            if warm:
                keeper = self._insight_keeper()
                try:
                    keeper.ahead(reader, ahead_refs(warm), urgent=want is not None)
                except TypeError:
                    keeper.ahead(reader, ahead_refs(warm))
        return m.InsightList(scope="everyone" if everyone else "self", items=shown,
                             saving=(store is not None), measures=[], hidden=away,
                             customised=bool(order or hidden), layout_problem=problem,
                             home=m.HomeFit(basis=self._home_basis(reader),
                                            measures=tile_insights.home_ids(faces),
                                            window_days=0),
                             panels=self._panels(reader))

    @staticmethod
    def _home_basis(reader: Any) -> str:
        """The desk Home starts from (the 12-08 one, kept): the company desk for whoever may
        read the whole company (the owner, a full reader: a permission, never a title), its
        cards their own tiles and its panels (late purchase orders, the lists) the model's;
        everyone else's desk is their own work's (their tiles as cards)."""
        from . import feedback as fb
        session = getattr(reader, "session", None)
        try:
            whole = fb.owner_open(session) or fb.has_full_read_access(session)
        except Exception:  # noqa: BLE001 - the work desk stands; said in the log
            log.warning("insights: home basis not decided; the work desk is used")
            whole = False
        return "company" if whole else "work"

    def _panels(self, reader: Any) -> list[m.PanelAnswer]:
        """Every screen panel with whether the reader asked it (Home's layout reads which ids
        are still served); unreadable: none listed, said in the log."""
        from . import panel_answers
        try:
            return panel_answers.panel_list(self, reader)
        except UserFacing as refused:   # no tile store on this server: no panel is served
            log.warning("insights: panels not listed: %s", refused.code)
            return []

    def insight_layout(self, reader: Any, body: m.InsightLayout) -> m.InsightList:
        """Keep the person's own arrangement (tile order, tiles taken off) and give the
        dashboard back as it now is. Only ids of tiles this reader can be shown are kept
        (an id they may not see, or none, is refused by name)."""
        store = None if _viewing_as(reader) else self.insight_store()
        if store is None:
            raise Refused("view_as_refused" if _viewing_as(reader) else "insight_not_saved")
        from . import tile_insights
        known = {f["id"] for f in tile_insights.faces(self, reader)[0]} \
            | {s.id for s in store.list(reader.key)}
        unknown = [i for i in [*body.order, *body.hidden] if i not in known]
        if unknown:
            raise UserFacing("insight_layout_unknown", "A chart in your arrangement is not one "
                             "you can be shown: " + ", ".join(sorted(set(unknown))), 422)
        store.set_layout(reader, body.order, body.hidden)
        return self.insights_list(reader)

    def insights_stream(self, reader: Any, eager: Optional[int] = None,
                        ids: Optional[Sequence[str]] = None
                        ) -> Iterator[dict[str, Any]]:
        """The whole dashboard in one response, as lines: first ``{"list": ...}`` (what
        ``insights_list`` gives), then one ``{"id", "result"}`` or ``{"id", "error"}`` per
        tile as each finishes (read at the same time, not in order). Each tile goes through
        ``insight_result``: its own access check, last-good fallback and fail-closed refusal
        are unchanged; one tile's failure is that tile's error line, never the stream's.
        When ``ids`` is provided, those exact visible canvas tiles are streamed first in
        parallel so the dashboard finishes in one request without follow-up round-trips."""
        import contextvars
        from concurrent.futures import ThreadPoolExecutor, as_completed
        listed = self.insights_list(reader, warm_ids=ids)
        yield {"list": listed.model_dump(mode="json", exclude_none=True)}
        if not listed.items:
            return
        scope = self._insight_scope(reader)   # once for all tiles
        # read once for the whole stream, not once per tile: the door's stamp (each tile
        # waited for a Postgres read of it started after it asked), the reader's access
        # state and the built-ins they are shown (11-22: 61 kept tiles took 1.9-2.9 s)
        shared = StreamOnce(self, reader, scope)

        def one(iid: str, kept: bool) -> dict[str, Any]:
            try:
                got = self.insight_result(reader, iid, False, scope=scope, stored_only=True,
                                          shared=shared)
                return {"id": iid, "result": got.model_dump(mode="json")}
            except NotStored:
                # nothing stored for this reader yet: its read runs in the background (it
                # started with the listing) and the page asks again for the stored value;
                # the stream never computes a tile (speed 10.6 #6, KNOWN-GAPS P3)
                return {"id": iid, "later": True, "waiting": True}
            except UserFacing as exc:
                return {"id": iid, "error": {"code": exc.code, "message": exc.message,
                                             "status": exc.status}}
            except TimeoutError:
                from .errors import BUSY
                return {"id": iid, "error": {"code": BUSY.code, "message": BUSY.message,
                                             "status": BUSY.status}}
            except Exception:  # noqa: BLE001 - plain words, never a trace
                log.exception("insight tile %s failed in the dashboard stream", iid)
                return {"id": iid, "error": {"code": "internal", "status": 500,
                                             "message": "This chart could not be read. "
                                                        "Try Refresh."}}

        all_ids = [item.id for item in listed.items]
        allowed = set(all_ids)
        if ids is not None:
            eager_ids = [iid for iid in dict.fromkeys(ids) if iid in allowed]
        elif eager is not None:
            eager_ids = all_ids[:max(0, eager)]
        else:
            eager_ids = all_ids
        eager_set = set(eager_ids)

        if len(eager_ids) <= 1:
            for iid in eager_ids:
                yield one(iid, True)
        else:
            # Pre-prime the shared stamp once before fanning out across worker threads
            try:
                shared.stamp()
            except Exception:  # noqa: BLE001
                pass
            workers = min(8, len(eager_ids))
            deferred: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="insights-stream") as pool:
                futs = [pool.submit(contextvars.copy_context().run, one, iid, True)
                        for iid in eager_ids]
                for fut in as_completed(futs):
                    row = fut.result()
                    if row.get("later") and "result" not in row:
                        deferred.append(row)
                    else:
                        yield row
            for row in deferred:
                yield row

        for iid in all_ids:
            if iid not in eager_set:
                yield {"id": iid, "later": True}

    def insight_result(self, reader: Any, iid: str, again: bool = False,
                       scope: Optional[tuple] = None,
                       kept_only: bool = False, stored_only: bool = False,
                       shared: Optional["StreamOnce"] = None) -> m.InsightResult:
        """One insight as ``reader`` reads it: kept from a read of the last few minutes
        under the same door (``insights_cache``), else read now; ``again`` (their Refresh):
        read now. ``kept_only``: ``NotKept`` instead of a read now when nothing kept (or the
        reader's last answer under the same access state) would answer it. ``stored_only``:
        never reads in this request: the stored value (with its read time), else the read is
        started in the background and ``NotStored`` is raised; ``again`` then only starts the
        read again and the value stored now is returned."""
        from .insights_cache import reader_key
        from . import panel_answers, tile_insights
        if panel_answers.is_panel(iid):
            # a screen's panel (a Home list): the model's answer pinned for the reader, or
            # said not asked; nothing is read or asked here
            return panel_answers.result(self, reader, iid)
        if tile_insights.is_tile(iid):
            # one of the reader's own tiles: its pinned answer as the model gave it; nothing
            # is read or asked here (a Refresh is not an Ask again)
            return tile_insights.one(self, reader, iid,
                                     shared.tile_faces() if shared is not None else None)
        scope = scope or self._insight_scope(reader)
        spec = self._insight(reader, iid, scope[0])
        keeper, key = self._insight_keeper(), reader_key(reader)
        stamp = shared.stamp if shared is not None else None

        def same_access(held: Any) -> bool:
            # an answer read under another door stamp (a refresh since, or before a
            # restart) only while the reader's access state is the one it was read under
            was = held.get("access") if isinstance(held, dict) else None
            now = shared.access() if shared is not None else self._insight_access(reader)
            return was is not None and now is not None and same_answer_access(now, was)
        if kept_only and (key is None or again or not keeper.kept.servable(
                (key, ref(spec)), prior=same_access, stamp=stamp)):
            raise NotKept(iid)
        def _queue_urgent(sql_ref: str) -> None:
            try:
                keeper.ahead(reader, [sql_ref], urgent=True)
            except TypeError:
                keeper.ahead(reader, [sql_ref])

        def _with_as_of(held: Any) -> Any:
            if not isinstance(held, Mapping):
                return held
            got = held.get("got")
            if isinstance(got, Mapping) and not got.get("as_of") and held.get("read_at"):
                return {**held, "got": {**got, "as_of": held["read_at"]}}
            return held

        if stored_only and key is not None:
            from .insights_cache import UNFINISHED
            keeper.opened(reader, ref(spec))
            have_current = keeper.kept.servable((key, ref(spec)), prior=None, stamp=stamp)
            have = have_current or keeper.kept.servable((key, ref(spec)), prior=same_access, stamp=stamp)
            if not have:
                why = keeper.failed.get((key, ref(spec)))
                if why is not None:
                    # its last background read failed: serve the reader's last good answer
                    # (with explicit as_of) when it could not finish (504/503), and retry
                    # in the background; otherwise say why
                    _queue_urgent(ref(spec))
                    if isinstance(why, UserFacing) and why.code in UNFINISHED:
                        fallback = keeper.kept.last_good((key, ref(spec)))
                        if fallback is not None and same_access(fallback):
                            return result(self, reader, spec, scope, _with_as_of(fallback),
                                          stored=True)
                    if isinstance(why, UserFacing):
                        raise why
                    log.error("insight %s: background read failed: %r", ref(spec), why)
                    raise UserFacing("internal", "This chart could not be read. Try Refresh.",
                                     500)
                _queue_urgent(ref(spec))
            elif again:
                try:
                    keeper.again((key, ref(spec)))   # their Refresh: read behind the value
                except LookupError:
                    _queue_urgent(ref(spec))
            if not have:
                raise NotStored(iid)

            def nothing() -> Any:
                raise NotStored(iid)
            try:
                return result(self, reader, spec, scope, keeper.kept.get(
                    (key, ref(spec)), nothing, prior=same_access, stamp=stamp), stored=True)
            except NotStored:
                _queue_urgent(ref(spec))
                raise
        if key is None and stored_only:
            # a session with nothing to keep tiles under (no principals) is never read in the
            # dashboard stream's request: said, never computed here (KNOWN-GAPS P7)
            raise UserFacing("insight_unkept", "This session cannot keep chart values, so "
                             "the dashboard cannot show them.", 403)
        if key is None:
            return result(self, reader, spec, scope, self._insight_read(reader, ref(spec)))
        keeper.opened(reader, ref(spec))
        try:
            read = keeper.kept.get((key, ref(spec)),
                                   lambda: self._insight_read(reader, ref(spec)), again=again,
                                   prior=same_access, stamp=stamp)
        except UserFacing as exc:
            # a read that could not finish: the last good answer, with the time it was read
            # (``read_at`` / ``as_of``), never a 504 while one is kept
            from .insights_cache import UNFINISHED
            read = keeper.kept.last_good((key, ref(spec))) if exc.code in UNFINISHED else None
            # only while the reader's access state is the one it was read under (a revoked
            # grant, a re-marked source or an added exclusion refuse it); never when that
            # state cannot be read now or was not confirmed when it was read
            if read is not None:
                held, now = read.get("access"), self._insight_access(reader)
                if held is None or now is None or not same_answer_access(now, held):
                    read = None
            if read is None:
                raise
            read = _with_as_of(read)
        return result(self, reader, spec, scope, read)

    def wait_filling(self, reader: Any, iid: str, timeout: float = FILL_WAIT_SECONDS) -> bool:
        """Wait briefly for an already-queued urgent background read of ``iid`` to store its
        value, so fast tiles (such as ``planner_open``) return 200 on first visit instead of
        returning 425 FILLING."""
        from .insights_cache import reader_key
        key = reader_key(reader)
        if key is None or timeout <= 0:
            return False
        try:
            scope = self._insight_scope(reader)
            spec = self._insight(reader, iid, scope[0])
        except UserFacing:
            return False
        except Exception as exc:  # noqa: BLE001 - caller surfaces 425; logged here
            log.warning("insight %s: wait_filling skipped (%s)", iid, type(exc).__name__)
            return False
        keeper = self._insight_keeper()
        waiter = getattr(keeper, "wait_pending", None)
        return bool(waiter(key, ref(spec), timeout)) if callable(waiter) else False

    def insight_filtered(self, reader: Any, iid: str, edits: Sequence[Any]
                         ) -> m.InsightResult:
        """One insight read now with the reader's changed filters (their edits of its
        own statement's filters, never of its columns): through their door, the Team rule
        and the chart applied as on every open; never kept."""
        scope = self._insight_scope(reader)
        spec = self._insight(reader, iid, scope[0])
        from dataclasses import replace
        changed = replace(spec, sql=filtered_sql(spec.sql, edits))
        return result(self, reader, changed, scope, read_now(self, reader, changed.sql))

    def statement_read(self, reader: Any, sql: str, edits: Sequence[Any]
                       ) -> m.StatementRead:
        """An answer's statement read now with the reader's changed filters, through their
        own door (what their Ask reads); refused when viewing as someone else or when the
        reader could not save it as an insight (a statement read as them is what saving
        one does)."""
        if _viewing_as(reader):
            raise Refused("view_as_statement")
        store = self.insight_store()
        if store is None:
            raise Refused("unavailable")
        store._writable(reader)
        changed = filtered_sql(sql, edits) if edits else statement_as_is(sql)
        read = read_now(self, reader, changed)
        got = read["got"]
        rows = [[_text(c) for c in r.get("cells", [])] for r in got.get("rows") or ()
                if isinstance(r, Mapping)]
        return m.StatementRead(sql=changed, columns=[str(c) for c in got["columns"]],
                               rows=rows, row_count=len(rows),
                               truncated=bool(got.get("truncated")),
                               total_rows=read.get("total"), as_of=_text(got.get("as_of")),
                               read_at=read["read_at"], work=work_of(changed))

    def _insight_access(self, reader: Any) -> Any:
        """The reader's access state now (``_access_now``: policy fingerprint, unrestricted,
        people exclusion, document markings); None when it cannot be read or the host has
        none: nothing is then served for a read that cannot finish."""
        now = getattr(self, "_access_now", None)
        if not callable(now):
            return None
        from .backend_pages import own_issued_stamp
        try:
            state, own = now(reader), own_issued_stamp()
        except Exception:  # noqa: BLE001 - undecided: no last-good fallback
            return None
        # with the PLX-issued documents' digest: a tile's rows are not named one by one,
        # so a new PLX-issued document reads it again (the screens' state leaves it out)
        return None if state is None or own is None else (state, own)

    def _insight_read(self, reader: Any, what: str, seconds: float = RUN_SECONDS,
                      ahead: bool = False) -> dict[str, Any]:
        """``_insight_read_as`` with the access state the answer was read under (``access``,
        kept with it): the one confirmed both before and after the read, else None. A last
        good answer is served for a read that cannot finish only while the reader's access
        state is that one."""
        before = self._insight_access(reader)
        out = self._insight_read_as(reader, what, seconds, ahead=ahead)
        after = self._insight_access(reader) if before is not None else None
        return {**out, "access": before if before is not None and before == after else None}

    def _insight_read_as(self, reader: Any, what: str, seconds: float = RUN_SECONDS,
                         ahead: bool = False) -> dict[str, Any]:
        """What ``ref`` names (a statement), read for ``reader`` through ``plx.sql`` as them."""
        return read_now(self, reader, what, seconds, ahead=ahead)

    _insight_keep: Any = None
    _insight_keep_lock = threading.Lock()

    def _insight_keeper(self) -> Any:
        """The kept answers and the reads ahead (``insights_cache.Keeper``), made once; the
        door stamp is read on the saved insights' Postgres pool (none: nothing is kept,
        reads in flight are still shared)."""
        from . import insights_cache as ic
        with self._insight_keep_lock:
            if self._insight_keep is None:
                pool = getattr(getattr(self, "memory", None), "pool", None)
                if pool is None and callable(getattr(self, "pg", None)):
                    pool = self.pg()   # the warm-up process has no memory: the backend's own
                stamp = ic.door_stamp(pool.connection) if pool is not None \
                    else (lambda: None)
                # kept on disk too (``insights_cache``): the kept-pages file, shared with the
                # warm-up process and kept across restarts; the reads ahead take
                # ``AHEAD_SECONDS`` (nobody waits on them), through the same shared layer
                disk = getattr(getattr(self, "page_cache", None), "store", None)
                self._insight_keep = ic.Keeper(
                    ic.Kept(stamp, disk=disk, disk_code=ic.INSIGHT_FORMAT),
                    lambda reader, sql: self._insight_read(reader, sql, ic.AHEAD_SECONDS,
                                                      ahead=True))
                self._insight_keep.start()
            return self._insight_keep

    def _insights_ahead(self, reader: Any, later: bool = False) -> int:
        """The warm-up's read ahead of ``reader``'s Insights tiles (each statement the
        dashboard lists for them and each built-in a screen reads by name, kept on disk for
        the API: ``insights_cache``), waited for; how many were read. Not for a viewing-as
        session (never kept). ``later``: a directory employee with no session (read alike)."""
        from concurrent.futures import wait
        from . import insights_cache as ic
        if ic.reader_key(reader) is None or _viewing_as(reader):
            return 0
        specs: list[Spec] = []
        store = self.insight_store()
        if store is not None:
            specs += store.list(reader.key)
        # read once, not kept warm here: the API keeps warm the tiles a person opens
        futures = self._insight_keeper().ahead(reader, ahead_refs(specs))
        done, _ = wait(futures, timeout=ic.AHEAD_SECONDS + 30)
        return len(done)

    def insight_save(self, reader: Any, body: m.InsightSave) -> m.InsightInfo:
        """Pin a chart (or save a statement): checked as ``plx.sql`` checks it, read once as
        the reader (it must read, and its chart's columns must be among the result's)
        before it is kept."""
        from operating.ontology_tools_sql import ToolError, check
        store = self.insight_store()
        if store is None:
            raise Refused("unavailable")
        store._writable(reader)
        said = ""
        statement = body.sql
        if body.result is not None:
            # by the stored handle: the reader's own kept result, its statement read here,
            # on the server, and never sent back
            from . import ask_queries
            kept = ask_queries.store_for(self)
            row = kept.get(ask_queries.rid_of(body.result) or "") if kept else None
            if row is None or row.get("reader") != getattr(reader, "key", None):
                raise Refused("insight_result_gone")
            statement = row["statement"]
            said = (str(row.get("described") or "") or (body.described or "")).strip()
        try:
            sql = check(statement or "")
        except ToolError as exc:
            raise Refused("insight_invalid_sql", exc.message) from None
        from .charts import NotDrawn, build, columns_of
        chart = _chart_spec(body.chart.model_dump() if body.chart else None)
        got = read_sql(self, reader, sql)
        rows = [r.get("cells", []) for r in got.get("rows") or () if isinstance(r, Mapping)]
        if chart and rows:   # no rows now: only its columns can be checked
            try:
                build(chart, got["columns"], rows, truncated=bool(got.get("truncated")))
            except NotDrawn as why:
                raise Refused("insight_chart", str(why)) from None
        missing = [c for c in columns_of(chart) if c not in got["columns"]] if chart else []
        if missing:
            raise Refused("insight_chart", "it has no column " + ", ".join(missing))
        spec = Spec(id="", title=body.title.strip(), about=said or body.question.strip(), sql=sql,
                    result=body.result or "",
                    chart=chart, question=body.question.strip(), schedule=body.schedule,
                    notify=body.notify, watch=watch_of(body.watch) if body.watch else None)
        return info(store.save(reader, spec))

    def insight_watch(self, reader: Any, body: m.InsightWatchCreate) -> m.InsightInfo:
        """Create a deterministic SQL threshold or percent-move monitor over a catalogue measure,
        backed by ``insights.measure_watch`` and ``insights_runs`` (zero LLM cost)."""
        store = self.insight_store()
        if store is None:
            raise Refused("unavailable")
        store._writable(reader)
        spec = measure_watch(body.measure, body.days, body.move_pct, body.above, body.below)
        saved = store.save(reader, spec)
        got = store.set_schedule(reader, saved.id, body.schedule, "crosses", spec.watch)
        return info(got or saved)

    def insight_schedule(self, reader: Any, iid: str, body: m.InsightSchedule
                         ) -> m.InsightInfo:
        """When one of the reader's saved insights runs by itself (``insights_runs``) and
        when what it finds comes to them on Home."""
        store = self.insight_store()
        if store is None:
            raise Refused("unavailable")
        spec = store.set_schedule(reader, iid, body.schedule, body.notify, body.watch)
        if spec is None:
            raise Refused("not_found")
        return info(spec)

    def insight_news(self, reader: Any) -> m.InsightNewsList:
        """What the reader's scheduled insights found that came to them (none while viewing
        as someone: their saved insights are theirs)."""
        from .insights_runs import news
        store = self.insight_store()
        if store is None or _viewing_as(reader):
            return m.InsightNewsList(items=[])
        return m.InsightNewsList(items=news(store.connect, reader.key))

    def insight_news_seen(self, reader: Any, run_id: str) -> bool:
        from .insights_runs import put_away
        store = self.insight_store()
        if store is None:
            raise Refused("unavailable")
        store._writable(reader)
        return put_away(store.connect, reader.key, run_id)

    _insight_runner: Any = None

    def start_insight_runs(self) -> None:
        """Start the scheduled runs (``insights_runs.Runner``, once): each round runs only
        while the saved insights, an employee read-ahead identity (``identity_for``) and an
        app data folder (the row digests' key) are all here (the store's pool comes up after
        the server starts)."""
        from .insights_runs import Runner
        if self._insight_runner is None:
            self._insight_runner = Runner(self, self._insight_runs_ready, b"")
            self._insight_runner.start()

    def _insight_runs_ready(self) -> Optional[tuple[Callable[[], Any], bytes]]:
        """(connect, row digest key) when scheduled runs can run here now, else None."""
        from .insights_runs import run_key
        store = self.insight_store()
        data_dir = getattr(self, "data_dir", None)
        if store is None or not callable(getattr(self, "identity_for", None)) or not data_dir:
            return None
        return store.connect, run_key(Path(data_dir))

    def insight_delete(self, reader: Any, iid: str) -> bool:
        store = self.insight_store()
        if store is None:
            raise Refused("unavailable")
        return store.delete(reader, iid)

    def insight_save_answer(self, reader: Any, body: m.InsightAnswerSave) -> m.InsightAnswerPage:
        """One-step save of a whole Ask answer as a cohesive saved Insights page owned by
        ``reader.key`` (PLAN-P2-A7)."""
        from .insights_pages import save_answer_page
        return save_answer_page(self, self.insight_store(), reader, body)

    def insight_pages_list(self, reader: Any) -> m.InsightAnswerPageList:
        """List all saved Ask answer pages owned by ``reader.key``."""
        from .insights_pages import list_answer_pages
        return list_answer_pages(self.insight_store(), reader)

    def insight_page_get(self, reader: Any, page_id: str) -> Optional[m.InsightAnswerPage]:
        """Read one saved Ask answer page owned by ``reader.key``."""
        from .insights_pages import get_answer_page
        return get_answer_page(self.insight_store(), reader, page_id)

    def insight_page_delete(self, reader: Any, page_id: str) -> bool:
        """Soft-delete all tiles of one saved Ask answer page owned by ``reader.key``."""
        from .insights_pages import delete_answer_page
        return delete_answer_page(self.insight_store(), reader, page_id)
