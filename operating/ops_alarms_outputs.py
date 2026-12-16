"""Output freshness (12-15): a unit can succeed every run while producing nothing. Each row of
``deploy/ops/expected-outputs.json`` names one producer's output and how stale it may get;
``output_late:<producer>`` (high unless the row says otherwise) opens when it is staler.

A row is ``{producer, kind, target, why, late_h}`` plus what its kind needs:

* ``kind`` ``pg`` (``target`` ``schema.table``; ``database`` ``plx``, the pass's DSN, or
  ``jobq``, ``operating.jobq.queue.dsn``), ``sqlite`` (``target`` ``<path>:<table>``, the path
  under the state dir or absolute, opened read-only), ``file`` (``target`` a path: its
  modification time) or ``json_field`` (``target`` a JSON file).
* pg and sqlite, one of three readings:
  - ``time_col`` (the default reading): the newest ``time_col`` of the rows matching
    ``where`` is within ``late_h``; with ``min_rows`` at least that many rows in the window;
    with ``group_by`` the newest per group, every group judged (the line names each late
    group; a group whose rows all fail ``where`` is late, "never"); ``group_where`` (with
    ``group_by``) names the rows that form groups at all, so a group made only of rows outside
    it is not judged (source_checked: a binding whose capture states nothing); with ``upstream`` (``{target, time_col, where, min_rows}``, the same database)
    late only while the upstream wrote ``min_rows`` rows in the window (the producer had
    work and wrote nothing), said as quiet otherwise.
  - ``exists: true``: bad while any row matches ``where``; late once bad for ``late_h``,
    from the rows' own ``since_col`` when given, else from the first pass that saw it bad
    (held in the alarm state under ``outputs``).
  - ``value`` (a SQL scalar over the one row ``where`` selects) with ``pending`` (a SQL
    boolean, default true): late when ``value`` has not changed for ``late_h`` while
    ``pending`` holds (a cursor that stopped behind its feed).
* ``file``: the target's modification time within ``late_h``.
* ``json_field``: ``time_field`` (dotted; ISO text or epoch seconds) within ``late_h``,
  and/or ``expect`` (``{dotted field: value}``): a mismatch lasting ``late_h`` (from
  ``since_field`` when given, else held) is late; ``missing_ok`` when the file is written
  only on an event (absent: nothing happened); ``say_field`` (dotted) a sentence the producer
  writes (an ETA, what is left) added to the line while ``expect`` is not met.

``held`` (``{why, until}``) quiets one row until ``until`` (a date or ISO time), said in its
line; past ``until`` it judges again (pauses expire). ``{"watch": false, "why": ...}`` with
``kind`` and ``target`` records a store that is deliberately not watched here; the ratchet
test (``tests/test_ops_alarms_outputs.py``) requires a row of either sort for every
migration-created table and every state store the backup lists.

Reads only: Postgres through one autocommit, read-only session per database with
``STATEMENT_TIMEOUT_MS`` per statement, SQLite opened ``mode=ro``. A row that cannot be read
is ``unknown`` with the reason (``ops_alarms`` turns a long unknown into a breach); rows past
the group's ``BUDGET_S`` are unknown and say so, never skipped quietly. A table that does not
load is one ``output_table`` breach naming the bad row.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from .ops_health import Check, _check

TABLE_ENV = "PLX_OPS_OUTPUTS"
TABLE_PATH = Path(__file__).resolve().parents[1] / "deploy" / "ops" / "expected-outputs.json"
TABLE_SCHEMA = "plx-expected-outputs/v1"
NAME = "output_late:"
TABLE_CHECK = "output_table"
HELD_KEY = "outputs"
KINDS = ("pg", "sqlite", "file", "json_field")
DATABASES = ("plx", "jobq")
LEVELS = ("warning", "high", "critical")
STATEMENT_TIMEOUT_MS = 10_000
BUDGET_S = 90.0
LABELS = ((NAME, "Output late"), (TABLE_CHECK, "Expected-output table"))

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_PG_TARGET = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")
_PRODUCER = re.compile(r"^[a-z0-9_]{1,64}$")
_COMMON = {"producer", "kind", "target", "why", "late_h", "level", "held", "watch"}
_FIELDS = {
    "pg": _COMMON | {"database", "time_col", "where", "min_rows", "group_by", "group_where",
                     "upstream", "exists", "since_col", "value", "pending"},
    "sqlite": _COMMON | {"time_col", "where", "min_rows", "group_by", "group_where",
                         "upstream", "exists", "since_col", "value", "pending"},
    "file": set(_COMMON),
    "json_field": _COMMON | {"time_field", "expect", "since_field", "missing_ok", "say_field"},
}
_UPSTREAM = {"target", "time_col", "where", "min_rows"}


# ---- the table -------------------------------------------------------------------------

def _positive(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and value > 0


def _until(text: Any) -> Optional[datetime]:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        if len(text.strip()) == 10:
            return datetime.combine(date.fromisoformat(text.strip()), datetime.max.time(),
                                    timezone.utc)
        moment = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _check_row(row: Any, at: str) -> None:
    if not isinstance(row, dict):
        raise ValueError(f"{at}: not an object")
    kind = row.get("kind")
    if kind not in KINDS:
        raise ValueError(f"{at}: kind must be one of {', '.join(KINDS)}")
    unknown = set(row) - _FIELDS[kind]
    if unknown:   # fails closed: a misspelt field never quietly changes what is judged
        raise ValueError(f"{at}: unknown fields {', '.join(sorted(unknown))}")
    target = row.get("target")
    if not isinstance(target, str) or not target.strip():
        raise ValueError(f"{at}: no target")
    if kind == "pg" and not _PG_TARGET.match(target):
        raise ValueError(f"{at}: a pg target is schema.table")
    if kind == "sqlite" and (":" not in target or not _IDENT.match(target.rsplit(":", 1)[1])):
        raise ValueError(f"{at}: a sqlite target is <path>:<table>")
    if not str(row.get("why") or "").strip():
        raise ValueError(f"{at}: no why")
    if row.get("watch") is False:
        return
    if "watch" in row and row["watch"] is not True:
        raise ValueError(f"{at}: watch is true or false")
    if not isinstance(row.get("producer"), str) or not _PRODUCER.match(row["producer"]):
        raise ValueError(f"{at}: producer must be [a-z0-9_]")
    if not _positive(row.get("late_h")):
        raise ValueError(f"{at}: late_h must be > 0 h")
    if row.get("level", "high") not in LEVELS:
        raise ValueError(f"{at}: level must be one of {', '.join(LEVELS)}")
    if "held" in row:
        held = row["held"]
        if (not isinstance(held, dict) or set(held) != {"why", "until"}
                or not str(held.get("why") or "").strip() or _until(held.get("until")) is None):
            raise ValueError(f"{at}: held needs a why and an until date")
    if row.get("database", "plx") not in DATABASES:
        raise ValueError(f"{at}: database must be one of {', '.join(DATABASES)}")
    if kind in ("pg", "sqlite"):
        modes = [m for m in ("time_col", "exists", "value") if m in row]
        if len(modes) != 1:
            raise ValueError(f"{at}: exactly one of time_col, exists, value")
        for col in ("time_col", "group_by", "since_col"):
            if col in row and not (isinstance(row[col], str) and _IDENT.match(row[col])):
                raise ValueError(f"{at}: {col} must be a column name")
        if "exists" in row and row["exists"] is not True:
            raise ValueError(f"{at}: exists is true")
        if modes[0] != "time_col" and set(row) & {"min_rows", "group_by", "upstream"}:
            raise ValueError(f"{at}: min_rows, group_by and upstream go with time_col")
        if modes[0] != "exists" and "since_col" in row:
            raise ValueError(f"{at}: since_col goes with exists")
        if modes[0] != "value" and "pending" in row:
            raise ValueError(f"{at}: pending goes with value")
        if "min_rows" in row and (not isinstance(row["min_rows"], int)
                                  or isinstance(row["min_rows"], bool) or row["min_rows"] < 1):
            raise ValueError(f"{at}: min_rows must be a whole number >= 1")
        if "group_by" in row and "min_rows" in row:
            raise ValueError(f"{at}: group_by judges each group's newest; no min_rows")
        if "group_where" in row and "group_by" not in row:
            raise ValueError(f"{at}: group_where goes with group_by")
        up = row.get("upstream")
        if up is not None:
            if (not isinstance(up, dict) or set(up) - _UPSTREAM
                    or not isinstance(up.get("time_col"), str) or not _IDENT.match(up["time_col"])
                    or not isinstance(up.get("target"), str)):
                raise ValueError(f"{at}: upstream is {{target, time_col, where, min_rows}}")
            if kind == "pg" and not _PG_TARGET.match(up["target"]):
                raise ValueError(f"{at}: upstream target is schema.table")
            if kind == "sqlite" and not _IDENT.match(up["target"]):
                raise ValueError(f"{at}: a sqlite upstream target is a table of the same file")
        for sql in ("where", "group_where", "value", "pending"):
            if sql in row and (not isinstance(row[sql], str) or ";" in row[sql]):
                raise ValueError(f"{at}: {sql} must be one SQL expression")
    if kind == "json_field":
        if "time_field" not in row and "expect" not in row:
            raise ValueError(f"{at}: json_field needs time_field or expect")
        if "expect" in row and (not isinstance(row["expect"], dict) or not row["expect"]):
            raise ValueError(f"{at}: expect is {{field: value}}")
        if "say_field" in row and ("expect" not in row or not isinstance(row["say_field"], str)
                                   or not row["say_field"]):
            raise ValueError(f"{at}: say_field is a dotted field, with expect")
        if "missing_ok" in row and (row["missing_ok"] is not True or "expect" not in row
                                    or "time_field" in row):
            raise ValueError(f"{at}: missing_ok is true, for an event file with expect only")


def load_table(environ: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """The expected-output table, checked: raises ValueError naming the first bad row."""
    path = Path(environ.get(TABLE_ENV) or TABLE_PATH)
    table = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(table, dict) or table.get("schema") != TABLE_SCHEMA:
        raise ValueError(f"not a {TABLE_SCHEMA} table")
    rows = table.get("outputs")
    if not isinstance(rows, list):
        raise ValueError("no outputs list")
    seen: set[str] = set()
    for i, row in enumerate(rows):
        at = f"outputs[{i}]" + (f" {row.get('producer')}" if isinstance(row, dict)
                                and row.get("producer") else "")
        _check_row(row, at)
        if row.get("watch") is not False:
            if row["producer"] in seen:
                raise ValueError(f"{at}: producer named twice")
            seen.add(row["producer"])
    return table


# ---- reading -----------------------------------------------------------------------------

def when(value: Any) -> Optional[datetime]:
    """A stored time as an aware UTC datetime: a datetime, epoch seconds (or milliseconds),
    or ISO text; None for None; ValueError for anything else (never a guessed time)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        return datetime.fromtimestamp(seconds, timezone.utc)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return when(float(text))
        except ValueError:
            pass
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    raise ValueError(f"not a time: {type(value).__name__}")


def _like(raw: Any, moment: datetime) -> Any:
    """``moment`` in the stored shape of ``raw`` (so a window bound compares with the column
    as stored: ISO text stays text, epoch stays a number)."""
    if isinstance(raw, str):
        try:
            float(raw)
            return str(moment.timestamp())
        except ValueError:
            pass
        sep = "T" if "T" in raw else " "
        zone = "Z" if raw.endswith("Z") else ("+00:00" if re.search(r"[+-]\d\d:?\d\d$", raw)
                                               else "")
        return moment.astimezone(timezone.utc).strftime(f"%Y-%m-%d{sep}%H:%M:%S") + zone
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return moment.timestamp() * (1000 if raw > 1e11 else 1)
    return moment


class Db:
    """One read-only connection with a placeholder style: ``{p}`` in SQL is its parameter."""

    def __init__(self, conn: Any, mark: str) -> None:
        self.conn, self.mark = conn, mark

    def rows(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        cur = self.conn.execute(sql.replace("{p}", self.mark), tuple(params))
        return [tuple(r) for r in cur.fetchall()]

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001 - closing a read-only session
            pass


def pg_connect(dsn: str) -> Db:
    import psycopg  # optional
    conn = psycopg.connect(dsn, connect_timeout=5, autocommit=True)
    conn.execute(f"SET statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
    conn.execute("SET lock_timeout = 2000")
    conn.execute("SET default_transaction_read_only = on")
    return Db(conn, "%s")


def sqlite_connect(path: Path) -> Db:
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    return Db(conn, "?")


def _where(row: Mapping[str, Any]) -> str:
    return f"({row['where']})" if row.get("where") else "TRUE"


def _span(hours: float) -> str:
    return f"{round(hours * 60)} min" if hours < 2 else (
        f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days")


def _et(moment: datetime) -> str:
    from . import ops_notify
    return ops_notify.et(moment)


def _window_count(db: Db, target: str, col: str, where: str, raw: Any, since: datetime,
                  need: int) -> int:
    """Rows of the window, counted up to ``need`` (enough to say the bound is met)."""
    sql = (f"SELECT count(*) FROM (SELECT 1 FROM {target} WHERE {where} AND {col} > {{p}} "
           f"LIMIT {int(need)}) x")
    return int(db.rows(sql, (_like(raw, since),))[0][0])


def _newest(db: Db, target: str, col: str, where: str) -> Any:
    return db.rows(f"SELECT max({col}) FROM {target} WHERE {where}")[0][0]


def _table_of(row: Mapping[str, Any]) -> str:
    return row["target"] if row["kind"] == "pg" else row["target"].rsplit(":", 1)[1]


def _sql_reading(row: Mapping[str, Any], db: Db, now: datetime, mine: dict[str, Any]
                 ) -> tuple[Optional[bool], Optional[float], str]:
    """(late, value in hours, words) of one pg or sqlite row."""
    late_h = float(row["late_h"])
    table, where = _table_of(row), _where(row)
    window = now - timedelta(hours=late_h)
    if "time_col" in row and "group_by" in row:
        g, col = row["group_by"], row["time_col"]
        groups = f"({row['group_where']})" if row.get("group_where") else "TRUE"
        found = db.rows(f"SELECT {g}, max(CASE WHEN {where} THEN {col} END) FROM {table} "
                        f"WHERE {groups} GROUP BY {g} ORDER BY {g}")
        if not found:
            return True, None, f"{table}: no rows at all"
        late = []
        for key, raw in found:
            moment = when(raw)
            if moment is None or moment < window:
                late.append(f"{key} ({'never' if moment is None else _et(moment)})")
        return (bool(late), float(len(late)),
                f"{len(late)} of {len(found)} {g} values in {table} have nothing within "
                f"{_span(late_h)}: " + ", ".join(late) if late else
                f"all {len(found)} {g} values in {table} within {_span(late_h)}")
    if "time_col" in row:
        col = row["time_col"]
        raw = _newest(db, table, col, where)
        moment = when(raw)
        age = None if moment is None else (now - moment).total_seconds() / 3600
        up = row.get("upstream")
        quiet = ""
        if up is not None:
            up_table = up["target"]
            up_where = f"({up['where']})" if up.get("where") else "TRUE"
            up_raw = _newest(db, up_table, up["time_col"], up_where)
            need = int(up.get("min_rows") or 1)
            had = 0 if up_raw is None else _window_count(
                db, up_table, up["time_col"], up_where, up_raw, window, need)
            if had < need:
                quiet = (f"; upstream {up_table} wrote {had} of the {need} rows that make "
                         f"this due within {_span(late_h)}: quiet, not late")
        newest_words = ("no row ever" if moment is None else
                        f"newest {_et(moment)} ({_span(max(age, 0.0))} ago)")
        need = int(row.get("min_rows") or 1)
        if moment is not None and age <= late_h and need > 1:
            have = _window_count(db, table, col, where, raw, window, need)
            if have < need:
                return (not quiet), round(age, 2), (
                    f"{table}: {have} rows within {_span(late_h)}, under {need}; "
                    f"{newest_words}{quiet}")
        late = moment is None or age > late_h
        return (late and not quiet), None if age is None else round(age, 2), (
            f"{table}: {newest_words}, expected within {_span(late_h)}{quiet}")
    if row.get("exists"):
        since_col = row.get("since_col")
        got = db.rows(f"SELECT count(*), {('min(' + since_col + ')') if since_col else 'NULL'}"
                      f" FROM (SELECT * FROM {table} WHERE {where}) x")[0]
        count = int(got[0])
        if count == 0:
            mine.pop("bad_since", None)
            return False, 0.0, f"{table}: no row is in the watched state"
        since = when(got[1]) if since_col else None
        if since is None:
            since = when(mine.get("bad_since")) or now
            mine["bad_since"] = since.isoformat()
        age = (now - since).total_seconds() / 3600
        return age > late_h, round(age, 2), (
            f"{table}: {count} rows in the watched state since {_et(since)} "
            f"({_span(max(age, 0.0))}; may last {_span(late_h)})")
    pending = row.get("pending") or "TRUE"
    found = db.rows(f"SELECT {row['value']}, {pending} FROM {table} WHERE {where}")
    if len(found) != 1:
        return None, None, f"{table}: {len(found)} rows where one is watched"
    value, behind = found[0]
    value = None if value is None else str(value)
    if mine.get("value") != value or not behind:
        mine.update(value=value, changed_at=now.isoformat())
    changed = when(mine.get("changed_at")) or now
    age = (now - changed).total_seconds() / 3600
    if not behind:
        return False, 0.0, f"{table}: at {value}, nothing pending"
    return age > late_h, round(age, 2), (
        f"{table}: still at {value} since {_et(changed)} ({_span(max(age, 0.0))}) with work "
        f"pending (may stand {_span(late_h)})")


def _path(state: Path, text: str) -> Path:
    p = Path(text)
    return p if p.is_absolute() else state / p


def _field(value: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(value, Mapping) or part not in value:
            raise KeyError(dotted)
        value = value[part]
    return value


def _file_reading(row: Mapping[str, Any], state: Path, now: datetime, mine: dict[str, Any]
                  ) -> tuple[Optional[bool], Optional[float], str]:
    late_h = float(row["late_h"])
    path = _path(state, row["target"])
    if row["kind"] == "file":
        moment = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        age = (now - moment).total_seconds() / 3600
        return age > late_h, round(age, 2), (
            f"{row['target']}: last written {_et(moment)} ({_span(max(age, 0.0))} ago), "
            f"expected within {_span(late_h)}")
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if row.get("missing_ok"):
            mine.pop("bad_since", None)
            return False, 0.0, f"{row['target']}: not written (no event has happened)"
        raise
    words, late, value = [], False, None
    if "time_field" in row:
        moment = when(_field(held, row["time_field"]))
        if moment is None:
            raise ValueError(f"{row['time_field']} is empty")
        value = round((now - moment).total_seconds() / 3600, 2)
        late = value > late_h
        words.append(f"{row['time_field']} {_et(moment)} ({_span(max(value, 0.0))} ago), "
                     f"expected within {_span(late_h)}")
    if "expect" in row:
        wrong = []
        for dotted, want in row["expect"].items():
            try:
                got = _field(held, dotted)
            except KeyError:
                got = "(absent)"
            if got != want:
                wrong.append(f"{dotted} is {got!r}, expected {want!r}")
        if wrong:
            since = None
            if row.get("since_field"):
                try:
                    since = when(_field(held, row["since_field"]))
                except (KeyError, ValueError):
                    since = None
            if since is None:
                since = when(mine.get("bad_since")) or now
                mine["bad_since"] = since.isoformat()
            age = (now - since).total_seconds() / 3600
            value = round(age, 2)
            late = late or age > late_h
            words.append("; ".join(wrong) + f" since {_et(since)} ({_span(max(age, 0.0))})")
            if row.get("say_field"):
                try:
                    said = _field(held, row["say_field"])
                except KeyError:
                    said = None
                words.append(str(said)[:400] if isinstance(said, str) and said.strip()
                             else f"{row['say_field']} not written")
        else:
            mine.pop("bad_since", None)
            words.append("as expected")
    return late, value, f"{row['target']}: " + "; ".join(words)


# ---- checks ------------------------------------------------------------------------------

def _reason(exc: BaseException) -> str:
    code = getattr(exc, "sqlstate", None)
    return type(exc).__name__ + (f" ({code})" if code else "")


def checks(state: Path, now: datetime, dsn: Optional[str],
           held: Optional[dict[str, Any]], environ: Mapping[str, str] = os.environ, *,
           connect: Optional[Callable[[str, Mapping[str, Any]], Db]] = None,
           clock: Callable[[], float] = time.monotonic,
           budget_s: float = BUDGET_S) -> list[Check]:
    """One ``output_late:<producer>`` check per watched row (``held``: the alarm state,
    whose ``outputs`` entry is updated in place); ``connect(database or sqlite path, row)``
    is injectable for tests."""
    try:
        table = load_table(environ)
    except (OSError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        found = _check(TABLE_CHECK, None, 0, True, "",
                       f"deploy/ops/expected-outputs.json unreadable: {detail}"[:300])
        found["level"] = "high"
        return [found]
    memory = (held if held is not None else {}).setdefault(HELD_KEY, {})
    out = [_check(TABLE_CHECK, None, 0, False, "", "")]
    opened: dict[str, Any] = {}
    started = clock()

    def db_for(row: Mapping[str, Any]) -> Db:
        key = (row.get("database", "plx") if row["kind"] == "pg"
               else str(_path(state, row["target"].rsplit(":", 1)[0])))
        if key not in opened:
            try:
                if connect is not None:
                    opened[key] = connect(key, row)
                elif row["kind"] == "sqlite":
                    opened[key] = sqlite_connect(Path(key))
                elif key == "jobq":
                    from operating.jobq import queue
                    opened[key] = pg_connect(queue.dsn(environ))
                else:
                    if not dsn:
                        raise ConnectionError("the pass has no Postgres DSN")
                    opened[key] = pg_connect(dsn)
            except Exception as exc:  # noqa: BLE001 - said on every row of that store
                opened[key] = exc
        found = opened[key]
        if isinstance(found, Exception):
            raise found
        return found

    try:
        for row in table["outputs"]:
            if row.get("watch") is False:
                continue
            name = NAME + row["producer"]
            mine = memory.setdefault(row["producer"], {})
            if clock() - started > budget_s:
                found = _check(name, None, row["late_h"], None, "h",
                               f"not read this pass: the outputs group's {budget_s:g} s "
                               "budget ran out before this row")
            else:
                try:
                    if row["kind"] in ("pg", "sqlite"):
                        late, value, words = _sql_reading(row, db_for(row), now, mine)
                    else:
                        late, value, words = _file_reading(row, state, now, mine)
                except Exception as exc:  # noqa: BLE001 - unreadable is unknown, said
                    late, value, words = None, None, (
                        f"{row['target']} could not be read: {_reason(exc)}")
                hold = row.get("held")
                until = _until(hold.get("until")) if hold else None
                if late and until is not None and now <= until:
                    late, words = False, (f"{words}; held until {hold['until']}: "
                                          f"{hold['why']}")
                elif hold and until is not None and now > until:
                    words += f"; its hold ended {hold['until']} ({hold['why']})"
                found = _check(name, value, row["late_h"], late, "h",
                               f"{row['producer']}: {words}")
            found["level"] = row.get("level", "high")
            found["why"] = row["why"]
            out.append(found)
    finally:
        for db in opened.values():
            if isinstance(db, Db):
                db.close()
    keep = {row["producer"] for row in table["outputs"] if row.get("watch") is not False}
    for gone in [k for k in memory if k not in keep]:
        memory.pop(gone)
    return out


def dry_run(state: Path, dsn: Optional[str], environ: Mapping[str, str] = os.environ
            ) -> int:
    """Evaluates this module's checks, the timers' schedule check and the long unknowns on
    the live state without writing anything: prints what would open now that the live
    status does not already have open."""
    from . import ops_alarms, ops_alarms_unknown, ops_alarms_timers as timers
    now = datetime.now(timezone.utc)
    home = state / ops_alarms.ALARM_DIR
    held: dict[str, Any] = {}
    for name in ("state-full.json", ops_alarms.STATE_FILE):
        try:
            loaded = json.loads((home / name).read_text())
            if isinstance(loaded, dict):
                held = json.loads(json.dumps(loaded))   # a copy: nothing goes back
                break
        except (OSError, ValueError):
            continue
    try:
        status = json.loads((home / ops_alarms.STATUS_FILE).read_text())
    except (OSError, ValueError):
        status = {}
    already = {i.get("key") for i in status.get("open") or ()}
    found = checks(state, now, dsn, held, environ)
    probes = ops_alarms.Probes()
    found += timers.all_checks(state, now, environ, probes.unit_snapshot, held,
                               probes.spark_health)
    try:
        units = ops_alarms.read_units("system", probes)
    except Exception:  # noqa: BLE001 - said below
        units = None
    found += ops_alarms.expected_outcome_checks(state, now, environ, units)
    live = [c for c in status.get("checks") or () if isinstance(c, dict)]
    found += ops_alarms_unknown.long_unknowns(held, live + found, now)
    new = [c for c in found if c["state"] == "breach" and c["name"] not in already]
    for c in sorted(new, key=lambda c: c["name"]):
        print(f"WOULD OPEN {c['name']}: {(c.get('detail') or '')[:400]}")
    for c in sorted(found, key=lambda c: c["name"]):
        if c["state"] == "unknown":
            print(f"UNKNOWN    {c['name']}: {(c.get('detail') or '')[:300]}")
    pending = ops_alarms_unknown.pending_unknowns(held, live + found, now)
    for name, hours, bound in pending:
        print(f"UNKNOWN-CLOCK {name}: unknown {hours:.1f} h of {bound:g} h")
    print(f"{len(new)} would open now beyond the {len(already)} open; nothing written")
    return 0


def _cli(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python3 -m operating.ops_alarms_outputs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("dry-run", help="what would open now; reads only, writes nothing")
    d.add_argument("--state-dir", required=True, type=Path)
    d.add_argument("--pg-dsn", default=os.environ.get("PLX_OPS_PG_DSN")
                   or os.environ.get("PLX_PG_DSN") or "dbname=plx")
    args = ap.parse_args(argv)
    return dry_run(args.state_dir, args.pg_dsn)


if __name__ == "__main__":
    import sys
    sys.exit(_cli())
