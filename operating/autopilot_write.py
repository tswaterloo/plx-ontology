"""Autopilot write path: one executor that performs an autopilot's prepared item in the
owning system, once the item's workflow passed its write gate for the item's person and that
person switched it on for themselves.

Everything here ships OFF. An item is performed live only when every one of these holds,
checked in this order (the first that fails decides the outcome; every outcome is a row
of the audit log):

1. **Kill switches**: the global one (``KILL_ENV`` or ``KILL_FILE`` in the state dir, and
   the autopilot's own ``PLX_AUTOPILOT_OFF``/``autopilot.off``, in the state dir or the
   control directory beside the autopilot queue) and the per-workflow one
   (``WORKFLOW_KILL_ENV`` or ``WORKFLOW_KILL_FILE``): ``killed``.
2. **Rules** (``RULES_FILE``, ``load_rules``): a rules document this code does not
   understand refuses everything (``refused``).
3. **Action** (``actions_of``): the item's prepared write spec, MC approval or drafted
   message, as one or more actions of a known kind; anything else is ``refused``.
4. **People exclusion**: the owner and every address the action reaches or acts for are
   cleared by the people-exclusion guard; an unavailable guard, an excluded person or an
   undecidable tenant identity refuses it (``excluded``).
5. **Routine only** (``routine``): never money, prices, credit, permissions, migrations,
   production changes, new customers or vendors, legal or people matters, an incomplete
   or judgment-call item, a workflow the history shows people split on, or any kind,
   operation or MC scope the rules do not list (``not_routine``).
6. **Write gate** (``write_state``): the workflow passed >= 90% on >= 15 judged items on
   held-out days (``record_scores``: fresh days from ``fresh_from``, or a past window of
   ``clean_windows``, ``held_out_kind``), the item's person
   switched the workflow on for themselves (``set_opt_in``: an ``opt_in`` row they wrote,
   never one written for them; off by default) and has not paused everything
   (``set_paused``), the host's master switch ``MASTER_ENV=1`` is on, and the owner
   opened the action's system with its flag file ``live-<system>`` in the control
   directory (``control_dir``, ``live_systems``; dry run per system until a person creates
   it). Unattended, an action that commits money, a quantity or a date
   (``autopilot_commitments``) stays a dry run. An opt-in does not outlive its gate
   (``suspend_lapsed``: off until they switch it on again); nobody else can switch a
   person's workflow on, the owner included (told of a first pass once, ``notices``).
   Otherwise the action is a ``dry_run`` with the exact request it would send.
   A person's approval of the exact item (``Approval``) stands in for this gate: the owner's
   per-kind switch (``APPROVED_ENV``) decides, money or a judgment call (step 5) only with
   each reason acknowledged, the approver the item's owner, cleared by the exclusion.
7. **Rate limit** per workflow (hour and day, live attempts in the audit log):
   ``rate_limited``.
8. **Idempotency**: the key is the digest of the item, kind, target and exact payload; a
   key already ``done``, ``failed``, ``pending`` or ``unknown`` is never sent again
   (``duplicate``; ``pending``/``unknown`` wait for a person to reconcile).
9. **Adapter** (``operating.autopilot_write_adapters``): the exact request and the exact
   undo request (``undo_request``, with ``{response:...}`` placeholders for what only the
   system's answer holds) are on every ``dry_run`` and live row; live, ``unavailable`` when
   the system has no write transport here; otherwise a ``pending`` row, the one request,
   and the outcome row with the filled inverse request where the system can undo
   (``undo``). An adapter may name people it acts for (Planner assignees, event
   attendees): they are cleared in step 4 like every recipient.

The audit log (``AUDIT_FILE``) is the hash-chained append-only journal of
``card_actions.Journal``: what, where, why, citations, result, key, mode. Nothing in this
module sends HTTP; adapters receive injected transports.

CLI (it sets no switch and switches nobody's workflow on: a person does that in the app)::

    python3 -m operating.autopilot_write status --state DIR
    python3 -m operating.autopilot_write record-scores --state DIR --run OUT_RUN
    python3 -m operating.autopilot_write notices --state DIR
    python3 -m operating.autopilot_write ack-notice --state DIR --role R --workflow W
    python3 -m operating.autopilot_write run --state DIR --queue QUEUE [--item ID]

Evidence label of tests: ``injected-transport``; live-unverified.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Iterable, Mapping, Sequence

from operating import autopilot as ap
from operating import autopilot_engine
from operating import autopilot_queue
from operating import autopilot_commitments as ac
from operating.autopilot_commitments import _keys, _strings
from operating import autopilot_write_adapters as wa
from operating.card_actions import Journal

RULES_FILE = Path(__file__).with_name("autopilot_write_rules.json")
RULES_SCHEMA = "plx-autopilot-write-rules/v1"
WRITE_GATE_FILE = "autopilot-write-gate.json"
WRITE_GATE_SCHEMA = "plx-autopilot-write-gate/v1"
AUDIT_FILE = "autopilot-writes/audit.jsonl"
UNDO_FILE = "autopilot-writes/undo-store.jsonl"   # an undo's words the audit keeps as digests
# a replaced document's prior bytes, one owner-only file each (the undo store's row names
# its digest), removed once undone or after UNDO_KEEP: the store stays small
UNDO_BLOBS = "autopilot-writes/undo-blobs"
UNDO_KEEP = timedelta(days=30)
MASTER_ENV = "PLX_AUTOPILOT_WRITES"              # "1": the owner's master switch
OPT_IN_EVENTS = ("opt_in", "opt_in_paused", "opt_in_suspended")
KILL_ENV = "PLX_AUTOPILOT_WRITES_OFF"
KILL_FILE = "autopilot-writes.off"
WORKFLOW_KILL_ENV = "PLX_AUTOPILOT_WRITES_OFF_WORKFLOWS"
WORKFLOW_KILL_FILE = "autopilot-writes-off.json"  # {"workflows": [...]}
APPROVED_ENV = "PLX_APPROVED_WRITES"             # kinds the owner opened to approved writes
CONTROL_ENV = "PLX_AUTOPILOT_CONTROL_DIR"         # default: <state>/../autopilot
LIVE_FLAG = "live-{system}"                       # the owner's per-system go-live file
MC_LIVE_ENV = "PLX_AUTOPILOT_MC_LIVE"              # set only by opened_environ (live-mc)
# the owner's second switch for BC Production (owner 11-11: BC writes go to the real
# company, no sandbox): with ``live-bc`` it opens Production, and then only for a named
# person's confirmed approval of the exact item, never for the unattended gate
BC_PRODUCTION_FLAG = "live-bc-production"
BC_PRODUCTION_ENV = "PLX_AUTOPILOT_BC_PRODUCTION"  # set only by opened_environ
# the flag a kind goes live under (mail and Teams by their own name, both MC kinds as mc)
FLAG_SYSTEM = {"mc_approval": "mc", "mc_task": "mc", "send_mail": "mail",
               "send_teams": "teams", "bc_write": "bc", "sage_write": "sage",
               "portal_write": "portal", "filemaker_write": "filemaker",
               "planner_write": "planner", "calendar_write": "calendar",
               "sharepoint_write": "sharepoint"}
KINDS = ("mc_approval", "mc_task", "send_mail", "send_teams", "bc_write", "sage_write",
         "portal_write", "filemaker_write", "planner_write", "calendar_write",
         "sharepoint_write")
WRITE_SYSTEMS = {"mc": "mc_task", "bc": "bc_write", "sage": "sage_write",
                 "portal": "portal_write", "filemaker": "filemaker_write",
                 "planner": "planner_write", "calendar": "calendar_write",
                 "sharepoint": "sharepoint_write"}
OWN_MAILBOX = frozenset({"calendar"})     # systems written only in the item owner's mailbox
SETTLED = frozenset({"done", "failed"})
UNSURE = frozenset({"pending", "unknown"})
# a blank the drafter left for the person (operating.autopilot_agent's rule: a few words in
# square brackets naming one piece, "[ship date]", "[yes or no]"); never a mail tag
# ("[EXTERNAL]", "[SPAM]"), a footnote "[1]", an address, a link or an inline image
_BRACKETED = re.compile(r"\[([^\[\]\n]{1,80})\]")
_MAIL_TAGS = frozenset({"external", "ext", "external email", "external sender", "spam",
                        "suspected spam", "suspicious", "caution", "warning", "secure",
                        "encrypt", "encrypted", "confidential", "sensitive", "bulk",
                        "newsletter", "phish", "phishing", "marketing", "fyi"})


def placeholders(text: Any) -> list[str]:
    """The unfilled blanks the drafter left in ``text`` (see ``_BRACKETED``)."""
    out = []
    for m in _BRACKETED.finditer(str(text or "")):
        inner = m.group(1).strip()
        low = inner.lower()
        if not inner or not re.search(r"[a-z]", inner) or len(inner.split()) > 12 \
                or re.search(r"[@/\\]|://", inner) or low in _MAIL_TAGS \
                or low.startswith(("cid:", "mailto:", "image:", "http", "www.")):
            continue
        out.append(inner)
    return out


_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+")
_SERVICE = re.compile(r"^(?:sp_|agent:|svc[_:-]|service[_:-])", re.IGNORECASE)
_ROLE_FLOW = re.compile(r"^[a-z0-9_:@.-]{1,120}$")


@dataclass(frozen=True)
class Approval:
    """A named person's approval of this exact item, given in the app (the approvals desk
    or an accept in the autopilot studio). ``by``: the approver's identities (lower-case
    email, Entra object id); ``acknowledged``: the not-routine reasons the person was shown
    and accepted (``routine``'s exact strings: money, prices and judgment calls run only
    when each reason was acknowledged); ``origin``: ``autopilot`` (an autopilot prepared
    the item) or ``instruction`` (the reader typed the instruction it was drafted from).

    Policy: a person approving the exact item is enough; the
    approver must be the item's owner, the person the write acts as (an instruction's
    reader may approve their own drafted write; an autopilot's item needs its owner's
    approval as before); the people-exclusion guard must clear the approver (fail closed).
    An approval replaces the replay gate only: kill switches, the people exclusion, the
    adapter's checks, the owner's per-kind switch (``APPROVED_ENV``), rate limits and
    idempotency all still apply."""

    by: tuple[str, ...]
    acknowledged: tuple[str, ...] = ()
    origin: str = "autopilot"
    # the person confirmed that this accept performs the item live (a second request in
    # the app, after the page said so): without it an item that would go live is not
    # performed (``needs_confirm``), so a single keystroke or a bulk accept never writes
    confirmed_live: bool = False
    # Runtime-only reader bound by the prepared desk. Never part of a model action.
    portal_current: Callable[[Mapping[str, Any]], bool] | None = None


def approved_kinds(environ: Mapping[str, str]) -> set[str]:
    """Kinds the owner opened to person-approved writes (``APPROVED_ENV``); none by
    default, and an unknown name opens nothing."""
    names = {k.strip() for k in str(environ.get(APPROVED_ENV) or "").split(",")}
    return {k for k in names if k in KINDS}


def approver_refused(guard: Any, owner: str, approval: "Approval | None") -> str | None:
    """Why ``approval`` does not stand for this item (None: it does)."""
    if approval is None:
        return None
    if approval.origin not in ("autopilot", "instruction"):
        return "approval_origin_unknown"
    ids = [str(i).strip().lower() for i in approval.by
           if isinstance(i, str) and i.strip()] if isinstance(approval.by, tuple) else []
    if not ids or len(ids) > 4:
        return "approver_unknown"
    if not owner or owner.lower() not in ids:
        return "approver_not_owner"
    if guard is None or getattr(guard, "unavailable", "unavailable"):
        return "exclusion_unavailable"
    try:
        decided = [i for i in ids if guard.decides(i)]
        if not decided:
            return "approver_undecided"
        if any(guard.is_excluded(i) for i in decided):
            return "approver_excluded"
    except Exception:  # noqa: BLE001 - a guard that cannot answer clears nobody
        return "exclusion_error"
    return None


class RulesInvalid(ValueError):
    """The rules document is not one this code understands: nothing is performed."""


# ------------------------------------------------------------------ rules

def load_rules(path: Path | None = None) -> dict[str, Any]:
    """The routine rules, validated: schema, gate numbers, every action kind known, every
    term class an action names defined and compilable."""
    try:
        raw = json.loads(Path(path or RULES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RulesInvalid(f"unreadable: {type(error).__name__}") from None
    if not isinstance(raw, dict) or raw.get("schema") != RULES_SCHEMA:
        raise RulesInvalid("schema")
    try:
        gate = raw["gate"]
        precision, minimum = Decimal(str(gate["precision"])), int(gate["min_judged"])
        # never looser than the product gate (90% on 15)
        if precision < autopilot_engine.GATE_PRECISION or minimum < autopilot_engine.GATE_MIN_JUDGED:
            raise RulesInvalid("gate looser than the product gate")
        _held_out_windows(raw)
        classes = {name: [re.compile(rx, re.IGNORECASE) for rx in rxs]
                   for name, rxs in raw["term_classes"].items()}
        for kind, spec in raw["actions"].items():
            if kind not in KINDS:
                raise RulesInvalid(f"unknown action kind {kind}")
            for name in spec.get("deny_term_classes") or ():
                if name not in classes:
                    raise RulesInvalid(f"unknown term class {name}")
        limits = raw["rate_limits"]
        int(limits["per_hour"]), int(limits["per_day"])
        [str(f).lower() for f in raw["deny_fields"]]
        list(raw.get("contested_workflows") or ())
    except RulesInvalid:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, re.error) as error:
        raise RulesInvalid(f"malformed: {type(error).__name__}") from None
    return {**raw, "_classes": classes}


# ------------------------------------------------------------------ actions

def _shaped(spec: Mapping[str, Any], maps: Sequence[str], lists: Sequence[str]) -> bool:
    """Every named field is absent or of its shape (a mapping, a list): anything else makes
    the action ``unknown`` so the executor refuses it rather than raising mid-run."""
    return (all(spec.get(k) is None or isinstance(spec.get(k), Mapping) for k in maps)
            and all(spec.get(k) is None or isinstance(spec.get(k), (list, tuple))
                    for k in lists))


def _norm_lines(payload: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    for nav in ("salesOrderLines", "purchaseOrderLines"):
        if nav in out and "lines" not in out:
            out["lines"] = out.pop(nav)
    return out


# an email's attached files: documents the person's Ask made (``operator_api.
# assistant_tools``), each named by the digest of its bytes as the file store names it
ATTACHMENT_KEYS = frozenset({"file_id", "name", "content_type", "size", "sha256",
                             "content_b64", "people"})
MOST_ATTACHMENTS = 5
ATTACHMENT_BYTES = 3_000_000   # Graph sendMail takes a message under about 4 MB
ATTACHMENT_TYPES = frozenset({
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/pdf"})


def attachments_of(raw: Any) -> list[dict[str, Any]]:
    """A mail's attachments as prepared (``ATTACHMENT_KEYS`` each, the bytes in
    ``content_b64``; ``prepared_writes`` checks them at prepare, ``actions_of`` again
    before any send): ValueError unless each is whole: its bytes decode, their SHA-256 is
    its ``sha256`` and names its ``file_id``, its size and type are a document's, and
    ``people`` lists the addresses it names (in the payload, so ``_addresses`` gives them
    to the people exclusion as the send runs)."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > MOST_ATTACHMENTS:
        raise ValueError(f"at most {MOST_ATTACHMENTS} attachments, each a file the Ask "
                         "made (plx.make_document).")
    out, total = [], 0
    for entry in raw:
        if not isinstance(entry, Mapping) or set(entry) != ATTACHMENT_KEYS:
            raise ValueError("an attachment is a file the Ask made: name it by its file_id.")
        held = str(entry["content_b64"])
        if held.startswith("blob:sha256:"):
            # the bytes kept apart by the prepared-writes desk (``Desk._stash``), checked
            # against their digest when read back and again as they are sent
            digest, size = str(entry["sha256"]), entry["size"]
        else:
            try:
                data = base64.b64decode(held, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("an attachment's bytes are unreadable.") from None
            digest, size = hashlib.sha256(data).hexdigest(), len(data)
        if digest != entry["sha256"] or entry["file_id"] != "f_" + digest[:24] \
                or type(size) is not int or entry["size"] != size \
                or entry["content_type"] not in ATTACHMENT_TYPES \
                or not str(entry["name"] or "").strip() or not isinstance(entry["people"], list) \
                or not all(isinstance(p, str) and "@" in p for p in entry["people"]):
            raise ValueError("an attachment is not the file it names.")
        total += size
        out.append({k: entry[k] for k in sorted(ATTACHMENT_KEYS)})
    if total > ATTACHMENT_BYTES:
        raise ValueError("the attachments are too large to send together.")
    return out


def actions_of(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The actions an item's prepared work stands for, in the order they run (an entry
    before the message that confirms it). Unknown shapes give ``{"kind": "unknown"}``."""
    work = (item.get("body") or {}).get("prepared") or {}
    happened = (item.get("body") or {}).get("happened") or {}
    out: list[dict[str, Any]] = []
    act = work.get("action")
    if isinstance(act, Mapping):
        if act.get("kind") == "mc_approval":
            out.append({"kind": "mc_approval", "system": "mc", "operation": "approval_decide",
                        "target": {"task_id": act.get("task_id"), "gate_id": act.get("gate")},
                        "payload": {"scope": act.get("scope"),
                                    "proposal": act.get("proposal"),
                                    "note": "Routine approval by the owner's autopilot."},
                        "people": [act.get("requested_by")],
                        "recommendation": work.get("recommendation")})
        else:
            out.append({"kind": "unknown", "detail": str(act.get("kind"))[:40]})
    spec = work.get("write")
    if isinstance(spec, Mapping) and not _shaped(
            spec, ("target", "payload", "precondition"), ("people",)):
        out.append({"kind": "unknown", "detail": "write:malformed"})   # refused, not raised
    elif isinstance(spec, Mapping):
        kind = WRITE_SYSTEMS.get(str(spec.get("system") or ""), "unknown")
        target = dict(spec.get("target") or {})
        if spec.get("system") in OWN_MAILBOX:
            target["user"] = item.get("owner")      # never another person's mailbox
        if spec.get("system") == "mc":
            target["acting_for"] = item.get("owner")  # whose opt-in authorizes the call
        out.append({"kind": kind, "system": spec.get("system"),
                    "operation": spec.get("operation"), "target": target,
                    "people": [p for p in spec.get("people") or () if isinstance(p, str)],
                    "payload": _norm_lines(spec.get("payload") or {}),
                    "precondition": spec.get("precondition"),
                    "reason": spec.get("reason")})
    draft = work.get("draft")
    if isinstance(draft, Mapping) and not _shaped(draft, (), ("to", "cc", "members")):
        out.append({"kind": "unknown", "detail": "draft:malformed"})
    elif isinstance(draft, Mapping) and draft.get("channel") in ("email", "mail"):
        to = [t.get("address") if isinstance(t, Mapping) else t for t in draft.get("to") or ()]
        cc = [t.get("address") if isinstance(t, Mapping) else t for t in draft.get("cc") or ()]
        payload = {"to": [a for a in to if a], "cc": [a for a in cc if a],
                   "subject": draft.get("subject"), "body": draft.get("body")}
        try:
            files = attachments_of(draft.get("attachments"))
        except ValueError:
            out.append({"kind": "unknown", "detail": "draft:attachments"})
        else:
            if files:
                payload["attachments"] = files
            out.append({"kind": "send_mail", "system": "graph", "operation": "send_email",
                        "target": {"sender": item.get("owner")}, "payload": payload,
                        "unknown_domains": list(draft.get("unknown_domains") or ())})
    elif isinstance(draft, Mapping) and draft.get("channel") == "teams":
        if draft.get("team_id") or draft.get("channel_id"):
            where = {"team_id": draft.get("team_id"), "channel_id": draft.get("channel_id")}
            operation = "channel_message"
        else:
            where, operation = {"chat_id": draft.get("chat_id")}, "chat_message"
        out.append({"kind": "send_teams", "system": "graph", "operation": operation,
                    "target": {**where, "user": item.get("owner")},
                    "payload": {**where, "body": draft.get("body")},
                    "people": list(draft.get("members") or ())})
    elif isinstance(draft, Mapping) and draft and "choice" not in draft:
        out.append({"kind": "unknown", "detail": f"draft:{str(draft.get('channel'))[:20]}"})
    for a in out:
        # the person the item answers is acted on too: cleared like every recipient
        a["people"] = [p for p in [*(a.get("people") or ()), happened.get("sender")] if p]
    return out


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str)


def idempotency_key(item: Mapping[str, Any], action: Mapping[str, Any]) -> str:
    """The same item, kind, target and exact payload always give the same key."""
    body = {"item": item.get("item_id"), "kind": action.get("kind"),
            "operation": action.get("operation"), "target": action.get("target"),
            "payload": action.get("payload")}
    return "aw_" + hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()[:32]


# ------------------------------------------------------------------ routine

def _known(domains: Iterable[str], happened: Mapping[str, Any]) -> set[str]:
    sender = str(happened.get("sender") or "").lower()
    return {d.lower() for d in domains} | ({sender.rsplit("@", 1)[1]} if "@" in sender else set())


def routine(rules: Mapping[str, Any], item: Mapping[str, Any], action: Mapping[str, Any],
            workflow: str, known_domains: Iterable[str] = ()) -> list[str]:
    """Why the action is not routine ([]: routine). Conservative: anything the rules do not
    list, any term class or deny field that matches, an incomplete or judgment-call item.
    An item prepared in a session that read outside text waits for the person's acknowledged
    confirm (``taint.outbound_holds``: what it would carry out is theirs to check)."""
    from operating import taint
    held = taint.outbound_holds(item)
    kind = action.get("kind")
    spec = (rules.get("actions") or {}).get(kind)
    if not spec:
        return [f"kind_not_routine:{kind}", *held]
    why: list[str] = list(held)
    work = (item.get("body") or {}).get("prepared") or {}
    happened = (item.get("body") or {}).get("happened") or {}
    if workflow in set(rules.get("contested_workflows") or ()):
        why.append("contested_workflow")
    if work.get("gaps"):
        why.append("incomplete:gaps")
    if work.get("warning"):       # a check flagged the draft: the person reads it, it never goes alone
        why.append("incomplete:flagged")
    if work.get("recommendation") not in (None, "approve") and kind != "mc_approval":
        why.append(f"judgment_call:{work.get('recommendation')}")
    text = "\n".join([str(item.get("title") or ""), str(work.get("summary") or ""),
                      str(happened.get("subject") or ""),
                      str((happened.get("fields") or {}).get("reason") or ""),
                      str((happened.get("fields") or {}).get("title") or ""),
                      str(action.get("reason") or ""), *_strings(action.get("payload"))])
    for name in spec.get("deny_term_classes") or ():
        if any(rx.search(text) for rx in rules["_classes"][name]):
            why.append(f"term:{name}")
    # a draft or an entry holding a [blank] only the person can fill waits for them:
    # never sent or written by itself with the bracket in it (every kind with text)
    if kind != "mc_approval" and any(placeholders(t) for t in _strings(action.get("payload"))):
        why.append("incomplete:placeholder")
    if kind == "mc_approval":
        scope = (action.get("payload") or {}).get("scope") or {}
        if not isinstance(scope, Mapping) or scope.get("kind") not in spec.get("scope_kind_in", ()):
            why.append(f"mc_scope_not_routine:{(scope or {}).get('kind') if isinstance(scope, Mapping) else None}")
        if action.get("recommendation") not in spec.get("recommendation_in", ()):
            why.append(f"no_precedent:{action.get('recommendation')}")
        if "risk_in" in spec:
            # the requester's own risk statement (MC proposal.risk); unstated is not routine
            proposal = (action.get("payload") or {}).get("proposal")
            risk = proposal.get("risk") if isinstance(proposal, Mapping) else None
            if risk not in spec["risk_in"]:
                why.append(f"mc_risk_not_routine:{risk}")
    elif kind in ("send_mail", "send_teams"):
        payload = action.get("payload") or {}
        n = len(payload.get("to") or ()) + len(payload.get("cc") or ())
        if kind == "send_mail" and not 1 <= n <= int(spec.get("max_recipients", 1)):
            why.append(f"recipients:{n}")
        if spec.get("known_domains_only"):
            # a counterpart already in the conversation or a tenant domain; a new one is a
            # judgment call
            known = _known(known_domains, happened)
            new = [a for a in [*(payload.get("to") or ()), *(payload.get("cc") or ())]
                   if "@" not in str(a) or str(a).rsplit("@", 1)[1].lower() not in known]
            if new or action.get("unknown_domains"):
                why.append("unknown_domain")
    else:
        ops = spec.get("operations") or {}
        op = ops.get(str(action.get("operation") or ""))
        if op is None:
            why.append(f"operation_not_routine:{action.get('operation')}")
        else:
            need = op.get("require_precondition")
            if need and not (action.get("precondition") or {}).get(need):
                why.append(f"precondition_missing:{need}")
            lines = (action.get("payload") or {}).get("lines") or ()
            if len(lines) > int(op.get("max_lines", 0) or 10 ** 6):
                why.append(f"lines:{len(lines)}")
            if op.get("known_domains_only"):
                # an address outside the tenant and the conversation is a judgment call
                known = _known(known_domains, happened)
                found = _EMAIL.findall("\n".join(_strings(action.get("payload"))))
                if any(a.rsplit("@", 1)[1].lower() not in known for a in found):
                    why.append("unknown_domain")
        deny = [f.lower() for f in rules.get("deny_fields") or ()]
        hits = sorted({k for k in _keys(action.get("payload")) if any(d in k.lower() for d in deny)})
        if hits:
            why.append("field:" + ",".join(hits[:5]))
    return why


# ------------------------------------------------------------------ people

def excluded(guard: Any, owner: str, people: Iterable[str], internal: Iterable[str] = ()
             ) -> str | None:
    """Why the action may not run for these people (None: cleared). The owner must be
    decided and not excluded; every other address must not be excluded, and an address on
    a tenant domain the guard cannot decide is refused (fail closed)."""
    if guard is None or getattr(guard, "unavailable", "unavailable"):
        return "exclusion_unavailable"
    domains = {d.lower() for d in internal}
    known = getattr(guard, "known_domains", None)
    try:
        if callable(known):
            domains |= {str(d).lower() for d in known()}
        if not owner or not guard.decides(owner) or guard.is_excluded(owner):
            return "owner_not_cleared"
        if "@" in owner:
            domains.add(owner.rsplit("@", 1)[1].lower())
        for person in dict.fromkeys(str(p).lower() for p in people if p):
            if _SERVICE.match(person) and "@" not in person:
                continue                       # an MC service principal, not a person
            if guard.decides(person):
                if guard.is_excluded(person):
                    return "person_excluded"
            elif "@" not in person or person.rsplit("@", 1)[1] in domains:
                return "person_undecided"
    except Exception:  # noqa: BLE001 - a guard that cannot answer clears nobody
        return "exclusion_error"
    return None


def _addresses(item: Mapping[str, Any], action: Mapping[str, Any]) -> list[str]:
    """Everyone the action reaches or names: its people, and every address in its
    payload, reason and the item's title and summary."""
    work = (item.get("body") or {}).get("prepared") or {}
    found = list(action.get("people") or ())
    for text in [*_strings(action.get("payload")), str(action.get("reason") or ""),
                 str(item.get("title") or ""), str(work.get("summary") or "")]:
        found += _EMAIL.findall(text)
    return [a.lower() for a in found if isinstance(a, str)]


# ------------------------------------------------------------------ the write gate

def _instant(value: str) -> datetime:
    out = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if out.tzinfo is None:
        raise ValueError("naive instant")
    return out


def _held_out_windows(rules: Mapping[str, Any]) -> tuple[datetime, list[tuple[datetime, datetime]],
                                                     list[tuple[datetime, datetime]]]:
    """``fresh_from``, the clean past windows and the tuned windows of the rules, checked:
    a clean window is a past span (it ends by ``fresh_from``) with its evidence written down
    that overlaps no window a tuning run used (``tuned_windows``). Anything else
    is ``RulesInvalid`` (nothing is performed then)."""
    fresh_from = _instant(rules["fresh_from"])
    tuned = []
    for w in rules.get("tuned_windows") or ():
        lo, hi = _instant(w["from"]), _instant(w["until"])
        if not lo < hi or not str(w.get("why") or "").strip():
            raise RulesInvalid("tuned window")
        tuned.append((lo, hi))
    clean = []
    for w in rules.get("clean_windows") or ():
        lo, hi = _instant(w["from"]), _instant(w["until"])
        if not lo < hi <= fresh_from or not str(w.get("evidence") or "").strip():
            raise RulesInvalid("clean window")
        if any(lo < t_hi and t_lo < hi for t_lo, t_hi in tuned):
            raise RulesInvalid("clean window overlaps a tuned window")
        clean.append((lo, hi))
    return fresh_from, clean, tuned


def held_out_kind(window: Sequence[Any], rules: Mapping[str, Any]) -> str | None:
    """``fresh`` when a scored window starts at or after ``fresh_from``, ``historical`` when
    it lies inside one of the rules' ``clean_windows`` (past days never tuned on), else None
    (or cannot be read: never counted)."""
    try:
        lo, hi = _instant(window[0]), _instant(window[1])
        fresh_from, clean, tuned = _held_out_windows(rules)
    except (KeyError, IndexError, ValueError, TypeError, RulesInvalid):
        return None
    if not lo < hi or any(lo < t_hi and t_lo < hi for t_lo, t_hi in tuned):
        return None
    if lo >= fresh_from:
        return "fresh"
    if any(c_lo <= lo and hi <= c_hi for c_lo, c_hi in clean):
        return "historical"
    return None


def _flows(raw: Any) -> dict[str, dict[str, int]] | None:
    try:
        flows = {str(f): {"judged": int(v["judged"]), "matched": int(v["matched"])}
                 for f, v in (raw or {}).items()}
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    if any(not 0 <= c["matched"] <= c["judged"] for c in flows.values()):
        return None
    return flows


def role_counts(entry: Mapping[str, Any], rules: Mapping[str, Any]) -> dict[str, Any] | None:
    """One role's admitted counts, re-checked at every read: the sum over its scored
    windows (``parts``; a gate file from before parts is one part) that are held out under
    the rules now (``held_out_kind``). Parts that overlap would count a day twice: None then,
    as for unreadable counts (the gate passes nothing for the role). None when no part
    counts."""
    try:
        parts = entry.get("parts")
        if parts is None:
            parts = [{k: entry.get(k) for k in ("window", "workflows", "data_end", "run",
                                                 "members")}]
        kept = []
        for part in parts:
            kind = held_out_kind(part["window"], rules)
            flows = _flows(part.get("workflows"))
            if flows is None:
                return None
            if kind:
                kept.append({**part, "kind": kind, "workflows": flows,
                             "window": [str(x) for x in part["window"]]})
        if not kept:
            return None
        kept.sort(key=lambda p: _instant(p["window"][0]))
        for a, b in zip(kept, kept[1:]):
            if _instant(b["window"][0]) < _instant(a["window"][1]):
                return None
        total: dict[str, dict[str, int]] = {}
        for part in kept:
            for f, c in part["workflows"].items():
                t = total.setdefault(f, {"judged": 0, "matched": 0})
                t["judged"] += c["judged"]
                t["matched"] += c["matched"]
        last = kept[-1]
        members = last.get("members")
        if members is None:
            members = entry.get("members")
        return {"members": [str(m) for m in members or ()], "workflows": total,
                "window": [kept[0]["window"][0], last["window"][1]],
                "data_end": str(last.get("data_end") or ""), "run": last.get("run"),
                "parts": [{"window": p["window"], "kind": p["kind"], "run": p.get("run"),
                           "workflows": p["workflows"]} for p in kept]}
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        return None


def record_scores(run_dir: Path, gate_path: Path, rules: Mapping[str, Any]) -> dict[str, Any]:
    """Admit a scorer run (``fresh_score.sh`` OUT_RUN on fresh days, or a run on a clean
    past window) into the write gate: per role, the replay's held-out counts
    (``autopilot-gate.json``) when that role's ``result.json`` is complete and its window is
    held out (``held_out_kind``: fresh, or inside a clean past window). The run becomes one
    part of the role's counts, replacing every earlier part whose window it overlaps (a
    later run of the same days wins; days are never counted twice). Anything else is listed
    in ``refused``."""
    run_dir = Path(run_dir)
    _held_out_windows(rules)
    counts = json.loads((run_dir / autopilot_engine.GATE_FILE).read_text(encoding="utf-8"))
    if counts.get("schema") != autopilot_engine.GATE_SCHEMA:
        raise ValueError("not a replay gate file")
    results = {}
    for p in sorted(run_dir.glob("*/result.json")):
        r = json.loads(p.read_text(encoding="utf-8"))
        results[str(r.get("role"))] = r
    try:
        doc = json.loads(gate_path.read_text(encoding="utf-8"))
        if doc.get("schema") != WRITE_GATE_SCHEMA:
            doc = {}
    except (OSError, ValueError):
        doc = {}
    roles = dict(doc.get("roles") or {})
    last_refused = dict(doc.get("refused") or {})
    admitted, refused = [], {}
    for role, entry in (counts.get("roles") or {}).items():
        r = results.get(role)
        if r is None:
            refused[role] = "no_result"
            continue
        if r.get("status") != "complete":
            refused[role] = f"status:{r.get('status')}"
            continue
        try:
            window = [str(r["window"][0]), str(r["window"][1])]
            lo, hi = _instant(window[0]), _instant(window[1])
        except (KeyError, IndexError, ValueError, TypeError):
            refused[role] = "window_unreadable"
            continue
        kind = held_out_kind(window, rules)
        if kind is None:
            refused[role] = "not_held_out"
            continue
        flows = _flows(entry.get("workflows"))
        if flows is None:
            refused[role] = "counts"
            continue
        old = roles.get(role) or {}
        parts = old.get("parts")
        if parts is None and old.get("window"):
            parts = [{k: old.get(k) for k in ("window", "workflows", "data_end", "run",
                                               "members")}]
        kept = []
        for part in parts or ():
            try:
                p_lo, p_hi = _instant(part["window"][0]), _instant(part["window"][1])
            except (KeyError, IndexError, ValueError, TypeError):
                continue          # an unreadable old part is dropped, never summed
            if not (p_lo < hi and lo < p_hi):
                kept.append(part)
        kept.append({"window": window, "kind": kind, "workflows": flows,
                     "data_end": str(r.get("data_end") or ""), "run": run_dir.name,
                     "members": list(entry.get("members") or ())})
        kept.sort(key=lambda p: str(p["window"][0]))
        new = {"parts": kept}
        summed = role_counts(new, rules) or {}
        roles[role] = {**new, "members": summed.get("members") or list(entry.get("members") or ()),
                       "workflows": summed.get("workflows") or flows,
                       "window": summed.get("window") or window,
                       "data_end": summed.get("data_end") or str(r.get("data_end") or ""),
                       "run": run_dir.name}
        admitted.append(role)
    # the newest run's refusal per role, beside the counts it did not replace (shown on the
    # countdown: the counts are then an earlier run's); an admitted run clears it
    for role in admitted:
        last_refused.pop(role, None)
    for role, reason in refused.items():
        last_refused[role] = {"run": run_dir.name, "reason": reason}
    tmp = gate_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"schema": WRITE_GATE_SCHEMA, "roles": roles,
                               "refused": last_refused}, indent=1, sort_keys=True),
                   encoding="utf-8")
    os.replace(tmp, gate_path)
    return {"admitted": sorted(admitted), "refused": refused}


def gate_counts(state: Path | None, rules: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Per role, the counts the write gate admitted (``WRITE_GATE_FILE``, what
    ``WriteGate`` reads), summed over the windows still held out under the rules
    (``role_counts``): the countdown shows these, so the page and the gate never disagree.
    Missing, unreadable or another schema: {} (the gate passes nothing then either)."""
    if state is None:
        return {}
    try:
        _held_out_windows(rules)
        raw = json.loads((Path(state) / WRITE_GATE_FILE).read_text(encoding="utf-8"))
        if raw.get("schema") != WRITE_GATE_SCHEMA:
            return {}
        refused = raw.get("refused") or {}
        out = {}
        for n, r in (raw.get("roles") or {}).items():
            got = role_counts(r, rules)
            if got is not None:
                last = refused.get(n)
                out[str(n)] = {**got, "last_refused": dict(last) if isinstance(last, Mapping)
                               else None}
        return out
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            RulesInvalid):
        return {}


def countdown(entry: Mapping[str, Any] | None, workflow: str, rules: Mapping[str, Any]
              ) -> dict[str, Any] | None:
    """One role's workflow against the gate's rule (``rules.gate``: precision on at least
    ``min_judged`` judged items from held-out days; items, never days), from its
    ``gate_counts`` entry, with each scored window's share (``parts``: fresh days or a
    clean past window). None when the role was not scored (nothing to count)."""
    if not entry:
        return None
    need = int(rules["gate"]["min_judged"])
    bar = Decimal(str(rules["gate"]["precision"]))
    try:
        counts = (entry.get("workflows") or {}).get(workflow) or {"judged": 0, "matched": 0}
        judged, matched = int(counts["judged"]), int(counts["matched"])
        window = [str(x) for x in entry.get("window") or ()]
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    pct = None
    if judged:
        pct = float((Decimal(matched) * 100 / Decimal(judged)).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP))
    passes = judged >= need and 0 <= matched <= judged and \
        Decimal(matched) / Decimal(judged) >= bar
    last = entry.get("last_refused") or {}
    return {"judged": judged, "matched": matched, "need_judged": need,
            "need_percent": float((bar * 100).quantize(Decimal("0.1"))), "percent": pct,
            "passes": passes, "window": window, "data_end": entry.get("data_end") or None,
            "parts": [{"window": [str(x) for x in p.get("window") or ()],
                       "kind": str(p.get("kind") or ""),
                       "judged": int(((p.get("workflows") or {}).get(workflow) or {})
                                     .get("judged", 0)),
                       "matched": int(((p.get("workflows") or {}).get(workflow) or {})
                                      .get("matched", 0))}
                      for p in entry.get("parts") or ()],
            "run": str(entry.get("run") or "") or None,
            "refused": str(last.get("reason"))[:60] if last.get("reason") else None,
            "refused_run": str(last.get("run"))[:120] if last.get("reason") else None}


class WriteGate:
    """The write gate read from ``WRITE_GATE_FILE``: per role, members and the held-out
    counts summed over the windows the rules still hold out (``role_counts``: fresh days,
    clean past windows); the verdict is recomputed from the counts (``rules.gate``) at every
    read. Missing or unreadable: nothing passes."""

    def __init__(self, path: Path, rules: Mapping[str, Any],
                 aliases: Any = None) -> None:
        # identity -> the person's other identities (address <-> directory id), so their
        # own judged score is found whichever one an item or opt-in carries
        self.aliases = aliases
        precision = Decimal(str(rules["gate"]["precision"]))
        minimum = int(rules["gate"]["min_judged"])
        self.precision, self.minimum = precision, minimum
        self.roles: dict[str, tuple[set[str], set[str], set[str]]] = {}
        # (role, workflow) -> (judged, matched): what a suspension or the page quotes
        self.counts: dict[tuple[str, str], tuple[int, int]] = {}
        # False when the gate could not be read: nothing passes, but nobody's opt-in is
        # suspended on that (``suspend_lapsed``) — a gate measured and failed is needed
        self.readable = False
        try:
            _held_out_windows(rules)
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            if raw.get("schema") != WRITE_GATE_SCHEMA:
                raise ValueError("schema")
            for name, entry in (raw.get("roles") or {}).items():
                role = role_counts(entry, rules)
                if role is None:
                    continue
                ok, seen = set(), set()
                for flow, c in (role.get("workflows") or {}).items():
                    judged, matched = int(c["judged"]), int(c["matched"])
                    seen.add(str(flow))
                    self.counts[(str(name), str(flow))] = (judged, matched)
                    if judged >= minimum and 0 <= matched <= judged and \
                            Decimal(matched) / Decimal(judged) >= precision:
                        ok.add(str(flow))
                self.roles[str(name)] = ({str(m).lower() for m in role.get("members") or ()},
                                         ok, seen)
            self.readable = True
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
                RulesInvalid):
            self.roles, self.counts = {}, {}
        # Auto rests on the judged precision of the workflow's category
        # (``autopilot_judged``): a replay count that only says the person acted on the
        # thread earns nothing by itself. No judged score: nothing passes.
        from operating import autopilot_judged
        self.judged = autopilot_judged.load(Path(path).parent, rules) if self.readable else {}
        for _members, ok, _seen in self.roles.values():
            ok.difference_update([f for f in ok if not self.judged_all(f)])
        # the product gate's semantics over our verdicts (a workflow our stricter rules or
        # the freshness check refuse is passed in as measured and failed)
        self._gate, _ = autopilot_engine.gate_of({"schema": autopilot_engine.GATE_SCHEMA, "roles": {
            n: {"members": sorted(m), "workflows": {
                f: {"judged": autopilot_engine.GATE_MIN_JUDGED, "matched": autopilot_engine.GATE_MIN_JUDGED if f in ok else 0}
                for f in seen}}
            for n, (m, ok, seen) in self.roles.items()}})

    def judged_all(self, workflow: str) -> bool:
        """The workflow's category passes on everyone's judged score."""
        from operating import autopilot_judged
        from operating.assist_switches import choice_of
        cat = choice_of(workflow)
        every = self.judged.get((autopilot_judged.ALL, cat)) if cat else None
        return every is not None and every.passes(self.precision, self.minimum)

    def identities(self, person: str) -> list[str]:
        """``person`` and their other identities (``aliases``); every own score found must
        pass, so an alias can only hold Auto back. A lookup that fails adds none."""
        person = str(person or "").strip().lower()
        out = [person]
        if self.aliases is not None:
            try:
                out += [str(a).strip().lower() for a in self.aliases(person) or () if a]
            except Exception:  # noqa: BLE001 - no alias: the identity alone
                pass
        return list(dict.fromkeys(out))

    def judged_for(self, people: Iterable[str], workflow: str
                   ) -> tuple[bool, "Any"]:
        """Whether the workflow's category earned Auto for the person (any of ``people``)
        on its judged score, and the score shown for it (``autopilot_judged.shown``)."""
        from operating import autopilot_judged
        from operating.assist_switches import choice_of
        cat = choice_of(workflow)
        if not cat:
            return False, None
        people = [str(p).lower() for p in people]
        return (autopilot_judged.passes(self.judged, people, cat, self.precision,
                                        self.minimum),
                autopilot_judged.shown(self.judged, people, cat, self.precision,
                                       self.minimum))

    def passing(self) -> list[tuple[str, str]]:
        return sorted((r, f) for r, (_m, ok, _s) in self.roles.items() for f in ok)

    def roles_for(self, owner: str, workflow: str, roles: Iterable[str]) -> list[str]:
        """The roles through which ``workflow`` passes for ``owner`` under the product
        gate's semantics (``autopilot.gate_of``); [] when it does not pass."""
        owner, roles = str(owner).lower(), set(roles)
        mine = [n for n, (m, ok, _s) in self.roles.items() if owner in m and workflow in ok]
        if not mine or not self._gate(owner, workflow, roles) or \
                not self.judged_for(self.identities(owner), workflow)[0]:
            return []
        personal = [n for n in mine if n.startswith("person:")]
        return personal or ([n for n in mine if n in roles] if roles else mine)


def sync_gate(journal: Journal, gate: WriteGate, now: datetime) -> list[dict[str, Any]]:
    """Record each (role, workflow) whose gate state changed: ``gate_passed`` the first time
    it passes (the owner is then told once, ``owner_notified``; that turns nothing on),
    ``gate_lost`` when a later fresh score no longer passes it (live stops at once), and
    every person's opt-in the gate no longer carries is suspended (``suspend_lapsed``)."""
    passing = set(gate.passing())
    added = []
    with journal.locked() as held:
        state: dict[tuple[str, str], str] = {}
        for row in held.rows:
            if row.get("event") in ("gate_passed", "gate_lost"):
                state[(row["role"], row["workflow"])] = row["event"]
        for key in sorted(passing | {k for k, v in state.items() if v == "gate_passed"}):
            now_passes = key in passing
            last = state.get(key)
            if now_passes and last != "gate_passed":
                added.append(held.append({"event": "gate_passed", "role": key[0],
                                          "workflow": key[1], "at": _iso(now),
                                          "status": "passed, awaiting owner notice"}))
            elif not now_passes and last == "gate_passed":
                added.append(held.append({"event": "gate_lost", "role": key[0],
                                          "workflow": key[1], "at": _iso(now)}))
        added += suspend_lapsed(held, gate, now)
    return added


def notices(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Gate passes the owner has not been told of yet (the owner gets one message each,
    then ``ack_notice``). Information only: a notice turns nothing on."""
    pending: dict[tuple[str, str], Mapping[str, Any]] = {}
    for row in rows:
        key = (row.get("role"), row.get("workflow"))
        if row.get("event") == "gate_passed":
            pending[key] = row
        elif row.get("event") in ("owner_notified", "gate_lost"):
            pending.pop(key, None)
    return [{"role": r["role"], "workflow": r["workflow"], "passed_at": r["at"],
             "status": r["status"]} for r in pending.values()]


def ack_notice(journal: Journal, role: str, workflow: str, now: datetime, by: str
               ) -> dict[str, Any]:
    with journal.locked() as held:
        if not any(n["role"] == role and n["workflow"] == workflow for n in notices(held.rows)):
            raise ValueError("no pending notice for this role and workflow")
        return held.append({"event": "owner_notified", "role": role, "workflow": workflow,
                            "at": _iso(now), "by": str(by)[:120],
                            "status": "passed, owner notified; each person switches it on "
                                      "for themselves"})


# ------------------------------------------------------------------ a person's opt-in

def _person(value: Any) -> str:
    out = str(value or "").strip().lower()
    if not out or not _ROLE_FLOW.fullmatch(out) or ":" in out:
        raise ValueError("unknown person")
    return out


def _workflow(value: Any) -> str:
    out = str(value or "").strip()
    if not out or not _ROLE_FLOW.fullmatch(out.lower()) or ":" in out:
        raise ValueError("unknown workflow")
    return out


def opt_ins(rows: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """(person, workflow) -> where the person's own switch stands, from the audit rows:
    ``on``, ``at`` and ``by`` of their last switch, and ``suspended`` (why) with
    ``suspended_at`` when the gate dropped under them since they switched it on. Only an
    ``opt_in`` row whose ``by`` is its ``person`` counts (nobody switches for anyone else);
    a suspension holds until the person switches it on again."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        event = row.get("event")
        if event not in ("opt_in", "opt_in_suspended"):
            continue
        key = (str(row.get("person") or "").lower(), str(row.get("workflow") or ""))
        if event == "opt_in":
            if not key[0] or str(row.get("by") or "").lower() != key[0]:
                continue
            out[key] = {"person": key[0], "workflow": key[1], "on": row.get("on") is True,
                        "at": row.get("at"), "suspended": None, "suspended_at": None}
        elif key in out and out[key]["on"]:
            out[key] = {**out[key], "on": False, "suspended_at": row.get("at"),
                        "suspended": dict(row.get("why") or {"reason": "gate_lost"})}
    return out


def paused(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """person -> when they paused everything (only their own row counts)."""
    out: dict[str, str] = {}
    for row in rows:
        if row.get("event") != "opt_in_paused":
            continue
        who = str(row.get("person") or "").lower()
        if not who or str(row.get("by") or "").lower() != who:
            continue
        if row.get("paused") is True:
            out[who] = str(row.get("at") or "")
        else:
            out.pop(who, None)
    return out


def eligible(gate: WriteGate, person: str, workflow: str) -> list[str]:
    """The roles through which ``workflow`` passes its gate for ``person`` on its own
    (``WriteGate.roles_for`` over every role of theirs: a role of theirs measured and failed
    on it, or their own person role failed, refuses it); [] when it does not."""
    return gate.roles_for(person, workflow, ())


def shortfall(gate: WriteGate, person: str, workflow: str) -> dict[str, Any]:
    """Why ``workflow`` does not pass for ``person`` now, from the gate's counts: the
    weakest of their roles measured on it (``below_bar``: under the precision; ``too_few``:
    under the judged minimum), or ``no_score`` when no score of theirs is on record."""
    person = str(person).lower()
    need = {"need_judged": gate.minimum,
            "need_percent": str((gate.precision * 100).quantize(Decimal("0.1")))}
    ids = gate.identities(person)
    earned, score = gate.judged_for(ids, workflow)
    if not earned:          # the category's judged score decides first (what Auto rests on)
        from operating import autopilot_judged
        from operating.assist_switches import choice_of
        cat = choice_of(workflow) or ""
        every = gate.judged.get((autopilot_judged.ALL, cat))
        owns = [autopilot_judged.for_person(gate.judged, p, cat)[1] for p in ids]
        failed = [x for x in (every, *owns)
                  if x is not None and not x.passes(gate.precision, gate.minimum)]
        if every is None or not failed:
            return {"reason": "no_score", **need}
        score = failed[0]
        pct = score.percent()
        return {"reason": "too_few" if score.judged < gate.minimum else "below_bar",
                "role": "judged", "judged": score.judged, "matched": score.matched,
                "percent": str(pct) if pct is not None else None,
                "source": score.source, "measured_on": score.measured_on, **need}
    measured = [(r, gate.counts[(r, workflow)]) for r, (m, ok, seen) in gate.roles.items()
                if person in m and workflow in seen and (r, workflow) in gate.counts]
    failing = [(r, c) for r, c in measured if workflow not in gate.roles[r][1]] or measured
    if not failing:
        return {"reason": "no_score", "need_judged": gate.minimum,
                "need_percent": str((gate.precision * 100).quantize(Decimal("0.1")))}

    def share(c: tuple[int, int]) -> Decimal:
        return Decimal(c[1]) / Decimal(c[0]) if c[0] > 0 else Decimal(-1)
    role, (judged, matched) = min(failing, key=lambda rc: (share(rc[1]), rc[0]))
    pct = (Decimal(matched) * 100 / Decimal(judged)).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP) if judged > 0 else None
    return {"reason": "too_few" if judged < gate.minimum else "below_bar", "role": role,
            "judged": judged, "matched": matched,
            "percent": str(pct) if pct is not None else None,
            "need_judged": gate.minimum, "need_percent": str((gate.precision * 100).quantize(Decimal("0.1")))}


def suspend_lapsed(held: Any, gate: WriteGate, now: datetime) -> list[dict[str, Any]]:
    """Under the audit journal's lock (``held``): suspend every opt-in that is on while its
    workflow no longer passes for its person, with why. It stays off until they switch it
    on again (a pass that comes back does not bring it back). A gate that could not be
    read suspends nothing (nothing passes it, so nothing is written meanwhile)."""
    if not getattr(gate, "readable", False):
        return []
    added = []
    for (person, workflow), found in sorted(opt_ins(held.rows).items()):
        if found["on"] and not eligible(gate, person, workflow):
            added.append(held.append({"event": "opt_in_suspended", "person": person,
                                      "workflow": workflow, "at": _iso(now), "by": "autopilot",
                                      "why": shortfall(gate, person, workflow)}))
    return added


def set_opt_in(journal: Journal, gate: WriteGate, person: str, workflow: str, on: bool,
               by: str, now: datetime) -> dict[str, Any]:
    """``person`` switches their own ``workflow`` on or off. Only the person: ``by`` must be
    ``person`` (``PermissionError`` otherwise, the owner included). On only while the
    workflow passes its gate for them (``ValueError("not_eligible")``); off always."""
    person, workflow = _person(person), _workflow(workflow)
    if str(by or "").strip().lower() != person:
        raise PermissionError("only the person themselves switches their autopilot")
    with journal.locked() as held:
        suspend_lapsed(held, gate, now)
        row: dict[str, Any] = {"event": "opt_in", "person": person, "workflow": workflow,
                               "on": bool(on), "at": _iso(now), "by": person}
        if on:
            roles = eligible(gate, person, workflow)
            if not roles:
                raise ValueError("not_eligible")
            row["roles"] = sorted(roles)
            row["scores"] = {r: {"judged": gate.counts.get((r, workflow), (0, 0))[0],
                                 "matched": gate.counts.get((r, workflow), (0, 0))[1]}
                             for r in sorted(roles)}
        return held.append(row)


def set_paused(journal: Journal, person: str, pause: bool, by: str, now: datetime
               ) -> dict[str, Any]:
    """``person`` pauses (or resumes) every workflow they switched on, at once. Only the
    person (``PermissionError`` otherwise). Resuming turns on nothing that was off or
    suspended."""
    person = _person(person)
    if str(by or "").strip().lower() != person:
        raise PermissionError("only the person themselves pauses their autopilot")
    with journal.locked() as held:
        return held.append({"event": "opt_in_paused", "person": person, "paused": bool(pause),
                            "at": _iso(now), "by": person})


DRAFTS_EVENT = "drafts"
# What a person can switch drafts on for: a few plain choices, each a set of workflows
# (``workflows.json``), instead of every role x workflow row; together they hold every
# workflow (``workflows.names``: a test holds it), so a person can switch off anything the
# owner's Draft file turned on for them. ``other_external`` (``autopilot_engine.DRAFT_NEVER``) sits in the
# last one only so its off reaches it: a switch on never prepares it (``prepared_for``),
# only the Draft file for the people it names.
DRAFT_CHOICES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("customer_replies", "Replies to customers",
     ("customer_status_inquiry", "customer_order_intake", "quote_pricing",
      "coa_cert_doc_request", "mail_thread")),
    ("teams_replies", "Replies in Teams", ("teams_chat", "teams_group")),
    ("supplier_followups", "Supplier follow-ups",
     ("supplier_eta_receiving", "purchase_order_to_supplier", "shipping_freight")),
    ("collections", "Collections and invoices",
     ("ar_collections", "ar_invoice_send", "cash_remittance")),
    ("approvals", "Approvals and questions waiting on you",
     ("internal_approval", "external_approval", "mc_question")),
    ("other_work", "Everything else in my mail and chats",
     ("ap_supplier_invoice", "label_artwork", "meeting_admin", "other_internal",
      "production_materials_internal", "qc_hold_release_internal", "reporting",
      "rnd_sample_project", "rnd_status_update", "routine_update", "other_external",
      # a message whose work type the model has not read yet (``operating.work_types``)
      "unclassified")),
    ("system_entries", "Entries in the business systems",
     ("ar_invoice_entry", "ap_invoice_entry", "cash_application", "shipment_posting")),
    # the work a message left the person beyond a reply (``autopilot_message_work``): its
    # own switch, off for everyone until they turn it on (in no Draft file)
    ("message_todos", "To-dos a message left me", ("message_todos",)),
    # my own mail still unanswered past my usual wait (``autopilot_waits``): its own switch,
    # off for everyone until they turn it on (in no Draft file)
    ("follow_ups", "Follow-ups on my mail nobody answered", ("follow_ups",)),
)


def draft_choice(choice: str) -> tuple[str, ...]:
    """The workflows of one ``DRAFT_CHOICES`` id (``ValueError`` for anything else)."""
    for cid, _label, flows in DRAFT_CHOICES:
        if cid == choice:
            return flows
    raise ValueError("unknown choice")


def set_drafts(journal: Journal, person: str, workflow: str, on: bool, by: str,
               now: datetime) -> dict[str, Any]:
    """``person`` switches drafts for their own ``workflow`` on or off: the autopilot
    prepares that workflow's work for them (a draft or a prepared action waiting in My work
    for their confirm). Only the person (``PermissionError`` otherwise, the owner included).
    No score is needed: a draft is never sent or written by itself; performing anything
    still takes ``write_state`` (the write gate, the person's own ``opt_in``, the master
    switch) and the person's confirm. An unknown workflow is refused (``ValueError``)."""
    from . import workflows as wf
    person, workflow = _person(person), _workflow(workflow)
    if str(by or "").strip().lower() != person:
        raise PermissionError("only the person themselves switches their drafts")
    if workflow not in wf.names():
        raise ValueError("unknown workflow")
    with journal.locked() as held:
        return held.append({"event": DRAFTS_EVENT, "person": person, "workflow": workflow,
                            "on": bool(on), "at": _iso(now), "by": person})


def _drafts_last(rows: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], tuple[bool, Any]]:
    """(person, workflow) -> (on, at) of the person's own last ``drafts`` row (only a row
    whose ``by`` is its ``person`` counts); a live ``opt_in`` they made counts as drafts on
    where they wrote no ``drafts`` row for it."""
    last: dict[tuple[str, str], tuple[bool, Any]] = {}
    for row in rows:
        if row.get("event") != DRAFTS_EVENT:
            continue
        who = str(row.get("person") or "").lower()
        if not who or str(row.get("by") or "").lower() != who:
            continue
        last[(who, str(row.get("workflow") or ""))] = (row.get("on") is True, row.get("at"))
    for (who, flow), found in opt_ins(rows).items():
        if found["on"]:
            last.setdefault((who, flow), (True, found.get("at")))
    return last


BY_YOU, BY_OWNER = "you", "owner"


def prepared_for(rows: Sequence[Mapping[str, Any]], drafted: Mapping[str, Iterable[str]],
                 never: Iterable[str] = ()) -> dict[str, dict[str, tuple[str, Any]]]:
    """person -> {workflow: (who set it, since)}: what the autopilot prepares for each
    person, the one rule the live feed (``autopilot_engine.SwitchGate``) and the page read.
    On: the person's own drafts switch (``BY_YOU``, when) or the owner's Draft file for
    them (``drafted``, person id -> workflows: ``BY_OWNER``). The person's own word wins
    over the Draft file: their own off on a workflow takes it out, and their pause takes
    out everything. A workflow of ``never`` (``autopilot_engine.DRAFT_NEVER``) is on only
    through the Draft file, never through a switch row."""
    stopped = paused(rows)
    last = _drafts_last(rows)
    never = frozenset(never)
    out: dict[str, dict[str, tuple[str, Any]]] = {}
    for who, flows in drafted.items():
        who = str(who).lower()
        if who in stopped:
            continue
        for flow in flows:
            if last.get((who, flow), (True, None))[0]:
                out.setdefault(who, {})[flow] = (BY_OWNER, None)
    for (who, flow), (on, at) in last.items():
        if on and flow and who not in stopped and flow not in never:
            out.setdefault(who, {})[flow] = (BY_YOU, at)
    return out


def control_dir(state: Path, environ: Mapping[str, str]) -> Path:
    """Where the owner's switch files live: ``CONTROL_ENV``, else the autopilot queue's
    directory beside the write state (``/data/plx-state/autopilot`` on the host)."""
    named = str(environ.get(CONTROL_ENV) or "").strip()
    return Path(named) if named else Path(state).parent / "autopilot"


def live_systems(state: Path, environ: Mapping[str, str]) -> frozenset[str]:
    """The systems whose go-live file (``live-<system>``, a plain file a person created)
    exists in the control directory; read on every call, so a flag placed or removed
    takes effect at the next action with no restart. Anything else (a directory, a
    symlink, an unreadable directory) opens nothing."""
    folder = control_dir(state, environ)
    out = set()
    for system in sorted(set(FLAG_SYSTEM.values())):
        path = folder / LIVE_FLAG.format(system=system)
        try:
            if path.is_file() and not path.is_symlink():
                out.add(system)
        except OSError:
            continue
    return frozenset(out)


def bc_production_on(state: Path, environ: Mapping[str, str]) -> bool:
    """The owner placed ``live-bc-production`` (a plain file, not a symlink) in the
    control directory; read on every call like the go-live files."""
    path = control_dir(state, environ) / BC_PRODUCTION_FLAG
    try:
        return path.is_file() and not path.is_symlink()
    except OSError:
        return False


def _bc_production(kind: str, request: Mapping[str, Any], environ: Mapping[str, str]) -> bool:
    """A BC request addressed (``/v2.0/{tenant}/<environment>/...``) to anything but the
    sandbox ``PLX_BC_SANDBOX_ENVIRONMENT`` names: Production, so an unreadable or
    unexpected path is held to the stricter rule."""
    from operating import write_intents as wi
    if kind != "bc_write":
        return False
    parts = str(request.get("url") or request.get("path") or "").split("/")
    environment = (parts[3] if len(parts) > 3 else "").lower()
    sandbox = str(environ.get(wi.SANDBOX_ENV) or "").strip().lower()
    return not (sandbox and environment == sandbox and sandbox != wi.PRODUCTION.lower())


def opened_environ(state: Path, environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` with the guard's write switch (``live_source_guard.WRITES_FLAG``) also
    naming every guarded system whose go-live file exists, so the system's write
    transport exists once the owner placed the file (no restart). It never removes a
    system the host already opened (the person-approved desk's own switch)."""
    from integrations import live_source_guard as guard
    from operating import autopilot_write_readiness as readiness
    from operating import write_intents as wi
    env = dict(environ)
    live = live_systems(state, env)
    flagged = set(live & guard.WRITE_SYSTEMS)
    # BC is written by this executor only while a read-only probe of the last 45 min found
    # the write permission on the app's token and the very tenant, environment and company
    # id configured here to be one BC names (any company, 11-18); else BC
    # is closed here even when the host opened it for the BC desk. The target is either
    # the named sandbox (``live-bc``) or Production (``live-bc`` and the owner's second
    # file ``live-bc-production``; ``Executor._one`` then lets only a named person's
    # confirmed approval write it). With the files the desk's switches are taken as given.
    sandbox = str(env.get(wi.SANDBOX_ENV) or "").strip()
    target = readiness.bc_environment(env)
    production = target.lower() == wi.PRODUCTION.lower()
    in_sandbox = bool(sandbox) and target.lower() == sandbox.lower() and not production
    env.pop(BC_PRODUCTION_ENV, None)
    # Production is opened by the owner's two files only, never by a host switch alone
    verified = (in_sandbox or (production and "bc" in live and bc_production_on(state, env))) \
        and readiness.bc_verified(state, env)
    if "bc" in flagged and verified:
        if production:
            env[wi.LIVE_FLAG] = "1"
            env[BC_PRODUCTION_ENV] = "1"
        else:
            env[wi.SANDBOX_FLAG] = "1"
        scopes = str(env.get(wi.SCOPES_FLAG) or "").replace(",", " ").split()
        env[wi.SCOPES_FLAG] = " ".join(dict.fromkeys([*scopes, "bc"]))
    if not verified:
        flagged.discard("bc")
    have = [n.strip() for n in str(env.get(guard.WRITES_FLAG) or "").split(",")
            if n.strip() and (verified or n.strip().lower() != "bc")]
    opened = ",".join(dict.fromkeys([*have, *sorted(flagged)]))
    if opened:
        env[guard.WRITES_FLAG] = opened
    else:
        env.pop(guard.WRITES_FLAG, None)
    if "mc" in live:
        env[MC_LIVE_ENV] = "1"
    else:
        env.pop(MC_LIVE_ENV, None)
    return env


def write_state(gate: WriteGate, rows: Sequence[Mapping[str, Any]], environ: Mapping[str, str],
                owner: str, workflow: str, roles: Iterable[str], *,
                system: str | None = None, live: Iterable[str] | None = None
                ) -> tuple[str, list[str]]:
    """``live`` or ``dry_run`` and what is missing for live: the gate passed for the item's
    person (``owner``) AND that person switched the workflow on for themselves, has not
    paused and the gate still carries it AND the master switch is on AND (when
    ``system`` is given) the owner placed that system's go-live file (``live``: the
    systems ``live_systems`` found)."""
    owner = str(owner or "").lower()
    if not gate.roles_for(owner, workflow, roles):
        return "dry_run", ["gate_not_passed"]
    mine = opt_ins(rows).get((owner, workflow))
    if mine is None or not mine["on"]:
        if mine is not None and mine.get("suspended"):
            return "dry_run", [f"opt_in_suspended:{mine['suspended'].get('reason')}"]
        return "dry_run", ["not_switched_on_by_person"]
    if not eligible(gate, owner, workflow):
        return "dry_run", [f"opt_in_suspended:{shortfall(gate, owner, workflow)['reason']}"]
    if owner in paused(rows):
        return "dry_run", ["paused_by_person"]
    if environ.get(MASTER_ENV) != "1":
        return "dry_run", [f"master_switch_off:{MASTER_ENV}"]
    if system is not None and system not in set(live or ()):
        return "dry_run", [f"system_not_live:{LIVE_FLAG.format(system=system)}"]
    return "live", []


# ------------------------------------------------------------------ switches, rates

def killed(environ: Mapping[str, str], state: Path, workflow: str) -> str | None:
    if environ.get(KILL_ENV) or environ.get(autopilot_queue.KILL_ENV):
        return "global_kill_switch"
    if (state / KILL_FILE).exists() or (state / autopilot_queue.KILL_FILE).exists():
        return "global_kill_switch"
    try:
        if (control_dir(state, environ) / autopilot_queue.KILL_FILE).exists():
            return "global_kill_switch"
    except OSError:
        return "global_kill_switch"        # the switch cannot be read: stopped
    off = {w.strip() for w in (environ.get(WORKFLOW_KILL_ENV) or "").split(",") if w.strip()}
    path = state / WORKFLOW_KILL_FILE
    if path.exists():
        try:
            off |= {str(w) for w in json.loads(path.read_text(encoding="utf-8"))["workflows"]}
        except (OSError, ValueError, KeyError, TypeError):
            return "workflow_kill_file_unreadable"
    return "workflow_kill_switch" if workflow in off else None


def rate_limited(rules: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], workflow: str,
                 now: datetime) -> str | None:
    limits = rules["rate_limits"]
    own = (limits.get("workflows") or {}).get(workflow) or {}
    per_hour = int(own.get("per_hour", limits["per_hour"]))
    per_day = int(own.get("per_day", limits["per_day"]))
    starts = [_instant(r["at"]) for r in rows if r.get("event") == "attempt"
              and r.get("workflow") == workflow]
    if sum(1 for t in starts if now - t < timedelta(hours=1)) >= per_hour:
        return f"rate_limited:{per_hour}/hour"
    if sum(1 for t in starts if now - t < timedelta(days=1)) >= per_day:
        return f"rate_limited:{per_day}/day"
    return None


def approved_rate_limited(rules: Mapping[str, Any], rows: Sequence[Mapping[str, Any]],
                          approver: str, now: datetime) -> str | None:
    """Person-approved writes per approver (``rate_limits.approved``; default 30 an hour,
    200 a day): a runaway bulk accept stops."""
    own = (rules.get("rate_limits") or {}).get("approved") or {}
    per_hour, per_day = int(own.get("per_hour", 30)), int(own.get("per_day", 200))
    starts = [_instant(r["at"]) for r in rows if r.get("event") == "attempt"
              and r.get("approved_by") == approver]
    if sum(1 for t in starts if now - t < timedelta(hours=1)) >= per_hour:
        return f"rate_limited:{per_hour}/hour"
    if sum(1 for t in starts if now - t < timedelta(days=1)) >= per_day:
        return f"rate_limited:{per_day}/day"
    return None


def _outcomes(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in rows:
        if row.get("event") in ("attempt", "outcome", "reconciled") and row.get("key"):
            out[row["key"]] = row["status"]
    return out


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ the executor

class Executor:
    """Performs autopilot items (module doc). ``adapters``: kind -> adapter; ``guard``: the
    people-exclusion guard; ``registry``: the autopilot registry (for an item's roles)."""

    def __init__(self, state: Path, *, environ: Mapping[str, str] | None = None,
                 adapters: Mapping[str, wa.Adapter] | None = None, guard: Any = None,
                 rules_path: Path | None = None, registry: Mapping[str, Any] | None = None,
                 internal_domains: Iterable[str] = (), commits: Callable | None = None) -> None:
        self.state = Path(state)
        self.commits = commits or ac.model_commitments   # what a message commits
        from operating import autopilot_write_readiness as readiness
        # credentials placed later (an env file under /etc/plx) and the owner's go-live
        # files are read at every construction: a new executor sees them, no restart
        given = os.environ if environ is None else environ
        # the host's env files count for the process environment (the API passes it as
        # is) or when the environment names them; an injected test environment reads none
        self.environ = opened_environ(self.state, readiness.write_environ(given)
                                      if given is os.environ
                                      or readiness.ENV_FILES_ENV in given else dict(given))
        self.adapters = dict(adapters if adapters is not None
                             else wa.default_adapters(self.environ, self.state))
        self.guard = guard
        self.rules_path = rules_path
        self.registry = registry if registry is not None else ap.load_registry()
        self.internal = list(internal_domains)
        self.journal = Journal(self.state / AUDIT_FILE)

    def _internal_domains(self) -> set[str]:
        """The company's own mail domains (configured and the host's internal list)."""
        from operating.card_actions import INTERNAL_DOMAINS_ENV
        return {d.lower() for d in self.internal} | {
            d.strip().lower().lstrip("@") for d in
            str(self.environ.get(INTERNAL_DOMAINS_ENV) or "").split(",") if d.strip()}

    def _known_domains(self) -> set[str]:
        from operating.card_actions import KNOWN_DOMAINS_ENV, INTERNAL_DOMAINS_ENV
        out = {d.lower() for d in self.internal}
        for name in (KNOWN_DOMAINS_ENV, INTERNAL_DOMAINS_ENV):
            out |= {d.strip().lower().lstrip("@") for d in
                    str(self.environ.get(name) or "").split(",") if d.strip()}
        known = getattr(self.guard, "known_domains", None)
        try:
            out |= {str(d).lower() for d in known()} if callable(known) else set()
        except Exception:  # noqa: BLE001 - no directory: only the configured domains
            pass
        return out

    def _spec(self, autopilot: str) -> Mapping[str, Any] | None:
        for spec in self.registry.get("autopilots") or ():
            if spec.get("id") == autopilot:
                return spec
        return None

    def run(self, item: Mapping[str, Any], now: datetime, approval: Approval | None = None
            ) -> list[dict[str, Any]]:
        """Every action of ``item``, in order; stops after the first one not ``done``,
        ``dry_run`` or already done by an earlier run (a confirmation never goes out for
        an entry that did not happen).
        ``approval``: a person approved this exact item (``Approval``): it may then go
        live through the owner's per-kind switch instead of the replay gate."""
        from operating import workflows as wf
        happened = (item.get("body") or {}).get("happened") or {}
        workflow = wf.of_item(str(item.get("autopilot")), happened)
        base = {"item_id": item.get("item_id"), "autopilot": item.get("autopilot"),
                "owner": str(item.get("owner") or "").lower(), "workflow": workflow,
                "citations": [c for c in item.get("citations") or () if isinstance(c, str)][:20],
                "why": str((item.get("body") or {}).get("label") or item.get("title") or "")[:300]}
        state_dir = self.state
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stop = killed(self.environ, state_dir, workflow)
        if not stop and approval is None and self._spec(str(item.get("autopilot"))) is None:
            stop = "unknown_autopilot"          # no registry entry: no roles, no gate
        if approval is not None:
            # the approver's address first (the audit names a person), else the object id
            ids = sorted((str(i).lower() for i in approval.by if isinstance(i, str)),
                         key=lambda i: ("@" not in i, i)) \
                if isinstance(approval.by, tuple) else []
            base["approved_by"] = ids[0] if ids else None
            base["origin"] = str(approval.origin)[:20]
            stop = stop or approver_refused(self.guard, base["owner"], approval)
        try:
            rules = load_rules(self.rules_path)
        except RulesInvalid as error:
            rules, stop = None, stop or f"rules_invalid:{error}"
        actions = actions_of(item)
        if not actions:
            return [self._record({**base, "status": "refused", "reasons": ["no_action"]}, now)]
        results: list[dict[str, Any]] = []
        for action in actions:
            if results:
                # a kill switch thrown while the item runs stops the actions after it
                stop = stop or killed(self.environ, state_dir, workflow)
            # an action after one that did not happen (a dry run) never goes live: a
            # confirmation would announce an entry that was never made (ACT-002)
            unperformed = next((f"earlier_action_dry_run:{r.get('kind')}" for r in results
                                if r["status"] == "dry_run"), None)
            result = self._one(base, item, action, rules, stop, now, approval,
                               dry_only=unperformed)
            results.append(result)
            # ACT-003: an action already done (a resumed item) satisfies the step and the
            # item goes on; pending, unknown and failed still stop it.
            if result["status"] not in ("done", "dry_run") \
                    and result.get("reasons") != ["already:done"]:
                break
        return results

    def _aliases(self, person: str) -> list[str]:
        """The person's directory id when the item carries their address (the people
        guard's ``object_id_of``). A judged run keys each item under both the address and
        the id, so an item that carries the id finds that score directly."""
        lookup = getattr(self.guard, "object_id_of", None)
        if lookup is None or "@" not in person:
            return []
        oid = lookup(person)
        return [oid] if oid else []

    def _record(self, row: dict[str, Any], now: datetime, event: str = "decision"
                ) -> dict[str, Any]:
        with self.journal.locked() as held:
            return held.append({"event": event, "at": _iso(now), **row})

    def _one(self, base: Mapping[str, Any], item: Mapping[str, Any],
             action: Mapping[str, Any], rules: Mapping[str, Any] | None, stop: str | None,
             now: datetime, approval: Approval | None = None,
             dry_only: str | None = None) -> dict[str, Any]:
        """``dry_only``: why this action may not go live whatever the gate or approval
        says (an earlier action of the item was a dry run); it is then a dry run too."""
        kind = str(action.get("kind"))
        key = idempotency_key(item, action)
        row = {**base, "kind": kind, "system": action.get("system"),
               "operation": action.get("operation"), "target": action.get("target"),
               "key": key}
        if stop:
            return self._record({**row, "status": "killed" if "kill" in stop else "refused",
                                 "reasons": [stop]}, now)
        assert rules is not None
        if kind not in KINDS:
            return self._record({**row, "status": "refused",
                                 "reasons": [f"unknown_action:{action.get('detail', kind)}"]}, now)
        adapter = self.adapters.get(kind)
        try:
            acted_for = adapter.people(action) if adapter is not None else []
        except Exception:  # noqa: BLE001 - who it acts for is unknown: clear nobody
            acted_for = ["(undecidable)"]
        why = excluded(self.guard, base["owner"], [*_addresses(item, action), *acted_for],
                       self.internal)
        if why:
            return self._record({**row, "status": "excluded", "reasons": [why]}, now)
        not_routine = routine(rules, item, action, base["workflow"], self._known_domains())
        if approval is not None and not_routine:
            # a person may approve money or a judgment call, each reason seen and accepted
            unseen = [r for r in not_routine if r not in set(approval.acknowledged or ())]
            if unseen:
                return self._record({**row, "status": "not_routine", "reasons": unseen,
                                     "needs_acknowledgement": True}, now)
            row["acknowledged"] = list(not_routine)
        elif not_routine:
            return self._record({**row, "status": "not_routine", "reasons": not_routine}, now)
        if approval is None:
            # performed by itself: the person's own switch conditions (sender, days,
            # hours, their bar) must hold too, else it waits for their click

            from . import assist_switches
            gate = WriteGate(self.state / WRITE_GATE_FILE, rules, aliases=self._aliases)
            held_back = assist_switches.reasons(
                self.state, gate.identities(base["owner"]), item, str(base["workflow"]),
                now, gate)
            if held_back:
                return self._record({**row, "status": "not_routine", "reasons": held_back},
                                    now)

        # unattended: never money, a quantity or a date (read before the journal lock)
        committed = [] if approval is not None else ac.unattended(
            action, self.commits, self.environ.get(MASTER_ENV) == "1" and FLAG_SYSTEM.get(
                kind) in live_systems(self.state, self.environ), ac.known_text(item))
        if adapter is None:
            return self._record({**row, "status": "unavailable",
                                 "reasons": ["no_adapter"]}, now)
        try:
            request = adapter.request(action)
            undo_plan = adapter.undo_request(action, request)
        except wa.AdapterRefused as error:
            return self._record({**row, "status": "refused", "reasons": error.problems[:8]}, now)
        row["request"] = _audit_view(kind, _journal_safe(request))
        # the exact undo, built before anything is sent; ``{response:...}`` marks the
        # values only the system's answer holds (``undo_waits_for``)
        row["undo_request"] = _audit_view(kind, _journal_safe(undo_plan, wire=True))
        row["undo_waits_for"] = wa.placeholders(undo_plan)
        row["undo_note"] = adapter.undo_note()
        # Portal does not implement If-Match. Compare the current image outside
        # the journal lock. Detect observed changes. Replica lag or a later
        # concurrent change still requires server-side protection.
        if kind == "portal_write" and approval is not None and approval.confirmed_live is True \
                and wa.PORTAL_ROUTES[str(action["operation"])].get("record") \
                and (not approval.portal_current or not approval.portal_current(action)):
            return self._record({**row, "status": "refused",
                                 "reasons": ["portal_record_changed_or_unreadable"]}, now)
        gate = WriteGate(self.state / WRITE_GATE_FILE, rules, aliases=self._aliases)
        with self.journal.locked() as held:
            spec = self._spec(str(item.get("autopilot")))
            # an opt-in the gate no longer carries is suspended (and recorded) first
            suspend_lapsed(held, gate, now)
            mode, missing = write_state(gate, held.rows, self.environ,
                                        base["owner"], base["workflow"],
                                        ap.item_roles(spec) if spec else frozenset(),
                                        system=FLAG_SYSTEM.get(kind, kind),
                                        live=live_systems(self.state, self.environ))
            row["live_by"] = "gate" if mode == "live" else None
            if approval is not None:
                if kind in approved_kinds(self.environ):
                    mode, missing = "live", []
                    row["live_by"] = "approval"
                elif mode != "live":
                    missing = [f"approved_writes_off:{kind}", *missing]
            if dry_only and mode == "live":
                mode, missing, row["live_by"] = "dry_run", [dry_only], None
            if request.get("proposal_only"):
                # proposed for a person to do (``Adapter.PROPOSAL_ONLY``): never performed,
                # whatever the gate, an approval or a confirm says
                mode, row["live_by"] = "dry_run", None
                missing = [f"proposal_only:{action.get('operation')}", *missing]
            if mode == "live" and approval is None \
                    and _bc_production(kind, request, self.environ):
                # BC Production: a named person's approval of this exact item (their
                # accept, then the confirm below), never the unattended run (owner 11-11:
                # approve + confirm, no sandbox; a confirmed accept of a
                # gate-live item is that approval, PLX_APPROVED_WRITES not required)
                mode, missing, row["live_by"] = "dry_run", ["bc_production_needs_approval"], None
            if mode == "live" and approval is None and committed:
                mode, missing, row["live_by"] = "dry_run", list(committed), None
            if mode == "live" and approval is None:
                # nothing but a class A write goes by itself (ASSIST specs 2.10, C8): money,
                # quantities and dates (B) and the systems with no write path (C) wait for a
                # named person; an operation with no class is refused
                from operating.prepared_writes import Refused
                from operating.write_classes import write_class
                try:
                    klass = write_class(action, item=item, rules=rules,
                                        workflow=str(base["workflow"]),
                                        known_domains=self._known_domains())
                except Refused as error:
                    mode, missing, row["live_by"] = "dry_run", list(error.problems), None
                else:
                    if klass != "A":
                        mode, missing, row["live_by"] = (
                            "dry_run", [f"class_{klass}_needs_a_person"], None)
            if mode == "live" and approval is None:
                # built from untrusted content (``operating.taint``): an action that says
                # anything never goes out by itself; it waits for the person's approval
                from operating import taint
                waits = taint.needs_person(action, item, self._internal_domains())
                if waits:
                    mode, missing, row["live_by"] = "dry_run", waits, None
            if kind == "portal_write" and mode == "live" and (
                    approval is None or kind not in approved_kinds(self.environ)
                    or "portal" not in live_systems(self.state, self.environ)):
                mode, missing, row["live_by"] = "dry_run", ["portal_needs_live_approval"], None
            if mode != "live":
                return held.append({"event": "decision", "at": _iso(now), **row,
                                    "mode": "dry_run", "status": "dry_run",
                                    "reasons": missing})
            unavailable = adapter.unavailable()
            if unavailable:
                # the preview never offers a confirm the system cannot perform (BC opened
                # by the owner's switch but its probe has not verified the company yet)
                return held.append({"event": "decision", "at": _iso(now), **row,
                                    "mode": "live", "status": "unavailable",
                                    "reasons": [unavailable]})
            if approval is not None and approval.confirmed_live is not True:
                # live by approval or by the gate: a person's accept performs it only
                # after they confirmed it goes live (nothing leaves, nothing is keyed)
                return held.append({"event": "decision", "at": _iso(now), **row,
                                    "mode": "dry_run", "status": "needs_confirm",
                                    "reasons": [f"live_needs_confirm:{row['live_by']}"]})
            if kind == "portal_write":
                # Only the owner identity checked by approver_refused may act.
                # Never accept confirmer, time or change id from the model.
                owner = base["owner"]
                if approval is None or "@" not in owner or owner != base.get("approved_by"):
                    return held.append({"event": "decision", "at": _iso(now), **row,
                                        "status": "refused", "reasons": ["portal_confirmer"]})
                request = {**request, "headers": {
                    **request.get("headers", {}),
                    "X-Workbench-Confirmed-By": owner,
                    "X-Workbench-Confirmed-At": _iso(now),
                    "X-Workbench-Change-Id": key}}
            prior = _outcomes(held.rows).get(key)
            if prior in SETTLED or prior in UNSURE:
                return held.append({"event": "decision", "at": _iso(now), **row,
                                    "mode": "live", "status": "duplicate",
                                    "reasons": [f"already:{prior}"]})
            # live by a person's approval: per approver; live by the workflow's gate (a
            # studio accept included): the workflow's own, stricter limit
            limited = (approved_rate_limited(rules, held.rows, base["approved_by"], now)
                       if row["live_by"] == "approval" else
                       rate_limited(rules, held.rows, base["workflow"], now))
            if limited:
                return held.append({"event": "decision", "at": _iso(now), **row,
                                    "mode": "live", "status": "rate_limited",
                                    "reasons": [limited]})
            # a kill switch thrown since the item started wins up to the last moment
            # (checked under the journal lock, right before the attempt row) (ACT-004)
            late = killed(self.environ, self.state, base["workflow"])
            if late:
                return held.append({"event": "decision", "at": _iso(now), **row,
                                    "mode": "live", "status": "killed", "reasons": [late]})
            # the attempt is on the log before the request leaves: a crash after it reads
            # as pending, which blocks a repeat until a person reconciles it
            held.append({"event": "attempt", "at": _iso(now), **row, "mode": "live",
                         "status": "pending"})
        result = adapter.perform(request, key)
        # Portal can report an in-flight or partially applied change on retry.
        if kind == "portal_write" and result.get("http_status") == 409:
            result = {"status": "unknown", "http_status": 409}
        status = result.get("status")
        if status not in ("done", "failed", "unknown", "not_performed"):
            status = "unknown"
        filled = wa.fill(undo_plan, result.get("response")) if status == "done" else None
        inverse = _journal_safe(filled, wire=True) if filled else None
        # a replaced document's prior bytes (``body_b64``) never go to the journal
        carried = filled.get("body_b64") if isinstance(filled, Mapping) else None
        sealed = inverse is not None and (_audit_view(kind, inverse) != inverse
                                          or carried is not None)
        if sealed:
            # the undo needs the words or bytes the audit does not keep: they wait in the
            # undo store (owner-only file) under the action's key until the undo or never
            kept_inverse = {**inverse, "body_b64": self._undo_blob(carried)} \
                if carried is not None else inverse
            with Journal(self.state / UNDO_FILE).locked() as kept:
                kept.append({"key": key, "inverse": kept_inverse, "at": _iso(now)})
            self.prune_undo(now)
        out = {**row, "mode": "live", "status": status,
               "http_status": result.get("http_status"),
               "reasons": list(result.get("missing") or ()) + (
                   [str(result["detail"])] if result.get("detail") else []),
               "inverse": _audit_view(kind, inverse) if inverse else None,
               "inverse_sealed": sealed}
        # ``not_performed``: the sender answered a dry run, nothing left; the key stays free
        return self._record(out, now, event="outcome")

    def live_kinds(self, item: Mapping[str, Any],
                   rows: Sequence[Mapping[str, Any]] | None = None) -> list[str]:
        """The kinds of ``item``'s actions an accept would perform live now (the owner's
        per-kind switch or the workflow's passed gate), read without recording anything:
        the page marks such an item live and leaves it out of a bulk accept. A kill switch,
        unreadable rules or an unknown kind: none."""
        from operating import workflows as wf
        happened = (item.get("body") or {}).get("happened") or {}
        workflow = wf.of_item(str(item.get("autopilot")), happened)
        if killed(self.environ, self.state, workflow):
            return []
        try:
            rules = load_rules(self.rules_path)
        except RulesInvalid:
            return []
        approved = approved_kinds(self.environ)
        spec = self._spec(str(item.get("autopilot")))
        gate = WriteGate(self.state / WRITE_GATE_FILE, rules, aliases=self._aliases)
        mode, _missing = write_state(gate, self.journal.rows() if rows is None else rows,
                                     self.environ,
                                     str(item.get("owner") or "").lower(), workflow,
                                     ap.item_roles(spec) if spec else frozenset())
        opened = live_systems(self.state, self.environ)
        live: list[str] = []
        for a in actions_of(item):
            if a.get("kind") == "portal_write" and (
                    "portal" not in opened or "portal_write" not in approved):
                break
            gated = mode == "live" and FLAG_SYSTEM.get(str(a.get("kind"))) in opened
            if a.get("kind") not in KINDS or not (a.get("kind") in approved or gated):
                break   # run() makes every action after a dry run a dry run too (ACT-002)
            live.append(str(a.get("kind")))
        return live

    def undo(self, key: str, now: datetime, by: str | None = None) -> dict[str, Any]:
        """Perform the recorded inverse of a ``done`` action once (its own key), under the
        same kill switch; ``by``: who undid it (the audit names them). Refused when the
        system has no undo or it was already undone; two undos at once: one performs."""
        rows = self.journal.rows()
        done = [r for r in rows if r.get("event") == "outcome" and r.get("key") == key
                and r.get("status") == "done"]
        if not done:
            raise ValueError("no done action with this key")
        row = done[-1]
        if row.get("kind") == "portal_write":
            raise ValueError("Prepare a new Portal edit and confirm its current values.")
        if not row.get("inverse"):
            raise ValueError("the system has no undo for this action: "
                             + str(row.get("undo_note") or ""))
        inverse = row["inverse"]
        if row.get("inverse_sealed"):
            kept = [r for r in Journal(self.state / UNDO_FILE).rows() if r.get("key") == key]
            if not kept:
                raise ValueError("the undo store has no inverse for this action")
            inverse = kept[-1]["inverse"]
            held_bytes = str(inverse.get("body_b64") or "")
            if held_bytes.startswith("blob:sha256:"):
                path = self.state / UNDO_BLOBS / held_bytes.rsplit(":", 1)[1]
                try:
                    inverse = {**inverse, "body_b64": path.read_text(encoding="ascii")}
                except OSError:
                    raise ValueError("the prior version is no longer kept (undo is held "
                                     f"{UNDO_KEEP.days} days)") from None
        stop = killed(self.environ, self.state, str(row.get("workflow")))
        if stop:
            raise ValueError(stop)
        # an undo is a live write too: it needs the switch the write went out under
        if row.get("live_by") == "approval":
            if str(row.get("kind")) not in approved_kinds(self.environ):
                raise ValueError(f"approved_writes_off:{row.get('kind')}")
        elif self.environ.get(MASTER_ENV) != "1":
            raise ValueError(f"master_switch_off:{MASTER_ENV}")
        undo_key = "undo_" + key
        adapter = self.adapters[row["kind"]]
        base = {k: row.get(k) for k in ("item_id", "autopilot", "owner", "workflow", "kind",
                                        "system", "citations", "live_by")}
        base["by"] = str(by)[:120] if by else None
        with self.journal.locked() as held:
            # checked and claimed under the lock: a second undo finds this one pending
            if _outcomes(held.rows).get(undo_key) is not None:
                raise ValueError("already undone or in progress")
            held.append({"event": "attempt", "at": _iso(now), **base, "key": undo_key,
                         "of": key, "mode": "live", "status": "pending",
                         "request": row["inverse"]})
        result = adapter.perform(inverse, undo_key)
        if result.get("status") == "done":
            self.prune_undo(now, undone=key)
        return self._record({**base, "key": undo_key, "of": key, "mode": "live",
                             "status": result.get("status") if result.get("status") in
                             ("done", "failed", "unknown") else "unknown",
                             "http_status": result.get("http_status")}, now, event="outcome")

    def _undo_blob(self, value: str) -> str:
        """Keep a replaced document's prior bytes (base64) in an owner-only file; the
        reference the undo store's row holds."""
        digest = hashlib.sha256(value.encode("ascii", "replace")).hexdigest()
        folder = self.state / UNDO_BLOBS
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = folder / digest
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as out:
                out.write(value)
        return f"blob:sha256:{digest}"

    def prune_undo(self, now: datetime, undone: str | None = None) -> int:
        """Remove the prior bytes no undo can use any more: an action undone, or kept
        longer than ``UNDO_KEEP`` (a bytes file no row names, older than an hour, too).
        Returns how many files were removed."""
        folder = self.state / UNDO_BLOBS
        if not folder.is_dir():
            return 0
        live: set[str] = set()
        drop: set[str] = set()
        for r in Journal(self.state / UNDO_FILE).rows():
            ref = str((r.get("inverse") or {}).get("body_b64") or "")
            if not ref.startswith("blob:sha256:"):
                continue
            digest = ref.rsplit(":", 1)[1]
            at = _instant(r.get("at"))
            if r.get("key") == undone or at is None or now - at > UNDO_KEEP:
                drop.add(digest)
            else:
                live.add(digest)
        removed = 0
        for path in folder.iterdir():
            stray = path.name not in live and path.name not in drop and \
                now.timestamp() - path.stat().st_mtime > 3600
            if (path.name in drop and path.name not in live) or stray:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def reconcile(self, key: str, status: str, by: str, now: datetime) -> dict[str, Any]:
        """A person checked the system for an ``unknown``/``pending`` attempt: ``done`` or
        ``failed`` settles the key (never re-sent either way)."""
        if status not in SETTLED:
            raise ValueError("done or failed")
        with self.journal.locked() as held:
            if _outcomes(held.rows).get(key) not in UNSURE:
                raise ValueError("nothing unsure under this key")
            return held.append({"event": "reconciled", "at": _iso(now), "key": key,
                                "status": status, "by": str(by)[:120]})


def _journal_safe(request: Any, *, wire: bool = False) -> Any:
    """The request as journalled: never a header that carries a credential. ``wire``
    keeps ``body_json`` (an undo is performed from the journal, so it keeps the exact
    wire text, e.g. BC decimals as numbers)."""
    if not isinstance(request, Mapping):
        return request
    # an upload's bytes stay out of the journal: their digest and size are kept
    out = {k: v for k, v in request.items()
           if (wire or k != "body_json") and k != "body_b64"}
    if isinstance(out.get("headers"), Mapping):
        out["headers"] = {k: v for k, v in out["headers"].items()
                          if k.lower() not in ("authorization", "x-api-key", "cookie")}
    return out


_TEXT_KEYS = frozenset({"body", "content", "subject", "comment"})
# a calendar invitation's words (its location's name too); a Planner task's assignees are
# people's object ids: the audit keeps their digest
_CALENDAR_TEXT = _TEXT_KEYS | {"displayname"}
# a sent mail's attached files: their bytes' digest and length, never the bytes
_TEXT_KINDS = {"send_mail": _TEXT_KEYS | {"content_b64"}, "send_teams": _TEXT_KEYS,
               "calendar_write": _CALENDAR_TEXT}


def _digest_text(value: str) -> str:
    return f"[text sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()[:16]} " \
           f"{len(value)} chars]"


def _audit_view(kind: str, request: Any) -> Any:
    """A request as the audit log keeps it (``_without_text``): a message's or an
    invitation's words and a task's assignee ids become digests; everything else stays."""
    if not isinstance(request, Mapping):
        return request
    out = _without_text(request, _TEXT_KINDS[kind]) if kind in _TEXT_KINDS else dict(request)
    body = out.get("body")
    if kind == "planner_write" and isinstance(body, Mapping) \
            and isinstance(body.get("assignments"), Mapping):
        out["body"] = {**body, "assignments": {
            f"[id sha256:{hashlib.sha256(str(k).encode()).hexdigest()[:16]}]": v
            for k, v in body["assignments"].items()}}
    return out


def _without_text(request: Any, keys: frozenset = _TEXT_KEYS) -> Any:
    """A message's request as journalled: the words (``subject``, ``body``, ``content``,
    ``comment`` text) become their digest and length; recipients, ids and the shape stay.
    The item and its draft hold the words; the audit log keeps what went where and which
    text it was."""
    def scrub(value: Any, key: str = "") -> Any:
        if isinstance(value, Mapping):
            return {k: scrub(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [scrub(v, key) for v in value]
        if isinstance(value, str) and value and key.lower() in keys:
            return _digest_text(value)
        return value
    return scrub(request) if isinstance(request, Mapping) else request


# ------------------------------------------------------------------ status, CLI

def status(state: Path, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Counts and states only: adapters, switches, gate passes and notices, people's
    opt-ins (on, suspended, paused), live count."""
    env = dict(os.environ if environ is None else environ)
    rules = load_rules()
    gate = WriteGate(state / WRITE_GATE_FILE, rules)
    journal = Journal(state / AUDIT_FILE)
    rows = journal.rows() if journal.path and journal.path.exists() else []
    return {"schema": "plx-autopilot-write-status/v1",
            "master_switch": env.get(MASTER_ENV) == "1",
            "live_systems": sorted(live_systems(state, env)),
            "killed": killed(env, state, "") is not None,
            "opted_in": sum(1 for o in opt_ins(rows).values() if o["on"]),
            "suspended": sum(1 for o in opt_ins(rows).values() if o.get("suspended")),
            "paused": len(paused(rows)),
            "approved_kinds": sorted(approved_kinds(env)),
            "gate_passing": [f"{r}:{f}" for r, f in gate.passing()],
            "pending_notices": notices(rows),
            "adapters": [a.describe() for a in wa.default_adapters(env).values()],
            "live_writes": sum(1 for r in rows if r.get("event") == "outcome"
                               and r.get("mode") == "live" and r.get("status") == "done"),
            "writes": 0}


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m operating.autopilot_write")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("status", "record-scores", "notices", "ack-notice", "run"):
        s = sub.add_parser(name)
        s.add_argument("--state", default=None,
                       help="state dir (default $PLX_WORKBENCH_STATE_DIR/autopilot-write)")
        if name == "record-scores":
            s.add_argument("--run", required=True)
        if name == "ack-notice":
            s.add_argument("--role", required=True)
            s.add_argument("--workflow", required=True)
            s.add_argument("--by", required=True)
        if name == "run":
            s.add_argument("--queue", required=True)
            s.add_argument("--item", default=None)
    args = p.parse_args(argv)
    base = os.environ.get("PLX_WORKBENCH_STATE_DIR")
    if not args.state and not base:
        p.error("--state or PLX_WORKBENCH_STATE_DIR is needed")
    state = Path(args.state or Path(base) / "autopilot-write")
    now = datetime.now(timezone.utc)
    journal = Journal(state / AUDIT_FILE)
    if args.cmd == "status":
        print(json.dumps(status(state), indent=1, sort_keys=True))
        return 0
    if args.cmd == "record-scores":
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        rules = load_rules()
        out = record_scores(Path(args.run), state / WRITE_GATE_FILE, rules)
        out["recorded"] = len(sync_gate(journal, WriteGate(state / WRITE_GATE_FILE, rules), now))
        print(json.dumps(out, indent=1, sort_keys=True))
        return 0
    if args.cmd == "notices":
        print(json.dumps(notices(journal.rows()), indent=1))
        return 0
    if args.cmd == "ack-notice":
        print(json.dumps(ack_notice(journal, args.role, args.workflow, now, args.by)["status"]))
        return 0
    from operating.card_actions import exclusion_for
    queue = ap.Queue(args.queue)
    try:
        items = [queue.item(args.item)] if args.item else queue.items()
        ex = Executor(state, guard=exclusion_for(os.environ, Path(base) if base else None))
        counts: dict[str, int] = {}
        for item in items:
            if item is None:
                continue
            for r in ex.run(item, now):
                counts[r["status"]] = counts.get(r["status"], 0) + 1
        print(json.dumps({"items": len(items), "outcomes": counts}, sort_keys=True))
    finally:
        queue.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
