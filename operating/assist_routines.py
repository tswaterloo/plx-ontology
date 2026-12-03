"""Routines (ASSIST specs 2.8, with
the 11-23 ruling: NO pass/fail gate, no support or precision threshold). A routine is a person's
(or a pool's) regular act, found in ``assist.actions`` and shown with its counts; the person
decides whether it runs (``live``). Nothing here is a threshold: every candidate found is stored
(``status = 'candidate'``) with its numbers.

An act's KIND here is its key (``keyed``): the action's kind and, for a sent mail or Teams message,
the work type a model read from the message (``operating.work_types``): ``mail_sent:reporting`` is
"sending email about reports", a routine; a bare ``mail_sent`` (no work type) is everyone's everyday
messaging and never shown (``is_low_signal_routine``).

Two relations, both read from the action log (every row of the window):

* ``clock``: the weekday on which the person does this kind of act most (by days with an act);
  ``precision`` = the share of the window's weeks with an act on that weekday, ``support`` = the
  share of the person's acts of this kind that fall on it.
* ``chain``: another kind of act (anyone's) on the SAME record shortly before (``HORIZON``):
  ``support`` = the share of the person's acts of this kind preceded by one; ``precision`` = the
  share of those earlier acts (anyone's, of that kind) that the person's act then followed;
  ``lag_s`` p50 / p90 of the gaps. Records are the act's first business record (``keyed``: ``act_rec``; a person it went to is not one).

DATE-ONLY TIMES (said, never hidden): a kind whose acts all carry one and the same time of day in
the window (the Sage kinds and QC test entry keep a date, not a time) is ``date_only``: its
chain gaps are compared by calendar day, and an earlier act on the SAME day is counted in
``same_day`` and never as preceding (the order within a day is not in the data).

``mine`` fits on the first two thirds of the window and ``validate`` counts, on the last third
(split by date, stated in the row): ``fired`` (the trigger happened), ``acted`` (the person's act of
that kind followed within the horizon), ``anticipated`` (their acts of that kind in the third that
a fire preceded) and ``acts``. The numbers are the claim; nothing passes or fails.
Evidence: isolated-fixture (``operating/tests/test_assist_routines.py``); live-unverified."""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence
from operating.crypto import app_seal

SCHEMA = "assist"
HORIZON = timedelta(hours=72)
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
FETCH_BATCH_SIZE = 2000
UPSERT_BATCH_SIZE = 200
MAX_LAGS_PER_SLOT = 4096

def keyed(rel: str) -> str:
    """The action log ``rel`` with each act's KEY (``act_key``): its kind, and for a message its work
    type after a colon (``mail_sent:reporting``; ``operating.work_types``, read by a model from the
    message's reading). One definition: mining, firing and closing a routine all read it. A message
    with no work type yet keeps its bare kind (``mail_sent``: generic, never shown as a routine)."""
    return (f"(SELECT a.*, a.kind || coalesce(':' || w.work_type, '') AS act_key, "
            "(SELECT r FROM jsonb_array_elements_text(coalesce(a.fields->'records', '[]')) WITH ORDINALITY "
            f"AS e(r, n) WHERE r NOT LIKE 'Person:%%' ORDER BY n LIMIT 1) AS act_rec FROM {rel} a "
            "LEFT JOIN assist.reading_by_handle h ON h.message_handle = a.message_key "
            "LEFT JOIN assist.work_types w ON w.source = h.source AND w.message_key = h.message_key)")


def _acts_sql() -> str:
    """Window actions (person, act key, at, record), opening ``assist.actions.fields`` through
    ``app_seal.relation``."""
    return f"""
SELECT person, act_key, at, act_rec AS rec FROM {keyed(app_seal.relation(f"{SCHEMA}.actions"))} k
WHERE at >= %(since)s AND at < %(until)s AND not_human = '' AND person <> '' ORDER BY at"""


def _u(at: datetime) -> datetime:
    """The instant in UTC: weekdays and days are UTC's, in Python and in SQL alike."""
    return at.astimezone(timezone.utc) if at.tzinfo else at.replace(tzinfo=timezone.utc)


def routine_id(scope: str, kind: str, trigger: Mapping[str, Any]) -> str:
    # the lag is a measurement that moves with every re-mine: it is not part of the identity
    ident = {k: v for k, v in trigger.items() if k != "lag_s"}
    return hashlib.sha256(f"{scope}|{kind}|{json.dumps(ident, sort_keys=True)}".encode()
                          ).hexdigest()[:16]


def split_at(since: datetime, until: datetime) -> datetime:
    """The date the later third of the window starts (mine before it, validate from it)."""
    return since + (until - since) * 2 / 3


def _date_only(acts: Sequence[tuple]) -> dict[str, bool]:
    """Per kind: every act of the kind in the window has the same time of day."""
    times: dict[str, set] = defaultdict(set)
    for _p, kind, at, _r in acts:
        times[kind].add(_u(at).timetz())
    return {k: len(v) == 1 for k, v in times.items()}


def _lag(gap: timedelta, date_only: bool, a: datetime, b: datetime) -> Optional[float]:
    """Seconds from the earlier act ``a`` to ``b``, or None when it does not precede (a date-only
    kind: not on an earlier calendar day)."""
    if date_only:
        return (_u(b).date() - _u(a).date()).total_seconds() if _u(b).date() > _u(a).date() else None
    return gap.total_seconds() if gap > timedelta(0) else None


def _chains(acts: Sequence[tuple], date_only: Mapping[str, bool]
            ) -> dict[tuple[str, str, str], dict[str, Any]]:
    """(person, kind, prior kind) -> compact summary ``{"acted": set[int], "priors": set[int],
    "lags": list[float], "same_day": int}``.

    Uses a per-record time-sorted sliding window over ``HORIZON + 1 day`` instead of an
    unbounded O(K^2) pair materialization so hot records run in bounded memory.
    """
    by_rec: dict[str, list[int]] = defaultdict(list)
    for i, (_p, _k, _at, rec) in enumerate(acts):
        if rec:
            by_rec[rec].append(i)
    max_gap = HORIZON + timedelta(days=1)
    horizon_s = HORIZON.total_seconds()
    out: dict[tuple[str, str, str], dict[str, Any]] = {}
    for idx in by_rec.values():
        if len(idx) < 2:
            continue
        # Ensure ascending timestamp order for the sliding window (already true for SQL ORDER BY at).
        idx.sort(key=lambda k: acts[k][2])
        n_idx = len(idx)
        left = 0
        for j_pos in range(n_idx):
            j = idx[j_pos]
            person, kind, at, _r = acts[j]
            while left < j_pos and at - acts[idx[left]][2] > max_gap:
                left += 1
            right = j_pos
            while right + 1 < n_idx and acts[idx[right + 1]][2] == at:
                right += 1
            dated_kind = date_only.get(kind, False)
            at_date = _u(at).date()
            for i_pos in range(left, right + 1):
                if i_pos == j_pos:
                    continue
                i = idx[i_pos]
                _p2, kind0, at0, _r0 = acts[i]
                if kind0 == kind and _p2 == person:
                    continue            # the person's own repeat is not a trigger
                gap = at - at0
                if gap < timedelta(0) or gap > max_gap:
                    continue
                dated = dated_kind or date_only.get(kind0, False)
                lag = _lag(gap, dated, at0, at)
                slot = out.get((person, kind, kind0))
                if slot is None:
                    slot = {"acted": set(), "priors": set(), "lags": [], "lag_seen": 0, "same_day": 0}
                    out[(person, kind, kind0)] = slot
                if lag is None:
                    if at_date == _u(at0).date():
                        slot["same_day"] += 1
                elif lag <= horizon_s + (86400 if dated else 0):
                    slot["acted"].add(j)
                    slot["priors"].add(i)
                    seen = slot["lag_seen"]
                    slot["lag_seen"] = seen + 1
                    lags = slot["lags"]
                    if len(lags) < MAX_LAGS_PER_SLOT:
                        lags.append(lag)
                    else:
                        # Deterministic strided replacement keeps lag percentiles representative
                        # without unbounded RAM growth on dense records.
                        pos = seen % MAX_LAGS_PER_SLOT
                        if (seen // MAX_LAGS_PER_SLOT) % 2 == 0:
                            lags[pos] = lag
    return out


def _pct(values: Sequence[float], q: float) -> Optional[float]:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def weekday_p(on_day: int, days: int, weekdays: int) -> Optional[float]:
    """How likely ``on_day`` or more of the person's ``days`` with this act would fall on one
    weekday if the act were spread evenly over the working week (five days, or the ``weekdays``
    they act on when a weekend day is among them): the one-sided binomial tail, times the days
    for picking the busiest one. Near 1: everyday work or too few days to tell; small: the
    weekday stands out."""
    if days < 1:
        return None
    spread = max(5, weekdays)           # the working week, and any weekend day they act on too
    q = 1.0 / spread
    tail = sum(math.comb(days, k) * q ** k * (1 - q) ** (days - k) for k in range(on_day, days + 1))
    return round(min(1.0, tail * spread), 4)


def candidates(acts: Sequence[tuple], since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Every clock and chain candidate of ``acts`` ((person, kind, at, record) rows of the window)
    with its numbers. No threshold: a person-and-kind with one act has its candidate with n = 1."""
    date_only = _date_only(acts)
    weeks = max(1, -(-(_u(until).date() - _u(since).date()).days // 7))
    mine: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    kind_n: dict[str, int] = defaultdict(int)
    for row in acts:
        mine[(row[0], row[1])].append(row)
        kind_n[row[1]] += 1
    out: list[dict[str, Any]] = []
    for (person, kind), rows in sorted(mine.items()):
        days = {_u(r[2]).date() for r in rows}
        per_day = defaultdict(set)
        for r in rows:
            per_day[_u(r[2]).weekday()].add(_u(r[2]).date())
        wd = max(per_day, key=lambda w: (len(per_day[w]), -w))
        on_wd = sum(1 for r in rows if _u(r[2]).weekday() == wd)
        weeks_with = len({d.isocalendar()[:2] for d in per_day[wd]})
        trigger = {"event": "time", "relation": "clock", "weekday": WEEKDAYS[wd]}
        out.append({"scope": person, "kind": kind, "trigger": trigger,
                    "mined": {"acts": len(rows), "days": len(days), "support": round(on_wd / len(rows), 3),
                              "precision": round(weeks_with / weeks, 3), "weeks": weeks,
                              "date_only": date_only[kind],
                              # the evidence: every day it happened on that weekday
                              "dates": sorted(d.isoformat() for d in per_day[wd]),
                              "p_even": weekday_p(len(per_day[wd]), len(days), len(per_day))}})
    kind_total: dict[str, int] = defaultdict(int)
    for _p, k, _at, rec in acts:
        if rec:
            kind_total[k] += 1
    for (person, kind, prior), slot in sorted(_chains(acts, date_only).items()):
        acted = slot["acted"]
        priors = slot["priors"]
        if not acted and not slot["same_day"]:
            continue
        n_person = len(mine[(person, kind)])
        lags = slot["lags"]
        trigger = {"event": f"act:{prior}", "relation": "chain", "horizon_s": int(HORIZON.total_seconds()),
                   "lag_s": {"p50": _pct(lags, 0.5), "p90": _pct(lags, 0.9)}}
        out.append({"scope": person, "kind": kind, "trigger": trigger,
                    "mined": {"acts": n_person, "preceded": len(acted), "support": round(len(acted) / n_person, 3),
                              "precision": round(len(priors) / kind_total[prior], 3) if kind_total[prior] else None,
                              "same_day": slot["same_day"], "date_only": date_only[kind]
                              or date_only.get(prior, False)}})
    return out


def _build_validation_index(acts: Sequence[tuple]) -> dict[str, Any]:
    """Precompute lookup tables once for validating all candidates on the holdout window."""
    by_pk: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    prior_fired: dict[str, int] = defaultdict(int)
    for r in acts:
        by_pk[(r[0], r[1])].append(r)
        if r[3]:
            prior_fired[r[1]] += 1
    date_only = _date_only(acts)
    chains = _chains(acts, date_only)
    return {
        "by_pk": by_pk,
        "prior_fired": prior_fired,
        "chains": chains,
    }


def validation(acts: Sequence[tuple], cand: Mapping[str, Any], since: datetime, until: datetime,
               *, _index: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The candidate counted on ``acts`` of the later third [since, until): fired, acted,
    anticipated, acts (the person's acts of that kind)."""
    person, kind, trig = cand["scope"], cand["kind"], cand["trigger"]
    if _index is not None:
        mine = _index["by_pk"].get((person, kind), ())
    else:
        mine = [r for r in acts if r[0] == person and r[1] == kind]
    base = {"since": since.isoformat(), "until": until.isoformat(), "acts": len(mine)}
    if trig["relation"] == "clock":
        wd = WEEKDAYS.index(trig["weekday"])
        days, d = [], _u(since).date()
        while d < _u(until).date():
            if d.weekday() == wd:
                days.append(d)
            d += timedelta(days=1)
        have = {_u(r[2]).date() for r in mine}
        hit = [d for d in days if d in have]
        return {**base, "fired": len(days), "acted": len(hit),
                "anticipated": sum(1 for r in mine if _u(r[2]).weekday() == wd)}
    prior = trig["event"].split(":", 1)[1]
    if _index is not None:
        slot = _index["chains"].get((person, kind, prior))
        fired = int(_index["prior_fired"].get(prior, 0))
    else:
        date_only = _date_only(acts)
        slot = _chains(acts, date_only).get((person, kind, prior))
        fired = sum(1 for r in acts if r[1] == prior and r[3])
    acted = len(slot["priors"]) if slot else 0
    anticipated = len(slot["acted"]) if slot else 0
    return {**base, "fired": fired, "acted": acted, "anticipated": anticipated}


_UPSERT = f"""
INSERT INTO {SCHEMA}.routines (routine_id, scope, kind, trigger, mined, validated, status, status_reason)
SELECT x.routine_id, x.scope, x.kind, x.trigger, x.mined, x.validated, 'candidate', ''
FROM jsonb_to_recordset(%(v)s::jsonb) AS x(routine_id text, scope text, kind text, trigger jsonb,
                                          mined jsonb, validated jsonb)
ON CONFLICT (routine_id) DO UPDATE SET mined = EXCLUDED.mined, validated = EXCLUDED.validated,
  updated_at = now() WHERE {SCHEMA}.routines.status = 'candidate'"""


def _iter_batches(cur: Any, batch_size: int = FETCH_BATCH_SIZE):
    """Stream rows from a DB cursor in bounded batches, falling back to fetchall for mocks."""
    if hasattr(cur, "fetchmany"):
        while True:
            batch = cur.fetchmany(batch_size)
            if not batch:
                break
            yield batch
    else:
        rows = cur.fetchall()
        if rows:
            yield rows


def mine(pg: Any, since: datetime, until: datetime) -> dict[str, Any]:
    """Mine [since, until): candidates from the first two thirds, validated on the last; every
    candidate is stored once (a ``live`` or ``retired`` routine is never overwritten).

    Streams action rows in batches, precomputes the holdout index once across all candidates,
    and upserts in bounded chunks to keep peak memory small.
    """
    cut = split_at(since, until)
    early: list[tuple] = []
    late: list[tuple] = []
    total_acts = 0
    cur = pg.execute(_acts_sql(), {"since": since, "until": until})
    for batch in _iter_batches(cur, FETCH_BATCH_SIZE):
        for r in batch:
            total_acts += 1
            if r[2] < cut:
                early.append(r)
            else:
                late.append(r)
    cands = candidates(early, since, cut)
    early.clear()
    val_index = _build_validation_index(late) if cands else None
    stored: list[dict[str, Any]] = []
    clock_count = 0
    chain_count = 0
    for c in cands:
        if c["trigger"]["relation"] == "clock":
            clock_count += 1
        elif c["trigger"]["relation"] == "chain":
            chain_count += 1
        v = validation(late, c, cut, until, _index=val_index)
        v["split"] = "by date: first two thirds mined, last third counted"
        c["mined"].update(since=since.isoformat(), until=cut.isoformat())
        stored.append({"routine_id": routine_id(c["scope"], c["kind"], c["trigger"]), **c, "validated": v})
    late.clear()
    for start in range(0, len(stored), UPSERT_BATCH_SIZE):
        chunk = stored[start : start + UPSERT_BATCH_SIZE]
        pg.execute(_UPSERT, {"v": json.dumps(chunk, default=str)})
    return {"status": "ok", "acts": total_acts, "candidates": len(stored),
            "clock": clock_count,
            "chain": chain_count,
            "split": cut.isoformat()}


def set_status(pg: Any, routine_id: str, status: str, by: str) -> bool:
    """The person's switch: ``live`` / ``retired`` / back to ``candidate``. A routine only fires from
    the moment it is live (``updated_at``): triggers older than that are never opened. Returns
    whether a routine had that id."""
    if status not in ("candidate", "live", "retired"):
        raise ValueError(f"not a status a person can set: {status}")
    return pg.execute(f"UPDATE {SCHEMA}.routines SET status = %s, status_reason = %s, updated_at = now() "
                      "WHERE routine_id = %s", (status, f"{status}: set by {by}", routine_id)).rowcount == 1


_FIRE_CHAIN = f"""
SELECT r.routine_id, r.scope, r.kind, t.rec, t.at AS basis_at, r.description, r.mined->>'date_only' AS date_only
FROM {SCHEMA}.routines r
CROSS JOIN LATERAL (
  SELECT a.act_rec AS rec, a.at FROM {keyed(f"{SCHEMA}.actions")} a
  WHERE a.act_key = substr(r.trigger->>'event', 5) AND a.at >= r.updated_at AND a.not_human = ''
    AND a.act_rec IS NOT NULL) t
WHERE r.status = 'live' AND r.trigger->>'relation' = 'chain'
  AND NOT EXISTS (SELECT 1 FROM {keyed(f"{SCHEMA}.actions")} m WHERE m.person = r.scope AND m.act_key = r.kind
                  AND m.act_rec = t.rec AND m.at >= t.at)"""

_FIRE_CLOCK = f"""
SELECT r.routine_id, r.scope, r.kind, g.d::date::text AS rec, g.d AT TIME ZONE 'UTC' AS basis_at, r.description, 'false' AS date_only
FROM {SCHEMA}.routines r
CROSS JOIN LATERAL generate_series((r.updated_at AT TIME ZONE 'UTC')::date::timestamp, (%(now)s::timestamptz AT TIME ZONE 'UTC')::date::timestamp, interval '1 day') g(d)
WHERE r.status = 'live' AND r.trigger->>'relation' = 'clock'
  AND extract(isodow FROM g.d)::int = array_position(ARRAY['Mon','Tue','Wed','Thu','Fri','Sat','Sun'], r.trigger->>'weekday')
  AND NOT EXISTS (SELECT 1 FROM {keyed(f"{SCHEMA}.actions")} m WHERE m.person = r.scope AND m.act_key = r.kind
                  AND (m.at AT TIME ZONE 'UTC')::date = g.d::date)"""


def open_from_routines(pg: Any, now: datetime) -> dict[str, int]:
    """One ``routine`` matter per (live routine, trigger): chain = an act of the trigger's kind on
    a record since the routine went live that the person has not followed with theirs; clock = a
    day of the routine's weekday without their act. The matter's next act is a system write, its
    ``sources.routine`` names the routine; a repeat opens nothing (same owner, kind, subject)."""
    from operating import assist_matters as am
    rows: list[dict[str, Any]] = []
    for sql, params in ((_FIRE_CHAIN, {}), (_FIRE_CLOCK, {"now": now})):
        cur = pg.execute(sql, params)
        cols = [d.name for d in cur.description]
        for r in (dict(zip(cols, x)) for x in cur.fetchall()):
            title_label = routine_title_label(r["kind"])
            rows.append({"owner": r["scope"], "kind": "routine", "subject": f"{r['routine_id']}|{r['rec']}",
                         "sources": {"routine": r["routine_id"], "records": [r["rec"]], "act_kind": r["kind"]},
                         "basis_at": r["basis_at"],
                         "title": f"{title_label} for {r['rec']}",
                         "detail": r["description"] or "your usual step, from what you did before",
                         "next_act": "system_write", "audiences": [], "markings": []})
    return am.upsert(pg, rows)


def _entered_sql() -> str:
    """Routine matters whose act was entered (the acts' fields opened: ``app_seal.relation``)."""
    return f"""
SELECT m.matter_id, 'entered' FROM {SCHEMA}.matters m
WHERE m.kind = 'routine' AND m.state IN ('open', 'unverified') AND EXISTS (
  SELECT 1 FROM {keyed(app_seal.relation("assist.actions"))} a WHERE a.person = m.owner_person AND a.act_key = m.sources->>'act_kind'
    AND a.not_human = '' AND ((a.act_rec = m.sources->'records'->>0 AND a.at >= m.basis_at)
                              OR ((a.at AT TIME ZONE 'UTC')::date = (m.basis_at AT TIME ZONE 'UTC')::date AND m.sources->'records'->>0 ~ '^[0-9]{{4}}-')))"""


def reverify(pg: Any) -> dict[str, int]:
    """A routine matter closes ``entered`` when the person's act of that kind is in the log on
    its record (clock: on its day); nothing else closes it here."""
    from operating import assist_matters as am
    done = pg.execute(_entered_sql()).fetchall()
    return am.set_states(pg, [{"matter": m, "state": "done", "reason": why} for m, why in done]) if done else {}


WRITE_UP = ("Describe in two plain sentences what this person does and when, for the person themself. "
            "Use only the facts below. No advice.\nFACTS: {facts}")

GENERIC_CLOCK_TAUTOLOGY_KINDS = frozenset({
    "mail_sent", "email_sent", "teams_sent", "message_sent", "chat_sent",
    "meeting_attended", "meeting_organized",
})
_CALENDAR_TAUTOLOGY_PAIR = frozenset({"meeting_attended", "meeting_organized"})
# the conventional 5% level: a weekday whose share could come from an even spread this often
# or more is not the person's routine day (a statistical test, not a tuned number)
EVEN_SPREAD_P = 0.05
_WEEKDAY_FULL = {
    "Mon": "Monday", "Tue": "Tuesday", "Wed": "Wednesday", "Thu": "Thursday",
    "Fri": "Friday", "Sat": "Saturday", "Sun": "Sunday",
}
_ROUTINE_KIND_LABELS = {
    "mail_sent": "sending email",
    "email_sent": "sending email",
    "teams_sent": "sending Teams messages",
    "sharepoint_edit": "updating SharePoint files",
    "meeting_attended": "attending meetings",
    "meeting_organized": "organizing meetings",
    "planner_completed": "completing Planner tasks",
    "planner_created": "creating Planner tasks",
    "approval": "reviewing approvals",
    "approval_decision": "reviewing approvals",
    "po_created": "creating purchase orders",
    "po_updated": "updating purchase orders",
    "so_created": "creating sales orders",
    "shipment_posted": "posting shipments",
    "receipt_posted": "posting PO receipts",
    "invoice_entry": "entering supplier invoices",
    "qc_entry": "recording QC test results",
    "qc_test_entered": "recording QC test results",
    "qc_release_checked": "checking QC batch releases",
    "qc_hold": "handling QC holds",
    "batch_released": "releasing production batches",
    "cash_application": "applying cash receipts",
    "sage_oe_shipment": "posting Sage shipments",
    "sage_po_receipt": "posting Sage PO receipts",
    "sage_ar_receipt": "applying Sage cash receipts",
    "sage_ar_invoice": "posting Sage sales invoices",
    "sage_ic_adjustment": "posting Sage inventory adjustments",
    "sage_gl_journal": "posting Sage G/L journals",
}
_ROUTINE_TITLE_LABELS = {
    "mail_sent": "email follow-up",
    "email_sent": "email follow-up",
    "teams_sent": "Teams follow-up",
    "sharepoint_edit": "SharePoint file update",
    "meeting_attended": "meeting preparation",
    "meeting_organized": "meeting setup",
    "planner_completed": "Planner task follow-up",
    "planner_created": "Planner task creation",
    "approval": "approval review",
    "approval_decision": "approval review",
    "po_created": "purchase order creation",
    "po_updated": "purchase order update",
    "so_created": "sales order creation",
    "shipment_posted": "shipment posting",
    "receipt_posted": "PO receipt posting",
    "invoice_entry": "supplier invoice entry",
    "qc_entry": "QC test entry",
    "qc_test_entered": "QC test entry",
    "qc_release_checked": "QC release check",
    "qc_hold": "QC hold review",
    "batch_released": "batch release",
    "cash_application": "cash receipt application",
    "sage_oe_shipment": "Sage shipment posting",
    "sage_po_receipt": "Sage PO receipt",
    "sage_ar_receipt": "Sage cash receipt",
    "sage_ar_invoice": "Sage sales invoicing",
    "sage_ic_adjustment": "Sage inventory adjustment",
    "sage_gl_journal": "Sage G/L journal entry",
}


def split_key(key: str) -> tuple[str, str]:
    """(kind, work type) of an act key (``keyed``); the work type is '' when the act has none."""
    kind, _, work_type = str(key or "").strip().lower().partition(":")
    return kind, work_type


def _about(work_type: str) -> str:
    from operating import workflows as wf
    return f" about {wf.label(work_type)}" if work_type else ""


def _routine_kind_label(kind: str) -> str:
    slug, work_type = split_key(kind)
    base = _ROUTINE_KIND_LABELS.get(slug) or slug.replace("_", " ") or "routine step"
    return base + _about(work_type)


def routine_title_label(kind: str) -> str:
    """Short human-readable noun phrase for a routine kind (used in workflow and matter titles)."""
    slug, work_type = split_key(kind)
    if work_type:
        from operating import workflows as wf
        return wf.label(work_type)
    if slug in _ROUTINE_TITLE_LABELS:
        return _ROUTINE_TITLE_LABELS[slug]
    return slug.replace("_", " ") or "routine"


def _generic(key: str) -> bool:
    """A key that says nothing about the work: a messaging or calendar kind with no work type, or
    with the vocabulary's catch-all (``workflows.json`` ``fallback``)."""
    from operating import workflows as wf
    slug, work_type = split_key(key)
    return slug in GENERIC_CLOCK_TAUTOLOGY_KINDS and (
        not work_type or work_type in set(wf.load()["fallback"].values()))


def is_low_signal_routine(row: Mapping[str, Any]) -> bool:
    """True for low-signal unactivated blank-description candidate routines:
    - Generic communication/calendar kinds (``mail_sent``, ``teams_sent``, ``meeting_attended``,
      ``meeting_organized``) with no work type or the catch-all one (``_generic``): everyone sends
      email/Teams and attends meetings every week, which is not a workflow; the same kind WITH a
      work type (``mail_sent:reporting``) is the person's own kind of work and stays,
    - Everyday work with no routine weekday (``mined.p_even`` at or above ``EVEN_SPREAD_P``),
    - Single-act clock flukes (``mined.acts < 2``),
    - Self-loop chains (``X`` after ``X``, e.g. ``mail_sent`` after ``mail_sent``), chains from or
      to a generic kind, and chains the person follows in half or fewer of their acts of that
      kind or only once (not what they usually do),
    - Calendar-tautology chains (``meeting_attended`` <-> ``meeting_organized``),
    - Holdout-failed candidates (``validated.fired > 0`` and ``validated.acted == 0``)."""
    status = str(row.get("status") or "candidate").strip().lower()
    if status != "candidate":
        return False
    desc = str(row.get("description") or "").strip()
    if desc:
        return False
    kind = str(row.get("kind") or "").strip().lower()
    trig = row.get("trigger") if isinstance(row.get("trigger"), Mapping) else {}
    mined = row.get("mined") if isinstance(row.get("mined"), Mapping) else {}
    validated = row.get("validated") if isinstance(row.get("validated"), Mapping) else {}
    acted = int(validated.get("acted") or 0)
    fired = int(validated.get("fired") or 0)
    if trig.get("relation") == "clock":
        if _generic(kind):
            return True
        if "acts" in mined and int(mined.get("acts") or 0) < 2:
            return True
        if fired > 0 and acted == 0:
            return True
        # everyday work spread over the week is not a weekly routine (``weekday_p``: the chance
        # the busiest weekday holds this many of the days under an even spread)
        p_even = mined.get("p_even")
        if isinstance(p_even, (int, float)) and p_even >= EVEN_SPREAD_P:
            return True
        return False
    raw_ev = str(trig.get("event") or "").strip().lower()
    prior_slug = raw_ev.split(":", 1)[1] if ":" in raw_ev else raw_ev
    if prior_slug and prior_slug == kind:
        return True
    if {split_key(kind)[0], split_key(prior_slug)[0]} == _CALENDAR_TAUTOLOGY_PAIR:
        return True
    if _generic(kind) or _generic(prior_slug):
        return True
    # a routine is what the person USUALLY does after the trigger: more than half of their acts
    # of this kind follow it, and more than once (one coincidence is not "you keep doing this")
    preceded, acts = int(mined.get("preceded") or 0), int(mined.get("acts") or 0)
    if preceded < 2 or 2 * preceded <= acts:
        return True
    if fired > 0 and acted == 0:
        return True
    return False


def synthesize_description(row: Mapping[str, Any]) -> str:
    """Build a concrete plain-English description for a mined routine when its stored
    ``description`` is blank, using ``kind``, ``trigger``, ``mined``, and ``validated``."""
    existing = str(row.get("description") or "").strip()
    if existing:
        return existing
    kind_label = _routine_kind_label(str(row.get("kind") or ""))
    trig = row.get("trigger") if isinstance(row.get("trigger"), Mapping) else {}
    mined = row.get("mined") if isinstance(row.get("mined"), Mapping) else {}
    validated = row.get("validated") if isinstance(row.get("validated"), Mapping) else {}
    acts = int(mined.get("acts") or 0)
    v_acted = int(validated.get("acted") or 0)
    v_fired = int(validated.get("fired") or 0)
    if trig.get("relation") == "clock":
        wd = _WEEKDAY_FULL.get(str(trig.get("weekday") or ""), str(trig.get("weekday") or "weekdays"))
        days = int(mined.get("days") or 0)
        base = f"Regularly handles {kind_label} on {wd}s"
        stats: list[str] = []
        if acts > 0:
            stats.append(f"{acts} {'time' if acts == 1 else 'times'}" + (f" across {days} days" if days > 1 else ""))
        if v_fired > 0:
            stats.append(f"confirmed on {v_acted} of {v_fired} recent {wd}s")
        return f"{base} ({'; '.join(stats)})." if stats else f"{base}."
    raw_ev = str(trig.get("event") or "")
    prior_slug = raw_ev.split(":", 1)[1] if ":" in raw_ev else raw_ev
    prior_label = _routine_kind_label(prior_slug) if prior_slug else "an earlier record update"
    preceded = int(mined.get("preceded") or 0)
    base = f"Follows {prior_label} with {kind_label} on the same record"
    stats = []
    if preceded > 0 and acts > 0:
        stats.append(f"seen in {preceded} of {acts} cases")
    elif acts > 0:
        stats.append(f"seen {acts} {'time' if acts == 1 else 'times'}")
    if v_fired > 0:
        stats.append(f"confirmed in {v_acted} of {v_fired} recent triggers")
    return f"{base} ({'; '.join(stats)})." if stats else f"{base}."


def write_up(pg: Any, call: Any, routine_ids: Sequence[str]) -> dict[str, int]:
    """One model call per named routine (``call(prompt) -> text or None``): its plain description,
    stored only when the model answered; a routine nobody asked about costs nothing."""
    done = failed = 0
    for rid in routine_ids:
        row = pg.execute(f"SELECT kind, trigger, mined, validated FROM {SCHEMA}.routines WHERE routine_id = %s",
                         (rid,)).fetchone()
        if row is None:
            failed += 1
            continue
        facts = json.dumps({"kind": row[0], "trigger": row[1], "counts": row[2], "later_third": row[3]},
                           sort_keys=True, default=str)
        text = call(WRITE_UP.format(facts=facts))
        if not text or not text.strip():
            failed += 1
            continue
        pg.execute(f"UPDATE {SCHEMA}.routines SET description = %s, updated_at = updated_at WHERE routine_id = %s",
                   (" ".join(text.split()), rid))
        done += 1
    return {"written": done, "failed": failed}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``python3 -m operating.assist_routines mine [--days N | --since D --until D]`` (reads and
    writes ``assist.*`` only; run it against the box's table after the actions are loaded)."""
    import argparse
    import sys
    p = argparse.ArgumentParser(prog="python3 -m operating.assist_routines")
    p.add_argument("command", choices=("mine",))
    p.add_argument("--since", default=None)
    p.add_argument("--until", default=None)
    p.add_argument("--days", type=int, default=None,
                   help="Rolling window in days ending at UTC midnight today (avoids shell date subshells)")
    a = p.parse_args(argv)
    import psycopg
    from operating.crypto import comms
    from operating.pg import config

    def when(s: str) -> datetime:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

    if a.days is not None:
        if a.days < 1:
            raise ValueError("--days must be >= 1")
        today_utc = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        until_dt = when(a.until) if a.until else today_utc
        since_dt = when(a.since) if a.since else until_dt - timedelta(days=a.days)
    else:
        if not a.since or not a.until:
            p.error("provide either --days N or both --since and --until")
        since_dt = when(a.since)
        until_dt = when(a.until)

    with psycopg.connect(config.dsn(), autocommit=True) as pg:
        comms.attach(pg)
        print(json.dumps(mine(pg, since_dt, until_dt), sort_keys=True))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
