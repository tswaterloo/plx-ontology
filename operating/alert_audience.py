"""Who an alert may concern, as data (``operating.alert_judge``, part 3): the company's people
with the ids the model names them by, the RACI activities with who holds each role, the staff a
record names (the people map's identity forms and comparison, ``people_evidence``) and the
staff on the mail threads naming it (``biz.emails.records`` by version-free record key, then
those threads); and the permission check every audience passes (``may_read``). Nothing here
decides who an alert concerns: the model chooses among these people."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import Any, Iterable, Mapping, Optional, Sequence

from . import org_raci
from . import record_handles

LOG = logging.getLogger("operating.alert_judge")

# a message whose people may make someone "involved": never one naming an excluded person
# and only one marked for AI; a NULL in either fails closed (the predicate is NULL)
SHOWABLE = "(e.excluded IS FALSE AND e.ai_ok IS TRUE)"


def _s() -> str:
    from operating.pg import business_views as bv
    return bv.SCHEMA


def may_read(door: Any, access: Iterable[int], col_needs: Iterable[int]) -> bool:
    """Whether a person's door may read an alert resting on records of these access classes
    and showing these column classes (what ``alerts.read`` re-checks). A door that is not
    authorized or cannot say what it allows reads nothing (fail closed)."""
    allowed = getattr(door, "allowed_classes", None)
    cols = getattr(door, "allowed_col_classes", None)
    if door is None or not getattr(door, "authorized", False) or allowed is None or cols is None:
        return False
    return all(int(a) in allowed for a in access) and all(int(c) in cols for c in col_needs)


# --------------------------------------------------------------------------- people
@dataclass
class Person:
    email: str
    oid: str
    name: str
    title: str = ""
    department: str = ""
    pid: str = ""                  # the id the model sees (P1, P2 ...)
    manager: str = ""              # whom they report to (address; the org chart)


def people_from(conn: Any, spec: str) -> tuple[list[Person], list[str]]:
    """Who may be in an audience, from ``PLX_ALERT_JUDGE_PEOPLE``: addresses or ``all``;
    returns (people with their model ids, addresses not found among active staff)."""
    rows = conn.execute(f"SELECT lower(email), lower(person_id), name, title, department, "
                        f"lower(manager_email) FROM {_s()}.staff WHERE active AND email IS NOT "
                        "NULL AND person_id IS NOT NULL ORDER BY lower(email)").fetchall()
    staff = {e: Person(e, o, n or "", t or "", d or "", manager=m or "")
             for e, o, n, t, d, m in rows if e and o}
    wanted = [s.strip().lower() for s in (spec or "").split(",") if s.strip()]
    if wanted == ["all"]:
        got, unknown = list(staff.values()), []
    else:
        got = [staff[w] for w in dict.fromkeys(wanted) if w in staff]
        unknown = [w for w in wanted if w not in staff]
    for i, p in enumerate(got, 1):
        p.pid = f"P{i}"
    return got, unknown


def directory_block(people: Sequence[Person]) -> str:
    """The people the model may name, each by id, with whom each reports to (the org chart),
    fenced as data."""
    pid = {p.email: p.pid for p in people}
    return org_raci.fenced(["The company's people (the ids you may name):"] + [
        f"[{p.pid}] {p.name or p.email}" + (f", {p.title}" if p.title else "")
        + (f" ({p.department})" if p.department else "")
        + (f", reports to {pid[p.manager]}" if p.manager in pid else "") for p in people])


def raci_block(matrix: Optional[org_raci.Matrix], said: str,
               people: Sequence[Person]) -> tuple[str, dict[str, set[str]]]:
    """The RACI activities with who holds each role (by the ids above), fenced as data, and
    per activity the people holding a role in it (by address): whom an alert on that
    activity may concern."""
    if matrix is None:
        return f"The company's RACI activities: none ({said or 'not loaded'}).", {}
    by_oid = {p.oid: p for p in people}
    holders: dict[str, set[str]] = {}
    lines = [f"The company's activities ({matrix.cite()}; R {org_raci.MEANING['r']}, A "
             f"{org_raci.MEANING['a']}, C {org_raci.MEANING['c']}, I {org_raci.MEANING['i']}):"]
    for r in matrix.rows:
        cells = []
        for f in org_raci.ROLES:
            cell = r.cells[f]
            if not cell.text:
                continue
            named = [by_oid[str(h.key).lower()] for h in cell.people
                     if h.key and str(h.key).lower() in by_oid]
            holders.setdefault(r.row_key, set()).update(p.email for p in named)
            who = ", ".join(p.pid for p in named) or (
                f"unknown: {cell.unknown}" if cell.unknown else "nobody named")
            cells.append(f"{org_raci.LETTER[f]} {cell.text} ({who})")
        lines.append(f"[{r.row_key}] {r.area} / {r.screen} / {r.action} | "
                     + (" | ".join(cells) or "no roles stated")
                     + f" | {r.status or 'no status'}")
    return org_raci.fenced(lines), holders


class Involvement:
    """Who is actually involved in a record, as data (module docstring, part 3): staff the
    record names (the people map's identity forms and comparison) and staff on the mail
    threads naming it. ``said``: what could not be read (shown to the model and the run)."""

    def __init__(self, conn: Any, people: Sequence[Person]) -> None:
        from operating import people_evidence as pe
        self.conn = conn
        self.people = list(people)
        self.by_email = {p.email: p for p in people}
        self.by_oid = {p.oid: p for p in people}
        ppl = [pe.Person(oid=p.oid, name=p.name, email=p.email) for p in people]
        pe._forms(ppl)
        self.forms: dict[str, list[tuple[Person, str]]] = {}
        for q in ppl:
            for form, basis in q.forms:
                self.forms.setdefault(form, []).append((self.by_oid[q.oid], basis))
        self.said: list[str] = []
        self.not_offered = 0         # involved, but their door may not read the item
        self.role_holders: set[str] = set()   # who holds a role in any RACI activity
        self.threads_barred = 0      # threads naming an excluded person or not for AI: unread

    @staticmethod
    def _text(v: Any) -> str:
        # jsonb_each_text's value, lower(btrim()): the people map's own comparison
        if isinstance(v, (dict, list)):
            v = json.dumps(v, ensure_ascii=False)
        return str(v).strip().lower() if v is not None else ""

    def named(self, seen: Sequence[Any]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for s in seen:
            c = s.change
            for k, v in sorted(c.fields.items()):
                for p, basis in self.forms.get(self._text(v), ()):
                    out.setdefault(p.email, []).append(
                        f"named by {c.type} \"{c.label or c.handle}\" as its {k} ({basis})")
        return out

    def named_rows(self, business: Sequence[Any]) -> dict[str, list[str]]:
        """Staff a business row names (``(reach, row)`` pairs, ``record_business``), by the
        same comparison as ``named``."""
        out: dict[str, list[str]] = {}
        for _reach, row in business:
            for k, v in sorted(row.cols.items()):
                for p, basis in self.forms.get(self._text(v), ()):
                    out.setdefault(p.email, []).append(
                        f"named by its business record in {row.view} as its {k} ({basis})")
        return out

    def threads(self, keys: Sequence[str]) -> dict[str, dict[str, list[str]]]:
        """Per record key, the staff on the mail threads naming it, with how (sender,
        recipient, mailbox). A store whose mail cannot be read says so (``said``)."""
        if not keys:
            return {}
        from operating.crypto import comms
        rel = comms.relation("emails")
        if self.conn.execute(f"SELECT to_regclass('{_s()}.emails')").fetchone()[0] is None:
            self.said.append("no mail table: the people on mail threads are not known")
            return {}
        if not record_handles.keys_function_ready(self.conn):
            self.said.append("the record-key function is missing: mail threads are matched by "
                             "the handle as written (a reloaded record's mail is missed)")
            match, arg = "e.records && %s", None
        else:
            match, arg = f"{record_handles.record_keys_sql('e.records')} && %s", None
        try:
            rows = self.conn.execute(
                f"SELECT e.records, e.thread FROM {rel} e WHERE {match} AND {SHOWABLE}",
                (list(keys),)).fetchall()
            per_thread: dict[str, set[str]] = {}
            for recs, thread in rows:
                if thread:
                    per_thread.setdefault(thread, set()).update(
                        k for k in record_handles.record_keys(recs or ()) if k in keys)
            got = self.conn.execute(
                f"SELECT e.thread, e.mailbox, lower(e.sender), e.to_addresses, e.cc_addresses, "
                f"coalesce({SHOWABLE}, false) FROM {rel} e WHERE e.thread = ANY(%s)",
                (sorted(per_thread),)).fetchall() if per_thread else []
            # a thread holding any message naming an excluded person, or not for AI (or
            # unmarked: NULL), is never read for who is involved (fail closed)
            barred = {t for t, *_rest, ok in got if not ok}
            self.threads_barred += len(barred)
            msgs = [row[:5] for row in got if row[0] not in barred]
        except Exception as exc:  # noqa: BLE001 - said to the model and in the run
            self.said.append(f"the mail threads could not be read ({type(exc).__name__}): "
                             "the people on them are not known this run")
            LOG.warning("alert judge: mail threads unreadable: %s", exc)
            return {}
        out: dict[str, dict[str, list[str]]] = {}
        for thread, mailbox, sender, to, cc in msgs:
            how: dict[str, str] = {}
            p = self.by_oid.get(str(mailbox or "").lower())
            if p:
                how.setdefault(p.email, "it is in their mailbox")
            if sender in self.by_email:
                how[sender] = "sent a message on it"
            for a in (to or ()):
                if str(a).lower() in self.by_email:
                    how.setdefault(str(a).lower(), "received a message on it")
            for a in (cc or ()):
                if str(a).lower() in self.by_email:
                    how.setdefault(str(a).lower(), "was copied on it")
            for key in per_thread.get(thread, ()):
                mine = out.setdefault(key, {})
                for email, what in how.items():
                    mine.setdefault(email, [])
                    if f"on a mail thread about it: {what}" not in mine[email]:
                        mine[email].append(f"on a mail thread about it: {what}")
        return out
