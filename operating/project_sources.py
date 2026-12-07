"""Projects read from where they live: Mission Control projects (their buckets' tasks) and
Planner plans (their tasks), through the reader's own page door.

The Workbench keeps no copy of a project. Every row on ``/projects`` that is not a person's
own Workbench item is one MC project or one Planner plan, and every number on it is counted
from that system's tasks:

* progress is done tasks over all tasks that were not cancelled (MC's lifecycle stages,
  ``goal2_mc_approval.MC_STAGES``; Planner's ``percentComplete`` 100 = completed). A project
  with no tasks has no measure (``progress`` None) and says so;
* blockers are open tasks past their due day, and MC tasks with an approval gate still
  pending (counted only: the gates themselves are decided in MC);
* this week is tasks completed in the last 7 days and, where the system records it (Planner
  ``createdDateTime``), tasks opened in the last 7 days. MC's capture has no task creation
  time, so MC's opened count is None (not measured), never 0;
* people are resolved to the staff directory by exact id or address only (a bare MC login
  must match exactly one staff address's local part); anything else stays as MC wrote it,
  and a Planner id with no staff row is counted, never shown.

Reads go through ``scoped_read`` over the reader's person views (``biz_page.records``,
``biz_page.staff``): the door decides what this reader may see, this module decides nothing
about access. A read that fails is returned as a typed ``failed`` part, never as an empty list.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import logging
import re
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

from integrations.plx_hub_guard import DEFAULT_MC_BASE_URL
from operating.goal2_mc_approval import CLOSED_STAGES as MC_CLOSED_STAGES, MC_STAGES
from operating.needs_rank import SERIES_MIN_DATES, series_key

log = logging.getLogger("operating.project_sources")

MC_DONE_STAGES = frozenset(MC_CLOSED_STAGES - {"cancelled"})
MC_CANCELLED = "cancelled"
MC_GATE_PENDING = "pending"
# Graph ``plannerTask.percentComplete``: 0 not started, 50 in progress, 100 completed.
PLANNER_DONE_PERCENT = 100
WEEK_DAYS = 7
READ_SECONDS = 15.0   # the page reads' statement limit (``page_reads.PAGE_SECONDS``)
READ_LOCK_MS = 2000

# MC web app routes (PLX_MC ``src/app/projects/[id]``, ``src/app/tasks/[id]``).
MC_WEB_BASE = DEFAULT_MC_BASE_URL
# Planner's web app (plan board and a task on it); live-unverified (no browser here).
PLANNER_WEB_BASE = "https://planner.cloud.microsoft/webui/plan"

SQL_RECORDS = (
    "SELECT type, handle, label, changed_at, fields FROM records "
    "WHERE type = ANY(%(types)s)"
)
SQL_STAFF = "SELECT name, email, person_id FROM staff"
TYPES = ["MCProject", "MCBucket", "MCTask", "MCApproval", "PlannerTask"]


@dataclass
class SourceRows:
    """The raw rows one reader's door returned (``fields`` as stored)."""
    mc_projects: list[Mapping[str, Any]] = field(default_factory=list)
    mc_buckets: list[Mapping[str, Any]] = field(default_factory=list)
    mc_tasks: list[Mapping[str, Any]] = field(default_factory=list)
    mc_gates: list[Mapping[str, Any]] = field(default_factory=list)
    planner_tasks: list[Mapping[str, Any]] = field(default_factory=list)
    staff: list[Mapping[str, Any]] = field(default_factory=list)


@dataclass
class SourcePart:
    source: str            # "mc" | "planner"
    status: str            # "ok" | "failed" | "off"
    note: str = ""
    projects: int = 0
    tasks: int = 0
    unplaced_tasks: int = 0   # MC tasks whose bucket the capture does not hold (counted, said)

    def as_dict(self) -> dict[str, Any]:
        return {"source": self.source, "status": self.status, "note": self.note,
                "projects": self.projects, "tasks": self.tasks, "unplaced_tasks": self.unplaced_tasks}


# ----------------------------------------------------------------------------- reading

def _door_read(backend: Any, reader: Any, work: Any) -> tuple[Any, Optional[str]]:
    """``work(pg)`` through the reader's page door (falling back to ``plx_sql_reader`` /
    ``biz_sql`` when the DB login lacks ``plx_page_reader``, e.g. ``plx_eval``):
    ``(result, None)`` or ``(None, why)``."""
    doors = getattr(backend, "doors", None)
    if doors is None:
        return None, "no_door"
    held = (
        doors.get(reader)
        or (doors.record_door_now(reader) if callable(getattr(doors, "record_door_now", None)) else None)
        or (doors.decide_now(reader) if callable(getattr(doors, "decide_now", None)) else None)
    )
    if held is None:
        return None, "door_not_decided"
    door, dsn = held[0], held[1]
    from operating.ontology_tools_sql import Busy, Door, ToolError, scoped_read
    from operating.page_reads import pool_for
    import time as _time
    try:
        import psycopg
        role_fallbacks: tuple[type[BaseException], ...] = (
            psycopg.errors.InsufficientPrivilege,
            psycopg.errors.UndefinedTable,
        )
    except Exception:  # noqa: BLE001
        role_fallbacks = ()

    def _run_scoped(person: bool) -> Any:
        door_obj = Door(door.grant) if hasattr(door, "grant") else door
        for delay in (0.15, 0.35, None):
            try:
                with pool_for(dsn).connection() as pg:
                    # ``records`` and ``staff`` read no comms settings; omitting ``extra=comms``
                    # matches ``PageReads.call`` and avoids unneeded comms key setup.
                    # fixed statements over the raw records: the internal role (``raw``)
                    return scoped_read(pg, door_obj, work, READ_SECONDS, person=person,
                                       lock_ms=READ_LOCK_MS, raw=True)
            except Busy:
                if delay is None:
                    raise
                _time.sleep(delay)

    try:
        try:
            return _run_scoped(person=True), None
        except Exception as exc:  # noqa: BLE001
            # ``scoped_read`` translates InsufficientPrivilege -> ToolError("not_readable")
            # and UndefinedTable -> ToolError("unknown_view").
            is_role_err = (
                (isinstance(exc, ToolError) and exc.code in ("not_readable", "unknown_view"))
                or (role_fallbacks and isinstance(exc, role_fallbacks))
                or type(exc).__name__ in ("InsufficientPrivilege", "UndefinedTable")
            )
            if not is_role_err:
                raise
            # Read-only eval role (plx_eval) holds plx_sql_reader, not plx_page_reader:
            # retry through biz_sql (strictly same reader door + ai_ok).
            return _run_scoped(person=False), None
    except Exception as exc:  # noqa: BLE001 - surfaced as a failed part, logged
        log.warning("projects: MC/Planner read failed: %s", type(exc).__name__)
        return None, f"read_failed:{type(exc).__name__}"


def _unwrap_sql_cell(value: Any) -> Any:
    if isinstance(value, Mapping) and "untrusted_text" in value:
        return _unwrap_sql_cell(value["untrusted_text"])
    return value


def _sql_host_query(host: Any, sql: str) -> Optional[tuple[list[str], list[list[Any]]]]:
    """Execute one read-only SQL statement through an Ask/eval ``plx.sql`` host, paginating
    if needed. Returns ``(columns, rows)`` or ``None`` on error."""
    call = getattr(host, "call", None)
    if not callable(call):
        return None
    try:
        res = call("plx.sql", {"sql": sql})
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(res, Mapping) or res.get("error"):
        return None
    cols = [str(c) for c in (res.get("columns") or ())]
    rows: list[list[Any]] = []
    rid = res.get("result")
    while True:
        batch = res.get("rows") or []
        for r in batch:
            if isinstance(r, Mapping) and isinstance(r.get("cells"), list):
                rows.append([_unwrap_sql_cell(c) for c in r["cells"]])
        if not res.get("truncated") or not isinstance(rid, str) or not batch:
            break
        try:
            res = call("plx.sql", {"page": rid, "offset": len(rows)})
        except Exception:  # noqa: BLE001
            break
        if not isinstance(res, Mapping) or res.get("error"):
            break
    return cols, rows


def _sql_host_read_rows(backend: Any, reader: Any) -> tuple[Optional[SourceRows], Optional[str]]:
    """Fallback for Ask/eval backends without a page-door daemon: reads the exact same
    ``records`` and ``staff`` views through the reader's own ``plx.sql`` host (``biz_sql``)."""
    asker = getattr(backend, "agent_ask", None)
    session = getattr(reader, "session", None)
    host_for = getattr(asker, "host_for", None) or getattr(asker, "_host_for", None)
    if asker is None or session is None or not callable(host_for):
        return None, "no_sql_host"
    host = None
    try:
        host = host_for(session)
        types_sql = ", ".join(f"'{t}'" for t in TYPES)
        rec_got = _sql_host_query(
            host,
            f"SELECT type, handle, label, changed_at, fields FROM records WHERE type IN ({types_sql})",
        )
        if rec_got is None:
            return None, "sql_host_records_failed"
        staff_got = _sql_host_query(host, SQL_STAFF)
        out = SourceRows()
        by_type = {"MCProject": out.mc_projects, "MCBucket": out.mc_buckets, "MCTask": out.mc_tasks,
                   "MCApproval": out.mc_gates, "PlannerTask": out.planner_tasks}
        for row in rec_got[1]:
            if len(row) < 5:
                continue
            typ, handle, label, changed_at, raw_fields = row[:5]
            if isinstance(raw_fields, str):
                try:
                    raw_fields = json.loads(raw_fields)
                except ValueError:
                    raw_fields = {}
            bucket = by_type.get(str(typ or ""))
            if bucket is not None:
                bucket.append({"handle": handle, "label": label, "changed_at": changed_at,
                               "fields": raw_fields if isinstance(raw_fields, Mapping) else {}})
        if staff_got is not None:
            out.staff = [{"name": r[0], "email": r[1], "person_id": r[2]}
                         for r in staff_got[1] if len(r) >= 3]
        return out, None
    except Exception as exc:  # noqa: BLE001
        log.warning("projects: sql host fallback read failed: %s", type(exc).__name__)
        return None, f"sql_host_failed:{type(exc).__name__}"
    finally:
        close = getattr(host, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def _sql_host_read_staff(backend: Any, reader: Any) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
    asker = getattr(backend, "agent_ask", None)
    session = getattr(reader, "session", None)
    host_for = getattr(asker, "host_for", None) or getattr(asker, "_host_for", None)
    if asker is None or session is None or not callable(host_for):
        return None, "no_sql_host"
    host = None
    try:
        host = host_for(session)
        got = _sql_host_query(host, SQL_STAFF)
        if got is None:
            return None, "sql_host_staff_failed"
        return [{"name": r[0], "email": r[1], "person_id": r[2]} for r in got[1] if len(r) >= 3], None
    except Exception as exc:  # noqa: BLE001
        return None, f"sql_host_failed:{type(exc).__name__}"
    finally:
        close = getattr(host, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def read_rows(backend: Any, reader: Any) -> tuple[Optional[SourceRows], Optional[str]]:
    """The reader's MC and Planner rows through their page door, or ``(None, why)``."""
    def _work(pg: Any) -> SourceRows:
        out = SourceRows()
        by_type = {"MCProject": out.mc_projects, "MCBucket": out.mc_buckets, "MCTask": out.mc_tasks,
                   "MCApproval": out.mc_gates, "PlannerTask": out.planner_tasks}
        for typ, handle, label, changed_at, fields in pg.execute(SQL_RECORDS, {"types": TYPES}).fetchall():
            by_type[typ].append({"handle": handle, "label": label, "changed_at": changed_at,
                                 "fields": fields if isinstance(fields, Mapping) else {}})
        out.staff = [{"name": n, "email": e, "person_id": p} for n, e, p in pg.execute(SQL_STAFF).fetchall()]
        return out

    got, why = _door_read(backend, reader, _work)
    if got is not None:
        return got, None
    if why in ("no_door", "door_not_decided") and getattr(backend, "agent_ask", None) is not None:
        fb, fb_why = _sql_host_read_rows(backend, reader)
        if fb is not None:
            return fb, None
        return None, fb_why or why
    return None, why


def read_staff(backend: Any, reader: Any) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
    """The staff directory alone (the "pass it to" picker needs no task rows)."""
    def _work(pg: Any) -> list[dict[str, Any]]:
        return [{"name": n, "email": e, "person_id": p} for n, e, p in pg.execute(SQL_STAFF).fetchall()]

    got, why = _door_read(backend, reader, _work)
    if got is not None:
        return got, None
    if why in ("no_door", "door_not_decided") and getattr(backend, "agent_ask", None) is not None:
        fb, fb_why = _sql_host_read_staff(backend, reader)
        if fb is not None:
            return fb, None
        return None, fb_why or why
    return None, why


# ----------------------------------------------------------------------------- people

class People:
    """Staff directory lookups by exact id or exact address. A bare login (MC writes ``vince``
    beside ``vince@petrasoap.com``) is read as an address only in ``login_domain``: the one
    domain every full address in that system's own rows uses (None when they use several or
    none, and then the login stays as written). Never by a similar name."""

    def __init__(self, staff: Iterable[Mapping[str, Any]], login_domain: Optional[str] = None) -> None:
        self.by_id: dict[str, tuple[str, str]] = {}
        self.by_email: dict[str, tuple[str, str]] = {}
        self.login_domain = login_domain
        for row in staff:
            name = str(row.get("name") or "").strip()
            email = str(row.get("email") or "").strip().lower()
            pid = str(row.get("person_id") or "").strip().lower()
            if not name:
                continue
            who = (name, email)
            if pid:
                self.by_id[pid] = who
            if email:
                self.by_email[email] = who

    def resolve(self, raw: Any) -> tuple[Optional[str], Optional[str]]:
        """``(display name, email)`` for a raw MC person value; ``(None, None)`` when empty;
        ``(raw, None)`` when it matches no staff row (shown as MC wrote it)."""
        text = str(raw or "").strip()
        if not text:
            return None, None
        low = text.lower()
        if "@" not in low and self.login_domain:
            low = f"{low}@{self.login_domain}"
        hit = self.by_id.get(low) or self.by_email.get(low)
        if hit:
            return hit
        return text, (low if "@" in low else None)

    def resolve_id(self, raw: Any) -> Optional[tuple[str, str]]:
        """A directory id (Planner assignee) to ``(name, email)``, or None when not in the directory."""
        return self.by_id.get(str(raw or "").strip().lower())


def login_domain(values: Iterable[Any]) -> Optional[str]:
    """The single domain of the full addresses among ``values``, or None (several, or none)."""
    domains = {str(v).strip().lower().rsplit("@", 1)[1] for v in values
               if isinstance(v, str) and "@" in v and str(v).strip().lower().rsplit("@", 1)[1]}
    return next(iter(domains)) if len(domains) == 1 else None


# ----------------------------------------------------------------------------- helpers

def _f(row: Mapping[str, Any], key: str) -> Any:
    fields = row.get("fields") or {}
    return fields.get(key) if isinstance(fields, Mapping) else None


def _moment(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    try:
        got = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            got = datetime.combine(date.fromisoformat(text[:10]), datetime.min.time())  # guard-ok: an ISO date's day part
        except ValueError:
            return None
    return got if got.tzinfo else got.replace(tzinfo=timezone.utc)


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if value else None


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            got = json.loads(value)
        except ValueError:
            return []
        return got if isinstance(got, list) else []
    return []


def mc_url(kind: str, ident: str) -> Optional[str]:
    ident = str(ident or "").strip()
    return f"{MC_WEB_BASE}/{kind}/{quote(ident, safe='')}" if ident else None


def planner_url(plan_id: str, task_id: str = "") -> Optional[str]:
    plan_id = str(plan_id or "").strip()
    if not plan_id:
        return None
    base = f"{PLANNER_WEB_BASE}/{quote(plan_id, safe='')}/view/board"
    return f"{base}/task/{quote(task_id, safe='')}" if task_id else base


def _days_between(earlier: Optional[datetime], now: datetime) -> Optional[int]:
    return max(0, (now - earlier).days) if earlier else None


# ----------------------------------------------------------------------------- tasks

def _mc_task(row: Mapping[str, Any], people: People, gates: Mapping[str, int], now: datetime) -> dict[str, Any]:
    stage = str(_f(row, "stage") or "").strip().lower()
    known = stage in MC_STAGES
    done = stage in MC_DONE_STAGES
    cancelled = stage == MC_CANCELLED
    due = _moment(_f(row, "due_date"))
    completed = _moment(_f(row, "completed_at"))
    task_id = str(_f(row, "task_id") or "")
    who_raw = _f(row, "assignee") or _f(row, "accountable_owner")
    name, email = people.resolve(who_raw)
    is_open = known and not done and not cancelled
    return {
        "id": task_id or str(row.get("handle") or ""),
        "title": str(_f(row, "title") or row.get("label") or task_id or "Task"),
        "state": stage if known else "unknown",
        "state_known": known,
        "open": is_open,
        "done": done,
        "cancelled": cancelled,
        "assignee": name,
        "assignee_email": email,
        "due": due,
        "overdue": bool(is_open and due and due < now),
        "completed_at": completed,
        "created_at": None,   # MC's capture holds no creation time
        "gates_pending": int(gates.get(task_id, 0)),
        "open_url": mc_url("tasks", task_id),
        "handle": str(row.get("handle") or ""),
    }


def _planner_task(row: Mapping[str, Any], people: People, now: datetime) -> tuple[dict[str, Any], int]:
    pct_raw = _f(row, "percent_complete")
    try:
        pct = int(pct_raw)
    except (TypeError, ValueError):
        pct = None
    done = pct == PLANNER_DONE_PERCENT
    due = _moment(_f(row, "due_at"))
    names: list[str] = []
    emails: list[str] = []
    unknown_people = 0
    for pid in _json_list(_f(row, "assignees")):
        hit = people.resolve_id(pid)
        if hit:
            names.append(hit[0])
            if hit[1]:
                emails.append(hit[1])
        else:
            unknown_people += 1
    task_id = str(_f(row, "id") or "")
    plan_id = str(_f(row, "plan_id") or "")
    return ({
        "id": task_id or str(row.get("handle") or ""),
        "title": str(_f(row, "title") or row.get("label") or "Task"),
        "state": "done" if done else ("in_progress" if pct and pct > 0 else ("not_started" if pct == 0 else "unknown")),
        "state_known": pct is not None,
        "open": not done,
        "done": done,
        "cancelled": False,
        "assignee": ", ".join(names) or None,
        "assignee_email": emails[0] if emails else None,
        "assignee_emails": emails,
        "due": due,
        "overdue": bool(not done and due and due < now),
        "completed_at": _moment(_f(row, "completed_at")),
        "created_at": _moment(_f(row, "created_at")),
        "gates_pending": 0,
        "bucket": str(_f(row, "bucket_name") or ""),
        "open_url": planner_url(plan_id, task_id),
        "handle": str(row.get("handle") or ""),
    }, unknown_people)


def task_view(task: Mapping[str, Any]) -> dict[str, Any]:
    """A task as the API serves it (dates ISO, internal keys out)."""
    return {
        "id": task["id"], "title": task["title"], "state": task["state"], "open": task["open"],
        "assignee": task.get("assignee"), "due": task["due"].date().isoformat() if task.get("due") else None,
        "overdue": task["overdue"], "completed_at": _iso(task.get("completed_at")),
        "gates_pending": task.get("gates_pending", 0), "bucket": task.get("bucket") or None,
        "open_url": task.get("open_url"),
    }


# ----------------------------------------------------------------------------- recurring

# Days between two occurrences -> how it is said. The cadence is read from the dates, never
# typed in: the median gap between the series' distinct dates, to the nearest of these.
CADENCES = ((1.5, "daily"), (10, "weekly"), (21, "every two weeks"), (45, "monthly"),
            (120, "quarterly"), (270, "twice a year"), (10 ** 9, "yearly"))


def _day(t: Mapping[str, Any]) -> Optional[date]:
    moment = t.get("due") or t.get("created_at")
    return moment.date() if moment else None


# A repeat needs a rhythm: the title comes back on different dates (``SERIES_MIN_DATES``) and
# most gaps sit near the median gap. A title seen on only a few dates must also fall on a
# calendar period (a week, a month, a quarter, a year) in a plan that keeps a schedule
# (``SCHEDULE_PLAN_SERIES`` series seen on many dates): that is a schedule, while a product or
# customer name reordered now and then repeats too, with no period, and stays an ordinary task.
RHYTHM_MANY_DATES = 4
RHYTHM_SHARE = 0.8
RHYTHM_SPREAD = 0.35
CALENDAR_PERIODS = (1, 7, 14, 30, 91, 182, 365)
PERIOD_SLACK_DAYS, PERIOD_SLACK_SHARE = 3, 0.04
SCHEDULE_PLAN_SERIES = 3


def _gaps(days: Iterable[date]) -> list[int]:
    ordered = sorted(set(days))
    return sorted((b - a).days for a, b in zip(ordered, ordered[1:]))


def _median(gaps: Sequence[int]) -> float:
    n = len(gaps)
    return gaps[n // 2] if n % 2 else (gaps[n // 2 - 1] + gaps[n // 2]) / 2


def _has_rhythm(days: Iterable[date], *, few_ok: bool = False) -> bool:
    """``few_ok``: the plan keeps a schedule (``SCHEDULE_PLAN_SERIES`` well-evidenced series), so a
    series seen on few dates may count when it falls on a calendar period."""
    gaps = _gaps(days)
    if len(gaps) + 1 < SERIES_MIN_DATES:
        return False
    median = _median(gaps)
    near = sum(1 for g in gaps if abs(g - median) <= RHYTHM_SPREAD * max(median, 1))
    if near / len(gaps) < RHYTHM_SHARE:
        return False
    return len(gaps) + 1 >= RHYTHM_MANY_DATES or few_ok and any(
        abs(median - period) <= max(PERIOD_SLACK_DAYS, PERIOD_SLACK_SHARE * period) for period in CALENDAR_PERIODS)


def _cadence(days: Sequence[date]) -> str:
    gaps = _gaps(days)
    if not gaps:
        return ""
    median = _median(gaps)
    return next(word for limit, word in CADENCES if median <= limit)


def mark_recurring(tasks: Sequence[dict[str, Any]]) -> None:
    """Flag the tasks of a project that repeat: the same title (``series_key``, numbers and
    dates out) on different dates (``SERIES_MIN_DATES``, as the Needs-you ranking learns them)
    that keep a rhythm (``_has_rhythm``). A flagged task carries ``series`` (its key) and
    is left out of ``_measure``, the per-person load and the open list; it is kept, and shown
    as one line per series (``series_lines``)."""
    dates: dict[str, set[date]] = {}
    for t in tasks:
        key, day = series_key(t["title"]), _day(t)
        if key and day:
            dates.setdefault(key, set()).add(day)
    firm = {k for k, v in dates.items() if _has_rhythm(v)}
    few_ok = len(firm) >= SCHEDULE_PLAN_SERIES
    for t in tasks:
        key = series_key(t["title"])
        t["series"] = key if _day(t) and (key in firm or _has_rhythm(dates.get(key, ()), few_ok=few_ok)) else None


_DATE_IN_TITLE = re.compile(r"\s*[-\u2013:(]*\s*\b\d{1,4}([-/.]\d{1,4}){1,2}\b\)?")


def _series_title(title: str) -> str:
    """The title without the occurrence's own date (``Conductivity calibration - 07-20-2026``)."""
    return _DATE_IN_TITLE.sub("", title).strip(" -\u2013:") or title


def series_lines(tasks: Sequence[Mapping[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """One line per recurring series of these tasks: its cadence, when an occurrence was last
    marked done, the next due one, and how many occurrences nobody closed that are past due."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for t in tasks:
        if t.get("series"):
            groups.setdefault(t["series"], []).append(t)
    lines = []
    for members in groups.values():
        latest = max(members, key=lambda t: _day(t) or date.min)
        done = [t["completed_at"] for t in members if t["done"] and t.get("completed_at")]
        future = [t["due"] for t in members if t["open"] and t.get("due") and t["due"] >= now]
        names: list[str] = []
        for t in members:
            for n in str(t.get("assignee") or "").split(", "):
                if n and n not in names:
                    names.append(n)
        lines.append({
            "title": _series_title(latest["title"]),
            "cadence": _cadence([d for d in map(_day, members) if d]),
            "occurrences": len({d for d in map(_day, members) if d}),
            "last_done": _iso(max(done)) if done else None,
            "next_due": _iso(min(future)) if future else None,
            "behind": sum(1 for t in members if t["overdue"]),
            "people": names,
            "open_url": latest.get("open_url"),
        })
    return sorted(lines, key=lambda l: (-l["behind"], l["title"].casefold()))


# ----------------------------------------------------------------------------- projects

def _measure(tasks: Sequence[Mapping[str, Any]], now: datetime, *, opened_known: bool) -> dict[str, Any]:
    week_ago = now - timedelta(days=WEEK_DAYS)
    series_count = len({t["series"] for t in tasks if t.get("series")})
    tasks = [t for t in tasks if not t.get("series")]   # a recurring schedule is not counted as late work
    counted = [t for t in tasks if t["state_known"] and not t["cancelled"]]
    done = sum(1 for t in counted if t["done"])
    open_tasks = [t for t in tasks if t["open"]]
    overdue = [t for t in open_tasks if t["overdue"]]
    gated = [t for t in open_tasks if t["gates_pending"]]
    moments = [m for t in tasks for m in (t.get("completed_at"), t.get("created_at")) if m]
    oldest_overdue = min((t["due"] for t in overdue), default=None)
    return {
        "total": len(counted),
        "done": done,
        "open": len(open_tasks),
        "cancelled": sum(1 for t in tasks if t["cancelled"]),
        "unknown_state": sum(1 for t in tasks if not t["state_known"]),
        "progress_pct": round(100 * done / len(counted)) if counted else None,
        "overdue": len(overdue),
        "oldest_overdue_days": _days_between(oldest_overdue, now),
        "gates_pending": sum(t["gates_pending"] for t in gated),
        "gated_tasks": len(gated),
        "closed_7d": sum(1 for t in tasks if t["done"] and t.get("completed_at") and t["completed_at"] >= week_ago),
        "opened_7d": (sum(1 for t in tasks if t.get("created_at") and t["created_at"] >= week_ago)
                      if opened_known else None),
        "last_activity": max(moments) if moments else None,
        "recurring_series": series_count,
    }


def _blockers(measure: Mapping[str, Any], source_label: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if measure["overdue"]:
        n = measure["overdue"]
        out.append({"kind": "overdue", "count": n, "oldest_days": measure["oldest_overdue_days"],
                    "label": f"{n} open task{'s' if n != 1 else ''} past due"})
    if measure["gated_tasks"]:
        n = measure["gated_tasks"]
        out.append({"kind": "gate", "count": n, "oldest_days": None,
                    "label": f"{n} task{'s' if n != 1 else ''} waiting on an approval in {source_label}"})
    return out


def _stage(measure: Mapping[str, Any], closed: bool, blockers: Sequence[Any]) -> str:
    if closed or (measure["total"] and not measure["open"]):
        return "done"
    if blockers:
        return "blocked"
    return "active"


def _item(*, item_id: str, title: str, source: str, owner: Optional[str], owner_email: Optional[str],
          tasks: Sequence[Mapping[str, Any]], measure: Mapping[str, Any], blockers: list[dict[str, Any]],
          closed: bool, open_url: Optional[str], open_label: str, notes: str, health: Optional[str],
          extra_note: str = "") -> dict[str, Any]:
    people: list[str] = []
    emails: set[str] = set()
    for t in tasks:
        if t["open"] and t.get("assignee") and not t.get("series"):
            for n in str(t["assignee"]).split(", "):
                if n and n not in people:
                    people.append(n)
        for e in t.get("assignee_emails") or ([t["assignee_email"]] if t.get("assignee_email") else []):
            if t["open"]:
                emails.add(e)
    if owner_email:
        emails.add(owner_email)
    stage = _stage(measure, closed, blockers)
    if measure.get("recurring_series") and not extra_note:
        n = measure["recurring_series"]
        extra_note = (f"{n} recurring schedule{'s' if n != 1 else ''} not counted here: they repeat, "
                      "and Planner is not where they get closed." if measure["total"] else
                      f"Only recurring schedules ({n}) in this plan: no progress to count.")
    return {
        "id": item_id,
        "title": title,
        "source": source,
        "scope": "company",
        "stage": stage,
        "owner": owner or "",
        "collaborators": people,
        "ball_in_court": owner or "",
        "waiting_on": "; ".join(b["label"] for b in blockers),
        "progress_pct": measure["progress_pct"],
        "measure": {k: v for k, v in measure.items() if k != "last_activity"},
        "blockers": blockers,
        "last_activity": _iso(measure["last_activity"]),
        "open_url": open_url,
        "open_label": open_label,
        "health": health,
        "notes": notes,
        "measure_note": extra_note,
        "_people_emails": sorted(emails),
    }


def _unplaced_note(unplaced: int, finished: int) -> str:
    """Tasks whose bucket Mission Control does not list: in no project's count, said in plain words."""
    if not unplaced:
        return ""
    one = unplaced == 1
    done = ("; it is finished work" if one else "; all of them are finished work") if finished == unplaced else (
        f"; {finished} of them are finished work" if finished else "")
    return (f"{unplaced} Mission Control task{' belongs' if one else 's belong'} to a bucket Mission Control "
            f"does not list{done}, so {'it is' if one else 'they are'} in no project's count.")


def build_items(rows: SourceRows, *, now: Optional[datetime] = None
                ) -> tuple[list[dict[str, Any]], list[SourcePart], dict[str, list[dict[str, Any]]]]:
    """Every MC project and Planner plan the reader's rows hold, as project items, with the
    parts (one per source: counts and what was not placed) and each project's tasks."""
    now = now or datetime.now(timezone.utc)
    mc_domain = login_domain(
        [_f(r, k) for r in rows.mc_tasks for k in ("reporter", "assignee", "accountable_owner")]
        + [_f(r, "owner") for r in rows.mc_projects])
    people = People(rows.staff, login_domain=mc_domain)
    items: list[dict[str, Any]] = []
    tasks_by: dict[str, list[dict[str, Any]]] = {}

    # Mission Control: project <- bucket <- task
    gates: dict[str, int] = {}
    for g in rows.mc_gates:
        if str(_f(g, "status") or "").strip().lower() == MC_GATE_PENDING:
            tid = str(_f(g, "task_id") or "")
            if tid:
                gates[tid] = gates.get(tid, 0) + 1
    bucket_project = {str(_f(b, "bucket_id") or ""): str(_f(b, "project") or "") for b in rows.mc_buckets}
    mc_tasks: dict[str, list[dict[str, Any]]] = {}
    unplaced = unplaced_finished = 0
    for row in rows.mc_tasks:
        pid = bucket_project.get(str(_f(row, "bucket") or ""))
        if not pid:
            unplaced += 1
            unplaced_finished += int(str(_f(row, "stage") or "").strip().lower() in MC_CLOSED_STAGES)
            continue
        mc_tasks.setdefault(pid, []).append(_mc_task(row, people, gates, now))
    mc_count = 0
    for proj in rows.mc_projects:
        pid = str(_f(proj, "project_id") or "")
        if not pid or _f(proj, "retired_in_mc"):
            continue
        tasks = mc_tasks.get(pid, [])
        mark_recurring(tasks)
        measure = _measure(tasks, now, opened_known=False)
        owner, owner_email = people.resolve(_f(proj, "owner"))
        item_id = f"mc:{pid}"
        status = str(_f(proj, "status") or "").strip().lower()
        health = str(_f(proj, "health") or "").strip().lower() or None
        items.append(_item(
            item_id=item_id, title=str(_f(proj, "name") or proj.get("label") or pid), source="mc",
            owner=owner, owner_email=owner_email, tasks=tasks, measure=measure,
            blockers=_blockers(measure, "Mission Control"), closed=status == "closed",
            open_url=mc_url("projects", pid), open_label="Open in Mission Control",
            notes=str(_f(proj, "description") or ""), health=health,
            extra_note="" if tasks else "No tasks in Mission Control yet: no measure."))
        tasks_by[item_id] = tasks
        mc_count += 1
    mc_part = SourcePart("mc", "ok", projects=mc_count, tasks=len(rows.mc_tasks), unplaced_tasks=unplaced,
                         note=_unplaced_note(unplaced, unplaced_finished))

    # Planner: plan <- task
    plans: dict[str, list[dict[str, Any]]] = {}
    plan_titles: dict[str, str] = {}
    unknown_people = 0
    for row in rows.planner_tasks:
        plan_id = str(_f(row, "plan_id") or "")
        if not plan_id:
            continue
        task, unknown = _planner_task(row, people, now)
        unknown_people += unknown
        plans.setdefault(plan_id, []).append(task)
        plan_titles.setdefault(plan_id, str(_f(row, "plan_title") or "").strip())
    for plan_id, tasks in plans.items():
        mark_recurring(tasks)
        measure = _measure(tasks, now, opened_known=True)
        item_id = f"planner:{plan_id}"
        items.append(_item(
            item_id=item_id, title=plan_titles.get(plan_id) or "Planner plan", source="planner",
            owner=None, owner_email=None, tasks=tasks, measure=measure,
            blockers=_blockers(measure, "Planner"), closed=False,
            open_url=planner_url(plan_id), open_label="Open in Planner", notes="", health=None))
        tasks_by[item_id] = tasks
    planner_part = SourcePart("planner", "ok", projects=len(plans), tasks=len(rows.planner_tasks),
                              note="")
    return items, [mc_part, planner_part], tasks_by


def tasks_for(tasks: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """A project's tasks split for its drawer: open (overdue first, then by due day), and done
    in the last week. Every open task is listed (no cut)."""
    far = datetime.max.replace(tzinfo=timezone.utc)
    open_tasks = sorted((t for t in tasks if t["open"] and not t.get("series")),
                        key=lambda t: (not t["overdue"], not t["gates_pending"], t.get("due") or far, t["title"]))
    week_ago = datetime.now(timezone.utc) - timedelta(days=WEEK_DAYS)
    recent = sorted((t for t in tasks if t["done"] and not t.get("series") and t.get("completed_at")
                     and t["completed_at"] >= week_ago),
                    key=lambda t: t["completed_at"], reverse=True)
    return {"open": [task_view(t) for t in open_tasks], "done_7d": [task_view(t) for t in recent],
            "recurring": series_lines(tasks, datetime.now(timezone.utc))}


def reader_email(reader: Any) -> str:
    """The reader's own address: the session's email, else its one address identity, else ""."""
    session = getattr(reader, "session", None)
    direct = str(getattr(reader, "email", "") or getattr(session, "email", "") or "").strip().lower()
    if direct:
        return direct
    addresses = [i for i in getattr(session, "identities", ()) or () if "@" in str(i)]
    return str(addresses[0]).strip().lower() if len(addresses) == 1 else ""
