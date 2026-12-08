"""Team standing: each person's own figures, said in words, never a score and never a box
(owner 12-08: people, not boxes; the percentile formula inside role groups is gone).

Built only from what the Team view already carries per person (``models.TeamPerson``, the
snapshot ``operating.team_activity`` and the reader's alert list), over 7 or 28 days:

* **closed**: their asks and alerts resolved (``alerts_closed``) and the asks addressed to them
  they replied to (``replies_28``);
* **handled in the systems** (``SYSTEM_WORK``): records they created or changed in BC, the
  Portal, Sage, FileMaker and SharePoint, Planner tasks and Mission Control steps. Mail sent,
  Teams messages and meetings are not counted as work done: volume of talk is no contribution;
* **responsiveness**: their median minutes to reply to an ask addressed to them;
* **waiting**: what waits on them now: replies owed, tasks, alerts.

Nobody is placed against anyone: no role, team or title groups people, and no formula turns
the figures into a rank. A list orders people by one figure it names (the Team page says
which); what the figures mean for a person is the reader's judgement, or the Ask's with the
evidence.
"""
from __future__ import annotations

from typing import Any, Optional, Sequence

from . import models as m

SYSTEM_WORK = ("bc", "portal", "sage", "filemaker", "sharepoint", "planner",
               "mc_approvals", "mc_questions", "mc_tasks")
TALK = ("mail_sent", "mail_received", "teams", "meetings")   # never counted as output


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


def _hours(minutes: Optional[int]) -> str:
    if minutes is None:
        return "no reply on record"
    if minutes < 60:
        return f"median reply {minutes} min"
    return f"median reply {minutes / 60:.1f} h"


def standings(people: Sequence[Any], *, days: int = 28) -> dict[str, m.TeamStanding]:
    """key -> the person's own figures over ``days`` (7 or 28), with why in words."""
    window_days = 7 if days == 7 else 28
    out: dict[str, m.TeamStanding] = {}
    measured = any(figures(p, days=window_days)["handled"] for p in people)
    for p in people:
        x = figures(p, days=window_days)
        waiting_n = int(x["waiting"] or 0)
        waiting = f"{waiting_n} waiting on them now" if waiting_n > 0 else "nothing waiting on them now"
        handled = (f", handled {x['handled']} records in the systems" if measured
                   else " (system record actions not measured yet)")
        why = (f"Closed {x['closed']} asks and replied to {x['replies']} in {window_days} days"
               f"{handled}, {_hours(x['reply_minutes'])}, {waiting}.")
        out[p.key] = m.TeamStanding(closed=x["closed"], replies=x["replies"],
                                    handled=x["handled"], reply_minutes=x["reply_minutes"],
                                    waiting=x["waiting"], why=why)
    return out
