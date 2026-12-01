"""Who does a role's work, derived from what people did (never a list of names): the
autopilot's role owners (``{"roles": {role: [oid]}}``, the file ``autopilot._roles`` reads).

A role is a kind of record (``RULES``: purchasing -> the purchase orders, from BC, the
Portal, FileMaker or Sage; customer service -> the sales orders, from mail not about
invoicing or payment; receivables -> the sales invoices and orders, from mail about
invoicing, collections or remittance (an invoice carries its order's number, so a record
link alone cannot tell the two apart); payables -> the supplier invoices). Over a window,
each person scores on the distinct records of that kind they acted on:

* **sent** (weight 1): mail the person sent to an outside address that names one of the
  records (the store's ``Email.mentions_*`` link), each message counted once however many
  mailboxes hold a copy;
* **addressed** (weight 1/2): outside mail naming one of the records sent To the person;
* **system** (weight 1): a record action the store attributes to the person (an event
  object with qualifier ``actor`` naming the person's id: the per-person system activity
  lands there; none yet).

A person is in the role with at least ``min_records`` records scored and at least
``min_share`` of the role's top score. Every person passes the people exclusion first
(unavailable: ``blocked``, nothing derived; an excluded or undecidable person never
appears, and only their count is reported). The output holds ids and counts, no names,
addresses or message text. Portal user rows that flag a PO contact but carry no address
are counted (``portal_flags_unresolved``) and never joined by guess.

Run (read-only on the store; writes only ``--out``)::

    python3 -m operating.autopilot_roster --store STORE --days 90 --out roles.json
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

from . import autopilot as ap
from . import autopilot_events
from . import autopilot_reading
from . import autopilot_records

AR_WORKFLOWS = ("ar_invoice_send", "ar_collections", "cash_remittance")
# ``workflows`` / ``not_workflows``: a mail counts only when its workflow (``workflows.
# classify`` of its subject and text, side customer) is / is not one of these. Measured
# 2026-11: every mail the store links to a sales invoice also names the order it bills
# (an invoice carries its order's number), so a record link alone made receivables the
# customer-service roster; what the mail is about tells them apart.
RULES = {
    "purchasing": {"record": "PurchaseOrder", "link": "Email.mentions_purchase_order",
                   "portal_flag": ("RelPublicAppUser", "is_po_contact")},
    "customer_service": {"record": "SalesOrder", "link": "Email.mentions_sales_order",
                         "not_workflows": AR_WORKFLOWS},
    "receivables": {"record": ("SalesInvoice", "SalesOrder"),
                    "link": ("Email.mentions_sales_invoice", "Email.mentions_sales_order"),
                    "workflows": AR_WORKFLOWS},
    "payables": {"record": "SupplierInvoice", "link": "Email.mentions_supplier_invoice"},
}
# Roles no record kind names: a person is in one when the conversations they write in (mail
# they sent, their Teams chat messages; ``workflows.classify`` of each message) are about the
# role's workflows, at least ``min_records`` of them and at least ``ACTIVITY_FOCUS`` of all
# the conversations of theirs that ``classify`` names (the owner, who writes about
# everything, is in none by volume alone).
ACTIVITY_RULES = {
    "quality": ("qc_hold_release_internal", "coa_cert_doc_request"),
    "finance": AR_WORKFLOWS + ("ap_supplier_invoice",),
    "production_planning": ("production_materials_internal",),
    "rnd": ("rnd_sample_project",),
}
# Org-chart department and job-title routing rules (``biz.staff`` / org capture): ensures
# operational roles reach the actual department staff (such as QA/QC technicians who work
# on the floor rather than sending high-volume email) while keeping IT/software engineers and
# executives out of operational pools unless explicitly opted in.
_NON_OPERATIONAL_TITLE_RE = re.compile(
    r"\b(?:software(?:\s+engineer|\s+developer)?|developer|programmer|devops|"
    r"systems?\s+engineer|site\s+reliability|sre|data\s+engineer|ml\s+engineer|"
    r"ai\s+engineer|it\s+(?:manager|director|specialist|support|admin(?:istrator)?|engineer|lead)|"
    r"information\s+technology|chief\s+executive|ceo|president|founder|co-founder)\b",
    re.IGNORECASE,
)
_NON_OPERATIONAL_DEPT_RE = re.compile(
    r"^(?:it|information\s+technology|software|engineering|executive|exec)$",
    re.IGNORECASE,
)
DEPARTMENT_RULES: dict[str, tuple[re.Pattern[str], re.Pattern[str]]] = {
    "quality": (
        re.compile(r"\b(?:qa\s*/\s*qc|qa|qc|quality(?:\s+(?:assurance|control))?|regulatory)\b", re.I),
        re.compile(r"\b(?:qa\s*/\s*qc|qa|qc|quality(?:\s+(?:assurance|control|manager|tech(?:nician)?|inspector|specialist|coordinator|analyst))?|regulatory)\b", re.I),
    ),
    "purchasing": (
        re.compile(r"\b(?:purchasing|procurement|supply\s+chain|sourcing)\b", re.I),
        re.compile(r"\b(?:buyer|purchas(?:er|ing)|procurement|supply\s+chain|sourcing|materials?\s+buyer)\b", re.I),
    ),
    "finance": (
        re.compile(r"\b(?:finance|accounting|accounts?\s+(?:payable|receivable)|controller)\b", re.I),
        re.compile(r"\b(?:accountant|accounting|finance|financial|controller|bookkeeper|billing|accounts?\s+(?:payable|receivable)|\bap\b|\bar\b)\b", re.I),
    ),
    "receivables": (
        re.compile(r"\b(?:accounts?\s+receivable|\bar\b|billing|collections?|finance|accounting)\b", re.I),
        re.compile(r"\b(?:accounts?\s+receivable|\bar\b|billing|collections?|credit\s+(?:analyst|controller|specialist))\b", re.I),
    ),
    "payables": (
        re.compile(r"\b(?:accounts?\s+payable|\bap\b|finance|accounting)\b", re.I),
        re.compile(r"\b(?:accounts?\s+payable|\bap\b|payables?)\b", re.I),
    ),
    "customer_service": (
        re.compile(r"\b(?:sales|customer\s+service|account\s+management|client\s+services?|order\s+entry)\b", re.I),
        re.compile(r"\b(?:account\s+(?:manager|executive)|sales|customer\s+service|client\s+service|csr|order\s+entry)\b", re.I),
    ),
    "production_planning": (
        re.compile(r"\b(?:production\s+planning|planning|scheduling|operations|manufacturing|production)\b", re.I),
        re.compile(r"\b(?:production\s+(?:planner|manager|coordinator|supervisor|lead|scheduler)|planner|scheduler|operations\s+(?:manager|director)|manufacturing)\b", re.I),
    ),
    "rnd": (
        re.compile(r"\b(?:r\s*&\s*d|rnd|research|formulation|product\s+development|lab(?:oratory)?)\b", re.I),
        re.compile(r"\b(?:chemist|formulator|r\s*&\s*d|rnd|research|product\s+development|npd)\b", re.I),
    ),
}
# Measured over the 90 days before 2026-10-06: 0.3 keeps each role to the few people whose
# work it is (label artwork, touched by many, is no role's evidence; the owner's share of any
# one role stays under it).
ACTIVITY_FOCUS = 0.3
ROLE_NAMES = frozenset(RULES) | frozenset(ACTIVITY_RULES)
CHUNK = 2000
MAX_MEMBERS = 30


def _has_operational_title(title: str) -> bool:
    """True when an explicit job title clearly names an operational/business role
    (e.g. 'Account Executive', 'CM Operations Director', 'Buyer', 'QA/QC Manager')
    that should override a legacy AD 'IT' department bucket."""
    job = str(title or "").strip()
    if not job:
        return False
    return any(title_re.search(job) for _dept_re, title_re in DEPARTMENT_RULES.values())


def is_non_operational_staff(department: str = "", title: str = "") -> bool:
    """True for IT, software engineering, or executive roles that should not be auto-routed
    operational department queues (such as QA/QC holds or production planning) unless
    explicitly opted in. An explicit non-IT operational job title (such as 'Account Executive'
    or 'Operations Director') overrides a legacy AD 'IT' department grouping."""
    dept = str(department or "").strip()
    job = str(title or "").strip()
    if job and _NON_OPERATIONAL_TITLE_RE.search(job):
        return True
    if dept and _NON_OPERATIONAL_DEPT_RE.match(dept):
        if job and _has_operational_title(job):
            return False
        return True
    return False


def staff_matches_role(role: str, department: str = "", title: str = "") -> bool:
    """True when a staff member's org-chart department or job title belongs to ``role``
    (always False for IT/software engineers and executives so e.g. a software engineer listed
    under Production never receives operational QA/QC or planning queues)."""
    rule = DEPARTMENT_RULES.get(role)
    if rule is None:
        return False
    if is_non_operational_staff(department=department, title=title):
        return False
    dept_re, title_re = rule
    dept = str(department or "").strip()
    job = str(title or "").strip()
    if role == "production_planning":
        if job and title_re.search(job):
            return True
        if dept and re.search(r"\b(?:planning|scheduling|operations|manufacturing)\b", dept, re.I):
            return True
        return False
    if role in ("receivables", "payables"):
        if job and title_re.search(job):
            return True
        specific = (
            r"\b(?:accounts?\s+receivable|\bar\b|billing|collections?)\b"
            if role == "receivables"
            else r"\b(?:accounts?\s+payable|\bap\b|payables?)\b"
        )
        return bool(dept and re.search(specific, dept, re.I))
    return bool((dept and dept_re.search(dept)) or (job and title_re.search(job)))


def derive_from_staff(
    staff_rows: Sequence[Mapping[str, Any]],
    role: str,
    people: Any = None,
) -> list[str]:
    """Cleared staff ``person_id`` values whose org-chart department or title matches ``role``."""
    if role not in ROLE_NAMES:
        raise KeyError(role)
    if people is not None and getattr(people, "unavailable", None):
        return []
    matched: list[str] = []
    for row in staff_rows:
        pid = str(row.get("person_id") or "").strip().lower()
        if not pid:
            continue
        if people is not None and not people.identity_clear(pid):
            continue
        if staff_matches_role(
            role,
            department=str(row.get("department") or ""),
            title=str(row.get("title") or ""),
        ):
            matched.append(pid)
    return sorted(set(matched))[:MAX_MEMBERS]


def _non_operational_ids(staff_rows: Sequence[Mapping[str, Any]] | None) -> set[str]:
    if not staff_rows:
        return set()
    out: set[str] = set()
    for row in staff_rows:
        pid = str(row.get("person_id") or "").strip().lower()
        if pid and is_non_operational_staff(
            department=str(row.get("department") or ""),
            title=str(row.get("title") or ""),
        ):
            out.add(pid)
    return out


def _load_staff_rows() -> list[dict[str, str]]:
    """Best-effort org-chart staff rows from the local org-capture SQLite DB; empty list
    when unavailable."""
    try:
        from integrations.capture_org import current_rows
        from operating.pg.business_staff import org_db
        path = org_db()
        if path.exists():
            org = current_rows(path)
            if org:
                return [
                    {
                        "person_id": str(oid).strip().lower(),
                        "email": str(rec.get("upn") or "").strip().lower(),
                        "name": str(rec.get("display_name") or "").strip(),
                        "department": str(rec.get("department") or "").strip(),
                        "title": str(rec.get("job_title") or "").strip(),
                    }
                    for oid, rec in org.items()
                ]
    except Exception:  # noqa: BLE001 - org capture optional in isolated fixtures
        pass
    return []


def _window_mail(st: Any, since: str, until: str) -> list[str]:
    return sorted({r[0] for r in st.conn.execute(
        "SELECT DISTINCT eo.object_id FROM events e JOIN event_objects eo ON eo.event_id = "
        "e.event_id WHERE e.event_type = 'Email.received' AND e.time >= ? AND e.time < ?",
        (since, until)) if r[0].startswith("Email:")})


def _actors(st: Any, record: str, since: str, until: str) -> dict[str, set[str]]:
    """person id -> records of the kind an event names them the actor of."""
    out: dict[str, set[str]] = defaultdict(set)
    rows = st.conn.execute(
        "SELECT a.object_id, r.object_id FROM events e JOIN event_objects a ON a.event_id = "
        "e.event_id AND a.qualifier = 'actor' JOIN event_objects r ON r.event_id = e.event_id "
        "AND r.object_id LIKE ? WHERE e.time >= ? AND e.time < ?",
        (record + ":%", since, until))
    for actor, rec in rows:
        out[str(actor).rsplit(":", 1)[-1].lower()].add(rec)
    return out


def activity(st: Any, people: Any, since: str, until: str) -> dict[str, dict[str, set[str]]]:
    """person id -> workflow -> the conversations they wrote in about it (cleared people
    only: an excluded or undecidable person's mailbox and chats are never read)."""
    from . import autopilot_replay as rp
    directory, _addresses, _domains = ap._people_maps(people)
    who = {o for o in set(directory.values()) if people.identity_clear(o)}
    out: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    if not who:
        return out
    for act in rp.mail_sent(st, people, who, since, until) + rp.teams_sent(
            st, people, who, since, until):
        conv = act.get("conversation") or f"{act['person']}:{act.get('at')}"
        out[act["person"]][act.get("topic") or act.get("workflow") or "unclassified"].add(conv)
    return out


def derive_activity(people: Any, role: str, found: Mapping[str, Mapping[str, set[str]]],
                    since: str, until: str, *, min_records: int = 3,
                    min_share: float = 0.1,
                    staff_rows: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """A role of ``ACTIVITY_RULES`` from ``activity``'s conversations combined with org-chart
    department/title matching when ``staff_rows`` is supplied (module doc)."""
    from . import workflows as wf
    flows = set(ACTIVITY_RULES[role])
    fallback = set(wf.load()["fallback"].values()) | {"unclassified"}
    blocked = _non_operational_ids(staff_rows)
    scores: dict[str, int] = {}
    focus: dict[str, float] = {}
    for who, by_flow in found.items():
        if str(who).strip().lower() in blocked:
            continue
        mine = set().union(*(c for f, c in by_flow.items() if f in flows)) if any(
            f in flows for f in by_flow) else set()
        named = set().union(*(c for f, c in by_flow.items() if f not in fallback)) if any(
            f not in fallback for f in by_flow) else set()
        if mine:
            scores[who] = len(mine)
            focus[who] = len(mine) / len(named)
    excluded = sum(1 for who in scores if not people.identity_clear(who))
    scores = {w: s for w, s in scores.items() if people.identity_clear(w)}
    top = max(scores.values(), default=0)
    by_activity = sorted((w for w, s in scores.items() if s >= min_records and top
                          and s / top >= min_share and focus[w] >= ACTIVITY_FOCUS),
                         key=lambda w: (-scores[w], w))
    by_org = derive_from_staff(staff_rows, role, people) if staff_rows else []
    members = list(dict.fromkeys([*by_org, *by_activity]))[:MAX_MEMBERS]
    evidence: dict[str, dict[str, Any]] = {}
    org_set = set(by_org)
    for w in members:
        ev: dict[str, Any] = {}
        if w in scores:
            ev["score"] = scores[w]
            ev["focus"] = round(focus[w], 3)
        if w in org_set:
            ev["org_department"] = True
        evidence[w] = ev
    return {"status": "complete", "role": role, "window": [since, until], "members": members,
            "evidence": evidence,
            "candidates": len(scores) + len(org_set - set(scores)), "excluded_dropped": excluded,
            "portal_flags_unresolved": 0}


def derive(st: Any, people: Any, role: str, since: str, until: str, *,
           min_records: int = 3, min_share: float = 0.1,
           staff_rows: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    if role not in ROLE_NAMES:
        raise KeyError(role)
    if people is None or getattr(people, "unavailable", None):
        return {"status": "blocked", "reason": "people_exclusion_unavailable", "members": []}
    if role in ACTIVITY_RULES:
        return derive_activity(people, role, activity(st, people, since, until), since, until,
                               min_records=min_records, min_share=min_share,
                               staff_rows=staff_rows)
    rule = RULES[role]
    from . import workflows as wf
    kinds = (rule["record"],) if isinstance(rule["record"], str) else tuple(rule["record"])
    link_types = (rule["link"],) if isinstance(rule["link"], str) else tuple(rule["link"])
    wanted = set(rule.get("workflows") or ())
    unwanted = set(rule.get("not_workflows") or ())
    directory, addresses_of, domains = ap._people_maps(people)
    blocked = _non_operational_ids(staff_rows)
    sent: dict[str, set[str]] = defaultdict(set)
    addressed: dict[str, set[str]] = defaultdict(set)
    systems: dict[str, Counter] = defaultdict(Counter)
    seen_messages: set[tuple[str, str]] = set()
    mails = _window_mail(st, since, until)
    for start in range(0, len(mails), CHUNK):
        chunk = mails[start:start + CHUNK]
        named: dict[str, set[str]] = defaultdict(set)
        for row in st.touching(chunk, link_types):
            a, b = row[3], row[4]
            if a.startswith("Email:") and b.split(":", 1)[0] in kinds:
                named[a].add(b)
        props = ("sender", "to_addresses", "internet_message_id") + (
            ("subject", "body_text", "body_preview") if wanted or unwanted else ())
        rows = autopilot_records._read(st, sorted(named), props)
        bodies = autopilot_records.body_texts(
            st, [h for r in rows.values() for h in autopilot_events._handles_of(r)[:1]]
        ) if wanted or unwanted else {}
        for oid, recs in named.items():
            r = rows.get(oid) or {}
            if wanted or unwanted:
                flow = wf.classify(
                    autopilot_records._v(r, "subject"),
                    autopilot_records.message_body(r, bodies),
                    "customer",
                )
                if (wanted and flow not in wanted) or flow in unwanted:
                    continue
            sender = (autopilot_records._addresses(autopilot_records._v(r, "sender")) or [""])[0]
            to = autopilot_records._addresses(autopilot_records._v(r, "to_addresses"))
            message = autopilot_records._v(r, "internet_message_id") or oid
            if not sender:
                continue
            if autopilot_records._internal(sender, domains):
                who = directory.get(sender)
                if who and any(not autopilot_records._internal(t, domains) for t in to):
                    for rec in recs:
                        if (message, rec) not in seen_messages:
                            seen_messages.add((message, rec))
                            sent[who].add(rec)
                            systems[who][rec.split(":", 2)[1].split(".", 1)[0]] += 1
            else:
                for t in to:
                    who = directory.get(t)
                    if who:
                        addressed[who].update(recs)
    actors: dict[str, set[str]] = defaultdict(set)
    for kind in kinds:
        for who, recs in _actors(st, kind, since, until).items():
            actors[who] |= recs
    scores: dict[str, float] = {}
    for who in set(sent) | set(addressed) | set(actors):
        if str(who).strip().lower() in blocked:
            continue
        own = sent.get(who, set()) | actors.get(who, set())
        scores[who] = len(own) + 0.5 * len(addressed.get(who, set()) - own)
    excluded = sum(1 for who in scores if not people.identity_clear(who))
    scores = {w: s for w, s in scores.items() if people.identity_clear(w)}
    top = max(scores.values(), default=0.0)
    by_activity = sorted((w for w, s in scores.items()
                          if s >= min_records and top and s / top >= min_share),
                         key=lambda w: (-scores[w], w))
    by_org = derive_from_staff(staff_rows, role, people) if staff_rows else []
    members = list(dict.fromkeys([*by_activity, *by_org]))[:MAX_MEMBERS]
    org_set = set(by_org)
    flags = 0
    if rule.get("portal_flag"):
        otype, prop = rule["portal_flag"]
        ids = [r[0] for r in st.conn.execute(
            "SELECT object_id FROM objects WHERE object_type = ?", (otype,))]
        for row in autopilot_records._read(st, ids, (prop,)).values():
            flags += autopilot_records._v(row, prop).lower() in ("true", "1")
    evidence: dict[str, dict[str, Any]] = {}
    for w in members:
        ev = {"score": scores.get(w, 0.0), "sent": len(sent.get(w, ())),
              "addressed": len(addressed.get(w, ())),
              "system": len(actors.get(w, ())),
              "systems": dict(systems.get(w, {}))}
        if w in org_set:
            ev["org_department"] = True
        evidence[w] = ev
    return {"status": "complete", "role": role, "window": [since, until],
            "members": members,
            "evidence": evidence,
            "candidates": len(scores) + len(org_set - set(scores)),
            "excluded_dropped": excluded,
            "portal_flags_unresolved": flags}


def merge_roles(path: Path, role: str, members: Sequence[str]) -> dict[str, Any]:
    """The roles file with ``role`` replaced by ``members`` (other roles kept)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    roles = dict(raw.get("roles") or {}) if isinstance(raw, Mapping) else {}
    roles[role] = list(members)
    return {"roles": roles}


def main(argv: Sequence[str] | None = None) -> int:
    from . import proactive_engine as pe
    p = argparse.ArgumentParser(prog="python3 -m operating.autopilot_roster")
    p.add_argument("--store", required=True)
    p.add_argument("--role", default=None, action="append", dest="roles",
                   choices=sorted(ROLE_NAMES) + ["all"],
                   help="a role (repeatable); all: every role (one read of the activity)")
    p.add_argument("--days", type=float, default=90.0)
    p.add_argument("--until", default=None)
    p.add_argument("--out", required=True, help="roles file to write (other roles kept)")
    p.add_argument("--source", choices=autopilot_reading.STORE_SOURCES, default=None,
                   help="the SQLite generation at --store, or the Postgres ontology the API "
                        "reads in mode 1 (refused when it does not hold that generation)")
    a = p.parse_args(argv)
    wanted = a.roles or ["purchasing"]
    wanted = sorted(ROLE_NAMES) if "all" in wanted else list(dict.fromkeys(wanted))
    until = a.until or ap._iso(datetime.now(timezone.utc))
    since = ap._iso(ap._instant(until) - timedelta(days=a.days))
    people = pe._people(Path(a.store))
    st = ap._store(a.store, a.source)
    results = {}
    staff_rows = _load_staff_rows()
    try:
        acts = None
        for role in wanted:
            if role in ACTIVITY_RULES and not (people is None or getattr(
                    people, "unavailable", None)):
                acts = activity(st, people, since, until) if acts is None else acts
                results[role] = derive_activity(people, role, acts, since, until,
                                                staff_rows=staff_rows)
            else:
                results[role] = derive(st, people, role, since, until,
                                       staff_rows=staff_rows)
    finally:
        st.close()
    out = Path(a.out)
    for role, found in results.items():
        if found["status"] == "complete":
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".tmp")
            tmp.write_text(json.dumps(merge_roles(out, role, found["members"]), indent=1))
            os.replace(tmp, out)
        print(json.dumps({k: v for k, v in found.items() if k != "evidence"}
                         | {"evidence": list(found.get("evidence", {}).values())}, indent=1))
    return 0 if all(f["status"] == "complete" for f in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
