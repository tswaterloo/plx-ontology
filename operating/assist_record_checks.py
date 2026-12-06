"""Record checks: the work a purchase order's mail or a batch's QC state puts on one person,
opened as Assist matters (kind ``record``) in that person's Needs-you list (owner 12-02: PO
tracking and the production view are capabilities of Ask and Assist, not pages of their own).

WHAT IS CHECKED, each by the one definition it already has:

* ``po_update``: a PO's mail states a fact no system holds (a shipment's date or tracking for
  the Portal, the supplier's reference, date or shipment for a BC order): the
  ``PreparedUpdate`` changes of ``purchasing_loop.prepared_updates``. Step: Prepare update,
  through the existing prepare route on the PO's page (``/api/po/updates/prepare``: prepared
  only, confirmed by the person in two steps; nothing is written here or by the cycle).
* ``invoice_no_ap``: a supplier invoice in the PO's mail and none in AP for it (the same
  module's ``invoice_no_ap`` flag). Step: pass it on to AP. Only from readings at the current
  ``purchasing_events.READ_VER`` (an older reading may take a proforma invoice for the bill);
  one still waiting for its new reading is counted ``awaiting_reread``, never opened.
* ``po_chase``: the supplier's date has passed with nothing delivered or received
  (``purchasing_loop.lifecycle_groups`` ``past_eta``), by at least the loop's
  ``ETA_GRACE_DAYS``, and no step of the PO's mail is said after that date (no update since).
  Step: Chase, drafted by the Assist planner.
* ``qc_hold``: a made batch still on QC hold (``schedule_productivity.qc_hold_sql`` and
  ``build_qc_holds``) that holds an open order or an unmade run, and is not stale. Step: enter
  the release (or say why it is held).

WHOSE WORK, learned from the data, never guessed (``po_owner``, ``batch_owner``):

* a PO finding goes to the staff member whose own mailbox holds its evidence: the person who
  sent the PO to the supplier when they hold it, else the one holder, else the holder who
  wrote most of the PO's mail; anything else (no staff mailbox holds it, a tie) opens nothing
  and is counted ``owner_unresolved`` with why. The matter cites that person's own copies of
  the messages, so they can open every one;
* a QC hold goes to the person the batch names as testing it, else checking it, resolved by
  ``assist_matters.People.person`` (an address, or a bare name that is the address of exactly
  one staff member); else unresolved, counted.

DEDUPE: a chase is not opened when the person already has an open wait, conversation or
promise on one of the PO's mail threads (that matter is the chase); a QC hold is not opened
when an open matter already cites the batch (the QC hold queue's). Every skip is counted.

KEPT TRUE: every cycle reads every check again from the records (all open POs, every batch on
hold, no window). A matter whose check no longer holds is closed ``no_longer_true`` (the
Portal has the date, AP links the invoice, the goods arrived, QC released the batch); one now
covered by another matter is closed ``covered_by_other``. When the records cannot be read the
open checks become ``unverified`` with why, never closed and never counted true.

WHO SEES IT: the matter carries no audience of its own; the Assist list and Home show it to a
reader only when the door lets them read every handle it cites (the PO or batch record and the
owner's own copies of the messages).

Run as a step of ``assist_matters.cycle``; ``python3 -m operating.assist_record_checks dry``
prints what a cycle would open, per person, writing nothing.
Evidence: isolated-fixture (``operating/tests/test_assist_record_checks.py``) and the 12-02
dry run over the live records (MASTER)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

LOG = logging.getLogger(__name__)

FINDINGS = ("po_update", "invoice_no_ap", "po_chase", "qc_hold")
# the step each finding asks (``needs_rank.STEP_WORDS``) and the matter's typed next act
STEP = {"po_update": "prepare", "invoice_no_ap": "forward", "po_chase": "chase",
        "qc_hold": "enter"}
NEXT_ACT = {"po_update": "system_write", "invoice_no_ap": "forward", "po_chase": "new_message",
            "qc_hold": "system_write"}
SUBJECT = "check"           # every subject key starts "check:<finding>:"
KIND = "record"
CHASE_DEDUPE_KINDS = ("wait", "conversation", "promise")


@dataclass
class Copy:
    """One captured copy of a message (its handle and the mailbox it sits in)."""
    handle: str
    mailbox: str


@dataclass
class Finding:
    finding: str
    record: str                         # the PO or batch handle it is about
    subject: str
    title: str
    detail: str
    basis_at: dt.datetime
    due_at: Optional[dt.datetime] = None
    reasons: list[str] = field(default_factory=list)
    links: list[dict[str, str]] = field(default_factory=list)
    check: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, list[Copy]] = field(default_factory=dict)   # message_key -> its copies
    names: list[str] = field(default_factory=list)                  # QC: the people the batch names
    threads_of: list[str] = field(default_factory=list)            # message keys whose threads dedupe a chase


# --------------------------------------------------------------------------- reading


def _day_start(day: dt.date) -> dt.datetime:
    from zoneinfo import ZoneInfo
    return dt.datetime.combine(day, dt.time(0), ZoneInfo("America/New_York"))


def _said(value: Any) -> Optional[dt.datetime]:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    try:
        got = dt.datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return got if got.tzinfo else got.replace(tzinfo=dt.timezone.utc)


def _digest(parts: Sequence[str]) -> str:
    import hashlib
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:20]


def _days_ago(n: int) -> str:
    return "today" if n <= 0 else "1 day ago" if n == 1 else f"{n} days ago"


def _copies(rows: Iterable[Mapping[str, Any]]
            ) -> tuple[dict[str, dict[str, list[Copy]]], dict[str, str]]:
    """(PO handle -> message key -> every captured copy of that message (handle, mailbox),
    every message or attachment handle -> its message key)."""
    out: dict[str, dict[str, list[Copy]]] = defaultdict(lambda: defaultdict(list))
    key_of: dict[str, str] = {}
    for r in rows:
        po, key, handle = str(r.get("po_handle") or ""), str(r.get("message_key") or ""), \
            str(r.get("handle") or "")
        if not (po and key and handle):
            continue
        key_of[handle] = key
        if r.get("attachment_handle"):
            key_of[str(r["attachment_handle"])] = key
        held = out[po][key]
        if all(c.handle != handle for c in held):
            held.append(Copy(handle, str(r.get("mailbox") or "").strip().lower()))
    return out, key_of


def _evidence(handles: Iterable[str], by_po: Mapping[str, list[Copy]],
              key_of: Mapping[str, str]) -> dict[str, list[Copy]]:
    """The messages (each with every copy) that hold the cited handles: a message, or the
    message an attachment came with."""
    out: dict[str, list[Copy]] = {}
    for h in handles:
        key = key_of.get(h)
        if key is not None and key in by_po:
            out[key] = list(by_po[key])
    return out


def _steps_said(item: Any) -> list[str]:
    """The PO's steps its records or mail state, one plain line each (the reasons shown)."""
    words = {"ordered": "Ordered", "sent": "Sent", "acknowledged": "Acknowledged",
             "eta": "Supplier date", "shipped": "Shipped", "delivered": "Delivered",
             "received": "Received", "invoiced": "Invoiced"}
    out = []
    for s in item.lifecycle:
        if s.state == "missing":
            continue
        when = f" ({s.date})" if s.date else ""
        out.append(f"{words.get(s.step, s.step)}{when}: {s.detail}")
    return out


def po_findings(report: Any, event_rows: Sequence[Mapping[str, Any]], *,
                pilot_handles: Sequence[str] | set[str] | frozenset[str] = ()) -> list[Finding]:
    """The PO checks of a lifecycle report (``purchasing_loop.load_lifecycle_all``) with the
    events' copies (``purchasing_events.events_all_sql`` rows)."""
    from operating import governed_truth as gt
    from operating.purchasing_loop import ETA_GRACE_DAYS, _fmt_po, lifecycle_groups
    copies, key_of = _copies(event_rows)
    pilot_set = set(pilot_handles)
    from operating.purchasing_events import READ_VER
    # messages whose reading is at this code's version (an older one may still read a
    # proforma invoice as the bill: its invoice check waits for the new reading, counted)
    current = {str(r.get("message_key")) for r in event_rows
               if int(r.get("read_ver") or READ_VER) >= READ_VER}
    out: list[Finding] = []
    for item in report.items:
        if bool(getattr(item, "pilot", False)) or item.po_handle in pilot_set:
            continue
        by_po = copies.get(item.po_handle, {})
        po_label = _fmt_po(item.po_number)
        ident = gt.canonical_record_identity(
            record_type="PurchaseOrder",
            number=item.po_number,
            party=item.supplier,
            source_systems=getattr(item, "source_systems", None),
            handle=item.po_handle,
        )
        canonical_href = ident.canonical_url()
        link = [{"label": f"Open {po_label}: its steps and the update to prepare",
                 "href": f"/po/{quote(item.po_number, safe='')}",
                 **({"canonical_href": canonical_href} if canonical_href else {})}]
        steps = _steps_said(item)
        base = {"po_number": item.po_number, "po_handle": item.po_handle,
                "supplier": item.supplier, "source_system": ident.source_system,
                "canonical_id": ident.canonical_id}
        for u in item.updates:
            handles = [c.handle for c in u.citations]
            ev = _evidence(handles, by_po, key_of)
            said = [_said(c.date) for c in u.citations if c.date]
            basis = max((s for s in said if s), default=None) or _day_start(report.as_of)
            if u.kind in ("portal_po_update", "bc_po_comment"):
                out.append(Finding(
                    "po_update", item.po_handle, f"{SUBJECT}:po_update:{item.po_handle}:{u.key}",
                    u.title, u.reason, basis, reasons=steps, links=link, evidence=ev,
                    check={**base, "finding": "po_update", "step": STEP["po_update"],
                           "update_key": u.key, "system": "portal" if u.kind ==
                           "portal_po_update" else "bc"}))
            elif u.flag == "invoice_no_ap":
                if not set(ev) <= current:
                    out.append(Finding("awaiting_reread", item.po_handle, "", "", "", basis))
                    continue
                out.append(Finding(
                    "invoice_no_ap", item.po_handle,
                    f"{SUBJECT}:invoice_no_ap:{item.po_handle}:{_digest(sorted(ev)) if ev else u.key}",
                    u.title, u.reason, basis, reasons=steps, links=link, evidence=ev,
                    check={**base, "finding": "invoice_no_ap", "step": STEP["invoice_no_ap"]}))
        # Governed chase guard: only chase genuinely open POs that have NOT already shipped,
        # arrived, been received, or been billed in AP.
        already_progressed = (
            str(getattr(item, "status", "") or "").strip().lower() != "open"
            or bool(getattr(item, "invoice_numbers", ()))
            or any(
                s.step in ("shipped", "delivered", "received") and s.state == "found"
                for s in item.lifecycle
            )
        )
        if not already_progressed and "past_eta" in lifecycle_groups(item, report.as_of) \
                and item.eta_date is not None \
                and (report.as_of - item.eta_date).days >= ETA_GRACE_DAYS:
            # no update since: no step of the PO's mail is said after the supplier's date
            said_on = [d for s in item.lifecycle if s.state == "found" for c in s.citations
                       if (d := _said(c.date)) is not None]
            if said_on and max(said_on).date() > item.eta_date:
                continue
            eta = next((s for s in item.lifecycle if s.step == "eta"), None)
            eta_handles = [c.handle for c in (eta.citations if eta else ())]
            ev = _evidence(eta_handles, by_po, key_of) or {k: list(v) for k, v in by_po.items()}
            days = (report.as_of - item.eta_date).days
            out.append(Finding(
                "po_chase", item.po_handle,
                f"{SUBJECT}:po_chase:{item.po_handle}:{item.eta_date.isoformat()}",
                f"Chase {item.supplier or 'the supplier'} on {po_label}: their date "
                f"{item.eta_date:%d %b %Y} has passed",
                (f"{eta.detail if eta else 'The supplier date'}; {_days_ago(days)}. Nothing in "
                 "the mail since says it shipped or arrived, and no receipt is posted."),
                _day_start(item.eta_date), due_at=_day_start(item.eta_date), reasons=steps,
                links=link, evidence=ev, threads_of=sorted(by_po),
                check={**base, "finding": "po_chase", "step": STEP["po_chase"],
                       "eta": item.eta_date.isoformat()}))
    return out


def qc_findings(holds: Sequence[Any], rows: Sequence[Mapping[str, Any]], today: dt.date
                ) -> list[Finding]:
    """The QC holds (``schedule_productivity.build_qc_holds``) that hold an open order or an
    unmade run and are not stale, each with the people its batch names (``rows``: the
    ``qc_hold_sql`` rows, for ``tested_by`` / ``checked_by``)."""
    named = {str(r.get("handle") or ""): [str(r.get(k) or "").strip()
                                          for k in ("tested_by", "checked_by")]
             for r in rows}
    out: list[Finding] = []
    for h in holds:
        if h.stale or not h.handle or not (h.blocked_orders or h.waiting_runs):
            continue
        holding = [*(f"order {o}" for o in h.blocked_orders),
                   *(f"run {r}" for r in h.waiting_runs)]
        what = f"Batch {h.batch_code}" + (f" ({h.product})" if h.product else "")
        made = dt.date.fromisoformat(h.made_date) if h.made_date else today
        out.append(Finding(
            "qc_hold", h.handle, f"{SUBJECT}:qc_hold:{h.handle}",
            f"{what} is made and waiting on QC release",
            (f"Made {made:%d %b %Y}, {_days_ago(h.days_waiting)}; still On-Hold with no release "
             f"recorded. It holds {', '.join(holding)}." if h.days_waiting is not None else
             f"Still On-Hold with no release recorded. It holds {', '.join(holding)}."),
            _day_start(made), reasons=[f"Holding {x}" for x in holding],
            links=[{"label": f"Open batch {h.batch_code}",
                    "href": f"/source?handle={quote(h.handle, safe='')}"}],
            names=[n for n in named.get(h.handle, []) if n],
            check={"finding": "qc_hold", "step": STEP["qc_hold"], "batch_code": h.batch_code,
                   "orders": list(h.blocked_orders), "runs": list(h.waiting_runs)}))
    return out


# --------------------------------------------------------------------------- whose work


def po_owner(f: Finding, people: Any, senders: Mapping[str, Sequence[str]],
             sent_by: Sequence[str]) -> tuple[Optional[str], str]:
    """(the staff id whose work the finding is, why none). ``senders``: message key -> the
    staff ids that sent it; ``sent_by``: the staff ids that sent the PO to the supplier."""
    held: Counter = Counter()
    for copies in f.evidence.values():
        for who in {c.mailbox for c in copies if c.mailbox in people.ids}:
            held[who] += 1
    if not held:
        return None, "no staff mailbox holds its mail"
    for who in sent_by:
        if who in held:
            return who, ""
    if len(held) == 1:
        return next(iter(held)), ""
    top = max(held.values())
    tied = [w for w, n in held.items() if n == top]
    if len(tied) == 1:
        return tied[0], ""
    wrote: Counter = Counter(w for ids in senders.values() for w in ids if w in tied)
    if wrote:
        best = max(wrote.values())
        lead = [w for w, n in wrote.items() if n == best]
        if len(lead) == 1:
            return lead[0], ""
    return None, f"{len(tied)} people hold its mail equally"


def batch_owner(f: Finding, people: Any) -> tuple[Optional[str], str]:
    """The staff id of the first person the batch names (tested by, else checked by) that
    resolves to exactly one staff member; else none, with why."""
    for name in f.names:
        who = people.person(name)
        if who:
            return who, ""
    return None, ("the batch names nobody who tests or checks it" if not f.names else
                  "the person the batch names matches no one staff member")


def _own_handles(f: Finding, owner: str) -> list[str]:
    """The owner's own copy of each evidence message (none for a message they do not hold)."""
    out = []
    for copies in f.evidence.values():
        mine = [c.handle for c in copies if c.mailbox == owner]
        if mine:
            out.append(sorted(mine)[0])
    return out


# --------------------------------------------------------------------------- the cycle step

_SENDERS_SQL = """
SELECT f.message_key, e.sender FROM assist.po_events f, unnest(f.handles) h
JOIN {emails} e ON e.handle = h WHERE f.status = 'ok' AND f.message_key = ANY(%(k)s)"""


def _senders(pg: Any, keys: Sequence[str], people: Any) -> dict[str, list[str]]:
    """Message key -> the staff ids that sent it (its sender's address, one person or none)."""
    if not keys:
        return {}
    from operating.crypto.comms import relation
    out: dict[str, set[str]] = defaultdict(set)
    for key, sender in pg.execute(_SENDERS_SQL.format(emails=relation("emails")),
                                  {"k": list(keys)}).fetchall():
        from operating.purchasing_loop import _address
        who = people.person(_address(str(sender or "")) or "")
        if who:
            out[key].add(who)
    return {k: sorted(v) for k, v in out.items()}


def _threads(pg: Any, keys: Sequence[str]) -> dict[str, str]:
    if not keys:
        return {}
    return {k: t for k, t in pg.execute(
        "SELECT message_key, thread_key FROM assist.readings WHERE source = 'emails' AND "
        "message_key = ANY(%s) AND thread_key IS NOT NULL", (list(keys),)).fetchall()}


def _open_threads(pg: Any) -> set[tuple[str, str]]:
    """(owner, thread) of every open wait, conversation or promise matter."""
    from operating.crypto import app_seal
    return {(str(o).lower(), str(t)) for o, t in pg.execute(
        f"SELECT m.owner_person, r.thread_key FROM {app_seal.relation('assist.matters')} m, "
        "jsonb_array_elements(CASE WHEN jsonb_typeof(m.sources->'readings') = 'array' THEN "
        "m.sources->'readings' ELSE '[]'::jsonb END) e JOIN assist.readings r ON r.source = "
        "e->>0 AND r.message_key = e->>1 WHERE m.state IN ('open', 'unverified') AND m.kind = "
        "ANY(%s) AND r.thread_key IS NOT NULL", (list(CHASE_DEDUPE_KINDS),)).fetchall()}


def _cited_elsewhere(pg: Any, handles: Sequence[str]) -> set[str]:
    """The handles an open matter that is not a record check already cites."""
    if not handles:
        return set()
    from operating.crypto import app_seal
    return {str(h) for (h,) in pg.execute(
        f"SELECT DISTINCT h FROM {app_seal.relation('assist.matters')} m, "
        "jsonb_array_elements_text(CASE WHEN jsonb_typeof(m.sources->'records') = 'array' THEN "
        "m.sources->'records' ELSE '[]'::jsonb END) h WHERE m.state IN ('open', 'unverified') "
        "AND NOT (m.sources ? 'check') AND h = ANY(%s)", (list(handles),)).fetchall()}


def _existing(pg: Any) -> list[tuple[str, str, str]]:
    """(matter id, owner, subject) of every open or unverified record check."""
    from operating.crypto import app_seal
    return [(str(a), str(b), str(c)) for a, b, c in pg.execute(
        f"SELECT m.matter_id, m.owner_person, m.subject_key FROM "
        f"{app_seal.relation('assist.matters')} m WHERE m.kind = %s AND m.state IN ('open', "
        "'unverified') AND m.sources ? 'check'", (KIND,)).fetchall()]


def read_findings(pg: Any, *, today: Optional[dt.date] = None
                  ) -> tuple[list[Finding], list[Mapping[str, Any]]]:
    """Every check over the store's own records (the system's read: see the module text) and
    the PO events' rows (for who sent what)."""
    from operating import purchasing_events as pe
    from operating import schedule_productivity as sp
    from operating.po_status import business_today
    from operating.purchasing_loop import _rows_as_dicts, load_lifecycle_all
    today = today or business_today()
    report = load_lifecycle_all(pg, as_of=today)
    if report.events_status != "ok":
        raise RuntimeError(f"PO mail steps not readable: {report.events_status}")
    handles = [i.po_handle for i in report.items]
    rows = _rows_as_dicts(pg.execute(pe.events_all_sql(), {"po": handles})) if handles else []
    from operating.po_pilot import bc_pilot_po_sql
    from operating.pg import row_reads
    pilot_handles = (
        {str(r[0]) for r in pg.execute(
            row_reads.resolve_on(pg, f"SELECT handle FROM biz.purchase_orders WHERE handle = ANY(%s) AND {bc_pilot_po_sql('purchase_orders')}"),
            (handles,),
        ).fetchall() if r and r[0]}
        if handles else set()
    )
    found = po_findings(report, rows, pilot_handles=pilot_handles)
    holds_rows = _rows_as_dicts(pg.execute(sp.qc_hold_sql("biz")))
    orders = {str(r["order_number"]).strip(): str(r.get("customer") or "").strip()
              for r in _rows_as_dicts(pg.execute(
                  "SELECT order_number, customer, status, open_state, of_record FROM "
                  "biz.sales_orders WHERE status = 'open'"))
              if r.get("order_number") and sp.is_open_to_ship(r)}
    found += qc_findings(sp.build_qc_holds(holds_rows, today, orders), holds_rows, today)
    return found, rows


def plan(pg: Any, people: Any, found: Sequence[Finding], rows: Sequence[Mapping[str, Any]]
         ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The matters to open or keep (``assist_matters.upsert`` rows) and the counts: per
    finding, ``owner_unresolved`` (with why) and ``deduped``."""
    sent_by: dict[str, list[str]] = defaultdict(list)
    keys = sorted({str(r.get("message_key")) for r in rows if r.get("message_key")})
    senders = _senders(pg, keys, people)
    for r in rows:
        if r.get("kind") == "sent":
            for who in senders.get(str(r.get("message_key")), ()):
                if who not in sent_by[str(r.get("po_handle"))]:
                    sent_by[str(r.get("po_handle"))].append(who)
    threads = _threads(pg, sorted({k for f in found for k in f.threads_of}))
    busy = _open_threads(pg)
    elsewhere = _cited_elsewhere(pg, [f.record for f in found if f.finding == "qc_hold"])
    counts: dict[str, Any] = {"found": Counter(), "opened": Counter(), "owner_unresolved": Counter(),
                              "deduped": Counter(), "per_person": Counter()}
    out: list[dict[str, Any]] = []
    for f in found:
        counts["found"][f.finding] += 1
        if f.finding == "awaiting_reread":   # said, never opened: its reading is being redone
            continue
        if f.finding == "qc_hold":
            if f.record in elsewhere:
                counts["deduped"][f.finding] += 1
                continue
            owner, why = batch_owner(f, people)
        else:
            mine = {k: senders.get(k, []) for k in f.evidence}
            owner, why = po_owner(f, people, mine, sent_by.get(f.record, []))
        if owner is None:
            counts["owner_unresolved"][f"{f.finding}: {why}"] += 1
            continue
        if f.finding == "po_chase" and any((owner, threads[k]) in busy for k in f.threads_of
                                           if k in threads):
            counts["deduped"][f.finding] += 1
            continue
        from operating.assist_matters import record_group
        counts["opened"][f.finding] += 1
        counts["per_person"][owner] += 1
        out.append({
            "owner": owner, "kind": KIND, "subject": f.subject,
            "sources": {"check": f.check, "records": record_group([f.record, *_own_handles(f, owner)]),
                        "reasons": f.reasons, "links": f.links},
            "basis_at": f.basis_at.isoformat(), "title": f.title, "detail": f.detail,
            "next_act": NEXT_ACT[f.finding],
            "due_at": f.due_at.isoformat() if f.due_at else None,
            # no audience of its own: the door decides it by every handle it cites
            "audiences": [], "markings": [], "legacy": None})
    return out, {k: dict(v) for k, v in counts.items()}


def cycle(pg: Any, people: Any, *, today: Optional[dt.date] = None) -> dict[str, Any]:
    """One step of the matters cycle, in a savepoint of the cycle's transaction: read every
    check, open or keep its matter, close the ones that no longer hold. A read that fails
    leaves nothing half done: the open checks become unverified with why (said in the
    result, ``status`` failed), never closed."""
    from operating import assist_matters as am
    try:
        with pg.transaction():
            found, rows = read_findings(pg, today=today)
            wanted, counts = plan(pg, people, found, rows)
            got = am.upsert(pg, wanted)
            keep = {(r["owner"].lower(), r["subject"]) for r in wanted}
            found_subjects = {f.subject for f in found}
            verdicts = []
            for mid, owner, subject in _existing(pg):
                if (owner.lower(), subject) in keep:
                    verdicts.append({"matter": mid, "state": "open", "reason": ""})
                elif subject in found_subjects:
                    verdicts.append({"matter": mid, "state": "done", "reason": "covered_by_other"})
                else:
                    verdicts.append({"matter": mid, "state": "done", "reason": "no_longer_true"})
            states = am.set_states(pg, verdicts)
    except Exception as exc:  # noqa: BLE001 - said in the result; the open checks become unverified
        LOG.warning("record checks unread: %s", exc, exc_info=True)
        try:
            with pg.transaction():
                states = am.set_states(pg, [{"matter": mid, "state": "unverified",
                                             "reason": "the records could not be re-checked"}
                                            for mid, _o, _s in _existing(pg)])
        except Exception:  # noqa: BLE001 - said: nothing marked, the status says failed
            LOG.warning("record checks: open checks not marked unverified", exc_info=True)
            states = {}
        return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}",
                "states": states}
    return {"status": "ok", **counts, **got, "states": states}


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m operating.assist_record_checks")
    p.add_argument("command", choices=("dry",))
    p.add_argument("--dsn", default="dbname=plx")
    args = p.parse_args(argv)
    import psycopg
    from operating import assist_matters as am
    with psycopg.connect(args.dsn, options="-c default_transaction_read_only=on") as pg:
        people = am.people_of(pg)
        found, rows = read_findings(pg)
        wanted, counts = plan(pg, people, found, rows)
    json.dump({"counts": counts, "matters": [
        {k: w[k] for k in ("owner", "subject", "title", "detail", "next_act", "due_at")}
        | {"records": w["sources"]["records"]} for w in wanted]}, sys.stdout, indent=1,
        default=str)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
