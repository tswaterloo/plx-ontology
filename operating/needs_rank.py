"""What needs a person now, learned from what that person actually does (owner 12-02: "Needs you"
had 556 open items for the CEO, months old, waits and recurring Planner tasks among the asks).

One definition of the Needs-you arrangement of a person's open Assist matters, used by Home
(``operator_api.home_needs``) and the nightly judge (``evals.watch.needs``):

``profile(pg, person)``: learned from the person's own history (all of it the readings hold,
no window): every message read as asking THIS person to act (``assist.readings``), and whether
and how soon the person then acted on that thread (their own sent mail or Teams message, a logged
act: ``assist.actions``, never a machine's). From it:

- ``horizon``: the time within which the person does 90% of what they act on (Vince measured
  12-02: 4.9 days over 1,050 acted asks; Ross 2.8 days). Nothing is cut by it: it decides which
  group an item sits in.
- the share of asks the person acted on, per asker (a staff member, a customer or supplier party,
  a named counterpart) and per kind of asker (their manager, a colleague, a customer, a supplier,
  anyone else), each shrunk toward the wider share when there are few cases (``SHRINK``).

``facts(pg, person, matter_ids)``: per open matter, the newest message asking the person (its
asker), how many separate messages asked (a chaser), and how the thread went on after it.

``arrange(items, prof, facts, now)``: each Home row of a matter goes to exactly one group, all of
them returned (nothing dropped, every group reachable):

- ``now``: what to act on, ranked by the learned chance the person acts on it, how recent it is
  against the person's own horizon, a stated due date and chasers;
- ``waiting``: the person waits on someone else; listed only once a nudge is due (the wait's due
  time: a stated date, else the person's measured reply lag, ``assist_waits``), its step "Chase";
- ``later``: a wait whose nudge is not due yet, and a task or promise due further ahead than the
  person's horizon;
- ``older``: "Older, maybe done": no movement for longer than the person's horizon, a later
  message in the thread that asks nobody anything, or a plan that found it handled; each with its
  reason, one click to close or snooze;
- ``recurring``: "Recurring and notices": a task whose title repeats in the person's tasks on
  different dates (a recurring Planner series, learned from the titles and dates themselves,
  never a list of words), and an ask whose message is typed as sent by an app (a Teams
  application) or as bulk mail (the mail store's own flag).

Evidence: isolated-fixture (``operating/tests/test_needs_rank.py``) and the 12-02 measure on the
five pilot people (``/data/scratch/needs-you-1202``)."""
from __future__ import annotations

import datetime as dt
import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

LOG = logging.getLogger(__name__)

HORIZON_SHARE = 0.9      # the horizon: the time within which the person does this share of what they act on
SHRINK = 2.0             # pseudo-cases pulling a thin asker or class share toward the wider one
PROFILE_TTL_S = 3600.0   # a person's learned profile is re-read at most hourly (it moves slowly)
CLASSES = ("manager", "colleague", "self", "customer", "supplier", "outside")

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, "Profile"]] = {}


@dataclass
class Profile:
    """A person's learned acting habits (see the module text)."""
    person: str
    asks: int = 0
    acted: int = 0
    horizon: Optional[dt.timedelta] = None
    horizon_basis: str = ""                # "own" (the person's acted asks) or "everyone" (too few of their own: said)
    by_asker: dict[str, tuple[int, int]] = field(default_factory=dict)
    by_class: dict[str, tuple[int, int]] = field(default_factory=dict)
    manager: Optional[str] = None

    def base(self) -> float:
        return (self.acted + 1.0) / (self.asks + 2.0)

    def class_share(self, cls: str) -> float:
        n, k = self.by_class.get(cls, (0, 0))
        return (k + SHRINK * self.base()) / (n + SHRINK)

    def share(self, asker: str, cls: str) -> tuple[float, int, int]:
        """(learned share, asks, acted) for an asker: their own record shrunk toward their class."""
        n, k = self.by_asker.get(asker, (0, 0)) if asker else (0, 0)
        return (k + SHRINK * self.class_share(cls)) / (n + SHRINK), n, k


# --------------------------------------------------------------------------- reads

_ASKS_SQL = """
WITH a AS (
  SELECT r.thread_key, r.said_at, r.sender_person, r.counterpart_party,
         lower(nullif(btrim(r.counterpart), '')) AS cp
  FROM assist.readings r
  WHERE r.status = 'ok' AND r.needs_act AND (r.actor_person = %(p)s OR %(p)s = ANY(r.also_persons))
    AND r.thread_key IS NOT NULL),
acts AS (SELECT thread_key, at FROM assist.actions
         WHERE person = %(p)s AND not_human = '' AND thread_key IS NOT NULL),
x AS (SELECT a.*, (SELECT min(c.at) FROM acts c WHERE c.thread_key = a.thread_key
                   AND c.at > a.said_at) AS act_at FROM a)
SELECT x.sender_person, x.counterpart_party, x.cp, pk.kind,
       extract(epoch FROM (x.act_at - x.said_at)) AS secs
FROM x LEFT JOIN biz.parties pk ON pk.party_id::text = x.counterpart_party"""

# the time within which everyone does HORIZON_SHARE of what they act on: a person with too few
# acted asks of their own is measured against it (said in ``horizon_basis``)
_EVERYONE_SQL = """
SELECT percentile_cont(%(q)s) WITHIN GROUP (ORDER BY extract(epoch FROM (c.at - r.said_at)))
FROM assist.readings r
CROSS JOIN LATERAL (SELECT min(a.at) AS at FROM assist.actions a WHERE a.person = r.actor_person
                    AND a.thread_key = r.thread_key AND a.at > r.said_at AND a.not_human = '') c
WHERE r.status = 'ok' AND r.needs_act AND r.actor_person IS NOT NULL AND r.thread_key IS NOT NULL
  AND c.at IS NOT NULL"""

_MANAGER_SQL = """
SELECT m.person_id FROM biz.staff s JOIN biz.staff m ON lower(m.email) = lower(s.manager_email)
WHERE s.person_id = %(p)s LIMIT 1"""

MIN_OWN_ACTED = 20   # fewer acted asks of the person's own: the horizon is everyone's (said)


def asker_key(sender_person: Any, party: Any, name: Any) -> str:
    """Who asked, as one key: a staff member, else a customer or supplier party, else the
    counterpart as the reading names it."""
    if sender_person:
        return f"staff:{str(sender_person).strip().lower()}"
    if party:
        return f"party:{party}"
    if name and str(name).strip():
        return f"name:{str(name).strip().lower()}"
    return ""


def asker_class(person: str, manager: Optional[str], sender_person: Any, party_kind: Any) -> str:
    sp = str(sender_person or "").strip().lower()
    if sp and sp == person.lower():
        return "self"
    if sp and manager and sp == manager.lower():
        return "manager"
    if sp:
        return "colleague"
    if party_kind in ("customer", "supplier"):
        return str(party_kind)
    return "outside"


def profile(pg: Any, person: str, *, fresh: bool = False) -> Profile:
    """The person's learned profile (cached ``PROFILE_TTL_S`` per person)."""
    key = person.strip().lower()
    now = time.monotonic()
    if not fresh:
        with _LOCK:
            hit = _CACHE.get(key)
        if hit is not None and now - hit[0] < PROFILE_TTL_S:
            return hit[1]
    got = pg.execute(_MANAGER_SQL, {"p": person}).fetchone()
    prof = Profile(person=key, manager=str(got[0]).lower() if got and got[0] else None)
    lags: list[float] = []
    for sender, party, cp, pkind, secs in pg.execute(_ASKS_SQL, {"p": person}).fetchall():
        acted = secs is not None
        prof.asks += 1
        prof.acted += int(acted)
        if acted:
            lags.append(float(secs))
        a = asker_key(sender, party, cp)
        if a:
            n, k = prof.by_asker.get(a, (0, 0))
            prof.by_asker[a] = (n + 1, k + int(acted))
        c = asker_class(key, prof.manager, sender, pkind)
        n, k = prof.by_class.get(c, (0, 0))
        prof.by_class[c] = (n + 1, k + int(acted))
    if len(lags) >= MIN_OWN_ACTED:
        prof.horizon, prof.horizon_basis = dt.timedelta(seconds=_quantile(lags, HORIZON_SHARE)), "own"
    else:
        row = pg.execute(_EVERYONE_SQL, {"q": HORIZON_SHARE}).fetchone()
        if row and row[0] is not None:
            prof.horizon, prof.horizon_basis = dt.timedelta(seconds=float(row[0])), "everyone"
        else:
            LOG.warning("needs rank: no acted asks on record at all; no horizon for %s", key)
            prof.horizon_basis = "none"
    with _LOCK:
        _CACHE[key] = (now, prof)
    return prof


def _quantile(values: Sequence[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    pos = (len(s) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


# the matter's newest message asking its owner (never the order of ``sources``: a merged promise
# once sat last), how many separate messages of the matter asked, and the newest message of its
# thread after that ask (any sender: whether it asks anyone, who sent it, what it says)
def _facts_sql() -> str:
    """The facts statement, the matters' and readings' sealed columns opened in the database
    (``app_seal.relation`` / ``opened_sql``: exactly this statement while the seal is off)."""
    from operating.crypto import app_seal
    summary = app_seal.opened_sql("r.summary", "assist.readings", "summary", "r", alias="summary")
    return f"""
WITH m AS (
  SELECT m.matter_id, m.owner_person, m.kind, m.basis_at, m.touched_at, m.next_act,
         m.plan_status, m.plan->>'why' AS plan_why, m.title, m.due_at,
         coalesce(m.sources->'check'->>'step', '') AS check_step,
         CASE WHEN jsonb_typeof(m.sources->'readings') = 'array' THEN m.sources->'readings'
              ELSE '[]'::jsonb END AS rs
  FROM {app_seal.relation("assist.matters")} m WHERE m.matter_id = ANY(%(ids)s)),
ask AS (
  SELECT DISTINCT ON (m.matter_id) m.matter_id, r.source, r.thread_key, r.said_at,
         r.sender_person, r.counterpart_party, lower(nullif(btrim(r.counterpart), '')) AS cp,
         r.act_class, cardinality(r.records) AS nrec, r.handles,
         array_remove(array_prepend(r.actor_person, r.also_persons), m.owner_person) AS others
  FROM m, jsonb_array_elements(m.rs) e
  JOIN assist.readings r ON r.source = e->>0 AND r.message_key = e->>1
  WHERE r.status = 'ok' AND r.needs_act AND (r.actor_person = m.owner_person
        OR m.owner_person = ANY(r.also_persons))
  ORDER BY m.matter_id, r.said_at DESC, r.message_key DESC),
-- the person's last act on the thread before the newest ask: asks before it were answered (a
-- chat holds every ask ever made in it; only those since the person last acted are chasers)
last AS (
  SELECT a.matter_id, (SELECT max(c.at) FROM assist.actions c, m WHERE m.matter_id = a.matter_id
          AND c.person = m.owner_person AND c.thread_key = a.thread_key AND c.at < a.said_at
          AND c.not_human = '') AS at
  FROM ask a),
asks AS (
  SELECT m.matter_id, count(DISTINCT r.message_key) AS n
  FROM m JOIN last l USING (matter_id), jsonb_array_elements(m.rs) e
  JOIN assist.readings r ON r.source = e->>0 AND r.message_key = e->>1
  WHERE r.status = 'ok' AND r.needs_act AND (r.actor_person = m.owner_person
        OR m.owner_person = ANY(r.also_persons))
    AND r.said_at > coalesce(l.at, '-infinity'::timestamptz) GROUP BY 1)
SELECT m.matter_id, m.kind, m.basis_at, m.touched_at, m.next_act, m.plan_status, m.plan_why,
       m.title, m.due_at, a.sender_person, a.counterpart_party, a.cp, pk.kind AS party_kind,
       a.act_class, coalesce(a.nrec, 0), coalesce(n.n, 0),
       t.said_at, t.needs_act, t.sender_person, t.summary, t.actor_person,
       coalesce(st.name, pk.name, a.cp) AS asker_name,
       (SELECT string_agg(o.name, ', ' ORDER BY o.name) FROM biz.staff o
         WHERE o.person_id = ANY(a.others)) AS others,
       -- the asking message is typed as sent by an app (a Teams application) or as bulk mail
       CASE WHEN a.source = 'teams_messages' THEN (SELECT bool_or(x.author_kind = 'application')
                 FROM biz.teams_messages x WHERE x.handle = ANY(a.handles))
            WHEN a.source = 'emails' THEN (SELECT bool_or(coalesce(x.is_bulk, false))
                 FROM biz.emails x WHERE x.handle = ANY(a.handles)) END AS notice,
       m.check_step
FROM m
LEFT JOIN ask a USING (matter_id)
LEFT JOIN asks n USING (matter_id)
LEFT JOIN biz.parties pk ON pk.party_id::text = a.counterpart_party
LEFT JOIN biz.staff st ON st.person_id = a.sender_person
LEFT JOIN LATERAL (
  SELECT r.said_at, r.needs_act, r.sender_person, {summary}, r.actor_person
  FROM assist.readings r
  WHERE a.thread_key IS NOT NULL AND r.source = a.source AND r.thread_key = a.thread_key
    AND r.said_at > a.said_at AND r.status = 'ok'
  ORDER BY r.said_at DESC LIMIT 1) t ON true"""

def _tasks_sql() -> str:
    """A person's task titles with their dates, every state (a series is learned from all of
    them); the sealed title opened (``app_seal.relation``)."""
    from operating.crypto import app_seal
    return (f"SELECT m.title, coalesce(m.due_at, m.basis_at) FROM {app_seal.relation('assist.matters')} m "
            "WHERE m.owner_person = %(p)s AND m.kind = 'task'")


@dataclass
class Fact:
    matter_id: str
    kind: str
    basis_at: Optional[dt.datetime]
    touched_at: Optional[dt.datetime]
    next_act: str
    plan_status: str
    plan_why: str
    title: str
    due_at: Optional[dt.datetime]
    asker: str
    asker_class: str
    act_class: str
    records: int
    asks: int
    after_at: Optional[dt.datetime]
    after_asks: Optional[bool]
    after_sender: str
    after_summary: str
    after_actor: str
    notice: bool = False
    asker_name: str = ""
    others: str = ""          # everyone else the asking message asks, by name (several actors)
    check_step: str = ""      # a record check's typed step (``assist_record_checks``: sources.check.step)


def facts(pg: Any, person: str, matter_ids: Sequence[str], prof: Profile) -> dict[str, Fact]:
    if not matter_ids:
        return {}
    out: dict[str, Fact] = {}
    for (mid, kind, basis, touched, nact, pstat, pwhy, title, due, sp, party, cp, pkind, acls,
         nrec, nasks, t_at, t_needs, t_sender, t_summary, t_actor, asker_name, others, notice,
         check_step) in pg.execute(
            _facts_sql(), {"ids": list(matter_ids)}).fetchall():
        out[mid] = Fact(
            matter_id=mid, kind=kind, basis_at=basis, touched_at=touched, next_act=str(nact or ""),
            plan_status=str(pstat or ""), plan_why=str(pwhy or ""), title=str(title or ""), due_at=due,
            asker=asker_key(sp, party, cp),
            asker_class=asker_class(prof.person, prof.manager, sp, pkind) if (sp or party or cp) else "",
            act_class=str(acls or ""), records=int(nrec or 0), asks=int(nasks or 0),
            after_at=t_at, after_asks=t_needs, after_sender=str(t_sender or "").lower(),
            after_summary=str(t_summary or ""), after_actor=str(t_actor or "").lower(),
            notice=bool(notice), asker_name=str(asker_name or ""), others=str(others or ""),
            check_step=str(check_step or ""))
    return out


# Two dates make a series: the one definition of "repeats" (the Projects page uses it too).
SERIES_MIN_DATES = 2


def task_series(pg: Any, person: str) -> dict[str, int]:
    """Series key -> the number of distinct dates its tasks carry (see ``series_key``)."""
    dates: dict[str, set] = {}
    for title, at in pg.execute(_tasks_sql(), {"p": person}).fetchall():
        k = series_key(title)
        if k and at is not None:
            dates.setdefault(k, set()).add(at.date() if isinstance(at, dt.datetime) else at)
    return {k: len(v) for k, v in dates.items()}


def series_key(title: Any) -> str:
    """A task title without its numbers (the dates and counters that differ between the
    occurrences of one recurring task), words only, lower case: two tasks of one person with the
    same key on different dates are one recurring series."""
    words, cur = [], []
    for ch in str(title or "").lower():
        if ch.isalpha():
            cur.append(ch)
        else:
            if cur:
                words.append("".join(cur))
                cur = []
    if cur:
        words.append("".join(cur))
    return " ".join(words)


# --------------------------------------------------------------------------- step

# The one definition of the step a person's matter asks of them (owner 12-02: a direct ask is
# reply, decide or do; "forward" only when someone else clearly owns it). From the typed reading
# of the asking message (``act_class``) and the matter's kind; the plan's first act stands only
# where the reading did not say what the person must do. Value -> the words shown.
STEP_WORDS = {  # guard-ok: display words for typed steps, decide nothing
    "reply": "Reply", "decide": "Decide", "do": "Review task", "enter": "Update record",
    "send": "Send document", "write": "Send follow-up", "forward": "Forward request",
    "chase": "Chase", "prepare": "Prepare update"}
_FROM_READING = {"reply": "reply", "decide": "decide", "do": "do", "send_document": "send",
                 "system_entry": "enter", "follow_up": "write", "forward": "forward"}
_FROM_NEXT_ACT = {"reply": "reply", "forward": "forward", "attach": "send",
                  "system_write": "enter", "ask_person": "decide", "new_message": "write"}

_OBJ_NOUNS = {  # guard-ok: display nouns for typed record object_type in verb+object button copy
    "purchaseorder": "PO",
    "salesorder": "order",
    "batch": "batch",
    "lot": "lot",
    "customer": "account",
    "supplier": "supplier",
    "invoice": "invoice",
    "salesinvoice": "invoice",
    "supplierinvoice": "invoice",
    "product": "product",
    "shipment": "shipment",
}
_DOC_RE = re.compile(  # guard-ok: display-only noun extraction for verb+object button copy; decides no routing or filtering
    r"\b(COA|SDS|BOL|PO|quote|invoice|statement|spec|specs|contract|agreement|"
    r"sample|samples|schedule|pricing|report|timesheet|packing\s+list|document|file)\b",
    re.IGNORECASE,
)
_GENERIC_WHO = frozenset({"them", "someone", "team", "unknown", "none", "n/a", "us", "me"})  # guard-ok: placeholder pronouns omitted from button labels


def _short_who(person: str) -> str:
    raw = " ".join(str(person or "").split()).strip(" .,;:-")
    if not raw or "@" in raw:
        return ""
    if raw.lower() in _GENERIC_WHO:
        return ""
    if len(raw) <= 24:
        return raw
    first = raw.split()[0]
    return first if len(first) <= 24 else ""


def _doc_noun(text: str) -> str:
    m = _DOC_RE.search(text or "")
    if not m:
        return ""
    tok = m.group(1)
    if tok.upper() in ("COA", "SDS", "BOL", "PO"):
        return tok.upper()
    return tok.lower()


def concrete_step_label(
    step: str,
    *,
    next_act: str = "",
    kind: str = "",
    person: str = "",
    title: str = "",
    line: str = "",
    ask: str = "",
    object_type: str = "",
) -> str:
    """Concrete verb+object action label for a Home/Assist item (never generic 'Do it')."""
    who = _short_who(person)
    obj = _OBJ_NOUNS.get(str(object_type or "").strip().lower(), "")
    text = " ".join(x for x in (ask, line, title) if x)
    doc = _doc_noun(text)
    what = doc or obj

    st = str(step or "").strip().lower()
    na = str(next_act or "").strip().lower()

    if st == "prepare":
        return "Prepare update"
    if st == "chase":
        return f"Chase {who}" if who else "Chase thread"
    if st == "reply" or (st in ("", "do") and na == "reply"):
        return f"Reply to {who}" if who else "Reply to message"
    if st == "send" or (st in ("", "do") and na == "attach"):
        if doc:
            return f"Send {doc}"
        return f"Send file to {who}" if who else "Send document"
    if st == "write" or (st in ("", "do") and na == "new_message"):
        return f"Follow up with {who}" if who else "Send follow-up"
    if st == "forward" or (st in ("", "do") and na == "forward"):
        return f"Forward {what}" if what else "Forward request"
    if st == "enter" or (st in ("", "do") and na == "system_write"):
        return f"Update {obj}" if obj else "Update record"

    low = text.lower()
    if re.search(r"\b(?:approv\w*|sign(?:\s+off)?)\b", low):
        return f"Approve {what}" if what else "Approve request"
    if re.search(r"\b(?:confirm\w*|verif\w*)\b", low):
        if who:
            return f"Confirm with {who}"
        return f"Confirm {what}" if what else "Confirm details"
    if st == "decide" or (st in ("", "do") and na == "ask_person"):
        return f"Review {what}" if what else "Review decision"
    if re.search(r"\b(?:send|share|attach|email|provide|supply)\b", low):  # guard-ok: display-only verb+object label phrasing
        if doc:
            return f"Send {doc}"
        return f"Send file to {who}" if who else "Send file"
    if re.search(r"\b(?:reply|respond|answer|get\s+back)\b", low):  # guard-ok: display-only verb+object label phrasing
        return f"Reply to {who}" if who else "Reply to message"
    if re.search(r"\b(?:follow\s*up|chase|nudge|check\s+in)\b", low):  # guard-ok: display-only verb+object label phrasing
        return f"Follow up with {who}" if who else "Send follow-up"
    if re.search(r"\b(?:review|check|inspect|audit|look\s+into|investigat\w*)\b", low):  # guard-ok: display-only verb+object label phrasing
        return f"Review {what}" if what else "Review item"
    if re.search(r"\b(?:update|enter|post|log|record|schedul\w*)\b", low):  # guard-ok: display-only verb+object label phrasing
        return f"Update {obj}" if obj else "Update record"
    if what:
        return f"Review {what}"
    if kind == "task":
        return "Complete task"
    if who:
        return f"Reply to {who}"
    return "Review task"


def step_of(kind: str, act_class: str, next_act: str, records: int = 0,
            check_step: str = "") -> str:
    """The step (a ``STEP_WORDS`` key). A wait is chased; a record check (a PO's mail ahead of
    its records, a batch held in QC: ``assist_record_checks``) takes the step it was opened
    with (``check_step``: prepare, chase, forward, enter); a promise or an assigned task is done
    (12-02 judge: "Decide" or "Enter it" on a Planner task, "Do what you said" were wrong or
    vague); a message's step is what its reading says the person must do, as the reading typed
    it (``do`` stays "Do it" whatever records it names: checking why a fill was missed is not an
    entry); a matter with no reading class takes its typed next act ("nothing" is never a step:
    the fold says when something looks handled). ``records`` is kept for callers; unused."""
    if kind == "wait":
        return "chase"
    if check_step in STEP_WORDS:
        return check_step
    if kind in ("promise", "task"):
        return _FROM_READING.get(act_class, "do")
    if act_class in _FROM_READING:
        return _FROM_READING[act_class]
    return _FROM_NEXT_ACT.get(next_act or "", "do")


# --------------------------------------------------------------------------- arrange

@dataclass
class Placed:
    group: str              # now, waiting, later, older, recurring
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    step: str = ""


def _days(td: dt.timedelta) -> str:
    d = td.total_seconds() / 86400.0
    if d < 1:
        h = max(1, round(td.total_seconds() / 3600.0))
        return f"{h} hour" + ("" if h == 1 else "s")
    n = round(d)
    return f"{n} day" + ("" if n == 1 else "s")


def place(f: Fact, prof: Profile, series: Mapping[str, int], now: dt.datetime,
          *, due_at: Optional[dt.datetime] = None) -> Placed:
    """Where one matter goes and why (see the module text). ``due_at``: the due time Home shows
    (a clamped one), else the matter's own."""
    due = due_at if due_at is not None else f.due_at
    last = max((t for t in (f.touched_at, f.basis_at) if t is not None), default=None)
    quiet = (now - last) if last is not None else None
    horizon = prof.horizon
    step = step_of(f.kind, f.act_class, f.next_act, f.records, f.check_step)
    if f.kind == "task" and series.get(series_key(f.title), 0) >= SERIES_MIN_DATES:
        return Placed("recurring", reasons=[f"repeats on {series[series_key(f.title)]} dates"], step=step)
    if f.notice and f.kind not in ("wait", "promise"):
        return Placed("recurring", reasons=["sent by an app or as bulk mail"], step=step)
    if f.kind == "wait":
        if due is not None and due > now:
            return Placed("later", reasons=[f"a nudge is due {due:%d %b}"], step=step)
        if horizon is not None and due is not None and now - due > horizon and (quiet is None or quiet > horizon):
            return Placed("older", reasons=[f"no answer and no chase for {_days(now - due)} since a nudge was due"],
                          step=step)
        return Placed("waiting", score=_recency(quiet, horizon), reasons=["a nudge is due"], step=step)
    if f.plan_status == "planned" and f.next_act == "nothing":
        # the plan's own words stay in the plan (sealed); the reason says where to read them
        return Placed("older", reasons=["looks handled: the prepared step found it done (its why is on the item)"],
                      step=step)
    if f.kind in ("task", "promise") and horizon is not None and due is not None and due - now > horizon:
        return Placed("later", reasons=[f"due {due:%d %b %Y}"], step=step)
    stated_ahead = due is not None and due >= now - (horizon or dt.timedelta(0))
    if (f.after_at is not None and f.after_asks is False and f.after_sender != prof.person
            and not (due is not None and due > now)):
        return Placed("older", reasons=[f"the thread went on without asking you ({f.after_at:%d %b})"],
                      step=step)
    # a record check is re-read from its records every cycle: still listed means still true, so
    # it is never folded as "maybe done" for being quiet
    if horizon is not None and quiet is not None and quiet > horizon and not stated_ahead \
            and not f.check_step:
        return Placed("older", reasons=[f"no movement for {_days(quiet)}; you act on asks within "
                                        f"{_days(horizon)}" + ("" if prof.horizon_basis == "own"
                                                               else " (as most people here do)")],
                      step=step)
    share, n, k = prof.share(f.asker, f.asker_class or "outside")
    if f.kind == "promise":
        share = prof.base()
    reasons: list[str] = []
    urgency = 1.0
    if due is not None and due <= now + dt.timedelta(days=1):
        urgency *= 2.0
        reasons.append("due " + ("today" if due.date() >= now.date() else f"{due:%d %b}"))
    if f.asks >= 2:
        urgency *= 1.0 + math.log(f.asks)
        reasons.append(f"asked {f.asks} times since you last wrote")
    if f.asker_class == "manager":
        reasons.append("from your manager")
    elif f.asker_class in ("customer", "supplier"):
        reasons.append(f"a {f.asker_class}")
    if n >= 3:
        reasons.append(f"you replied to {k} of {n} of their asks")
    if f.others:
        reasons.append(f"also asked: {f.others}")
    ahead = (due - now) if due is not None and due > now else None
    score = share * urgency * _recency(ahead if ahead is not None else quiet, horizon)
    return Placed("now", score=score, reasons=reasons, step=step)


def _recency(quiet: Optional[dt.timedelta], horizon: Optional[dt.timedelta]) -> float:
    if quiet is None or horizon is None or horizon.total_seconds() <= 0:
        return 1.0
    return math.exp(-max(0.0, quiet.total_seconds()) / horizon.total_seconds())


def _cached_for_tests() -> None:
    with _LOCK:
        _CACHE.clear()


# --------------------------------------------------------------------------- stored (the cycle)

def places_ddl() -> list[str]:
    """Migration 0101's statements (a test holds them equal to the file)."""
    return [
        "CREATE TABLE IF NOT EXISTS assist.matter_places (matter_id text PRIMARY KEY, owner_person text "
        "NOT NULL, grp text NOT NULL CHECK (grp IN ('now', 'waiting', 'later', 'older', 'recurring')), "
        "score double precision NOT NULL DEFAULT 0, step text NOT NULL DEFAULT '', reasons jsonb NOT NULL "
        "DEFAULT '[]', asker_name text NOT NULL DEFAULT '', placed_at timestamptz NOT NULL DEFAULT now())",
        "CREATE INDEX IF NOT EXISTS matter_places_owner ON assist.matter_places (owner_person)",
        "CREATE TABLE IF NOT EXISTS assist.person_profiles (person text PRIMARY KEY, horizon_s double "
        "precision, horizon_basis text NOT NULL DEFAULT '', asks integer NOT NULL DEFAULT 0, acted integer "
        "NOT NULL DEFAULT 0, manager text, by_asker jsonb NOT NULL DEFAULT '{}', by_class jsonb NOT NULL "
        "DEFAULT '{}', at timestamptz NOT NULL DEFAULT now())",
    ]


_PROFILE_ROW = ("SELECT person, horizon_s, horizon_basis, asks, acted, manager, by_asker, by_class, at "
                "FROM assist.person_profiles WHERE person = ANY(%(p)s)")


def _profile_of_row(row: Sequence[Any]) -> tuple[Profile, Any]:
    person, hs, basis, asks, acted, manager, by_asker, by_class, at = row
    return Profile(person=person, asks=int(asks or 0), acted=int(acted or 0),
                   horizon=dt.timedelta(seconds=float(hs)) if hs is not None else None,
                   horizon_basis=basis or "", manager=manager,
                   by_asker={k: (int(v[0]), int(v[1])) for k, v in (by_asker or {}).items()},
                   by_class={k: (int(v[0]), int(v[1])) for k, v in (by_class or {}).items()}), at


def stored_profile(pg: Any, person: str, now: dt.datetime) -> Profile:
    """The person's profile as last stored, learned again when older than ``PROFILE_TTL_S``."""
    import json
    got = pg.execute(_PROFILE_ROW, {"p": [person.lower()]}).fetchone()
    if got is not None:
        prof, at = _profile_of_row(got)
        if at is not None and (now - at).total_seconds() < PROFILE_TTL_S:
            return prof
    prof = profile(pg, person, fresh=True)
    pg.execute(
        "INSERT INTO assist.person_profiles (person, horizon_s, horizon_basis, asks, acted, manager, "
        "by_asker, by_class, at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (person) DO "
        "UPDATE SET horizon_s = EXCLUDED.horizon_s, horizon_basis = EXCLUDED.horizon_basis, asks = "
        "EXCLUDED.asks, acted = EXCLUDED.acted, manager = EXCLUDED.manager, by_asker = EXCLUDED.by_asker, "
        "by_class = EXCLUDED.by_class, at = EXCLUDED.at",
        (prof.person, prof.horizon.total_seconds() if prof.horizon else None, prof.horizon_basis,
         prof.asks, prof.acted, prof.manager, json.dumps(prof.by_asker), json.dumps(prof.by_class), now))
    return prof


_OPEN_SQL = ("SELECT owner_person, matter_id FROM assist.matters WHERE state IN ('open', 'unverified') "
             "AND kind <> 'approval'")


def store(pg: Any, *, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    """Place every open matter of every owner and keep the result (``assist.matter_places``) for the
    API, which may not read what placement reads; rows of matters no longer open are removed.
    Returns the counts by group, the owners placed and those that failed (each logged)."""
    import json
    now = now or dt.datetime.now(dt.timezone.utc)
    by_owner: dict[str, list[str]] = {}
    for owner, mid in pg.execute(_OPEN_SQL).fetchall():
        by_owner.setdefault(str(owner).lower(), []).append(mid)
    out: dict[str, Any] = {"owners": 0, "failed": [], "groups": {}}
    keep: list[str] = []
    for owner, ids in sorted(by_owner.items()):
        try:
            prof = stored_profile(pg, owner, now)
            series = task_series(pg, owner)
            rows = []
            for mid, f in facts(pg, owner, ids, prof).items():
                p = place(f, prof, series, now)
                rows.append({"matter_id": mid, "owner_person": owner, "grp": p.group, "score": p.score,
                             "step": p.step, "reasons": p.reasons,
                             "asker_name": f.asker_name if f.asker_class != "self" else ""})
                out["groups"][p.group] = out["groups"].get(p.group, 0) + 1
            pg.execute(
                "INSERT INTO assist.matter_places (matter_id, owner_person, grp, score, step, reasons, "
                "asker_name, placed_at) SELECT x.matter_id, x.owner_person, x.grp, x.score, x.step, x.reasons, "
                "x.asker_name, %(now)s FROM jsonb_to_recordset(%(rows)s::jsonb) AS x(matter_id text, "
                "owner_person text, grp text, score double precision, step text, reasons jsonb, asker_name "
                "text) ON CONFLICT (matter_id) DO UPDATE SET owner_person = EXCLUDED.owner_person, grp = "
                "EXCLUDED.grp, score = EXCLUDED.score, step = EXCLUDED.step, reasons = EXCLUDED.reasons, "
                "asker_name = EXCLUDED.asker_name, placed_at = EXCLUDED.placed_at",
                {"rows": json.dumps(rows, default=str), "now": now})
            keep.extend(r["matter_id"] for r in rows)
            out["owners"] += 1
        except Exception as exc:  # noqa: BLE001 - said per owner; the others are placed
            LOG.warning("needs rank: placing %s failed (%s)", owner, type(exc).__name__, exc_info=True)
            out["failed"].append({"person": owner, "reason": f"{type(exc).__name__}: {exc}"[:200]})
            keep.extend(ids)                      # their last placement stays until one succeeds
    out["removed"] = pg.execute("DELETE FROM assist.matter_places WHERE NOT (matter_id = ANY(%s))",
                                (keep,)).rowcount or 0
    return out


@dataclass
class StoredPlace:
    group: str
    score: float
    step: str
    reasons: list[str]
    asker_name: str
    placed_at: Optional[dt.datetime]


def read_places(pg: Any, matter_ids: Sequence[str], owners: Sequence[str]
                ) -> tuple[dict[str, StoredPlace], dict[str, tuple[Optional[float], str]]]:
    """What the API may read: the stored placement of ``matter_ids`` and the owners' horizons
    (days, basis)."""
    places = {mid: StoredPlace(grp, float(score or 0), step or "", list(reasons or []), asker or "", at)
              for mid, grp, score, step, reasons, asker, at in pg.execute(
                  "SELECT matter_id, grp, score, step, reasons, asker_name, placed_at FROM "
                  "assist.matter_places WHERE matter_id = ANY(%s)", (list(matter_ids),)).fetchall()}
    horizons = {person: (float(hs) / 86400.0 if hs is not None else None, basis or "")
                for person, hs, basis in pg.execute(
                    "SELECT person, horizon_s, horizon_basis FROM assist.person_profiles WHERE person = ANY(%s)",
                    ([o.lower() for o in owners],)).fetchall()}
    return places, horizons
