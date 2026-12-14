"""What each person actually does, read from the data (the people map's evidence).

No department, role or title decides anything here. A person is a row of the staff directory
(``biz.staff``: object id, name, address, manager) and their work is whatever the data shows
them doing:

* **records**: every record whose fields hold one of the person's identity forms (their
  address, mailbox name, object id, full name or first name), found by matching the values
  themselves, never by a list of column names: the discovery is the data's (``RECORDS_SQL``).
  Each match says which form matched and how sure that is (a first name or mailbox name shared
  by other staff says by whom), so the model and the reader see the basis;
* **mail they sent** and **mail they received**, read from their own mailbox only (so every
  message's audience is their mailbox), never a message naming an excluded person
  (``biz.emails.excluded`` false; undecided is left out and counted);
* **readings** of messages (``assist.card_readings``: who is asked to act, what, who is waited
  on), where they are the one asked or the one asking;
* **Teams messages** they sent and **meetings** on their calendar (who organised each);
* **who decides and who reports to whom** (``_authority``), never the org chart alone: Mission
  Control approvals by who asked and who decided, Planner and Mission Control tasks by who
  made them and who they went to, and the message readings that ask someone to decide, by
  who asked whom. Each is counted per counterpart ("decided by Vince: 35 of 38") so the
  model can say who someone's decisions go to and what they decide for others; the
  directory's manager is shown to the model only as what the directory says.

Every group of evidence carries one cited handle per distinct access (the record's access
class; the message's audiences and markings), so a note citing it is readable exactly by the
readers who may open each kind of item it summarises (``operator_api.notebook.Reading``), and
the markings of what it read. Recency: ``WINDOWS`` (the last 90 days dominate; 3-6 and 6-12
months back are context); every count says its window. Reads are read-only and run on the
standby (``operating.standby_route``).

Evidence: isolated-fixture (``operating/tests/test_people_evidence.py``); the first run's
reads are recorded in the seed file it wrote.
"""
from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

LOG = logging.getLogger("operating.people_evidence")

# (days back from, days back to, words): the evidence's recency bands
WINDOWS = ((0, 90, "last 90 days"), (90, 180, "3 to 6 months ago"), (180, 365, "6 to 12 months ago"))
READ_DAYS = WINDOWS[-1][1]


class EvidenceUnavailable(RuntimeError):
    """The evidence cannot be read safely (no people exclusion, no staff directory): nothing is
    studied, and the reason is the job's status."""


@dataclass
class Person:
    oid: str
    name: str
    email: Optional[str]
    manager_email: Optional[str] = None
    manager_oid: Optional[str] = None
    title: Optional[str] = None      # shown to the model as what the directory says, never used
    forms: list[tuple[str, str]] = field(default_factory=list)   # (form, basis)


def _band(day: Optional[str], today: date) -> Optional[str]:
    """The window a date falls in ("90", "180", "365"), or None outside them; a date ahead of
    today counts in the newest band (a due date)."""
    if not day:
        return None
    try:
        d = date.fromisoformat(str(day)[:10])
    except ValueError:
        return None
    back = (today - d).days
    for _lo, hi, _words in WINDOWS:
        if back < hi:
            return str(hi)
    return None


def directory(rows: Iterable[Mapping[str, Any]], guard: Any) -> tuple[list[Person], dict[str, int]]:
    """Active staff with an object id, each with their identity forms; the excluded people are
    left out and never studied (counted). A guard that cannot decide raises
    ``EvidenceUnavailable``: nobody is studied rather than someone excluded."""
    if guard is None or getattr(guard, "unavailable", "absent"):
        raise EvidenceUnavailable("people_exclusion_unavailable")
    rows = [dict(r) for r in rows]
    by_email = {str(r.get("email") or "").strip().lower(): r for r in rows if r.get("email")}
    people: list[Person] = []
    skipped = Counter()
    for r in rows:
        oid = str(r.get("person_id") or "").strip().lower()
        if not oid:
            skipped["no_object_id"] += 1
            continue
        if not r.get("active"):
            skipped["inactive"] += 1
            continue
        try:
            excluded = bool(guard.is_excluded(oid))
        except Exception:  # noqa: BLE001 - undecidable: never studied
            excluded = True
        email = str(r.get("email") or "").strip().lower() or None
        if not excluded and email:
            try:
                excluded = bool(guard.decides(email) and guard.is_excluded(email))
            except Exception:  # noqa: BLE001
                excluded = True
        if excluded:
            skipped["excluded"] += 1
            continue
        mgr_email = str(r.get("manager_email") or "").strip().lower() or None
        mgr = by_email.get(mgr_email or "")
        people.append(Person(oid=oid, name=str(r.get("name") or "").strip(), email=email,
                             manager_email=mgr_email,
                             manager_oid=(str(mgr.get("person_id") or "").lower() or None)
                             if mgr else None, title=r.get("title") or None))
    _forms(people)
    return people, dict(skipped)


def _forms(people: list[Person]) -> None:
    """Each person's identity forms and the basis of each; a form more than one person has
    says who else has it."""
    raw: dict[str, list[tuple[Person, str]]] = defaultdict(list)
    for p in people:
        cands = [(p.oid, "object id")]
        if p.email:
            cands += [(p.email, "address"), (p.email.split("@", 1)[0], "mailbox name")]
        if p.name:
            cands.append((p.name.lower(), "full name"))
            first = p.name.split()[0].lower()
            if first and first != p.name.lower():
                cands.append((first, "first name"))
        mine: dict[str, list[str]] = {}
        for form, basis in cands:
            form = form.strip()
            if form:
                mine.setdefault(form, []).append(basis)
        for form, kinds in mine.items():
            raw[form].append((p, " and ".join(kinds)))
    for form, holders in raw.items():
        for p, basis in holders:
            others = sorted({h.name for h, _ in holders if h is not p})
            p.forms.append((form, basis if not others
                            else f"{basis}, also {', '.join(others)}'s"))


# ---------------------------------------------------------------------------- SQL

RECORDS_SQL = """
WITH f(form, person, basis) AS (
  SELECT * FROM unnest(%(forms)s::text[], %(persons)s::text[], %(bases)s::text[]))
SELECT f.person, f.basis, r.type, kv.key, lower(btrim(kv.value)) AS value, r.record_date,
       r.handle, r.label, r.access_class, ac.rec_marks, cc.marks ->> kv.key AS col_marks,
       greatest(r.first_seen, r.changed_at) AS touched
FROM biz.records r
CROSS JOIN LATERAL jsonb_each_text(CASE WHEN jsonb_typeof(r.fields) = 'object'
                                        THEN r.fields ELSE '{}'::jsonb END) kv
JOIN f ON f.form = lower(btrim(kv.value))
LEFT JOIN biz.access_classes ac ON ac.id = r.access_class
LEFT JOIN biz.col_classes cc ON cc.id = r.col_class
WHERE r.record_date >= %(since)s
  AND (%(touched)s::text IS NULL OR greatest(r.first_seen, r.changed_at) >= %(touched)s::text)
"""

MAIL_SQL = """
SELECT e.handle, e.thread, e.subject, coalesce(e.sent_at, e.received_at) AS at,
       lower(e.sender) = %(email)s AS sent, lower(e.sender) AS sender, e.sender_domain,
       e.to_addresses, e.cc_addresses, e.customers, e.suppliers, e.is_bulk,
       e.audience_keys, e.rec_marks, e.col_marks, e.excluded
FROM biz.emails e
WHERE e.mailbox = %(oid)s AND e.received_at >= %(since_ts)s
"""

# the message tables with their comms columns opened (``comms.relation``: the tables themselves
# while the switch is off; a statement made at import, the switch is set before a process starts)
from operating.crypto import comms as _comms  # noqa: E402
MAIL_SQL = MAIL_SQL.replace("FROM biz.emails e", f"FROM {_comms.relation('emails')} e")

READINGS_SQL = """
SELECT r.source, r.thread_key, r.said_at, r.from_side, r.needs_act, r.actor_person,
       r.sender_person, r.act, r.act_class, r.promise, r.waiting_on, r.counterpart, r.summary,
       c.handle, c.audience_keys, c.rec_marks, c.col_marks, c.excluded
FROM assist.card_readings r
LEFT JOIN LATERAL (
  SELECT u.* FROM (
    SELECT e.handle, e.audience_keys, e.rec_marks, e.col_marks, e.excluded
    FROM biz.emails e WHERE r.source = 'emails' AND e.handle = ANY(r.handles)
    UNION ALL
    SELECT t.handle, t.audience_keys, t.rec_marks, t.col_marks, t.excluded
    FROM biz.teams_messages t WHERE r.source = 'teams_messages' AND t.handle = ANY(r.handles)
  ) u ORDER BY (u.handle LIKE %(own_copy)s) DESC LIMIT 1) c ON true
WHERE (r.actor_person = %(oid)s OR r.sender_person = %(oid)s) AND r.said_at >= %(since_ts)s
"""

TEAMS_SQL = """
SELECT t.handle, t.chat, t.chat_topic, t.chat_type, t.members, t.member_ids,
       t.created_at AS at,
       t.audience_keys, t.rec_marks, t.col_marks, t.excluded
FROM biz.teams_messages t
WHERE t.sender LIKE %(oid_like)s AND t.sender LIKE '{%%' AND (t.sender::jsonb ->> 'id') = %(oid)s
  AND t.created_at >= %(since_ts)s
"""
TEAMS_SQL = TEAMS_SQL.replace("FROM biz.teams_messages t",
                              f"FROM {_comms.relation('teams_messages')} t")

MEETINGS_SQL = """
SELECT m.handle, m.subject, m.organizer, m.attendees, m.start_at AS at, m.is_organizer,
       m.audience_keys, m.excluded
FROM biz.meetings m
WHERE m.mailbox = %(oid)s AND m.start_at >= %(since_ts)s
"""
MEETINGS_SQL = MEETINGS_SQL.replace("FROM biz.meetings m", f"FROM {_comms.relation('meetings')} m")

APPROVALS_SQL = """
SELECT i.handle, i.access_class, ac.rec_marks, cc.marks AS col_marks, i.updated_at AS at,
       lower(i.fields ->> 'requested_by') AS asked_by, lower(i.fields ->> 'decided_by') AS decided_by,
       i.fields ->> 'status' AS status, i.title
FROM biz.mission_control_items i
LEFT JOIN biz.access_classes ac ON ac.id = i.access_class
LEFT JOIN biz.col_classes cc ON cc.id = i.col_class
WHERE i.item_kind = 'approval' AND i.updated_at >= %(since_ts)s
  AND (lower(i.fields ->> 'requested_by') = ANY(%(keys)s)
       OR lower(i.fields ->> 'decided_by') = ANY(%(keys)s))
"""

TASKS_SQL = """
SELECT i.handle, i.access_class, ac.rec_marks, cc.marks AS col_marks, i.updated_at AS at,
       lower(i.owner) AS made_by,
       string_to_array(lower(replace(coalesce(i.assigned_to, ''), ' ', '')), ',') AS sent_to,
       i.item_kind, i.title
FROM biz.mission_control_items i
LEFT JOIN biz.access_classes ac ON ac.id = i.access_class
LEFT JOIN biz.col_classes cc ON cc.id = i.col_class
WHERE i.item_kind IN ('planner_task', 'task') AND coalesce(i.assigned_to, '') <> ''
  AND i.updated_at >= %(since_ts)s
  AND (lower(i.owner) = ANY(%(keys)s)
       OR string_to_array(lower(replace(i.assigned_to, ' ', '')), ',') && %(keys)s::text[])
"""

PARTY_SQL = """
SELECT handle, name FROM biz.customers WHERE handle = ANY(%(handles)s)
UNION ALL SELECT handle, name FROM biz.suppliers WHERE handle = ANY(%(handles)s)
"""

def _marks(*values: Any) -> Optional[set[str]]:
    """The markings in a row's mark columns (text arrays of JSON lists, JSON maps of JSON
    lists, or plain names), as one set; None when one cannot be read (unknown: every marking)."""
    out: set[str] = set()
    for v in values:
        if v is None or v == "" or v == [] or v == {}:
            continue
        items = v.values() if isinstance(v, Mapping) else v if isinstance(v, (list, tuple)) \
            else [v]
        for item in items:
            if item is None:
                continue
            if isinstance(item, (list, tuple)):
                out |= {str(x) for x in item}
                continue
            text = str(item).strip()
            if not text or text == "[]":
                continue
            if text.startswith("[") or text.startswith("{"):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    return None
                got = _marks(parsed)
                if got is None:
                    return None
                out |= got
            else:
                out.add(text)
    return out


def _access_sig(row: Mapping[str, Any]) -> str:
    """What decides who may open an item: its access class, or its audiences and marks."""
    if row.get("access_class") is not None:
        return f"class:{row['access_class']}"
    aud = sorted(str(a) for a in row.get("audience_keys") or ())
    return "aud:" + json.dumps([aud, str(row.get("rec_marks")), str(row.get("col_marks"))])


class Group:
    """One piece of evidence: a description, counts by window, the newest date, what it is
    about (counted, complete), one handle per access and the markings it read."""

    def __init__(self, kind: str, what: str, basis: Optional[str] = None) -> None:
        self.kind, self.what, self.basis = kind, what, basis
        self.counts: Counter = Counter()
        self.newest: Optional[str] = None
        self.oldest: Optional[str] = None
        self.newest_touch: Optional[str] = None
        self.about: Counter = Counter()
        self.lines: list[tuple[Any, str]] = []   # (sort key, line) the model reads, highest first
        self.by_access: dict[str, str] = {}
        self.marks: Optional[set[str]] = set()
        self.withheld = 0

    def add(self, row: Mapping[str, Any], day: Optional[str], band: Optional[str],
            handle: Optional[str], marks: Optional[set[str]], line: Optional[str] = None,
            about: Iterable[str] = (), touched: Optional[str] = None,
            sort: Any = None) -> None:
        if band is None:
            return
        self.counts[band] += 1
        if day and (self.newest is None or day > self.newest):
            self.newest = day
        if day and (self.oldest is None or day < self.oldest):
            self.oldest = day
        if touched and (self.newest_touch is None or touched > self.newest_touch):
            self.newest_touch = touched
        self.about.update(a for a in about if a)
        if line:
            self.lines.append((sort if sort is not None else day or "",
                               line if sort is not None else f"{(day or '')[:10]} {line}"))
        if handle:
            self.by_access.setdefault(_access_sig(row), handle)
        if self.marks is not None:
            self.marks = None if marks is None else self.marks | marks

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def as_dict(self, eid: str, line_budget: int) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": eid, "kind": self.kind, "what": self.what,
            "counts": {w: self.counts.get(str(hi), 0) for _, hi, w in WINDOWS},
            "oldest": self.oldest, "newest": self.newest}
        if self.basis:
            out["basis"] = self.basis
        if self.about:
            out["about"] = "; ".join(f"{k} {n}" for k, n in self.about.most_common())
        if self.lines:
            lines = sorted(self.lines, reverse=True)
            shown, used = [], 0
            for _key, line in lines:
                if used + len(line) > line_budget and shown:
                    break
                shown.append(line)
                used += len(line)
            out["items"] = shown
            if len(shown) < len(lines):
                out["items_shown"] = f"{len(shown)} of {len(lines)}, in the order above"
        if self.withheld:
            out["withheld"] = self.withheld
        return out

    def citation(self) -> dict[str, Any]:
        """What a note citing this evidence keeps: its words, counts, handles and markings."""
        return {"kind": self.kind, "what": self.what, "basis": self.basis,
                "counts": {w: self.counts.get(str(hi), 0) for _, hi, w in WINDOWS},
                "oldest": self.oldest, "newest": self.newest,
                "handles": sorted(self.by_access.values()),
                "markings": None if self.marks is None else sorted(self.marks)}


@dataclass
class Evidence:
    person: Person
    groups: dict[str, Group]
    read_at: str
    since: str
    withheld: dict[str, int]

    def total(self) -> int:
        return sum(g.total for g in self.groups.values())

    def for_model(self, budget_chars: int) -> list[dict[str, Any]]:
        """Every group, largest first; each group's item lines share ``budget_chars`` in
        proportion to its size, and each says how many it shows."""
        ordered = sorted(self.groups.items(), key=lambda kv: (-kv[1].total, kv[0]))
        lines = sum(len(g.lines) for _, g in ordered) or 1
        return [g.as_dict(eid, max(400, budget_chars * len(g.lines) // lines))
                for eid, g in ordered]


def _today(now: Optional[datetime]) -> date:
    return (now or datetime.now(timezone.utc)).date()


def gather(conn: Any, people: Sequence[Person], *, now: Optional[datetime] = None,
           guard: Any = None, clean_handle: Any = None,
           since: Optional[datetime] = None) -> dict[str, Evidence]:
    """Every person's evidence (``Evidence`` by object id), read with ``conn`` (a read-only
    connection to the standby). ``clean_handle(handle, guard)``: a handle naming an excluded
    person is dropped and counted. ``since``: only activity after it (messages said, records
    first seen or changed), the nightly delta; else all of ``READ_DAYS``."""
    today = _today(now)
    window_ts = datetime.combine(today - timedelta(days=READ_DAYS), datetime.min.time(),
                                 tzinfo=timezone.utc)
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    since_ts = max(window_ts, since) if since is not None else window_ts
    touched = since.astimezone(timezone.utc).isoformat() if since is not None else None
    read_at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    by_oid = {p.oid: p for p in people}
    groups: dict[str, dict[str, Group]] = {p.oid: {} for p in people}
    withheld: dict[str, Counter] = {p.oid: Counter() for p in people}

    def ok_handle(h: Optional[str], oid: str, why: str) -> Optional[str]:
        if not h:
            return None
        if clean_handle is None:
            return h
        kept = clean_handle(h, guard)
        if kept is None:
            withheld[oid][why] += 1
        return kept

    def group(oid: str, key: str, kind: str, what: str, basis: Optional[str] = None) -> Group:
        g = groups[oid].get(key)
        if g is None:
            g = groups[oid][key] = Group(kind, what, basis)
        return g

    # records: one read for everyone
    forms, persons, bases = [], [], []
    for p in people:
        for form, basis in p.forms:
            forms.append(form)
            persons.append(p.oid)
            bases.append(basis)
    with conn.cursor() as cur:
        cur.execute(RECORDS_SQL, {"forms": forms, "persons": persons, "bases": bases,
                                  "since": window_ts.date().isoformat(), "touched": touched})
        cols = [d[0] for d in cur.description]
        for raw in cur.fetchall():
            row = dict(zip(cols, raw))
            oid = row["person"]
            handle = ok_handle(row["handle"], oid, "record_names_excluded_person")
            if handle is None:
                continue
            day = str(row["record_date"] or "")[:10] or None
            key = f"rec|{row['type']}|{row['key']}|{row['value']}"
            g = group(oid, key, "records",
                      f"{row['type']} records whose {row['key']} is '{row['value']}'",
                      row["basis"])
            g.add(row, day, _band(day, today), handle, _marks(row["rec_marks"], row["col_marks"]),
                  line=str(row["label"] or "").strip() or None,
                  touched=str(row["touched"] or "")[:19] or None)

    names = _party_names(conn, people, since_ts)
    staff_names = {p.email: p.name for p in people if p.email}
    _authority(conn, people, groups, withheld, today, since_ts, ok_handle, group)
    for p in people:
        _mail(conn, p, groups[p.oid], withheld[p.oid], today, since_ts, names, staff_names,
              ok_handle, group)
        _readings(conn, p, by_oid, withheld[p.oid], today, since_ts, ok_handle, group)
        _teams(conn, p, withheld[p.oid], today, since_ts, ok_handle, group)
        _meetings(conn, p, withheld[p.oid], today, since_ts, staff_names, ok_handle, group)
    return {p.oid: Evidence(p, groups[p.oid], read_at, since_ts.date().isoformat(),
                            dict(withheld[p.oid])) for p in people}


def _party_names(conn: Any, people: Sequence[Person], since_ts: datetime) -> dict[str, str]:
    """Customer and supplier names by handle for every party the people's mail names."""
    oids = [p.oid for p in people]
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT unnest(customers || suppliers) FROM biz.emails "
                    "WHERE mailbox = ANY(%(oids)s) AND received_at >= %(since_ts)s "
                    "AND excluded = false", {"oids": oids, "since_ts": since_ts})
        handles = [r[0] for r in cur.fetchall() if r[0]]
        if not handles:
            return {}
        cur.execute(PARTY_SQL, {"handles": handles})
        return {h: n for h, n in cur.fetchall() if n}


def _skip_message(row: Mapping[str, Any], counts: Counter) -> bool:
    """A message naming an excluded person, or not yet decided, is never learned from."""
    if row.get("excluded") is not False:
        counts["message_excluded_or_undecided"] += 1
        return True
    return False


def _mail(conn: Any, p: Person, groups: dict[str, Group], withheld: Counter, today: date,
          since_ts: datetime, names: Mapping[str, str], staff_names: Mapping[str, str],
          ok_handle: Any, group: Any) -> None:
    if not p.email:
        return
    with conn.cursor() as cur:
        cur.execute(MAIL_SQL, {"oid": p.oid, "email": p.email, "since_ts": since_ts})
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    threads: dict[str, dict[str, Any]] = {}
    for row in rows:
        if _skip_message(row, withheld):
            continue
        handle = ok_handle(row["handle"], p.oid, "message_names_excluded_person")
        if handle is None:
            continue
        day = row["at"].date().isoformat() if row["at"] else None
        band = _band(day, today)
        if band is None:
            continue
        marks = _marks(row["rec_marks"], row["col_marks"])
        parties = [names.get(h, "") for h in [*(row["customers"] or ()), *(row["suppliers"] or ())]]
        subject = str(row["subject"] or "").strip()
        if row["sent"]:
            people = [staff_names.get(a.lower(), "") for a in [*(row["to_addresses"] or ()),
                                                              *(row["cc_addresses"] or ())]]
            outside = sorted({a.split("@", 1)[-1].lower() for a in (row["to_addresses"] or ())
                              if a.lower() not in staff_names and "@" in a})
            g = group(p.oid, "mail_sent", "mail_sent", "mail they sent (their mailbox)")
            g.add(row, day, band, handle, marks, line=subject or None,
                  about=[*parties, *people, *outside])
            who = "them"
        else:
            sender = row["sender"] or ""
            who = staff_names.get(sender) or sender.split("@", 1)[-1]
            g = group(p.oid, "mail_received", "mail_received",
                      "mail they received (their mailbox)")
            g.add(row, day, band, handle, marks,
                  line=None if row["is_bulk"] else (subject or None),
                  about=[*parties, who if not row["is_bulk"] else "bulk senders"])
        if row["thread"] and not row["is_bulk"]:
            t = threads.setdefault(row["thread"], {"rows": [], "from": Counter(),
                                                   "subject": subject, "newest": day})
            t["rows"].append((row, day, band, handle, marks))
            t["from"][who] += 1
            t["newest"] = max(t["newest"] or "", day or "")
    # the threads they took part in with a reply: how long each went back and forth
    for t in threads.values():
        if t["from"].get("them", 0) == 0 or sum(t["from"].values()) < 2:
            continue
        g = group(p.oid, "threads", "threads",
                  "mail threads they wrote in that had replies (their mailbox), longest first")
        n = sum(t["from"].values())
        sides = ", ".join(f"{k} {v}" for k, v in t["from"].most_common())
        for i, (row, day, band, handle, marks) in enumerate(t["rows"]):
            g.add(row, day, band, handle, marks,
                  line=f"'{t['subject']}': {n} messages ({sides}), last {t['newest']}"
                  if i == 0 else None, sort=(n, t["newest"] or ""))


def _readings(conn: Any, p: Person, by_oid: Mapping[str, Person], withheld: Counter,
              today: date, since_ts: datetime, ok_handle: Any, group: Any) -> None:
    own_copy = f"graph-mail://{p.oid}/%"
    with conn.cursor() as cur:
        cur.execute(READINGS_SQL, {"oid": p.oid, "since_ts": since_ts, "own_copy": own_copy})
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for row in rows:
        if row["handle"] is None:
            withheld["reading_message_not_found"] += 1
            continue
        if _skip_message(row, withheld):
            continue
        handle = ok_handle(row["handle"], p.oid, "message_names_excluded_person")
        if handle is None:
            continue
        day = row["said_at"].date().isoformat() if row["said_at"] else None
        asked_of = row["actor_person"] == p.oid and row["needs_act"]
        asking = row["sender_person"] == p.oid
        if row["act_class"] == "decide":
            # who asks whom to decide: one input to who decides what, and for whom
            if asked_of:
                _tally(group(p.oid, "decide_asked_of", "decide_asked_of",
                             "messages asking them to decide something, by who asked"),
                       row, day, today, handle, _marks(row["rec_marks"], row["col_marks"]),
                       _who(by_oid.get(str(row["sender_person"] or ""))))
            if asking and row["actor_person"] and row["actor_person"] != p.oid:
                _tally(group(p.oid, "decide_asking", "decide_asking",
                             "messages they sent asking someone to decide, by whom"),
                       row, day, today, handle, _marks(row["rec_marks"], row["col_marks"]),
                       _who(by_oid.get(str(row["actor_person"] or ""))))
        other = by_oid.get(str(row["sender_person"] if asked_of else row["actor_person"] or ""))
        bits = [b for b in (row["act"] and f"act: {row['act']}",
                            row["waiting_on"] and f"waiting on: {row['waiting_on']}",
                            row["promise"] and f"promise: {row['promise']}",
                            row["summary"]) if b]
        line = " | ".join(str(b) for b in bits)
        about = [row["counterpart"] or "", other.name if other else ""]
        if asked_of:
            g = group(p.oid, "asked_of", "asked_of",
                      "messages that ask them to act (each message's reading)")
            g.add(row, day, _band(day, today), handle, _marks(row["rec_marks"], row["col_marks"]),
                  line=line or None, about=about)
        if asking:
            g = group(p.oid, "asking", "asking",
                      "messages they sent, as read (what they ask, chase or promise)")
            g.add(row, day, _band(day, today), handle, _marks(row["rec_marks"], row["col_marks"]),
                  line=line or None, about=about)


def _who(p: Optional[Person]) -> str:
    return p.name if p is not None else "someone not among the staff studied"


def _tally(g: Group, row: Mapping[str, Any], day: Optional[str], today: date,
           handle: Optional[str], marks: Optional[set[str]], *counterparts: str) -> None:
    """Count one item in ``g`` and against each counterpart; the group's lines say, per
    counterpart, how many of its items name them ("Vince Hunt: 35 of 38")."""
    band = _band(day, today)
    if band is None:
        return
    g.add(row, day, band, handle, marks)
    tally = g.__dict__.setdefault("tally", Counter())
    for c in dict.fromkeys(counterparts or ("nobody named",)):
        tally[c] += 1   # once per item: "n of total" never passes the total
    g.lines = [((n, c), f"{c}: {n} of {g.total}") for c, n in tally.items()]


def _authority(conn: Any, people: Sequence[Person], groups: Mapping[str, dict[str, Group]],
               withheld: Mapping[str, Counter], today: date, since_ts: datetime,
               ok_handle: Any, group: Any) -> None:
    """Who decides and who gives whom work, from approvals and tasks (module doc). A person
    is matched by object id or address; a bare mailbox name only when one studied person
    has it (else it names nobody studied, and says so)."""
    by_key: dict[str, Optional[Person]] = {}
    for p in people:
        by_key[p.oid] = p
        if p.email:
            by_key[p.email] = p
            local = p.email.split("@", 1)[0]
            by_key[local] = None if local in by_key and by_key[local] is not p else p
    keys = [k for k, v in by_key.items() if v is not None]

    def person(key: Any) -> Optional[Person]:
        return by_key.get(str(key or "").strip().lower()) or None
    with conn.cursor() as cur:
        cur.execute(APPROVALS_SQL, {"keys": keys, "since_ts": since_ts})
        cols = [d[0] for d in cur.description]
        approvals = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.execute(TASKS_SQL, {"keys": keys, "since_ts": since_ts})
        cols = [d[0] for d in cur.description]
        tasks = [dict(zip(cols, r)) for r in cur.fetchall()]
    for row in approvals:
        day = row["at"].date().isoformat() if row["at"] else None
        marks = _marks(row["rec_marks"], row["col_marks"])
        asked, decided = person(row["asked_by"]), person(row["decided_by"])
        if asked is not None:
            handle = ok_handle(row["handle"], asked.oid, "approval_names_excluded_person")
            if handle is not None:
                said = ("themselves" if decided is asked else _who(decided)
                        if row["decided_by"] else "not decided yet")
                _tally(group(asked.oid, "approvals_asked", "approvals_asked",
                             "Mission Control approvals they asked for, by who decided"),
                       row, day, today, handle, marks, said)
        if decided is not None and decided is not asked:
            handle = ok_handle(row["handle"], decided.oid, "approval_names_excluded_person")
            if handle is not None:
                _tally(group(decided.oid, "approvals_decided", "approvals_decided",
                             "Mission Control approvals they decided, by who asked"),
                       row, day, today, handle, marks, _who(asked))
    for row in tasks:
        day = row["at"].date().isoformat() if row["at"] else None
        marks = _marks(row["rec_marks"], row["col_marks"])
        maker = person(row["made_by"])
        to = [x for x in (row["sent_to"] or ()) if x]
        others = [person(x) for x in to]
        if maker is not None and any(o is not maker for o in others):
            handle = ok_handle(row["handle"], maker.oid, "task_names_excluded_person")
            if handle is not None:
                _tally(group(maker.oid, "tasks_given", "tasks_given",
                             "tasks they made for others (Planner, Mission Control), by whom"),
                       row, day, today, handle, marks,
                       *[_who(o) for o in others if o is not maker])
        for o in {id(o): o for o in others if o is not None and o is not maker}.values():
            handle = ok_handle(row["handle"], o.oid, "task_names_excluded_person")
            if handle is not None:
                _tally(group(o.oid, "tasks_received", "tasks_received",
                             "tasks others made for them (Planner, Mission Control), by whom"),
                       row, day, today, handle, marks, _who(maker))


def _teams(conn: Any, p: Person, withheld: Counter, today: date, since_ts: datetime,
           ok_handle: Any, group: Any) -> None:
    with conn.cursor() as cur:
        cur.execute(TEAMS_SQL, {"oid": p.oid, "oid_like": f"%{p.oid}%", "since_ts": since_ts})
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    chats: dict[str, list[Any]] = {}
    for row in rows:
        if _skip_message(row, withheld):
            continue
        handle = ok_handle(row["handle"], p.oid, "message_names_excluded_person")
        if handle is None:
            continue
        day = row["at"].date().isoformat() if row["at"] else None
        if _band(day, today) is None:
            continue
        topic = str(row["chat_topic"] or "").strip()
        others = [str(n) for n, i in zip(row["members"] or (), row["member_ids"] or ())
                  if str(i).lower() != p.oid and n]
        chat = (f"'{topic}'" if topic else
                f"{row['chat_type'] or 'chat'} with {', '.join(others) or 'nobody named'}")
        chats.setdefault(row["chat"], [chat, 0, ""])
        chats[row["chat"]][1] += 1
        chats[row["chat"]][2] = max(chats[row["chat"]][2], day or "")
        g = group(p.oid, "teams", "teams", "Teams messages they sent, by chat")
        g.add(row, day, _band(day, today), handle, _marks(row["rec_marks"], row["col_marks"]))
    g = group(p.oid, "teams", "teams", "Teams messages they sent, by chat") if chats else None
    for name, n, newest in chats.values():
        g.lines.append(((n, newest), f"{name}: {n} messages, last {newest}"))


def _meetings(conn: Any, p: Person, withheld: Counter, today: date, since_ts: datetime,
              staff_names: Mapping[str, str], ok_handle: Any, group: Any) -> None:
    with conn.cursor() as cur:
        cur.execute(MEETINGS_SQL, {"oid": p.oid, "since_ts": since_ts})
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for row in rows:
        if _skip_message(row, withheld):
            continue
        handle = ok_handle(row["handle"], p.oid, "meeting_names_excluded_person")
        if handle is None:
            continue
        day = row["at"].date().isoformat() if row["at"] else None
        others = [staff_names.get(str(a).lower()) or str(a).split("@", 1)[-1]
                  for a in row["attendees"] or () if str(a).lower() != (p.email or "")]
        g = group(p.oid, "meetings", "meetings", "meetings on their calendar")
        g.add(row, day, _band(day, today), handle, _marks(),
              line=str(row["subject"] or "").strip() or None, about=others)
        if row.get("is_organizer"):
            _tally(group(p.oid, "meetings_organised", "meetings_organised",
                         "meetings they organised, by who attended"),
                   row, day, today, handle, _marks(), *others)
        elif row.get("organizer"):
            org = str(row["organizer"]).lower()
            _tally(group(p.oid, "meetings_organised_by", "meetings_organised_by",
                         "meetings others organised that they were in, by organiser"),
                   row, day, today, handle, _marks(),
                   staff_names.get(org) or org.split("@", 1)[-1])


COUNTS_SQL = """
WITH p(oid, email) AS (SELECT * FROM unnest(%(oids)s::text[], %(emails)s::text[]))
SELECT p.oid, 'mail_sent' AS kind,
       count(*) FILTER (WHERE e.received_at >= %(d90)s), count(*)
FROM p JOIN biz.emails e ON e.mailbox = p.oid AND e.received_at >= %(since)s
WHERE e.excluded = false AND lower(e.sender) = p.email GROUP BY 1
UNION ALL
SELECT p.oid, 'mail_received', count(*) FILTER (WHERE e.received_at >= %(d90)s), count(*)
FROM p JOIN biz.emails e ON e.mailbox = p.oid AND e.received_at >= %(since)s
WHERE e.excluded = false AND lower(e.sender) IS DISTINCT FROM p.email GROUP BY 1
UNION ALL
SELECT r.actor_person, 'asked_of', count(*) FILTER (WHERE r.said_at >= %(d90)s), count(*)
FROM assist.card_readings r WHERE r.actor_person = ANY(%(oids)s) AND r.needs_act
  AND r.said_at >= %(since)s GROUP BY 1
UNION ALL
SELECT r.sender_person, 'asking', count(*) FILTER (WHERE r.said_at >= %(d90)s), count(*)
FROM assist.card_readings r WHERE r.sender_person = ANY(%(oids)s) AND r.said_at >= %(since)s
GROUP BY 1
UNION ALL
SELECT t.sender::jsonb ->> 'id', 'teams', count(*) FILTER (WHERE t.created_at >= %(d90)s),
       count(*)
FROM biz.teams_messages t WHERE t.created_at >= %(since)s AND t.excluded = false
  AND t.sender LIKE '{%%' AND (t.sender::jsonb ->> 'id') = ANY(%(oids)s) GROUP BY 1
"""


def counts(conn: Any, people: Sequence[Person], *, now: Optional[datetime] = None
           ) -> list[dict[str, Any]]:
    """Each person's activity counted (last 90 days and all of ``READ_DAYS``), by kind, with no
    model and no text: the first run's figures for the people it did not study. Mail naming an
    excluded person is not counted (the read itself is the same as ``gather``'s)."""
    today = _today(now)
    since = datetime.combine(today - timedelta(days=READ_DAYS), datetime.min.time(),
                             tzinfo=timezone.utc)
    d90 = datetime.combine(today - timedelta(days=90), datetime.min.time(), tzinfo=timezone.utc)
    out: dict[str, dict[str, Any]] = {
        p.oid: {"name": p.name, "oid": p.oid, "last_90_days": {}, f"last_{READ_DAYS}_days": {}}
        for p in people}
    with conn.cursor() as cur:
        cur.execute(COUNTS_SQL, {"oids": [p.oid for p in people],
                                 "emails": [p.email or "" for p in people],
                                 "d90": d90, "since": since})
        for oid, kind, n90, n in cur.fetchall():
            if oid in out:
                out[oid]["last_90_days"][kind] = int(n90)
                out[oid][f"last_{READ_DAYS}_days"][kind] = int(n)
        forms, persons, bases = [], [], []
        for p in people:
            for form, basis in p.forms:
                forms.append(form)
                persons.append(p.oid)
                bases.append(basis)
        cur.execute(f"SELECT person, count(*) FILTER (WHERE record_date >= %(d90)s), count(*) "
                    f"FROM ({RECORDS_SQL}) x GROUP BY 1",
                    {"forms": forms, "persons": persons, "bases": bases,
                     "since": since.date().isoformat(), "touched": None,
                     "d90": d90.date().isoformat()})
        for oid, n90, n in cur.fetchall():
            if oid in out:
                out[oid]["last_90_days"]["records"] = int(n90)
                out[oid][f"last_{READ_DAYS}_days"]["records"] = int(n)
    return list(out.values())
