"""Home's "Needs you": the one per-person model judgement (``operating.needs_judgement``),
shown as the model gave it (owner 12-09; rule 11 WHO DECIDES: the model decides what needs
the person and how soon, the person decides what to set aside).

Sources, both the model's:

* the events the per-person Autopilot pass chose work for (``autopilot_propose`` ->
  the queue's ``needs`` table), read for the reader's own directory ids;
* the reader's own open model alerts on business records (``alert_judge.mine``: private to
  them, re-checked through their door: every class and column class the reason draws on).

No title is cleaned, no kind, section or badge is guessed and no formula ranks: the title,
the reason and the quoted words are the model's; the order is the model's ``when``, newest
first within it (``needs_judgement.order``). Items citing the same record are one item.

The person's own choices (dismiss, back tomorrow) are remembered per reader
(``home_needs.HomeItemStateStore``) and move an item to ``older_items`` with the reason,
as does an event they have written in the conversation since, or whose prepared work the
Autopilot settle pass closed from evidence (an approval decided in Mission Control, a
question answered, their reply: ``Queue.work_closed``, the queue's one record of it); nothing
is dropped. The owner's
app notices (new feedback, unanswered gaps) are typed records of the app, listed in
``recurring_items`` (the app's "Recurring and notices" fold). Mission Control approvals are decided in Mission Control and never
reach this list (the propose pass offers no capability for them here).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote, unquote

from operating import needs_judgement as nj

from . import models as m
from .serving import object_url

LOG = logging.getLogger(__name__)

# typed channel of an event -> the source the payload names (plumbing: a typed value)
_CHANNEL_SOURCE = {"mail": "mail", "email": "mail", "teams": "teams", "planner": "planner"}
_SOURCE_LABEL = {"mail": "Mail", "teams": "Teams", "planner": "Planner", "alerts": "Records",
                 "system": "Workbench", "feedback": "Feedback", "gaps": "Gaps"}
_WHEN_LABEL = {"now": "Now", "today": "Today", "soon": "Soon", "later": "Later",
               nj.UNSTATED: "When not stated"}


def _part(source: str, status: str, *, total: Optional[int] = None, note: str = "",
          as_of: Optional[str] = None) -> m.HomeNeedPart:
    return m.HomeNeedPart(source=source, label=_SOURCE_LABEL.get(source, source), status=status,
                          note=note or None, total=total, as_of=as_of)


def _owner_ids(backend: Any, reader: Any) -> set[str]:
    me = getattr(backend, "_apa_me", None)
    if callable(me):
        return {o for o in me(reader) if o and o != "unknown"}
    from operating.proactive_commitments import owner_ids
    return set(owner_ids(getattr(reader, "key", "")))


def _identities(reader: Any) -> list[str]:
    session = getattr(reader, "session", None)
    raw = [getattr(reader, "email", None), getattr(reader, "key", None),
           getattr(session, "subject_oid", None), *(getattr(session, "identities", ()) or ())]
    return sorted({str(v).strip().lower() for v in raw
                   if v and str(v).strip().lower() not in ("", "unknown")})


# --------------------------------------------------------------------------- the reads
def closed_words(reason: str, at: str) -> str:
    """Why an item is in the older group because its work was closed: the settle pass's own
    reason (a typed code, shown as words) and its day."""
    day = str(at or "")[:10]
    what = " ".join(str(reason or "").replace(":", " ").replace("_", " ").split())
    return (f"Its work was closed{' on ' + day if day else ''}"
            f"{': ' + what if what else ''}.")


def _events(backend: Any, reader: Any) -> tuple[list[nj.Need], m.HomeNeedPart, dict[str, str]]:
    """The reader's event needs and, per item, what the data says happened since (they wrote
    in the conversation after the message: the queue's own ``sent`` digests)."""
    owners = _owner_ids(backend, reader)
    path_of = getattr(backend, "_ap_queue_path", None)
    path = path_of() if callable(path_of) else None
    if not owners:
        return [], _part("work", "off", note="you have no directory id here, so no messages "
                                             "are judged for you"), {}
    if path is None or not Path(path).exists():
        return [], _part("work", "not_run", note="the Autopilot queue is not here yet"), {}
    from operating import autopilot_queue
    queue = autopilot_queue.Queue(path)
    try:
        # the roles' shared lists the reader is in (``pool:<role>``): decided once for the
        # role, each member sees them, said as shared (``_item``)
        pools = getattr(backend, "_apa_pools", None)
        shared = set(pools(reader)) if callable(pools) else set()
        got, bad = nj.read_events(queue.conn, owners | shared)
        # what happened since, from the data: the work prepared for the event was closed by
        # what the settle pass found (``autopilot_engine.settle``: the approval decided, the
        # question answered, the owner's reply ...), or the person wrote in the conversation
        closed = queue.work_closed(owners | shared)
        answered = {}
        for n in got:
            done = closed.get((n.event_id, n.owner))
            if done is not None:
                answered[n.key] = closed_words(*done)
            elif queue.answered_since({"event_id": n.event_id, "owner": n.owner}):
                answered[n.key] = "You have written in this conversation since."
        stamp = queue.meta("propose_note") or {}
    finally:
        queue.close()
    withheld = 0
    if shared and any(n.owner in shared for n in got):
        # a shared need is shown only where the role's prepared item for that event passes
        # the reader's own checks (audience, markings, every cited source: the same read the
        # Autopilot list makes, ``_ap_visible``); unreadable: none shown, said (fail closed)
        visible = getattr(backend, "_ap_visible", None)
        try:
            items = visible(reader, pools=tuple(sorted(shared))) if callable(visible) else None
        except Exception as exc:  # noqa: BLE001 - said on the part, never silent
            LOG.warning("needs you: shared items unreadable: %s", type(exc).__name__)
            items = None
        open_to_me = {str(i.get("event_id")) for i in items or () if i.get("pooled")}
        keep = [n for n in got if n.owner not in shared or n.event_id in open_to_me]
        withheld = len(got) - len(keep)
        got = keep
    note = "; ".join(x for x in (
        f"{bad} kept item(s) could not be read" if bad else "",
        f"{withheld} shared item(s) of your role are not shown: not open to you now"
        if withheld else "") if x)
    return got, _part("work", "partial" if bad else "ok", total=len(got), note=note,
                      as_of=str(stamp.get("at") or "") or None), answered


def record_alerts(backend: Any, reader: Any) -> tuple[list[dict[str, Any]], m.HomeNeedPart]:
    """The reader's own open model alerts as read through their door (``alert_judge.mine``:
    the rows, each with ``judged`` and ``cited``) and the part saying how they were read.
    The one read every surface that lists record alerts makes (Home's Needs you and at-risk
    lines, the Alerts tab, the suggestion cards): the fixed-threshold rules are retired."""
    pool_of = getattr(backend, "pg", None)
    if not getattr(backend, "pg_dsn", None) or not callable(pool_of):
        return [], _part("alerts", "off", note="business records are not connected here")
    from operating import alert_judge
    from operating.assist_workflow_door import workflow_door
    ids = _identities(reader)
    email = next((i for i in ids if "@" in i), "")
    if not email:
        return [], _part("alerts", "off", note="you have no address here, so no record "
                                               "changes are judged for you")
    pool = pool_of()
    with pool.connection() as conn:
        door = workflow_door(conn, email, mailboxes=tuple(_owner_ids(backend, reader)),
                             state_dir=getattr(backend, "state_dir", None))
        if not getattr(door, "authorized", False):
            return [], _part("alerts", "failed", note="your access to business records could "
                                                      "not be decided now")
        rows = alert_judge.mine(conn, door, ids)
        run = conn.execute("SELECT run_at, status, ok_at, now() FROM biz.alert_runs "
                           "WHERE rule = %s", (alert_judge.RULE,)).fetchone()
    if run is None:
        return rows, _part("alerts", "not_run", total=len(rows),
                           note="new activity has not been checked yet, so this list may be "
                                "missing items")
    run_at, status, ok_at, now = run
    # what a person needs to know (12-16: "the last judging run says deferred" was the job's
    # own status): nothing when every change was checked, else that the list may be missing
    # what came in since the last complete check, in plain words
    return rows, _part("alerts", "ok" if status == "ok" else "partial", total=len(rows),
                       note="" if status == "ok" else unchecked_words(ok_at, now),
                       as_of=run_at.isoformat() if hasattr(run_at, "isoformat")
                       else str(run_at))


def unchecked_words(ok_at: Any, now: Any) -> str:
    """The plain line for a Needs-you list some new activity was not checked for yet: since
    the last complete check (``alert_runs.ok_at``), else since checking began."""
    if not hasattr(ok_at, "timestamp") or not hasattr(now, "timestamp"):
        return "some new activity isn't checked yet, so this list may be missing items"
    minutes = max(1, int((now.timestamp() - ok_at.timestamp()) // 60))
    span = (f"{minutes} minute{'s' if minutes != 1 else ''}" if minutes < 90
            else f"{round(minutes / 60)} hours" if minutes < 48 * 60
            else f"{round(minutes / 1440)} days")
    return f"some new activity isn't checked yet, so this list may be missing items from the last {span}"


def _records(backend: Any, reader: Any) -> tuple[list[nj.Need], m.HomeNeedPart]:
    """The reader's own open model alerts through their door, as needs."""
    rows, part = record_alerts(backend, reader)
    return [nj.from_alert(r) for r in rows], part


# --------------------------------------------------------------------------- the items
def _item(n: nj.Need, rank: int, reasons: Sequence[str] = (),
          raci: Any = None) -> m.HomeNeedItem:
    record = n.source == "record"
    from operating.autopilot_queue import pool_role
    role = pool_role(n.owner)
    if role:
        reasons = [*reasons, f"Shared with the {role} role"]
    source = "alerts" if record else _CHANNEL_SOURCE.get(n.channel.lower(), "system")
    links = [m.HomeNeedLink(label=str(c.get("label") or c.get("handle")),
                            href=f"/source?handle={quote(str(c.get('handle')), safe='')}")
             for c in n.cited if c.get("handle")]
    if n.object_type and n.object_id:
        href = object_url(n.object_type, n.object_id)
    elif links:
        href = links[0].href
    else:
        href = "/assist"
    return m.HomeNeedItem(
        id=n.key, kind="alert" if record else "task", source=source,
        source_label=_SOURCE_LABEL.get(source, source), title=n.title,
        line=" ".join(n.why), person=n.sender_name or n.sender or None,
        basis_at=n.at or None, action="check" if record else "do",
        action_label=_WHEN_LABEL[n.when], when=n.when, when_label=_WHEN_LABEL[n.when],
        href=href,
        quote="\n".join(n.evidence) or None, object_id=n.object_id or None,
        object_type=n.object_type or None, event_type=n.capability or None,
        facts=list(n.evidence), links=links, rank=rank, rank_reasons=list(reasons),
        who=m.who_activity(raci.who(n.activity)) if raci is not None and n.activity else None)


def _object_handles(backend: Any, object_ids: Sequence[str]) -> dict[str, str]:
    """``{object id: its current row's handle}`` (``ontology.object_versions``); {} without a
    database. A failed read is logged and gives {} (the items then open in the app only)."""
    from . import assist_routes
    pool = assist_routes._pool(backend) if backend is not None else None
    ids = sorted({o for o in object_ids if o})
    if pool is None or not ids:
        return {}
    try:
        with pool.connection() as pg:
            rows = pg.execute(
                "SELECT DISTINCT ON (object_id) object_id, l1_handle FROM ontology.object_versions "
                "WHERE object_id = ANY(%s) AND superseded_at IS NULL "
                "ORDER BY object_id, recorded_at DESC", (ids,)).fetchall()
            pg.rollback()
    except Exception as exc:  # noqa: BLE001 - logged; the items open in the app
        LOG.warning("needs you: record handles not read: %s", type(exc).__name__)
        return {}
    return {str(o): str(h) for o, h in rows if o and h}


def with_record_links(backend: Any, reader: Any, items: list[m.HomeNeedItem]
                      ) -> list[m.HomeNeedItem]:
    """Each item with where its own record opens in its system for this reader, beside its
    in-app links (12-14 owner: every item with a real home gets "Open in <system>"): the
    item's record (its object's current row) and the records it cites, through the one link
    resolver (``ask_evidence.reader_links``: the reader's own mailbox copy, Teams membership,
    SharePoint grants; an MC approval's gate, task page and pull request). An item whose
    record has no page in its system keeps its in-app links only."""
    own = _object_handles(backend, [i.object_id for i in items if i.object_id])
    cited = {i.id: [unquote(lk.href.split("handle=", 1)[1]) for lk in i.links
                    if lk.href.startswith("/source?handle=")] for i in items}
    wanted = [*own.values(), *(h for hs in cited.values() for h in hs)]
    if not wanted:
        return items
    from .ask_evidence import reader_links
    opens = reader_links(backend, reader, wanted)
    out = []
    for i in items:
        handles = [own.get(i.object_id or ""), *cited[i.id]]
        ext = list(dict.fromkeys(x for h in handles if h for x in opens.get(h, ())))
        out.append(i.model_copy(update={"links": [
            *(m.HomeNeedLink(label=label, href=url) for url, label in ext), *i.links]})
            if ext else i)
    return out


def _set_aside(backend: Any, reader: Any, now: datetime) -> dict[str, str]:
    """item id -> the person's choice still in force, in words (their remembered choice)."""
    from .home_needs import item_state_store
    store = item_state_store(backend)
    out = {}
    for item_id, state, until in store.states(reader.key):
        if state == "closed":
            out[item_id] = "You marked it done."
        elif state == "snoozed":
            try:
                due = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
            except ValueError:
                due = None
            if due is None or due > now:
                out[item_id] = f"You moved it to later{f' (until {until})' if until else ''}."
    return out


def build(backend: Any, reader: Any, feedback_store: Any = None) -> m.HomeNeeds:
    """The reader's one list. Each read's failure is said on its part (the others stand)."""
    from . import home_needs as hn
    reads = {"work": lambda: _events(backend, reader),
             "alerts": lambda: _records(backend, reader),
             "feedback": lambda: hn._feedback(backend, reader, feedback_store),
             "gaps": lambda: hn._gaps(reader)}
    got: dict[str, Any] = {}
    parts: list[m.HomeNeedPart] = []
    with ThreadPoolExecutor(max_workers=len(reads), thread_name_prefix="needs-you") as pool:
        running = {k: pool.submit(f) for k, f in reads.items()}
        for k in reads:
            try:
                got[k] = running[k].result()
            except Exception as exc:  # noqa: BLE001 - said on its part; the others stand
                LOG.warning("needs you: %s unreadable: %s", k, type(exc).__name__, exc_info=True)
                got[k] = None
                parts.append(_part(k, "failed", note=f"{_SOURCE_LABEL.get(k, k)} could not "
                                                     "be read now"))
    events, answered = [], {}
    if got.get("work"):
        events, part, answered = got["work"]
        parts.append(part)
    records = []
    if got.get("alerts"):
        records, part = got["alerts"]
        parts.append(part)
    for k in ("feedback", "gaps"):
        if got.get(k):
            parts.append(got[k][1])
    now = datetime.now(timezone.utc)
    aside = _set_aside(backend, reader, now) if backend is not None else {}
    split = nj.split(nj.merge(events + records), set_aside=aside, answered=answered)
    # the RACI activity the model matched an item to, shown with who does, decides and is
    # told (``org_raci``); read once, only when an item names one (unreadable: said)
    raci = None
    if any(n.activity for n in [*split.current, *(n for n, _ in split.older)]):
        from . import who_tool
        raci, said = who_tool.matrix(backend)
        if raci is None:
            parts.append(_part("who", "failed", note=f"Who does what: {said}"))
    items = [_item(n, i, raci=raci) for i, n in enumerate(split.current, 1)]
    older = [_item(n, i, [why], raci=raci) for i, (n, why) in enumerate(split.older, 1)]
    every_notice = [x for k in ("feedback", "gaps") if got.get(k) for x in got[k][0]]
    # the owner's app notices (feedback, gaps) are ``recurring_items``, the app's "Recurring
    # and notices" fold for asks sent by an app, as the server placed app notices before
    # 12-09; never the main list, whose catch-all section the app labels "Late orders and
    # other alerts" (12-09 owner walk). One set aside goes to the older fold with the reason
    if backend is not None:
        linked = with_record_links(backend, reader, items + older)   # one read for both
        items, older = linked[:len(items)], linked[len(items):]
    notices = [r.model_copy(update={"rank": i}) for i, r in
               enumerate((r for r in every_notice if r.id not in aside), 1)]
    older += [r.model_copy(update={"rank": len(older) + i, "rank_reasons": [aside[r.id]]})
              for i, r in enumerate((r for r in every_notice if r.id in aside), 1)]
    bad = [p for p in parts if p.status not in ("ok", "off")]
    if parts and all(p.status == "failed" for p in parts):
        status, why = "failed", "None of the needs-you sources could be read now."
    elif bad:
        status, why = "partial", "; ".join(f"{p.label}: {p.note or p.status}" for p in bad)
    else:
        status, why = "ok", None
    as_of = sorted(p.as_of for p in parts if p.as_of)

    def facets(rows: Sequence[m.HomeNeedItem], field: str) -> list[m.HomeNeedFacet]:
        counts: dict[str, int] = {}
        for r in rows:
            v = str(getattr(r, field) or "")
            if v:
                counts[v] = counts.get(v, 0) + 1
        return [m.HomeNeedFacet(value=v, label=_SOURCE_LABEL.get(v, v), count=c)
                for v, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    return m.HomeNeeds(
        status=status, why=why, total=len(items), items=items, older_total=len(older),
        older_items=older, older_after_days=hn.STALE_ALERT_DAYS, recurring_total=len(notices),
        recurring_items=notices, later_total=0, later_items=[],
        sources=facets(items, "source"), kinds=facets(items, "kind"),
        people=facets(items, "person"), parts=parts, as_of=as_of[0] if as_of else None)
