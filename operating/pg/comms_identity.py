"""One row per message and per meeting in the Ask's guarded schema (``<biz>_sql``).

The stored communications tables (``business_comms``: ``biz.emails``, ``biz.meetings``)
hold one row per captured record, and a captured record is one mailbox's copy: each copy
has its own mailbox and so its own permission (its ``unit``). That is the right grain for
the door, and the wrong one for a question: the same message in three mailboxes was three
``emails`` rows (1.36 per message over the last 30 days, 12-05), the same meeting on four
calendars four ``meetings`` rows (1.56 per meeting), and the Ask was left to count
``DISTINCT`` keys from prose rules. So the Ask's schema names them by what a row IS:

* ``emails``: one row per message the reader may read. Identity: the Internet Message-ID
  (``message_id``); a copy without one is a message of its own (never merged on a guess).
* ``meetings``: one row per meeting the reader may read. Identity: the iCalendar UID and
  the start (``ical_uid``, ``start_at``: each occurrence of a series is its own meeting);
  a copy without either is a meeting of its own.
* ``email_copies`` / ``meeting_copies``: one row per mailbox (calendar) copy, the door view
  of the stored table as it always was (the copy-level facts: whose mailbox, the owner's
  place on it, whether they replied, whether the calendar owner organizes it).

An identity view's rows are rows of the reader's copy view: the copies the door already
admitted to this reader, one per identity. It looks a row's other copies up in the stored
table only under the door's very conditions (``table_probe``), so it can never show more
than the copy view (the unit rule, people exclusion, hidden ids, own-issued documents, the
business rule): ``mailboxes`` and ``copies`` list and count only the copies this reader may
read, and the row's other columns (its ``handle`` included) are those of one of them, the
representative, decided at build and refresh where it can be (``comms_ranks``: a copy no
other copy outranks inside the reader's units is theirs with no lookup): for mail the
latest received (then the
highest handle: the copy ``plx.search`` cites, ``comms_search._canonical_email_where``),
for a meeting the organizer's own calendar copy when this reader may read
it, else a calendar copy, else an invitation read from mail (then the lowest handle).

The person schema (``<biz>_person``: a person's own pages) keeps the table's own names
and grain: those pages list a mailbox's copies and are not the Ask's."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

# table -> the name of its per-copy door view in the Ask's guarded schema; the table's own
# name is its identity view there
COPIES: dict[str, str] = {"emails": "email_copies", "meetings": "meeting_copies"}
TABLE_OF: dict[str, str] = {c: t for t, c in COPIES.items()}

# the copy-level columns an identity row does not carry (a row is many copies)
PER_COPY: dict[str, tuple[str, ...]] = {
    "emails": ("mailbox", "mailbox_shared", "owner_role", "owner_replied_at"),
    "meetings": ("mailbox", "is_organizer", "source_kind"),
}


def _ai_schema(dst: str) -> bool:
    """Whether ``dst`` names its views as the Ask's guarded schema does
    (``sql_views.guarded_schema``: ``<biz>_sql``). ``pg_temp`` too: the built-in insights'
    shared copies (``operator_api.insights_fast``) stand under the Ask's names, since the
    statements read over them are the ones the Ask's schema answers."""
    return dst.endswith("_sql") or dst == "pg_temp"


def door_view(dst: str, table: str) -> str:
    """The name of ``table``'s per-copy door view in schema ``dst``: its copies name in
    the Ask's schema, the table's own name anywhere else (a person's own views)."""
    return COPIES[table] if _ai_schema(dst) and table in COPIES else table


def door_rel(dst: str, table: str) -> str:
    """``dst.<door_view>``: the relation reading ``table``'s rows one per copy."""
    return f"{dst}.{door_view(dst, table)}"


# ---------------------------------------------------------------- the served layout
#
# The views are made by ``sql_views`` (``install``, a table's swap, and ``follow`` at each
# ``business_views`` refresh and right after a release's restart), never by the code that
# reads them: a release whose code reads this layout can serve before its views are made,
# over a schema where each comms table has ONE per-copy view under its own name. Every
# reader of a copy view asks ``copies_rel`` (that view, by whichever name it has there); a
# statement of the Ask's goes through ``per_copy_layout`` (a copies name reads the per-copy
# view; a statement on the identity views is refused as not ready, never answered one row
# per copy). Once a schema holds every copies view it is not asked again by this process
# (the layout only moves forward); until then, each read asks (one catalog row).

_SERVED: dict[tuple[Any, ...], frozenset[str]] = {}


def _database(pg: Any) -> tuple[Any, ...]:
    info = getattr(pg, "info", None)
    return tuple(getattr(info, k, None) for k in ("host", "port", "dbname"))


def served(pg: Any, dst: str) -> frozenset[str]:
    """The tables (``COPIES``' keys) whose per-copy view schema ``dst`` holds under its
    copies name, so its own name is the identity view; a table not in it has the one
    per-copy view under its own name (an install from before this layout)."""
    key = (_database(pg), dst)
    held = _SERVED.get(key)
    if held is not None:
        return held
    rows = pg.execute("SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                      "c.relnamespace WHERE n.nspname = %s AND c.relname = ANY(%s)",
                      (dst, sorted(TABLE_OF))).fetchall()
    got = frozenset(TABLE_OF[r[0]] for r in rows if r[0] in TABLE_OF)
    if got == frozenset(COPIES) and any(v is not None for v in key[0]):
        _SERVED[key] = got   # (a connection that names no database is asked each time)
    return got


def forget() -> None:
    """Ask every schema again (tests that make and drop layouts)."""
    _SERVED.clear()


def copies_rel(pg: Any, dst: str, table: str) -> str:
    """``dst``'s relation reading ``table`` one row per copy, as ``dst`` is served now."""
    if not _ai_schema(dst) or table not in COPIES or table in served(pg, dst):
        return door_rel(dst, table)
    return f"{dst}.{table}"


class NotServed(Exception):
    """A statement reads an identity view a schema does not serve yet."""

    def __init__(self, table: str) -> None:
        super().__init__(table)
        self.table = table


def per_copy_layout(sql: str, dst: str, have: frozenset[str], *, bounded: bool = False
                    ) -> str:
    """``sql`` as schema ``dst`` serves it now (``have``: ``served``): a copies name of a
    table not served so is read as that table's per-copy view (a common table of that name:
    the same rows, the same door); a statement naming the identity view of such a table
    raises ``NotServed`` (its rows there are copies: never counted as messages). Under a
    replay's ceiling (``bounded``) a copies name raises too: the ceiling reads the copies
    views by name."""
    import re
    wraps = []
    for table, copies in COPIES.items():
        if table in have:
            continue
        if re.search(rf"\b{table}\b", sql, re.I):
            raise NotServed(table)
        if re.search(rf"\b{copies}\b", sql, re.I):
            if bounded:
                raise NotServed(copies)
            wraps.append(f"{copies} AS NOT MATERIALIZED (SELECT * FROM {dst}.{table})")
    if not wraps:
        return sql
    return "WITH " + ", ".join(wraps) + "\nSELECT * FROM (\n" + sql + "\n) AS plx_layout"


def _key(view: str, a: str) -> tuple[str, str]:
    """(SQL: the row ``a`` has an identity it may share with other copies; SQL: ``d`` is a
    copy of the same thing as ``a``, false whenever ``a`` has no identity)."""
    if view == "emails":
        shared = f"nullif({a}.message_id, '') IS NOT NULL"
        return shared, f"{shared} AND d.message_id = {a}.message_id"
    shared = f"nullif({a}.ical_uid, '') IS NOT NULL AND {a}.start_at IS NOT NULL"
    return f"({shared})", f"{shared} AND d.ical_uid = {a}.ical_uid AND d.start_at = {a}.start_at"


def _outranks(view: str) -> list[tuple[str | None, str]]:
    """[(SQL: a condition on ``c``, or None for the rest; SQL: copy ``d`` is preferred to
    copy ``c`` as the representative of their message or meeting)], tried in order. Mail:
    the later received, then the higher handle (a copy with no time last), the order the
    search keeps one copy per message by; split so that a copy with a time is compared by
    ``(received_at, handle)`` alone. A meeting: the organizer's
    own calendar copy, then a calendar's, then the lower handle. ``RANK`` is the same order."""
    if view == "emails":
        return [("c.received_at IS NULL",
                 "d.handle <> c.handle AND (d.received_at IS NOT NULL OR d.handle > c.handle)"),
                (None, "(d.received_at, d.handle) > (c.received_at, c.handle)")]

    def key(a: str) -> str:
        return (f"(NOT coalesce({a}.is_organizer, false), "
                f"{a}.source_kind IS DISTINCT FROM 'calendar', {a}.handle)")
    return [(None, f"d.handle <> c.handle AND {key('d')} < {key('c')}")]


# The same order as one ``ORDER BY`` over alias ``a``, first the representative: what
# ``comms_ranks`` ranks the copies of one identity by (``_outranks`` pairwise).
RANK = {
    "emails": lambda a: f"{a}.received_at DESC NULLS LAST, {a}.handle DESC",
    "meetings": lambda a: (f"NOT coalesce({a}.is_organizer, false), {a}.source_kind IS "
                           f"DISTINCT FROM 'calendar', {a}.handle"),
}


# the columns an identity row is made from (its key, its representative's rank, its list)
NEEDS: dict[str, tuple[str, ...]] = {
    "emails": ("message_id", "received_at", "mailbox", "handle"),
    "meetings": ("ical_uid", "start_at", "mailbox", "is_organizer", "source_kind", "handle"),
}
# the identity's columns, for an index on the copies (``insights_fast``'s temporary copies)
KEY: dict[str, tuple[str, ...]] = {"emails": ("message_id",),
                                   "meetings": ("ical_uid", "start_at")}


def table_probe(view: str, src: str, dst: str) -> tuple[str, list[str]]:
    """(the stored table ``src.view``, the conditions of the Ask's door over its row ``d``):
    where an identity view looks the other copies of a row up. The very conditions the copy
    view is made of (``business_comms._where``: the unit the reader holds, Freightcom, the
    people set, hidden and own-issued documents, the settings), so a copy it counts, lists or
    prefers is one this reader's copy view shows."""
    from operating.pg import business_comms, business_views as bv
    where, join = business_comms._where(bv.VIEWS[view], src, dst, ai=True, a="d")
    if join:
        raise ValueError(f"{view}: its door needs a join; an identity view cannot look a copy "
                         "up by its key through it")
    return f"{src}.{view}", where


def side_probe(view: str, src: str, dst: str) -> tuple[str, str]:
    """(the outranked copies' table ``comms_ranks`` keeps beside ``src.view``, the units the
    reader holds as one multirange: the door's own unit rule's right side)."""
    from operating.pg import business_comms, comms_ranks
    rel, where = table_probe(view, src, dst)
    rule = f"d.unit {business_comms.UNIT_OP} "
    if not where[0].startswith(rule):
        raise ValueError(f"{view}: the door's first condition is not its unit rule")
    return f"{src}.{comms_ranks.SIDE[view]}", where[0][len(rule):]


def view_ddl(view: str, dst: str, names: Sequence[str], *,
             probe: tuple[str, Sequence[str]] | None = None,
             ranks: tuple[str, str] | None = None, stamp: str | None = None,
             tail: Sequence[str] = ("systems", "withheld")) -> str:
    """``CREATE VIEW <dst>.<view>``: one row per identity of the copies the reader's own copy
    view (``<dst>.<COPIES[view]>``) shows. ``names``: the table's shown columns in order
    (``View.cols``); ``stamp``: the write stamp's column when the copy view shows it;
    ``tail``: the door's own columns after ``handle`` (a plain copy of rows has none).

    Every row is a row of the copy view (its barrier: the door and the reader's own
    conditions, which the planner folds into its scan, a window on ``received_at`` reading
    its index). The other copies of a row are looked up in ``probe``: (a relation, the
    conditions a row ``d`` of it must meet to be one of this reader's copies). The Ask's
    schema passes the stored table and the door's own conditions (``table_probe``): looked
    up by the key's index (``message_id``; ``ical_uid``), each a few rows, never through the
    barrier view, which no key can enter (12-05 live: a correlated lookup through it read
    the whole door per statement, 0.6 s -> 28-68 s). None: the copies relation itself (the
    insights' temporary copies: already only this reader's). Each lookup sits under a CASE,
    so it stays a lookup per row and is never planned as a join over every copy.

    ``ranks`` (the Ask's schema: ``side_probe``): (the outranked copies' table, the units
    the reader holds). A copy with no row there, or one whose outranking copies all sit in
    units the reader does not hold, is the reader's representative with no lookup; only a
    copy outranked inside the reader's own units looks its fellows up (``comms_ranks``)."""
    copies = f"{dst}.{COPIES[view]}"
    rel, door = probe if probe is not None else (copies, ())
    shared, same = _key(view, "c")
    readable = "".join(f" AND {w}" for w in door)

    def others(what: str, more: str = "") -> str:
        return f"SELECT {what} FROM {rel} d WHERE {same}{more}{readable}"

    kept = [n for n in names if n not in PER_COPY[view]]
    cols = ", ".join(f'c."{n}"' for n in kept)
    extra = ""
    if view == "meetings":
        # whether the organizer's own calendar copy is among the reader's copies
        extra = (f", coalesce(c.is_organizer, false) OR CASE WHEN {shared} THEN EXISTS ("
                 + others("1", " AND d.is_organizer") + ") ELSE false END AS from_organizer")
    return (
        f"CREATE VIEW {dst}.{view} AS SELECT {cols}, "
        f"CASE WHEN {shared} THEN ARRAY(" + others("DISTINCT d.mailbox", " AND d.mailbox IS "
                                                   "NOT NULL") + " ORDER BY 1) ELSE "
        "array_remove(ARRAY[c.mailbox], NULL) END AS mailboxes, "
        f"CASE WHEN {shared} THEN (" + others("count(*)") + ")::integer ELSE 1 END AS copies"
        + f"{extra}, c.handle"
        + "".join(f", c.{t}" for t in tail)
        + (f", c.{stamp}" if stamp else "")
        + f" FROM {copies} c"
        # the copies another copy outranks inside the units the reader holds: a join the
        # planner makes one hash of over a long window, an index lookup over a short one
        + (f" LEFT JOIN (SELECT o.handle FROM {ranks[0]} o WHERE o.outranked && {ranks[1]}) r "
           "ON r.handle = c.handle" if ranks else "")
        + f" WHERE CASE WHEN NOT ({shared}) THEN true "
        + ("WHEN r.handle IS NULL THEN true " if ranks else "")
        + "".join(f"WHEN {when} THEN NOT EXISTS (" + others("1", f" AND {ahead}") + ") "
                  for when, ahead in _outranks(view) if when)
        + "ELSE NOT EXISTS (" + others("1", " AND " + next(
            ahead for when, ahead in _outranks(view) if when is None)) + ") END")


# ---------------------------------------------------------------- what the Ask is told

def _cols_of(table: str) -> dict[str, str]:
    from operating.pg import business_views as bv
    return {c.name: f"{c.kind}: {c.doc}" for c in bv.VIEWS[table].cols}


EMAIL_ABOUT = (
    "Every captured email you may read, ONE ROW PER MESSAGE (identity: message_id, the "
    "Internet Message-ID; the same message held in several mailboxes is one row; a message "
    "without a Message-ID is a row of its own): count(*) counts messages. When, who "
    "(sender, to/cc addresses and domains), the thread, attachments, whether the sender is "
    "automated or bulk, the customers, suppliers and records it is from or names, what it "
    "says (said), and mailboxes: whose mailboxes hold it (of the ones you may read). "
    "Its handle is one of those copies' (cite it); a handle plx.search or another tool "
    "gave you is a copy's: look it up in email_copies (every copy has its own). Someone's "
    "mail: email_copies WHERE mailbox = '<staff.person_id>' (one row per message in that "
    "mailbox, by its index; '<staff.person_id>' = ANY(mailboxes) here reads every message "
    "first). The latest mail per "
    "customer of a list: CROSS JOIN LATERAL (SELECT ... FROM emails e WHERE e.customers && "
    "c.party_handles ORDER BY e.received_at DESC LIMIT 1). Per-mailbox facts (the owner's "
    "place on it, whether they replied): email_copies. Whether a mailbox is captured at "
    "all: mail_coverage.")
MEETING_ABOUT = (
    "Calendar meetings you may read, ONE ROW PER MEETING (identity: ical_uid and start_at; "
    "each occurrence of a series is its own meeting; the same meeting on several calendars "
    "is one row): count(*) counts meetings. When (start_at, end_at), subject, organizer, "
    "attendees, place, "
    "online or not, cancelled or not, the customers, suppliers and records it names, and "
    "mailboxes: whose calendars hold it (of the ones you may read); its handle is one of "
    "those copies' (cite it; a handle another tool gave you: look it up in meeting_copies). "
    "Join "
    "meeting_transcripts on ical_uid for what was said. Per-calendar facts (whose calendar, "
    "whether its owner organizes it, read from the calendar or an invitation email): "
    "meeting_copies. Only captured Exchange calendars are here: mail_coverage says whose calendar "
    "is captured, so no row is not proof of no meeting.")


def ask_docs() -> dict[str, tuple[str, dict[str, str]]]:
    """``view -> (about, {column: meaning})`` of the identity and copy views, for the
    Ask's catalogue (``ontology_tools_sql_catalog``): the copy views' columns are their
    tables' own documentation, the identity views' the same less the copy-level columns,
    plus their own."""
    out: dict[str, tuple[str, dict[str, str]]] = {}
    for table, about in (("emails", EMAIL_ABOUT), ("meetings", MEETING_ABOUT)):
        cols = {n: d for n, d in _cols_of(table).items() if n not in PER_COPY[table]}
        if table == "emails":
            cols["message_id"] = ("text: the Internet Message-ID, this row's identity (one row "
                                  "per message_id; empty: a message without one, a row of "
                                  "its own)")
            cols["received_at"] = ("timestamp: when it was received (the cited copy's: the "
                                   "latest of the copies you may read, which arrive within "
                                   "moments of each other)")
        else:
            cols["ical_uid"] = ("text: the meeting's iCalendar id; with start_at this row's "
                                "identity (one row per (ical_uid, start_at): each occurrence "
                                "of a series is its own row); meeting_transcripts joins on it")
        cols["mailboxes"] = ("list: the owner ids of the mailboxes (calendars) holding a copy "
                             "of it that you may read (staff.person_id; a shared mailbox's "
                             "own id), sorted")
        cols["copies"] = "integer: how many of those copies there are"
        if table == "meetings":
            cols["from_organizer"] = ("boolean: the organizer's own calendar copy is among "
                                      "them (its columns are then the organizer's)")
        out[table] = (about, cols)
    out["email_copies"] = (
        "Every captured email you may read, ONE ROW PER MAILBOX COPY (identity: the copy's "
        "handle; message_id names the message across copies, so count(DISTINCT message_id) "
        "counts messages here). Use it only for per-mailbox questions: whose mailbox "
        "(mailbox = staff.person_id), the owner's place on that copy (owner_role) and "
        "whether they replied (owner_replied_at). Same columns as emails, per copy.",
        dict(_cols_of("emails")))
    out["meeting_copies"] = (
        "Calendar events you may read, ONE ROW PER CALENDAR COPY (identity: the copy's "
        "handle; ical_uid and start_at name the meeting across calendars). Use it only for "
        "per-calendar questions: whose calendar (mailbox = staff.person_id), whether that "
        "calendar's owner organizes it (is_organizer), and source_kind.",
        dict(_cols_of("meetings")))
    return out


def stated_identity(view: str) -> str:
    """The identity one row of ``view`` has, as the Ask is told it (tests read this)."""
    return {"emails": "message_id", "meetings": "ical_uid, start_at",
            "email_copies": "handle", "meeting_copies": "handle"}[view]


__all__ = ["COPIES", "KEY", "NEEDS", "NotServed", "PER_COPY", "RANK", "TABLE_OF", "ask_docs",
           "copies_rel", "door_rel", "door_view", "forget", "per_copy_layout", "served",
           "side_probe", "stated_identity", "table_probe", "view_ddl"]

