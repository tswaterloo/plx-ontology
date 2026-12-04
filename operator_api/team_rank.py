"""Team standing: rank people by real contribution and by need, never
by message counts, each compared only with the people in the same role, and every place said
with the figures it rests on.

Built only from what the Team view already carries per person (``models.TeamPerson``, the
snapshot ``operating.team_activity`` and the reader's alert list), last 28 days:

* **closed**: their asks and alerts resolved (``alerts_closed``: every one on record, as the
  Team view counts them) and the asks addressed to them they replied to (``replies_28``);
* **handled in the systems** (``SYSTEM_WORK``): records they created or changed in BC, the
  Portal, Sage, FileMaker and SharePoint, Planner tasks and Mission Control steps. Mail sent,
  Teams messages and meetings are not work done here: volume of talk is no contribution;
* **responsiveness**: their median minutes to reply to an ask addressed to them
  (``reply_minutes_28``);
* **load**: what waits on them now: replies owed, tasks, alerts (``awaiting_reply`` + ``tasks``
  + ``alerts``); others waiting on them are the people blocked by them.

**Most output** orders people inside their role by the mean of their percentile in *closed* and
in *handled*; **needs support** by the mean of their percentile in *load* and in *slowness*
(a slower median reply ranks higher; no reply on record counts as no information, never fast).
The role is the person's first role, else their team; a role with one person is compared with
everyone and says so. No threshold decides who "needs support": it is an order, every person in
it, with its reasons. Ties keep name order.
"""
from __future__ import annotations

from typing import Any, Iterable, Optional, Sequence

from . import models as m

SYSTEM_WORK = ("bc", "portal", "sage", "filemaker", "sharepoint", "planner",
               "mc_approvals", "mc_questions", "mc_tasks")
TALK = ("mail_sent", "mail_received", "teams", "meetings")   # never counted as output


def role_of(p: Any) -> str:
    roles = [str(r).strip() for r in (getattr(p, "roles", None) or []) if str(r or "").strip()]
    if roles:
        return roles[0]
    for attr in ("team", "job_title", "title", "department"):
        raw = getattr(p, attr, None)
        if isinstance(raw, str):
            first = raw.split(",")[0].strip()
            if first:
                return first
    return "No role"


def figures(p: Any, *, days: int = 28) -> dict[str, Optional[int]]:
    if days == 7:
        d = getattr(p, "d7", None) or {}
        closed = int(getattr(p, "alerts_closed_7", 0) or 0)
        replies = int(getattr(p, "replies_7", 0) or 0)
        reply_minutes = getattr(p, "reply_minutes_7", None)
    else:
        d = getattr(p, "d28", None) or {}
        closed = int(getattr(p, "alerts_closed", 0) or 0)
        replies = int(getattr(p, "replies_28", 0) or 0)
        reply_minutes = getattr(p, "reply_minutes_28", None)
    return {
        "closed": closed,
        "replies": replies,
        "handled": sum(int(d.get(k, 0) or 0) for k in SYSTEM_WORK),
        "reply_minutes": reply_minutes,
        "waiting": int(getattr(p, "awaiting_reply", 0) or 0) + int(getattr(p, "tasks", 0) or 0)
        + int(getattr(p, "alerts", 0) or 0),
    }


def _pct(values: Sequence[Optional[float]], v: Optional[float]) -> Optional[float]:
    """The share of the known values at or below ``v`` (0..1), None for an unknown ``v``."""
    known = [x for x in values if x is not None]
    if v is None or not known:
        return None
    if len(known) == 1:
        return 0.5
    below = sum(1 for x in known if x < v)
    same = sum(1 for x in known if x == v)
    return (below + (same - 1) / 2) / (len(known) - 1)


def _mean(xs: Iterable[Optional[float]]) -> Optional[float]:
    got = [x for x in xs if x is not None]
    return sum(got) / len(got) if got else None


def _hours(minutes: Optional[int]) -> str:
    if minutes is None:
        return "no reply on record"
    if minutes < 60:
        return f"median reply {minutes} min"
    return f"median reply {minutes / 60:.1f} h"


def standings(people: Sequence[Any], *, days: int = 28) -> dict[str, m.TeamStanding]:
    """key -> the person's standing among the people of their role over ``days`` (7 or 28)."""
    window_days = 7 if days == 7 else 28
    groups: dict[str, list[Any]] = {}
    for p in people:
        groups.setdefault(role_of(p), []).append(p)
    out: dict[str, m.TeamStanding] = {}
    for role, members in groups.items():
        pool = members if len(members) > 1 else list(people)
        is_unassigned = role.strip().lower() == "no role"
        if len(members) > 1:
            compared = "Unassigned" if is_unassigned else role
            compared_prose = "unassigned staff" if is_unassigned else role
        else:
            compared = "everyone (only one in this role)"
            compared_prose = compared
        f = {p.key: figures(p, days=window_days) for p in pool}
        col = {k: [f[q.key][k] for q in pool] for k in ("closed", "replies", "handled",
                                                          "reply_minutes", "waiting")}
        has_system_work = any(int(v or 0) > 0 for v in col["handled"])
        scored = []
        for p in pool:
            x = f[p.key]
            closed_replies_pct = _pct(
                [a + b for a, b in zip(col["closed"], col["replies"])],
                x["closed"] + x["replies"],
            )
            output_parts = [closed_replies_pct]
            if has_system_work:
                output_parts.append(_pct(col["handled"], x["handled"]))
            output = _mean(output_parts)
            need = _mean([_pct(col["waiting"], x["waiting"]),
                          _pct(col["reply_minutes"], x["reply_minutes"])])
            scored.append((p, output, need))
        by_output = sorted(scored, key=lambda t: (-(t[1] if t[1] is not None else -1),
                                                  (t[0].name or "").lower()))
        by_need = sorted(scored, key=lambda t: (-(t[2] if t[2] is not None else -1),
                                                (t[0].name or "").lower()))
        out_rank = {t[0].key: i + 1 for i, t in enumerate(by_output)}
        need_rank = {t[0].key: i + 1 for i, t in enumerate(by_need)}
        for p in members:
            x = f[p.key]
            waiting_n = int(x["waiting"] or 0)
            waiting_phrase = f"{waiting_n} currently waiting" if waiting_n > 0 else "none currently waiting"
            if has_system_work:
                why = (f"closed {x['closed']} asks, replied to "
                       f"{x['replies']} and handled {x['handled']} records in the systems in {window_days} "
                       f"days, {_hours(x['reply_minutes'])}, {waiting_phrase}")
            else:
                why = (f"closed {x['closed']} asks in {window_days} days, replied to "
                       f"{x['replies']}, {_hours(x['reply_minutes'])}, {waiting_phrase} "
                       f"(system record actions not measured yet)")
            out[p.key] = m.TeamStanding(
                role="Unassigned" if is_unassigned else role, compared_with=compared, of=len(pool),
                output_rank=out_rank[p.key], need_rank=need_rank[p.key],
                closed=x["closed"], replies=x["replies"], handled=x["handled"],
                reply_minutes=x["reply_minutes"], waiting=x["waiting"],
                why=why[:1].upper() + why[1:] + f" ({out_rank[p.key]} of "
                f"{len(pool)} for output and {need_rank[p.key]} of {len(pool)} for support "
                f"among {compared_prose}).")
    return out
