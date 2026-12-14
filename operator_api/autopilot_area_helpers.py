"""Pure formatting, projection, gate-score, and persistence helpers for ``operator_api.autopilot_area``.

Kept as a cohesive sibling module (``tests/test_module_size.py``) and re-exported by
``operator_api.autopilot_area`` so every caller and test import path stays unchanged.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from operating import autopilot_engine
from operating import autopilot_events
from operating import autopilot_queue
from operating import autopilot_write as aw
from operating import workflows as wf
from operating.alert_kinds import kind_prepared_by
from operating.assist_matters import clean_note_spacing
from operating.autopilot_records import object_href

from . import models as m
from .auth import Reader
from .presentation import counted_words

MESSAGE_CHARS = 1500      # the message shown beside a prepared reply: the newest one only
SYSTEM_OF_SCHEME = {"graph-mail": "mail", "teams-chat": "teams", "teams-channel": "teams",
                    "mc": "mc", "bc": "bc", "api": "portal", "sharepoint": "sharepoint",
                    "sharepoint-list": "sharepoint", "calendar-event": "meetings",
                    "meeting-transcript": "meetings", "planner-task": "planner"}

# the actions that send the reply itself: an email, or a message posted to the Teams chat
SENDS = frozenset({"send_mail", "send_teams"})

# statuses of an action the write path never performed (nothing was sent or written)
NOT_RUN = frozenset({"dry_run", "needs_confirm", "killed", "refused", "excluded",
                     "not_routine", "unavailable", "rate_limited", "duplicate",
                     "not_performed"})

# what makes an item with nothing to prepare worth the person's look: why, what it holds up,
# what is asked, or the records and where it is decided
ALERT_BASIS = ("reasons", "affected", "options", "links", "evidence", "task", "action", "note")

_ONE_SEGMENT = re.compile(r"^/object/([^/?#]+)/?([?#].*)?$")


def card_href(href: str) -> str:
    """A card link as the app routes it: ``/object/<type>/<id>``. Items prepared before the
    writers named the type say ``/object/<id>`` (Page not found); the id's own prefix is the
    type, so the link is rebuilt from it (preserving any query or fragment). Any other
    address is kept as it is."""
    from urllib.parse import unquote
    one = _ONE_SEGMENT.match(href)
    if one and ":" in unquote(one.group(1)):
        return object_href(unquote(one.group(1))) + (one.group(2) or "")
    return href


def shown_message(text: Any) -> str:
    """The message a prepared reply answers, as shown beside it: the newest message only
    (the quoted thread below it cut, ``learning.reply_core``), at most ``MESSAGE_CHARS``."""
    from operating.learning import reply_core
    core = reply_core(text)
    return core if len(core) <= MESSAGE_CHARS else core[:MESSAGE_CHARS].rstrip() + "..."


def todos_of(prepared: Mapping[str, Any]) -> list[m.AutopilotTodo]:
    """The item's things to do by hand (``autopilot_agent``: a system with no write path,
    a look's question), as the person sees them; one without a ``what`` is no to-do."""
    out = []
    for t in prepared.get("todos") or ():
        if isinstance(t, Mapping) and str(t.get("what") or "").strip():
            out.append(m.AutopilotTodo(system=str(t.get("system") or ""),
                                       record=str(t.get("record") or ""),
                                       what=str(t["what"]).strip()))
    return out


def alert_of(item: Mapping[str, Any], shown: Mapping[str, Any]
             ) -> Optional[m.AutopilotPrepared]:
    """An item with no reply, question or change to prepare (an approval asked of the
    person, a QC hold, a Mission Control question) as an Assist card: what happened, why,
    where it is decided and links to the records. Only Later and Not needed act on it here;
    its decision is taken in its own system (no accept: the write path never runs)."""
    body = shown.get("body") or {}
    prepared = body.get("prepared") or {}
    happened = body.get("happened") or {}
    summary = original = str(prepared.get("summary") or "").strip()
    if not summary or prepared.get("kind") or prepared.get("jobs") or prepared.get("todos") \
            or prepared.get("teams_draft") or prepared.get("your_call") \
            or ((prepared.get("draft") or {}).get("body") if isinstance(
                prepared.get("draft"), Mapping) else prepared.get("draft")):
        return None
    if not any(prepared.get(k) for k in ALERT_BASIS):
        return None   # a summary alone ("nothing to act on") is not a card
    facts, links = decision_view(prepared)
    # one line (and one link) per order, however many systems hold a copy of it: an item
    # made before the handler kept one copy lists the Portal's and BC's records of one order
    affected: list[Mapping[str, Any]] = []
    numbers: set[str] = set()
    for a in prepared.get("affected") or ():
        if not isinstance(a, Mapping):
            continue
        number = autopilot_queue.order_key(a.get("order_number"))
        if number and number in numbers:
            continue
        numbers.add(number)
        affected.append(a)
        facts.append(", ".join(str(a[k]) for k in ("order_number", "customer")
                               if a.get(k)) or "an open order")
    raw = [a for a in prepared.get("affected") or () if isinstance(a, Mapping)]
    if len(affected) < len(raw):
        # a summary written before the copies were folded counts each copy: it says the
        # orders the card lists
        n = len(affected)
        said = "1 open order" if n == 1 else f"{n} open orders"
        summary = re.sub(r"holds up \d+ open orders?", "holds up " + said, summary)
        summary = re.sub(r"\d+ open order\(s\) affected", said + " affected", summary)
    # a source's own "1 open order(s) affected": the plural the count calls for, in every
    # sentence the card says (whatever an old item stored)
    summary = counted_words(summary)
    facts = [counted_words(f) for f in facts]
    options = [str(o) for o in prepared.get("options") or () if isinstance(o, str)]
    if options:
        facts.append("Choices asked: " + "; ".join(options))
    for link in prepared.get("links") or ():
        if isinstance(link, Mapping) and str(link.get("href") or "").startswith("/object/"):
            links.append(m.AutopilotLink(label=str(link.get("label") or "Open"),
                                         href=card_href(str(link["href"]))))
    if not [link for link in links if link.href.startswith("/object/")]:
        named = {str(a.get("object_id")): str(a.get("order_number") or "")
                 for a in affected if a.get("object_id")}
        oids = [str(e.get("object_id")) for e in [
            *(prepared.get("evidence") or ()), *affected,
            prepared.get("task")] if isinstance(e, Mapping) and e.get("object_id")]
        oids = oids or ([str(happened["object_id"])] if happened.get("object_id") else [])
        orders = sum(1 for o in dict.fromkeys(oids) if o.startswith("SalesOrder:"))
        for oid in dict.fromkeys(oids):
            label = {"MCTask": "Open the task", "SalesOrder": "Open the order",
                     "Batch": "Open the lot"}.get(oid.split(":", 1)[0], "Open the record")
            if orders > 1 and named.get(oid):
                # two order links must say which order each one opens
                label = f"Open order {named[oid]}"
            links.append(m.AutopilotLink(label=label, href=object_href(oid)))
    action = prepared.get("action") if isinstance(prepared.get("action"), Mapping) else {}
    note = str(prepared.get("note") or action.get("note") or "").strip()
    # the title is "<workflow>: <summary>": shown above the summary it would say it twice,
    # so the card's heading is the workflow's name and the summary says what happened
    title = str(shown.get("title") or "").strip()
    label = str(body.get("label") or "").strip()
    rest = title[len(label) + 1:].strip() if label and title.startswith(label + ":") else ""
    if title and (title in (summary, original) or (rest and original.startswith(
            rest.rstrip(".…")))):
        title = label
    return m.AutopilotPrepared(
        item_id=item["item_id"], sender=str(happened.get("sender") or ""), channel="system",
        subject=title, kind="alert", summary=summary,
        alert_kind=kind_prepared_by(str(item.get("autopilot") or "")),
        message=counted_words(shown_message(prepared.get("context") or happened.get("snippet"))),
        facts=facts, note=clean_note_spacing(counted_words(note)), links=links,
        created_at=str(item["created_at"]))


def pooled_card(item: Mapping[str, Any], shown: Mapping[str, Any]) -> m.AutopilotPrepared:
    """An item the reader's role holds and nobody has taken (``autopilot_queue.pool_role``):
    what happened and the records only, never its prepared message (that is the taker's
    to check and send once it is theirs). Take it, or leave it to a colleague."""
    body = shown.get("body") or {}
    prepared = body.get("prepared") or {}
    happened = body.get("happened") or {}
    role = autopilot_queue.pool_role(str(item.get("owner") or "")) or ""
    links = [m.AutopilotLink(label=str(link.get("label") or "Open"),
                             href=card_href(str(link["href"])))
             for link in prepared.get("links") or ()
             if isinstance(link, Mapping) and str(link.get("href") or "").startswith("/object/")]
    if not links and happened.get("object_id"):
        links = [m.AutopilotLink(label="Open the record", href=object_href(str(happened["object_id"])))]
    words = role.replace("_", " ")
    return m.AutopilotPrepared(
        item_id=item["item_id"], sender="", channel="system",
        subject=str(body.get("label") or ""), kind="alert",
        summary=str(prepared.get("summary") or "").strip(),
        note=f"No record names who handles this, so it is on everyone in {words}'s list "
             "until one of you takes it.", links=links, pooled=words,
        created_at=str(item["created_at"]))


def decision_view(prepared: Mapping[str, Any]) -> tuple[list[str], list[m.AutopilotLink]]:
    """What a card shows of a prepared decision (an MC approval's recommendation): the
    recommendation word first, then its reasons, and the link to decide it in Mission
    Control (only an address on MC's own task pages; anything else is left out)."""
    from operating import mc_digest
    facts: list[str] = []
    rec = prepared.get("recommendation")
    if isinstance(rec, str) and rec.strip():
        facts.append(f"Recommended: {rec.strip()}")
    facts += [str(r) for r in prepared.get("reasons") or () if isinstance(r, str)]
    links: list[m.AutopilotLink] = []
    mc = prepared.get("mc") if isinstance(prepared.get("mc"), Mapping) else {}
    href = str(mc.get("link") or "")
    if href.startswith(mc_digest.MC_TASKS_URL) and len(href) <= 600 and \
            mc_digest.TASK_ID.match(href[len(mc_digest.MC_TASKS_URL):]):
        links.append(m.AutopilotLink(label="Decide in Mission Control", href=href))
    return facts, links


def carried(rows: Mapping[str, Mapping[str, Any]], replaced: Mapping[str, str],
            keep: Callable[[Mapping[str, Any]], bool] = lambda r: True
            ) -> dict[str, dict[str, Any]]:
    """Rows keyed by item id with each ``keep`` row of a replaced item carried to the item
    replacing it (a pass to a colleague, a snooze: never quietly undone when a newer item
    about the same lot takes its place); the newer item's own row wins."""
    out = {k: dict(v) for k, v in rows.items()}
    for old, row in rows.items():
        new = autopilot_queue.newest_of(old, replaced)
        if new != old and new not in rows and keep(row):
            out[new] = {**row, "item_id": new, "carried_from": old}
    return out


def passed(alert: m.AutopilotPrepared, hands: Mapping[str, Mapping[str, Any]],
           me: set[str]) -> m.AutopilotPrepared:
    """An alert with who passed it to whom (its last ``HAND_FILE`` row)."""
    row = hands.get(alert.item_id)
    if not row:
        return alert
    if row.get("to") in me:
        return alert.model_copy(update={"handed_from": str(row.get("by_name") or "A colleague")})
    return alert.model_copy(update={"handed_to": str(row.get("to_name") or "a colleague")})


def todo_only(prepared: Mapping[str, Any]) -> bool:
    """Whether the item holds only things to do by hand: no reply, question, brief or
    proposed change (its accept is the person's "done", never a write)."""
    from operating import autopilot_jobs as aj
    return bool(todos_of(prepared)) and not (
        prepared.get("draft") or prepared.get("teams_draft") or prepared.get("your_call")
        or prepared.get("brief") or aj.kept(prepared.get("jobs") or ())
        or prepared.get("also_jobs"))


def sender_of(item: Mapping[str, Any]) -> str:
    """The address an item came from, as "never for this sender" keeps it."""
    happened = (item.get("body") or {}).get("happened") or {}
    return str(happened.get("sender") or "").strip().lower()


def decision_sent(dec: Mapping[str, Any], item: Mapping[str, Any]) -> bool:
    """Whether an accepted item's reply went out: the decision's own ``sent`` (only the
    email's or Teams message's own result counts: ``SENDS``); a decision recorded before
    ``sent`` was kept, by its outcomes read against the item's actions in the order they ran
    (a send whose own outcome is done). Anything else (no outcomes, no send step) reads as
    not sent."""
    if "sent" in dec:
        return dec.get("sent") is True
    outcomes = dec.get("outcomes")
    if not isinstance(outcomes, list):
        return False
    kinds = [a.get("kind") for a in aw.actions_of(item)]
    return any(kind in SENDS and status == "done"
               for kind, status in zip(kinds, outcomes))


def item_outcome(statuses: list[str]) -> str | None:
    """One word for an accepted item's actions (in order): ``unknown`` when any did not
    say how it ended (pending, unknown: check before retrying), ``done`` when all were
    done, ``partly_done`` when some were done and another was not (it failed or never ran:
    unavailable, refused...), ``failed`` when one failed and none was done; else the first
    one's (dry_run, killed, refused...). The decision's ``steps`` say which was which."""
    if not statuses:
        return None
    # a status the write path does not name is never read as done or as not run
    if any(s not in NOT_RUN and s not in ("done", "failed") for s in statuses):
        return "unknown"
    if all(s == "done" for s in statuses):
        return "done"
    if "done" in statuses:
        return "partly_done"
    return "failed" if "failed" in statuses else statuses[0]


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _instant(raw: Any) -> Optional[datetime]:
    try:
        out = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else None


def _score(counts: Optional[Mapping[str, Any]]) -> Optional[m.AutopilotScore]:
    if not counts:
        return None
    judged, matched = int(counts.get("judged") or 0), int(counts.get("matched") or 0)
    pct = None
    if judged > 0:
        pct = float((Decimal(matched) * 100 / Decimal(judged)).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP))
    return m.AutopilotScore(judged=judged, matched=matched, percent=pct)


def _gate_doc(path: Path, schema: str) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw.get("roles") or {} if isinstance(raw, dict) and raw.get("schema") == schema \
        else {}


def system_of(item: Mapping[str, Any]) -> str:
    """The system an item's work is in: its prepared entry's system, an MC decision, the
    event's channel, else its first citation's scheme."""
    prepared = (item.get("body") or {}).get("prepared") or {}
    happened = (item.get("body") or {}).get("happened") or {}
    write = prepared.get("write")
    if isinstance(write, Mapping) and write.get("system"):
        return str(write["system"]).lower()
    action = prepared.get("action")
    if isinstance(action, Mapping) and action.get("kind") == "mc_approval":
        return "mc"
    if str(happened.get("object_type") or "") in autopilot_events.TEAMS_TYPES:
        return "teams"
    if ":sage" in str(happened.get("object_id") or "").lower():
        return "sage"
    for cite in item.get("citations") or ():
        scheme = str(cite).split("://", 1)[0]
        if scheme in SYSTEM_OF_SCHEME:
            return SYSTEM_OF_SCHEME[scheme]
    return "other"


def _person_name(role: str) -> str:
    """A ``person:<address>`` role's person, by the address's first word; '' for an opaque
    id or UUID so the directory name lookup resolves it instead."""
    from operating.assist_matters import name_from_token
    raw = role[len("person:"):].strip()
    local = raw.split("@", 1)[0] if "@" in raw else raw
    return name_from_token(local)


def _known_workflows() -> list[str]:
    """Every workflow name the catalogue holds; none when it cannot be read (the filter
    then offers the workflows the page shows)."""
    try:
        return sorted(wf.names())
    except Exception:  # noqa: BLE001 - an unreadable catalogue only narrows the filter
        return []


def draft_roles(draft: Mapping[str, Any], docs: Mapping[str, Mapping[str, Any]]
                ) -> dict[str, frozenset[str]]:
    """Person role -> its workflows in draft: an address names ``person:<address>``; a
    person id names the person role whose members are exactly that id."""
    out: dict[str, frozenset[str]] = {}
    for who, flows in draft.items():
        role = f"person:{who}"
        if "@" not in who:
            role = next((r for r, v in docs.items() if r.startswith("person:") and
                         [str(x).lower() for x in v.get("members") or ()] == [who]), "")
        if role:
            out[role] = frozenset(out.get(role, frozenset()) | set(flows))
    return out


def _choice_row(cid: str, label: str, flows: tuple[str, ...],
                on: Mapping[str, tuple[str, Any]]) -> m.AutopilotDraftChoice:
    """One choice of prepared work as it stands for one person (``on``: their
    ``autopilot_write.prepared_for`` entry): on when any workflow of it is prepared for
    them (so its off reaches what the Draft file turned on), ``partly`` when not all are
    (a workflow of ``DRAFT_NEVER`` is never one a switch turns on, so it does not decide
    the row); set by the owner when any of it is on only through the Draft file."""
    counted = [f for f in flows if f not in autopilot_engine.DRAFT_NEVER]
    live = [f for f in counted if f in on]
    is_on = bool(live)
    by_owner = any(on[f][0] == aw.BY_OWNER for f in live)
    since = max((str(on[f][1] or "") for f in live), default="") \
        if is_on and not by_owner else ""
    return m.AutopilotDraftChoice(choice=cid, label=label, on=is_on,
                                  partly=is_on and len(live) < len(counted),
                                  by_owner=by_owner, since=since or None)


def _with_mode(row: m.AutopilotDraftChoice, flows: tuple[str, ...],
               mine: Mapping[str, Any], chosen: Mapping[tuple[str, str], Any], me: Any,
               gate: Optional[aw.WriteGate], conditions: Any = None
               ) -> m.AutopilotDraftChoice:
    """The reader's own choice row with its mode (``operating.assist_modes``), whether
    auto is earned for any of it, its replay score against the bar and the limits the
    reader set on its auto (``operating.assist_switches``)."""
    from operating import assist_modes as am
    return row.model_copy(update={
        "mode": am.mode_of(flows, mine, chosen, me),
        "auto_ok": bool(am.earned(gate, me, flows)),
        "score": _judged_bar(am.score(gate, me, flows), gate) if gate is not None else None,
        "conditions": m.AutopilotSwitchConditions(**conditions.as_dict())
        if conditions is not None and not conditions.empty() else None})


class _Cleared:
    """The people exclusion as ``autopilot_engine.draft_owners`` asks it: unavailable when
    it is missing or cannot decide, and whether a person id is clear of it."""

    def __init__(self, guard: Any) -> None:
        self.guard = guard
        try:
            self.unavailable = "absent" if guard is None else guard.unavailable
        except Exception:  # noqa: BLE001 - undecidable: unavailable
            self.unavailable = "undecidable"

    def identity_clear(self, oid: str) -> bool:
        try:
            return not self.guard.is_excluded(oid)
        except Exception:  # noqa: BLE001 - undecidable: not clear
            return False

    def participant_clear(self, oid: str) -> bool:
        """Someone who only took part in an item: not withheld when serving (business rule
        2026-11-21); the owner of the data is ``identity_clear``'s."""
        return True


def _identities(reader: Reader) -> set[str]:
    """The signed-in session's own identities (addresses and ids), lower case."""
    session = getattr(reader, "session", None)
    held = {str(v).lower() for v in getattr(session, "identities", ()) or ()}
    employee = getattr(session, "employee", None)
    if getattr(employee, "object_id", None):
        held.add(str(employee.object_id).lower())
    return held


def _countdown(entry: Optional[Mapping[str, Any]], flow: str,
               rules: Optional[Mapping[str, Any]], gate: Optional[aw.WriteGate] = None
               ) -> Optional[m.AutopilotCountdown]:
    """The replay counts against the gate, and the category's judged score beside them:
    it passes only when both do, as the write gate decides."""
    if not rules:            # unreadable rules: no countdown, nothing is performed
        return None
    try:
        found = aw.countdown(entry, flow, rules)
    except Exception:  # noqa: BLE001 - unreadable rules: no countdown, never a guess
        return None
    if not found:
        return None
    from operating import autopilot_judged
    from operating.assist_switches import choice_of
    every = (gate.judged.get((autopilot_judged.ALL, choice_of(flow) or ""))
             if gate is not None else None)
    found["passes"] = bool(found["passes"] and gate is not None and gate.judged_all(flow))
    return m.AutopilotCountdown(**found, judged_score=_judged_bar(every, gate)
                                if gate is not None else None)


def _judged_bar(score: Any, gate: aw.WriteGate) -> Optional[m.AutopilotScoreBar]:
    """A category's judged score (``autopilot_judged.Score``) against the gate's bar, with
    where and when it was measured."""
    if score is None:
        return None
    bar = _bar((score.judged, score.matched), gate)
    return bar.model_copy(update={"source": score.source, "measured_on": score.measured_on,
                                  "window": list(score.window),
                                  "scope": score.scope}) if bar else None


def _bar(counts: Optional[tuple[int, int]], gate: aw.WriteGate) -> Optional[m.AutopilotScoreBar]:
    """Counts against the gate's bar, the percentage with one decimal (Decimal, half up)."""
    if not counts:
        return None
    judged, matched = int(counts[0]), int(counts[1])
    pct = float((Decimal(matched) * 100 / Decimal(judged)).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP)) if judged > 0 else None
    return m.AutopilotScoreBar(judged=judged, matched=matched, percent=pct,
                               need_judged=gate.minimum,
                               need_percent=float(gate.precision * 100))


def _principals(reader: Reader) -> str:
    from .autopilot_api import _principals as found
    return found(reader)


def _write_json(path: Path, doc: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
