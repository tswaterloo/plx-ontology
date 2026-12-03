"""Needs-you precision and recall per pilot person, judged by a model against the messages.

Precision: ``n`` of the person's open Assist matters (the items Needs-you and Assist list; MC
approvals left out, as Home leaves them out) drawn at random each night. The judge reads the
item as the app states it, the message it came from (its whole own text, read the way Assist
reads it: ``assist_plan.matter_inputs``) and the later messages of its thread (their stored
readings), and answers: is it a real ask, of this person, still open, and is the suggested next
step sensible.

Visible precision: ``n`` more drawn the same way from the matters Home puts in front of the
person (placed ``now`` or ``waiting`` by ``operating.needs_rank``). The judge is shown each item's
list section and its step in the app's words (``needs_rank.STEP_WORDS``).

Recall: ``m`` of the mail the person received in the last ``days`` days (not bulk, not their
own), drawn at random. The judge reads each whole message and says whether it asks this person
to act. Each real ask is looked up among the person's matters (the same message, or the same
thread); one with none is a miss, with its cause: never read, read as needing no act, read as
someone else's, or read but no item made.

Samples are of this evaluation only (what the app reads is never sampled). Rates count judged
items; an item the judge could not judge is ``unjudged`` and said, never a pass.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Callable, Mapping, Optional, Sequence

from . import judge as jd

PRECISION_SYSTEM = """You audit one item that a work assistant put on a person's "Needs you" list \
at PLX, a contract manufacturer. Read the item, the message or task it came from and the later \
messages of the same thread. Reply with JSON only:
{"real_ask": true|false, "right_owner": true|false, "still_open": true|false|null, \
"action_sensible": true|false|null, "why": "<at most 25 words>"}
- real_ask: the source really asks or needs something done (a reply, a decision, a document, \
an assigned task, a promise to keep, or for a "wait" item a real question/request this person \
sent that still awaits the counterpart's answer); false for newsletters, notices, FYIs, thanks, \
automated mail, status updates, expired optional offers, or when the item misreads the source.
- right_owner: it is this person who owns the next step — for inbound asks, this person must \
act (not the sender, not someone else on the thread); for assigned tasks, this person is listed \
among the task's assignees; for "wait" items ("Waiting on others"), this person is the requester \
who asked the counterpart and would chase for an answer (false if a different colleague owns the \
wait, or if the counterpart was actually asking THIS person to act instead).
- still_open: nothing in the later messages or task status shows it was done, answered or dropped; \
null when there is no way to tell.
- action_sensible: the item's suggested next step fits what is asked; null when none is given."""

RECALL_SYSTEM = """You read one email a person at PLX, a contract manufacturer, received. Reply \
with JSON only: {"asks_person": true|false, "what": "<at most 15 words>"}
asks_person is true only when the message asks or needs THIS person (the mailbox owner) to do \
something: reply, decide, send, approve, fix or follow up. Newsletters, notices, receipts, FYIs, \
thanks and mail where someone else must act are false."""

CONTEXT_CHARS = 24000   # the judge's window per item: past it, the text says what was left out


def _clip(text: str, most: int = CONTEXT_CHARS) -> str:
    return text if len(text) <= most else text[:most] + f"\n[{len(text) - most} more characters not shown to the judge]"


def people(pg: Any, emails: Sequence[str]) -> list[dict[str, Any]]:
    """The configured pilot people as staff rows; one not found is kept with ``missing``."""
    rows = pg.execute("SELECT lower(email), person_id, name, coalesce(title, ''), coalesce(department, '') "
                      "FROM biz.staff WHERE lower(email) = ANY(%s)", ([e.lower() for e in emails],)).fetchall()
    by = {r[0]: {"email": r[0], "person_id": r[1], "name": r[2], "title": r[3], "department": r[4]} for r in rows}
    return [by.get(e.lower(), {"email": e.lower(), "missing": True}) for e in emails]


MATTERS_SQL = """
SELECT m.matter_id, m.kind, m.title, m.detail, m.next_act, m.counterpart, m.basis_at, m.due_at, m.sources,
       r.thread_key, r.said_at
FROM assist.matters m
LEFT JOIN assist.readings r ON jsonb_typeof(m.sources->'readings') = 'array'
     AND r.source = m.sources->'readings'->-1->>0 AND r.message_key = m.sources->'readings'->-1->>1
WHERE m.owner_person = %(p)s AND m.state IN ('open', 'unverified') AND m.kind <> 'approval'
ORDER BY md5(m.matter_id || %(seed)s) LIMIT %(n)s"""

LATER_SQL = """
SELECT said_at, from_side, actor, summary FROM assist.readings
WHERE thread_key = %(t)s AND said_at > %(at)s ORDER BY said_at"""


def _later(pg: Any, thread: Optional[str], at: Any) -> str:
    if not thread or at is None:
        return "later messages: none known (the item has no thread)"
    rows = pg.execute(LATER_SQL, {"t": thread, "at": at}).fetchall()
    if not rows:
        return "later messages in the thread: none"
    return "later messages in the thread:\n" + "\n".join(
        f"- {s:%Y-%m-%d %H:%M} from {side or 'unknown side'}" + (f", asks {actor} to act" if actor else "") + f": {summ}"
        for s, side, actor, summ in rows)


# the section of the person's list an item sits in, as the app names it (needs_rank groups)
GROUP_WORDS = {"now": "Needs you (act on it now)", "waiting": "Waiting on others (a nudge is due)",
               "later": "Later (not due yet)", "older": "Older, maybe done (folded away)",
               "recurring": "Recurring tasks and notices (folded away)"}

# the open matters Home puts in front of the person: placed now or waiting (needs_rank), every one
# of them listed, the sample drawn from them as MATTERS_SQL draws from all
VISIBLE_SQL = MATTERS_SQL.replace("WHERE m.owner_person = %(p)s", "WHERE m.matter_id = ANY(%(ids)s) AND m.owner_person = %(p)s")


def placements(pg: Any, person_id: str) -> dict[str, Any]:
    """matter id -> ``needs_rank.Placed`` for every open matter of the person (one definition: the
    app's own placement, read the same way Home reads it)."""
    from operating import needs_rank as nr
    import datetime as _dt
    ids = [r[0] for r in pg.execute("SELECT matter_id FROM assist.matters WHERE owner_person = %s AND state IN "
                                    "('open', 'unverified') AND kind <> 'approval'", (person_id,)).fetchall()]
    prof = nr.profile(pg, person_id)
    series = nr.task_series(pg, person_id)
    now = _dt.datetime.now(_dt.timezone.utc)
    return {mid: nr.place(f, prof, series, now) for mid, f in nr.facts(pg, person_id, ids, prof).items()}


def precision(pg: Any, person: Mapping[str, Any], n: int, seed: str, spend: jd.Spend,
              ask: Callable[..., Optional[dict]] = jd.verdict, *, visible: bool = False,
              placed: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """``visible``: the sample is drawn from what Home shows in front of the person (placed now or
    waiting), else from every open matter. Each item is shown to the judge with its step and its
    section in the app's own words (``needs_rank``)."""
    from operating import assist_plan
    from operating import needs_rank as nr
    placed = placements(pg, person["person_id"]) if placed is None else placed
    front = [mid for mid, p in placed.items() if p.group in ("now", "waiting")]
    if visible:
        total = len(front)
        got = pg.execute(VISIBLE_SQL, {"p": person["person_id"], "seed": seed, "n": n, "ids": front}).fetchall()
    else:
        total = pg.execute("SELECT count(*) FROM assist.matters WHERE owner_person = %s AND state IN ('open', 'unverified') "
                           "AND kind <> 'approval'", (person["person_id"],)).fetchone()[0]
        got = pg.execute(MATTERS_SQL, {"p": person["person_id"], "seed": seed, "n": n}).fetchall()
    rows = [dict(zip(("matter_id", "kind", "title", "detail", "next_act", "counterpart", "basis_at", "due_at",
                      "sources", "thread_key", "said_at"), r)) for r in got]
    inputs = assist_plan.matter_inputs(pg, [{"matter_id": r["matter_id"]} for r in rows]) if rows else {}
    items = []
    for r in rows:
        p = placed.get(r["matter_id"])
        step = nr.STEP_WORDS.get(p.step, "") if p is not None and p.step else ""
        text = (f"person: {person['name']} ({person.get('title') or person.get('department') or 'staff'})\n"
                f"item kind: {r['kind']}\nitem title: {r['title']}\nitem says: {r['detail']}\n"
                f"list section: {GROUP_WORDS.get(p.group, p.group) if p is not None else 'not placed'}\n"
                f"suggested next step: {step or 'none given'}\nother side: {r['counterpart'] or 'unknown'}\n"
                f"open since: {r['basis_at']:%Y-%m-%d}\n\nTHE SOURCE:\n"
                + (inputs.get(r["matter_id"], {}).get("text") or "(no source text could be read)")
                + "\n\n" + _later(pg, r["thread_key"], r["said_at"]))
        v = ask(PRECISION_SYSTEM, _clip(text), spend, "needs_precision")
        items.append({"matter_id": r["matter_id"], "kind": r["kind"], "age_days": (dt.datetime.now(dt.timezone.utc) - r["basis_at"]).days,
                      "group": p.group if p is not None else None, "step": step,
                      "verdict": v, "title": r["title"][:120]})
    judged = [i for i in items if i["verdict"] is not None]
    good = [i for i in judged if i["verdict"].get("real_ask") and i["verdict"].get("right_owner")
            and i["verdict"].get("still_open") is not False]

    def rate(key: str, want: Any = True) -> Optional[float]:
        k = [i for i in judged if i["verdict"].get(key) is not None]
        return round(100.0 * sum(i["verdict"].get(key) is want for i in k) / len(k), 1) if k else None
    groups: dict[str, int] = {}
    for p in placed.values():
        groups[p.group] = groups.get(p.group, 0) + 1
    return {"open_items": total, "groups": groups, "sampled": len(items), "judged": len(judged), "unjudged": len(items) - len(judged),
            "n": len(judged), "good": len(good), "precision": round(100.0 * len(good) / len(judged), 1) if judged else None,
            "real_ask_pct": rate("real_ask"), "right_owner_pct": rate("right_owner"),
            "still_open_pct": rate("still_open"), "action_sensible_pct": rate("action_sensible"),
            "items": items}


INBOUND_SQL = """
SELECT e.handle, e.object_ids[1] AS oid, e.message_id, e.thread, e.subject, e.sender, e.received_at
FROM biz.emails e
WHERE e.mailbox = %(p)s AND e.received_at >= %(since)s AND e.ai_ok AND NOT e.excluded
  AND NOT coalesce(e.is_bulk, false) AND lower(coalesce(e.sender, '')) <> %(email)s
ORDER BY md5(e.handle || %(seed)s) LIMIT %(m)s"""

COVER_SQL = """
SELECT r.needs_act, r.actor_person, r.thread_key, r.also_persons,
       EXISTS (SELECT 1 FROM assist.matters m WHERE m.owner_person = %(p)s
               AND m.sources->'readings' @> jsonb_build_array(jsonb_build_array('emails', %(k)s::text))) AS same_message,
       EXISTS (SELECT 1 FROM assist.matters m JOIN assist.readings b ON b.source = m.sources->'readings'->-1->>0
               AND b.message_key = m.sources->'readings'->-1->>1
               WHERE m.owner_person = %(p)s AND b.thread_key = r.thread_key) AS same_thread
FROM assist.readings r WHERE r.source = 'emails' AND r.message_key = %(k)s::text"""


def recall(pg: Any, person: Mapping[str, Any], m: int, days: int, seed: str, spend: jd.Spend,
           ask: Callable[..., Optional[dict]] = jd.verdict, now: Optional[dt.datetime] = None) -> dict[str, Any]:
    from operating import assist_readings as ar
    now = now or dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(days=days)
    total = pg.execute("SELECT count(*) FROM biz.emails e WHERE e.mailbox = %(p)s AND e.received_at >= %(since)s AND e.ai_ok "
                       "AND NOT e.excluded AND NOT coalesce(e.is_bulk, false) AND lower(coalesce(e.sender, '')) <> %(email)s",
                       {"p": person["person_id"], "since": since, "email": person["email"]}).fetchone()[0]
    rows = pg.execute(INBOUND_SQL, {"p": person["person_id"], "since": since, "email": person["email"],
                                    "seed": seed, "m": m}).fetchall()
    texts = ar.message_texts(pg, [(r[0], r[1]) for r in rows if r[1]])
    items = []
    for handle, oid, msg_id, _thread, subject, sender, at in rows:
        raw, why = texts.get((handle, oid), (None, "no_text"))
        if raw is None:
            items.append({"handle": handle, "verdict": None, "unread": why})
            continue
        own = ar.own_text(raw, mail=True)[0]
        v = ask(RECALL_SYSTEM, _clip(f"mailbox owner: {person['name']} ({person.get('title') or person.get('department') or 'staff'})\n"
                                    f"from: {sender}\nsubject: {subject}\nreceived: {at:%Y-%m-%d %H:%M}\n\n{own}"),
                spend, "needs_recall")
        item = {"handle": handle, "verdict": v, "subject": str(subject or "")[:100]}
        if v and v.get("asks_person"):
            got = pg.execute(COVER_SQL, {"p": person["person_id"], "k": msg_id or handle}).fetchone()
            if got is None:
                item["covered"], item["miss"] = False, "never_read"
            else:
                needs_act, actor, _t, also, same_msg, same_thread = got
                item["covered"] = bool(same_msg or same_thread)
                if not item["covered"]:
                    asked = person["person_id"] in ([actor] if actor else []) + list(also or [])
                    item["miss"] = ("read_as_no_act" if not needs_act else
                                    "read_as_someone_else" if actor and not asked else "no_item_made")
        items.append(item)
    judged = [i for i in items if i["verdict"] is not None]
    asks = [i for i in judged if i["verdict"].get("asks_person")]
    misses: dict[str, int] = {}
    for i in asks:
        if not i.get("covered"):
            misses[i["miss"]] = misses.get(i["miss"], 0) + 1
    return {"inbound": total, "sampled": len(items), "judged": len(judged), "unjudged": len(items) - len(judged),
            "real_asks": len(asks), "n": len(asks), "covered": sum(bool(i.get("covered")) for i in asks),
            "recall": round(100.0 * sum(bool(i.get("covered")) for i in asks) / len(asks), 1) if asks else None,
            "misses": misses, "items": items}


def run(pg: Any, emails: Sequence[str], *, n: int, m: int, days: int, seed: str, spend: jd.Spend,
        ask: Callable[..., Optional[dict]] = jd.verdict) -> dict[str, Any]:
    out: dict[str, Any] = {"people": {}, "n_per_person": n, "m_per_person": m, "days": days}
    for p in people(pg, emails):
        if p.get("missing"):
            out["people"][p["email"]] = {"status": "unknown_person"}
            continue
        placed = placements(pg, p["person_id"])
        out["people"][p["email"]] = {"name": p["name"], "status": "ok",
                                     "precision": precision(pg, p, n, seed, spend, ask, placed=placed),
                                     "visible": precision(pg, p, n, seed, spend, ask, visible=True, placed=placed),
                                     "recall": recall(pg, p, m, days, seed, spend, ask)}
    vals = [v for v in out["people"].values() if v.get("status") == "ok"]
    pj = sum(v["precision"]["judged"] for v in vals)
    pg_ = sum(v["precision"]["good"] for v in vals)
    ra = sum(v["recall"]["real_asks"] for v in vals)
    rc = sum(v["recall"]["covered"] for v in vals)
    vj = sum(v["visible"]["judged"] for v in vals)
    vg = sum(v["visible"]["good"] for v in vals)
    out["all"] = {"precision": {"n": pj, "pct": round(100.0 * pg_ / pj, 1) if pj else None},
                  "visible_precision": {"n": vj, "pct": round(100.0 * vg / vj, 1) if vj else None},
                  "recall": {"n": ra, "pct": round(100.0 * rc / ra, 1) if ra else None}}
    return out


def public(result: Mapping[str, Any]) -> dict[str, Any]:
    """The scores without item titles or subjects (the status the alarm and the history keep)."""
    def strip(block: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in block.items() if k != "items"}
    return {**{k: v for k, v in result.items() if k != "people"},
            "people": {e: ({**p, "precision": strip(p["precision"]), "recall": strip(p["recall"]),
                            **({"visible": strip(p["visible"])} if "visible" in p else {})}
                           if p.get("status") == "ok" else p) for e, p in result.get("people", {}).items()}}


def dumps(value: Any) -> str:
    return json.dumps(value, default=str, indent=1)
