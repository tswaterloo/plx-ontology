"""Which mailboxes and calendars are captured: ``biz.capture_coverage`` and the Ask's
``<biz>_sql.mail_coverage`` view.

Without it the Ask could not tell "not captured" from "none": 12-05, 167 mailboxes held
of the tenant's users, mail rows for 123, calendars for 83 (34 of them with no Exchange
calendar), and nothing in the views said whose mail or calendar is in at all.

The table is read, read-only, from the two capture stores (``mail_owners.capture_db``,
``business_comms.meetings_db``) at every build and refresh of ``emails`` and ``meetings``:

* one row per captured mailbox (``source`` 'mail'), from the mail capture's mailboxes and
  their folders by the capture's own rule (``MailCaptureStore.mailbox_coverage``):
  ``captured`` (every folder complete), ``no_mailbox`` (no Exchange Online mailbox),
  ``incomplete`` (``reason``: the folders' recorded reasons) or ``capturing`` (listed, no
  folder read yet); ``captured_since`` the start of the window held, ``last_success_at``
  the last complete round, ``last_attempt_at`` the last round;
* one row per calendar the meetings capture ran (``source`` 'calendar'), by its latest
  run: ``captured``, ``no_calendar`` (no Exchange calendar), ``incomplete`` (a partial or
  failed run, its reason) or ``capturing``;
The deny list's HR and payroll users (``mail_directory_scope.DenyList``) are never rows:
the org chart deliberately never holds them (``integrations/capture_org.py``), so a row of
theirs would say who they are to readers who may not know; and the set of them, less the
people the exclusion names, would say who the exclusion names. Whose mail the policy keeps
out is not said here, not even as a count.

Only mailboxes of users the mail capture's tenant listing names are written: the listing
the people exclusion recorded (nothing about an excluded person is in it), read through
``people_exclusion.mail_capture_listing`` (refused when older than ``DIRECTORY_MAX_AGE``),
less every user the exclusion names NOW (``PeopleExclusion.from_env``: a person excluded
since the listing was recorded is out at the next read, not when the capture binds
again). No current listing, or an exclusion that cannot be read: no row (fail closed).

The view decides per statement, with the communications views' own settings, and never
shows a row about a person the reader's own guarded ``staff`` view does not return:

* for every person that view shows, whether their mail and calendar are captured, with the
  details when the reader holds the unit (``mail:<id>`` / ``meetings:calendar:<id>`` in
  ``plx.reader_audience``: the very key its mail and meeting rows are read by), the status
  alone when not, ``not_captured`` when the capture holds none;
* a shared mailbox (sales@, orders@: no person's) by its unit only.

    python3 -m operating.pg.capture_coverage refresh   (reads the captures, writes the table)
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

TABLE = "capture_coverage"
VIEW = "mail_coverage"
MAIL, CALENDAR = "mail", "calendar"
SHARED = "shared"   # a shared mailbox (``mailbox_purpose``): no person's

COLUMNS = (("source", "text NOT NULL"), ("mailbox", "text NOT NULL"), ("address", "text"),
           ("mailbox_kind", "text"), ("status", "text NOT NULL"), ("reason", "text"),
           ("captured_since", "timestamptz"), ("last_success_at", "timestamptz"),
           ("last_attempt_at", "timestamptz"), ("audience_key", "text NOT NULL"),
           ("read_at", "timestamptz NOT NULL"))
SHOWN = ("source", "mailbox", "address", "mailbox_kind", "status", "reason",
         "captured_since", "last_success_at", "last_attempt_at")


def ddl(schema: str) -> str:
    cols = ", ".join(f"{n} {t}" for n, t in COLUMNS)
    return (f"CREATE TABLE IF NOT EXISTS {schema}.{TABLE} ({cols}, "
            "PRIMARY KEY (source, mailbox))")


def _ro(db: Any) -> sqlite3.Connection | None:
    if db is None or not Path(db).is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,)).fetchone() is not None


def _ts(text: Any) -> str | None:
    """An ISO time as the capture wrote it, else None (never guessed)."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        moment = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.isoformat()


def _listed(mail_db: Any, environ: Mapping[str, str] | None = None
            ) -> dict[str, list[str]] | None:
    """Object id -> addresses of every user the mail capture's tenant listing names
    (``people_exclusion.mail_capture_listing``: the people exclusion's own record, read only
    while current), less each one the exclusion names now; None: no current listing, or no
    usable exclusion (decides nothing)."""
    import os
    from integrations import people_exclusion as pe
    path = Path(mail_db)
    if path.name != "capture.db" or path.parent.name != "mail-capture":
        return None   # not a capture store's own place: no listing of it
    rows = pe.mail_capture_listing(path.parent.parent)
    guard = pe.PeopleExclusion.from_env(os.environ if environ is None else environ)
    if not rows or guard.unavailable:
        return None
    out: dict[str, list[str]] = {}
    for address, oid, kind in rows:
        if kind != "user" or not isinstance(oid, str) or not oid.strip() \
                or not isinstance(address, str) or guard.is_excluded(oid.strip().lower()):
            continue
        out.setdefault(oid.strip().lower(), []).append(address.strip().lower())
    return {k: sorted(set(v)) for k, v in out.items()} or None


def _min(values: Iterable[Any]) -> str | None:
    got = sorted(v for v in (_ts(x) for x in values) if v)
    return got[0] if got else None


def _max(values: Iterable[Any]) -> str | None:
    got = sorted(v for v in (_ts(x) for x in values) if v)
    return got[-1] if got else None


def mail_rows(conn: sqlite3.Connection, listed: Mapping[str, Sequence[str]]
              ) -> list[dict[str, Any]]:
    """One row per captured mailbox of a listed user, by the capture's own folder rule."""
    from integrations.capture_mail_standing import NO_MAILBOX
    purpose = ({str(m).lower(): p for m, p in conn.execute(
        "SELECT mailbox_id, purpose FROM mailbox_purpose")}
        if _has(conn, "mailbox_purpose") else {})
    folders: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute("SELECT * FROM folders"):
        folders.setdefault(str(row["mailbox_id"]).lower(), []).append(row)
    out = []
    for box, upn, first in conn.execute("SELECT mailbox_id, upn, first_captured_at "
                                        "FROM mailboxes"):
        key = str(box or "").strip().lower()
        if key not in listed:
            continue   # not named by the last listing: an excluded person's, or gone
        rows = folders.get(key, [])
        if not rows:
            status, reasons = "capturing", []
        elif all(r["status"] == NO_MAILBOX for r in rows):
            status, reasons = NO_MAILBOX, [NO_MAILBOX]
        else:
            reasons = sorted({r["reason"] or r["status"] for r in rows
                              if r["status"] != "complete"})
            status = "incomplete" if reasons else "captured"
        complete = [r["last_complete_at"] for r in rows]
        out.append({"source": MAIL, "mailbox": key,
                    "address": (str(upn).strip().lower() if upn else None)
                    or (listed[key][0] if listed[key] else None),
                    "mailbox_kind": purpose.get(key), "status": status,
                    "reason": ", ".join(reasons) or None,
                    "captured_since": _min([r["received_since"] for r in rows]) or _ts(first),
                    "last_success_at": _max(complete),
                    "last_attempt_at": _max([r["last_run_at"] for r in rows]),
                    "audience_key": f"mail:{key}"})
    return out


def calendar_rows(conn: sqlite3.Connection, listed: Mapping[str, Sequence[str]],
                  kinds: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One row per calendar of a listed user the meetings capture ran, by its latest run."""
    prefix = "meetings:calendar:"
    runs: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute("SELECT * FROM runs WHERE kind = ? AND unit LIKE ? ORDER BY "
                            "run_id", ("calendar_event", prefix + "%")):
        runs.setdefault(str(row["unit"])[len(prefix):].strip().lower(), []).append(row)
    out = []
    for key, rows in sorted(runs.items()):
        if key not in listed:
            continue
        last = rows[-1]
        done = [r for r in rows if r["state"] == "complete"]
        if last["state"] == "in_progress":
            status, reason = "capturing", None
        elif last["state"] == "complete" and last["reason"] == "no_calendar":
            status, reason = "no_calendar", "no_calendar"
        elif last["state"] == "complete":
            status, reason = "captured", None
        else:
            status, reason = "incomplete", last["reason"] or last["state"]
        out.append({"source": CALENDAR, "mailbox": key,
                    "address": listed[key][0] if listed[key] else None,
                    "mailbox_kind": kinds.get(key), "status": status, "reason": reason,
                    "captured_since": _ts(rows[0]["started_at"]),
                    "last_success_at": _max([r["finished_at"] for r in done]),
                    "last_attempt_at": _max([r["updated_at"] for r in rows]),
                    "audience_key": f"{prefix}{key}"})
    return out


def read(mail_db: Any, meetings_db: Any, *, environ: Mapping[str, str] | None = None
         ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(rows, what was read). No mail capture, no current tenant listing or no usable
    exclusion: no row (fail closed)."""
    listed = _listed(mail_db, environ)
    if not listed:
        return [], {"mail": "no_listing"}
    mail = _ro(mail_db)
    if mail is None:
        return [], {"mail": "unreadable"}
    try:
        rows = mail_rows(mail, listed)
    except sqlite3.Error as exc:
        return [], {"mail": f"unreadable:{type(exc).__name__}"}
    finally:
        mail.close()
    got: dict[str, Any] = {"mail": len(rows), "listed": len(listed)}
    kinds = {r["mailbox"]: r["mailbox_kind"] for r in rows}
    cal = _ro(meetings_db)
    if cal is None:
        got["calendar"] = "unreadable"
    else:
        try:
            if _has(cal, "runs"):
                found = calendar_rows(cal, listed, kinds)
                rows += found
                got["calendar"] = len(found)
            else:
                got["calendar"] = "no_runs"
        except sqlite3.Error as exc:
            got["calendar"] = f"unreadable:{type(exc).__name__}"
        finally:
            cal.close()
    return rows, got


def apply(write: Any, schema: str | None = None, *, mail_db: Any = None,
          meetings_db: Any = None, environ: Mapping[str, str] | None = None
          ) -> dict[str, Any]:
    """Replace ``<schema>.capture_coverage`` with what the captures say now, in the
    caller's transaction. Nothing readable: the table is left as it was (its ``read_at``
    says when it was last read), and none is made where there was none."""
    from operating.pg import business_views as bv
    from operating.pg.business_comms import meetings_db as _meetings_db
    from operating.pg.mail_owners import capture_db
    schema = schema or bv.SCHEMA
    rows, got = read(capture_db() if mail_db is None else mail_db,
                     _meetings_db() if meetings_db is None else meetings_db,
                     environ=environ)
    if not rows:
        return {**got, "written": 0}   # no table made: the Ask is told it is not built
    write.execute(ddl(schema))
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    names = [n for n, _ in COLUMNS]
    write.execute(f"DELETE FROM {schema}.{TABLE}")
    with write.cursor().copy(f"COPY {schema}.{TABLE} ({', '.join(names)}) FROM STDIN") as cp:
        for row in rows:
            cp.write_row([now if n == "read_at" else row.get(n) for n in names])
    return {**got, "written": len(rows)}


def refreshed(write: Any, view: str) -> dict[str, Any]:
    """Run where the mail and meetings tables are built and refreshed (``business_comms``:
    the refresh every half hour): the coverage read again with their rows (``apply``, a
    savepoint of the caller's transaction). A capture or store that fails leaves the table
    as it was, said in the result and the log (counts and states only), never the build's
    failure. Any other table: nothing."""
    if view not in ("emails", "meetings"):
        return {}
    import logging
    import psycopg
    try:
        with write.transaction():
            return {"coverage": apply(write)}
    except (psycopg.Error, OSError, sqlite3.Error) as exc:
        logging.getLogger(__name__).warning(json.dumps({
            "capture_coverage_failed": type(exc).__name__, "view": view,
            "effect": "mail_coverage reads as it was last read (its read_at says when)"}))
        return {"coverage": {"failed": type(exc).__name__}}


def view_ddl(src: str, dst: str, *, staff: bool) -> str:
    """``CREATE VIEW <dst>.mail_coverage`` (security barrier): the rows the reader may
    read (module doc). ``staff``: the guarded ``staff`` view is there (else only the shared
    mailboxes the reader holds)."""
    from operating.pg import sql_views
    aud = sql_views._setting("plx.reader_audience")
    settings = " AND ".join(f"(SELECT current_setting('{n}', true) IS NOT NULL)"
                            for n in sql_views.SETTINGS)
    shown = ", ".join(f"c.{n}" for n in SHOWN)
    held = f"c.audience_key = ANY({aud})"
    # a shared mailbox (no person's) by its unit alone
    parts = [f"SELECT {shown}, true AS readable FROM {src}.{TABLE} c WHERE "
             f"c.mailbox_kind = '{SHARED}' AND {held}"]
    if staff:
        # each person the reader's own org chart shows, and no one else: the details by
        # the unit, else the status alone (none held: not_captured)
        def detail(col: str, cast: str) -> str:
            return f"CASE WHEN {held} THEN c.{col} END::{cast}"
        parts.append(
            f"SELECT k.source, lower(s.person_id), s.email, {detail('mailbox_kind', 'text')}, "
            "coalesce(c.status, 'not_captured'), "
            + ", ".join(detail(n, t) for n, t in (
                ("reason", "text"), ("captured_since", "timestamptz"),
                ("last_success_at", "timestamptz"), ("last_attempt_at", "timestamptz")))
            + f", coalesce({held}, false) FROM {dst}.staff s CROSS JOIN (VALUES "
            f"('{MAIL}'), ('{CALENDAR}')) k(source) LEFT JOIN {src}.{TABLE} c ON "
            "c.source = k.source AND c.mailbox = lower(s.person_id) AND c.mailbox_kind IS "
            f"DISTINCT FROM '{SHARED}' WHERE s.person_id IS NOT NULL")
    body = " UNION ALL ".join(parts)
    return (f"CREATE VIEW {dst}.{VIEW} WITH (security_barrier) AS SELECT x.*, "
            "NULL::text AS handle, '{}'::text[] AS withheld FROM (" + body
            + f") x(source, mailbox, address, mailbox_kind, status, reason, captured_since, "
            "last_success_at, last_attempt_at, readable) WHERE " + settings)


def make_view(write: Any, schema: str | None = None) -> bool:
    """The guarded view and its grants (``sql_views.put``: untouched when unchanged); no
    table yet: no view (the Ask is told it is not built)."""
    from operating.pg import business_views as bv
    from operating.pg import sql_views
    src = schema or bv.SCHEMA
    dst = sql_views.guarded_schema(schema)
    if write.execute("SELECT to_regnamespace(%s) IS NULL OR to_regclass(%s) IS NULL",
                     (dst, f"{src}.{TABLE}")).fetchone()[0]:
        return False
    staff = write.execute("SELECT to_regclass(%s) IS NOT NULL",
                          (f"{dst}.staff",)).fetchone()[0]
    made = sql_views.put(write, f"{dst}.{VIEW}", view_ddl(src, dst, staff=bool(staff)))
    write.execute(f"REVOKE ALL ON {dst}.{VIEW} FROM PUBLIC")
    sql_views._grant(write, (sql_views.ROLE, *sql_views.COMMS_READERS), f"SELECT ON {dst}.{VIEW}")
    return made


def drop_view(write: Any, schema: str | None = None) -> None:
    """Before the guarded ``staff`` view is made again (the coverage view reads it)."""
    from operating.pg import sql_views
    write.execute(f"DROP VIEW IF EXISTS {sql_views.guarded_schema(schema)}.{VIEW}")


ASK_DOC = (
    "Whose mail and calendar are captured, ONE ROW PER PERSON (or shared mailbox) AND "
    "SOURCE (identity: source, mailbox), for the people staff shows you: status captured, "
    "incomplete (reason says why), capturing, no_mailbox or no_calendar (the person has no "
    "Exchange mailbox or calendar) or not_captured (not held). Use it before saying someone "
    "has no mail or meetings: no rows for a captured mailbox means none; for any other "
    "status it means not known. Details (since when, last success) only for the mailboxes "
    "you may read (readable); for everyone else the status alone. Someone staff does not "
    "show you is not here. Join staff ON staff.person_id = mailbox; that person's mail: "
    "email_copies WHERE email_copies.mailbox = mailbox (their calendar: meeting_copies).", {
        "source": "text: mail or calendar",
        "mailbox": "text: the mailbox owner's id (staff.person_id; emails.mailboxes, "
                   "email_copies.mailbox, meetings.mailboxes)",
        "address": "text: its address, lower-case",
        "mailbox_kind": "text: shared or personal, as the directory listing decided; null: "
                        "not known",
        "status": "text: captured, incomplete, capturing, no_mailbox, no_calendar or "
                  "not_captured",
        "reason": "text: why it is incomplete (the capture's recorded reasons)",
        "captured_since": "timestamptz: the start of the window held (mail: the first "
                          "round's window; calendar: the first run)",
        "last_success_at": "timestamptz: the last complete capture round",
        "last_attempt_at": "timestamptz: the last capture round, complete or not",
        "readable": "boolean: you may read this mailbox's (calendar's) rows; false: the "
                    "status alone is shown"})


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    import psycopg
    ap = argparse.ArgumentParser(prog="python3 -m operating.pg.capture_coverage")
    ap.add_argument("command", choices=("refresh",))
    ap.add_argument("--dsn")
    args = ap.parse_args(argv)
    from operating.pg import config
    with psycopg.connect(args.dsn or config.dsn()) as pg:
        with pg.transaction():
            got = apply(pg)
            make_view(pg)
    # counts and states only: never an id, a name or an address
    print(json.dumps(got, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
